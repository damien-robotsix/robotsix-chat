"""Spawn/steer/close/list tool closures for the subsession system.

Private helpers split out of ``robotsix_chat.subsessions.tools``: the
spawn-and-control tool builder together with its scope-resolution helpers
and the ``list_subsessions`` line renderer.  ``build_subsession_tools``
(in :mod:`robotsix_chat.subsessions.tools`) calls
``_build_spawn_and_control_tools`` for the spawn/control branch.
"""

from __future__ import annotations

import logging
import time
from typing import Any

import httpx

from .models import (
    ACTIVE_STATUSES,
    COSTLY_TIER_MIN_LEVEL,
    SubsessionAnchorError,
    SubsessionCapacityError,
    SubsessionDepthError,
    SubsessionInfo,
    SubsessionIntervalError,
    SubsessionKind,
    SubsessionLevelError,
    SubsessionNoChangeThresholdError,
    SubsessionPeriodicSpawnError,
    SubsessionUserChatSpawnError,
    SubsessionWaitForEventSpawnError,
)
from .registry import TICKET_ID_RE
from .slot_budget import SLOT_BUDGET_QUEUED
from .worker import SubsessionContext, SubsessionEnv, spawn_subsession

logger = logging.getLogger(__name__)

_KIND_VALUES = ", ".join(k.value for k in SubsessionKind)


def _scope_ids(env: SubsessionEnv, ctx: SubsessionContext) -> set[str]:
    """Ids of subsessions *ctx*'s agent may steer/close/list.

    The main agent (depth 0) controls the owning session's whole tree; a
    subsession agent controls only its own descendants.
    """
    if ctx.subsession_id is None:
        return {info.id for info in env.registry.list_for_owner(ctx.owner_session_id)}
    return {info.id for info in env.registry.list_descendants(ctx.subsession_id)}


def _resolve_subsession_id(
    env: SubsessionEnv, ctx: SubsessionContext, candidate: str
) -> str | None:
    """Resolve *candidate* to a full subsession id in scope.

    Tries exact match first, then prefix match (so the agent can pass
    the 8-char truncated id that ``list_subsessions`` displays).  Returns
    ``None`` when there is no match or the prefix is ambiguous.
    """
    scope = _scope_ids(env, ctx)
    if candidate in scope:
        return candidate
    matches = [sid for sid in scope if sid.startswith(candidate)]
    if len(matches) == 1:
        return matches[0]
    if len(matches) > 1:
        logger.warning(
            "Ambiguous subsession prefix %r matches %d ids: %s",
            candidate,
            len(matches),
            ", ".join(matches),
        )
    return None


def _build_spawn_and_control_tools(
    env: SubsessionEnv, ctx: SubsessionContext
) -> list[Any]:
    """Build spawn/message/close/list closures bound to *ctx*."""

    # Default child model_level.  A costly-tier parent (level >=3) is told to
    # fan bulk reading/extraction out to cheap children, so its children
    # spawned without an explicit model_level default to the cheaper
    # ``delegated_read_model_level``; every other spawner (including the main
    # chat agent) keeps the standard ``default_model_level``.  The parent's
    # level is read at spawn time so a tier fallback is reflected.
    def _default_child_level() -> int:
        base = env.settings.subsessions.default_model_level
        if ctx.subsession_id is None:
            return base
        parent = env.registry.get(ctx.subsession_id)
        if parent is not None and parent.model_level >= COSTLY_TIER_MIN_LEVEL:
            return env.settings.subsessions.delegated_read_model_level
        return base

    async def spawn_subsession_tool(
        kind: str,
        title: str,
        instructions: str,
        model_level: int | None = None,
        interval_seconds: float | None = None,
        anchor_time: str | None = None,
        max_runs: int | None = None,
        auto_stop_no_change_runs: int | None = None,
        include_previous_result: bool = False,
        inherit_context: bool = False,
        dedup_key: str | None = None,
        depends_on_ticket_id: str | None = None,
        run_timeout_seconds: float | None = None,
    ) -> str:
        """Start a background subsession and return its id immediately.

        kind is one of: "task" (one-shot background job — runs the
        instructions to completion and reports a summary back to this
        conversation), "periodic" (re-runs the instructions every
        interval_seconds until closed — for monitoring/polling; the
        sub-agent replies NO_CHANGE when nothing changed and calls
        complete_subsession when the watched condition is terminal),
        "wait_for_event" (event-driven ticket monitor — waits for
        mill push events instead of polling; wakes only when a matching
        ticket state-change event arrives or a safety-net timeout fires;
        no interval_seconds needed; the sub-agent verifies state via the
        board API on every wake and calls complete_subsession when the
        ticket reaches a terminal state),
        "user_chat" (opens a side-chat with the user for a focused
        question or discussion — use it instead of blocking this
        conversation on a pending decision; the user replies in a
        dedicated panel and a summary comes back here when it closes),
        or "on_close" (like a one-shot task, but the subsession waits
        until this parent session is closed before executing — use it
        to schedule work that should fire when the conversation ends,
        such as proposing the next scheduled job).

        instructions must be complete and self-contained — the subsession
        agent starts with NO conversation history. For user_chat decision
        subsessions, every option presented to the operator (Option A,
        Option B, …) MUST include a one-line self-contained definition in
        the instructions, e.g. "Option A: deploy immediately with no grace
        period. Option B: phased rollout with a 7-day warning gate." The
        subsession agent is instructed to restate these definitions inline
        on every operator-facing turn — but it can only do that if you
        provide them. title is a short human-readable label shown in the
        UI panel. Set inherit_context
        to True to automatically prepend an ancestor context block (the
        root task and each ancestor's title/prompt summary) so a nested
        child does not start from scratch — useful when spawning from a
        subsession that itself runs a focused sub-task. model_level picks
        capability 1 (cheap/frequent) to 3 (frontier) — match it to
        difficulty: 1 for trivial polling/extraction, monitors and
        routine checks, 2 (the workhorse) for general work, 3 only for
        genuinely hard reasoning. Which provider serves a level is
        automatic (flat-rate default with paid failover) — never a
        spawn-time concern. IMPORTANT — periodic and wait_for_event
        monitors are capped at the server's monitor_max_model_level
        (default 1). Requesting a higher level for a monitor will be
        silently clamped down; use level 1 for all routine monitoring.
        For hard tasks use kind="task" (one-shot, uncapped) instead.
        If a spawn errors with an API key message, retry at level 2
        (keyless) and tell the user the key could not be found by the
        server's config file — do NOT claim the key is missing outright:
        you cannot inspect the environment or secrets to confirm, and the
        key may be set in a location the server does not read.
        Recommend the operator verify the `llmio.api_key` field in the
        server's JSON config file.
        interval_seconds (minimum applies), max_runs, and
        auto_stop_no_change_runs are for kind="periodic" only.

        anchor_time (kind="periodic" only, optional) pins recurrences to an
        absolute wall-clock time instead of "spawn time + interval". Accepts
        "HH:MM" or "HH:MM:SS", optionally followed by an IANA timezone, e.g.
        "09:00", "09:00:00 UTC", or "09:00 Europe/Paris" (default timezone
        UTC). With interval_seconds=86400 and anchor_time="09:00" the monitor
        fires every day at 09:00 UTC; the next fire is computed as the next
        occurrence of that time-of-day phase-aligned to interval_seconds, so
        the schedule does not drift. The first run still fires immediately at
        spawn; the anchor governs every subsequent run. When omitted, the
        legacy relative-interval behaviour is unchanged. DST: for whole-day
        intervals the local time-of-day is held constant across transitions.
        auto_stop_no_change_runs overrides the global
        subsessions.auto_stop_no_change_runs auto-stop threshold for
        this monitor only (must be an integer >= 1). For a long-lived
        ticket monitor that naturally progresses over days (e.g. waiting
        on human review or CI), pass a higher value such as 50 so it does
        not auto-stop after the default 3 consecutive NO_CHANGE runs.

        dedup_key is for kind="user_chat", kind="periodic", and
        kind="wait_for_event": a short,
        stable string that identifies a known issue or ticket (e.g. the
        exact error message prefix, like "asyncio.run() cannot be called",
        or a ticket id like "5f1c"). When set and a subsession with the
        same dedup_key is already active, no new subsession is created —
        the existing id is returned instead. Use this to prevent duplicate
        side-chats for a single root cause (e.g. a process-wide
        asyncio.run crash affecting many ticket monitors) and duplicate
        periodic monitors for the same ticket. For monitors, pass the
        ticket id returned by the filing endpoint as dedup_key. Always
        check list_subsessions first to see what is already running.

        depends_on_ticket_id is for kind="periodic" and
        kind="wait_for_event": the ticket id of a pre-requisite ticket
        that must be resolved before this monitor can make progress (e.g.
        this monitor is watching a migration ticket that cannot land until
        a root-cause ticket in another repo is fixed). When the
        pre-requisite ticket's monitor closes without the pre-requisite
        reaching a terminal state, this monitor is automatically paused
        with a clear status message and resumes once the pre-requisite is
        resolved or you resume it manually with message_subsession.

        run_timeout_seconds (seconds, optional) overrides the global
        subsessions.run_timeout_seconds per-run timeout (default 600 s)
        for this subsession's agent turns — declare a longer budget for
        long batch work (e.g. run_timeout_seconds=1800 for a 20-minute
        search batch; up to subsessions.max_run_timeout_seconds, default
        3600 s — requests above the cap are clamped to it). A turn that
        exceeds its budget is failed and is NOT retried, so size it to
        the longest single step of the job.

        The subsession runs in the background; you will receive its
        summary in this conversation when it closes. Use
        message_subsession to steer it while it runs.
        """
        try:
            kind_enum = SubsessionKind(kind)
        except ValueError:
            return f"Unknown kind {kind!r} — expected one of: {_KIND_VALUES}."
        if env.conversation_store.is_session_closed(ctx.owner_session_id):
            return "This session is closed — no new subsessions can be started."

        # Reject wait_for_event spawns without a dedup_key synchronously —
        # the ticket_id is required for event filtering and cannot be
        # reliably extracted from the instructions alone.
        if kind_enum is SubsessionKind.WAIT_FOR_EVENT and not dedup_key:
            return (
                "wait_for_event subsessions require a dedup_key "
                "(the ticket id) — pass the ticket id returned by the "
                "filing endpoint as dedup_key.  Without it the monitor "
                "cannot filter incoming events and will fail to start."
            )

        # Periodic/monitor sibling spawning and forbidden-kind pre-check.
        # When the spawning agent is a periodic or wait_for_event subsession:
        #   - ALLOWED: task (remediation) and user_chat (escalation) spawn
        #     as SIBLINGS attached to the holding parent conversation, not
        #     nested under the monitor itself.
        #   - FORBIDDEN: periodic, wait_for_event (nested monitors —
        #     runaway risk) and on_close (no meaningful use case from a
        #     monitor).
        #   - Forbidden attempts are rejected silently (logged, no
        #     operator-facing escalation).
        effective_parent_id = ctx.subsession_id
        effective_depth = ctx.depth + 1
        if ctx.subsession_id is not None:
            agent_info = env.registry.get(ctx.subsession_id)
            if agent_info is not None and agent_info.kind in (
                SubsessionKind.PERIODIC,
                SubsessionKind.WAIT_FOR_EVENT,
            ):
                if kind_enum in (
                    SubsessionKind.PERIODIC,
                    SubsessionKind.WAIT_FOR_EVENT,
                    SubsessionKind.ON_CLOSE,
                ):
                    logger.warning(
                        "%s subsession %s attempted forbidden spawn "
                        "kind=%s — rejected silently.",
                        agent_info.kind.value,
                        ctx.subsession_id,
                        kind,
                    )
                    return (
                        f"Monitors cannot spawn {kind} subsessions. "
                        "Use 'task' for remediation or 'user_chat' for "
                        "escalation instead."
                    )
                # Sibling spawn: attach to the periodic's parent at the
                # periodic's own depth (peer, not child).
                effective_parent_id = agent_info.parent_id
                effective_depth = agent_info.depth

        # Operator decision panels are bound to the TICKET they are about,
        # not to whatever key the agent chose: derive the ticket id from the
        # key/title/instructions and refuse a second open panel for it.
        # 2026-09-08: the 4-hourly gate drain used run-scoped keys
        # (``0d29-run-20260908T0745Z``) and re-opened every still-gated
        # ticket's panel each run — 14 panels waiting, several per ticket.
        # The later context is appended to the existing panel instead so the
        # operator keeps ONE live chat per decision.
        if kind_enum is SubsessionKind.USER_CHAT:
            ticket_match = TICKET_ID_RE.search(
                f"{dedup_key or ''}\n{title}\n{instructions}"
            )
            if ticket_match is not None:
                ticket_id = ticket_match.group(0)
                existing_panel = env.registry.is_dedup_key_active(
                    ticket_id
                ) or env.registry.find_active_user_chat_by_ticket_id(ticket_id)
                if existing_panel is not None:
                    env.registry.enqueue_message(
                        existing_panel,
                        "parent",
                        f"[A later run re-raised this decision ({title}). "
                        f"Updated context follows; if it changes the "
                        f"recommendation, say so in one line.]\n"
                        f"{instructions[:2000]}",
                    )
                    return (
                        f"Deduplicated: the operator already has an open decision "
                        f"panel for ticket {ticket_id} ({existing_panel}); your "
                        f"context was appended to it. Do NOT open another panel "
                        f"for this ticket and do not post another ESCALATED "
                        f"comment — the existing chat is the live channel."
                    )
                dedup_key = ticket_id

        # Check whether a dedup hit is expected before calling
        # spawn_subsession — after a fresh create the new record
        # always matches its own dedup_key, so a post-hoc check cannot
        # tell whether the spawn was fresh or deduplicated.
        was_dedup = False
        if dedup_key is not None:
            was_dedup = env.registry.is_dedup_key_active(dedup_key) is not None
            if not was_dedup and kind_enum in (
                SubsessionKind.PERIODIC,
                SubsessionKind.WAIT_FOR_EVENT,
            ):
                was_dedup = (
                    env.registry.find_active_periodic_by_ticket_id(dedup_key)
                    is not None
                )

        # Pre-populate the checkpoint with ticket_id for ticket monitors
        # (periodic and event-driven) — the dedup_key is always the
        # ticket id for monitors, so writing it into the checkpoint at
        # spawn time activates the CI-verification guard from the first
        # run and prevents the monitor from closing before it verifies
        # CI workflow results.
        checkpoint: dict[str, object] | None = None
        if dedup_key is not None and kind_enum in (
            SubsessionKind.PERIODIC,
            SubsessionKind.WAIT_FOR_EVENT,
        ):
            # --- Terminal-monitor guard ---------------------------------
            # A prior monitor may already have tracked this ticket to
            # completion (ticket_terminal / completed close_reason).  That
            # alone is NOT a reason to refuse: a ticket can come back to
            # life after its monitor closed (fingerprint reset +
            # resume-blocked, a re-opened epic, a sendback), and a closed
            # subsession cannot be messaged or resumed — so refusing here
            # made such tickets impossible to re-monitor (observed
            # 2026-08-28 on 20260827T125543Z-…-5293).  The live board
            # state decides: DONE/CLOSED refuses below regardless of
            # history; any other state allows a fresh monitor.  Only when
            # the board cannot be consulted does the terminal report stand
            # in as the guard.
            has_terminal_report = env.registry.has_terminal_report_for_ticket(dedup_key)
            board_state_known = False

            # Verify the ticket exists on the board before spawning the
            # monitor — a monitor for a stale/paraphrased ticket ID would
            # waste agent turns before auto-pausing, then the watcher
            # would poll 404s indefinitely.
            direct_repo = getattr(env.settings, "direct_repo", None)
            if direct_repo is not None and getattr(direct_repo, "enabled", False):
                board_url = getattr(direct_repo, "board_api_base_url", "")
                if board_url:
                    try:
                        ticket_url = f"{board_url.rstrip('/')}/tickets/{dedup_key}"
                        async with httpx.AsyncClient(
                            timeout=httpx.Timeout(10.0)
                        ) as client:
                            response = await client.get(ticket_url)
                            if response.status_code == 404:
                                logger.warning(
                                    "spawn_subsession_tool: ticket %r not "
                                    "found (404) — refusing to spawn "
                                    "monitor.",
                                    dedup_key,
                                )
                                return (
                                    f"Cannot spawn monitor for ticket "
                                    f"'{dedup_key}': ticket not found "
                                    f"(404) on the board — the ID may be "
                                    f"paraphrased or stale.  Verify the "
                                    f"ticket ID against the board ticket "
                                    f"list before retrying."
                                )
                            # --- Terminal-state guard ---------------------
                            # If the ticket is already CLOSED or DONE
                            # on the board, refuse to spawn a monitor —
                            # the ticket's work is already complete.
                            if response.status_code == 200:
                                try:
                                    data = response.json()
                                except Exception:
                                    data = {}
                                ticket_state = (
                                    data.get("state", "")
                                    if isinstance(data, dict)
                                    else ""
                                )
                                board_state_known = bool(ticket_state)
                                if isinstance(ticket_state, str) and (
                                    ticket_state.upper() == "DONE"
                                    or ticket_state.upper() == "CLOSED"
                                ):
                                    logger.info(
                                        "spawn_subsession_tool: ticket %r "
                                        "is already %r — refusing to "
                                        "spawn monitor.",
                                        dedup_key,
                                        ticket_state,
                                    )
                                    return (
                                        f"Cannot spawn monitor for ticket "
                                        f"'{dedup_key}': the ticket is "
                                        f"already in '{ticket_state}' "
                                        f"state on the board.  No "
                                        f"monitoring needed — the ticket's "
                                        f"work is already complete."
                                    )
                            # Non-2xx non-404: log but allow the spawn —
                            # the board may be temporarily unhealthy and
                            # we don't want to block all monitor spawns.
                            if response.status_code >= 400:
                                logger.warning(
                                    "spawn_subsession_tool: board returned "
                                    "%d for ticket %r — allowing spawn "
                                    "but ticket may be unreachable.",
                                    response.status_code,
                                    dedup_key,
                                )
                    except httpx.TimeoutException, httpx.ConnectError, OSError:
                        # Board unreachable — allow the spawn to proceed;
                        # the watcher will catch repeated 404s later.
                        logger.warning(
                            "spawn_subsession_tool: board unreachable "
                            "when verifying ticket %r — allowing spawn.",
                            dedup_key,
                        )
                    except Exception:
                        logger.exception(
                            "spawn_subsession_tool: unexpected error "
                            "verifying ticket %r — allowing spawn.",
                            dedup_key,
                        )
            if has_terminal_report:
                if not board_state_known:
                    logger.info(
                        "spawn_subsession_tool: ticket %r has a terminal "
                        "monitor report and the board state is unknown — "
                        "refusing redundant spawn.",
                        dedup_key,
                    )
                    return (
                        f"Cannot spawn monitor for ticket '{dedup_key}': "
                        f"a previous monitor already tracked this ticket to "
                        f"completion and the board could not be consulted "
                        f"to confirm it is active again.  Use check_monitor "
                        f"or list_subsessions to review the existing "
                        f"monitor's summary, verify the ticket state with "
                        f"component_request GET /tickets/{{id}}, then retry."
                    )
                logger.info(
                    "spawn_subsession_tool: ticket %r has a terminal monitor "
                    "report but is active again on the board — allowing a "
                    "fresh monitor.",
                    dedup_key,
                )
            checkpoint = {"ticket_id": dedup_key}

        try:
            sub_id = spawn_subsession(
                env=env,
                kind=kind_enum,
                owner_session_id=ctx.owner_session_id,
                parent_id=effective_parent_id,
                depth=effective_depth,
                title=title,
                prompt=instructions,
                model_level=(
                    model_level if model_level is not None else _default_child_level()
                ),
                interval_seconds=interval_seconds,
                anchor_time=anchor_time,
                include_previous_result=include_previous_result,
                max_runs=max_runs,
                auto_stop_no_change_runs=auto_stop_no_change_runs,
                inherit_context=inherit_context,
                dedup_key=dedup_key,
                depends_on_ticket_id=depends_on_ticket_id,
                run_timeout_seconds=run_timeout_seconds,
                checkpoint=checkpoint,
                event_timeout_seconds=(
                    env.settings.subsessions.event_driven_timeout_seconds
                    if kind_enum is SubsessionKind.WAIT_FOR_EVENT
                    else None
                ),
            )
        except SubsessionCapacityError as exc:
            return (
                f"Could not start the subsession: {exc}\n"
                "The subsession pool is full, so no new monitor can start "
                "right now. To work around this, either:\n"
                "  1. call list_subsessions and close or pause idle/resolved "
                "monitors (especially ones reporting no change for many "
                "cycles) to free a slot, then retry;\n"
                "  2. poll the ticket/subject manually in this conversation "
                "instead of starting a monitor;\n"
                "  3. retry later once an active monitor closes on its own.\n"
                "Do NOT retry in a tight loop — the pool will not free itself."
            )
        except (
            SubsessionDepthError,
            SubsessionIntervalError,
            SubsessionAnchorError,
            SubsessionLevelError,
            SubsessionNoChangeThresholdError,
            SubsessionPeriodicSpawnError,
            SubsessionWaitForEventSpawnError,
            SubsessionUserChatSpawnError,
        ) as exc:
            return f"Could not start the subsession: {exc}"
        if sub_id == SLOT_BUDGET_QUEUED:
            return (
                "The monitor request has been queued: this conversation is "
                "at its monitor slot budget and every slot is occupied by "
                "an active monitor. The monitor will start automatically "
                "as soon as one of the current monitors closes and frees a "
                "slot. Do NOT retry the request in a loop — retrying only "
                "adds duplicate queue entries."
            )
        if was_dedup:
            return (
                f"Deduplicated: an active subsession for key "
                f"'{dedup_key}' already exists ({sub_id}) — returning "
                f"the existing id instead of spawning a duplicate."
            )
        return f"Started {kind} subsession {sub_id} ('{title}')."

    spawn_subsession_tool.__name__ = "spawn_subsession"
    spawn_subsession_tool.__qualname__ = "spawn_subsession"

    async def message_subsession(
        subsession_id: str,
        text: str = "",
        message: str = "",
        content: str = "",
        body: str = "",
    ) -> str:
        """Send a steering message to one of your running subsessions.

        The subsession sees the message at its next turn boundary (after
        its current step finishes) — use this to refine instructions,
        add context, or redirect work without restarting it. Only
        subsessions started from this conversation (or their
        descendants) can be messaged.

        Args:
            subsession_id: The subsession to message (full id or the
                8-char prefix ``list_subsessions`` shows).
            text: The message.
            message: Alias of ``text``.
            content: Alias of ``text``.
            body: Alias of ``text``. The claude_sdk schema check rejected
                ``message=``/``content=``/``body=`` before the body ran, so
                all four board-gates-drain updates of 2026-10-22 15:55Z were
                lost (correlation 9a692be1…).

        """
        supplied = [t for t in (text, message, content, body) if t.strip()]
        if len(set(supplied)) > 1:
            return "Error: text and its aliases disagree; pass only one of them."
        text = supplied[0] if supplied else text
        resolved = _resolve_subsession_id(env, ctx, subsession_id)
        if resolved is None:
            return f"No subsession {subsession_id!r} in this conversation's tree."
        if env.registry.enqueue_message(resolved, "parent", text):
            return (
                f"Message queued for subsession {subsession_id} — it will "
                "be seen when its current step finishes."
            )
        return f"Subsession {subsession_id} is no longer active."

    async def close_subsession(subsession_id: str, reason: str | None = None) -> str:
        """Close one of your running subsessions from the outside.

        The subsession's worker is cancelled and a best-effort summary
        (its last reported state) is still delivered back to this
        conversation. Prefer letting a subsession finish on its own —
        use this when its work is no longer needed or it is stuck.
        """
        resolved = _resolve_subsession_id(env, ctx, subsession_id)
        if resolved is None:
            return f"No subsession {subsession_id!r} in this conversation's tree."
        closed = env.registry.cancel_and_close(
            resolved,
            reason=reason or "closed by parent",
            closed_by="parent",
        )
        if closed is None:
            return f"Subsession {subsession_id} is already closed."
        await env.delivery.deliver_summary(
            closed, closed.summary or "", closed.close_reason or "closed"
        )
        return f"Closed subsession {subsession_id}. Summary: {closed.summary}"

    async def list_subsessions() -> str:
        """List this conversation's subsessions (yours and their children).

        Returns one line per subsession: id, kind, status, model level,
        title, and scheduling info for periodic ones. Use it to check on
        running work before spawning duplicates.
        """
        if ctx.subsession_id is None:
            infos = env.registry.list_for_owner(ctx.owner_session_id)
        else:
            infos = env.registry.list_descendants(ctx.subsession_id)
        if not infos:
            return "No subsessions in this conversation."
        return "\n".join(_format_info(info) for info in infos)

    async def check_monitor(ticket_id: str) -> str:
        """Check whether an active or terminal monitor exists for a ticket.

        Returns a JSON object with ``active`` (bool), ``terminal_report``
        (bool — a prior monitor already tracked this ticket to completion),
        and, when an active monitor is found, its ``subsession_id``,
        ``kind``, ``status``, and ``title``.  Use this before claiming a
        tracker is running — do NOT assert "tracking is active" without
        calling this tool first.  ``terminal_report`` alone does not
        forbid a new monitor: if the ticket is active again on the board
        (e.g. resumed after a block), spawn_subsession accepts a fresh
        monitor; it refuses only while the board reports DONE/CLOSED or
        cannot be consulted.

        Searches both checkpoint-based matches (a monitor whose
        checkpoint records the ticket id) and dedup-key matches (a
        monitor spawned with the ticket id as dedup_key).
        """
        import json

        # Check checkpoint-based match (PERIODIC / WAIT_FOR_EVENT).
        sub_id = env.registry.find_active_periodic_by_ticket_id(ticket_id)
        # Also check dedup-key match (any kind with ticket_id as dedup_key).
        if sub_id is None:
            sub_id = env.registry.is_dedup_key_active(ticket_id)
        if sub_id is None:
            terminal = env.registry.has_terminal_report_for_ticket(ticket_id)
            return json.dumps(
                {
                    "active": False,
                    "ticket_id": ticket_id,
                    "terminal_report": terminal,
                }
            )
        info = env.registry.get(sub_id)
        if info is None:
            terminal = env.registry.has_terminal_report_for_ticket(ticket_id)
            return json.dumps(
                {
                    "active": False,
                    "ticket_id": ticket_id,
                    "terminal_report": terminal,
                }
            )
        return json.dumps(
            {
                "active": True,
                "ticket_id": ticket_id,
                "subsession_id": info.id,
                "kind": info.kind.value,
                "status": info.status.value,
                "title": info.title,
                "terminal_report": False,
            }
        )

    return [
        spawn_subsession_tool,
        message_subsession,
        close_subsession,
        list_subsessions,
        check_monitor,
    ]


def _format_info(info: SubsessionInfo) -> str:
    """Render one ``list_subsessions`` line for *info*."""
    indent = "  " * max(0, info.depth - 1)
    parts = [
        f"{indent}{info.id[:8]}",
        f"[{info.kind.value}]",
        info.status.value,
        f"L{info.model_level}",
        f"'{info.title}'",
    ]
    if info.kind is SubsessionKind.PERIODIC and info.interval_seconds:
        parts.append(f"every {info.interval_seconds:.0f}s, {info.runs} runs")
        if info.status in ACTIVE_STATUSES and info.next_run_at:
            wait = max(0.0, info.next_run_at - time.time())
            parts.append(f"next in {wait:.0f}s")
    age = time.time() - info.last_activity_at
    parts.append(f"active {age:.0f}s ago")
    return " ".join(parts)
