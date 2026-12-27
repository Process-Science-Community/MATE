"""The Inductive miner's models: mined when asked for, once for all three views.

Routes run on the SDK's test context; `run_in_process` counts the workers it starts.
"""

from __future__ import annotations

import asyncio
from typing import Any

import pandas as pd
from modules.discovery.module import DiscoveryModule

from mate.sdk.testing import build_test_context, register_frame

from .conftest import in_loop


async def _ctx() -> tuple[Any, list[str]]:
    ctx = await build_test_context(register_frame(_sample_log()), module_id="discovery")
    started: list[str] = []

    async def run_in_process(fn: Any, /, *args: Any, **kwargs: Any) -> Any:
        started.append(fn.__name__)
        return await asyncio.to_thread(fn, *args, **kwargs)

    ctx.run_in_process = run_in_process
    return ctx, started


def _sample_log() -> pd.DataFrame:
    """A small but structurally rich case-centric log.

    Three variants over five activities so the inductive miner produces a
    non-trivial BPMN (tasks + gateways), exercising the real serializer path.
    """
    variants = [
        ["receive", "check", "approve", "pay", "close"],
        ["receive", "check", "reject", "close"],
        ["receive", "check", "approve", "close"],
    ]
    rows: list[dict[str, object]] = []
    base = pd.Timestamp("2024-01-01")
    case_no = 0
    for v_idx, trace in enumerate(variants):
        for _rep in range(8):  # >= min_cases / min_events for the module
            case_no += 1
            case_id = f"c{case_no}"
            start = base + pd.Timedelta(days=case_no, hours=v_idx)
            for step, act in enumerate(trace):
                rows.append(
                    {
                        "case_id": case_id,
                        "activity": act,
                        "timestamp": start + pd.Timedelta(hours=step),
                    }
                )
    return pd.DataFrame(rows)


@in_loop
async def test_get_bpmn_returns_non_empty_xml() -> None:
    ctx, _ = await _ctx()
    out = await DiscoveryModule().bpmn(ctx)

    assert out["kind"] == "bpmn"
    # It is genuine BPMN, not an empty stub.
    assert "definitions" in out["xml"].lower()
    assert "approve" in out["xml"]


@in_loop
async def test_one_mining_serves_all_views_asked_for_at_once() -> None:
    module = DiscoveryModule()
    ctx, started = await _ctx()

    tree, net, bpmn = await asyncio.gather(
        module.process_tree(ctx), module.petri_inductive(ctx), module.bpmn(ctx)
    )

    assert started == ["_inductive_worker"]
    assert [tree["kind"], net["kind"], bpmn["kind"]] == ["process_tree", "petri_net", "bpmn"]
    assert await module.bpmn(ctx) == bpmn
    assert started == ["_inductive_worker"]


@in_loop
async def test_noise_threshold_has_its_own_models() -> None:
    """Without noise the Infrequent variant is the plain miner; with noise it is not."""
    module = DiscoveryModule()
    ctx, started = await _ctx()

    plain = await module.petri_inductive(ctx)
    assert await module.petri_imf(ctx, noise_threshold=0.0) == plain
    assert len(started) == 1
    await module.petri_imf(ctx, noise_threshold=0.4)
    await module.petri_imf(ctx, noise_threshold=0.2)
    assert len(started) == 3


@in_loop
async def test_an_outdated_model_is_mined_again() -> None:
    module = DiscoveryModule()
    ctx, started = await _ctx()
    await module.process_tree(ctx)
    ctx.cache.outdated |= {"process_tree", "petri_net_inductive", "bpmn_inductive"}

    await module.process_tree(ctx)

    assert len(started) == 2


@in_loop
async def test_precompute_counts_the_map_and_mines_nothing() -> None:
    """The page waits for this job, and a miner can take minutes."""
    ctx, started = await _ctx()

    await DiscoveryModule().precompute(ctx, {})

    assert started == []
    assert set(ctx.cache.data) == {"dfg"}


def test_editing_routes_are_removed() -> None:
    # The BPMN view is strictly read-only: the upload / save / reset endpoints
    # must no longer exist on the module.
    for removed in ("bpmn_upload", "bpmn_save", "bpmn_reset"):
        assert not hasattr(DiscoveryModule, removed), f"{removed} should be gone"
    # The read-only surface is still present.
    assert hasattr(DiscoveryModule, "bpmn")
    assert hasattr(DiscoveryModule, "bpmn_download")
