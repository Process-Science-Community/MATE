#!/usr/bin/env python3
"""Fails when a web package has a known critical or high advisory that has a fix.

    python3 scripts/ci/web_audit.py

Runs `pnpm audit --prod` (what ships, from the lockfile, a few seconds) and judges the result:
  * critical/high with a patched version: fail, unless it was published in the last
    GRACE_DAYS days. A brand-new advisory is a warning first, so it cannot turn an
    unrelated pull request red on the day it appears;
  * no fix available, or below high: listed, never a failure.
The advisories come from the npm registry. If it does not answer, nothing was judged: the
check says so as a warning and passes, because an outage is no property of the change. The
weekly full run on main asks again.

To accept an advisory for good, list it with the reason under `auditConfig.ignoreGhsas` in
pnpm-workspace.yaml.
"""

from __future__ import annotations

import json
import subprocess
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

REPO = Path(__file__).resolve().parents[2]
GRACE_DAYS = 7
BLOCKING = {"critical", "high"}
# How npm writes "no version fixes this".
NO_FIX = {"", "<0.0.0"}


def judge(report: dict[str, Any], now: datetime) -> tuple[list[str], list[str]] | None:
    """(failures, warnings) of a `pnpm audit --json` report, ``None`` if it is not one."""
    advisories = report.get("advisories")
    if not isinstance(advisories, dict):
        return None
    failures: list[str] = []
    warnings: list[str] = []
    for adv in advisories.values():
        if adv["severity"] not in BLOCKING:
            continue
        fixed = (adv.get("patched_versions") or "").strip()
        versions = ", ".join(sorted({f["version"] for f in adv["findings"]}))
        line = f"{adv['severity']}: {adv['module_name']} {versions}: {adv['title']} ({adv['url']})"
        if fixed in NO_FIX:
            warnings.append(f"{line}, no fix released")
            continue
        line += f", fixed in {fixed}"
        published = datetime.fromisoformat(adv["created"])
        if now - published < timedelta(days=GRACE_DAYS):
            warnings.append(
                f"{line}, published {published:%Y-%m-%d}, blocks after {GRACE_DAYS} days"
            )
        else:
            failures.append(line)
    return sorted(failures), sorted(warnings)


def main() -> int:
    try:
        # Exit code 1 means "found something", so only the output counts.
        run = subprocess.run(
            ["pnpm", "audit", "--prod", "--json"],
            cwd=REPO,
            capture_output=True,
            text=True,
            timeout=120,
        )
        verdict = judge(json.loads(run.stdout), datetime.now(UTC))
        reason = run.stdout[:300]
    except (subprocess.TimeoutExpired, json.JSONDecodeError) as exc:
        verdict, reason = None, str(exc)
    if verdict is None:
        print(f"::warning title=web audit::npm gave no audit report, nothing was checked: {reason}")
        return 0
    failures, warnings = verdict
    for line in warnings:
        print(f"::warning title=web audit::{line}")
    for line in failures:
        print(f"::error title=web audit::{line}")
    print(f"web audit: {len(failures)} blocking, {len(warnings)} to watch")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
