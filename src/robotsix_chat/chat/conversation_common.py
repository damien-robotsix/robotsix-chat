"""Shared data model and pure helpers for conversation tracking.

Holds the :class:`Session` / :class:`_OwnerState` dataclasses plus the pure
helper functions (owner canonicalisation, title derivation, turn/action
parsing, owner merging) shared by :mod:`robotsix_chat.chat.conversation`
(the in-memory store) and :mod:`robotsix_chat.chat.conversation_serializer`
(on-disk persistence).  Keeping them in their own module lets the two consumer
modules depend on a shared core instead of importing each other cyclically.
"""

from __future__ import annotations

from collections import OrderedDict
from dataclasses import dataclass, field

# A single exchanged turn: ``(user_message, assistant_reply)``.
Turn = tuple[str, str]

# Default title for a freshly-created session.
_DEFAULT_TITLE = "New chat"

# Max characters for auto-derived titles (first user message, truncated).
_MAX_TITLE_CHARS = 60

# The one and only human owner.  Single-user deployment: every browser is the
# same person, so every non-reserved owner id normalises to this.
OPERATOR_OWNER = "operator"

# Reserved owner id for scheduler-created periodic sessions. It keeps its own
# pool — the scheduler creates its sessions, the UI lists them separately.
# MUST match ``PERIODIC_OWNER`` in ``robotsix_chat/periodic/scheduler.py``
# (duplicated rather than imported to keep this module free of a
# periodic → conversation import cycle).
_PERIODIC_OWNER = "periodic"


def canonical_owner_id(owner_id: str) -> str:
    """Return the owner pool *owner_id* belongs to.

    The reserved periodic owner is returned unchanged; everything else — any
    client-supplied id, however it was minted — collapses to
    :data:`OPERATOR_OWNER`.  This is what makes the session list identical
    from every access point.
    """
    if owner_id == _PERIODIC_OWNER:
        return owner_id
    return OPERATOR_OWNER


def _derive_title(first_user_message: str) -> str:
    """Derive a session title from the first user message.

    Collapses whitespace, truncates to ~60 chars.
    """
    single_line = " ".join(first_user_message.split())
    if len(single_line) <= _MAX_TITLE_CHARS:
        return single_line
    return single_line[:_MAX_TITLE_CHARS].rstrip() + "\u2026"


def _parse_turns(turns_raw: object, max_history_turns: int) -> list[Turn]:
    """Parse raw turns list and enforce max history truncation."""
    turns: list[Turn] = []
    if isinstance(turns_raw, list):
        for t in turns_raw:
            if isinstance(t, list) and len(t) == 2:
                turns.append((str(t[0]), str(t[1])))
    if len(turns) > max_history_turns:
        turns = turns[-max_history_turns:]
    return turns


def _parse_actions(actions_raw: object, n_turns: int) -> list[list[str]]:
    """Parse the persisted actions log and align it with *n_turns* turns.

    Missing (pre-actions-log sessions), malformed, or misaligned data
    degrades to empty per-turn lists — old persisted sessions always load.
    When the log is longer than the turns (history was trimmed from the
    front on save), the trailing entries are kept so they stay aligned with
    the surviving turns.
    """
    parsed: list[list[str]] = []
    if isinstance(actions_raw, list):
        for entry in actions_raw:
            if isinstance(entry, list):
                parsed.append([str(a) for a in entry if isinstance(a, str)])
            else:
                parsed.append([])
    if len(parsed) > n_turns:
        parsed = parsed[-n_turns:]
    while len(parsed) < n_turns:
        parsed.append([])
    return parsed


@dataclass
class Session:
    """One session: id, metadata, and turn history."""

    session_id: str
    title: str = _DEFAULT_TITLE
    wall_last_active: float = 0.0
    turns: list[Turn] = field(default_factory=list)
    # Per-turn actions log, aligned with ``turns``: ``actions[i]`` lists the
    # compact ``tool(args) -> result`` entries the assistant performed while
    # producing ``turns[i]`` (see :mod:`robotsix_chat.chat.actions`).  Always
    # kept the same length as ``turns``; empty lists for turns without tool
    # calls and for sessions persisted before the log existed.
    actions: list[list[str]] = field(default_factory=list)
    turn_count: int = 0
    closed: bool = False
    # Summary of the turns before ``compacted_turn_index`` — replayed to the
    # agent in place of those turns.  The full ``turns`` list is untouched, so
    # the UI transcript stays complete.
    compacted_summary: str | None = None
    # How many leading entries of ``turns`` the summary covers.  Adjusted when
    # history trimming drops leading turns.
    compacted_turn_index: int = 0
    # Escalated model level for this session, set by the agent's
    # ``escalate_model`` tool when it judges the configured tier insufficient.
    # ``None`` means "use the server's configured chat level".  Sticky for the
    # session's lifetime: a session that needed the stronger tier usually keeps
    # needing it, and switching back mid-session would rebuild the prompt cache.
    model_level: int | None = None
    # LEGACY (pre in-place compaction): id of the continuation session an old
    # compaction created.  Kept so persisted chains still reroute; new
    # compactions never set it.
    compacted_into: str | None = None
    # Index into ``turns`` marking how many leading turns have been physically
    # trimmed out of the active context by the auto-trim pass.  Unlike
    # compaction (which condenses into a summary), trimmed turns are simply
    # dropped from the agent view and the UI transcript — they remain
    # recoverable only via conversation memory.  Turns before this
    # index are considered removed.
    trimmed_turn_index: int = 0
    # Watermark: the ``turn_count`` value at the last trim pass.  The periodic
    # trim agent compares this against the live ``turn_count`` to decide
    # whether any new input has arrived since — if equal, the pass is skipped
    # and no LLM call is made.
    last_trim_turn_count: int = 0


@dataclass
class _OwnerState:
    """Per-owner registry: active session id and session lookup."""

    active_session_id: str
    # session_id → Session (backref into the store's global _sessions dict,
    # kept as a set for fast membership test)
    session_ids: set[str] = field(default_factory=set)


def _merge_owner(
    owners: dict[str, _OwnerState],
    sessions: OrderedDict[str, Session],
    owner_id: str,
    active_session_id: str,
    session_ids: set[str],
) -> None:
    """Fold one persisted owner record into *owners* under its canonical id.

    On-disk state predating the single-user collapse holds one owner per
    browser that ever opened the UI.  Those all canonicalise to the same key,
    so the records are unioned rather than overwritten — otherwise the last
    owner read would silently drop every earlier browser's sessions.  The
    surviving active pointer is the more recently active of the candidates.
    """
    existing = owners.get(owner_id)
    if existing is None:
        owners[owner_id] = _OwnerState(
            active_session_id=active_session_id,
            session_ids=session_ids,
        )
        return

    existing.session_ids |= session_ids

    def _last_active(sid: str) -> float:
        session = sessions.get(sid)
        return session.wall_last_active if session is not None else -1.0

    if _last_active(active_session_id) > _last_active(existing.active_session_id):
        existing.active_session_id = active_session_id
