"""Tests for test_1. Run: `mate-module test test_1` (or `uv run pytest modules/test_1/tests`)."""

from __future__ import annotations

import asyncio
from pathlib import Path

from mate.sdk.testing import RecordingProgress, build_test_context, load_module, sample_log

MODULE = load_module(Path(__file__).parents[1])


def test_summary_counts_every_event() -> None:
    async def check() -> None:
        log = sample_log(rows=200)
        ctx = await build_test_context(log_id=log.id, module_id="test_1")
        out = await MODULE.summary(ctx)  # type: ignore[attr-defined]
        assert out["rows"], "expected one row per activity"
        assert sum(row["events"] for row in out["rows"]) == 200

    asyncio.run(check())


def test_summary_top_limits_rows() -> None:
    async def check() -> None:
        ctx = await build_test_context(module_id="test_1")
        out = await MODULE.summary(ctx, top=2)  # type: ignore[attr-defined]
        assert len(out["rows"]) == 2
        assert out["rows"][0]["events"] >= out["rows"][1]["events"]

    asyncio.run(check())


def test_recount_job_caches_the_summary() -> None:
    async def check() -> None:
        ctx = await build_test_context(module_id="test_1")
        await MODULE.recount(ctx)  # type: ignore[attr-defined]
        assert (await ctx.cache.get("summary"))["rows"]
        assert isinstance(ctx.progress, RecordingProgress)
        assert ctx.progress.calls[-1]["current"] == 1.0

    asyncio.run(check())
