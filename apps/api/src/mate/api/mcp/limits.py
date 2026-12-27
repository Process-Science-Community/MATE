"""In-process rate limiting + concurrency for the MCP server (single instance).

A single-instance deployment (see DEPLOY.md) shares one process, so an
in-memory token-bucket per user and per-user/global semaphores are sufficient.
Horizontal scale-out would need a shared store - call that out before scaling.
"""

from __future__ import annotations

import asyncio

from mate.api.config import get_settings
from mate.api.rate_limit import TokenBuckets

# Per-user token buckets. Writes get their own (smaller) one on top of the per-request one.
_buckets = TokenBuckets()

# Per-user concurrency gates (lazily created) + a global cap.
_user_sems: dict[str, asyncio.Semaphore] = {}
_global_sem: asyncio.Semaphore | None = None


def _take(key: str, per_minute: int, burst: int) -> tuple[bool, int]:
    retry_after = _buckets.take(key, per_second=per_minute / 60, capacity=max(per_minute, burst))
    return retry_after is None, retry_after or 0


def check_rate_limit(user_id: str) -> tuple[bool, int]:
    """Token-bucket admit check. Returns ``(allowed, retry_after_seconds)``.

    ``mcp_rate_limit_per_minute = 0`` disables limiting.
    """
    settings = get_settings()
    return _take(
        f"request:{user_id}", settings.mcp_rate_limit_per_minute, settings.mcp_rate_limit_burst
    )


def check_write_rate_limit(user_id: str) -> tuple[bool, int]:
    """Separate, tighter bucket charged only by mutating tools.

    Sits on top of the per-request limit so a runaway agent can list/read at
    normal rates but can't machine-gun deletes/imports.
    """
    settings = get_settings()
    return _take(
        f"write:{user_id}",
        settings.mcp_write_rate_limit_per_minute,
        settings.mcp_write_rate_limit_burst,
    )


def _user_semaphore(user_id: str) -> asyncio.Semaphore:
    sem = _user_sems.get(user_id)
    if sem is None:
        sem = asyncio.Semaphore(max(1, get_settings().mcp_max_concurrency_per_user))
        _user_sems[user_id] = sem
    return sem


def _global_semaphore() -> asyncio.Semaphore:
    global _global_sem
    if _global_sem is None:
        _global_sem = asyncio.Semaphore(max(1, get_settings().mcp_max_concurrency_global))
    return _global_sem


class _Gate:
    """Async context manager acquiring the global + per-user concurrency slots."""

    def __init__(self, user_id: str) -> None:
        self._user_id = user_id

    async def __aenter__(self) -> None:
        # The user's own slot first: whoever waits for it must not hold a global one, or
        # one user with many parallel calls would lock everybody else out.
        await _user_semaphore(self._user_id).acquire()
        try:
            await _global_semaphore().acquire()
        except BaseException:
            _user_semaphore(self._user_id).release()
            raise

    async def __aexit__(self, *exc: object) -> None:
        _global_semaphore().release()
        _user_semaphore(self._user_id).release()


def concurrency_gate(user_id: str) -> _Gate:
    return _Gate(user_id)


def reset_for_tests() -> None:  # pragma: no cover - test helper
    _buckets.clear()
    _user_sems.clear()
    global _global_sem
    _global_sem = None
