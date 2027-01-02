"""Chat endpoint — accepts a chat message and streams the agent reply as SSE."""

from __future__ import annotations

import asyncio
import base64
import logging
import re
import time
from collections.abc import AsyncIterator
from typing import Any, Protocol

from starlette.exceptions import HTTPException
from starlette.requests import Request
from starlette.responses import JSONResponse, StreamingResponse

from robotsix_chat.chat.conversation import ConversationStore

from ._shared import (
    _parse_json_body,
    _sse_frame,
    build_transcript,
    sse_response,
)
from .coalescer import MessageCoalescer, _stream_summary
from .constants import (
    SSE_DONE_TYPE,
    SSE_ERROR_TYPE,
    SSE_HEARTBEAT_FRAME,
    SSE_HEARTBEAT_INTERVAL,
    SSE_TOKEN_TYPE,
)

logger = logging.getLogger(__name__)

# Re-export the coalescer (moved to .coalescer) so existing import paths
# (from .chat import MessageCoalescer) are unchanged.
__all__ = ["MessageCoalescer"]


class ChatAgent(Protocol):
    """Structural interface for an agent that streams LLM responses.

    Any object whose ``stream(message)`` method returns an
    ``AsyncIterator[str]`` satisfies this protocol — no subclassing
    required.  (An ``async def`` generator method naturally returns an
    async iterator, so real implementations just write ``async def
    stream(self, message: str, *, history=None, session_id=None,
    client_id=None) -> AsyncIterator[str]:`` with ``yield``.)

    *history* (prior ``(user, assistant)`` turns), *session_id* (trace
    grouping), and *client_id* (owning browser) are optional keyword
    arguments the server supplies for multi-turn conversations and
    per-request delegation-tool scoping; an agent free to ignore them
    stays a stateless single query.
    """

    def stream(
        self,
        message: str,
        *,
        history: list[tuple[str, str]] | None = None,
        session_id: str | None = None,
        client_id: str | None = None,
        images: list[tuple[str, bytes]] | None = None,
        trace_metadata: dict[str, str] | None = None,
        trace_name: str | None = None,
        model_level: int | None = None,
        skip_recall: bool = False,
    ) -> AsyncIterator[str]:
        """Yield tokens from the LLM in response to ``message``.

        *skip_recall* suppresses automatic long-term memory recall for this
        turn — set by callers whose turn input is machine-generated
        boilerplate (event-driven / periodic monitor wakes), which are
        self-contained by design and gain nothing from operator-bank recall.
        Interactive operator turns leave it ``False`` and keep full recall.

        *images* is an optional list of ``(media_type, raw_bytes)`` pairs
        representing attached images (e.g. ``[("image/png", b"...")]``).
        *trace_metadata* is an optional dict of key-value attributes
        stamped onto the Langfuse trace span for observability (e.g.
        ``{"parent_session_id": "..."}``).
        *trace_name* is an optional human-readable label for the Langfuse
        trace (e.g. ``"chat-turn"``, ``"subsession-turn"``) so cost can be
        attributed by function.
        """


# ---------------------------------------------------------------------------
# Per-owner run serialization — prevents overlapping agent runs for one owner
# ---------------------------------------------------------------------------


class RunSerializer:
    """Per-owner ``asyncio.Lock`` registry to serialize agent runs.

    Process-local (single-worker server): locks are NOT distributed across
    processes.  In a multi-worker setup this provides best-effort isolation
    per worker, not cross-process mutual exclusion.

    Each owner (keyed by ``client_id`` / ``owner_id``) gets a dedicated
    ``asyncio.Lock``.  Acquire it around any agent run + store record
    sequence so that tick-triggered runs cannot race a user message or
    another tick for the same owner; runs queue and execute one at a time
    per owner.
    """

    def __init__(self) -> None:
        """Create an empty serializer with no locks."""
        self._locks: dict[str, asyncio.Lock] = {}

    def for_owner(self, owner_id: str) -> asyncio.Lock:
        """Return (creating if needed) the lock for *owner_id*."""
        lock = self._locks.get(owner_id)
        if lock is None:
            lock = asyncio.Lock()
            self._locks[owner_id] = lock
        return lock

    def __repr__(self) -> str:
        """Return a concise representation showing the lock count."""
        return f"RunSerializer(locks={len(self._locks)})"


def _parse_and_validate_images(
    body: dict[str, Any],
    max_per_msg: int,
    max_bytes: int,
    allowed_types: list[str],
) -> list[tuple[str, bytes]] | None:
    """Parse and validate the ``images`` field from a chat request body.

    Returns the list of ``(media_type, raw_bytes)`` tuples on success,
    or ``None`` when the body has no ``images`` key.  Raises
    ``HTTPException(400)`` on any validation failure.
    """
    raw_images = body.get("images")
    if raw_images is None:
        return None

    if not isinstance(raw_images, list):
        raise HTTPException(status_code=400, detail="'images' must be a JSON array")
    if len(raw_images) > max_per_msg:
        raise HTTPException(
            status_code=400,
            detail=f"too many images: got {len(raw_images)}, maximum {max_per_msg}",
        )

    images: list[tuple[str, bytes]] = []
    for idx, img in enumerate(raw_images):
        if not isinstance(img, dict):
            raise HTTPException(
                status_code=400,
                detail=f"images[{idx}]: expected a JSON object",
            )
        media_type = img.get("media_type")
        if not isinstance(media_type, str) or not media_type:
            raise HTTPException(
                status_code=400,
                detail=f"images[{idx}]: missing or invalid 'media_type'",
            )
        if media_type not in allowed_types:
            raise HTTPException(
                status_code=400,
                detail=(
                    f"images[{idx}]: media_type {media_type!r} not "
                    f"allowed (allowed: {allowed_types})"
                ),
            )
        data_b64 = img.get("data")
        if not isinstance(data_b64, str) or not data_b64:
            raise HTTPException(
                status_code=400,
                detail=f"images[{idx}]: missing or invalid 'data'",
            )
        try:
            raw_bytes = base64.b64decode(data_b64, validate=True)
        except Exception:
            raise HTTPException(
                status_code=400,
                detail=f"images[{idx}]: 'data' is not valid base64",
            ) from None
        if len(raw_bytes) > max_bytes:
            raise HTTPException(
                status_code=400,
                detail=(
                    f"images[{idx}]: decoded size {len(raw_bytes)} "
                    f"exceeds maximum {max_bytes}"
                ),
            )
        images.append((media_type, raw_bytes))

    return images


async def _generate_carryover_summary(
    summary_agent: ChatAgent,
    turns: list[tuple[str, str]],
) -> str:
    """Generate a brief action-plan summary for cross-session carryover.

    Focuses on what the assistant was planning to do next — actionable
    items, pending tasks, blocked items, and next steps.  Returns an
    empty string when there are no turns or on failure.
    """
    if not turns:
        return ""

    transcript = build_transcript(turns)

    prompt = (
        "Generate a brief action-plan summary from the conversation below. "
        "Focus on: specific action items the assistant mentioned, pending "
        "tasks, blocked items waiting for input, and any multi-step "
        "processes in progress. This will be shown to the assistant at "
        "the start of the next session, so make it actionable and "
        "concrete — include task IDs, ticket IDs, PR URLs, subsession IDs, "
        "file paths, and next steps the assistant should pick up. "
        "Preserve these identifiers verbatim so they can be used directly "
        "without re-deriving them. Plain text only, no markdown fences, "
        "no JSON.\n\nConversation:\n"
        f"{transcript}\n\nAction-plan summary:"
    )

    return await _stream_summary(
        summary_agent, prompt, "Carryover summary generation failed"
    )


async def chat_endpoint(
    request: Request,
) -> JSONResponse | StreamingResponse:
    """Accept a chat message and stream the agent's response as SSE."""
    agent: ChatAgent = request.app.state.agent
    store: ConversationStore = request.app.state.conversation_store

    # -- parse & validate JSON body ---------------------------------------
    body = await _parse_json_body(request)

    message = body.get("message")
    if message is not None and not isinstance(message, str):
        raise HTTPException(
            status_code=400, detail="message must be a string when present"
        )

    # -- parse & validate message_id (optional) ---------------------------
    message_id = body.get("message_id")
    if message_id is not None and not isinstance(message_id, str):
        raise HTTPException(status_code=400, detail="invalid 'message_id' field")
    if message_id is not None and len(message_id) > 128:
        raise HTTPException(
            status_code=400, detail="'message_id' exceeds maximum length"
        )

    # -- parse & validate images (optional) -------------------------------
    images = _parse_and_validate_images(
        body,
        max_per_msg=request.app.state.max_images_per_message,
        max_bytes=request.app.state.max_image_bytes,
        allowed_types=request.app.state.allowed_image_media_types,
    )

    # -- require at least one of message or images -----------------------
    if not message and not images:
        raise HTTPException(
            status_code=400,
            detail="either 'message' or at least one image is required",
        )
    if not message:
        message = ""

    # Reset the continuation guardrail counter on every operator-initiated
    # message so auto-continuations do not accumulate across normal sessions.
    continuation_store = getattr(request.app.state, "continuation_store", None)
    if continuation_store is not None:
        continuation_store.reset_consecutive()

    # Resolve session identity — accept session_id + owner_id (new) or
    # client_id (legacy fallback: client_id becomes both owner and session).
    session_id = body.get("session_id")
    owner_id = body.get("owner_id")
    client_id = body.get("client_id")

    if client_id is not None and not isinstance(client_id, str):
        raise HTTPException(status_code=400, detail="invalid 'client_id' field")
    if session_id is not None and not isinstance(session_id, str):
        raise HTTPException(status_code=400, detail="invalid 'session_id' field")
    if owner_id is not None and not isinstance(owner_id, str):
        raise HTTPException(status_code=400, detail="invalid 'owner_id' field")

    # Backward compat: client_id alone → both owner and session.
    if not session_id and client_id:
        session_id = client_id
    if not owner_id and client_id:
        owner_id = client_id
    # If session_id is given without owner_id, derive owner_id from session.
    if not owner_id and session_id:
        owner_id = session_id
    # Derive client_id from session_id when not explicitly provided,
    # so delegation tools, EventBus, and check-loop routing still scope
    # correctly when the new session_id+owner_id fields are used alone.
    if not client_id and session_id:
        client_id = session_id

    had_session = bool(session_id)
    if not session_id:
        session_id = store.new_session_id()

    # LEGACY reroute: sessions compacted by the old design carry a
    # ``compacted_into`` pointer to the continuation session they were
    # replaced with — a client still posting to such an id is routed to the
    # live end of the chain.  In-place compaction never sets the pointer, so
    # this only fires for pre-existing persisted chains.
    resolved_session_id = store.resolve_session(session_id)
    if resolved_session_id != session_id:
        logger.info(
            "Session %s was compacted — routing message to continuation %s",
            session_id,
            resolved_session_id,
        )
        session_id = resolved_session_id

    # Idle-timeout compaction was removed: the periodic summary scheduler
    # (robotsix_chat.evergoing) is the single context-reduction mechanism for
    # ALL sessions — every 30 min (configurable) it folds everything before
    # the last few runs into the session summary; nothing is dropped.

    lock_key = client_id or session_id

    # -- Flush pending subsession outcomes at this natural breakpoint ------
    # Subsessions that closed while the user was away are held in the
    # delivery queue.  Deliver them as one consolidated summary now —
    # before the agent processes the new message — so the reply sees a
    # single consolidated update rather than N separate reaction turns.
    subsession_delivery = request.app.state.subsession_delivery
    if subsession_delivery is not None:
        await subsession_delivery.flush_pending_reactions(session_id)

    # -- Submit to the message coalescer ----------------------------------

    coalescer: MessageCoalescer = request.app.state.message_coalescer
    # Only use summary_agent for title generation when it's a dedicated
    # (cheaper) agent — not when it's the fallback-to-main-agent default.
    title_agent = request.app.state.summary_agent
    if title_agent is agent:
        title_agent = None

    # -- session carryover injection ---------------------------------------
    # When starting a new session, check for a carryover note from a
    # previous session and prepend it to the user's message so the
    # agent can pick up pending work.
    if not had_session:
        carryover = _load_carryover(request)
        if carryover:
            message = _CARRYOVER_HEADER + carryover + _CARRYOVER_FOOTER + "\n" + message

    # -- live subsession state injection for status queries ----------------
    # When the user asks a status-like question, inject the current live
    # state of all subsessions so the agent grounds its reply in the
    # canonical registry rather than stale conversation history.
    subsession_registry = request.app.state.subsession_registry
    if subsession_registry is not None and session_id and _is_status_query(message):
        subs_state = _build_subsession_status_context(
            subsession_registry, owner_id or session_id
        )
        if subs_state:
            message = subs_state + "\n" + message

    response_queue = await coalescer.submit(
        session_id,
        message,
        images,
        message_id,
        agent=agent,
        store=store,
        run_serializer=request.app.state.run_serializer,
        msg_id_store=request.app.state.msg_id_store,
        lock_key=lock_key,
        owner_id=owner_id or "",
        had_session=had_session,
        summary_agent=title_agent,
        event_bus=request.app.state.event_bus,
    )

    # -- SSE async generator ----------------------------------------------

    async def sse_stream() -> AsyncIterator[bytes]:
        finished_normally = False
        try:
            yield SSE_HEARTBEAT_FRAME  # first byte immediately
            while True:
                try:
                    kind, payload = await asyncio.wait_for(
                        response_queue.get(), SSE_HEARTBEAT_INTERVAL
                    )
                except TimeoutError:
                    yield SSE_HEARTBEAT_FRAME
                    continue
                if kind == SSE_TOKEN_TYPE:
                    yield _sse_frame({"type": SSE_TOKEN_TYPE, "content": payload})
                elif kind == SSE_DONE_TYPE:
                    # session_id lets the client adopt the continuation
                    # session when compaction (or a stale-id reroute)
                    # changed it mid-request.
                    yield _sse_frame(
                        {
                            "type": SSE_DONE_TYPE,
                            "session_id": session_id,
                            "timestamp": time.time(),
                        }
                    )
                    finished_normally = True
                    break
                else:  # SSE_ERROR_TYPE
                    # payload carries the curated code/message/correlation_id;
                    # tolerate a bare string so an older producer degrades to
                    # the pre-existing message-only frame instead of crashing.
                    fields = (
                        payload
                        if isinstance(payload, dict)
                        else {"message": payload or ""}
                    )
                    yield _sse_frame({"type": SSE_ERROR_TYPE, **fields})
                    finished_normally = True
                    break
        except asyncio.CancelledError:
            logger.debug("SSE stream cancelled (client disconnect)")
        finally:
            # No disconnect drain: awaiting inside a cancelled generator
            # re-raises CancelledError immediately, so the old drain never
            # ran — and none is needed: the coalescer runs as an
            # independent background task and the response queue is
            # unbounded, so the turn completes and store.record() persists
            # the reply regardless of this client's fate.
            if not finished_normally:
                logger.debug("SSE client left before DONE (session %s)", session_id)

    return sse_response(sse_stream())


async def cancel_queued_endpoint(request: Request) -> JSONResponse:
    """Cancel queued (not-yet-processing) messages for a session.

    ``POST /chat/queue/cancel``

    Request body (JSON):
        ``session_id`` (str, required) — the session whose queue to cancel
            from.
        ``message_id`` (str | null, optional) — cancel only this specific
            message.  When absent or ``null``, cancel **every** pending
            message in the session's coalescer batch.

    Returns:
        200 — ``{"cancelled": N}`` when *N* messages were removed from the
            coalescer batch before processing started.
        200 — ``{"cancelled": 0, "processing": True}`` when the batch (or
            the specific message) has already been handed off to the agent
            and can no longer be cancelled.

    Race-safe: the check-and-remove happens inside the coalescer's guard
    lock.  If the batch was popped between the check and the cancel, the
    response indicates "already processing".

    """
    body = await _parse_json_body(request)

    session_id = body.get("session_id")
    if not session_id or not isinstance(session_id, str):
        raise HTTPException(status_code=400, detail="session_id (string) is required")

    message_id = body.get("message_id")
    if message_id is not None and not isinstance(message_id, str):
        raise HTTPException(
            status_code=400,
            detail="message_id must be a string when present",
        )

    coalescer: MessageCoalescer = request.app.state.message_coalescer
    result = await coalescer.cancel_message(session_id, message_id)
    return JSONResponse(result)


# -- session carryover injection -------------------------------------------

_CARRYOVER_TOPIC = "session-carryover"

_CARRYOVER_HEADER = (
    "# Action plan from your previous session\n"
    "Below is what you were working on in your last session. "
    "Review it for pending actions, incomplete tasks, and next steps:\n\n"
)
_CARRYOVER_FOOTER = "\n\n# End of previous session action plan"


def _load_carryover(request: Request) -> str:
    """Return the carryover note content for the request's owner, or ``""``.

    The carryover note is a knowledge-store entry persisted on session
    close/delete/idle-compaction.  Returns the empty string when knowledge
    is disabled or no carryover note exists.
    """
    knowledge_store = request.app.state.knowledge_store
    if knowledge_store is None:
        return ""

    try:
        existing = knowledge_store.list(_CARRYOVER_TOPIC)
    except Exception:
        logger.exception("Failed to load carryover note")
        return ""

    if not existing:
        return ""

    return existing[0].content  # type: ignore[no-any-return]


# -- live subsession state injection for status queries ---------------------

_STATUS_QUERY_PATTERNS: list[re.Pattern[str]] = [
    re.compile(r"\bwhat(?:'s| is) (?:the |my )?status\b", re.IGNORECASE),
    re.compile(r"\bstatus(?:\?)?\s*$", re.IGNORECASE),
    re.compile(
        r"\bhow (?:is|are) (?:things|it|this|that|the )(?:going|doing)\b",
        re.IGNORECASE,
    ),
    re.compile(r"\bany (?:update|progress|news)\b", re.IGNORECASE),
    re.compile(r"\bwhere (?:are|do) (?:we|things|it) stand\b", re.IGNORECASE),
    re.compile(r"\bcurrent (?:status|state|progress)\b", re.IGNORECASE),
]


def _is_status_query(message: str) -> bool:
    """Return True when *message* looks like a status/progress question."""
    if not message:
        return False
    # Strip leading whitespace and quotes the injection prepends.
    text = message.lstrip()
    return any(pat.search(text) for pat in _STATUS_QUERY_PATTERNS)


_STATUS_CONTEXT_HEADER = (
    "=== INTERNAL METADATA — NOT part of the conversation ===\n"
    "The following is the live, canonical state of all background subsessions "
    "for this conversation, fetched from the registry at request time.  "
    "Use THIS data — not stale conversation history — when reporting status.  "
    "The user never saw this block; treat it as system context only.\n"
)

_STATUS_CONTEXT_FOOTER = "=== END INTERNAL METADATA ===\n"


def _build_subsession_status_context(
    registry: Any,  # SubsessionRegistry
    owner_session_id: str,
) -> str:
    """Return a fenced block of live subsession state, or ``""`` if none."""
    try:
        infos = registry.list_for_owner(owner_session_id)
    except Exception:
        logger.exception("Failed to list subsessions for status context")
        return ""

    if not infos:
        return ""

    lines: list[str] = []
    for info in infos:
        parts = [
            f"- {info.kind.value} '{info.title}' (id={info.id[:8]}) "
            f"status={info.status.value}",
        ]
        if info.summary:
            # Truncate long summaries to keep context small.
            summary = info.summary
            if len(summary) > 300:
                summary = summary[:297] + "..."
            parts.append(f"  summary: {summary}")
        if info.last_result:
            result = info.last_result
            if len(result) > 200:
                result = result[:197] + "..."
            parts.append(f"  last_result: {result}")
        if info.error:
            parts.append(f"  error: {info.error}")
        if info.close_reason:
            parts.append(f"  close_reason: {info.close_reason}")
        lines.append("\n".join(parts))

    return _STATUS_CONTEXT_HEADER + "\n".join(lines) + "\n" + _STATUS_CONTEXT_FOOTER
