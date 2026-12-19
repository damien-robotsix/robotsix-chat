"""On-disk JSON persistence for :class:`ConversationStore`.

Holds :class:`ConversationStoreSerializer`, historically part of
``robotsix_chat.chat.conversation`` and split out to keep that module
focused on in-memory session/owner lifecycle and LRU eviction.  The
serializer owns the persist-file format (legacy and current) plus the
write-then-rename atomic persistence.
"""

from __future__ import annotations

import json
import logging
import time
from collections import OrderedDict
from collections.abc import Callable
from pathlib import Path

from robotsix_chat.config.constants import clamp_persisted_model_level

from .conversation import (
    _DEFAULT_TITLE,
    Session,
    _derive_title,
    _merge_owner,
    _OwnerState,
    _parse_actions,
    _parse_turns,
    canonical_owner_id,
)

logger = logging.getLogger(__name__)


class ConversationStoreSerializer:
    """File I/O and format handling for :class:`ConversationStore` persistence.

    Decouples the on-disk JSON serialisation from the in-memory store so
    that :class:`ConversationStore` stays focused on session/owner lifecycle
    and LRU eviction.
    """

    def __init__(self, persist_path: Path) -> None:
        """*persist_path* — filesystem path for the JSON persistence file."""
        self._persist_path = persist_path

    # -- load ---------------------------------------------------------------

    def load(
        self,
        sessions: OrderedDict[str, Session],
        owners: dict[str, _OwnerState],
        *,
        max_history_turns: int,
        wall_clock: Callable[[], float],
    ) -> None:
        """Restore sessions from the persist file (best-effort).

        Supports both the legacy ``{client_id: {session_id, turns}}``
        format (migrated on load) and the current owner→sessions format.
        """
        try:
            raw = json.loads(self._persist_path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return  # first run — no saved state yet
        except OSError:
            logger.exception("Failed to load conversations from %s", self._persist_path)
            return
        except json.JSONDecodeError:
            # Preserve the corrupt file instead of silently starting empty —
            # the next persist() would otherwise overwrite it and every
            # session would be unrecoverable.
            backup = self._persist_path.with_suffix(
                self._persist_path.suffix + f".corrupt-{int(time.time())}"
            )
            try:
                self._persist_path.replace(backup)
                logger.exception(
                    "Corrupt conversations file %s preserved as %s; starting empty",
                    self._persist_path,
                    backup,
                )
            except OSError:
                logger.exception(
                    "Failed to load conversations from %s (and could not "
                    "preserve the corrupt file)",
                    self._persist_path,
                )
            return

        if not isinstance(raw, dict):
            return

        now = wall_clock()

        # Detect format: if top-level values are dicts with "turns" (no
        # "active_session_id" or "sessions" sub-object), it's the legacy
        # {client_id: {session_id, turns}} format.
        is_legacy = False
        for entry in raw.values():
            if isinstance(entry, dict) and "turns" in entry:
                is_legacy = True
            break

        if is_legacy:
            self._load_legacy_format(raw, sessions, owners, max_history_turns, now)
        else:
            self._load_current_format(raw, sessions, owners, max_history_turns, now)

    def _load_legacy_format(
        self,
        raw: dict[str, object],
        sessions: OrderedDict[str, Session],
        owners: dict[str, _OwnerState],
        max_history_turns: int,
        now: float,
    ) -> None:
        """Migrate the legacy ``{client_id: {session_id, turns}}`` format.

        Each top-level key becomes an ``owner_id`` whose single session
        (``session_id`` from the stored value or the key itself) becomes
        that owner's default active session.
        """
        for client_id, entry in raw.items():
            if not isinstance(entry, dict):
                continue
            turns_raw = entry.get("turns")
            if not isinstance(turns_raw, list):
                continue
            turns = _parse_turns(turns_raw, max_history_turns)
            if not turns:
                continue

            session_id = str(entry.get("session_id", client_id))
            title = _DEFAULT_TITLE
            if turns:
                title = _derive_title(turns[0][0])

            session = Session(
                session_id=session_id,
                title=title,
                wall_last_active=now,
                turns=turns,
                turn_count=len(turns),
            )
            sessions[session_id] = session
            _merge_owner(
                owners,
                sessions,
                canonical_owner_id(client_id),
                session_id,
                {session_id},
            )

    def _load_current_format(
        self,
        raw: dict[str, object],
        sessions: OrderedDict[str, Session],
        owners: dict[str, _OwnerState],
        max_history_turns: int,
        now: float,
    ) -> None:
        """Restore from the current owner→sessions format.

        Expected shape::

            {
              "<owner_id>": {
                "active_session_id": "...",
                "sessions": [
                  {"session_id": "...", "title": "...",
                   "last_active": 1.0, "turn_count": 3,
                   "turns": [["q", "a"], ...]},
                  ...
                ]
              }
            }
        """
        for owner_id, owner_raw in raw.items():
            if not isinstance(owner_raw, dict):
                continue
            active = owner_raw.get("active_session_id")
            sessions_raw = owner_raw.get("sessions")
            if not isinstance(sessions_raw, list):
                continue

            session_ids: set[str] = set()
            for sraw in sessions_raw:
                if not isinstance(sraw, dict):
                    continue
                sid = sraw.get("session_id")
                if not isinstance(sid, str):
                    continue
                turns_raw = sraw.get("turns")
                turns = _parse_turns(turns_raw, max_history_turns)
                actions = _parse_actions(sraw.get("actions"), len(turns))

                title = str(sraw.get("title", _DEFAULT_TITLE))
                last_active = sraw.get("last_active")
                if not isinstance(last_active, int | float):
                    last_active = now

                compacted_summary_raw = sraw.get("compacted_summary")
                compacted_summary = (
                    str(compacted_summary_raw)
                    if isinstance(compacted_summary_raw, str)
                    else None
                )
                compacted_into_raw = sraw.get("compacted_into")
                compacted_into = (
                    str(compacted_into_raw)
                    if isinstance(compacted_into_raw, str)
                    else None
                )
                compacted_turn_index_raw = sraw.get("compacted_turn_index", 0)
                compacted_turn_index = (
                    int(compacted_turn_index_raw)
                    if isinstance(compacted_turn_index_raw, int | float)
                    else 0
                )
                trimmed_turn_index_raw = sraw.get("trimmed_turn_index", 0)
                trimmed_turn_index = (
                    int(trimmed_turn_index_raw)
                    if isinstance(trimmed_turn_index_raw, int | float)
                    else 0
                )
                last_trim_turn_count_raw = sraw.get("last_trim_turn_count", 0)
                last_trim_turn_count = (
                    int(last_trim_turn_count_raw)
                    if isinstance(last_trim_turn_count_raw, int | float)
                    else 0
                )

                session = Session(
                    session_id=sid,
                    title=title,
                    wall_last_active=float(last_active),
                    turns=turns,
                    actions=actions,
                    turn_count=int(sraw.get("turn_count", len(turns))),
                    closed=bool(sraw.get("closed", False)),
                    model_level=(
                        clamp_persisted_model_level(
                            int(model_level_raw), f"session {sid}"
                        )
                        if isinstance(model_level_raw := sraw.get("model_level"), int)
                        else None
                    ),
                    compacted_summary=compacted_summary,
                    compacted_turn_index=min(compacted_turn_index, len(turns)),
                    compacted_into=compacted_into,
                    # A legacy ``evergoing`` flag (removed 2026-09-15) is
                    # simply ignored on load.
                    trimmed_turn_index=min(trimmed_turn_index, len(turns)),
                    last_trim_turn_count=last_trim_turn_count,
                )
                sessions[sid] = session
                session_ids.add(sid)

            if not session_ids:
                continue

            active_sid = (
                str(active)
                if isinstance(active, str) and active in session_ids
                else next(iter(session_ids))
            )
            _merge_owner(
                owners,
                sessions,
                canonical_owner_id(owner_id),
                active_sid,
                session_ids,
            )

    # -- persist ------------------------------------------------------------

    def persist(
        self,
        owners: dict[str, _OwnerState],
        sessions: OrderedDict[str, Session],
    ) -> None:
        """Write the full conversation state to the persist file."""
        data: dict[str, dict[str, object]] = {}
        for owner_id, owner_state in owners.items():
            sessions_list: list[dict[str, object]] = []
            for sid in owner_state.session_ids:
                session = sessions.get(sid)
                if session is None:
                    continue
                session_dict: dict[str, object] = {
                    "session_id": session.session_id,
                    "title": session.title,
                    "last_active": session.wall_last_active,
                    "turn_count": session.turn_count,
                    "turns": [list(t) for t in session.turns],
                    "closed": session.closed,
                }
                if session.model_level is not None:
                    session_dict["model_level"] = session.model_level
                # Written only when at least one turn logged an action — a
                # session without tool calls keeps the pre-actions-log shape.
                if any(session.actions):
                    session_dict["actions"] = [list(a) for a in session.actions]
                if session.compacted_summary is not None:
                    session_dict["compacted_summary"] = session.compacted_summary
                if session.compacted_turn_index:
                    session_dict["compacted_turn_index"] = session.compacted_turn_index
                if session.compacted_into is not None:
                    session_dict["compacted_into"] = session.compacted_into
                if session.trimmed_turn_index:
                    session_dict["trimmed_turn_index"] = session.trimmed_turn_index
                if session.last_trim_turn_count:
                    session_dict["last_trim_turn_count"] = session.last_trim_turn_count
                sessions_list.append(session_dict)
            if sessions_list:
                data[owner_id] = {
                    "active_session_id": owner_state.active_session_id,
                    "sessions": sessions_list,
                }

        # Write-then-rename so a crash or container kill mid-write can never
        # truncate the store — a torn write here loses every session.
        tmp_path = self._persist_path.with_suffix(self._persist_path.suffix + ".tmp")
        try:
            tmp_path.write_text(json.dumps(data, indent=2), encoding="utf-8")
            tmp_path.replace(self._persist_path)
        except OSError:
            logger.exception(
                "Failed to persist conversations to %s", self._persist_path
            )
