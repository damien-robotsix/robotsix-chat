"""Agent tool factory for the subsession system.

``build_subsession_tools`` returns the tool callables an agent gets,
depending on where it sits in the tree:

* **Spawn/steer/close/list tools** — for the main chat agent (depth 0)
  and any subsession agent whose children would still be within the
  configured ``max_depth``.
* **``complete_subsession``** — only for subsession agents (a
  :class:`~robotsix_chat.subsessions.worker.CloseState` is supplied);
  lets the agent end its own subsession with a summary.

All identity (owner session, own subsession id, depth) is captured
**lexically** in the closures — tool calls cross the claude_sdk/MCP
boundary where ambient context does not survive.
"""

from __future__ import annotations

import logging
from typing import Any

from .models import (
    SubsessionCapacityError,
    SubsessionDepthError,
    SubsessionKind,
    SubsessionLevelError,
)
from .registry import SubsessionRegistry
from .spawn_control_tools import _build_spawn_and_control_tools
from .worker import CloseState, SubsessionContext, SubsessionEnv, spawn_subsession

logger = logging.getLogger(__name__)


def build_subsession_tools(
    env: SubsessionEnv,
    *,
    ctx: SubsessionContext,
    close_state: CloseState | None = None,
) -> list[Any]:
    """Return the subsession tools for an agent at *ctx*'s tree position.

    *close_state* is the worker-shared close holder — pass it for
    subsession agents (enables ``complete_subsession``); the main chat
    agent passes ``None`` and gets no self-close tool.
    """
    tools: list[Any] = []
    cfg = env.settings.subsessions

    if ctx.depth < cfg.max_depth:
        tools.extend(_build_spawn_and_control_tools(env, ctx))
    if close_state is not None and ctx.subsession_id is not None:
        tools.append(
            _build_complete_tool(
                close_state, ctx.subsession_id, env.registry, env.delivery
            )
        )
        tools.append(_build_set_checkpoint_tool(ctx.subsession_id, env.registry))
        tools.append(
            _build_self_update_tool(
                ctx.subsession_id, env.registry, env.settings.subsessions
            )
        )
        tools.append(
            _build_spawn_continuation_tool(env, ctx.subsession_id, close_state)
        )
    return tools


def _build_complete_tool(
    close_state: CloseState,
    sub_id: str,
    registry: SubsessionRegistry,
    delivery: Any,
) -> Any:
    """Build the self-close tool bound to *close_state*."""

    async def complete_subsession(summary: str) -> str:
        """Close THIS subsession and report summary to whoever started it.

        Call it when your work is finished (task), when the discussion
        with the user has reached a conclusion (user_chat), or when the
        monitored condition has reached a terminal state (periodic — do
        not keep re-reporting a finished state). summary must be a
        concise, self-contained account of the outcome — it is the only
        thing your parent conversation is guaranteed to see. The
        subsession ends after your current reply.

        The summary will be shown directly to a human operator — write
        in plain, user-facing language.  Omit internal technical details:
        block IDs, event numbers, state machine transitions, spawn
        counters, internal timeout values, stack traces, or raw API
        response fragments.  State the actionable conclusion first (what
        happened in one sentence), then any supporting detail the
        operator needs to act.  For example, instead of "event 35
        triggered stall guard after spawn counter reset at block a3f2,"
        write "Publishing workflow stalled because the ticket scope was
        too broad — suggest splitting into a canary-only ticket."

        The close is persisted to disk immediately so the subsession is
        not re-loaded after a restart — always call this BEFORE any
        action that might kill the process (e.g. a self-restart).
        """
        info = registry.get(sub_id)
        if info is None or not info.is_active:
            return (
                f"Error: subsession {sub_id} is no longer active — its tree "
                "record may have been lost. Cannot complete."
            )

        # -- minimum-runs guard: prevent one-and-done monitors ---------
        # Periodic ticket monitors must complete at least one run before
        # they are allowed to self-close.  Without this guard a monitor
        # that detects a transient milestone (e.g. a PR merge) on its
        # very first tick calls complete_subsession and exits before it
        # ever verifies CI results — the user then finds no monitor
        # running and misses downstream failures.
        if (
            info.kind == SubsessionKind.PERIODIC
            and info.checkpoint
            and "ticket_id" in info.checkpoint
            and info.runs < 1
        ):
            return (
                "REJECTED: minimum runs not met.  This periodic monitor "
                "has not completed any runs yet — it must observe at "
                "least one full tick before calling complete_subsession, "
                "to ensure the monitored condition is genuinely terminal "
                "and not a transient milestone.  Continue monitoring: "
                "reply NO_CHANGE if the ticket state has not changed "
                "since the last run, or report the current state if it "
                "has changed.  Call complete_subsession on a subsequent "
                "run once the terminal condition is confirmed."
            )

        # -- loop guard: require CI workflow verification for ticket monitors --
        if (
            info.kind == SubsessionKind.PERIODIC
            and info.checkpoint
            and "ticket_id" in info.checkpoint
        ):
            summary_lower = summary.lower()
            has_ci_evidence = (
                "ci workflow" in summary_lower
                or "workflow run" in summary_lower
                or "pipeline" in summary_lower
                or "github actions" in summary_lower
                or "publish" in summary_lower
                or "deploy workflow" in summary_lower
                or "could not be verified" in summary_lower
            )
            if not has_ci_evidence:
                return (
                    "REJECTED: CI workflow verification required.  This periodic "
                    "monitor is watching a ticket (checkpoint.ticket_id is set).  "
                    "Before calling complete_subsession you MUST verify the most "
                    "recent CI workflow run for the affected pipeline (e.g. the "
                    "'Publish Docker image' workflow or the repo's primary deploy "
                    "workflow).  Use the check_workflow_run tool (or the GitHub "
                    "Actions API via component_request) to fetch the latest run "
                    "status.  Your summary MUST include the workflow verification "
                    "result — either 'CI workflow passed', 'CI workflow failed: "
                    "<details>', or 'CI workflow status could not be verified'.  "
                    "Then call complete_subsession again with the updated summary."
                )

        # Persist the closed state immediately so the subsession is not
        # re-loaded on restart.  The return value is intentionally ignored:
        # the pre-check guarantees success (info is active), and the worker's
        # post-turn check calls mark_closed again (idempotent — returns None
        # for an already-closed subsession) and handles delivery.
        registry.mark_closed(
            sub_id, summary=summary, reason="completed", closed_by="agent"
        )
        # Deliver the summary immediately from within the tool so that
        # even if an external close (HTTP endpoint) cancels the worker
        # before it can deliver, the parent conversation still receives
        # the outcome.  The worker skips its own delivery when this flag
        # is set, avoiding a duplicate reaction turn.
        close_state.requested = True
        close_state.summary = summary
        close_state.delivery_done = True
        # Fire-and-forget: errors are logged inside deliver_summary,
        # never surfaced to the agent.
        await delivery.deliver_summary(info, summary, "completed")
        return (
            "Close requested — this subsession will end after the current "
            "reply and the summary will be delivered."
        )

    return complete_subsession


def _build_set_checkpoint_tool(sub_id: str, registry: SubsessionRegistry) -> Any:
    """Build the checkpoint-update tool bound to *sub_id*."""

    async def set_checkpoint(data: dict[str, object]) -> str:
        """Update this subsession's checkpoint with arbitrary key/value data.

        The checkpoint persists across restarts — use it to store state
        that recovery needs: monitored ticket id, last-known ticket state,
        completion criteria, consecutive-failure counters, etc.  All keys
        must be strings; values can be strings, numbers, bools, lists, or
        nested dicts.  Pass an empty dict to clear the checkpoint.

        Only the most recent call's data is kept — each call REPLACES the
        entire checkpoint, so include ALL the fields you want to keep.
        Exceptions (system-owned keys are preserved automatically even
        when omitted): for ``wait_for_event`` monitors the ``ticket_id``
        key, and for ``periodic`` monitors the ``auto_stop_no_change_runs``
        override.  All other keys are replaced wholesale.
        """
        if not isinstance(data, dict):
            return "set_checkpoint: data must be a dict of string keys."
        cleaned: dict[str, object] = {}
        for k, v in data.items():
            if not isinstance(k, str):
                return f"set_checkpoint: key {k!r} is not a string."
            cleaned[str(k)] = v
        ok = registry.update_checkpoint(sub_id, cleaned or None)
        if not ok:
            return "set_checkpoint: this subsession is no longer active."
        return f"Checkpoint updated ({len(cleaned)} keys)."

    return set_checkpoint


def _build_spawn_continuation_tool(
    env: SubsessionEnv,
    sub_id: str,
    close_state: CloseState,
) -> Any:
    """Build the ``spawn_continuation`` tool bound to *sub_id*.

    Returns a callable that lets a subsession agent re-launch itself as a
    fresh TASK subsession carrying a continuation cursor, then close the
    current subsession.  This is the escape hatch for long-running batch
    operations (ticket triage, remediation sweeps) that would otherwise
    exhaust their run budget — the agent checkpoints its progress,
    spawns a sibling continuation, and exits.
    """

    async def spawn_continuation(
        summary: str,
        resume_instructions: str,
    ) -> str:
        """Close this subsession and spawn a sibling continuation.

        Use this when you have processed a batch of work but cannot
        finish the full backlog within your run budget — it checkpoints
        your progress and re-launches the task so the next subsession
        picks up where you left off.

        summary is a concise, self-contained account of what was
        accomplished so far (delivered to the parent conversation).
        resume_instructions tells the continuation agent exactly where
        to resume — be specific: "continue listing tickets from
        ticket ID X", "resume triage at page 3", etc.  The continuation
        receives your original instructions PLUS this context.

        After this call the current subsession closes immediately and
        its worker stops.  The new subsession starts as a sibling (same
        parent, same tree depth) with the same title and model level.
        Your checkpoint data (set via set_checkpoint) is carried forward
        automatically.
        """
        registry = env.registry
        info = registry.get(sub_id)
        if info is None or not info.is_active:
            return (
                "spawn_continuation: this subsession is no longer active — "
                "cannot spawn a continuation."
            )

        # -- build continuation prompt --------------------------------
        # Preserve the original prompt (stripped of any retry-notice
        # prefix that the worker loop may have prepended) so the
        # continuation starts from the real instructions, not a
        # retry-error preamble.
        original_prompt: str = info.prompt
        retry_marker = "[RETRY "
        if retry_marker in original_prompt:
            original_prompt = original_prompt.split("]\n\n", 1)[-1]

        continuation_prompt = (
            f"{original_prompt}\n\n"
            f"=== CONTINUATION CONTEXT ===\n"
            f"This subsession is a continuation of a prior run "
            f"({sub_id}) that processed a batch but did not finish.  "
            f"The prior run's summary:\n{summary}\n\n"
            f"Resume instructions:\n{resume_instructions}\n\n"
            f"IMPORTANT: Do NOT re-process work that was already "
            f"completed.  Start from the point described in the "
            f"resume instructions above."
        )

        # -- close current subsession BEFORE spawning the continuation,
        #    so any dedup_key the current subsession holds does not
        #    collide with the new spawn.
        registry.mark_closed(
            sub_id, summary=summary, reason="continued", closed_by="agent"
        )
        close_state.requested = True
        close_state.summary = summary
        close_state.delivery_done = True
        # Fire-and-forget delivery (errors are logged, never surfaced).
        await env.delivery.deliver_summary(info, summary, "continued")

        # -- spawn the continuation as a sibling (same parent + depth)
        try:
            new_id = spawn_subsession(
                env=env,
                kind=SubsessionKind.TASK,
                owner_session_id=info.owner_session_id,
                parent_id=info.parent_id,
                depth=info.depth,
                title=info.title,
                prompt=continuation_prompt,
                model_level=info.model_level,
                checkpoint=info.checkpoint,
            )
        except (
            SubsessionCapacityError,
            SubsessionDepthError,
            SubsessionLevelError,
        ) as exc:
            return (
                f"spawn_continuation: this subsession is closed but the "
                f"continuation could not be spawned: {exc}\n"
                f"The parent conversation will receive the summary — "
                f"the operator can manually re-launch from the checkpoint."
            )

        return (
            f"Continuation spawned as subsession {new_id} — "
            f"this subsession ({sub_id}) is now closed.  "
            f"The new subsession will pick up from the resume point above."
        )

    return spawn_continuation


def _build_self_update_tool(
    sub_id: str,
    registry: SubsessionRegistry,
    cfg: Any,
) -> Any:
    """Build the self-update tool for periodic subsessions."""
    min_interval = cfg.min_interval_seconds

    async def self_update_subsession(
        instructions: str | None = None,
        interval_seconds: float | None = None,
        max_runs: int | None = None,
    ) -> str:
        info = registry.get(sub_id)
        if info is None or not info.is_active:
            return f"self_update_subsession: subsession {sub_id} is not active."
        if info.kind is not SubsessionKind.PERIODIC:
            return (
                "self_update_subsession: only periodic subsessions can "
                "self-update — this subsession is kind "
                f"'{info.kind.value}'."
            )

        changed: list[str] = []

        if instructions is not None:
            if not isinstance(instructions, str):
                return "self_update_subsession: instructions must be a string."
            if len(instructions) > 8000:
                return (
                    "self_update_subsession: instructions too long "
                    f"({len(instructions)} chars, max 8000)."
                )
            changed.append("instructions")

        if interval_seconds is not None:
            if not isinstance(interval_seconds, (int, float)):
                return "self_update_subsession: interval_seconds must be a number."
            if interval_seconds < min_interval:
                return (
                    "self_update_subsession: interval_seconds must be "
                    f">= {min_interval}s (got {interval_seconds})."
                )
            changed.append("interval")

        if max_runs is not None:
            if not isinstance(max_runs, int):
                return "self_update_subsession: max_runs must be an integer."
            if max_runs < 0:
                return "self_update_subsession: max_runs must be >= 0."
            changed.append("max_runs")

        if not changed:
            return (
                "self_update_subsession: no fields to update — pass at "
                "least one of instructions, interval_seconds, or max_runs."
            )

        ok = registry.update_periodic_config(
            sub_id,
            prompt=instructions if instructions is not None else None,
            interval_seconds=interval_seconds,
            max_runs=max_runs,
        )
        if not ok:
            return (
                "self_update_subsession: update failed — subsession may "
                "have closed between the guard check and the write."
            )

        fields = ", ".join(changed)
        return f"Self-update applied: changed {fields}.  Effective next tick."

    self_update_subsession.__doc__ = (
        "Update THIS periodic subsession's own run configuration.\n"  # nosec B608
        "\n"
        "Call this to change what a periodic monitor does or how often it\n"
        "runs — the natural alternative to spawning a new periodic child\n"
        "(which is not allowed from within a periodic context).  Changes\n"
        "take effect on the next scheduled tick.\n"
        "\n"
        "instructions: rewrite or extend the instruction text this\n"
        "  subsession executes each tick — e.g. add a second ticket id to\n"
        "  watch, change the terminal-state criteria.  Must not exceed\n"
        "  8000 characters.  Omit (or pass None) to leave unchanged.\n"
        "interval_seconds: change the polling interval (minimum "
        f"{min_interval}s applies).  Omit (or pass None) to leave "
        "unchanged.\n"
        "max_runs: adjust the remaining max-run cap.  Pass None to remove\n"
        "  the cap entirely.  The run counter is NEVER reset — self-update\n"
        "  cannot bypass max-run limits.\n"
        "\n"
        "Only works from within a periodic subsession.  Returns a\n"
        "confirmation string listing which fields were changed.\n"
    )

    return self_update_subsession
