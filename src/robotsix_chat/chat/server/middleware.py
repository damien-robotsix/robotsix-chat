"""Structlog context middleware for the chat server.

The shared robotsix-http correlation middleware (registered outermost by
:func:`robotsix_http.fastapi.create_correlation_id_middleware`) binds the
request's correlation id into structlog's contextvars via its
``context_field`` override (``correlation_id`` / ``request_id``).  This
middleware sits directly after it and bridges that binding onto the
``asgi_correlation_id`` contextvar that chat's error envelope reads directly,
so every log line and every client-facing error payload carries the id.
"""

from __future__ import annotations

from typing import Any

from asgi_correlation_id.context import correlation_id as _correlation_id_ctx
from structlog.contextvars import get_contextvars


class StructlogContextMiddleware:
    """ASGI middleware that bridges the structlog correlation-id to the asgi context.

    Must be placed after the correlation middleware in the middleware stack
    so the correlation id is already bound into structlog's contextvars when
    this middleware runs.
    """

    def __init__(self, app: Any) -> None:
        """Store the downstream ASGI application."""
        self.app = app

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        """Surface the structlog-bound correlation id, then delegate."""
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        correlation_id = get_contextvars().get("correlation_id", "")
        token = _correlation_id_ctx.set(correlation_id)
        try:
            await self.app(scope, receive, send)
        finally:
            _correlation_id_ctx.reset(token)
