"""Result-cache freshness for performance: the log's data revision decides.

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


def _count_log_reads(ctx: Any) -> list[int]:
    """Count ``ctx.event_log.duckdb_fetch()`` calls (every compute queries the log)."""
    log = ctx.event_log
    assert isinstance(log, FakeEventLog)
    calls = [0]
    original = log.duckdb_fetch

    async def counting(sql: str, params: Any = None) -> Any:
        calls[0] += 1
        return await original(sql, params)

    log.duckdb_fetch = counting  # type: ignore[method-assign]
    return calls


def _setup() -> tuple[Any, Any, list[int]]:
    module = load_module(_FOLDER)

    async def build() -> Any:
        return await build_test_context(sample_log(rows=120), module_id="performance")

    ctx = asyncio.run(build())
    return module, ctx, _count_log_reads(ctx)


def test_result_published_at_current_revision_is_served_without_reading_the_log() -> None:
    module, ctx, reads = _setup()
    cache = ctx.cache
    assert isinstance(cache, MemoryCache)

    async def check() -> None:
        first = await module.cycle_time_distribution(ctx)  # type: ignore[attr-defined]
        computed = reads[0]
        assert computed > 0
        assert cache.data["cycle_time_distribution"][REVISION_FIELD] == 0
        # Another pod published this (marker proves it is the cached copy).
        cache.data["cycle_time_distribution"]["buckets"] = ["from-s3"]
        again = await module.cycle_time_distribution(ctx)  # type: ignore[attr-defined]
        assert reads[0] == computed, "a fresh result must not be recomputed"
        assert again["buckets"] == ["from-s3"]
        assert REVISION_FIELD not in again and REVISION_FIELD not in first

    asyncio.run(check())


def test_revision_bump_recomputes_and_restamps() -> None:
    module, ctx, reads = _setup()

    async def check() -> None:
        await module.kpis(ctx)  # type: ignore[attr-defined]
        computed = reads[0]
        ctx.cache.data["kpis"]["summary"] = {"cases": -1}
        ctx.event_log.data_revision = 1  # committed filter / reimport / cell edit
        out = await module.kpis(ctx)  # type: ignore[attr-defined]
        assert reads[0] == 2 * computed
        assert out["summary"]["cases"] > 0
        assert ctx.cache.data["kpis"][REVISION_FIELD] == 1

    asyncio.run(check())


@pytest.mark.parametrize("legacy", [{"kind": "legacy"}, ["not", "a", "dict"]])
def test_legacy_unstamped_or_non_dict_entry_is_recomputed(legacy: Any) -> None:
    module, ctx, reads = _setup()
    ctx.cache.data["cycle_time_distribution"] = legacy  # written before revision stamps

    async def check() -> None:
        out = await module.cycle_time_distribution(ctx)  # type: ignore[attr-defined]
        assert reads[0] > 0
        assert out["kind"] == "cycle_time_distribution"
        assert ctx.cache.data["cycle_time_distribution"][REVISION_FIELD] == 0

    asyncio.run(check())


def test_guidance_serves_only_results_of_the_current_revision() -> None:
    module, ctx, _reads = _setup()

    async def check() -> None:
        assert await module.guidance_payload(ctx) is None  # nothing computed yet
        await module.kpis(ctx)  # type: ignore[attr-defined]
        await module.bottlenecks(ctx)  # type: ignore[attr-defined]
        payload = await module.guidance_payload(ctx)
        assert payload is not None
        assert payload["summary"]["cases"] > 0
        assert payload["top_activities_by_frequency"]
        assert isinstance(payload["bottlenecks"], list)
        # A bottlenecks result from an older revision must not ride along.
        ctx.cache.data["bottlenecks"] = {
            **ctx.cache.data["bottlenecks"],
            REVISION_FIELD: -1,
            "items": [{"activity": "stale"}],
        }
        payload = await module.guidance_payload(ctx)
        assert payload is not None and payload["bottlenecks"] == []
        ctx.event_log.data_revision = 3
        assert await module.guidance_payload(ctx) is None, "guidance must not serve stale data"

    asyncio.run(check())


def teardown_module() -> None:
    sys.modules.pop("mate_mod_performance", None)
