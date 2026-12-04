"""``mate.sdk.freshness``: a cached result is served only at the log data revision
it was computed at.

Modules use this instead of file mtimes, which mean nothing on an S3-mode pod that
downloaded another pod's result. The SDK has no test dir of its own; its tests live
here (like ``test_sdk_cli.py``). Runs on the SDK's own test doubles
(``mate.sdk.testing``), which is what module authors test against.
"""

from __future__ import annotations

from typing import Any

import pytest

from mate.sdk import ModuleContext
from mate.sdk.freshness import REVISION_FIELD, data_revision, get_fresh, set_fresh
from mate.sdk.testing import FakeEventLog, MemoryCache, build_test_context


async def _ctx() -> tuple[ModuleContext, FakeEventLog, MemoryCache]:
    ctx = await build_test_context()
    assert isinstance(ctx.event_log, FakeEventLog)
    assert isinstance(ctx.cache, MemoryCache)
    return ctx, ctx.event_log, ctx.cache


class _UnreadableLog:
    """A log stand-in whose every attribute raises (an unbound / walled log)."""

    def __getattr__(self, name: str) -> Any:
        raise RuntimeError("This handler isn't scoped to a log_id.")


async def test_round_trip_at_revision_zero_strips_the_stamp_and_keeps_the_input() -> None:
    """Revision 0 (a freshly imported log) is a real revision, not "unknown": the
    value set at it is served back, without the stamp, and the caller's dict is not
    modified by ``set_fresh``."""
    ctx, log, cache = await _ctx()
    assert log.data_revision == 0
    value = {"kpis": [1, 2], "n": 3}

    await set_fresh(ctx, "metrics", value)

    assert value == {"kpis": [1, 2], "n": 3}
    assert cache.data["metrics"] == {"kpis": [1, 2], "n": 3, REVISION_FIELD: 0}
    assert await get_fresh(ctx, "metrics") == {"kpis": [1, 2], "n": 3}


async def test_a_result_of_an_older_revision_is_stale_until_recomputed() -> None:
    """A data change (reimport, committed filter, cell edit) moves the revision on:
    the old result is not served; storing again at the new revision serves again."""
    ctx, log, cache = await _ctx()
    await set_fresh(ctx, "metrics", {"n": 1})

    log.data_revision = 1
    assert await get_fresh(ctx, "metrics") is None
    assert cache.data["metrics"][REVISION_FIELD] == 0  # still stored, just not served

    await set_fresh(ctx, "metrics", {"n": 2})
    assert await get_fresh(ctx, "metrics") == {"n": 2}


async def test_missing_unstamped_or_non_dict_entries_are_never_fresh() -> None:
    """Results written before freshness existed (plain ``cache.set``) or of another
    shape read as stale: the module recomputes once instead of serving them."""
    ctx, _log, cache = await _ctx()
    assert await get_fresh(ctx, "absent") is None

    await cache.set("legacy", {"n": 1})
    assert await get_fresh(ctx, "legacy") is None

    await cache.set("rows", [{REVISION_FIELD: 0}])
    assert await get_fresh(ctx, "rows") is None


@pytest.mark.parametrize("unknown", ["none", "raises"])
async def test_an_unknown_revision_never_serves_but_still_stores(unknown: str) -> None:
    """No revision to compare (a context not bound to a log, or a log stand-in that
    raises on access): nothing is fresh - not even a value stored under the same
    unknown revision, which a naive ``stamp == current`` (None == None) would
    serve. ``set_fresh`` still stores the result."""
    ctx, log, cache = await _ctx()
    if unknown == "none":
        log.data_revision = None
    else:
        ctx.event_log = _UnreadableLog()  # type: ignore[assignment]
    assert data_revision(ctx) is None

    await set_fresh(ctx, "metrics", {"n": 1})

    assert cache.data["metrics"] == {"n": 1, REVISION_FIELD: None}
    assert await get_fresh(ctx, "metrics") is None


async def test_a_bool_revision_is_not_taken_for_an_int() -> None:
    """``True == 1`` in Python: a bool where the revision should be must read as
    unknown, not serve the result stored at revision 1."""
    ctx, log, _cache = await _ctx()
    log.data_revision = 1
    await set_fresh(ctx, "metrics", {"n": 1})

    log.data_revision = True  # type: ignore[assignment]
    assert data_revision(ctx) is None
    assert await get_fresh(ctx, "metrics") is None


async def test_set_fresh_refuses_a_non_dict_and_stores_nothing() -> None:
    ctx, _log, cache = await _ctx()
    with pytest.raises(TypeError, match="list"):
        await set_fresh(ctx, "rows", [1, 2])  # type: ignore[arg-type]
    assert cache.data == {}
