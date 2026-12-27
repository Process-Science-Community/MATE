"""A stored test result is served as long as both logs are what they were."""

from __future__ import annotations

from typing import Any

import pytest
from fastapi import HTTPException
from modules.pcomp.module import (
    BootstrapTestRequest,
    PcompModule,
    PermutationTestRequest,
    _rows_served,
)
from pydantic import BaseModel, ValidationError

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
