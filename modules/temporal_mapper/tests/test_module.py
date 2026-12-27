"""The route uses the log's dataset settings for every parameter the request omits."""

from __future__ import annotations

from typing import Any

import pytest
from modules.temporal_mapper import module as tm


class _Log:
    async def __aenter__(self) -> _Log:
        return self

    async def __aexit__(self, *exc: object) -> None: ...

    async def pandas(self, columns: list[str] | None = None) -> str:
        return "events"


class _Ctx:
    event_log = _Log()

    def __init__(self) -> None:
        self.config = {"time_unit": "week", "similarity_threshold": 0.5, "pca_enabled": True}


@pytest.mark.asyncio
async def test_graph_prefers_request_then_log_settings(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[tuple[Any, ...]] = []
    monkeypatch.setattr(tm, "compute", lambda *args: seen.append(args) or {})
    module = tm.TemporalMapperModule()
    # FastAPI resolves `Query(None)`; a direct call has to pass the None itself.
    unset = dict.fromkeys(("loop_size", "pca_variance"))

    await module.graph(_Ctx(), similarity_threshold=None, **unset)
    await module.graph(_Ctx(), similarity_threshold=0.0, pca_enabled=False, **unset)

    assert seen[0] == ("events", "week", 0.5, "hclust", "consecutive", 2, True, 95)
    assert seen[1] == ("events", "week", 0.0, "hclust", "consecutive", 2, False, 95)
