#!/usr/bin/env python3
"""Run CI lanes locally - the same commands the GitHub workflow runs.

    make check-changed            # lanes the planner selects for HEAD vs origin/main (+ uncommitted)
    make check-changed VERBOSE=1  # the same, with the full output of every lane
    make ci                       # every lane (the full suite)
    python3 scripts/ci/run_lanes.py --lanes static,api
    python3 scripts/ci/run_lanes.py --dry-run [--json]

One line per lane while it runs. The output of a lane goes to .ci-logs/<lane>.log; after a
failure the summary starts with what failed (test ids, files), then names the log.
Exit code is non-zero if any lane failed.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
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

LOGS = REPO / ".ci-logs"

# Lines that name a failure, per tool the lanes run. The first group is what to show.
_FAILURES = (
    re.compile(r"^((?:FAILED|ERROR) \S+\.py\S*.*)"),  # pytest summary
    re.compile(r"^(FAIL .+|  - .+)"),  # module_checks, mate-module validate
    re.compile(r"^::error (?:file=|title=)?(.+)"),  # pyright ratchet, module suites
    re.compile(r"^(\S+\(\d+,\d+\): error TS\d+.*)"),  # tsc
    re.compile(r"^(Would reformat: .+)"),  # ruff format
    re.compile(r"^([A-Z]{1,4}\d{3,4} .+)"),  # ruff check: the rule, then the place
    re.compile(r"^\s+--> (\S+:\d+:\d+)$"),
    re.compile(r"^(\S+ > \S+.* FAILED)$"),  # gradle tests
)
MAX_FAILURES = 20


def docker_runs() -> bool:
    docker = shutil.which("docker")
    if not docker:
        return False
    try:
        # A hanging Docker Desktop accepts the connection and never answers.
        return subprocess.run([docker, "info"], capture_output=True, timeout=20).returncode == 0
    except subprocess.TimeoutExpired:
        return False


def lane_commands(
    lane: str, modules: list[str], api_targets: list[str], images: list[str]
) -> list[list[str]]:
    if lane == "api" and api_targets:
        return [["make", "ci-api", f"API_TESTS={' '.join(api_targets)}"]]
    if lane == "modules":
        return [["make", "ci-modules", f"MODULES_TO_TEST={' '.join(modules)}"]] if modules else []
    if lane == "api":
        # In CI its own job, next to this one.
        if docker_runs():
            return [["make", "ci-api"], ["make", "ci-postgres"]]
        print(
            "no running Docker here: the API suite on PostgreSQL (make ci-postgres) runs only in CI"
        )
    if lane == "ops":
        if docker_runs() and shutil.which("restic"):
            return [["make", "ci-ops"], ["make", "ci-ops-docker"]]
        print(
            "no running Docker or no restic here: the proxy test and the restore drill "
            "(make ci-ops-docker) run only in CI"
        )
    if lane == "images":
        if docker_runs():
            return [["make", "ci-images", f"IMAGES={' '.join(images)}"]]
        print(f"no running Docker here: the images ({', '.join(images)}) are built only in CI")
        return []
    return [["make", f"ci-{lane}"]]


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


def failures_in(log: str) -> list[str]:
    """What failed, in the words of the tool that said it. Never empty: without a known
    line it is the end of the log."""
    lines = [re.sub(r"\x1b\[[0-9;]*m", "", line).rstrip() for line in log.splitlines()]
    found = [m[1] for line in lines for p in _FAILURES if (m := p.match(line))]
    found = list(dict.fromkeys(found))
    if not found:
        return [line for line in lines if line][-15:]
    more = len(found) - MAX_FAILURES
    return [f[:300] for f in found[:MAX_FAILURES]] + ([f"+{more} more"] if more > 0 else [])


def run(cmd: list[str], log: Path, verbose: bool) -> int:
    with log.open("w", encoding="utf-8") as out:
        proc = subprocess.Popen(
            cmd,
            cwd=REPO,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            errors="replace",
        )
        assert proc.stdout is not None
        for line in proc.stdout:
            out.write(line)
            if verbose:
                print(line, end="", flush=True)
        return proc.wait()


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--base", default=os.environ.get("BASE", "origin/main"))
    ap.add_argument("--full", action="store_true")
    ap.add_argument("--lanes", help="comma-separated lanes to run (skips planning)")
    ap.add_argument("--dry-run", action="store_true", help="print the plan, run nothing")
    ap.add_argument("--json", action="store_true", help="with --dry-run: every reason, as JSON")
    ap.add_argument("-v", "--verbose", action="store_true", help="print the output of the lanes")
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
        if "images" in plan.lanes:
            plan.images.update(IMAGE_INPUTS)
    else:
        try:
            files = sorted(set(changed_files(args.base, "HEAD")) | set(working_tree_changes()))
        except (RuntimeError, subprocess.CalledProcessError) as exc:
            print(f"plan: {exc}; running the full suite", file=sys.stderr)
            plan = Plan()
            plan.make_full("diff-unavailable", mods)
        else:
            plan = plan_for(files, mods)

    if args.dry_run and args.json:
        print(json.dumps(plan.to_json(), indent=2))
        return 0
    if args.dry_run:
        print(summary_markdown(plan))
        return 0

    selected = [lane for lane in LANES if lane in plan.lanes]
    if not selected:
        print(f"nothing to run for these {len(plan.files)} changed files (docs/prose only)")
        return 0
    print(f"lanes: {', '.join(selected)} ({'full suite' if plan.full else 'selected'};", end=" ")
    print("reasons: make ci-plan)", flush=True)

    LOGS.mkdir(exist_ok=True)
    failed: list[tuple[str, Path]] = []
    for lane in selected:
        for cmd in lane_commands(lane, sorted(plan.modules), plan.api_targets, sorted(plan.images)):
            name = cmd[1].removeprefix("ci-")
            log = LOGS / f"{name}.log"
            print(f"  {name:<9}", end="\n" if args.verbose else " ", flush=True)
            start = time.monotonic()
            rc = run(cmd, log, args.verbose)
            print(f"{'ok  ' if rc == 0 else 'FAIL'} {time.monotonic() - start:6.1f}s", flush=True)
            if rc:
                failed.append((name, log))

    for name, log in failed:
        print(f"\nFAILED {name}  (make ci-{name}, full output: {log.relative_to(REPO)})")
        for line in failures_in(log.read_text("utf-8")):
            print(f"  {line}")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
