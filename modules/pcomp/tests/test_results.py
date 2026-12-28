"""A stored test result is served as long as both logs are what they were."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd
import pytest
from fastapi import HTTPException
from modules.pcomp.module import (
    _MAX_PAIRS,
    BootstrapTestRequest,
    PcompModule,
    PermutationTestRequest,
    _bootstrap_pvalue,
    _permutation_pvalue,
    _refuse_endless,
    _rows_served,
)
from pydantic import BaseModel, ValidationError

from mate.api.modules.cache import DataVersion, ResultCache
from mate.sdk.testing import build_test_context, sample_log


@pytest.mark.asyncio
async def test_a_result_ends_when_either_log_changes() -> None:
    ctx = await build_test_context(sample_log())
    other = (await build_test_context(sample_log(rows=20))).event_log

    async def open_event_log(_log_id: str) -> Any:
        return other

    ctx.open_event_log = open_event_log  # type: ignore[method-assign]
    await ctx.cache.set("permutation__b", {"pvalue": 0.2, "other_log_state": _rows_served(other)})

    async def results() -> dict[str, Any]:
        return await PcompModule().results(ctx, other_log_id="b", test="permutation")

    assert (await results())["pvalue"] == 0.2
    # A filter committed on the other log changes neither its file nor this log's revision.
    other.active_filter = [{"field": "activity", "op": "equals", "value": "a"}]
    with pytest.raises(HTTPException, match="changed since the test"):
        await results()
    other.active_filter = None
    assert (await results())["pvalue"] == 0.2
    ctx.cache.outdated.add("permutation__b")
    with pytest.raises(HTTPException, match="changed since the test"):
        await results()


@pytest.mark.parametrize(
    ("model", "values"),
    [
        (BootstrapTestRequest, {"resample_size": 0}),
        (BootstrapTestRequest, {"bootstrapping_dist_size": 10**9}),
        (PermutationTestRequest, {"distribution_size": 0}),
        (PermutationTestRequest, {"seed": -1}),
    ],
)
def test_a_meaningless_test_is_refused(model: type[BaseModel], values: dict[str, Any]) -> None:
    """Resampling nothing gave p = 0, shown as a highly significant difference."""
    with pytest.raises(ValidationError):
        model.model_validate({"other_log_id": "b", **values})


@pytest.mark.asyncio
async def test_an_update_of_the_module_keeps_the_result(tmp_path: Path) -> None:
    ctx = await build_test_context(sample_log())
    other = (await build_test_context(sample_log(rows=20))).event_log

    async def open_event_log(_log_id: str) -> Any:
        return other

    def on(revision: int, version: str) -> ResultCache:
        data = DataVersion(revision, None)
        return ResultCache(
            "a", "pcomp", "user", root=tmp_path, data_version=data, module_version=version
        )

    ctx.open_event_log = open_event_log  # type: ignore[method-assign]
    result = {"pvalue": 0.2, "other_log_state": _rows_served(other)}
    await on(1, "1.0.2").set("permutation__b", result)
    ctx.cache = on(1, "1.0.3")
    assert await PcompModule().results(ctx, other_log_id="b") == result
    assert await PcompModule().guidance_payload(ctx) is not None
    ctx.cache = on(2, "1.0.3")
    with pytest.raises(HTTPException, match="changed since the test"):
        await PcompModule().results(ctx, other_log_id="b")

    # Neither log changed, so the page must not say so.
    await on(3, "1.0.1").set("permutation__b", result)
    ctx.cache = on(3, "1.0.3")
    with pytest.raises(HTTPException, match="older version"):
        await PcompModule().results(ctx, other_log_id="b")
    assert await PcompModule().guidance_payload(ctx) is None


def test_two_logs_of_mostly_different_traces_are_refused() -> None:
    """The job ran into its time limit half an hour later, without a result."""

    def log(traces: int, first: int = 0) -> set[Any]:
        return {(f"a{i}",) for i in range(first, first + traces)}

    _refuse_endless(log(2000), log(2000), "permutation")  # the same traces: 2 000, not 4 000
    with pytest.raises(ValueError, match="8,000,000 pairs"):
        _refuse_endless(log(2000), log(2000, first=2000), "permutation")
    _refuse_endless(log(6), log(12_000), "bootstrap")  # only the first log is resampled
    with pytest.raises(ValueError, match="Narrow one of the logs"):
        _refuse_endless(log(12_000), log(6), "bootstrap")


def _timed_log(cases: int) -> pd.DataFrame:
    """One activity sequence, and nearly as many different patterns of durations as cases."""
    rng = np.random.default_rng(1)
    rows = [(f"c{case}", f"a{n}", case * 100 + n) for case in range(cases) for n in range(8)]
    df = pd.DataFrame(rows, columns=["case_id", "activity", "hour"])
    df["timestamp"] = pd.Timestamp("2026-01-01") + pd.to_timedelta(df.pop("hour"), unit="h")
    seconds = rng.choice([10, 1000, 3000], len(df))
    return df.assign(start_timestamp=df["timestamp"] - pd.to_timedelta(seconds, unit="s"))


def test_the_limit_counts_the_traces_the_library_compares(monkeypatch: pytest.MonkeyPatch) -> None:
    """Equal sequences with different service times counted as one trace, so a test of hours
    was let through. Needs the module's packages: run it with
    `PYTHONPATH=modules/pcomp/.venv/lib/python3.12/site-packages`."""
    pytest.importorskip("pcomp")
    monkeypatch.setitem(_MAX_PAIRS, "permutation", 1000)
    monkeypatch.setitem(_MAX_PAIRS, "bootstrap", 1000)
    log, other = _timed_log(100), _timed_log(100)
    with pytest.raises(ValueError, match="different traces"):
        _permutation_pvalue(log, other, 10, 42, True)
    assert _bootstrap_pvalue(log, other, 10, 1.0, 42) == 1.0  # compares activities only
    without_start = log.drop(columns="start_timestamp")
    assert _permutation_pvalue(without_start, without_start, 10, 42, True) == 0.0
