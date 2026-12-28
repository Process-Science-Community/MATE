"""Harness for the Ocelescope bridge tests.

The end-to-end tests start the real runner (``runner/.venv``, built by the
module's *Set up runtime* job) against the ``tests/fixtures/plugins`` probe
plugin. Without that runtime they skip, except in CI, which installs it (about 800 MB).
"""

from __future__ import annotations

import asyncio
import os
import shutil
import sys
from pathlib import Path
from typing import Any

import pandas as pd
import pytest
import structlog

_REPO_ROOT = Path(__file__).resolve().parents[3]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

FIXTURE_PLUGINS = Path(__file__).parent / "fixtures" / "plugins"


def sample_tables() -> dict[str, pd.DataFrame]:
    rows = [
        ("e1", "create order", "2024-01-01", "o1", "order"),
        ("e2", "add item", "2024-01-02", "o1", "order"),
        ("e2", "add item", "2024-01-02", "i1", "item"),
        ("e3", "add item", "2024-01-03", "o1", "order"),
        ("e3", "add item", "2024-01-03", "i2", "item"),
        ("e4", "pay", "2024-01-04", "o1", "order"),
        ("e5", "ship", "2024-01-05", "i1", "item"),
        ("e5", "ship", "2024-01-05", "i2", "item"),
    ]
    rel = pd.DataFrame(rows, columns=["ocel:eid", "ocel:activity", "ts", "ocel:oid", "ocel:type"])
    rel["ocel:timestamp"] = pd.to_datetime(rel.pop("ts"), utc=True)
    rel["ocel:qualifier"] = "rel"
    events = (
        rel[["ocel:eid", "ocel:activity", "ocel:timestamp"]]
        .drop_duplicates("ocel:eid")
        .reset_index(drop=True)
    )
    objects = pd.DataFrame(
        {
            "ocel:oid": ["o1", "i1", "i2"],
            "ocel:type": ["order", "item", "item"],
            "price": [None, 2.5, 4.0],
        }
    )
    o2o = pd.DataFrame({"ocel:oid": ["o1"], "ocel:oid_2": ["i1"], "ocel:qualifier": ["contains"]})
    return {"events": events, "objects": objects, "relations": rel, "o2o": o2o}


class FakeObjectLog:
    def __init__(self, tables: dict[str, pd.DataFrame]) -> None:
        self.t = tables

    async def __aenter__(self) -> FakeObjectLog:
        return self

    async def __aexit__(self, *exc: object) -> None:
        return None

    async def events_pandas(self) -> pd.DataFrame:
        return self.t["events"].copy()

    async def objects_pandas(self) -> pd.DataFrame:
        return self.t["objects"].copy()

    async def relations_pandas(self) -> pd.DataFrame:
        return self.t["relations"].copy()

    async def o2o_pandas(self) -> pd.DataFrame:
        return self.t["o2o"].copy()


class MemoryCache:
    def __init__(self) -> None:
        self.d: dict[str, Any] = {}
        self.outdated: set[str] = set()

    # Like the real cache, both yield to other tasks.
    async def get(self, key: str) -> Any:
        await asyncio.sleep(0)
        return self.d.get(key)

    async def set(self, key: str, value: Any) -> None:
        await asyncio.sleep(0)
        self.d[key] = value
        self.outdated.discard(key)

    async def exists(self, key: str) -> bool:
        return key in self.d

    async def is_current(self, key: str, *, since: str | None = None) -> bool:
        return key in self.d and key not in self.outdated

    async def delete(self, key: str) -> None:
        self.d.pop(key, None)


class NoProgress:
    async def update(self, *_a: Any, **_k: Any) -> None:
        return None


class FakeCtx:
    def __init__(self) -> None:
        self.object_log = FakeObjectLog(sample_tables())
        self.cache = MemoryCache()
        self.progress = NoProgress()
        self.config: dict[str, Any] = {"run_timeout_minutes": 5}
        self.log_id = "log-1"
        self.user_id = "user-1"
        self.module_id = "ocelescope_bridge"
        self.is_admin = False
        self.logger = structlog.get_logger("test")
        self._n = 0

    def is_cancelled(self) -> bool:
        return False

    async def check_cancelled(self) -> None:
        return None

    async def refresh_submodules(self) -> None:
        return None

    def next_job(self) -> str:
        self._n += 1
        self._ff_job_id = f"job{self._n}"
        return self._ff_job_id


@pytest.fixture
def ctx() -> FakeCtx:
    return FakeCtx()


@pytest.fixture
def bridge(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Any:
    from modules.ocelescope_bridge import module as bridge

    if not bridge.runtime_ready():
        if not os.environ.get("CI"):
            pytest.skip("Ocelescope runtime not installed (run the module's 'Set up runtime' job)")
        asyncio.run(bridge.install_runtime())
    # A copy: the bridge keeps its plugin descriptions in the plugin folder.
    plugins = tmp_path / "fixture_plugins"
    shutil.copytree(FIXTURE_PLUGINS, plugins, ignore=shutil.ignore_patterns("__pycache__"))
    monkeypatch.setenv("MATE_OCELESCOPE_PLUGIN_DIR", str(plugins))
    bridge._describe_cache.clear()
    return bridge
