from __future__ import annotations

import pandas as pd
import pytest
from modules.performance.module import PerformanceModule

from mate.sdk.testing import SampleLog, build_test_context, register_frame, sample_log


@pytest.mark.asyncio
async def test_figures_are_computed_again_after_a_filter() -> None:
    """A committed filter leaves the Parquet file as it is, so its date says nothing."""
    module = PerformanceModule()
    ctx = await build_test_context(sample_log())
    filtered = await build_test_context(sample_log(rows=20))
    filtered.cache = ctx.cache
    first = (await module.kpis(ctx))["summary"]
    assert (await module.kpis(filtered))["summary"] == first  # still current: not computed again
    ctx.cache.outdated.add("kpis")
    assert (await module.kpis(filtered))["summary"]["events"] == 20


def _log(rows: list[tuple[str, str | None, int]], starts: list[int] | None = None) -> SampleLog:
    """Events as (case, activity, seconds since the epoch), in this order."""
    frame = pd.DataFrame(rows, columns=["case_id", "activity", "timestamp"])
    frame["timestamp"] = pd.to_datetime(frame["timestamp"], unit="s").astype("datetime64[us]")
    if starts is not None:
        frame["start_timestamp"] = pd.to_datetime(starts, unit="s").astype("datetime64[us]")
    return register_frame(frame)


_TWO_CASES = [
    ("1", "A", 0),
    ("1", "B", 10),
    ("1", "C", 10),  # same second as B: the order of the log decides
    ("1", None, 40),
    ("2", "A", 100),
    ("2", "B", 400),
]


@pytest.mark.asyncio
async def test_times_and_graph_follow_the_order_of_the_log() -> None:
    module = PerformanceModule()
    ctx = await build_test_context(_log(_TWO_CASES))

    rows = {a["activity"]: a for a in (await module.kpis(ctx))["per_activity"]}
    assert (rows["A"]["frequency"], rows["A"]["avg_sojourn_s"]) == (2, 155.0)
    assert rows["A"]["p90_sojourn_s"] == pytest.approx(271.0)
    assert rows["B"]["avg_sojourn_s"] == 0.0
    # The time to the event without a name counts, the event itself is no activity.
    assert rows["C"]["avg_sojourn_s"] == 30.0
    assert set(rows) == {"A", "B", "C"}

    graph = await module.dfg_performance(ctx)
    edges = {(e["source"], e["target"]): e for e in graph["edges"]}
    assert set(edges) == {("A", "B"), ("B", "C")}
    assert edges["A", "B"]["frequency"] == 2
    assert edges["A", "B"]["performance_seconds"] == 155.0
    nodes = {a["id"]: a["frequency"] for a in graph["activities"]}
    assert nodes == {"A": 2, "B": 2, "C": 1}  # B: once in the middle, once at the end
    assert graph["start_activities"] == {"A": 2}
    assert graph["end_activities"] == {"C": 1, "B": 1}


@pytest.mark.asyncio
async def test_histogram_counts_every_time_above_zero_once() -> None:
    module = PerformanceModule()
    rows = [("c", "slow", 0), ("c", "end", 5000), ("d", "slow", 0), ("d", "end", 0)]
    for i, seconds in enumerate((1, 10, 100, 1000)):
        rows += [(f"k{i}", "slow", 0), (f"k{i}", "end", seconds)]
    rows += [(name, name, 0) for name in ("w", "x", "y", "z")]
    items = (await module.bottlenecks(await build_test_context(_log(rows))))["items"]
    assert [i["activity"] for i in items] == ["slow"]
    histogram = items[0]["histogram"]
    assert sum(b["count"] for b in histogram) == 5  # six times, one of them zero
    assert (histogram[0]["count"], histogram[-1]["count"]) == (1, 1)
    assert histogram[-1]["bucket_max"] == pytest.approx(5000)


@pytest.mark.asyncio
async def test_a_log_with_start_times_is_measured_from_end_to_start() -> None:
    module = PerformanceModule()
    log = _log([("1", "A", 10), ("1", "B", 100)], starts=[0, 70])
    graph = await module.dfg_performance(await build_test_context(log))
    assert [e["performance_seconds"] for e in graph["edges"]] == [60.0]


@pytest.mark.asyncio
async def test_share_is_the_part_of_the_time_measured() -> None:
    """The last event of a case has no time of its own and must not add weight."""
    rows = [("1", "A", 0), ("1", "B", 600), ("1", "C", 640), ("1", "A", 680), ("2", "A", 0)]
    items = (await PerformanceModule().bottlenecks(await build_test_context(_log(rows))))["items"]
    # A happens three times and waits once: 600 of the 680 seconds in the log.
    assert [(i["activity"], i["frequency"]) for i in items] == [("A", 3)]
    assert items[0]["share_of_total_time"] == pytest.approx(600 / 680)


@pytest.mark.asyncio
async def test_a_cycle_time_falls_into_the_bucket_that_holds_it() -> None:
    rows = [e for i, s in enumerate((0, 190, 1000)) for e in ((f"{i}", "A", 0), (f"{i}", "B", s))]
    found = await PerformanceModule().cycle_time_distribution(await build_test_context(_log(rows)))
    # 50 buckets of 20 s: 190 s lies in 180 to 200, the longest case in the last one.
    assert {b["bucket"]: b["count"] for b in found["buckets"]} == {0: 1, 9: 1, 49: 1}
