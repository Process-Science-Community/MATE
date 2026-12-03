#!/usr/bin/env python3
"""Run CI lanes locally - the same commands the GitHub workflow runs.

    make check-changed            # lanes the planner selects for HEAD vs origin/main (+ uncommitted)
    make ci                       # every lane (the full suite)
    python3 scripts/ci/run_lanes.py --lanes static,api

Prints the plan, runs each lane, and reports per-lane wall time so feedback-time
regressions are visible locally too. Exit code is non-zero if any lane failed.
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from plan import (
    IMAGE_INPUTS,
    LANES,
    REPO,
    Plan,
    changed_files,
    module_ids_with_tests,
    plan_for,
    summary_markdown,
)


def lane_commands(
    lane: str,
    modules: list[str],
    api_targets: list[str],
    base: str = "origin/main",
    images: list[str] | None = None,
) -> list[list[str]]:
    if lane == "static":
        # Same two steps as the workflow's static job. The externals check compares with
        # prod's release, else with `base` (CI: HEAD^1 plus --fetch).
        return [
            ["make", "ci-static"],
            ["python3", "scripts/ci/check_externals_growth.py", "--fallback-ref", base],
        ]
    if lane == "api" and api_targets:
        return [["make", "ci-api", f"API_TESTS={' '.join(api_targets)}"]]
    if lane == "modules":
        return [["make", "ci-modules", f"MODULES_TO_TEST={' '.join(modules)}"]] if modules else []
    if lane == "pg":
        # The API's pg + pg_parity tests, then the web session stores' `*.pg.test.ts`
        # against the same server (each test file creates and drops its own database).
        return [
            ["make", "ci-pg"],
            [
                "bash",
                "-c",
                "url=$(bash scripts/ci/pg_up.sh) && cd apps/web && "
                'MATE_TEST_PG_URL="${MATE_TEST_PG_URL:-$url}" pnpm test:pg',
            ],
        ]
    if lane == "image":
        # Build each selected image from this checkout, then run it read-only as the
        # cluster does (scripts/ci/image_smoke.py, docs/k8s/ha/06-images-ci.md §3.7).
        return [
            ["python3", "scripts/ci/image_smoke.py", "--build", "--kind", kind]
            for kind in images or []
        ]
    return [["make", f"ci-{lane}"]]


def pg_unavailable_locally() -> bool:
    """No docker and no MATE_TEST_PG_URL on a developer machine.

    Then the pg lane is reported as NOT RUN instead of failing every local run; its
    `pg` tests are deselected by the api lane with a printed count. Never in CI: there
    `make ci-pg` runs and fails (exit 2) when it cannot get a server.
    """
    if os.environ.get("CI"):
        return False
    check = subprocess.run(
        ["bash", "scripts/ci/pg_up.sh", "--check"], cwd=REPO, capture_output=True, check=False
    )
    return check.returncode == 2


def docker_unavailable_locally() -> bool:
    """No docker daemon on a developer machine: the image lane is NOT RUN, like pg."""
    if os.environ.get("CI"):
        return False
    try:
        probe = subprocess.run(["docker", "info"], capture_output=True, check=False)
    except OSError:
        return True
    return probe.returncode != 0


def working_tree_changes() -> list[str]:
    out = subprocess.run(
        ["git", "status", "--porcelain", "--untracked-files=all"],
        capture_output=True,
        text=True,
        check=True,
        cwd=REPO,
    ).stdout
    files: list[str] = []
    for line in out.splitlines():
        path = line[3:]
        files.extend(p.strip('"') for p in path.split(" -> "))
    return files


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--base", default=os.environ.get("BASE", "origin/main"))
    ap.add_argument("--full", action="store_true")
    ap.add_argument("--lanes", help="comma-separated lanes to run (skips planning)")
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()

    mods = module_ids_with_tests()
    if args.full:
        plan = Plan()
        plan.make_full("forced-full", mods)
    elif args.lanes:
        plan = Plan()
        for lane in args.lanes.split(","):
            plan.add(lane, "explicit")
        if "modules" in plan.lanes:
            for m in mods:
                plan.add_module(m, "explicit")
        if "image" in plan.lanes:
            for kind in IMAGE_INPUTS:
                plan.add_image(kind, "explicit")
    else:
        try:
            files = sorted(set(changed_files(args.base, "HEAD")) | set(working_tree_changes()))
        except (RuntimeError, subprocess.CalledProcessError) as exc:
            print(f"plan: {exc}; running the full suite", file=sys.stderr)
            plan = Plan()
            plan.make_full("diff-unavailable", mods)
        else:
            plan = plan_for(files, mods)

    print(summary_markdown(plan))
    if args.dry_run:
        print(json.dumps(plan.to_json(), indent=2))
        return 0

    results: list[tuple[str, int | None, float]] = []
    for lane in LANES:
        if lane not in plan.lanes:
            continue
        if lane == "pg" and pg_unavailable_locally():
            print("\n=== pg: NOT RUN here (needs docker or MATE_TEST_PG_URL); CI runs `make ci-pg`")
            results.append((lane, None, 0.0))
            continue
        if lane == "image" and docker_unavailable_locally():
            print("\n=== image: NOT RUN here (needs a docker daemon)")
            results.append((lane, None, 0.0))
            continue
        cmds = lane_commands(
            lane, sorted(plan.modules), plan.api_targets, args.base, sorted(plan.images)
        )
        for cmd in cmds:
            print(f"\n=== {lane}: {' '.join(cmd)}", flush=True)
            start = time.monotonic()
            rc = subprocess.call(cmd, cwd=REPO)
            results.append((lane, rc, time.monotonic() - start))

    print("\n=== summary")
    for lane, rc, secs in results:
        status = "NOT RUN" if rc is None else "ok" if rc == 0 else "FAIL"
        print(f"  {lane:<8} {status:<7} {secs:7.1f}s")
    if not results:
        print("  nothing to run for this change (docs/prose only)")
    failed = any(rc for _, rc, _ in results)
    not_run = [lane for lane, rc, _ in results if rc is None]
    if not_run:
        # Deliberate local-only relaxation (00-overview §7.1: local runs deselect the pg
        # lane); CI sets CI=true and always runs it. A "full" run that skipped a lane is
        # not the whole suite, so `make ci` fails instead of looking green.
        print(f"\nWARNING: not run here: {', '.join(not_run)}. This is not a full green;")
        print("  start docker (or set MATE_TEST_PG_URL for pg) and run it again.")
        if args.full:
            return 1
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
