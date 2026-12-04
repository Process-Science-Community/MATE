"""Unit tests for the time-slicing + per-slice metric series.

Exercises the pure functions in :mod:`modules.complexity_over_time.slicing`
against a synthetic log spanning several months - no ``ModuleContext`` needed -
plus the module's result-cache freshness against the ``mate.sdk.testing`` fakes.
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import pandas as pd
from modules.complexity_over_time.complexity_core import compute_basic_metrics
from modules.complexity_over_time.slicing import case_starts, compute_timeseries

from mate.sdk.freshness import REVISION_FIELD
from mate.sdk.testing import build_test_context, load_module, sample_log


def _synthetic_log(
    months: int = 6,
    cases_per_month: int = 8,
    variants: int = 3,
) -> pd.DataFrame:
    """Build a multi-month log: each case is a short trace; case start time is
    spread across ``months`` so every slicing mode has something to bucket."""
    rows: list[dict[str, object]] = []
    activity_pool = ["submit", "review", "approve", "pay", "close", "escalate"]
    case_counter = 0
    base = pd.Timestamp("2023-01-05")
    for m in range(months):
        month_start = base + pd.DateOffset(months=m)
        for c in range(cases_per_month):
            case_counter += 1
            case_id = f"c{case_counter}"
            # Stagger case start across the month; pick a variant by rotation.
            start = month_start + pd.Timedelta(days=(c % 25), hours=c)
            variant = c % variants
            trace = activity_pool[: 2 + variant]  # length 2..(1+variants)
            for step, act in enumerate(trace):
                rows.append(
                    {
                        "case_id": case_id,
                        "activity": act,
                        "timestamp": start + pd.Timedelta(hours=step),
                    }
                )
    return pd.DataFrame(rows)


# ── case_starts ───────────────────────────────────────────────────────────────


def test_case_starts_is_first_event_per_case():
    df = _synthetic_log(months=2, cases_per_month=3)
    starts = case_starts(df)
    assert set(starts.index) == set(df["case_id"].unique())
    for case_id, start in starts.items():
        assert start == df[df["case_id"] == case_id]["timestamp"].min()


# ── absolute mode ─────────────────────────────────────────────────────────────


def test_absolute_returns_requested_slice_count():
    df = _synthetic_log(months=6)
    out = compute_timeseries(df, "absolute", {"slices": 12}, min_cases=1)
    assert out["mode"] == "absolute"
    assert out["params"]["slices"] == 12
    assert len(out["slices"]) == 12
    # Every case lands in exactly one absolute bin.
    total_cases = sum(p["n_cases"] for p in out["slices"])
    assert total_cases == df["case_id"].nunique()


def test_absolute_metric_keys_match_compute_basic_metrics():
    df = _synthetic_log(months=6)
    out = compute_timeseries(df, "absolute", {"slices": 6}, min_cases=1)
    assert out["metric_keys"], "metric_keys must be non-empty"
    assert "exponential_k" not in out["metric_keys"]
    assert "variant_entropy" in out["metric_keys"]

    expected = set(compute_basic_metrics(df)) - {"exponential_k"}
    assert set(out["metric_keys"]) == expected

    populated = next(p for p in out["slices"] if p["metrics"] is not None)
    assert set(out["metric_keys"]).issubset(set(populated["metrics"]))


# ── calendar mode ─────────────────────────────────────────────────────────────


def test_calendar_monthly_covers_every_month_no_gaps():
    df = _synthetic_log(months=6)
    out = compute_timeseries(df, "calendar", {"granularity": "monthly"}, min_cases=1)
    assert out["mode"] == "calendar"
    assert out["params"]["freq"] == "M"
    # Jan..Jun 2023 inclusive → 6 contiguous month periods.
    labels = [p["label"] for p in out["slices"]]
    assert labels == ["2023-01", "2023-02", "2023-03", "2023-04", "2023-05", "2023-06"]
    assert all(p["n_cases"] > 0 for p in out["slices"])


def test_calendar_auto_picks_a_frequency():
    df = _synthetic_log(months=6)
    out = compute_timeseries(df, "calendar", {"granularity": "auto"}, min_cases=1)
    assert out["params"]["granularity"] == "auto"
    assert out["params"]["freq"] in {"D", "W", "M", "Q", "Y"}
    assert len(out["slices"]) >= 1


def test_calendar_reindex_yields_null_gap_for_empty_period():
    # Two clusters of cases with a multi-month hole between them.
    early = _synthetic_log(months=1, cases_per_month=5)
    late = _synthetic_log(months=1, cases_per_month=5)
    late = late.copy()
    late["timestamp"] = late["timestamp"] + pd.DateOffset(months=4)
    late["case_id"] = late["case_id"] + "_late"
    df = pd.concat([early, late], ignore_index=True)

    out = compute_timeseries(df, "calendar", {"granularity": "monthly"}, min_cases=1)
    empty = [p for p in out["slices"] if p["n_cases"] == 0]
    assert empty, "the gap months should appear as slices"
    assert all(p["metrics"] is None for p in empty)


# ── sliding mode ──────────────────────────────────────────────────────────────


def test_sliding_windows_overlap_and_cover_span():
    df = _synthetic_log(months=4)
    out = compute_timeseries(df, "sliding", {"window": 30.0, "step": 15.0}, min_cases=1)
    assert out["mode"] == "sliding"
    assert out["params"] == {"window": 30.0, "step": 15.0}
    assert len(out["slices"]) >= 2
    # Overlapping windows (step < window) ⇒ a case can be counted more than once,
    # so the summed n_cases exceeds the distinct case count.
    total = sum(p["n_cases"] for p in out["slices"])
    assert total >= df["case_id"].nunique()


# ── min_cases gating / null points ────────────────────────────────────────────


def test_min_cases_blanks_thin_slices():
    df = _synthetic_log(months=6, cases_per_month=8)
    high = compute_timeseries(df, "absolute", {"slices": 40}, min_cases=5)
    thin = [p for p in high["slices"] if 0 < p["n_cases"] < 5]
    assert thin, "expected some slices below the threshold with many bins"
    assert all(p["metrics"] is None for p in thin)
    # metric_keys still populated from a slice that cleared the threshold.
    assert high["metric_keys"]


def test_metric_keys_populated_even_when_all_slices_thin():
    df = _synthetic_log(months=2, cases_per_month=4)
    out = compute_timeseries(df, "absolute", {"slices": 2}, min_cases=10_000)
    assert all(p["metrics"] is None for p in out["slices"])
    assert out["metric_keys"], "fallback to whole-log key set"


# ── edge cases ────────────────────────────────────────────────────────────────


def test_non_datetime_timestamps_are_coerced():
    df = _synthetic_log(months=3)
    df = df.copy()
    df["timestamp"] = df["timestamp"].astype(str)
    out = compute_timeseries(df, "calendar", {"granularity": "monthly"}, min_cases=1)
    assert len(out["slices"]) == 3
    assert any(p["metrics"] is not None for p in out["slices"])


def test_degenerate_single_instant_collapses_to_one_slice():
    rows = [
        {"case_id": f"c{i}", "activity": a, "timestamp": pd.Timestamp("2023-03-01")}
        for i in range(4)
        for a in ("submit", "approve")
    ]
    df = pd.DataFrame(rows)
    out = compute_timeseries(df, "absolute", {"slices": 10}, min_cases=1)
    assert len(out["slices"]) == 1
    assert out["slices"][0]["n_cases"] == 4


def test_pentland_process_overflow_is_guarded():
    """A log whose DF-edge count dwarfs its activity count used to raise
    OverflowError (10**huge) inside the vendored core and fail the whole
    precompute job. It must now degrade to a None metric."""
    from modules.complexity_over_time.complexity_core import pentland_process

    acts = [f"a{i}" for i in range(70)]
    seq: list[str] = []
    for a in acts:
        for b in acts:
            seq.extend((a, b))
    t0 = pd.Timestamp("2023-01-01")
    df = pd.DataFrame(
        {
            "case_id": "c1",
            "activity": seq,
            "timestamp": [t0 + pd.Timedelta(seconds=i) for i in range(len(seq))],
        }
    )
    assert pentland_process(df) is None
    # And the full slice pipeline survives it (single calendar slice).
    out = compute_timeseries(df, "calendar", {"granularity": "yearly"}, min_cases=1)
    populated = [p for p in out["slices"] if p["metrics"] is not None]
    assert populated
    assert populated[0]["metrics"]["pentland_process"] is None


def test_nat_timestamps_survive_slicing():
    df = _synthetic_log(months=3)
    df = df.copy()
    df.loc[df.index[::7], "timestamp"] = pd.NaT
    out = compute_timeseries(df, "calendar", {"granularity": "monthly"}, min_cases=1)
    assert any(p["metrics"] is not None for p in out["slices"])


def test_progress_callback_ticks_once_per_computed_slice():
    df = _synthetic_log(months=6)
    ticks: list[tuple[float, str]] = []
    out = compute_timeseries(
        df,
        "calendar",
        {"granularity": "monthly"},
        min_cases=1,
        progress=lambda f, m: ticks.append((f, m)),
    )
    computed = [p for p in out["slices"] if p["n_cases"] >= 1]
    assert len(ticks) == len(computed)
    fractions = [f for f, _ in ticks]
    assert fractions == sorted(fractions)
    assert all(0.0 <= f <= 1.0 for f in fractions)


# ── Result-cache freshness (module level, mate.sdk.testing fakes) ─────────────
#
# Freshness is the log's data revision stamped into the stored series
# (mate.sdk.freshness), not file mtimes: a pod whose local cache dir is cold (S3
# mode) must serve what another pod published, and nothing computed before a data
# change may be served - to the panel or to the AI.

_MODULE_DIR = Path(__file__).resolve().parents[1]


def _stored_series(cache: Any) -> dict[str, Any]:
    (value,) = cache.data.values()  # the default (calendar / auto) view only
    return value


def test_precomputed_default_series_is_served_until_the_data_revision_moves():
    async def scenario() -> None:
        mod = load_module(_MODULE_DIR)
        ctx = await build_test_context(sample_log(), module_id="complexity_over_time")
        cache: Any = ctx.cache
        log: Any = ctx.event_log

        await mod.precompute(ctx, {})
        stored = _stored_series(cache)
        assert stored[REVISION_FIELD] == 0
        stored["tag"] = "precomputed"  # a recompute would drop the tag

        # The route's default view is the precompute's key.
        served = await mod.timeseries(ctx)
        assert served["tag"] == "precomputed"
        assert REVISION_FIELD not in served
        guidance = await mod.guidance_payload(ctx)  # reads the cache, never computes
        assert guidance is not None
        assert [p["label"] for p in guidance["slices"]] == [p["label"] for p in stored["slices"]]

        log.data_revision = 1  # reimport / committed filter / cell edit
        assert await mod.guidance_payload(ctx) is None
        assert "tag" not in await mod.timeseries(ctx)
        assert "tag" not in _stored_series(cache)
        assert _stored_series(cache)[REVISION_FIELD] == 1

    asyncio.run(scenario())


def test_unstamped_legacy_series_is_recomputed_not_served():
    async def scenario() -> None:
        mod = load_module(_MODULE_DIR)
        ctx = await build_test_context(sample_log(), module_id="complexity_over_time")
        cache: Any = ctx.cache
        await mod.precompute(ctx, {})
        legacy = {k: v for k, v in _stored_series(cache).items() if k != REVISION_FIELD}
        legacy["tag"] = "legacy"
        (key,) = cache.data
        cache.data[key] = legacy

        assert await mod.guidance_payload(ctx) is None
        assert "tag" not in await mod.timeseries(ctx)

    asyncio.run(scenario())
