from __future__ import annotations

import pytest
from modules.performance.module import PerformanceModule

from mate.sdk.testing import build_test_context, sample_log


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
