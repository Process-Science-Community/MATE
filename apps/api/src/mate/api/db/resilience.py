"""DB connection resilience: transient-error classification, 503 mapping, retry
(04-state-storage §3.3.2, §3.3.3).

A Patroni switchover leaves no writable primary for ~30 s. Requests that touch the DB
in that window must answer ``503`` + ``Retry-After`` (the web client and Istio retry),
not ``500``; idempotent background work retries with ``with_db_retry`` instead of
dying or dropping its unit of work.
"""

from __future__ import annotations

import asyncio
import random
import time
import traceback
from collections.abc import Awaitable, Callable

import structlog
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from sqlalchemy import exc as sa_exc

from mate.api.config import get_settings

log = structlog.get_logger("db.resilience")

# Connection exceptions (08xxx), operator intervention (57P01 admin shutdown,
# 57P02 crash shutdown, 57P03 cannot connect now), read-only transaction (25006:
# we reached a demoted primary) and too many connections (53300).
TRANSIENT_SQLSTATES = frozenset(
    {"08000", "08003", "08006", "08001", "08004", "57P01", "57P02", "57P03", "25006", "53300"}
)
# The subset after which a pooled connection must not be reused (``handle_error``).
DISCONNECT_SQLSTATES = frozenset({"08003", "08006", "57P01", "57P02", "57P03", "25006"})

# Modules whose frames mark a bare OSError/TimeoutError as raised while talking to
# the database (a refused or timed-out connect), as opposed to file or HTTP I/O.
_DB_STACK_PREFIXES = ("asyncpg", "psycopg", "sqlalchemy")

_LOG_EVERY_S = 10.0
_last_logged = 0.0


class DatabaseUnavailable(Exception):  # noqa: N818 - public name (04 §4.2)
    """Raised by code that knows the database cannot serve right now."""


def _driver_errors(exc: BaseException) -> list[BaseException]:
    """``exc``, the DBAPI error SQLAlchemy wraps, and that error's driver cause."""
    out: list[BaseException] = [exc]
    orig = getattr(exc, "orig", None)
    if isinstance(orig, BaseException):
        out.append(orig)
    for e in list(out):
        cause = e.__cause__
        if cause is not None and cause not in out:
            out.append(cause)
    return out


def _sqlstate(exc: BaseException) -> str | None:
    for attr in ("sqlstate", "pgcode"):
        value = getattr(exc, attr, None)
        if isinstance(value, str) and value:
            return value
    return None


def _is_transient_driver_error(exc: BaseException) -> bool:
    if _sqlstate(exc) in TRANSIENT_SQLSTATES:
        return True
    mod = type(exc).__module__
    name = type(exc).__name__
    if mod.startswith("asyncpg"):
        if name in (
            "CannotConnectNowError",
            "ConnectionDoesNotExistError",
            "AdminShutdownError",
            "ReadOnlySQLTransactionError",
            "TooManyConnectionsError",
            "ConnectionFailureError",
            "TargetServerAttributeNotMatched",
            # Raw, unwrapped by SQLAlchemy: a statement on a connection whose session the
            # server just ended (failover, pg_terminate_backend) often fails as "cannot
            # switch to state N; another operation is in progress". Its subclasses
            # (stale schema cache, ...) are bugs and keep their 500.
            "InternalClientError",
        ):
            return True
        # asyncpg.InterfaceError covers misuse too; only a closed connection is transient.
        return name == "InterfaceError" and "closed" in str(exc)
    if mod.startswith("psycopg"):
        return name == "OperationalError"
    return False


def _raised_by_db_stack(exc: BaseException) -> bool:
    for frame, _lineno in traceback.walk_tb(exc.__traceback__):
        module = frame.f_globals.get("__name__", "")
        if isinstance(module, str) and module.startswith(_DB_STACK_PREFIXES):
            return True
    return False


def is_disconnect_error(exc: BaseException) -> bool:
    """True when the connection that raised ``exc`` must be discarded, not pooled."""
    for e in _driver_errors(exc):
        if _sqlstate(e) in DISCONNECT_SQLSTATES:
            return True
        if type(e).__module__.startswith("asyncpg") and type(e).__name__ in (
            "ConnectionDoesNotExistError",
            "AdminShutdownError",
            "CannotConnectNowError",
            "ReadOnlySQLTransactionError",
        ):
            return True
    return False


def is_transient_db_error(exc: BaseException) -> bool:
    """True for errors a retry a few seconds later can cure (failover, restart, overload)."""
    if isinstance(exc, DatabaseUnavailable | sa_exc.TimeoutError):
        return True
    if isinstance(exc, sa_exc.DBAPIError):
        if exc.connection_invalidated:
            return True
        return any(_is_transient_driver_error(e) for e in _driver_errors(exc))
    if any(_is_transient_driver_error(e) for e in _driver_errors(exc)):
        return True
    # A refused / reset / timed-out connect surfaces from asyncpg as a bare OSError
    # (TimeoutError and ConnectionError are OSError subclasses).
    return isinstance(exc, OSError) and _raised_by_db_stack(exc)


def _jittered_delay(attempt: int, base_delay_s: float, max_delay_s: float) -> float:
    return random.uniform(0, min(max_delay_s, base_delay_s * (2**attempt)))


def _log_transient(op: str, attempt: int, exc: BaseException) -> None:
    log.warning("db.transient", op=op, attempt=attempt, error=f"{type(exc).__name__}: {exc}")


async def with_db_retry[T](
    fn: Callable[[], Awaitable[T]],
    *,
    op: str,
    deadline_s: float | None = None,
    base_delay_s: float = 0.25,
    max_delay_s: float = 5.0,
) -> T:
    """Run ``fn()`` until it succeeds, retrying only transient DB errors.

    Full-jitter exponential backoff; after ``deadline_s`` (default
    ``DB_RETRY_DEADLINE_S``) the last error is raised. ``fn`` must be an idempotent
    unit that opens its own session, since a retry may follow a commit whose
    acknowledgement was lost.
    """
    limit = deadline_s if deadline_s is not None else get_settings().db_retry_deadline_s
    deadline = time.monotonic() + limit
    attempt = 0
    while True:
        try:
            return await fn()
        except Exception as exc:
            remaining = deadline - time.monotonic()
            if not is_transient_db_error(exc) or remaining <= 0:
                raise
            attempt += 1
            _log_transient(op, attempt, exc)
            await asyncio.sleep(min(_jittered_delay(attempt, base_delay_s, max_delay_s), remaining))


def with_db_retry_sync[T](
    fn: Callable[[], T],
    *,
    op: str,
    deadline_s: float | None = None,
    base_delay_s: float = 0.25,
    max_delay_s: float = 5.0,
) -> T:
    """``with_db_retry`` for threads and child processes (blocking sleep)."""
    limit = deadline_s if deadline_s is not None else get_settings().db_retry_deadline_s
    deadline = time.monotonic() + limit
    attempt = 0
    while True:
        try:
            return fn()
        except Exception as exc:
            remaining = deadline - time.monotonic()
            if not is_transient_db_error(exc) or remaining <= 0:
                raise
            attempt += 1
            _log_transient(op, attempt, exc)
            time.sleep(min(_jittered_delay(attempt, base_delay_s, max_delay_s), remaining))


def _log_unavailable(request: Request, exc: BaseException) -> None:
    """One warning per ``_LOG_EVERY_S`` per process: a failover must not flood the log."""
    global _last_logged
    now = time.monotonic()
    if now - _last_logged < _LOG_EVERY_S:
        return
    _last_logged = now
    log.warning(
        "db.unavailable",
        path=request.url.path,
        error=f"{type(exc).__name__}: {exc}",
    )


async def _db_unavailable_handler(request: Request, exc: Exception) -> JSONResponse:
    if not is_transient_db_error(exc):
        # Not ours: re-raise so the server error middleware logs it and answers 500.
        raise exc
    _log_unavailable(request, exc)
    return JSONResponse(
        status_code=503,
        content={
            "detail": "Service temporarily unavailable, retry shortly.",
            "code": "db_unavailable",
        },
        headers={"Retry-After": str(get_settings().db_retry_after_s)},
    )


# Every exception type a transient DB failure surfaces as in a request (plus asyncpg's
# raw ``InternalClientError``, registered in ``install_db_error_handlers``). Errors raised
# while connecting reach here as ``DatabaseUnavailable``: the engines translate them in
# their ``do_connect`` hook (``db/engine.py``), so no handler is needed on bare
# ``OSError`` (which file and HTTP I/O raise too).
_HANDLED: tuple[type[Exception], ...] = (
    DatabaseUnavailable,
    sa_exc.DBAPIError,
    sa_exc.TimeoutError,
)


def install_db_error_handlers(app: FastAPI) -> None:
    """Map transient DB errors in request handling to ``503`` + ``Retry-After``.

    Other exceptions of the same types are re-raised and stay ``500``.
    """
    from asyncpg.exceptions import InternalClientError

    for exc_type in (*_HANDLED, InternalClientError):
        app.add_exception_handler(exc_type, _db_unavailable_handler)
