"""Result-cache freshness for performance_over_time: the log's data revision decides.

The cache is a plain key/value store (``mate.sdk.testing.MemoryCache``, no local
dir), like a pod whose local cache is cold and whose result another pod
published to S3. A result stamped at the current revision is served without
reading the log; a revision bump or a legacy unstamped entry recomputes.
"""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path
from typing import Any

import pytest

from mate.sdk.freshness import REVISION_FIELD
from mate.sdk.testing import (
    FakeEventLog,
    MemoryCache,
    build_test_context,
    load_module,
    sample_log,
)

_FOLDER = Path(__file__).resolve().parents[1]
_KEY = "ts_calendar_auto_m1"


def _count_log_reads(ctx: Any) -> list[int]:
    """Count ``ctx.event_log.pandas()`` calls (every compute reads the log)."""
    log = ctx.event_log
    assert isinstance(log, FakeEventLog)
    calls = [0]
    original = log.pandas

    async def counting() -> Any:
        calls[0] += 1
        return await original()

    log.pandas = counting  # type: ignore[method-assign]
    return calls


def _setup() -> tuple[Any, Any, list[int]]:
    module = load_module(_FOLDER)

    async def build() -> Any:
        return await build_test_context(sample_log(rows=120), module_id="performance_over_time")

    ctx = asyncio.run(build())
    return module, ctx, _count_log_reads(ctx)


def test_result_published_at_current_revision_is_served_without_reading_the_log() -> None:
    module, ctx, reads = _setup()
    cache = ctx.cache
    assert isinstance(cache, MemoryCache)

    async def check() -> None:
        first = await module.timeseries(ctx)  # type: ignore[attr-defined]
        assert reads[0] == 1
        assert cache.data[_KEY][REVISION_FIELD] == 0
        # Another pod published this (marker proves it is the cached copy).
        cache.data[_KEY] = {**cache.data[_KEY], "mode": ["from-s3"]}
        again = await module.timeseries(ctx)  # type: ignore[attr-defined]
        assert reads[0] == 1, "a fresh result must not be recomputed"
        assert again["mode"] == ["from-s3"]
        assert REVISION_FIELD not in again and REVISION_FIELD not in first

    asyncio.run(check())


def test_revision_bump_recomputes_and_restamps() -> None:
    module, ctx, reads = _setup()

    async def check() -> None:
        await module.timeseries(ctx)  # type: ignore[attr-defined]
        ctx.cache.data[_KEY]["mode"] = ["stale"]
        ctx.event_log.data_revision = 1  # committed filter / reimport / cell edit
        out = await module.timeseries(ctx)  # type: ignore[attr-defined]
        assert reads[0] == 2
        assert out["mode"] != ["stale"]
        assert ctx.cache.data[_KEY][REVISION_FIELD] == 1

    asyncio.run(check())


@pytest.mark.parametrize("legacy", [{"mode": ["legacy"]}, ["not", "a", "dict"]])
def test_legacy_unstamped_or_non_dict_entry_is_recomputed(legacy: Any) -> None:
    module, ctx, reads = _setup()
    ctx.cache.data[_KEY] = legacy  # written before revision stamps existed

    async def check() -> None:
        out = await module.timeseries(ctx)  # type: ignore[attr-defined]
        assert reads[0] == 1
        assert out["mode"] != ["legacy"]
        assert ctx.cache.data[_KEY][REVISION_FIELD] == 0

    asyncio.run(check())


def test_precompute_result_serves_route_and_guidance_until_the_revision_moves() -> None:
    module, ctx, reads = _setup()

    async def check() -> None:
        assert await module.guidance_payload(ctx) is None  # nothing computed yet
        await module.precompute(ctx, {"log_id": ctx.log_id})  # type: ignore[attr-defined]
        assert reads[0] == 1
        await module.timeseries(ctx)  # type: ignore[attr-defined]
        assert reads[0] == 1, "the route must reuse the precomputed default view"
        payload = await module.guidance_payload(ctx)
        assert payload is not None and payload["slices"]
        ctx.event_log.data_revision = 7
        assert await module.guidance_payload(ctx) is None, "guidance must not serve stale data"

    asyncio.run(check())


def teardown_module() -> None:
    sys.modules.pop("mate_mod_performance_over_time", None)
