from __future__ import annotations

import contextlib
import hashlib
import json
from pathlib import Path
from typing import Any

from fastapi import HTTPException
from pydantic import BaseModel, Field

from mate.sdk import Module, ModuleContext, job, route


def _cached_test_keys(cache: Any, prefix: str) -> list[str]:
    """Cache keys matching ``{prefix}__{other_log_id}``, newest first.

    The SDK cache Protocol has no list API, but the platform's ``ResultCache``
    exposes its directory - the same duck-typed peek the performance module
    uses for its freshness check. Returns ``[]`` when the cache doesn't expose
    a directory (e.g. a stub or an unbound cache).
    """
    root = getattr(cache, "dir", None)
    if root is None:
        return []
    try:
        candidates = sorted(
            Path(root).glob(f"{prefix}__*.json"),
            key=lambda p: p.stat().st_mtime,
            reverse=True,
        )
    except OSError:
        return []
    return [p.stem for p in candidates]


# The first version whose stored results still hold: before it, a resample size of 0 counted.
_RESULTS_SINCE = "1.0.2"

# What the comparators look for: beyond the three columns of every log, the ones they take
# an event's duration from.
_LOG_COLUMNS = (
    "case_id",
    "activity",
    "timestamp",
    "start_timestamp",
    "lifecycle:transition",
    "concept:instance",
)


def _rows_served(access: Any) -> str:
    """Which rows a log's view serves: the state of its file and the filter in force.
    `ctx.cache.is_current` watches the page's own log only."""
    path = getattr(access, "events_path", None)
    changed = 0
    if isinstance(path, Path):
        with contextlib.suppress(OSError):
            changed = path.stat().st_mtime_ns
    applied = json.dumps(getattr(access, "active_filter", None), sort_keys=True, default=str)
    return hashlib.sha1(f"{changed}:{applied}".encode()).hexdigest()[:16]


def _to_pcomp_df(df: Any) -> Any:
    import pm4py

    df = df.copy()
    if df["timestamp"].dt.tz is None:
        df["timestamp"] = df["timestamp"].dt.tz_localize("UTC")
    return pm4py.format_dataframe(
        df,
        case_id="case_id",
        activity_key="activity",
        timestamp_key="timestamp",
    )


# Pairs of traces a test may compare, about ten minutes on a laptop. A job is stopped after
# half an hour, and two logs of 12 000 different traces would need hours.
_MAX_PAIRS = {"permutation": 4_500_000, "bootstrap": 20_000_000}


def _refuse_endless(base: set[Any], other: set[Any], test: str) -> None:
    if test == "permutation":
        pairs = len(base | other) ** 2 // 2
    else:
        pairs = len(base) * (len(base) + len(other))
    if pairs > _MAX_PAIRS[test]:
        raise ValueError(
            f"The {test} test compares every pair of different traces, and these logs have "
            f"{pairs:,} pairs (limit {_MAX_PAIRS[test]:,}). Narrow one of the logs with a filter "
            "on its Events tab, for example to a shorter period, and run the test again."
        )


def _bounded(comparator: Any, test: str) -> Any:
    """*comparator*, which refuses too many pairs once it knows the traces it compares. Only
    it can tell: the permutation test also tells traces apart by how long their events took."""
    extract = comparator.extract_representations

    def checked(log_1: Any, log_2: Any) -> tuple[list[Any], list[Any]]:
        base, other = extract(log_1, log_2)
        _refuse_endless(set(base), set(other), test)
        return base, other

    comparator.extract_representations = checked
    return comparator


# The other backend, `wasserstein`, is built for NumPy 1: with the platform's NumPy 2 every
# distance fails there first and is then computed by `ot`. Same values, three times faster.
_EMD_BACKEND = "ot"


# Both run in a child process (`ctx.run_in_process`): minutes of Python that would hold up
# every request in the API's process, and that no cancel or timeout could stop there.
def _permutation_pvalue(
    df_baseline: Any, df_other: Any, distribution_size: int, seed: int, weighted_time_cost: bool
) -> float:
    from pcomp.emd.comparators.permutation_test import Timed_Levenshtein_PermutationComparator

    comparator = Timed_Levenshtein_PermutationComparator(
        _to_pcomp_df(df_baseline),
        _to_pcomp_df(df_other),
        distribution_size=distribution_size,
        seed=seed,
        weighted_time_cost=weighted_time_cost,
        verbose=False,
        emd_backend=_EMD_BACKEND,
    )
    return float(_bounded(comparator, "permutation").compare().pvalue)


def _bootstrap_pvalue(
    df_baseline: Any, df_other: Any, distribution_size: int, resample_size: float, seed: int
) -> float:
    from pcomp.emd.comparators.bootstrap import ControlFlowBootstrapComparator

    comparator = ControlFlowBootstrapComparator(
        _to_pcomp_df(df_baseline),
        _to_pcomp_df(df_other),
        bootstrapping_dist_size=distribution_size,
        resample_size=resample_size,
        seed=seed,
        verbose=False,
        emd_backend=_EMD_BACKEND,
    )
    return float(_bounded(comparator, "bootstrap").compare().pvalue)


# The bounds the panel shows. Without them a resample size of 0 gave p = 0, "highly significant".
class PermutationTestRequest(BaseModel):
    other_log_id: str
    distribution_size: int = Field(1000, ge=100, le=20_000)
    seed: int = Field(42, ge=0, lt=2**32)
    weighted_time_cost: bool = True


class BootstrapTestRequest(BaseModel):
    other_log_id: str
    bootstrapping_dist_size: int = Field(1000, ge=100, le=20_000)
    resample_size: float = Field(1.0, ge=0.1, le=1)
    seed: int = Field(42, ge=0, lt=2**32)


class PcompModule(Module):
    id = "pcomp"

    guidance_system_prompt = (
        "You are a process-mining analyst interpreting statistical "
        "log-comparison tests: permutation and bootstrap tests on the Earth "
        "Mover's Distance between two event logs. A small p-value "
        "(conventionally < 0.05) means the logs differ significantly; a large "
        "one means no significant difference was detected. Always name the "
        "compared log ids and the test parameters (distribution size, seed, "
        "resample size) alongside each p-value."
    )
    guidance_user_prefix = "Interpret these statistical log-comparison test results:"

    async def guidance_payload(self, ctx: ModuleContext) -> dict[str, Any] | None:
        """Compact summary of the cached test results for AI guidance.

        Results are cached as ``permutation__{other_log_id}`` /
        ``bootstrap__{other_log_id}``; the newest few of each are resolved by
        peeking at the cache directory. Reads only ``ctx.cache`` - never the
        event log - so it works under the restricted AI/MCP context. Returns
        ``None`` until at least one test has been run.
        """

        async def _collect(prefix: str) -> list[dict[str, Any]]:
            out: list[dict[str, Any]] = []
            for key in _cached_test_keys(ctx.cache, prefix)[:5]:
                if not await ctx.cache.is_current(key, since=_RESULTS_SINCE):
                    continue
                cached = await ctx.cache.get(key)
                if isinstance(cached, dict):
                    out.append(cached)
            return out

        permutation = await _collect("permutation")
        bootstrap = await _collect("bootstrap")
        if not permutation and not bootstrap:
            return None
        return {"permutation_tests": permutation, "bootstrap_tests": bootstrap}

    async def _open_other(self, ctx: ModuleContext, other_log_id: str) -> Any:
        try:
            return await ctx.open_event_log(other_log_id)
        except PermissionError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc

    async def _load_pair(self, ctx: ModuleContext, other_log_id: str) -> tuple[Any, Any, str]:
        """Both logs, and what the rows of the second one were (`_rows_served`)."""
        async with ctx.event_log as log:
            df_baseline = await log.pandas(columns=_LOG_COLUMNS)
        async with await self._open_other(ctx, other_log_id) as other_log:
            served = _rows_served(other_log)
            df_other = await other_log.pandas(columns=_LOG_COLUMNS)
        return df_baseline, df_other, served

    @route.post("/permutation-test")
    @job(progress=True, long=True, title="Pcomp - Permutation Test")
    async def permutation_test(
        self, ctx: ModuleContext, body: PermutationTestRequest
    ) -> dict[str, Any]:
        await ctx.progress.update(0.0, "Loading event logs")
        df_baseline, df_other, served = await self._load_pair(ctx, body.other_log_id)

        # No share of the work is known from here on, so the bar shows activity only.
        await ctx.progress.update(0, "Running permutation test")
        pvalue = await ctx.run_in_process(
            _permutation_pvalue,
            df_baseline,
            df_other,
            body.distribution_size,
            body.seed,
            body.weighted_time_cost,
        )
        result = {
            "kind": "pcomp_permutation_test",
            "pvalue": pvalue,
            "baseline_log_id": ctx.log_id,
            "other_log_id": body.other_log_id,
            "other_log_state": served,
            "distribution_size": body.distribution_size,
            "seed": body.seed,
            "weighted_time_cost": body.weighted_time_cost,
        }
        await ctx.progress.update(0.95, "Caching result")
        await ctx.cache.set(f"permutation__{body.other_log_id}", result)
        await ctx.progress.update(1.0, "Done")
        return result

    @route.post("/bootstrap-test")
    @job(progress=True, long=True, title="Pcomp - Bootstrap Test")
    async def bootstrap_test(
        self, ctx: ModuleContext, body: BootstrapTestRequest
    ) -> dict[str, Any]:
        await ctx.progress.update(0.0, "Loading event logs")
        df_baseline, df_other, served = await self._load_pair(ctx, body.other_log_id)

        await ctx.progress.update(0, "Running bootstrap test")
        pvalue = await ctx.run_in_process(
            _bootstrap_pvalue,
            df_baseline,
            df_other,
            body.bootstrapping_dist_size,
            body.resample_size,
            body.seed,
        )
        result = {
            "kind": "pcomp_bootstrap_test",
            "pvalue": pvalue,
            "baseline_log_id": ctx.log_id,
            "other_log_id": body.other_log_id,
            "other_log_state": served,
            "bootstrapping_dist_size": body.bootstrapping_dist_size,
            "resample_size": body.resample_size,
            "seed": body.seed,
        }
        await ctx.progress.update(0.95, "Caching result")
        await ctx.cache.set(f"bootstrap__{body.other_log_id}", result)
        await ctx.progress.update(1.0, "Done")
        return result

    @route.get("/results")
    async def results(
        self,
        ctx: ModuleContext,
        other_log_id: str = "",
        test: str = "permutation",
    ) -> dict[str, Any]:
        if not other_log_id:
            raise HTTPException(status_code=422, detail="other_log_id is required")
        prefix = "permutation" if test == "permutation" else "bootstrap"
        key = f"{prefix}__{other_log_id}"
        cached = await ctx.cache.get(key)
        if cached is None:
            raise HTTPException(status_code=404, detail="No result cached - run the test first.")
        async with await self._open_other(ctx, other_log_id) as other_log:
            same = cached.get("other_log_state") == _rows_served(other_log)
        if not same or not await ctx.cache.is_current(key, since="0"):
            raise HTTPException(
                status_code=404,
                detail="One of the logs has changed since the test - run the test again.",
            )
        if not await ctx.cache.is_current(key, since=_RESULTS_SINCE):
            raise HTTPException(
                status_code=404,
                detail="An older version of this module computed the result - run the test again.",
            )
        return cached
