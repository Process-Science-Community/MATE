"""Request limits per user, and per client address before login.

Token buckets in this process (the API runs as one process, ``cli.py``). A bucket holds
``capacity`` requests and refills at a steady rate, so opening a full dashboard is fine and
a loop is not.

The limits are per *account*. Behind a university network, dozens of people share one
address, so the address only counts for requests **without** a valid token: somebody who is
logged in is never slowed down by a neighbour.
"""

from __future__ import annotations

import re
import time
from collections import Counter
from collections.abc import AsyncIterator, Generator
from contextlib import AbstractContextManager, contextmanager
from dataclasses import dataclass

from fastapi import HTTPException, status
from starlette.requests import HTTPConnection

from mate.api.config import get_settings

# Above this many entries, buckets that are full again are dropped.
_PRUNE_ABOVE = 10_000


class TokenBuckets:
    """One bucket per key."""

    def __init__(self) -> None:
        self._state: dict[str, tuple[float, float]] = {}  # key -> (tokens, last refill)

    def take(self, key: str, *, per_second: float, capacity: float) -> int | None:
        """Take one token. ``None`` if there was one, else the seconds until there is."""
        if per_second <= 0:
            return None
        now = time.monotonic()
        if len(self._state) > _PRUNE_ABOVE:
            full_after = capacity / per_second
            self._state = {k: v for k, v in self._state.items() if now - v[1] < full_after}
        tokens, last = self._state.get(key, (capacity, now))
        tokens = min(capacity, tokens + (now - last) * per_second)
        if tokens >= 1.0:
            self._state[key] = (tokens - 1.0, now)
            return None
        self._state[key] = (tokens, now)
        return max(1, int((1.0 - tokens) / per_second) + 1)

    def clear(self) -> None:
        self._state.clear()


@dataclass(frozen=True)
class Rule:
    name: str
    methods: str
    path: re.Pattern[str]
    what: str  # "Too many <what>."


_API = r"^/api/v1"
_LOG = rf"{_API}/event-logs"
# The first match counts, in addition to the general limit.
RULES = (
    Rule(
        "import",
        "POST",
        re.compile(
            rf"{_LOG}(/stage(/[^/]+/extract)?|/from-url|/probe-xml|/probe-json"
            r"|/[^/]+/(reimport|remap|duplicate))?$"
            rf"|{_API}/hub/datasets/[^/]+/[^/]+/use$|{_API}/watched-folders/[^/]+/scan$"
        ),
        "imports",
    ),
    Rule("module_upload", "POST", re.compile(rf"{_API}/modules/install$"), "module uploads"),
    Rule("ai", "POST", re.compile(rf"{_API}/(admin/controls/)?ai/"), "AI requests"),
    Rule("token", "POST", re.compile(rf"{_API}/api-tokens$"), "new API tokens"),
    Rule(
        "message",
        "POST",
        re.compile(rf"{_API}/modules/[^/]+/(feedback|review/request)$"),
        "messages",
    ),
    Rule(
        "export",
        "GET",
        re.compile(
            rf"{_API}/admin/export/|{_API}/usage/export$|{_LOG}/[^/]+/original$"
            rf"|{_API}/admin/insights/event-logs/[^/]+/download$"
        ),
        "exports",
    ),
)

# name -> (requests per hour, capacity) for what nobody does more often by hand.
_HOURLY = {"module_upload": (60, 20), "token": (20, 10), "message": (30, 10)}

_buckets = TokenBuckets()
_streams: Counter[str] = Counter()
_uploads: Counter[str] = Counter()


def _budget(name: str) -> tuple[float, float]:
    """``(tokens per second, capacity)`` of a rule. 0 per second switches it off."""
    settings = get_settings()
    if name in _HOURLY:
        per_hour, capacity = _HOURLY[name]
        return (per_hour / 3600, capacity) if settings.rate_limit_per_minute else (0, 0)
    per_minute = {
        "general": settings.rate_limit_per_minute,
        "import": settings.rate_limit_imports_per_minute,
        "ai": settings.rate_limit_ai_per_minute,
        "export": settings.rate_limit_exports_per_minute,
        "anonymous": settings.rate_limit_anonymous_per_minute,
    }[name]
    # Two minutes' worth at once: an archive with many logs, a dashboard with many cards.
    return per_minute / 60, per_minute * 2


def too_many(what: str, retry_after: int) -> HTTPException:
    wait = f"{retry_after} seconds" if retry_after < 120 else f"{retry_after // 60} minutes"
    return HTTPException(
        status_code=status.HTTP_429_TOO_MANY_REQUESTS,
        detail=f"Too many {what}. Please try again in {wait}.",
        headers={"Retry-After": str(retry_after)},
    )


def _charge(name: str, key: str, what: str) -> None:
    per_second, capacity = _budget(name)
    retry_after = _buckets.take(f"{name}:{key}", per_second=per_second, capacity=capacity)
    if retry_after is not None:
        raise too_many(what, retry_after)


def check_user(user_id: str, method: str, path: str) -> None:
    """Charge a request of a logged-in user; 429 when a budget is used up."""
    rule = next((r for r in RULES if r.methods == method and r.path.search(path)), None)
    if rule is not None:
        _charge(rule.name, user_id, rule.what)
    _charge("general", user_id, "requests")


def check_anonymous(connection: HTTPConnection) -> None:
    """Charge a request without a valid token to its address; 429 when it sends too many."""
    _charge("anonymous", client_address(connection), "requests without a valid login")


def client_address(connection: HTTPConnection) -> str:
    """The address the request came from.

    ``X-Forwarded-For`` is written by whoever sends the request, except for the entries our
    own proxies appended: with ``TRUSTED_PROXY_HOPS`` proxies in front, the last that many
    are trustworthy and the first of those is the client.
    """
    peer = connection.client.host if connection.client else "unknown"
    hops = get_settings().trusted_proxy_hops
    if not hops:
        return peer
    chain = [
        part.strip()
        for header in connection.headers.getlist("x-forwarded-for")
        for part in header.split(",")
        if part.strip()
    ]
    return chain[-hops] if len(chain) >= hops else peer


@contextmanager
def _slot(counter: Counter[str], user_id: str, limit: int, what: str) -> Generator[None]:
    if counter[user_id] >= limit:
        raise too_many(what, 10)
    counter[user_id] += 1
    try:
        yield
    finally:
        counter[user_id] -= 1
        if counter[user_id] <= 0:
            del counter[user_id]


def upload_slot(user_id: str) -> AbstractContextManager[None]:
    """One of the user's simultaneous large uploads (their bytes wait in a temp folder)."""
    return _slot(_uploads, user_id, get_settings().max_uploads_per_user, "uploads at the same time")


def open_stream(user_id: str, stream: AsyncIterator[str]) -> AsyncIterator[str]:
    """*stream*, counted as one of the user's live connections while it is read; 429 if
    there are too many already."""
    limit = get_settings().max_streams_per_user
    if _streams[user_id] >= limit:
        raise too_many("live connections", 10)

    async def counted() -> AsyncIterator[str]:
        with _slot(_streams, user_id, limit, "live connections"):
            async for chunk in stream:
                yield chunk

    return counted()


def reset_for_tests() -> None:  # pragma: no cover - test helper
    _buckets.clear()
    _streams.clear()
    _uploads.clear()
