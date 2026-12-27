"""The process map shows the log as it is now, with the counts of its events."""

from __future__ import annotations

import pandas as pd
import pytest
from modules.discovery.module import DiscoveryModule

from mate.sdk.testing import build_test_context, register_frame


def _log(traces: list[str]) -> pd.DataFrame:
    rows = [
        (f"c{i}", activity, pd.Timestamp("2026-01-01") + pd.Timedelta(hours=k))
        for i, trace in enumerate(traces)
        for k, activity in enumerate(trace)
    ]
    return pd.DataFrame(rows, columns=["case_id", "activity", "timestamp"])


@pytest.mark.asyncio
async def test_activity_frequency_counts_every_event() -> None:
    """B ends a case and is followed by C elsewhere: neither count alone is its frequency."""
    log = _log(["AB", "ABC", "BB"])
    graph = await DiscoveryModule().dfg(await build_test_context(register_frame(log)))
    counts = {a["id"]: a["frequency"] for a in graph["activities"]}
    assert counts == log["activity"].value_counts().to_dict() == {"A": 2, "B": 4, "C": 1}


@pytest.mark.asyncio
async def test_activity_frequency_with_overlapping_steps() -> None:
    """A starts first and ends last: pm4py sees it followed by B and as the end of the case."""
    log = _log(["BA"])
    log["start_timestamp"] = [pd.Timestamp("2025-12-31"), pd.Timestamp("2025-12-30")]
    graph = await DiscoveryModule().dfg(await build_test_context(register_frame(log)))
    assert {a["id"]: a["frequency"] for a in graph["activities"]} == {"A": 1, "B": 1}


@pytest.mark.asyncio
async def test_the_map_follows_a_filter_or_an_edit() -> None:
    """The platform keeps the entry when the data changes, `is_current` is what tells."""
    module = DiscoveryModule()
    ctx = await build_test_context(register_frame(_log(["AB", "AB", "AC"])))
    changed = await build_test_context(register_frame(_log(["AC"])))
    changed.cache = ctx.cache
    before = await module.dfg(ctx)
    assert await module.dfg(changed) == before  # current: served, not computed
    ctx.cache.outdated.add("dfg")
    assert [e["id"] for e in (await module.dfg(changed))["edges"]] == ["A__C"]
