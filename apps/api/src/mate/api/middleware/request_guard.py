"""Limits on request bodies, checked before the body is read.

FastAPI reads a whole form body, and writes it to a temp file, *before* it runs the login
dependency. Without this, anyone could fill the disk without an account. So the token is
checked before anything but a tiny body is read, and for a large file also the user's storage
and the number of parallel uploads. Only the upload routes take large bodies at all.

Pure ASGI on purpose: it must neither buffer the body nor the streaming responses.
"""

from __future__ import annotations

import re
from contextlib import nullcontext

from fastapi import HTTPException, status
from starlette.middleware.body_limit import RequestBodyLimitMiddleware
from starlette.requests import HTTPConnection
from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Receive, Scope, Send

from mate.api import rate_limit
from mate.api.auth.dependencies import ADMIN_ROLE, get_current_user, verified_user
from mate.api.config import get_settings
from mate.api.ingest.compression import human_bytes
from mate.api.storage import admission

_LOG_UPLOAD = re.compile(r"^/api/v1/event-logs(/stage|/probe-xml|/probe-json)?/?$")
_MODULE_UPLOAD = re.compile(r"^/api/v1/modules/install/?$")
# Routes of the modules themselves. Some take a document or a process model; models, plugins
# and engine extensions of hundreds of megabytes are for administrators. A large limit for
# everybody would be unsafe: a module route that expects JSON reads the body into memory.
_MODULE_ROUTE = re.compile(r"^/api/v1/modules/[^/]+/.+")

# The archive limit of `POST /modules/install` plus the form around it.
_MODULE_UPLOAD_BYTES = 51 * 1024**2
_MODULE_ROUTE_BYTES = 51 * 1024**2
_FORM_OVERHEAD_BYTES = 1024**2
# Bodies up to this size are read before the login check, like in any FastAPI app.
_TINY_BYTES = 64 * 1024


def body_limit(method: str, path: str, *, admin: bool = False) -> int:
    """The largest body *path* accepts."""
    settings = get_settings()
    if method == "POST" and _LOG_UPLOAD.match(path):
        return settings.max_upload_bytes + _FORM_OVERHEAD_BYTES
    if method == "POST" and _MODULE_UPLOAD.match(path):
        return max(_MODULE_UPLOAD_BYTES, settings.max_request_bytes)
    if method == "POST" and _MODULE_ROUTE.match(path):
        large = settings.max_upload_bytes + _FORM_OVERHEAD_BYTES if admin else 0
        return max(_MODULE_ROUTE_BYTES, settings.max_request_bytes, large)
    return settings.max_request_bytes


def _content_length(connection: HTTPConnection) -> int | None:
    raw = connection.headers.get("content-length", "")
    return int(raw) if raw.isdecimal() else None


def _check_length(length: int | None, limit: int) -> None:
    if length is not None and length > limit:
        raise HTTPException(
            status.HTTP_413_CONTENT_TOO_LARGE,
            f"The request is too large: at most {human_bytes(limit)} are accepted here.",
        )


class RequestGuardMiddleware:
    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or scope["method"] in ("GET", "HEAD", "OPTIONS"):
            await self.app(scope, receive, send)
            return
        connection = HTTPConnection(scope)
        try:
            uploader, limit = await self._check(connection)
            slot = rate_limit.upload_slot(uploader) if uploader else nullcontext()
            slot.__enter__()
        except HTTPException as exc:
            response = JSONResponse({"detail": exc.detail}, exc.status_code, exc.headers)
            await response(scope, receive, send)
            return
        try:
            # Counts the bytes as they come: a length can be missing or a lie.
            await RequestBodyLimitMiddleware(self.app, max_body_size=limit)(scope, receive, send)
        finally:
            slot.__exit__(None, None, None)

    async def _check(self, connection: HTTPConnection) -> tuple[str | None, int]:
        """Refuse the request by its headers alone, or return the user of a large upload
        (else ``None``) and the number of bytes to accept."""
        length = _content_length(connection)
        method, path = connection.scope["method"], connection.scope["path"]
        _check_length(length, body_limit(method, path, admin=True))
        if not path.startswith("/api/") or (length is not None and length <= _TINY_BYTES):
            return None, body_limit(method, path)
        user_id, roles = await self._user(connection)
        limit = body_limit(method, path, admin=ADMIN_ROLE in roles)
        _check_length(length, limit)
        if user_id is None or (length is not None and length <= get_settings().max_request_bytes):
            return None, limit
        if length is not None and _LOG_UPLOAD.match(path):
            # Say so now, not after the user has sent two gigabytes. The route checks again
            # and then reserves the space.
            async with admission.admit(user_id, size=length):
                pass
        return user_id, limit

    async def _user(self, connection: HTTPConnection) -> tuple[str | None, tuple[str, ...]]:
        app = connection.scope.get("app")
        if get_current_user in getattr(app, "dependency_overrides", {}):
            return None, ()  # a test signs in without a token
        try:
            return await verified_user(connection.headers.get("authorization"))
        except HTTPException:
            rate_limit.check_anonymous(connection)
            raise
