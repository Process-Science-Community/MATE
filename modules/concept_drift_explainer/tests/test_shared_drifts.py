"""A shared dashboard's viewer reads the drifts the log's owner computed."""

from __future__ import annotations

import importlib
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pandas as pd
import pytest

from mate.api.config import get_settings
from mate.api.modules.cache import DataVersion, ResultCache
from mate.api.modules.event_log_access import EventLogAccess

_PKG = "modules.concept_drift_explainer"


@pytest.mark.asyncio
async def test_viewer_reads_the_owners_detections(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The AI parts need the module's own venv; listing drifts uses none of them.
    for name in (
        "agents.drift_agent",
        "graph.build_graph",
        "utils.embeddings",
        "utils.ingest_documents",
        "utils.llm",
        "utils.pinecone_client",
    ):
        monkeypatch.setitem(sys.modules, f"{_PKG}.{name}", MagicMock())
    monkeypatch.delitem(sys.modules, f"{_PKG}.module", raising=False)
    cde = importlib.import_module(f"{_PKG}.module")
    del sys.modules[f"{_PKG}.module"]  # built on the stubs above, so not for other tests
    monkeypatch.setattr(cde, "build_drift_record", lambda *, cv4cdd_drift, **_: dict(cv4cdd_drift))

    monkeypatch.setattr(get_settings(), "data_dir", tmp_path)
    # What the loader hands a viewer: the owner's log and cache, the viewer's user_id.
    event_log = EventLogAccess("log", "owner")
    event_log.events_path.parent.mkdir(parents=True)
    pd.DataFrame({"case_id": ["1"], "activity": ["a"]}).to_parquet(event_log.events_path)

    def cache(module: str, revision: int) -> ResultCache:
        return ResultCache("log", module, "owner", data_version=DataVersion(revision, None))

    await cache("cv4cdd", 1).set("detections", {"n_windows": 10, "drifts": [{"type": "sudden"}]})
    ctx = SimpleNamespace(
        log_id="log",
        user_id="viewer",
        event_log=event_log,
        cache=cache("concept_drift_explainer", 1),
    )

    out = await cde.ConceptDriftExplainerModule().list_drifts(ctx)

    assert out["ran"] is True
    assert [d["type"] for d in out["drifts"]] == ["sudden"]

    # A filter or an edit raises the revision: these are no drifts of the log any more.
    ctx.cache = cache("concept_drift_explainer", 2)
    assert (await cde.ConceptDriftExplainerModule().list_drifts(ctx))["drifts"] == []
