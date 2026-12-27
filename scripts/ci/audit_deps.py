#!/usr/bin/env python3
"""Known vulnerabilities in the locked Python packages (`uv.lock`), from https://osv.dev.

    python scripts/ci/audit_deps.py --base origin/main  # only if uv.lock differs from the base
    python scripts/ci/audit_deps.py --always            # the weekly run

Fails for a finding rated high or critical that a newer version fixes. Everything else is
printed. A change that leaves `uv.lock` alone is never judged: an advisory published overnight
must not block it. The weekly run on main reports that one.

If osv.dev cannot be reached the audit fails and says so: a check that did not run is no pass.
Only package names and versions leave the machine, and all of them are public.
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
import time
import tomllib
import urllib.error
import urllib.request
from collections.abc import Callable, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from packaging.version import Version

REPO = Path(__file__).resolve().parents[2]
LOCK = "uv.lock"
OSV = "https://api.osv.dev/v1"
BLOCKING = ("CRITICAL", "HIGH")
Fetch = Callable[[str, dict[str, Any] | None], dict[str, Any]]


@dataclass(frozen=True)
class Finding:
    package: str
    version: str
    ids: tuple[str, ...]
    severity: str
    fixed_in: str | None

    @property
    def blocks(self) -> bool:
        return self.severity in BLOCKING and self.fixed_in is not None

    def __str__(self) -> str:
        fix = f"fixed in {self.fixed_in}" if self.fixed_in else "no fix yet"
        return (
            f"{self.package} {self.version}: {self.severity.lower()}, {fix} ({', '.join(self.ids)})"
        )


def locked_packages(lock: str) -> list[tuple[str, str]]:
    """Every package the lock takes from an index, so not our own workspace members."""
    return sorted(
        (p["name"], p["version"])
        for p in tomllib.loads(lock)["package"]
        if "registry" in p["source"]
    )


def fetch(url: str, body: dict[str, Any] | None) -> dict[str, Any]:
    """One request to osv.dev. Three tries: a dropped connection is not a finding."""
    data = None if body is None else json.dumps(body).encode()
    request = urllib.request.Request(url, data, {"Content-Type": "application/json"})
    for pause in (1, 4, None):
        try:
            with urllib.request.urlopen(request, timeout=20) as reply:
                return json.load(reply)
        except (urllib.error.URLError, TimeoutError, ConnectionError):
            if pause is None:
                raise
            time.sleep(pause)
    raise AssertionError("unreachable")


def _fix(advisory: dict[str, Any], package: str, version: str) -> str | None:
    """The first release after *version* that this advisory calls fixed."""
    fixes = [
        event["fixed"]
        for affected in advisory.get("affected", ())
        if affected["package"]["name"].lower() == package
        and affected["package"]["ecosystem"] == "PyPI"
        for span in affected.get("ranges", ())
        if span["type"] == "ECOSYSTEM"
        for event in span["events"]
        if "fixed" in event
    ]
    return min((f for f in fixes if Version(f) > Version(version)), key=Version, default=None)


def audit(packages: Sequence[tuple[str, str]], get: Fetch = fetch) -> list[Finding]:
    queries = [
        {"package": {"name": name, "ecosystem": "PyPI"}, "version": version}
        for name, version in packages
    ]
    results = get(f"{OSV}/querybatch", {"queries": queries})["results"]
    hits = {
        package: [v["id"] for v in result.get("vulns", ())]
        for package, result in zip(packages, results, strict=True)
    }
    ids = sorted({i for found in hits.values() for i in found})
    with ThreadPoolExecutor(8) as pool:
        details = dict(
            zip(ids, pool.map(lambda i: get(f"{OSV}/vulns/{i}", None), ids), strict=True)
        )
    findings: list[Finding] = []
    for (name, version), found in hits.items():
        # GitHub and PyPI both publish most advisories; one of the two carries the rating.
        groups: list[set[str]] = []
        for i in found:
            names = {i, *details[i].get("aliases", ())}
            same = [g for g in groups if g & names]
            groups = [g for g in groups if not g & names] + [names.union(*same)]
        for group in groups:
            records = [details[i] for i in found if i in group]
            ratings = {str(r.get("database_specific", {}).get("severity", "")) for r in records}
            severity = next(
                (s for s in ("CRITICAL", "HIGH", "MODERATE", "LOW") if s in ratings), "UNRATED"
            )
            fixes = [f for r in records if (f := _fix(r, name, version))]
            findings.append(
                Finding(
                    name,
                    version,
                    tuple(sorted(i for i in found if i in group)),
                    severity,
                    min(fixes, key=Version, default=None),
                )
            )
    return findings


def lock_changed(base: str) -> bool:
    """Whether uv.lock differs from *base*, uncommitted edits included. Unknown base = yes."""
    diff = subprocess.run(["git", "diff", "--quiet", base, "--", LOCK], cwd=REPO, check=False)
    return diff.returncode != 0


def main(argv: Sequence[str] | None = None, get: Fetch = fetch) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base", default="origin/main")
    parser.add_argument("--always", action="store_true", help="audit an unchanged lock too")
    args = parser.parse_args(argv)
    if not args.always and not lock_changed(args.base):
        print(f"audit: {LOCK} is unchanged; the weekly run on main checks it.")
        return 0
    packages = locked_packages((REPO / LOCK).read_text())
    try:
        findings = audit(packages, get)
    except (urllib.error.URLError, TimeoutError, ConnectionError) as exc:
        print(f"::error::The dependency audit did not run: osv.dev is not reachable ({exc}).")
        return 2
    for finding in sorted(findings, key=lambda f: not f.blocks):
        print(f"{'::error::' if finding.blocks else ''}{finding}")
    blocking = sum(f.blocks for f in findings)
    print(
        f"audit: {len(packages)} packages, {len(findings)} known vulnerabilities, "
        f"{blocking} of them high or critical with a fix."
    )
    if blocking:
        print("Update them: uv lock --upgrade-package <name>")
    return 1 if blocking else 0


if __name__ == "__main__":
    sys.exit(main())
