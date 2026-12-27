"""The saved and requested thresholds reach the mined models."""

from __future__ import annotations

from datetime import datetime, timedelta
from pathlib import Path

import pandas as pd
from modules.discovery.module import _heuristics_net_worker, _imf_noise


def _log(path: Path) -> str:
    """20 cases a-b-c and two that swap b and c."""
    rows = []
    for case in range(22):
        trace = "acb" if case < 2 else "abc"
        for i, act in enumerate(trace):
            rows.append((str(case), act, datetime(2024, 1, 1) + timedelta(days=case, hours=i)))
    pd.DataFrame(rows, columns=["case_id", "activity", "timestamp"]).to_parquet(path)
    return str(path)


def _edges(path: str, dependency: float) -> set[tuple[str, str]]:
    net = _heuristics_net_worker(path, dependency, 0.65, 0.5)
    return {(e["source"], e["target"]) for e in net["edges"]}


def test_dependency_threshold_removes_weak_connections(tmp_path: Path) -> None:
    log = _log(tmp_path / "log.parquet")
    assert _edges(log, 0.5) == {("a", "b"), ("a", "c"), ("b", "c")}
    assert _edges(log, 0.8) == {("a", "b")}


def test_noise_threshold_prefers_request_then_setting() -> None:
    config = {"imf_noise_threshold": 0.4}
    assert _imf_noise(config, 0.0) == 0.0
    assert _imf_noise(config) == 0.4
    assert _imf_noise({}) == 0.2
