"""Per-session message coalescing — batches rapid-fire chat messages.

Extracted from :mod:`robotsix_chat.chat.server.routes.chat` so the chat
endpoint module stays under the module-size threshold.  This module owns the
async debounce/batching engine (:class:`MessageCoalescer` and
:class:`_PendingMessage`) plus the title/summary helpers it drives.  The chat
endpoint module re-exports :class:`MessageCoalescer` so existing import paths
are unchanged.
"""

from __future__ import annotations

import asyncio
import contextlib
import dataclasses
import logging
import time
import uuid
from typing import Any

from robotsix_chat.chat.actions import collect_actions
from robotsix_chat.chat.conversation import ConversationStore
from robotsix_chat.periodic import PERIODIC_OWNER

from ._shared import _detect_truncation
from .constants import SSE_DONE_TYPE, SSE_ERROR_TYPE, SSE_TOKEN_TYPE
from .errors import (
    STREAM_ERROR_BUDGET_EXHAUSTED,
    STREAM_ERROR_RATE_LIMIT,
    STREAM_ERROR_TIMEOUT,
    curated_stream_error,
    stream_error_code,
)

logger = logging.getLogger(__name__)


#: One queued SSE frame: ``(type, payload)``. The payload is the token text for
#: ``SSE_TOKEN_TYPE``, ``None`` for ``SSE_DONE_TYPE``, and the curated error
#: mapping (``code``/``message``/``correlation_id``) for ``SSE_ERROR_TYPE``.
type SSEQueueFrame = tuple[str, str | dict[str, str] | None]


@dataclasses.dataclass
class _PendingMessage:
    """A single user message waiting to be batched."""

    message: str
    images: list[tuple[str, bytes]] | None
    message_id: str | None
    response_queue: asyncio.Queue[SSEQueueFrame]


class MessageCoalescer:
    """Coalesce rapid-fire user messages into a single agent run per session.

    When multiple ``POST /chat`` requests arrive for the same session in
    quick succession (within *debounce_seconds*), the coalescer batches
    their messages together and runs the agent once with the concatenated
    text.  Each waiting client receives the same streamed response.

    Process-local (single-worker server): batching is NOT distributed across
    processes.  In a multi-worker setup each worker coalesces independently
    for the requests it receives.
    """

    # Separator inserted between concatenated messages.
    MESSAGE_SEPARATOR: str = "\n\n---\n\n"

    def __init__(self, *, debounce_seconds: float = 0.3) -> None:
        """*debounce_seconds* — window to wait for additional messages."""
        self._debounce_seconds = debounce_seconds
        self._batches: dict[str, list[_PendingMessage]] = {}
        # Sessions whose processor task is currently running. ``_batches``
        # only holds messages waiting out the debounce window (the processor
        # pops its batch on start), so busy-ness needs its own tracking.
        self._processing: set[str] = set()
        # Guard protects the _batches dict — not the individual lists,
        # which are only accessed by their dedicated processor task after
        # the guard releases.
        self._guard: asyncio.Lock = asyncio.Lock()
        # Strong references to in-flight processor tasks. asyncio only
        # holds a weak reference to a task once created — without this,
        # the task backing an agent run can be garbage-collected mid-run
        # (e.g. when the user switches sessions or reloads, freeing other
        # objects and triggering a GC pass), silently aborting the run
        # before store.record() ever persists the reply. See the asyncio
        # docs' own warning on create_task() for this exact pitfall.
        self._background_tasks: set[asyncio.Task[None]] = set()

    async def submit(
        self,
        session_id: str,
        message: str,
        images: list[tuple[str, bytes]] | None,
        message_id: str | None,
        *,
        agent: Any,  # ChatAgent (lives in .chat; Any avoids a circular import)
        store: ConversationStore,
        run_serializer: Any,  # RunSerializer (lives in .chat; avoids a circular import)
        msg_id_store: Any,  # MessageIdempotencyStore (lazy import to avoid circular)
        lock_key: str,
        owner_id: str,
        had_session: bool,
        summary_agent: Any | None = None,  # ChatAgent | None
        event_bus: Any = None,  # EventBus | None (lazy typing to avoid cycle)
    ) -> asyncio.Queue[SSEQueueFrame]:
        """Submit a message for batching; return a queue of SSE frames.

        The caller reads ``(type, payload)`` tuples from the returned
        queue and streams them as SSE frames.  The queue receives
        ``SSE_DONE_TYPE`` at completion or ``SSE_ERROR_TYPE`` on failure.

        When *event_bus* is given, the turn is also mirrored onto the
        /events channel (``chat_turn_started`` / ``chat_token`` /
        ``chat_turn_done``) so other views can re-attach live.
        """
        response_queue: asyncio.Queue[SSEQueueFrame] = asyncio.Queue()
        pending = _PendingMessage(message, images, message_id, response_queue)

        async with self._guard:
            batch = self._batches.get(session_id)
            if batch is None:
                batch = []
                self._batches[session_id] = batch
            batch.append(pending)

            # Only start a processor when the first message lands in an
            # empty batch.
            if len(batch) == 1:
                task = asyncio.create_task(
                    self._process_batch(
                        session_id,
                        agent,
                        store,
                        run_serializer,
                        msg_id_store,
                        lock_key,
                        owner_id,
                        had_session,
                        summary_agent,
                        event_bus,
                    )
                )
                self._background_tasks.add(task)
                self._processing.add(session_id)
                task.add_done_callback(self._background_tasks.discard)

                def _clear_processing(
                    _finished: asyncio.Task[None], sid: str = session_id
                ) -> None:
                    self._processing.discard(sid)

                task.add_done_callback(_clear_processing)

        return response_queue

    def is_busy(self, session_id: str) -> bool:
        """Return True while *session_id* has a queued message or running turn.

        Used by the periodic scheduler to skip a firing whose previous
        session is still mid-turn.
        """
        return session_id in self._batches or session_id in self._processing

    def inflight_count(self) -> int:
        """Return how many sessions have a queued message or running turn.

        Used by the graceful self-restart drain gate
        (:mod:`robotsix_chat.lifecycle.drain`).
        """
        return len(set(self._batches) | self._processing)

    async def cancel_message(
        self,
        session_id: str,
        message_id: str | None = None,
    ) -> dict[str, Any]:
        """Cancel pending (not-yet-processing) messages for *session_id*.

        When *message_id* is given, only that specific message is cancelled.
        When ``None``, every pending message in the session's batch is
        cancelled (bulk cancel).

        Returns a dict:
            ``{"cancelled": N}`` — *N* messages were removed.
            ``{"cancelled": 0, "processing": True}`` — the batch is already
                being processed; no messages can be cancelled.
        """
        async with self._guard:
            batch = self._batches.get(session_id)
            if batch is None:
                # No batch at all — either already drained into processing
                # or never existed.
                return {"cancelled": 0, "processing": True}

            if message_id is None:
                # Bulk cancel: remove every pending message.
                count = len(batch)
                self._batches.pop(session_id, None)
                for p in batch:
                    await p.response_queue.put((SSE_DONE_TYPE, None))
                return {"cancelled": count}

            # Per-message cancel: find and remove one.
            for idx, p in enumerate(batch):
                if p.message_id == message_id:
                    batch.pop(idx)
                    await p.response_queue.put((SSE_DONE_TYPE, None))
                    if not batch:
                        self._batches.pop(session_id, None)
                    return {"cancelled": 1}

            # message_id not found in the batch.
            return {"cancelled": 0, "processing": True}

    async def close(self, *, timeout: float = 5.0) -> None:
        """Cancel and drain all in-flight processor tasks.

        Called during graceful shutdown so pending agent runs are not
        abandoned — avoids "Task was destroyed but it is pending" warnings
        and gives each run a bounded window to persist its store record
        and finish its trace before the event loop tears down.

        *timeout* caps the total drain wait (matches uvicorn's
        ``timeout_graceful_shutdown`` default).
        """
        if not self._background_tasks:
            return
        for task in self._background_tasks:
            task.cancel()
        _, _pending = await asyncio.wait(
            self._background_tasks,
            timeout=timeout,
            return_when=asyncio.ALL_COMPLETED,
        )
        # Any task still pending after the timeout is truly abandoned —
        # the event loop is about to tear down regardless.
        self._background_tasks.clear()

    async def _process_batch(
        self,
        session_id: str,
        agent: Any,  # ChatAgent (lives in .chat; Any avoids a circular import)
        store: ConversationStore,
        run_serializer: Any,  # RunSerializer (lives in .chat; avoids a circular import)
        msg_id_store: Any,
        lock_key: str,
        owner_id: str,
        had_session: bool,
        summary_agent: Any | None = None,  # ChatAgent | None
        event_bus: Any = None,
    ) -> None:
        """Wait for the debounce window, drain, lock, run agent, fan out."""
        await asyncio.sleep(self._debounce_seconds)

        # Atomically drain the batch — messages arriving after this point
        # will start a fresh batch (next submit call creates a new
        # processor).
        async with self._guard:
            pending = self._batches.pop(session_id, [])

        if not pending:
            return

        # Concatenate messages in arrival order.
        messages = [p.message for p in pending if p.message]
        if len(messages) > 1:
            concatenated = self.MESSAGE_SEPARATOR.join(messages)
        elif messages:
            concatenated = messages[0]
        else:
            concatenated = ""

        # Combine images from all batched messages.
        all_images: list[tuple[str, bytes]] = []
        for p in pending:
            if p.images:
                all_images.extend(p.images)
        combined_images = all_images or None

        # Acquire the per-owner lock, read history, and run the agent.
        async with run_serializer.for_owner(lock_key):
            _, current_history = (
                store.begin(session_id) if had_session else (None, None)
            )

            # A turn reopens a previously closed session: the conversation
            # is live again, so the agent may spawn/steer subsessions
            # regardless of any earlier operator close.
            if had_session:
                store.reopen_session(session_id)

            # Idempotency check on the first pending message's message_id.
            first_msg = pending[0]
            if first_msg.message_id and session_id:
                existing = msg_id_store.get_reply(session_id, first_msg.message_id)
                if existing is not None:
                    for p in pending:
                        await p.response_queue.put((SSE_TOKEN_TYPE, existing))
                        await p.response_queue.put((SSE_DONE_TYPE, None))
                    return

            # Mirror the turn onto the /events channel so a non-originating
            # view (second tab, or a tab that switched away and back) can
            # re-attach live. The originating POST request still renders from
            # its own response body and ignores the /events echo.
            publish_turn = event_bus is not None and bool(session_id)
            turn_id = uuid.uuid4().hex if publish_turn else ""
            if publish_turn:
                event_bus.begin_turn(session_id, turn_id, user_message=concatenated)

            reply_parts: list[str] = []
            try:
                # Retry the whole turn transparently when it fails BEFORE any
                # token reached the client and the failure is retryable
                # (quota/rate-limit/timeout): the operator should not have to
                # resend a message because Claude was momentarily depleted and
                # the backup tier hiccuped. Once tokens streamed, never retry
                # (it would duplicate output) — surface the error instead.
                _retryable_codes = {
                    STREAM_ERROR_BUDGET_EXHAUSTED,
                    STREAM_ERROR_RATE_LIMIT,
                    STREAM_ERROR_TIMEOUT,
                }
                for _turn_attempt in range(3):
                    try:
                        # Collect the turn's tool calls (ticket filed, PR
                        # merged, subsession spawned, ...) so they are
                        # persisted next to the reply and visible to the
                        # summariser later.
                        with collect_actions() as turn_actions:
                            async for token in agent.stream(
                                concatenated,
                                history=current_history,
                                session_id=session_id,
                                client_id=session_id,
                                images=combined_images,
                                trace_name="chat-turn",
                                # A session the agent escalated runs at its
                                # pinned level; None leaves the agent on its
                                # configured one.
                                model_level=store.get_model_level(session_id),
                            ):
                                reply_parts.append(token)
                                for p in pending:
                                    await p.response_queue.put((SSE_TOKEN_TYPE, token))
                                if publish_turn:
                                    event_bus.append_turn_token(
                                        session_id, turn_id, token
                                    )
                        break
                    except Exception as turn_exc:
                        code = stream_error_code(turn_exc)
                        if (
                            reply_parts
                            or _turn_attempt >= 2
                            or code not in _retryable_codes
                        ):
                            raise
                        delay = 2.0 if _turn_attempt == 0 else 6.0
                        logger.warning(
                            "chat turn failed pre-stream (code=%s, attempt "
                            "%d/3) — retrying in %.0fs",
                            code,
                            _turn_attempt + 1,
                            delay,
                        )
                        await asyncio.sleep(delay)

                full_reply = "".join(reply_parts)

                # Detect LLM output-length truncation and append a
                # human-visible note so the user knows the list may be
                # incomplete and can request the rest.
                truncation_note = _detect_truncation(full_reply)
                if truncation_note is not None:
                    full_reply += truncation_note
                    for p in pending:
                        await p.response_queue.put((SSE_TOKEN_TYPE, truncation_note))
                    if publish_turn:
                        event_bus.append_turn_token(
                            session_id, turn_id, truncation_note
                        )

                if session_id:
                    store.record(
                        session_id,
                        owner_id,
                        concatenated,
                        full_reply,
                        actions=turn_actions,
                    )
                    # Generate an LLM title after the first turn.
                    await self._maybe_generate_title(
                        session_id,
                        summary_agent,
                        concatenated,
                        full_reply,
                        store,
                        owner_id,
                    )
                    for p in pending:
                        if p.message_id:
                            msg_id_store.mark_completed(
                                session_id, p.message_id, full_reply
                            )

                await self._fan_out(pending, SSE_DONE_TYPE)
                if publish_turn:
                    event_bus.end_turn(session_id, turn_id, timestamp=time.time())
            except asyncio.CancelledError:
                if publish_turn:
                    event_bus.end_turn(session_id, turn_id, error="cancelled")
                raise
            except Exception as exc:
                # str(exc) stays server-side only: it routinely embeds paths,
                # upstream URLs and provider error bodies, and both sinks below
                # fan out to every client watching the session.
                error = curated_stream_error(exc, fallback_id=turn_id)
                logger.exception(
                    "Agent stream error (code=%s correlation_id=%s)",
                    error["code"],
                    error["correlation_id"],
                )
                # Persist the failed exchange: without this the operator's
                # message silently vanished from the transcript whenever the
                # turn errored while they were looking at another session
                # (operator-reported message loss during depletion windows).
                if session_id:
                    with contextlib.suppress(Exception):
                        store.record(
                            session_id,
                            owner_id,
                            concatenated,
                            (
                                f"⚠️ {error['message']} "
                                f"(turn failed — you can retry or start a "
                                f"new conversation; correlation "
                                f"{error['correlation_id']})"
                            ),
                        )
                        for p in pending:
                            if p.message_id:
                                msg_id_store.mark_completed(
                                    session_id, p.message_id, error["message"]
                                )
                await self._fan_out(pending, SSE_ERROR_TYPE, error)
                if publish_turn:
                    event_bus.end_turn(session_id, turn_id, error=error["message"])

    async def _maybe_generate_title(
        self,
        session_id: str,
        summary_agent: Any | None,  # ChatAgent | None
        concatenated: str,
        full_reply: str,
        store: ConversationStore,
        owner_id: str | None = None,
    ) -> str:
        """Generate an LLM title after the first turn, if conditions are met.

        Returns the title string, or empty if generation is skipped or fails.
        """
        if summary_agent is None or not concatenated.strip() or not full_reply.strip():
            return ""
        session = store.get_session(session_id)
        if session is None or session.turn_count != 1:
            return ""
        title = await _generate_title(summary_agent, concatenated, full_reply)
        if title:
            title = self._preserve_preset_prefix(title, session.title, owner_id)
            store.set_title(session_id, title)
        return title

    @staticmethod
    def _preserve_preset_prefix(
        generated: str, existing_title: str, owner_id: str | None
    ) -> str:
        """Keep a periodic session's preset identity in its rewritten title.

        The scheduler seeds periodic sessions with a ``"<preset> — <date>"``
        title, but the summary rewrite would otherwise replace it with a
        generic title that drops the subject. For periodic sessions we
        re-prefix the generated summary with the preset name so the rewrite
        can never strip it. Returns *generated* unchanged for non-periodic
        sessions.
        """
        if owner_id != PERIODIC_OWNER:
            return generated
        preset = existing_title.split(" — ", 1)[0].strip()
        if not preset or preset in generated:
            return generated
        return f"{preset} — {generated}"

    @staticmethod
    async def _fan_out(
        pending: list[_PendingMessage],
        event_type: str,
        payload: str | dict[str, str] | None = None,
    ) -> None:
        """Put an SSE frame onto every pending response queue."""
        for p in pending:
            await p.response_queue.put((event_type, payload))


async def _stream_summary(
    agent: Any,
    prompt: str,
    error_msg: str,  # ChatAgent
) -> str:
    """Stream *agent* on *prompt* and return the joined result, or "" on failure."""
    try:
        reply_parts: list[str] = []
        async for token in agent.stream(
            prompt,
            history=None,
            session_id=None,
            client_id=None,
            trace_name="chat-summary",
        ):
            reply_parts.append(token)
        return "".join(reply_parts).strip()
    except Exception:
        logger.exception(error_msg)
        return ""


async def _generate_title(
    summary_agent: Any,  # ChatAgent
    user_message: str,
    assistant_reply: str,
) -> str:
    """Generate a short 3-5 word title for a new conversation.

    Returns an empty string on failure.
    """
    if not user_message.strip():
        return ""

    # Keep the prompt small — the first exchange is usually short.
    user_snippet = user_message[:500]
    asst_snippet = assistant_reply[:500] if assistant_reply else ""
    prompt = (
        "Write a very short title (3-5 words) that summarizes what the "
        "user is asking about below. Reply with ONLY the title — no "
        "quotes, no punctuation, no extra text.\n\n"
        f"User: {user_snippet}\n"
        f"Assistant: {asst_snippet}\n\n"
        "Title:"
    )

    title = await _stream_summary(summary_agent, prompt, "Title generation failed")
    if not title:
        return ""
    # Clean up common LLM artifacts.
    title = title.strip('"').strip("'").rstrip(".")
    # Truncate to a reasonable length.
    if len(title) > 80:
        title = title[:80].rstrip() + "\u2026"
    return title
