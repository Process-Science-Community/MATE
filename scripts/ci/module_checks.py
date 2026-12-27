#!/usr/bin/env python3
"""Checks every module change must pass before it can be merged.

    uv run python scripts/ci/module_checks.py --base origin/main

For each module the diff touches (merge-base of BASE and HEAD vs. the working tree):
  * a change to shipped files needs a new version, at least as high as the change to
    the public contract demands (mate.sdk.versioning);
  * the new version has an entry in the module's CHANGELOG.md.
For every module: no blocking finding in the security scan (mate.sdk.scan).
Files that several modules carry as copies are still identical (VENDORED).
And modules/CATALOG.md and the module counts on the landing page are up to date
(`make catalog`; `--write-counts` writes the counts).

Tests, docs and dotfiles do not ship behaviour, so changing only them needs no version.
"""

from __future__ import annotations

import argparse
import os
import re
import subprocess
import sys
import tempfile
from collections.abc import Sequence
from pathlib import Path

from mate.sdk.cli import catalog_markdown
from mate.sdk.errors import ModuleManifestError
from mate.sdk.manifest import Manifest
from mate.sdk.scan import scan_module, versioned_files
from mate.sdk.versioning import (
    ContractDiff,
    changelog_has,
    diff_contract,
    minimum_version,
    parse_version,
    routes_in,
)

REPO = Path(__file__).resolve().parents[2]
LANDING = "landing/index.html"

# Blocking findings that predate the scan: (module, rule). Never add a new one; remove an
# entry once the module is fixed.
KNOWN_FINDINGS = {
    # Reads cv4cdd's cache through mate.api instead of a capability.
    ("concept_drift_explainer", "platform-internals"),
}

# Modules cannot import each other, so these files exist as copies: the first path is the
# source, the others must equal it byte for byte. To let a copy go its own way, remove it
# here and say in its docstring how it differs.
VENDORED = (
    ("complexity/complexity_core.py", "complexity_over_time/complexity_core.py"),
    ("complexity_v2/metrics_core.py", "complexity_v2_over_time/metrics_core.py"),
    (
        "complexity/panel/info-hint.tsx",
        "complexity_over_time/panel/info-hint.tsx",
        "complexity_v2/panel/info-hint.tsx",
        "complexity_v2_over_time/panel/info-hint.tsx",
    ),
)


def git(*args: str, cwd: Path) -> str:
    return subprocess.run(
        ["git", *args], cwd=cwd, capture_output=True, text=True, check=True
    ).stdout


def ships(path: str) -> bool:
    """Whether a module file (relative to the module) reaches users."""
    parts = path.split("/")
    return not (parts[0] == "tests" or path.endswith(".md") or parts[-1].startswith("."))


def changed_modules(repo: Path, base: str) -> dict[str, list[str]]:
    """module folder -> its changed files, relative to the module."""
    listed = git("diff", "--name-only", "--no-renames", "-z", base, "--", "modules", cwd=repo)
    listed += git("ls-files", "-z", "--others", "--exclude-standard", "modules", cwd=repo)
    out: dict[str, list[str]] = {}
    for path in filter(None, listed.split("\0")):
        parts = path.split("/", 2)
        if len(parts) == 3:
            out.setdefault(parts[1], []).append(parts[2])
    return out


def base_module(repo: Path, base: str, mod: str) -> tuple[str, Manifest | None, set[str]] | None:
    """The module's version, manifest and routes at *base*, or ``None`` if it did not exist.
    The manifest is ``None`` when today's SDK no longer accepts it: a change may drop a
    manifest field and migrate the modules in one go."""
    names = git("ls-tree", "-r", "--name-only", base, "--", f"modules/{mod}", cwd=repo).split("\n")
    if f"modules/{mod}/manifest.yaml" not in names:
        return None
    with tempfile.TemporaryDirectory() as tmp:
        manifest = Path(tmp) / "manifest.yaml"
        text = git("show", f"{base}:modules/{mod}/manifest.yaml", cwd=repo)
        manifest.write_text(text)
        try:
            loaded = Manifest.load_yaml(manifest)
            version = loaded.version
        except ModuleManifestError:
            loaded = None
            found = re.search(r"^version:\s*[\"']?([^\s\"'#]+)", text, re.M)
            version = found[1] if found else ""
    prefix = f"modules/{mod}/"
    sources = [
        git("show", f"{base}:{n}", cwd=repo)
        for n in names
        if n.endswith(".py") and ships(n.removeprefix(prefix))
    ]
    return version, loaded, routes_in(sources)


def check_versions(repo: Path, base_ref: str) -> list[str]:
    base = git("merge-base", base_ref, "HEAD", cwd=repo).strip()
    problems: list[str] = []
    for mod, files in sorted(changed_modules(repo, base).items()):
        folder = repo / "modules" / mod
        if not (folder / "manifest.yaml").is_file() or not any(ships(f) for f in files):
            continue  # removed, or only tests/docs changed
        manifest = Manifest.load_yaml(folder / "manifest.yaml")
        try:
            version = parse_version(manifest.version)
        except ValueError as exc:
            problems.append(f"{mod}: {exc}")
            continue
        old = base_module(repo, base, mod)
        if old is not None:
            tracked = versioned_files(folder) or set()
            sources = [
                p.read_text(encoding="utf-8")
                for p in sorted(tracked)
                if p.suffix == ".py" and p.is_file() and ships(p.relative_to(folder).as_posix())
            ]
            old_version, old_manifest, old_routes = old
            if old_manifest is None:
                # Nothing to compare, so assume the worst instead of letting a break through.
                diff = ContractDiff(["the old manifest is no longer valid, cannot compare"], [])
            else:
                diff = diff_contract(old_manifest, manifest, old_routes, routes_in(sources))
            try:
                least = minimum_version(parse_version(old_version), diff.level)
            except ValueError:
                least = version  # the old version was no SemVer, any valid one is a start
            if version < least:
                why = "; ".join([*diff.breaking, *diff.added][:6]) or f"changed {files[0]}"
                problems.append(
                    f"{mod}: version {version} must be at least {least} "
                    f"({diff.level} change: {why})"
                )
                continue
        log = folder / "CHANGELOG.md"
        if not log.is_file() or not changelog_has(log.read_text("utf-8"), str(version)):
            problems.append(f"{mod}: CHANGELOG.md has no `## {version}` entry")
    return problems


def check_scan(repo: Path) -> tuple[list[str], list[str]]:
    """(blocking problems, a report of everything a reviewer should look at)."""
    problems: list[str] = []
    report: list[str] = []
    for manifest in sorted((repo / "modules").glob("*/manifest.yaml")):
        folder = manifest.parent
        for finding in scan_module(folder, versioned_files(folder)):
            line = f"{folder.name}: {finding}"
            if finding.severity == "block" and (folder.name, finding.rule) in KNOWN_FINDINGS:
                report.append(line.replace(": BLOCK ", ": KNOWN ", 1))
            elif finding.severity == "block":
                problems.append(line)
            else:
                report.append(line)
    return problems, report


def check_vendored(repo: Path, groups: Sequence[Sequence[str]] = VENDORED) -> list[str]:
    problems: list[str] = []
    for source, *copies in groups:
        original = repo / "modules" / source
        if not original.is_file():
            problems.append(f"modules/{source} is missing, but VENDORED names it as a source")
            continue
        for copy in copies:
            path = repo / "modules" / copy
            if not path.is_file():
                problems.append(f"modules/{copy} is missing, but VENDORED names it as a copy")
            elif path.read_bytes() != original.read_bytes():
                problems.append(
                    f"modules/{copy} differs from its source modules/{source}; "
                    "make the same change in both"
                )
    return problems


def check_catalog(repo: Path) -> list[str]:
    path = repo / "modules" / "CATALOG.md"
    current = path.read_text("utf-8") if path.is_file() else ""
    if current == catalog_markdown([str(repo / "modules")]):
        return []
    return ["modules/CATALOG.md is out of date; run `make catalog`"]


def with_module_counts(html: str, repo: Path) -> str:
    """The landing page with its `data-count` numbers taken from the manifests."""
    manifests = [Manifest.load_yaml(p) for p in sorted((repo / "modules").glob("*/manifest.yaml"))]
    counts = {"modules": len(manifests), "sourced": sum(bool(m.source) for m in manifests)}
    for name, count in counts.items():
        html, found = re.subn(rf'(data-count="{name}">)\d+(<)', rf"\g<1>{count}\g<2>", html)
        if found != 1:
            raise ValueError(
                f'landing/index.html: expected data-count="{name}" once, found {found}'
            )
    return html


def check_counts(repo: Path) -> list[str]:
    html = (repo / LANDING).read_text("utf-8")
    try:
        current = with_module_counts(html, repo)
    except ValueError as exc:
        return [str(exc)]
    return [] if current == html else [f"{LANDING} shows an old module count; run `make catalog`"]


def main(argv: Sequence[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--base", default="origin/main")
    ap.add_argument("--write-counts", action="store_true", help="only update the landing page")
    args = ap.parse_args(argv)
    if args.write_counts:
        page = REPO / LANDING
        page.write_text(with_module_counts(page.read_text("utf-8"), REPO), "utf-8")
        return 0

    try:
        problems = check_versions(REPO, args.base)
    except subprocess.CalledProcessError as exc:
        # Without a base the version rule cannot be checked: fail, never skip.
        print(f"error: cannot compare with {args.base!r}: {exc.stderr.strip()}", file=sys.stderr)
        return 1
    blocked, report = check_scan(REPO)
    problems += blocked + check_vendored(REPO) + check_catalog(REPO)
    problems += check_counts(REPO)

    changed = changed_modules(REPO, git("merge-base", args.base, "HEAD", cwd=REPO).strip())
    review = [line for line in report if line.split(":")[0] in changed]
    if review:
        print("For the reviewer (not blocking), modules this change touches:")
        print("\n".join(f"  {line}" for line in review))
    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary and review:
        with open(summary, "a", encoding="utf-8") as fh:
            fh.write("### Module scan: look at these\n\n```\n" + "\n".join(review) + "\n```\n")
    for problem in problems:
        print(f"FAIL {problem}")
        if os.environ.get("GITHUB_ACTIONS"):
            print(f"::error title=Module check::{problem}")
    print(f"module checks: {len(problems)} problem(s), {len(changed)} changed module folder(s)")
    return 1 if problems else 0


if __name__ == "__main__":
    raise SystemExit(main())
