"""Harness for the ProM Bridge tests.

Unit tests need nothing. The end-to-end tests talk to a running mate-prom
sidecar and skip unless MATE_PROM_TEST_URL points at one, e.g.

    modules/prom_bridge/server/run-local.sh &
    MATE_PROM_TEST_URL=http://localhost:8095 pytest modules/prom_bridge
"""

from __future__ import annotations

import os
import sys
from pathlib import Path
from typing import Any

import pandas as pd
import pytest
import structlog

_REPO_ROOT = Path(__file__).resolve().parents[3]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))


def sample_events() -> pd.DataFrame:
    rows = []
    variants = [
        ["register", "check", "ship"],
        ["register", "check", "ship"],
        ["register", "check", "cancel"],
        ["register", "ship"],  # skips "check": not perfectly fitting
    ]
    for c, trace in enumerate(variants):
        for i, act in enumerate(trace):
            rows.append(
                {
                    "case_id": f"c{c}",
                    "activity": act,
                    "timestamp": pd.Timestamp("2026-01-01", tz="UTC")
                    + pd.Timedelta(hours=c * 10 + i),
                    "resource": ["ann", "bob", "cid"][i % 3],
                }
            )
    return pd.DataFrame(rows)


class FakeEventLog:
    def __init__(self, df: pd.DataFrame) -> None:
        self.df = df

    async def __aenter__(self) -> FakeEventLog:
        return self

    async def __aexit__(self, *exc: object) -> None:
        return None

    async def pandas(self) -> pd.DataFrame:
        return self.df.copy()

    async def pm4py(self) -> pd.DataFrame:
        import pm4py.utils as pmu

        renamed = self.df.rename(
            columns={
                "case_id": "case:concept:name",
                "activity": "concept:name",
                "timestamp": "time:timestamp",
            }
        )
        return pmu.format_dataframe(renamed)


class MemoryCache:
    """Like the real cache: an entry stays readable after the log's data changed, but is not current."""

    def __init__(self) -> None:
        self.d: dict[str, Any] = {}
        self.stamp: dict[str, int] = {}
        self.revision = 1

    async def get(self, key: str) -> Any:
        return self.d.get(key)

    async def set(self, key: str, value: Any) -> None:
        self.d[key] = value
        self.stamp[key] = self.revision

    async def exists(self, key: str) -> bool:
        return key in self.d

    async def is_current(self, key: str, *, since: str | None = None) -> bool:
        return key in self.d and self.stamp[key] == self.revision

    async def delete(self, key: str) -> None:
        self.d.pop(key, None)


class NoProgress:
    async def update(self, *_a: Any, **_k: Any) -> None:
        return None


class FakeCtx:
    def __init__(self, url: str) -> None:
        self.event_log = FakeEventLog(sample_events())
        self.cache = MemoryCache()
        self.progress = NoProgress()
        self.config: dict[str, Any] = {"prom_url": url, "run_timeout_minutes": 5}
        self.log_id = "log-1"
        self.user_id = "user-1"
        self.module_id = "prom_bridge"
        self.is_admin = False
        self.logger = structlog.get_logger("test")
        self.cancelled = False
        self._n = 0

    def is_cancelled(self) -> bool:
        return self.cancelled

    async def check_cancelled(self) -> None:
        return None

    def next_job(self) -> str:
        self._n += 1
        self._ff_job_id = f"job{self._n}"
        return self._ff_job_id


@pytest.fixture
def prom_url() -> str:
    url = os.environ.get("MATE_PROM_TEST_URL")
    if not url:
        pytest.skip("no mate-prom sidecar (set MATE_PROM_TEST_URL)")
    return url


@pytest.fixture
def ctx(prom_url: str) -> FakeCtx:
    return FakeCtx(prom_url)
