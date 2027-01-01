"""Tests for the chat SSE server."""

from __future__ import annotations

import asyncio
import base64
import json
import os
from collections.abc import AsyncIterator, Callable
from pathlib import Path
from typing import Any, cast
from unittest.mock import MagicMock, patch

import pytest
from pydantic import SecretStr

from robotsix_chat.chat.conversation import ConversationStore
from robotsix_chat.chat.server import (
    SSE_CONTENT_TYPE,
    SSE_DONE_TYPE,
    SSE_ERROR_TYPE,
    SSE_TOKEN_TYPE,
    create_agent_from_settings,
    run_server_from_config,
)
from robotsix_chat.chat.server.cli import _export_langfuse_env
from robotsix_chat.chat.server.routes.errors import STREAM_ERROR_SERVER
from robotsix_chat.config import LangfuseProjectCreds, LangfuseSettings, Settings
from robotsix_chat.config.models import (
    DirectRepoSettings,
    GitHubActionsSettings,
    GitHubSecuritySettings,
    MemoryComponentSettings,
)
from robotsix_chat.llm import LlmioChatAgent
from robotsix_chat.memory import NullMemory
from robotsix_chat.subsessions import (
    SubsessionInfo,
    SubsessionKind,
    SubsessionRegistry,
    SubsessionStatus,
    spawn_subsession,
)
from tests.conftest import MockAgent, mock_app


def _register_subsession(
    registry: SubsessionRegistry,
    *,
    owner: str,
    kind: SubsessionKind = SubsessionKind.TASK,
    title: str = "job",
    **overrides: object,
) -> SubsessionInfo:
    """Register an active subsession record directly (no worker task)."""
    return registry.create(
        kind=kind,
        owner_session_id=owner,
        parent_id=None,
        depth=1,
        title=title,
        prompt="do the thing",
        model_level=3,
        **overrides,  # type: ignore[arg-type]
    )


def _parse_sse(response: Any) -> list[dict[str, object]]:
    """Split SSE text into parsed JSON frames from ``data:`` lines."""
    text: str = response.text
    events = [e for e in text.split("\n\n") if e]
    frames: list[dict[str, object]] = []
    for e in events:
        if e.startswith("data: "):
            frames.append(json.loads(e[len("data: ") :]))
    return frames


# ---------------------------------------------------------------------------
# Health endpoint
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_health_endpoint() -> None:
    """Verify that the /health endpoint responds with 200 and a status object."""
    async with mock_app() as f:
        response = await f.client.get("/health")
        assert response.status_code == 200
        assert response.json() == {"status": "ok"}


# ---------------------------------------------------------------------------
# OpenAPI schema & versioned API prefix
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_openapi_json_endpoint() -> None:
    """Serve an OpenAPI document covering every route, root and /api/v1.

    The schema is derived from the same route table that registers the
    handlers, so every endpoint is contract-discoverable.
    """
    async with mock_app() as f:
        response = await f.client.get("/openapi.json")

    assert response.status_code == 200
    data = response.json()
    assert data["openapi"] == "3.0.2"
    paths = data["paths"]
    # Root paths and their versioned aliases are both documented.
    assert "/chat" in paths
    assert "/api/v1/chat" in paths
    assert "/sessions/{session_id}" in paths
    assert "/api/v1/sessions/{session_id}" in paths
    # Path converters are normalized to plain placeholders.
    assert "/config/versions/{version}" in paths
    assert "/api/v1/config/versions/{version}" in paths
    # Ops probes are intentionally root-only.
    assert "/api/v1/health" not in paths
    # Operation objects carry a summary.
    assert paths["/api/v1/chat"]["post"]["summary"]


@pytest.mark.asyncio
async def test_docs_swaggerui_endpoint() -> None:
    """Serve a SwaggerUI HTML page wired to /openapi.json."""
    async with mock_app() as f:
        response = await f.client.get("/docs")

    assert response.status_code == 200
    assert "text/html" in response.headers["content-type"]
    assert '"/openapi.json"' in response.text
    assert "swagger-ui" in response.text


@pytest.mark.asyncio
async def test_versioned_api_prefix_route() -> None:
    """The stable /api/v1 prefix serves the same handlers as the root paths."""
    async with mock_app() as f:
        response = await f.client.get("/api/v1/models")

    assert response.status_code == 200
    data = response.json()
    assert "models" in data


# ---------------------------------------------------------------------------
# Chat endpoint — SSE streaming
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_chat_endpoint_streams_tokens() -> None:
    """Verify that the /chat endpoint returns SSE-framed tokens and a done event."""
    async with mock_app(tokens=["Hello", " ", "world!"]) as f:
        response = await f.client.post("/chat", json={"message": "hello"})

    assert response.status_code == 200
    assert response.headers["content-type"] == SSE_CONTENT_TYPE

    frames = _parse_sse(response)

    assert len(frames) >= 4  # 3 tokens + done
    assert frames[0] == {"type": SSE_TOKEN_TYPE, "content": "Hello"}
    assert frames[1] == {"type": SSE_TOKEN_TYPE, "content": " "}
    assert frames[2] == {"type": SSE_TOKEN_TYPE, "content": "world!"}
    done = frames[-1]
    assert done["type"] == SSE_DONE_TYPE
    # The done frame reports the session the turn landed in, so the client
    # can adopt a continuation session after idle-timeout compaction.
    assert isinstance(done["session_id"], str) and done["session_id"]


@pytest.mark.asyncio
async def test_chat_endpoint_opens_with_heartbeat() -> None:
    """Emit a heartbeat comment before the first token.

    The stream emits a heartbeat comment up front (and keeps the connection
    alive while the agent works), so a long quiet reply isn't dropped. The
    comment is not a ``data:`` frame, so it never parses as a token.
    """
    async with mock_app(tokens=["hi"]) as f:
        response = await f.client.post("/chat", json={"message": "hello"})

    assert response.status_code == 200
    assert response.text.startswith(": keepalive")
    # Heartbeat carries no JSON payload — only real frames do.
    frames = [
        json.loads(e[len("data: ") :])
        for e in response.text.split("\n\n")
        if e.startswith("data: ")
    ]
    assert {"type": SSE_TOKEN_TYPE, "content": "hi"} in frames
    assert any(f["type"] == SSE_DONE_TYPE for f in frames)


@pytest.mark.asyncio
async def test_chat_endpoint_passes_message_to_agent() -> None:
    """Verify that the /chat endpoint forwards the user message to the agent."""
    async with mock_app(tokens=["ok"]) as f:
        await f.client.post("/chat", json={"message": "hello world"})
        agent_ref = f.agent

    assert agent_ref.called_with == "hello world"


@pytest.mark.asyncio
async def test_chat_endpoint_sends_done_at_end() -> None:
    """Verify that the /chat endpoint emits a done SSE frame as the last event."""
    async with mock_app(tokens=["one", "two"]) as f:
        response = await f.client.post("/chat", json={"message": "x"})

    tail = response.text.rstrip("\r\n").rsplit("data: ", 1)[-1]
    done = json.loads(tail)
    assert done["type"] == SSE_DONE_TYPE
    assert isinstance(done["session_id"], str) and done["session_id"]
    assert isinstance(done["timestamp"], int | float)


# ---------------------------------------------------------------------------
# Chat endpoint — multi-turn conversations
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_chat_endpoint_threads_history_for_client_id() -> None:
    """A ``client_id`` threads consecutive messages into one conversation.

    The prior turn is replayed and the trace session id stays the same.
    """
    async with mock_app(tokens=["Hello", " ", "world!"]) as f:
        await f.client.post(
            "/chat", json={"message": "first", "client_id": "browser-1"}
        )
        first_session = f.agent.session_id
        assert f.agent.history == []  # the opening message has no history

        await f.client.post(
            "/chat", json={"message": "second", "client_id": "browser-1"}
        )
        # The follow-up sees the first exchange replayed, under the same session.
        assert f.agent.history == [("first", "Hello world!")]
        assert f.agent.session_id == first_session
        assert first_session  # a real, non-empty session id


@pytest.mark.asyncio
async def test_chat_endpoint_without_client_id_is_stateless() -> None:
    """No ``client_id`` threads no history, but still assigns a trace session.

    A per-request session id is assigned so spans group sensibly.
    """
    async with mock_app(tokens=["ok"]) as f:
        await f.client.post("/chat", json={"message": "hi"})

    assert f.agent.history is None
    assert f.agent.session_id


@pytest.mark.asyncio
async def test_chat_endpoint_invalid_client_id() -> None:
    """A non-string ``client_id`` is rejected with 400."""
    async with mock_app() as f:
        response = await f.client.post(
            "/chat", json={"message": "hi", "client_id": 123}
        )

    assert response.status_code == 400
    assert "error" in response.json()


# ---------------------------------------------------------------------------
# History endpoint
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_history_endpoint_returns_stored_turns() -> None:
    """``GET /history?session_id=`` returns the session's recorded turns as JSON."""
    store = ConversationStore()
    store.begin("s1")
    store.record("s1", None, "hi", "hello")
    store.record("s1", None, "how are you", "I'm fine")

    async with mock_app(conversation_store=store) as f:
        response = await f.client.get("/history?session_id=s1")

    assert response.status_code == 200
    data = response.json()
    assert data == {"turns": [["hi", "hello"], ["how are you", "I'm fine"]]}


@pytest.mark.asyncio
async def test_history_endpoint_unknown_client_returns_200_empty() -> None:
    """``GET /history?client_id=unknown`` returns 200 with an empty turn list."""
    async with mock_app() as f:
        response = await f.client.get("/history?client_id=does-not-exist")

    assert response.status_code == 200
    data = response.json()
    assert data == {"turns": []}


@pytest.mark.asyncio
async def test_history_endpoint_missing_client_id_returns_400() -> None:
    """``GET /history`` without a ``session_id`` query param returns 400."""
    async with mock_app() as f:
        response = await f.client.get("/history")

    assert response.status_code == 400
    data = response.json()
    assert "error" in data
    assert "session_id" in data["error"]


@pytest.mark.asyncio
async def test_history_read_is_non_mutating() -> None:
    """Reading history does not update session metadata or turn count."""
    from tests.chat.test_conversation import _store

    store = _store()
    store.begin("s1")
    store.record("s1", None, "q", "a")

    # Read history — this must not count as activity or mutation.
    turns = store.history("s1")
    assert turns == [("q", "a")]

    # The session still has exactly 1 turn after the read.
    _, history_after = store.begin("s1")
    assert history_after == [("q", "a")]


# ---------------------------------------------------------------------------
# Sessions endpoints — missing owner_id validation
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("method", "path", "payload", "expected_substring"),
    [
        pytest.param("get", "/sessions", None, "owner_id", id="list"),
        pytest.param("post", "/sessions", {"json": {}}, "owner_id", id="create"),
        pytest.param("delete", "/sessions/whatever", None, "owner_id", id="delete"),
        pytest.param("post", "/sessions/whatever/close", None, "owner_id", id="close"),
    ],
)
async def test_sessions_missing_owner_id_returns_400(
    method: str,
    path: str,
    payload: dict[str, object] | None,
    expected_substring: str,
) -> None:
    """Sessions endpoints return 400 when ``owner_id`` is missing."""
    async with mock_app() as f:
        client_method = getattr(f.client, method)
        if payload is not None:
            response = await client_method(path, **payload)
        else:
            response = await client_method(path)

    assert response.status_code == 400
    assert expected_substring in response.json()["error"]


# ---------------------------------------------------------------------------
# Sessions endpoints — GET /sessions
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_sessions_list_returns_owner_sessions() -> None:
    """``GET /sessions?owner_id=X`` returns the owner sessions sorted by last_active."""
    store = ConversationStore()
    sid1 = cast(str, store.create_session("owner-a")["session_id"])
    sid2 = cast(str, store.create_session("owner-a")["session_id"])

    async with mock_app(conversation_store=store) as f:
        response = await f.client.get("/sessions?owner_id=owner-a")

    assert response.status_code == 200
    data = response.json()
    assert "sessions" in data
    assert "active_session_id" in data
    sessions = data["sessions"]
    assert len(sessions) == 2
    # sorted by last_active descending — sid2 was created last so it should be first
    assert sessions[0]["session_id"] == sid2
    assert sessions[1]["session_id"] == sid1
    assert data["active_session_id"] == sid2


@pytest.mark.asyncio
async def test_sessions_list_lazy_creates_default() -> None:
    """``GET /sessions`` for a new owner lazily creates a default active session."""
    async with mock_app() as f:
        response = await f.client.get("/sessions?owner_id=new-owner")

    assert response.status_code == 200
    data = response.json()
    assert len(data["sessions"]) == 1
    s = data["sessions"][0]
    assert s["title"] == "New chat"
    assert s["turn_count"] == 0
    assert isinstance(s["session_id"], str)
    assert s["session_id"] == data["active_session_id"]


@pytest.mark.asyncio
async def test_sessions_list_lazy_create_is_idempotent() -> None:
    """A second ``GET /sessions`` returns the same default session — no duplication."""
    store = ConversationStore()

    async with mock_app(conversation_store=store) as f:
        r1 = await f.client.get("/sessions?owner_id=o1")
        r2 = await f.client.get("/sessions?owner_id=o1")

    s1 = r1.json()["sessions"]
    s2 = r2.json()["sessions"]
    assert len(s1) == 1
    assert len(s2) == 1
    assert s1[0]["session_id"] == s2[0]["session_id"]


# ---------------------------------------------------------------------------
# Sessions endpoints — POST /sessions
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_sessions_create_returns_new_session() -> None:
    """``POST /sessions`` creates a new empty session and marks it active."""
    store = ConversationStore()

    async with mock_app(conversation_store=store) as f:
        response = await f.client.post("/sessions", json={"owner_id": "owner-b"})

    assert response.status_code == 200
    data = response.json()
    assert data["title"] == "New chat"
    assert data["turn_count"] == 0
    assert isinstance(data["session_id"], str)
    assert isinstance(data["last_active"], int | float)

    # Verify the session is tracked as active.
    sessions, active = store.list_sessions("owner-b")
    assert active == data["session_id"]
    sids = [cast(str, s["session_id"]) for s in sessions]
    assert data["session_id"] in sids


@pytest.mark.asyncio
async def test_sessions_create_invalid_json_returns_400() -> None:
    """``POST /sessions`` with invalid JSON returns 400."""
    async with mock_app() as f:
        response = await f.client.post(
            "/sessions",
            content=b"not json",
            headers={"Content-Type": "application/json"},
        )

    assert response.status_code == 400
    assert "error" in response.json()


# ---------------------------------------------------------------------------
# Sessions endpoints — DELETE /sessions/{id}
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_sessions_delete_closes_subsessions_and_removes_session() -> None:
    """``DELETE /sessions/{id}`` closes the session's subsessions and deletes it."""
    store = ConversationStore()
    sid_a = cast(str, store.create_session("owner-del")["session_id"])
    sid_b = cast(str, store.create_session("owner-del")["session_id"])  # active
    registry = SubsessionRegistry(store_path=None)
    info = _register_subsession(registry, owner=sid_a)

    async with mock_app(
        conversation_store=store,
        subsession_registry=registry,
    ) as f:
        response = await f.client.delete(f"/sessions/{sid_a}?owner_id=owner-del")

    assert response.status_code == 200
    data = response.json()
    assert data["deleted"] is True
    assert data["subsessions_closed"] == 1
    assert data["active_session_id"] == sid_b

    # Session a is gone; its subsession is closed.
    sessions, _ = store.list_sessions("owner-del")
    assert sid_a not in [s["session_id"] for s in sessions]
    assert info.status is SubsessionStatus.CLOSED
    assert info.close_reason == "session closed"


@pytest.mark.asyncio
async def test_sessions_delete_unknown_returns_404() -> None:
    """``DELETE`` of an unknown session returns 404."""
    store = ConversationStore()
    store.create_session("owner-e")
    async with mock_app(conversation_store=store) as f:
        response = await f.client.delete("/sessions/ghost?owner_id=owner-e")
    assert response.status_code == 404


# ---------------------------------------------------------------------------
# Sessions close endpoint — POST /sessions/{id}/close
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_sessions_close_closes_subsessions_and_marks_closed() -> None:
    """``POST /sessions/{id}/close`` closes subsessions + marks the session."""
    store = ConversationStore()
    sid = str(store.create_session("owner-close")["session_id"])
    registry = SubsessionRegistry(store_path=None)
    task_info = _register_subsession(registry, owner=sid, title="watch something")
    chat_info = _register_subsession(
        registry, owner=sid, kind=SubsessionKind.USER_CHAT, title="side chat"
    )

    async with mock_app(
        conversation_store=store,
        subsession_registry=registry,
    ) as f:
        response = await f.client.post(f"/sessions/{sid}/close?owner_id=owner-close")

    assert response.status_code == 200
    data = response.json()
    assert data["closed"] is True
    assert data["session_id"] == sid
    assert data["subsessions_closed"] == 2

    # Session still exists, marked closed.
    assert store.is_session_closed(sid) is True
    sessions, _ = store.list_sessions("owner-close")
    assert sid in [s["session_id"] for s in sessions]
    assert sessions[0]["closed"] is True

    # Both subsessions were closed via close_all_for_owner.
    assert task_info.status is SubsessionStatus.CLOSED
    assert chat_info.status is SubsessionStatus.CLOSED


@pytest.mark.asyncio
async def test_sessions_close_unknown_returns_404() -> None:
    """``POST /sessions/{id}/close`` of an unknown session returns 404."""
    store = ConversationStore()
    store.create_session("owner-e")
    async with mock_app(conversation_store=store) as f:
        response = await f.client.post("/sessions/ghost/close?owner_id=owner-e")
    assert response.status_code == 404
    data = response.json()
    assert "error" in data


@pytest.mark.asyncio
async def test_sessions_close_cleans_orphaned_subsessions() -> None:
    """Close endpoint closes subsessions even for a session the caller lacks."""
    store = ConversationStore()
    store.create_session("real-owner")  # registers the owner
    registry = SubsessionRegistry(store_path=None)
    # Register a subsession for a session that belongs to a different owner.
    info = _register_subsession(registry, owner="orphan-sid", title="orphan check")

    async with mock_app(
        conversation_store=store,
        subsession_registry=registry,
    ) as f:
        # Call close with the real owner but an orphan session id.
        response = await f.client.post("/sessions/orphan-sid/close?owner_id=real-owner")

    # Session not found for this owner → 404, but cleanup still ran.
    assert response.status_code == 404
    data = response.json()
    assert data["subsessions_closed"] == 1
    assert info.status is SubsessionStatus.CLOSED


# ---------------------------------------------------------------------------
# Per-session isolation via /chat and /history
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_chat_two_sessions_independent_history() -> None:
    """Two sessions under the same owner keep independent conversation histories."""
    store = ConversationStore()
    sid_a = cast(str, store.create_session("owner-c")["session_id"])
    sid_b = cast(str, store.create_session("owner-c")["session_id"])

    async with mock_app(tokens=["reply A"], conversation_store=store) as f:
        await f.client.post(
            "/chat",
            json={"message": "msg A", "session_id": sid_a, "owner_id": "owner-c"},
        )

    async with mock_app(tokens=["reply B"], conversation_store=store) as f:
        await f.client.post(
            "/chat",
            json={"message": "msg B", "session_id": sid_b, "owner_id": "owner-c"},
        )

    assert store.history(sid_a) == [("msg A", "reply A")]
    assert store.history(sid_b) == [("msg B", "reply B")]


@pytest.mark.asyncio
async def test_history_endpoint_session_scoped() -> None:
    """``GET /history?session_id=X`` returns only that session's turns."""
    store = ConversationStore()
    sid_a = cast(str, store.create_session("owner-d")["session_id"])
    sid_b = cast(str, store.create_session("owner-d")["session_id"])

    store.record(sid_a, "owner-d", "qa", "aa")
    store.record(sid_b, "owner-d", "qb", "ab")

    async with mock_app(conversation_store=store) as f:
        ra = await f.client.get(f"/history?session_id={sid_a}")
        rb = await f.client.get(f"/history?session_id={sid_b}")

    assert ra.json() == {"turns": [["qa", "aa"]]}
    assert rb.json() == {"turns": [["qb", "ab"]]}


# ---------------------------------------------------------------------------
# Legacy client_id backward compatibility
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_chat_legacy_client_id_fallback() -> None:
    """``POST /chat`` with only ``client_id`` treats it as both owner and session."""
    async with mock_app(tokens=["ok"]) as f:
        await f.client.post(
            "/chat", json={"message": "legacy msg", "client_id": "legacy-1"}
        )

    # Should have threaded via client_id as session_id.
    assert f.agent.session_id == "legacy-1"
    assert f.agent.history == []

    # A second call with the same client_id sees the first turn.
    async with mock_app(
        tokens=["ok"], conversation_store=f.app.state.conversation_store
    ) as f2:
        await f2.client.post(
            "/chat", json={"message": "legacy msg 2", "client_id": "legacy-1"}
        )
        assert f2.agent.history == [("legacy msg", "ok")]


@pytest.mark.asyncio
async def test_history_legacy_client_id_fallback() -> None:
    """``GET /history?client_id=X`` works as a legacy fallback."""
    store = ConversationStore()
    store.begin("legacy-c")
    store.record("legacy-c", None, "hello", "hi")

    async with mock_app(conversation_store=store) as f:
        response = await f.client.get("/history?client_id=legacy-c")

    assert response.status_code == 200
    assert response.json() == {"turns": [["hello", "hi"]]}


# ---------------------------------------------------------------------------
# Persistence of sessions across store reload
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_sessions_survive_store_reload() -> None:
    """Sessions created via the endpoints survive a fresh ConversationStore load."""
    import tempfile

    with tempfile.NamedTemporaryFile(suffix=".json", delete=False) as tf:
        persist_path = Path(tf.name)

    try:
        store1 = ConversationStore(persist_path=persist_path)
        async with mock_app(conversation_store=store1) as f:
            # Create a session via POST
            r = await f.client.post("/sessions", json={"owner_id": "o-persist"})
            sid = r.json()["session_id"]

            # Post a chat message to populate history and title
            await f.client.post(
                "/chat",
                json={
                    "message": "persist me",
                    "session_id": sid,
                    "owner_id": "o-persist",
                },
            )

        # Reload from the same persist file
        store2 = ConversationStore(persist_path=persist_path)
        async with mock_app(conversation_store=store2) as f:
            r2 = await f.client.get("/sessions?owner_id=o-persist")
            data = r2.json()
            assert len(data["sessions"]) == 1
            s = data["sessions"][0]
            assert s["session_id"] == sid
            assert s["title"] == "persist me"
            assert s["turn_count"] == 1
            assert data["active_session_id"] == sid

            # History is also preserved
            r3 = await f.client.get(f"/history?session_id={sid}")
            assert r3.json() == {"turns": [["persist me", "Hello world!"]]}
    finally:
        persist_path.unlink(missing_ok=True)


# ---------------------------------------------------------------------------
# Idle does NOT wipe history
# ---------------------------------------------------------------------------


def test_idle_does_not_wipe_history() -> None:
    """Advancing time does NOT clear session history."""
    from tests.chat.test_conversation import _FakeWallClock, _store

    clock = _FakeWallClock()
    store = _store(wall_clock=clock)
    sid = cast(str, store.create_session("owner-x")["session_id"])
    store.record(sid, "owner-x", "hello", "hi")

    # Advance well past the idle threshold — history must remain intact.
    clock.advance(999.0)

    _, history_begin = store.begin(sid)
    assert history_begin == [("hello", "hi")]

    history = store.history(sid)
    assert history == [("hello", "hi")]


# ---------------------------------------------------------------------------
# UI: history load path
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_ui_injects_history_load_path() -> None:
    """``GET /`` returns HTML that references the external CSS, JS, and meta tags.

    The served HTML must:
    - link ``/static/chat.css`` via a ``<link>`` tag
    - load ``/static/chat.js`` via a ``<script src>`` tag
    - carry an ``idle-timeout-minutes`` ``<meta>`` tag
    - carry a ``project-title`` ``<meta>`` tag for JS bootstrapping
    """
    async with mock_app() as f:
        response = await f.client.get("/")

    assert response.status_code == 200
    assert 'href="/static/chat.css"' in response.text
    assert 'src="/static/chat.js"' in response.text
    assert "idle-timeout-minutes" in response.text
    assert "project-title" in response.text


# ---------------------------------------------------------------------------
# UI: static file serving
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_ui_static_files_served() -> None:
    """``GET /static/chat.css`` returns the CSS with ``text/css`` content-type."""
    async with mock_app() as f:
        response = await f.client.get("/static/chat.css")

    assert response.status_code == 200
    assert "text/css" in response.headers["content-type"]
    assert ".bubble {" in response.text
    assert "color-scheme: dark" in response.text


@pytest.mark.asyncio
async def test_ui_static_js_served() -> None:
    """``GET /static/chat.js`` returns the JS with ``text/javascript`` content-type."""
    async with mock_app() as f:
        response = await f.client.get("/static/chat.js")

    assert response.status_code == 200
    assert "javascript" in response.headers["content-type"].lower()
    assert '"use strict"' in response.text
    assert "function submitMessage" in response.text


# ---------------------------------------------------------------------------
# Chat endpoint — error handling
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "payload",
    [
        pytest.param({"json": {}}, id="missing"),
        pytest.param({"json": {"message": 123}}, id="wrong_type"),
        pytest.param(
            {"content": b"not json", "headers": {"Content-Type": "application/json"}},
            id="invalid_json",
        ),
        pytest.param({"json": {"message": ""}}, id="empty_string"),
    ],
)
async def test_chat_endpoint_rejects_invalid_payload(
    payload: dict[str, object],
) -> None:
    """The /chat endpoint returns 400 for invalid payloads."""
    async with mock_app() as f:
        response = await f.client.post("/chat", **payload)

    assert response.status_code == 400
    assert "error" in response.json()


@pytest.mark.asyncio
async def test_chat_endpoint_agent_raises() -> None:
    """Return an SSE error frame when the agent raises."""
    async with mock_app(error=RuntimeError("LLM went boom")) as f:
        response = await f.client.post("/chat", json={"message": "hello"})

    assert response.status_code == 200
    assert SSE_CONTENT_TYPE in response.headers["content-type"]

    frames = _parse_sse(response)

    error_frames = [f for f in frames if f.get("type") == SSE_ERROR_TYPE]
    assert len(error_frames) == 1
    # The raw exception text must not reach the client — the frame carries a
    # curated message plus a stable code and a correlation id instead.
    assert "LLM went boom" not in error_frames[0]["message"]
    assert error_frames[0]["code"] == STREAM_ERROR_SERVER
    assert "correlation_id" in error_frames[0]

    # A failing agent must not emit a "done" frame.
    done_frames = [f for f in frames if f.get("type") == SSE_DONE_TYPE]
    assert len(done_frames) == 0


@pytest.mark.asyncio
async def test_chat_endpoint_agent_raises_empty_message() -> None:
    """SSE error frame stays curated and non-empty when str(exc) is empty."""
    async with mock_app(error=RuntimeError("")) as f:
        response = await f.client.post("/chat", json={"message": "hello"})

    assert response.status_code == 200
    assert SSE_CONTENT_TYPE in response.headers["content-type"]

    frames = _parse_sse(response)

    error_frames = [f for f in frames if f.get("type") == SSE_ERROR_TYPE]
    assert len(error_frames) == 1
    # The curated message is independent of str(exc), so an empty exception
    # message still yields usable text — and never the exception class name.
    assert error_frames[0]["message"]
    assert "RuntimeError" not in error_frames[0]["message"]
    assert error_frames[0]["code"] == STREAM_ERROR_SERVER

    # A failing agent must not emit a "done" frame.
    done_frames = [f for f in frames if f.get("type") == SSE_DONE_TYPE]
    assert len(done_frames) == 0


# ---------------------------------------------------------------------------
# Chat endpoint — image attachments
# ---------------------------------------------------------------------------


def _png_pixel() -> bytes:
    """Smallest valid PNG — 1×1 red pixel."""
    return base64.b64decode(
        "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8/5"
        "+hHgAHggJ/PchI7wAAAABJRU5ErkJggg=="
    )


_PNG_B64 = base64.b64encode(_png_pixel()).decode()
"""Pre-computed base64 of the 1x1 red pixel PNG — used in parametrized tests."""

_OVERSIZED_B64 = base64.b64encode(b"x" * 50).decode()
"""A 50-byte payload encoded as base64 — used for the oversized-image test."""


@pytest.mark.asyncio
async def test_chat_endpoint_passes_images_to_agent() -> None:
    """A request with a valid ``images`` array reaches the agent with decoded bytes."""
    png_bytes = _png_pixel()
    data_b64 = base64.b64encode(png_bytes).decode()

    async with mock_app(tokens=["ok"]) as f:
        response = await f.client.post(
            "/chat",
            json={
                "message": "look at this",
                "images": [{"media_type": "image/png", "data": data_b64}],
            },
        )

    assert response.status_code == 200
    assert f.agent.called_with == "look at this"
    assert f.agent.images == [("image/png", png_bytes)]


@pytest.mark.asyncio
async def test_chat_endpoint_images_only_no_message() -> None:
    """A request with only images (no text) is accepted."""
    png_bytes = _png_pixel()
    data_b64 = base64.b64encode(png_bytes).decode()

    async with mock_app(tokens=["seen it"]) as f:
        response = await f.client.post(
            "/chat",
            json={"images": [{"media_type": "image/png", "data": data_b64}]},
        )

    assert response.status_code == 200
    # message passed through as empty string
    assert f.agent.called_with == ""
    assert f.agent.images == [("image/png", png_bytes)]


@pytest.mark.asyncio
async def test_chat_endpoint_multiple_images() -> None:
    """Multiple valid images are all decoded and forwarded."""
    png_bytes = _png_pixel()
    data_b64 = base64.b64encode(png_bytes).decode()

    async with mock_app(tokens=["ok"]) as f:
        await f.client.post(
            "/chat",
            json={
                "message": "compare",
                "images": [
                    {"media_type": "image/png", "data": data_b64},
                    {"media_type": "image/jpeg", "data": data_b64},
                ],
            },
        )

    assert f.agent.images == [
        ("image/png", png_bytes),
        ("image/jpeg", png_bytes),
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("payload", "expected_substring", "mock_app_kwargs"),
    [
        pytest.param({"json": {}}, "message", {}, id="neither_message_nor_images"),
        pytest.param(
            {"json": {"message": "hi", "images": "not-a-list"}},
            "array",
            {},
            id="images_not_a_list",
        ),
        pytest.param(
            {
                "json": {
                    "message": "hi",
                    "images": [
                        {"media_type": "image/png", "data": _PNG_B64},
                        {"media_type": "image/png", "data": _PNG_B64},
                        {"media_type": "image/png", "data": _PNG_B64},
                    ],
                }
            },
            "too many images",
            {"max_images_per_message": 2},
            id="too_many_images",
        ),
        pytest.param(
            {
                "json": {
                    "message": "hi",
                    "images": [{"media_type": "image/png", "data": _OVERSIZED_B64}],
                }
            },
            "exceeds maximum",
            {"max_image_bytes": 40},
            id="oversized_image",
        ),
        pytest.param(
            {
                "json": {
                    "message": "hi",
                    "images": [
                        {
                            "media_type": "image/bmp",
                            "data": base64.b64encode(b"fake").decode(),
                        }
                    ],
                }
            },
            "not allowed",
            {},
            id="disallowed_media_type",
        ),
        pytest.param(
            {
                "json": {
                    "message": "hi",
                    "images": [{"media_type": "image/png", "data": "!!!not-base64!!!"}],
                }
            },
            "not valid base64",
            {},
            id="non_base64_data",
        ),
        pytest.param(
            {
                "json": {
                    "message": "hi",
                    "images": [{"data": base64.b64encode(b"x").decode()}],
                }
            },
            "media_type",
            {},
            id="missing_media_type",
        ),
        pytest.param(
            {"json": {"message": "hi", "images": [{"media_type": "image/png"}]}},
            "data",
            {},
            id="missing_data",
        ),
        pytest.param(
            {"json": {"message": "hi", "images": ["not-a-dict"]}},
            "expected a JSON object",
            {},
            id="image_entry_not_a_dict",
        ),
    ],
)
async def test_chat_endpoint_rejects_invalid_image_input(
    payload: dict[str, object],
    expected_substring: str,
    mock_app_kwargs: dict[str, object],
) -> None:
    """The /chat endpoint returns 400 for invalid image input."""
    async with mock_app(**mock_app_kwargs) as f:
        response = await f.client.post("/chat", **payload)

    assert response.status_code == 400
    assert expected_substring in response.json()["error"]


# ---------------------------------------------------------------------------
# create_agent_from_settings
# ---------------------------------------------------------------------------


def test_create_agent_from_settings_explicit() -> None:
    """``create_agent_from_settings`` wires llmio fields from a ``Settings``."""
    settings = Settings(
        chat_default_model_level=2, openrouter_api_key="sk-from-settings"
    )

    agent = create_agent_from_settings("Be concise.", settings=settings)

    assert isinstance(agent, LlmioChatAgent)
    assert agent._model_level == 2
    # Default-enabled capabilities append skill supplements; the base
    # instruction is still wired in as the prefix.
    assert agent._instruction.startswith("Be concise.")
    # Level 2 → openrouter (key-bearing), so the key is forwarded.
    assert agent._api_key == "sk-from-settings"  # pragma: allowlist secret


def test_create_agent_from_settings_forwards_anthropic_key() -> None:
    """``anthropic_api_key`` reaches the agent for the direct Anthropic slot."""
    settings = Settings(
        anthropic_api_key=SecretStr("sk-ant-from-settings")  # pragma: allowlist secret
    )

    agent = create_agent_from_settings("Be concise.", settings=settings)

    assert (
        agent._anthropic_api_key == "sk-ant-from-settings"  # pragma: allowlist secret
    )


def test_create_agent_from_settings_keyless_level_drops_key() -> None:
    """The default level constructs with no api_key (keyless default slot)."""
    settings = Settings()  # model_level 2, keyless default slot

    agent = create_agent_from_settings("Be helpful.", settings=settings)

    assert isinstance(agent, LlmioChatAgent)
    assert agent._model_level == 2
    assert agent._api_key == ""


def test_create_agent_from_settings_instruction_from_config() -> None:
    """A ``None`` instruction falls back to ``settings.agent_instruction``."""
    settings = Settings(agent_instruction="You are terse.")

    agent = create_agent_from_settings(settings=settings)

    # Default-enabled capabilities append skill supplements; the base
    # instruction from config is still wired in as the prefix.
    assert agent._instruction.startswith("You are terse.")


def test_create_agent_from_settings_bare_skips_memory_and_tools() -> None:
    """``bare=True`` yields a NullMemory, tool-less agent with a bare instruction.

    Regression test: the summary agent (built with ``bare=True``) must never
    pay for cross-session memory recall or agentic tool access — a
    production incident showed ``ChatMemory.recall()`` alone taking 90+
    seconds, dwarfing the actual (cheap-tier) model call for a single
    bounded text-transformation task.
    """
    settings = Settings(agent_instruction="Be terse.")

    agent = create_agent_from_settings(settings=settings, bare=True)

    assert isinstance(agent._memory, NullMemory)
    assert agent._tools == []
    assert agent._instruction.startswith("Be terse.")


def test_create_agent_from_settings_memory_disabled_skips_cognee() -> None:
    """``memory_enabled=False`` yields a NullMemory without building cognee.

    Background agents (subsession workers, periodic session turns) run
    unattended and would otherwise recall + cognify on every turn around the
    clock — the cost bleed this gate exists to stop.  Unlike ``bare``, tools
    and subsession wiring are retained; only long-term memory is dropped.
    """
    settings = Settings(
        agent_instruction="Be terse.",
        memory_component={"enabled": False},
    )

    with patch(
        "robotsix_chat.chat.server.agent_factory.build_memory",
        side_effect=AssertionError("build_memory must not be called when gated"),
    ):
        agent = create_agent_from_settings(settings=settings, memory_enabled=False)

    assert isinstance(agent._memory, NullMemory)


def test_create_agent_from_settings_gated_memory_still_reads_component() -> None:
    """With the memory component enabled, a gated agent gets read-only recall.

    Component recall is a cheap HTTP lookup (no LLM pipeline), so unattended
    agents keep the context the main conversation already learned; writes
    stay off (ComponentMemory writes are no-ops anyway).
    """
    settings = Settings(agent_instruction="Be terse.")
    sentinel = NullMemory()

    with patch(
        "robotsix_chat.chat.server.agent_factory.build_memory", return_value=sentinel
    ) as build:
        agent = create_agent_from_settings(settings=settings, memory_enabled=False)

    build.assert_called_once_with(settings.memory_component)
    from robotsix_chat.memory import ReadOnlyMemory

    assert isinstance(agent._memory, ReadOnlyMemory)


def test_create_agent_from_settings_memory_enabled_builds_memory() -> None:
    """The default (``memory_enabled=True``) routes through ``build_memory``.

    Guards against a gate that accidentally disables memory for the
    interactive main-chat agent too.
    """
    settings = Settings(agent_instruction="Be terse.")
    sentinel = NullMemory()

    with patch(
        "robotsix_chat.chat.server.agent_factory.build_memory", return_value=sentinel
    ) as build:
        agent = create_agent_from_settings(settings=settings)

    build.assert_called_once_with(settings.memory_component)
    assert agent._memory is sentinel


def test_list_available_tools_present_in_tool_suite() -> None:
    """The ``list_available_tools`` tool is included in the non-bare agent."""
    settings = Settings(agent_instruction="Be terse.")

    agent = create_agent_from_settings(settings=settings, bare=False)

    assert agent._tools is not None
    tool_names = [getattr(t, "__name__", "") for t in agent._tools]
    assert "list_available_tools" in tool_names


@pytest.mark.asyncio
async def test_list_available_tools_returns_tool_names() -> None:
    """``list_available_tools`` returns a formatted list of tool names."""
    settings = Settings(agent_instruction="Be terse.")

    agent = create_agent_from_settings(settings=settings, bare=False)

    assert agent._tools is not None
    tool = next(
        t for t in agent._tools if getattr(t, "__name__", "") == "list_available_tools"
    )

    result = await tool()

    assert "Available tools" in result
    assert "list_available_tools" in result
    # Verify the count matches.
    count_str = result.split("(")[1].split(")")[0]
    assert count_str.isdigit()


@pytest.mark.asyncio
async def test_list_available_tools_query_filters_names() -> None:
    """``query`` narrows the roster; an unmatched query says so.

    A board-gates-drain turn sent ``query`` on 2026-09-08 and was
    schema-rejected for it.
    """
    settings = Settings(agent_instruction="Be terse.")
    agent = create_agent_from_settings(settings=settings, bare=False)
    assert agent._tools is not None
    tool = next(
        t for t in agent._tools if getattr(t, "__name__", "") == "list_available_tools"
    )
    result = await tool(query="list_available")
    assert result.startswith("Tools matching 'list_available'")
    assert "list_available_tools" in result
    assert "No tools match" in await tool(query="zzz_no_such_tool")


def test_list_available_tools_absent_in_bare_agent() -> None:
    """``bare=True`` agents have no tools, including ``list_available_tools``."""
    settings = Settings(agent_instruction="Be terse.")

    agent = create_agent_from_settings(settings=settings, bare=True)

    assert agent._tools == []


@pytest.mark.asyncio
async def test_create_agent_from_settings_uses_load_when_none(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``create_agent_from_settings`` resolves config when *settings* is None."""
    # Patch load_config to return a Settings with desired values.
    from robotsix_chat.config import Settings

    with patch(
        "robotsix_chat.config.settings_loader.load_config",
        return_value=Settings(
            chat_default_model_level=1, openrouter_api_key=SecretStr("sk-env-test")
        ),
    ):
        result = create_agent_from_settings("Helpful bot.")

    assert isinstance(result, LlmioChatAgent)
    assert result._model_level == 1
    assert result._api_key == "sk-env-test"  # pragma: allowlist secret


# ---------------------------------------------------------------------------
# run_server_from_config — LLM wiring
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_run_server_from_config_creates_agent_from_settings(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Create an ``LlmioChatAgent`` from ``Settings``.

    ``run_server_from_config()`` with no *agent* argument creates the
    agent and forwards server options.
    """
    from robotsix_chat.config import Settings

    with (
        patch(
            "robotsix_chat.config.settings_loader.load_config",
            return_value=Settings(
                chat_default_model_level=2,
                server_host="127.0.0.1",
                server_port=8080,
            ),
        ),
        patch("robotsix_chat.chat.server.run_server") as mock_run_server,
    ):
        run_server_from_config()

        call_args = mock_run_server.call_args
        passed_agent = call_args[0][0]
        assert isinstance(passed_agent, LlmioChatAgent)
        assert passed_agent._model_level == 2
        assert passed_agent._instruction.startswith("You are a helpful assistant.")
        # A conversation store is built from settings and forwarded; assert the
        # rest of the server options explicitly.
        conversation_store = call_args[1].pop("conversation_store")
        assert isinstance(conversation_store, ConversationStore)
        event_bus = call_args[1].pop("event_bus")
        from robotsix_chat.chat.events import EventBus

        assert isinstance(event_bus, EventBus)
        run_serializer = call_args[1].pop("run_serializer")
        from robotsix_chat.chat.server import RunSerializer

        assert isinstance(run_serializer, RunSerializer)
        subsession_registry = call_args[1].pop("subsession_registry")
        assert isinstance(subsession_registry, SubsessionRegistry)
        subsession_delivery = call_args[1].pop("subsession_delivery")
        from robotsix_chat.subsessions import ParentDelivery

        assert isinstance(subsession_delivery, ParentDelivery)
        on_startup = call_args[1].pop("on_startup")
        assert callable(on_startup)
        summary_agent = call_args[1].pop("summary_agent")
        assert isinstance(summary_agent, LlmioChatAgent)
        direct_repo_settings = call_args[1].pop("direct_repo_settings")
        assert isinstance(direct_repo_settings, DirectRepoSettings)
        github_security_settings = call_args[1].pop("github_security_settings")
        assert isinstance(github_security_settings, GitHubSecuritySettings)
        github_actions_settings = call_args[1].pop("github_actions_settings")
        assert isinstance(github_actions_settings, GitHubActionsSettings)
        central_deploy_settings = call_args[1].pop("central_deploy_settings")
        from robotsix_chat.config.models import CentralDeploySettings

        assert isinstance(central_deploy_settings, CentralDeploySettings)
        feedback_runner = call_args[1].pop("feedback_runner")
        assert feedback_runner is None
        periodic_definitions = call_args[1].pop("periodic_definitions")
        assert periodic_definitions == []  # no presets in the default config
        periodic_agent_factory = call_args[1].pop("periodic_agent_factory")
        assert callable(periodic_agent_factory)
        on_startup_async = call_args[1].pop("on_startup_async")
        assert callable(on_startup_async)
        on_shutdown = call_args[1].pop("on_shutdown")
        assert callable(on_shutdown)
        diagnostic_store = call_args[1].pop("diagnostic_store")
        from robotsix_chat.diagnostics import DiagnosticStore

        assert isinstance(diagnostic_store, DiagnosticStore)
        knowledge_store = call_args[1].pop("knowledge_store")
        from robotsix_chat.knowledge.store import KnowledgeStore

        assert isinstance(knowledge_store, KnowledgeStore)
        continuation_store = call_args[1].pop("continuation_store")
        from robotsix_chat.continuation.store import ContinuationStore

        assert isinstance(continuation_store, ContinuationStore)
        from robotsix_chat.config.models import (
            EvergoingSettings,
            HealthSettings,
            MobileAuthSettings,
        )

        mobile_auth = call_args[1].pop("mobile_auth")
        assert isinstance(mobile_auth, MobileAuthSettings)
        assert call_args[1] == {
            "host": "127.0.0.1",
            "port": 8080,
            "idle_timeout_minutes": 30,
            "max_images_per_message": 8,
            "max_image_bytes": 5_242_880,
            "allowed_image_media_types": [
                "image/png",
                "image/jpeg",
                "image/gif",
                "image/webp",
            ],
            "cors_allow_origins": [],
            "correlation_id_header": "X-Request-ID",
            "health_settings": HealthSettings(
                enabled=True, check_interval_seconds=300.0
            ),
            "evergoing_settings": EvergoingSettings(
                trim_interval_seconds=1800.0, keep_recent_runs=5
            ),
            "memory_component_settings": MemoryComponentSettings(),
        }


@pytest.mark.asyncio
async def test_run_server_from_config_passes_explicit_agent(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Forward an explicit agent to ``run_server``.

    ``run_server_from_config(agent)`` passes *agent* through without
    creating a new one.
    """
    # Patch load_config to use defaults (level 4 = keyless, no key needed).
    with patch(
        "robotsix_chat.config.settings_loader.load_config",
        return_value=Settings(),
    ):
        mock_agent = MagicMock()

        with patch("robotsix_chat.chat.server.run_server") as mock_run_server:
            run_server_from_config(mock_agent)

        mock_run_server.assert_called_once()
        passed_agent = mock_run_server.call_args[0][0]
        assert passed_agent is mock_agent


# ---------------------------------------------------------------------------
# Error handlers
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_server_error_handler_returns_json_500() -> None:
    """An unhandled exception in an endpoint returns a JSON 500 response."""
    async with mock_app(raise_app_exceptions=False) as f:
        with patch(
            "robotsix_chat.chat.server._load_ui_html",
            side_effect=RuntimeError("UI resource missing"),
        ):
            response = await f.client.get("/")

    assert response.status_code == 500
    data = response.json()
    assert data["error"] == "internal server error"
    assert "correlation_id" in data


# ---------------------------------------------------------------------------
# Unknown routes
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_unknown_route_returns_404_json() -> None:
    """Return a JSON 404 for unknown routes."""
    async with mock_app() as f:
        response = await f.client.get("/nonexistent")

    assert response.status_code == 404
    data = response.json()
    assert data["error"] == "not found"
    assert "correlation_id" in data


@pytest.mark.asyncio
async def test_wrong_method_on_known_route_returns_405() -> None:
    """Return 405 when using the wrong HTTP method on a known route."""
    async with mock_app() as f:
        # POST /health is not a valid endpoint — Starlette returns 405.
        response = await f.client.post("/health")

    assert response.status_code == 405


# ---------------------------------------------------------------------------
# Error envelope consistency
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_error_envelope_top_level_keys_consistent() -> None:
    """A 400, 404, forced 500, and validation error all share the same top-level keys.

    The error envelope must always contain ``error`` (a string message) and
    ``correlation_id`` (a string, possibly empty in tests) so API clients
    never have to branch on which key appeared.
    """
    expected_keys = {"error", "correlation_id"}

    async with mock_app(raise_app_exceptions=False) as f:
        # -- 400: invalid JSON body ---------------------------------------
        r400 = await f.client.post(
            "/chat",
            content=b"not json",
            headers={"Content-Type": "application/json"},
        )
        assert r400.status_code == 400
        d400 = r400.json()
        assert set(d400.keys()) == expected_keys
        assert isinstance(d400["error"], str)

        # -- 404: unknown route -------------------------------------------
        r404 = await f.client.get("/nonexistent")
        assert r404.status_code == 404
        d404 = r404.json()
        assert set(d404.keys()) == expected_keys
        assert isinstance(d404["error"], str)

        # -- 500: forced internal error -----------------------------------
        with patch(
            "robotsix_chat.chat.server._load_ui_html",
            side_effect=RuntimeError("boom"),
        ):
            r500 = await f.client.get("/")
        assert r500.status_code == 500
        d500 = r500.json()
        assert set(d500.keys()) == expected_keys
        assert isinstance(d500["error"], str)


# ---------------------------------------------------------------------------
# Browser UI serving
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_ui_served_at_root_by_default() -> None:
    """``GET /`` returns the bundled browser chat UI HTML."""
    async with mock_app() as f:
        response = await f.client.get("/")

    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/html")
    assert "<!DOCTYPE html>" in response.text
    assert "robotsix-agent-comm" in response.text or "Chat" in response.text


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "timeout, expect_substring",
    [
        (30, 'content="30"'),
        (5, 'content="5"'),
        (0, 'content="0"'),
    ],
)
async def test_ui_injects_idle_timeout(timeout: int, expect_substring: str) -> None:
    """``GET /`` injects the configured ``idle_timeout_minutes`` into a meta tag."""
    async with mock_app(idle_timeout_minutes=timeout) as f:
        response = await f.client.get("/")

    assert response.status_code == 200
    assert expect_substring in response.text
    # No unsubstituted placeholder remains.
    assert "{{ IDLE_TIMEOUT_MINUTES }}" not in response.text


@pytest.mark.asyncio
async def test_ui_injects_message_queue() -> None:
    """``GET /`` references the external chat.js script."""
    async with mock_app() as f:
        response = await f.client.get("/")

    assert response.status_code == 200
    assert 'src="/static/chat.js"' in response.text


@pytest.mark.asyncio
async def test_ui_renders_event_stream_wiring() -> None:
    """``GET /`` references the external chat.css and chat.js files.

    The served HTML must reference the CSS and JS for the UI.
    (The subsession-panel JS markup is covered by
    ``scripts/check_sse_event_types.py``, which cross-checks the
    frame-type literals against ``events.py``.)
    """
    async with mock_app() as f:
        response = await f.client.get("/")

    assert response.status_code == 200
    assert 'href="/static/chat.css"' in response.text
    assert 'src="/static/chat.js"' in response.text


@pytest.mark.asyncio
async def test_ui_disabled_returns_404() -> None:
    """With ``serve_ui=False`` the root path is not registered."""
    async with mock_app(serve_ui=False) as f:
        response = await f.client.get("/")

    assert response.status_code == 404


# ---------------------------------------------------------------------------
# CORS
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "cors_allow_origins, expect_header",
    [
        (None, False),
        (["https://ui.example.com"], True),
    ],
)
async def test_cors_headers(
    cors_allow_origins: list[str] | None,
    expect_header: bool,
) -> None:
    """CORS ``access-control-allow-origin`` is present only when configured."""
    kwargs: dict[str, Any] = {}
    if cors_allow_origins is not None:
        kwargs["cors_allow_origins"] = cors_allow_origins
    async with mock_app(**kwargs) as f:
        response = await f.client.post(
            "/chat",
            json={"message": "hi"},
            headers={"Origin": "https://ui.example.com"},
        )

    if expect_header:
        assert response.headers.get("access-control-allow-origin") == (
            "https://ui.example.com"
        )
    else:
        assert "access-control-allow-origin" not in response.headers


# ---------------------------------------------------------------------------
# HTTP security headers / SSE response headers
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["/health", "/", "/docs", "/does-not-exist"])
async def test_security_headers_on_every_response(path: str) -> None:
    """SecureASGIMiddleware decorates every response, including errors."""
    async with mock_app() as f:
        response = await f.client.get(path)

    assert response.headers["x-content-type-options"] == "nosniff"
    assert response.headers["x-frame-options"] == "SAMEORIGIN"
    assert response.headers["referrer-policy"] == "strict-origin-when-cross-origin"
    assert "strict-transport-security" in response.headers
    assert "permissions-policy" in response.headers
    csp = response.headers["content-security-policy"]
    assert "default-src 'self'" in csp
    assert "script-src-attr 'none'" in csp
    assert "'unsafe-inline'" not in csp.split("script-src ")[1].split(";")[0]


@pytest.mark.asyncio
async def test_csp_allows_swagger_inline_script_by_hash() -> None:
    """The /docs inline bootstrap script's SHA-256 is in the CSP script-src."""
    import hashlib

    async with mock_app() as f:
        response = await f.client.get("/docs")

    parts = response.text.split("<script>")
    assert len(parts) == 2
    inline = parts[1].split("</script>", 1)[0]
    digest = base64.b64encode(hashlib.sha256(inline.encode()).digest()).decode()
    assert f"'sha256-{digest}'" in response.headers["content-security-policy"]


@pytest.mark.asyncio
async def test_chat_sse_response_headers() -> None:
    """POST /chat streams with the anti-buffering SSE header set."""
    async with mock_app() as f:
        response = await f.client.post("/chat", json={"message": "hi"})

    assert response.headers["content-type"] == SSE_CONTENT_TYPE
    assert response.headers["cache-control"] == "no-cache"
    assert response.headers["connection"] == "keep-alive"
    assert response.headers["x-accel-buffering"] == "no"


def test_sse_response_factory_headers() -> None:
    """sse_response() defines the SSE header set once; extra headers merge."""
    from robotsix_chat.chat.server.routes._shared import sse_response

    async def gen() -> AsyncIterator[bytes]:
        yield b": keepalive\n\n"

    response = sse_response(gen(), headers={"X-Extra": "1"})
    assert response.headers["content-type"] == SSE_CONTENT_TYPE
    assert response.headers["cache-control"] == "no-cache"
    assert response.headers["connection"] == "keep-alive"
    assert response.headers["x-accel-buffering"] == "no"
    assert response.headers["x-extra"] == "1"


# ---------------------------------------------------------------------------
# Correlation ID header
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_fleet_correlation_id_header_preferred_in_response() -> None:
    """Echo the fleet-standard correlation headers back in the response.

    The shared robotsix-http correlation middleware reads the first of
    ``X-Correlation-ID`` / ``X-Request-ID`` and echoes it back on
    ``X-Correlation-ID``.
    """
    async with mock_app() as f:
        response = await f.client.get(
            "/health",
            headers={
                "X-Correlation-ID": "cid-fleet",
                "X-Request-ID": "cid-request",
            },
        )

    assert response.status_code == 200
    assert response.headers["X-Correlation-ID"] == "cid-fleet"


@pytest.mark.asyncio
async def test_request_id_header_fallback_in_response() -> None:
    """Echo ``X-Request-ID`` back on ``X-Correlation-ID`` when no fleet id is sent."""
    request_id = "11111111-1111-1111-1111-111111111111"
    async with mock_app() as f:
        response = await f.client.get("/health", headers={"X-Request-ID": request_id})

    assert response.status_code == 200
    assert response.headers["X-Correlation-ID"] == request_id


@pytest.mark.asyncio
async def test_custom_correlation_id_header_in_response() -> None:
    """A custom request-id header (``correlation_id_header``) is still read.

    The fleet-standard ``X-Correlation-ID`` remains the response header; the
    custom ``correlation_id_header`` supplies the request-id source read after
    ``X-Correlation-ID``.
    """
    request_id = "11111111-1111-1111-1111-111111111111"
    async with mock_app(correlation_id_header="X-Custom-ID") as f:
        response = await f.client.get("/health", headers={"X-Custom-ID": request_id})

    assert response.status_code == 200
    assert response.headers["X-Correlation-ID"] == request_id


# ---------------------------------------------------------------------------
# Subsession registry wiring
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_subsession_registry_wired_into_app_state() -> None:
    """``subsession_registry``/``subsession_delivery`` land on ``app.state``."""
    from robotsix_chat.chat.events import EventBus

    bus = EventBus()
    registry = SubsessionRegistry(event_sink=bus, store_path=None)

    async with mock_app(subsession_registry=registry, event_bus=bus) as f:
        assert f.app.state.subsession_registry is registry
        assert f.app.state.event_bus is bus


@pytest.mark.asyncio
async def test_subsession_registry_defaults_to_none() -> None:
    """Without the kwargs, ``app.state`` stores ``None`` for both."""
    async with mock_app() as f:
        assert f.app.state.subsession_registry is None
        assert f.app.state.subsession_delivery is None


@pytest.mark.asyncio
async def test_resume_hook_passed_through_mock_app() -> None:
    """The ``on_startup`` callable is threaded through ``create_app``."""
    from unittest.mock import MagicMock

    hook = MagicMock()

    async with mock_app(on_startup=hook) as f:
        pass  # mock_app doesn't run the lifespan, but the hook is wired

    # The hook was passed through; the lifespan stores it but doesn't call
    # it until the ASGI server starts.  We can verify it's been retained.
    # (We can't easily assert it's stored because Starlette's lifespan is
    # internal, but the app was built without error.)
    assert f.app.state.subsession_registry is None  # default


# ---------------------------------------------------------------------------
# GET /subsessions — list endpoint
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("method", "path_factory", "payload", "expected_error"),
    [
        pytest.param(
            "get",
            lambda _: "/subsessions",
            None,
            "session_id query parameter is required",
            id="list_missing_session_id",
        ),
        pytest.param(
            "post",
            lambda info: f"/subsessions/{info.id}/message",
            {"json": {"text": ""}},
            "text",
            id="message_empty_text",
        ),
        pytest.param(
            "post",
            lambda info: f"/subsessions/{info.id}/message",
            {"json": {}},
            "text",
            id="message_missing_text_field",
        ),
    ],
)
async def test_subsessions_validation_errors(
    method: str,
    path_factory: Callable[[SubsessionInfo], str],
    payload: dict[str, object] | None,
    expected_error: str,
) -> None:
    """Subsessions endpoints return 400 for invalid requests."""
    registry = SubsessionRegistry(store_path=None)
    info = _register_subsession(registry, owner="sess-a")
    path = path_factory(info)

    async with mock_app(subsession_registry=registry) as f:
        client_method = getattr(f.client, method)
        if payload is not None:
            response = await client_method(path, **payload)
        else:
            response = await client_method(path)

    assert response.status_code == 400
    assert expected_error in response.json()["error"]


@pytest.mark.asyncio
async def test_subsessions_list_no_registry_returns_503() -> None:
    """``GET /subsessions?session_id=x`` returns 503 when not wired."""
    async with mock_app() as f:
        response = await f.client.get("/subsessions?session_id=s1")

    assert response.status_code == 503
    data = response.json()
    assert data["error"] == "subsessions feature not enabled"
    assert "correlation_id" in data


@pytest.mark.asyncio
async def test_subsessions_list_returns_owner_tree() -> None:
    """``GET /subsessions?session_id=x`` returns that session's snapshots."""
    registry = SubsessionRegistry(store_path=None)
    a = _register_subsession(registry, owner="sess-a", title="first")
    b = _register_subsession(
        registry,
        owner="sess-a",
        kind=SubsessionKind.PERIODIC,
        title="second",
        interval_seconds=60.0,
    )
    registry.mark_closed(b.id, summary="done", reason="completed")
    _register_subsession(registry, owner="sess-b", title="foreign")

    async with mock_app(subsession_registry=registry) as f:
        response = await f.client.get("/subsessions?session_id=sess-a")

    assert response.status_code == 200
    subsessions = response.json()["subsessions"]
    # Whole tree including terminal entries, oldest first, no transcripts.
    assert [s["subsession_id"] for s in subsessions] == [a.id, b.id]
    for snapshot in subsessions:
        assert "transcript" not in snapshot
        for key in (
            "subsession_id",
            "kind",
            "owner_session_id",
            "parent_id",
            "depth",
            "title",
            "prompt",
            "model_level",
            "status",
            "created_at",
            "last_activity_at",
            "interval_seconds",
            "next_run_at",
            "include_previous_result",
            "runs",
            "max_runs",
            "last_result",
            "summary",
            "close_reason",
            "error",
        ):
            assert key in snapshot, f"missing snapshot key {key!r}"
    assert subsessions[1]["status"] == SubsessionStatus.CLOSED.value
    assert subsessions[1]["summary"] == "done"


# ---------------------------------------------------------------------------
# GET /subsessions/{id} and /transcript
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_subsessions_get_unknown_returns_404() -> None:
    """``GET /subsessions/{id}`` for an unknown id returns 404."""
    async with mock_app(subsession_registry=SubsessionRegistry(store_path=None)) as f:
        response = await f.client.get("/subsessions/ghost")

    assert response.status_code == 404
    data = response.json()
    assert "unknown subsession" in data["error"]
    assert "ghost" in data["error"]
    assert "correlation_id" in data


@pytest.mark.asyncio
async def test_subsessions_get_returns_snapshot_with_transcript() -> None:
    """``GET /subsessions/{id}`` returns the snapshot plus its transcript."""
    registry = SubsessionRegistry(store_path=None)
    info = _register_subsession(registry, owner="sess-a", title="detailed")
    registry.append_transcript(info.id, "assistant", "working on it")

    async with mock_app(subsession_registry=registry) as f:
        response = await f.client.get(f"/subsessions/{info.id}")

    assert response.status_code == 200
    data = response.json()
    assert data["subsession_id"] == info.id
    assert data["title"] == "detailed"
    assert len(data["transcript"]) == 1
    entry = data["transcript"][0]
    assert entry["role"] == "assistant"
    assert entry["text"] == "working on it"
    assert isinstance(entry["timestamp"], int | float)


@pytest.mark.asyncio
async def test_subsessions_transcript_endpoint() -> None:
    """``GET /subsessions/{id}/transcript`` returns transcript only."""
    registry = SubsessionRegistry(store_path=None)
    info = _register_subsession(registry, owner="sess-a")
    registry.append_transcript(info.id, "user", "a question")
    registry.append_transcript(info.id, "assistant", "an answer")

    async with mock_app(subsession_registry=registry) as f:
        response = await f.client.get(f"/subsessions/{info.id}/transcript")
        missing = await f.client.get("/subsessions/ghost/transcript")

    assert response.status_code == 200
    data = response.json()
    assert data["subsession_id"] == info.id
    assert [(e["role"], e["text"]) for e in data["transcript"]] == [
        ("user", "a question"),
        ("assistant", "an answer"),
    ]
    assert missing.status_code == 404


# ---------------------------------------------------------------------------
# POST /subsessions/{id}/message
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_subsessions_message_unknown_returns_404() -> None:
    """Messaging an unknown subsession returns 404."""
    async with mock_app(subsession_registry=SubsessionRegistry(store_path=None)) as f:
        response = await f.client.post(
            "/subsessions/ghost/message", json={"text": "hello"}
        )

    assert response.status_code == 404
    data = response.json()
    assert "unknown subsession" in data["error"]
    assert "ghost" in data["error"]


@pytest.mark.asyncio
async def test_subsessions_message_terminal_returns_409() -> None:
    """Messaging a terminal subsession returns 409."""
    registry = SubsessionRegistry(store_path=None)
    info = _register_subsession(registry, owner="sess-a")
    registry.mark_closed(info.id, summary="done", reason="completed")

    async with mock_app(subsession_registry=registry) as f:
        response = await f.client.post(
            f"/subsessions/{info.id}/message", json={"text": "too late"}
        )

    assert response.status_code == 409
    data = response.json()
    assert "not active" in data["error"]
    assert info.id in data["error"]


@pytest.mark.asyncio
async def test_subsessions_message_queues_into_inbox_and_transcript() -> None:
    """A valid message returns 202 and lands in the inbox and transcript."""
    registry = SubsessionRegistry(store_path=None)
    info = _register_subsession(registry, owner="sess-a")

    async with mock_app(subsession_registry=registry) as f:
        response = await f.client.post(
            f"/subsessions/{info.id}/message", json={"text": "user says hi"}
        )

    assert response.status_code == 202
    assert response.json() == {"subsession_id": info.id, "status": "queued"}

    # Transcripted immediately with role "user"...
    assert [(e.role, e.text) for e in info.transcript] == [("user", "user says hi")]
    # ...and queued for the worker's next turn boundary.
    queued = registry.drain_inbox(info.id)
    assert [(m.role, m.text) for m in queued] == [("user", "user says hi")]


# ---------------------------------------------------------------------------
# POST /subsessions/{id}/close
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_subsessions_close_unknown_returns_404() -> None:
    """Closing an unknown subsession returns 404."""
    async with mock_app(subsession_registry=SubsessionRegistry(store_path=None)) as f:
        response = await f.client.post("/subsessions/ghost/close")

    assert response.status_code == 404


@pytest.mark.asyncio
async def test_subsessions_close_terminal_is_idempotent() -> None:
    """Closing an already-terminal subsession returns ``closed: false``."""
    registry = SubsessionRegistry(store_path=None)
    info = _register_subsession(registry, owner="sess-a")
    registry.mark_closed(info.id, summary="done", reason="completed")

    async with mock_app(subsession_registry=registry) as f:
        response = await f.client.post(f"/subsessions/{info.id}/close")

    assert response.status_code == 200
    assert response.json() == {
        "subsession_id": info.id,
        "closed": False,
        "status": SubsessionStatus.CLOSED.value,
    }


@pytest.mark.asyncio
async def test_subsessions_close_cancels_worker_and_delivers_summary() -> None:
    """Closing a live subsession cancels its worker and delivers a summary."""
    from contextlib import suppress

    from tests.common.subsession_fakes import FakeAgent, build_env, wait_until

    gate = asyncio.Event()  # never set — the worker stays mid-turn
    agent = FakeAgent(["never"], gate=gate)
    env = build_env(agent=agent)

    sub_id = spawn_subsession(
        env=env,
        kind=SubsessionKind.TASK,
        owner_session_id="sess-live",
        parent_id=None,
        depth=1,
        title="long job",
        prompt="work forever",
        model_level=3,
    )
    await wait_until(lambda: len(agent.calls) == 1)
    env.registry.append_transcript(sub_id, "assistant", "half done")
    worker = env.registry._running[sub_id]

    async with mock_app(
        conversation_store=env.conversation_store,
        subsession_registry=env.registry,
        subsession_delivery=env.delivery,
    ) as f:
        response = await f.client.post(f"/subsessions/{sub_id}/close")

    assert response.status_code == 200
    data = response.json()
    assert data["subsession_id"] == sub_id
    assert data["closed"] is True
    assert data["summary"].startswith("Closed by user.")
    assert "half done" in data["summary"]

    with suppress(asyncio.CancelledError):
        await asyncio.wait_for(worker, 2.0)

    info = env.registry.get(sub_id)
    assert info is not None
    assert info.status is SubsessionStatus.CLOSED
    assert info.close_reason == "closed by user"

    # The summary was delivered to the owning session (delivery wired).
    history = env.conversation_store.history("sess-live")
    assert len(history) == 1
    assert history[0][0].startswith(f"[Subsession {sub_id[:8]} (task)")
    assert "half done" in history[0][1]


# ---------------------------------------------------------------------------
# create_agent_from_settings — subsession wiring
# ---------------------------------------------------------------------------


def test_create_agent_model_level_override() -> None:
    """``model_level`` overrides ``settings.chat_default_model_level``."""
    settings = Settings(chat_default_model_level=2, openrouter_api_key="sk-key")

    agent = create_agent_from_settings("Be terse.", settings=settings, model_level=2)

    assert agent._model_level == 2
    # Level 2 → openrouter (key-bearing), so the key is forwarded.
    assert agent._api_key == "sk-key"  # pragma: allowlist secret


def test_main_agent_gets_per_request_subsession_tools_factory() -> None:
    """With an env and no ctx, subsession tools are built per request."""
    from tests.common.subsession_fakes import build_env

    settings = Settings()
    env = build_env()

    agent = create_agent_from_settings(settings=settings, subsession_env=env)

    assert agent._request_tools_factory is not None
    per_request = agent._request_tools_factory("sess-1")
    names = [t.__name__ for t in per_request]
    assert names == [
        "spawn_subsession",
        "message_subsession",
        "close_subsession",
        "list_subsessions",
        "check_monitor",
    ]


def test_subsession_agent_gets_static_tools_with_complete() -> None:
    """With a ctx and close state, the tools are baked in statically."""
    from robotsix_chat.subsessions import CloseState, SubsessionContext
    from tests.common.subsession_fakes import build_env

    settings = Settings()
    env = build_env()
    ctx = SubsessionContext(owner_session_id="sess-1", subsession_id="sub-1", depth=1)

    agent = create_agent_from_settings(
        settings=settings,
        subsession_env=env,
        subsession_ctx=ctx,
        subsession_close_state=CloseState(),
    )

    assert agent._request_tools_factory is None
    names = [getattr(t, "__name__", "") for t in agent._tools or []]
    assert "complete_subsession" in names
    assert "spawn_subsession" in names


def test_bare_agent_has_no_subsession_tools() -> None:
    """Without a subsession env, no subsession tools are attached."""
    agent = create_agent_from_settings(settings=Settings())

    assert agent._request_tools_factory is None
    names = [getattr(t, "__name__", "") for t in agent._tools or []]
    assert "spawn_subsession" not in names
    assert "complete_subsession" not in names


def test_costly_tier_subsession_gets_orchestration_directive() -> None:
    """A subsession built at level >=3 receives the orchestration directive."""
    from robotsix_chat.subsessions import CloseState, SubsessionContext
    from robotsix_chat.subsessions.models import (
        COSTLY_TIER_ORCHESTRATION_DIRECTIVE,
    )
    from tests.common.subsession_fakes import build_env

    settings = Settings()
    env = build_env()
    ctx = SubsessionContext(owner_session_id="sess-1", subsession_id="sub-1", depth=1)

    agent = create_agent_from_settings(
        settings=settings,
        subsession_env=env,
        subsession_ctx=ctx,
        subsession_close_state=CloseState(),
        model_level=3,
    )

    assert COSTLY_TIER_ORCHESTRATION_DIRECTIVE in agent._instruction


def test_cheap_tier_subsession_has_no_orchestration_directive() -> None:
    """A subsession built at level <3 does not get the orchestration directive."""
    from robotsix_chat.subsessions import CloseState, SubsessionContext
    from robotsix_chat.subsessions.models import (
        COSTLY_TIER_ORCHESTRATION_DIRECTIVE,
    )
    from tests.common.subsession_fakes import build_env

    settings = Settings(openrouter_api_key="sk-key")
    env = build_env()
    ctx = SubsessionContext(owner_session_id="sess-1", subsession_id="sub-1", depth=1)

    agent = create_agent_from_settings(
        settings=settings,
        subsession_env=env,
        subsession_ctx=ctx,
        subsession_close_state=CloseState(),
        model_level=2,
    )

    assert COSTLY_TIER_ORCHESTRATION_DIRECTIVE not in agent._instruction


def test_main_agent_costly_level_has_no_orchestration_directive() -> None:
    """The directive targets subsessions only — the main chat agent never gets it."""
    from robotsix_chat.subsessions.models import (
        COSTLY_TIER_ORCHESTRATION_DIRECTIVE,
    )

    settings = Settings()  # level 4, no subsession ctx → main agent

    agent = create_agent_from_settings(settings=settings, model_level=4)

    assert COSTLY_TIER_ORCHESTRATION_DIRECTIVE not in agent._instruction


def test_main_agent_gets_suggestion_chip_contract() -> None:
    """The main chat agent's instruction teaches the ```suggestions block.

    The contract must be code-level (not sourced from the operator-editable
    config document) so it holds for every session regardless of config edits.
    """
    from robotsix_chat.chat.server.agent_factory import _SUGGESTIONS_INSTRUCTION

    settings = Settings(agent_instruction="You are terse.")

    agent = create_agent_from_settings(settings=settings)

    assert _SUGGESTIONS_INSTRUCTION in agent._instruction
    assert "```suggestions" in agent._instruction


def test_bare_agent_has_no_suggestion_chip_contract() -> None:
    """A bare text-transformation agent never gets the suggestion contract."""
    from robotsix_chat.chat.server.agent_factory import _SUGGESTIONS_INSTRUCTION

    settings = Settings(agent_instruction="Be terse.")

    agent = create_agent_from_settings(settings=settings, bare=True)

    assert _SUGGESTIONS_INSTRUCTION not in agent._instruction


def test_subsession_agent_has_no_main_suggestion_contract() -> None:
    """Subsession children are excluded from the main-agent suggestion block.

    They get their own directive via ``_USER_CHAT_FIRST_TURN_NOTE`` in the
    worker instead.
    """
    from robotsix_chat.chat.server.agent_factory import _SUGGESTIONS_INSTRUCTION
    from robotsix_chat.subsessions import CloseState, SubsessionContext
    from tests.common.subsession_fakes import build_env

    settings = Settings()
    env = build_env()
    ctx = SubsessionContext(owner_session_id="sess-1", subsession_id="sub-1", depth=1)

    agent = create_agent_from_settings(
        settings=settings,
        subsession_env=env,
        subsession_ctx=ctx,
        subsession_close_state=CloseState(),
        model_level=3,
    )

    assert _SUGGESTIONS_INSTRUCTION not in agent._instruction


# ---------------------------------------------------------------------------
# Chat endpoint — subsession tool scoping via client_id
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_chat_endpoint_passes_session_id_as_client_id() -> None:
    """``/chat`` scopes the per-request tools to the SESSION id.

    Even when the browser sends its own ``client_id``, the agent receives
    the session id as ``client_id`` so spawned subsessions (and their SSE
    frames) land in the owning chat session.
    """
    async with mock_app(tokens=["ok"]) as f:
        await f.client.post(
            "/chat",
            json={
                "message": "hi",
                "session_id": "sess-42",
                "owner_id": "owner-1",
                "client_id": "browser-99",
            },
        )

    assert f.agent.session_id == "sess-42"
    assert f.agent.client_id == "sess-42"


# ---------------------------------------------------------------------------
# Message idempotency
# ---------------------------------------------------------------------------


class TestMessageIdempotency:
    """Tests for per-session message idempotency via ``MessageIdempotencyStore``."""

    @pytest.mark.asyncio
    async def test_same_message_id_concurrent(self) -> None:
        """Concurrent POSTs with same message_id → one agent call, both get reply."""
        async with mock_app(tokens=["Hello", " ", "world!"]) as f:

            async def post() -> Any:
                return await f.client.post(
                    "/chat",
                    json={
                        "message": "hi",
                        "message_id": "abc-123",
                        "session_id": "s1",
                        "owner_id": "o1",
                    },
                )

            r1, r2 = await asyncio.gather(post(), post())

        assert f.agent.call_count == 1

        frames1 = _parse_sse(r1)
        frames2 = _parse_sse(r2)

        # Both responses contain a done frame.
        assert any(f["type"] == SSE_DONE_TYPE for f in frames1)
        assert any(f["type"] == SSE_DONE_TYPE for f in frames2)

        # Both contain the same reply text.
        reply1 = "".join(
            str(f["content"]) for f in frames1 if f["type"] == SSE_TOKEN_TYPE
        )
        reply2 = "".join(
            str(f["content"]) for f in frames2 if f["type"] == SSE_TOKEN_TYPE
        )
        assert reply1 == reply2 == "Hello world!"

    @pytest.mark.asyncio
    async def test_same_message_id_sequential(self) -> None:
        """First POST completes; second with same message_id replays from store."""
        async with mock_app(tokens=["Hello", " ", "world!"]) as f:
            r1 = await f.client.post(
                "/chat",
                json={
                    "message": "hi",
                    "message_id": "abc-456",
                    "session_id": "s2",
                    "owner_id": "o2",
                },
            )
            r2 = await f.client.post(
                "/chat",
                json={
                    "message": "hi",
                    "message_id": "abc-456",
                    "session_id": "s2",
                    "owner_id": "o2",
                },
            )

        # Agent called exactly once (first request only).
        assert f.agent.call_count == 1

        frames1 = _parse_sse(r1)
        frames2 = _parse_sse(r2)

        assert any(f["type"] == SSE_DONE_TYPE for f in frames1)
        assert any(f["type"] == SSE_DONE_TYPE for f in frames2)

        # Second response replays the full reply in a single token frame.
        token_frames2 = [f for f in frames2 if f["type"] == SSE_TOKEN_TYPE]
        assert len(token_frames2) == 1
        assert token_frames2[0]["content"] == "Hello world!"

    @pytest.mark.asyncio
    async def test_distinct_message_ids_run_independently(self) -> None:
        """Two POSTs with different message_ids → two agent invocations."""
        async with mock_app(tokens=["ok"]) as f:
            await f.client.post(
                "/chat",
                json={
                    "message": "hi",
                    "message_id": "id-1",
                    "session_id": "s3",
                    "owner_id": "o3",
                },
            )
            await f.client.post(
                "/chat",
                json={
                    "message": "hi",
                    "message_id": "id-2",
                    "session_id": "s3",
                    "owner_id": "o3",
                },
            )

        assert f.agent.call_count == 2

    @pytest.mark.asyncio
    async def test_no_message_id_backward_compat(self) -> None:
        """POST without message_id field — agent runs, reply returned, no error."""
        async with mock_app(tokens=["ok"]) as f:
            response = await f.client.post(
                "/chat",
                json={
                    "message": "hi",
                    "session_id": "s4",
                    "owner_id": "o4",
                },
            )

        assert response.status_code == 200
        assert f.agent.call_count == 1
        frames = _parse_sse(response)
        assert any(f["type"] == SSE_DONE_TYPE for f in frames)
        assert any(f["type"] == SSE_TOKEN_TYPE for f in frames)

    @pytest.mark.asyncio
    async def test_retry_after_stream_error_reruns(self) -> None:
        """First POST errors → no completed entry → second POST re-runs agent."""
        # First app instance raises an error.
        async with mock_app(
            error=RuntimeError("boom"),
            tokens=["ok"],  # won't be reached
        ) as f1:
            r1 = await f1.client.post(
                "/chat",
                json={
                    "message": "hi",
                    "message_id": "abc",
                    "session_id": "s5",
                    "owner_id": "o5",
                },
            )

        frames1 = _parse_sse(r1)
        assert any(f["type"] == SSE_ERROR_TYPE for f in frames1)
        assert not any(f["type"] == SSE_DONE_TYPE for f in frames1)

        # Second app instance with a non-erroring agent.
        async with mock_app(tokens=["ok"]) as f2:
            r2 = await f2.client.post(
                "/chat",
                json={
                    "message": "hi",
                    "message_id": "abc",
                    "session_id": "s5",
                    "owner_id": "o5",
                },
            )

        assert f2.agent.call_count == 1
        frames2 = _parse_sse(r2)
        assert any(f["type"] == SSE_DONE_TYPE for f in frames2)

    @pytest.mark.asyncio
    async def test_history_read_under_lock(self) -> None:
        """Second message sees the first message's reply in agent.history."""
        store = ConversationStore()

        async with mock_app(tokens=["first reply"], conversation_store=store) as f1:
            await f1.client.post(
                "/chat",
                json={
                    "message": "msg1",
                    "message_id": "id-a",
                    "session_id": "s6",
                    "owner_id": "o6",
                },
            )

        async with mock_app(tokens=["second reply"], conversation_store=store) as f2:
            await f2.client.post(
                "/chat",
                json={
                    "message": "msg2",
                    "message_id": "id-b",
                    "session_id": "s6",
                    "owner_id": "o6",
                },
            )

        # The second call's agent.history must include the first message's reply.
        assert f2.agent.history == [("msg1", "first reply")]


class TestExportLangfuseEnv:
    """Env export for the main-agent Langfuse exporter."""

    _VARS = (
        "LANGFUSE_PUBLIC_KEY",
        "LANGFUSE_SECRET_KEY",
        "LANGFUSE_HOST",
        "LANGFUSE_BASE_URL",
    )

    def test_exports_base_url_and_host(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Both host names are exported: llmio reads LANGFUSE_BASE_URL."""
        for var in self._VARS:
            monkeypatch.delenv(var, raising=False)
        sk = "sk-lf-test"  # pragma: allowlist secret
        settings = Settings(
            langfuse=LangfuseSettings(
                host="https://langfuse.example.com",
                projects={
                    "robotsix-chat": LangfuseProjectCreds(
                        public_key=SecretStr("pk-lf-test"),
                        secret_key=SecretStr(sk),
                    )
                },
            )
        )

        _export_langfuse_env(settings)

        assert os.environ["LANGFUSE_PUBLIC_KEY"] == "pk-lf-test"
        assert os.environ["LANGFUSE_SECRET_KEY"] == sk
        assert os.environ["LANGFUSE_HOST"] == "https://langfuse.example.com"
        assert os.environ["LANGFUSE_BASE_URL"] == "https://langfuse.example.com"
        # _export_langfuse_env assigns os.environ directly.  For vars that
        # were absent before the test, monkeypatch.delenv(raising=False)
        # registered no teardown, so remove them explicitly — otherwise the
        # exported credentials leak into later tests (the suite runs under
        # pytest-randomly) and make run_server_from_config's
        # _setup_observability attempt uninstalled ``opentelemetry.exporter``
        # imports.
        for var in self._VARS:
            os.environ.pop(var, None)

    def test_noop_without_public_key(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Absent credentials leave the environment untouched."""
        for var in self._VARS:
            monkeypatch.delenv(var, raising=False)

        _export_langfuse_env(Settings())

        for var in self._VARS:
            assert var not in os.environ

    def test_overrides_pre_existing_env(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Config values overwrite pre-existing env vars (setdefault→direct)."""
        monkeypatch.setenv("LANGFUSE_PUBLIC_KEY", "pk-stale")
        monkeypatch.setenv("LANGFUSE_SECRET_KEY", "sk-stale")
        monkeypatch.setenv("LANGFUSE_HOST", "https://stale.example.com")
        monkeypatch.setenv("LANGFUSE_BASE_URL", "https://stale.example.com")

        sk = "sk-config"  # pragma: allowlist secret
        settings = Settings(
            langfuse=LangfuseSettings(
                host="https://config.example.com",
                projects={
                    "robotsix-chat": LangfuseProjectCreds(
                        public_key=SecretStr("pk-config"),
                        secret_key=SecretStr(sk),
                    )
                },
            )
        )

        _export_langfuse_env(settings)

        assert os.environ["LANGFUSE_PUBLIC_KEY"] == "pk-config"
        assert os.environ["LANGFUSE_SECRET_KEY"] == sk
        assert os.environ["LANGFUSE_HOST"] == "https://config.example.com"
        assert os.environ["LANGFUSE_BASE_URL"] == "https://config.example.com"


# ---------------------------------------------------------------------------
# Chat endpoint — client disconnect resilience
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_chat_endpoint_persists_on_client_disconnect() -> None:
    """Persist the reply to conversation history even when the client disconnects."""
    from starlette.requests import Request
    from starlette.responses import StreamingResponse

    from robotsix_chat.chat.server.routes import chat_endpoint

    async with mock_app(tokens=["Hello", " ", "world!"]) as f:
        session_id = "test-disconnect-persist"
        owner_id = "owner-disconnect"

        body = json.dumps(
            {"message": "hello", "session_id": session_id, "owner_id": owner_id}
        ).encode()

        body_sent = False

        async def receive() -> dict[str, object]:
            nonlocal body_sent
            if not body_sent:
                body_sent = True
                return {
                    "type": "http.request",
                    "body": body,
                    "more_body": False,
                }
            return {"type": "http.disconnect"}

        scope: dict[str, object] = {
            "type": "http",
            "http_version": "1.1",
            "method": "POST",
            "scheme": "http",
            "server": ("testserver", 80),
            "client": ("testclient", 50000),
            "path": "/chat",
            "query_string": b"",
            "headers": [
                (b"content-type", b"application/json"),
            ],
            "app": f.app,
        }

        request = Request(scope, receive)
        response = await chat_endpoint(request)
        assert isinstance(response, StreamingResponse)

        body_iter = response.body_iterator
        # Consume the heartbeat to confirm the stream started.
        chunk = await asyncio.wait_for(body_iter.__anext__(), timeout=2.0)
        assert chunk == b": keepalive\n\n"

        # Simulate client disconnect.
        await body_iter.aclose()

        # The turn must be persisted despite the disconnect — by the
        # background coalescer task, eventually (the stream no longer holds
        # the request open until completion).
        turns: list[tuple[str, str]] = []
        for _ in range(500):
            turns = f.app.state.conversation_store.history(session_id)
            if turns:
                break
            await asyncio.sleep(0.01)
        assert len(turns) == 1
        assert turns[0] == ("hello", "Hello world!")


# ---------------------------------------------------------------------------
# Message coalescing — rapid-fire messages batched into a single agent run
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_coalescer_concatenates_rapid_messages() -> None:
    """Two rapid messages in the same session are concatenated into one agent run."""
    async with mock_app(tokens=["ok"], message_coalesce_seconds=0.0) as f:
        session_id = "s1"
        owner_id = "o1"

        # Send two messages simultaneously (fire-and-forget, let both land
        # before the coalescer's debounce fires).
        t1 = asyncio.create_task(
            f.client.post(
                "/chat",
                json={
                    "message": "msg1",
                    "session_id": session_id,
                    "owner_id": owner_id,
                },
            )
        )
        t2 = asyncio.create_task(
            f.client.post(
                "/chat",
                json={
                    "message": "msg2",
                    "session_id": session_id,
                    "owner_id": owner_id,
                },
            )
        )
        responses = await asyncio.gather(t1, t2)

        # Both responses are successful SSE streams.
        for r in responses:
            assert r.status_code == 200
            assert r.headers["content-type"] == SSE_CONTENT_TYPE

        # The agent should have been called exactly once.
        assert f.agent.call_count == 1

        # The concatenated message should contain both messages in order.
        assert "msg1" in f.agent.called_with
        assert "msg2" in f.agent.called_with
        assert f.agent.called_with.index("msg1") < f.agent.called_with.index("msg2")

        # The separator should be present between the two messages.
        assert f.app.state.message_coalescer.MESSAGE_SEPARATOR in f.agent.called_with

        # Only one turn should be recorded in conversation history.
        turns = f.app.state.conversation_store.history(session_id)
        assert len(turns) == 1


@pytest.mark.asyncio
async def test_chat_turn_mirrored_to_event_bus() -> None:
    """A foreground /chat turn is mirrored onto the EventBus.

    It publishes chat_turn_started / chat_token / chat_turn_done so other
    views can re-attach to the live turn.
    """
    from robotsix_chat.chat.events import (
        SSE_CHAT_TOKEN_TYPE,
        SSE_CHAT_TURN_DONE_TYPE,
        SSE_CHAT_TURN_STARTED_TYPE,
    )

    async with mock_app(
        tokens=["Hello", " ", "world!"], message_coalesce_seconds=0.0
    ) as f:
        session_id = "s-mirror"
        # Subscribe before sending so the whole turn is captured.
        q = f.app.state.event_bus.subscribe(session_id)

        r = await f.client.post(
            "/chat",
            json={"message": "hi", "session_id": session_id, "owner_id": "o"},
        )
        assert r.status_code == 200

        # Drain the bus, waiting briefly for end_turn (runs in the background
        # coalescer task, just after the SSE response completes).
        frames: list[dict[str, object]] = []
        for _ in range(100):
            while not q.empty():
                frames.append(q.get_nowait())
            if frames and frames[-1]["type"] == SSE_CHAT_TURN_DONE_TYPE:
                break
            await asyncio.sleep(0.01)

        types = [fr["type"] for fr in frames]
        assert types[0] == SSE_CHAT_TURN_STARTED_TYPE
        assert SSE_CHAT_TOKEN_TYPE in types
        assert types[-1] == SSE_CHAT_TURN_DONE_TYPE

        # A single turn_id threads the whole turn.
        turn_ids = {fr["turn_id"] for fr in frames}
        assert len(turn_ids) == 1

        # The streamed tokens reconstruct the reply.
        content = "".join(
            str(fr["content"]) for fr in frames if fr["type"] == SSE_CHAT_TOKEN_TYPE
        )
        assert content == "Hello world!"


@pytest.mark.asyncio
async def test_event_bus_turn_error_is_curated() -> None:
    """The turn-error published to the bus carries no raw exception text.

    ``end_turn(error=...)`` publishes to every subscriber of the session, so
    this path is client-facing too — not an internal-only sink.
    """
    from robotsix_chat.chat.events import SSE_CHAT_TURN_ERROR_TYPE

    secret = "/srv/app/.env token=sk-leaked https://upstream.internal/v1"
    async with mock_app(error=RuntimeError(secret), message_coalesce_seconds=0.0) as f:
        session_id = "s-error-bus"
        q = f.app.state.event_bus.subscribe(session_id)

        r = await f.client.post(
            "/chat",
            json={"message": "hi", "session_id": session_id, "owner_id": "o"},
        )
        assert r.status_code == 200

        frames: list[dict[str, object]] = []
        for _ in range(100):
            while not q.empty():
                frames.append(q.get_nowait())
            if frames and frames[-1]["type"] == SSE_CHAT_TURN_ERROR_TYPE:
                break
            await asyncio.sleep(0.01)

        error_frames = [fr for fr in frames if fr["type"] == SSE_CHAT_TURN_ERROR_TYPE]
        assert len(error_frames) == 1
        message = str(error_frames[0]["message"])
        assert secret not in message
        assert "sk-leaked" not in message
        assert message


@pytest.mark.asyncio
async def test_coalescer_single_message_passes_unchanged() -> None:
    """A single message with no racing partner is processed normally."""
    async with mock_app(tokens=["ok"], message_coalesce_seconds=0.0) as f:
        session_id = "s-solo"
        owner_id = "o-solo"

        r = await f.client.post(
            "/chat",
            json={
                "message": "just one message",
                "session_id": session_id,
                "owner_id": owner_id,
            },
        )
        assert r.status_code == 200
        assert f.agent.call_count == 1
        assert f.agent.called_with == "just one message"

        # No separator in a single-message batch.
        sep = f.app.state.message_coalescer.MESSAGE_SEPARATOR
        assert sep not in f.agent.called_with


@pytest.mark.asyncio
async def test_coalescer_separate_sessions_processed_independently() -> None:
    """Messages for different sessions are not batched together."""
    async with mock_app(tokens=["ok"], message_coalesce_seconds=0.0) as f:
        t1 = asyncio.create_task(
            f.client.post(
                "/chat",
                json={
                    "message": "session-a",
                    "session_id": "sa",
                    "owner_id": "oa",
                },
            )
        )
        t2 = asyncio.create_task(
            f.client.post(
                "/chat",
                json={
                    "message": "session-b",
                    "session_id": "sb",
                    "owner_id": "ob",
                },
            )
        )
        await asyncio.gather(t1, t2)

        # Each session triggers its own agent run.
        assert f.agent.call_count == 2


@pytest.mark.asyncio
async def test_coalescer_second_batch_after_first_completes() -> None:
    """Messages arriving after the first batch completes start a new batch."""
    async with mock_app(tokens=["ok"], message_coalesce_seconds=0.0) as f:
        session_id = "s-batch"
        owner_id = "o-batch"

        # First batch.
        await f.client.post(
            "/chat",
            json={
                "message": "batch1-msg1",
                "session_id": session_id,
                "owner_id": owner_id,
            },
        )
        assert f.agent.call_count == 1

        # After the first batch completes, a new message starts a fresh batch.
        await f.client.post(
            "/chat",
            json={
                "message": "batch2-msg1",
                "session_id": session_id,
                "owner_id": owner_id,
            },
        )
        assert f.agent.call_count == 2
        assert f.agent.called_with == "batch2-msg1"


# -- create_app / run_server shared-parameter sync guard --------------------


def test_create_app_and_run_server_shared_params() -> None:
    """Verify ``create_app()`` and ``run_server()`` share keyword params."""
    from inspect import signature

    from robotsix_chat.chat.server.app import (
        SHARED_PARAMS,
    )
    from robotsix_chat.chat.server.app import (
        create_app as _create_app,
    )
    from robotsix_chat.chat.server.cli import run_server as _run_server

    ca_sig = signature(_create_app)
    rs_sig = signature(_run_server)

    for name in SHARED_PARAMS:
        assert name in ca_sig.parameters, (
            f"Missing in create_app: '{name}' — add it to the signature "
            f"or remove it from SHARED_PARAMS"
        )
        assert name in rs_sig.parameters, (
            f"Missing in run_server: '{name}' — add it to the signature "
            f"or remove it from SHARED_PARAMS"
        )

        ca_default = ca_sig.parameters[name].default
        rs_default = rs_sig.parameters[name].default
        assert ca_default == rs_default, (
            f"Default mismatch for '{name}': "
            f"create_app={ca_default!r}, run_server={rs_default!r}"
        )


@pytest.mark.asyncio
async def test_failed_turn_is_persisted_to_history() -> None:
    """A turn that errors still lands in the transcript (message + error).

    Operator-reported: messages were lost when the turn failed while they
    were viewing another session — nothing was recorded on the error path.
    """

    class ExplodingAgent(MockAgent):
        async def stream(self, message: str, **kwargs: Any) -> AsyncIterator[str]:  # type: ignore[override]
            raise RuntimeError("deterministic boom")
            yield ""  # pragma: no cover

    store = ConversationStore()
    sid = cast(str, store.create_session("owner-loss")["session_id"])
    async with mock_app(conversation_store=store) as f:
        f.app.state.agent = ExplodingAgent(tokens=[])
        response = await f.client.post(
            "/chat",
            json={
                "message": "important ask",
                "session_id": sid,
                "owner_id": "owner-loss",
            },
        )
        frames = _parse_sse(response)

    assert [fr for fr in frames if fr["type"] == SSE_ERROR_TYPE]
    history = store.history(sid)
    assert len(history) == 1
    user_msg, reply = history[0][0], history[0][1]
    assert "important ask" in user_msg
    assert "turn failed" in reply


@pytest.mark.asyncio
async def test_turn_retries_transparently_on_pre_stream_quota_failure() -> None:
    """A retryable failure before any token streamed is retried in place.

    Operator-reported: having to resend messages whenever Claude is depleted
    and the backup tier hiccups. The turn loop retries (up to 3 attempts)
    when nothing has streamed yet and the failure classifies as
    budget_exhausted / rate-limit / timeout.
    """
    from robotsix_llmio.claude_sdk import ClaudeSDKUsageExhaustedError

    class FlakyAgent(MockAgent):
        """Fails the first stream call with a chained quota error."""

        attempts = 0

        async def stream(self, message: str, **kwargs: Any) -> AsyncIterator[str]:  # type: ignore[override]
            type(self).attempts += 1
            if type(self).attempts == 1:
                try:
                    raise ClaudeSDKUsageExhaustedError(
                        "You've hit your limit · resets 1pm (UTC)"
                    )
                except ClaudeSDKUsageExhaustedError:
                    raise RuntimeError(
                        "Claude Code returned an error result: success"
                    ) from None
            async for token in super().stream(message, **kwargs):
                yield token

    store = ConversationStore()
    sid = cast(str, store.create_session("owner-retry")["session_id"])
    async with mock_app(conversation_store=store) as f:
        f.app.state.agent = FlakyAgent(tokens=["recovered"])
        response = await f.client.post(
            "/chat",
            json={"message": "hi", "session_id": sid, "owner_id": "owner-retry"},
        )
        frames = _parse_sse(response)

    assert FlakyAgent.attempts == 2
    assert not [fr for fr in frames if fr["type"] == SSE_ERROR_TYPE]
    tokens = "".join(
        str(fr["content"]) for fr in frames if fr["type"] == SSE_TOKEN_TYPE
    )
    assert "recovered" in tokens


@pytest.mark.asyncio
async def test_idle_gap_never_compacts_any_session() -> None:
    """Idle compaction is gone: the trim scheduler is the ONE reduction path.

    A long-idle session with plenty of fresh turns must come back verbatim —
    the summary agent is never invoked and no compacted_summary appears
    (operator decision: one way to trim conversations across all sessions).
    """
    import time as time_mod

    store = ConversationStore()
    sid = cast(str, store.create_session("owner-idle")["session_id"])
    for i in range(5):
        store.record(sid, "owner-idle", f"q{i}", f"a{i}")

    session = store.get_session(sid)
    assert session is not None
    session.wall_last_active = time_mod.time() - 7200  # two hours idle

    summary_agent = MockAgent(tokens=["should never run"])
    async with mock_app(
        tokens=["ok"],
        summary_agent=summary_agent,
        conversation_store=store,
        idle_timeout_minutes=30,
    ) as f:
        response = await f.client.post(
            "/chat",
            json={"message": "back", "session_id": sid, "owner_id": "owner-idle"},
        )
        frames = _parse_sse(response)
        done = [fr for fr in frames if fr["type"] == SSE_DONE_TYPE][-1]

    assert done["session_id"] == sid
    assert summary_agent.call_count == 0
    assert store.get_session(sid).compacted_summary is None  # type: ignore[union-attr]
    # Agent view is the full verbatim history (5 old turns + the new one).
    assert [u for u, _ in store.agent_history(sid)] == [f"q{i}" for i in range(5)] + [
        "back"
    ]


@pytest.mark.asyncio
async def test_legacy_compacted_into_chain_still_reroutes() -> None:
    """Sessions compacted by the OLD design carry compacted_into pointers.

    Posting to such an id must land in the live end of the chain.
    """
    store = ConversationStore()
    old_sid = cast(str, store.create_session("owner-idle")["session_id"])
    live_sid = cast(str, store.create_session("owner-idle")["session_id"])
    store.get_session(old_sid).compacted_into = live_sid  # type: ignore[union-attr]

    async with mock_app(
        tokens=["ok"],
        conversation_store=store,
        idle_timeout_minutes=30,
    ) as f:
        response = await f.client.post(
            "/chat",
            json={"message": "hi", "session_id": old_sid, "owner_id": "owner-idle"},
        )
        frames = _parse_sse(response)
        done = [fr for fr in frames if fr["type"] == SSE_DONE_TYPE][-1]

    assert done["session_id"] == live_sid
    assert [u for u, _ in store.history(live_sid)] == ["hi"]
    assert store.history(old_sid) == []


# ---------------------------------------------------------------------------
# Per-turn actions log — route wiring
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_chat_turn_persists_actions() -> None:
    """Actions recorded during a turn are stored on the session."""
    from robotsix_chat.chat.actions import record_action

    class ActingAgent(MockAgent):
        """A MockAgent that performs one tool call while replying."""

        async def stream(self, message: str, **kwargs: Any) -> AsyncIterator[str]:  # type: ignore[override]
            record_action("create_ticket", {"title": message}, {"ticket_id": "T-04d8"})
            async for token in super().stream(message, **kwargs):
                yield token

    store = ConversationStore()
    sid = cast(str, store.create_session("owner-act")["session_id"])
    async with mock_app(
        conversation_store=store,
        idle_timeout_minutes=30,
    ) as f:
        f.app.state.agent = ActingAgent(tokens=["Filed."])
        await f.client.post(
            "/chat",
            json={
                "message": "file the ticket",
                "session_id": sid,
                "owner_id": "owner-act",
            },
        )
        await f.client.post(
            "/chat",
            json={"message": "and again", "session_id": sid, "owner_id": "owner-act"},
        )

    actions = store.history_actions(sid)
    assert len(actions) == 2
    assert actions[0][0].startswith("create_ticket(")
    assert "T-04d8" in actions[0][0]


# ---------------------------------------------------------------------------
# Periodic failsafe PARTIAL REPORT detection (_periodic_ensure_partial_report)
# ---------------------------------------------------------------------------


def _periodic_def():
    from robotsix_chat.config.periodic_models import PeriodicSessionDefinition

    return PeriodicSessionDefinition(
        name="mail-triage",
        initial_prompt="Review the mail queue. READ-ONLY.",
        schedule_interval_seconds=3600,
    )


def _mk_periodic_app(store, tmp_path):
    return mock_app(
        conversation_store=store,
        periodic_definitions=[_periodic_def()],
        periodic_agent_factory=lambda level: MockAgent(tokens=["ok"]),
        periodic_state_path=str(tmp_path / "state.json"),
    )


@pytest.mark.asyncio
async def test_periodic_failsafe_appends_on_empty_transcript(tmp_path):
    """An existing session with no recorded turns → the failsafe appends a report."""
    store = ConversationStore()
    async with _mk_periodic_app(store, tmp_path) as f:
        sid = str(store.create_session("periodic")["session_id"])
        handler = f.app.state.periodic_scheduler._ensure_partial_report_on_interruption
        await handler(sid)
        turns = store.history(sid)
        assert len(turns) == 1
        assert turns[-1][1].startswith("PARTIAL REPORT")


@pytest.mark.asyncio
async def test_periodic_failsafe_appends_on_whitespace_final_reply(tmp_path):
    """A whitespace-only final assistant reply → the failsafe appends a report."""
    store = ConversationStore()
    async with _mk_periodic_app(store, tmp_path) as f:
        sid = str(store.create_session("periodic")["session_id"])
        store.record(sid, "periodic", "do work", "   \n  ")
        handler = f.app.state.periodic_scheduler._ensure_partial_report_on_interruption
        await handler(sid)
        turns = store.history(sid)
        assert len(turns) == 2
        assert turns[-1][1].startswith("PARTIAL REPORT")


@pytest.mark.asyncio
async def test_periodic_failsafe_skips_on_nonempty_final_reply(tmp_path):
    """A healthy run (non-empty final reply) → nothing appended."""
    store = ConversationStore()
    async with _mk_periodic_app(store, tmp_path) as f:
        sid = str(store.create_session("periodic")["session_id"])
        store.record(sid, "periodic", "do work", "DONE: 3 items processed")
        handler = f.app.state.periodic_scheduler._ensure_partial_report_on_interruption
        await handler(sid)
        turns = store.history(sid)
        assert len(turns) == 1  # unchanged — no failsafe report appended
        assert turns[-1][1] == "DONE: 3 items processed"


# ---------------------------------------------------------------------------
# Periodic pending-subsession fallback (_periodic_report_pending_subsessions)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_periodic_report_pending_surfaces_open_user_chat(tmp_path):
    """Open user_chat panels are recorded when a crashed turn triggers the fallback."""
    store = ConversationStore()
    registry = SubsessionRegistry(store_path=None)
    async with mock_app(
        conversation_store=store,
        subsession_registry=registry,
        periodic_definitions=[_periodic_def()],
        periodic_agent_factory=lambda level: MockAgent(tokens=["ok"]),
        periodic_state_path=str(tmp_path / "state.json"),
    ) as f:
        sid = str(store.create_session("periodic")["session_id"])
        sub = _register_subsession(
            registry,
            owner=sid,
            kind=SubsessionKind.USER_CHAT,
            title="Approve deploy?",
        )
        handler = f.app.state.periodic_scheduler._report_pending_subsessions
        await handler(sid)
        turns = store.history(sid)
        assert len(turns) == 1
        recorded = turns[-1][1]
        assert "PENDING OPERATOR DECISIONS" in recorded
        assert sub.id in recorded
        assert "Approve deploy?" in recorded


@pytest.mark.asyncio
async def test_periodic_report_pending_noop_when_no_open_user_chat(tmp_path):
    """No open user_chat panels → nothing is recorded (transcript stays clean)."""
    store = ConversationStore()
    registry = SubsessionRegistry(store_path=None)
    async with mock_app(
        conversation_store=store,
        subsession_registry=registry,
        periodic_definitions=[_periodic_def()],
        periodic_agent_factory=lambda level: MockAgent(tokens=["ok"]),
        periodic_state_path=str(tmp_path / "state.json"),
    ) as f:
        sid = str(store.create_session("periodic")["session_id"])
        # A non-user_chat subsession must not be surfaced.
        _register_subsession(registry, owner=sid, kind=SubsessionKind.TASK)
        handler = f.app.state.periodic_scheduler._report_pending_subsessions
        await handler(sid)
        assert store.history(sid) == []
