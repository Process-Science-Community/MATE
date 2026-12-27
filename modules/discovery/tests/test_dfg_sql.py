"""The process map counted by DuckDB is the one pm4py discovers."""

from __future__ import annotations

import math
import random
from pathlib import Path
from typing import Any

import pandas as pd
import pytest
from modules.discovery.dfg_sql import compute_dfg
from modules.discovery.module import _dfg_worker

from mate.sdk.testing import build_test_context, register_frame

from .conftest import in_loop


def _random_log(seed: int, *, start_timestamps: bool) -> pd.DataFrame:
    """Cases of 1 to 9 events, interleaved in the file, with many equal timestamps."""
    rnd = random.Random(seed)
    base = pd.Timestamp("2024-03-31 01:30:00")
    rows = []
    for case in range(60):
        at = base + pd.Timedelta(hours=rnd.randrange(50))
        for _ in range(rnd.randint(1, 9)):
            at += pd.Timedelta(microseconds=rnd.choice([0, 0, 1, 999_999, 3_600_000_000]))
            row: dict[str, Any] = {
                "case_id": f"c{case}",
                "activity": rnd.choice(["Prüfen", "a", "A", "b' c", "x__y"]),
                "timestamp": at,
            }
            if start_timestamps:
                row["start_timestamp"] = at - pd.Timedelta(minutes=rnd.randrange(90))
            rows.append(row)
    rnd.shuffle(rows)
    return pd.DataFrame(rows)


def _assert_same(new: Any, old: Any, where: str = "$") -> None:
    if isinstance(old, dict):
        assert list(new) == list(old), where
        for key, value in old.items():
            _assert_same(new[key], value, f"{where}.{key}")
    elif isinstance(old, list):
        assert len(new) == len(old), where
        for i, (a, b) in enumerate(zip(new, old, strict=True)):
            _assert_same(a, b, f"{where}[{i}]")
    elif isinstance(old, float):
        assert math.isclose(new, old, rel_tol=1e-9, abs_tol=1e-9), (where, new, old)
    else:
        assert new == old, where


@pytest.mark.parametrize("start_timestamps", [False, True])
@pytest.mark.parametrize("seed", range(6))
@in_loop
async def test_same_graph_as_pm4py(seed: int, start_timestamps: bool, tmp_path: Path) -> None:
    frame = _random_log(seed, start_timestamps=start_timestamps)
    ctx = await build_test_context(register_frame(frame), workdir=tmp_path)
    path, _ = await ctx.event_log.materialize_parquet()

    async with ctx.event_log as log:
        new = await compute_dfg(log)

    _assert_same(new, _dfg_worker(path, 1.0))
