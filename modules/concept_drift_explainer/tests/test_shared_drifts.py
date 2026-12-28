"""What the viewer of a shared dashboard reads, and what an update or a data change leaves."""

from __future__ import annotations

import importlib
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pandas as pd
import pytest
from fastapi import HTTPException

from mate.api.config import get_settings
from mate.api.modules.cache import DataVersion, ResultCache
from mate.api.modules.event_log_access import EventLogAccess

_PKG = "modules.concept_drift_explainer"


@pytest.fixture
def cde(monkeypatch: pytest.MonkeyPatch) -> Any:
    # The AI parts need the module's own venv; what is tested here uses none of them.
    for name in (
        "agents.chatbot_agent",
        "agents.drift_agent",
        "graph.build_graph",
        "utils.embeddings",
        "utils.ingest_documents",
        "utils.llm",
        "utils.pinecone_client",
    ):
        monkeypatch.setitem(sys.modules, f"{_PKG}.{name}", MagicMock())
    monkeypatch.delitem(sys.modules, f"{_PKG}.module", raising=False)
    module = importlib.import_module(f"{_PKG}.module")
    del sys.modules[f"{_PKG}.module"]  # built on the stubs above, so not for other tests
    return module


@pytest.mark.asyncio
async def test_viewer_reads_the_owners_detections(
    cde: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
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
    out = await cde.ConceptDriftExplainerModule().list_drifts(ctx)
    assert (out["ran"], out["drifts"]) == (False, [])

    # A detection that found nothing did run: the page must not ask for another one.
    await cache("cv4cdd", 2).set("detections", {"n_windows": 10, "drifts": []})
    out = await cde.ConceptDriftExplainerModule().list_drifts(ctx)
    assert (out["ran"], out["drifts"]) == (True, [])


@pytest.mark.asyncio
async def test_the_chat_is_the_owners_and_belongs_to_the_data(
    cde: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(get_settings(), "data_dir", tmp_path)
    monkeypatch.setattr(
        cde, "load_module_ai_clients", AsyncMock(return_value=SimpleNamespace(chat=None))
    )

    def chatbot(state: dict[str, Any]) -> dict[str, Any]:
        return {"chat_history": [*state["chat_history"], [state["user_question"], "answer"]]}

    sys.modules[f"{_PKG}.agents.chatbot_agent"].make_chatbot_agent = lambda llm: chatbot  # type: ignore[attr-defined]
    module = cde.ConceptDriftExplainerModule()

    def on(revision: int, version: str, user: str = "owner") -> Any:
        data = DataVersion(revision, None)
        cache = ResultCache("log", module.id, "owner", data_version=data, module_version=version)
        return SimpleNamespace(
            log_id="log",
            user_id=user,
            event_log=EventLogAccess("log", "owner"),
            cache=cache,
            config=SimpleNamespace(value={}),
        )

    async def ask(ctx: Any, question: str) -> list[Any]:
        request = cde.ChatRequest(drift_key="d", user_question=question)
        return (await module.chat(ctx, request))["chat_history"]

    async def history(ctx: Any) -> list[Any]:
        return (await module.get_chat(ctx, drift_key="d"))["chat_history"]

    await on(1, "1.0.4").cache.set("explanations", {"d": {"explanation": {}}})
    await ask(on(1, "1.0.4"), "first")
    updated = on(1, "1.1.0")
    assert await history(updated) == [["first", "answer"]]
    assert len(await ask(updated, "second")) == 2
    assert await history(on(1, "1.1.0", user="viewer")) == []

    changed = on(2, "1.1.0")
    assert (await module.list_explanations(changed))["explanations"] == {}
    assert await history(changed) == []
    with pytest.raises(HTTPException, match="Run /explain"):
        await ask(changed, "about data that is gone")
    await changed.cache.set("explanations", {"d": {"explanation": {}}})
    assert await ask(changed, "third") == [["third", "answer"]]
