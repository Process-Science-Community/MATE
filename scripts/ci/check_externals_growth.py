#!/usr/bin/env python3
"""Fail when `runtime-externals.json` drops a specifier a deployed version may still need.

    python3 scripts/ci/check_externals_growth.py                  # local
    python3 scripts/ci/check_externals_growth.py --fetch --fallback-ref HEAD^1   # CI (static lane)

A module panel bundle marks every specifier in `apps/web/lib/runtime-externals.json` as
external and resolves it at runtime from the web app (`module-runtime.ts`). The api image
builds the bundles and the web image serves the runtime; they roll out separately, so a
bundle built by api vN runs in web vM in either deploy order (docs/k8s/ha/06-images-ci.md,
mixed-version window). That is only safe while the list grows. A specifier may leave the list only once the version that
is deployed to prod already lists it in `runtime-externals.deprecated.json` (one release to
move panels off it, the next to remove it).

Baseline, the version the current tree is compared with:
  1. `source_sha` from `deploy/components/images/RELEASE` on the prod branch
     (`--prod-ref`, default `origin/deploy/prod`): what prod runs.
  2. Until prod has a release: `--fallback-ref` (default `origin/main`), via its merge base
     with HEAD when there is one. CI passes HEAD^1, the base tip a PR merges onto.
A baseline that cannot be resolved is an error (exit 2), never a pass.

Exit codes: 0 ok, 1 a removal without a prior deprecation, 2 baseline or file invalid.
Stdlib only so it runs before any dependency install.
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
from collections.abc import Sequence
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
EXTERNALS = "apps/web/lib/runtime-externals.json"
DEPRECATED = "apps/web/lib/runtime-externals.deprecated.json"
RELEASE = "deploy/components/images/RELEASE"
PROD_BRANCH = "deploy/prod"


class BaselineError(Exception):
    """The comparison base or one of the files cannot be trusted."""


def _git(repo: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(["git", *args], cwd=repo, capture_output=True, text=True, check=False)


def _commit(repo: Path, rev: str) -> str | None:
    out = _git(repo, "rev-parse", "--verify", "--quiet", f"{rev}^{{commit}}")
    return out.stdout.strip() if out.returncode == 0 else None


def _show(repo: Path, sha: str, path: str) -> str | None:
    """File content at a commit that exists; None when the file is absent there."""
    if _git(repo, "cat-file", "-e", f"{sha}:{path}").returncode != 0:
        return None
    return _git(repo, "show", f"{sha}:{path}").stdout


def _fetch_prod_branch(repo: Path, remote: str) -> None:
    probe = _git(repo, "ls-remote", "--exit-code", "--heads", remote, PROD_BRANCH)
    if probe.returncode == 2:
        return  # no prod branch yet: the fallback ref is the baseline
    if probe.returncode != 0:
        raise BaselineError(f"cannot query {remote} for {PROD_BRANCH}: {probe.stderr.strip()}")
    spec = f"+refs/heads/{PROD_BRANCH}:refs/remotes/{remote}/{PROD_BRANCH}"
    out = _git(repo, "fetch", "--no-tags", "--depth=1", remote, spec)
    if out.returncode != 0:
        raise BaselineError(f"cannot fetch {PROD_BRANCH}: {out.stderr.strip()}")


def release_source_sha(text: str) -> str:
    for line in text.splitlines():
        key, _, value = line.partition("=")
        if key.strip() == "source_sha" and value.strip():
            return value.strip()
    raise BaselineError(f"{RELEASE} has no source_sha= line")


def resolve_baseline(
    repo: Path,
    *,
    prod_ref: str = f"origin/{PROD_BRANCH}",
    fallback_ref: str = "origin/main",
    fetch: bool = False,
    remote: str = "origin",
) -> tuple[str, str]:
    """(commit sha, human description) of the version to compare against."""
    if fetch:
        _fetch_prod_branch(repo, remote)
    prod = _commit(repo, prod_ref)
    release = _show(repo, prod, RELEASE) if prod else None
    if release is not None:
        sha = release_source_sha(release)
        if _commit(repo, sha) is None and fetch:
            _git(repo, "fetch", "--no-tags", "--depth=1", remote, sha)
        resolved = _commit(repo, sha)
        if resolved is None:
            raise BaselineError(f"prod release commit {sha} is not available (fetch it)")
        return resolved, f"prod release {resolved[:12]} ({prod_ref}:{RELEASE})"

    base = _commit(repo, fallback_ref)
    if base is None:
        raise BaselineError(
            f"no prod release ({prod_ref}:{RELEASE}) and fallback ref {fallback_ref!r} "
            "does not resolve; fetch it or pass --fallback-ref"
        )
    mb = _git(repo, "merge-base", base, "HEAD")
    if mb.returncode == 0 and mb.stdout.strip():
        base = mb.stdout.strip()
    return base, f"{fallback_ref} {base[:12]} (no prod release yet)"


def _externals(text: str, where: str) -> list[str]:
    try:
        data = json.loads(text)
    except json.JSONDecodeError as exc:
        raise BaselineError(f"{where}: invalid JSON: {exc}") from exc
    if not isinstance(data, list) or not all(isinstance(s, str) for s in data):
        raise BaselineError(f"{where}: expected a JSON list of strings")
    return data


def _deprecated(text: str, where: str) -> dict[str, str]:
    try:
        data = json.loads(text)
    except json.JSONDecodeError as exc:
        raise BaselineError(f"{where}: invalid JSON: {exc}") from exc
    if not isinstance(data, dict) or not all(
        isinstance(k, str) and isinstance(v, str) and v.strip() for k, v in data.items()
    ):
        raise BaselineError(f'{where}: expected {{"<specifier>": "<reason>"}}, reasons non-empty')
    return data


def check(repo: Path, baseline: str) -> list[str]:
    """Removals in the working tree that the baseline had not deprecated."""
    current = _externals((repo / EXTERNALS).read_text(encoding="utf-8"), EXTERNALS)
    dep_path = repo / DEPRECATED
    if not dep_path.is_file():
        raise BaselineError(f"{DEPRECATED} is missing (use {{}} when nothing is deprecated)")
    _deprecated(dep_path.read_text(encoding="utf-8"), DEPRECATED)  # validate the current one

    base_text = _show(repo, baseline, EXTERNALS)
    if base_text is None:
        return []  # the baseline predates the externals list: nothing deployed relies on it
    before = _externals(base_text, f"{baseline[:12]}:{EXTERNALS}")
    dep_text = _show(repo, baseline, DEPRECATED)
    allowed = _deprecated(dep_text, f"{baseline[:12]}:{DEPRECATED}") if dep_text else {}

    now = set(current)
    return [
        f"{spec!r} was removed but is not in {DEPRECATED} at the baseline"
        for spec in before
        if spec not in now and spec not in allowed
    ]


def main(argv: Sequence[str] | None = None) -> int:
    ap = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    ap.add_argument("--prod-ref", default=f"origin/{PROD_BRANCH}")
    ap.add_argument("--fallback-ref", default="origin/main")
    ap.add_argument("--fetch", action="store_true", help="fetch the prod branch/release (CI)")
    ap.add_argument("--repo", type=Path, default=REPO)
    args = ap.parse_args(argv)

    try:
        sha, desc = resolve_baseline(
            args.repo, prod_ref=args.prod_ref, fallback_ref=args.fallback_ref, fetch=args.fetch
        )
        errors = check(args.repo, sha)
    except BaselineError as exc:
        print(f"check_externals_growth: {exc}", file=sys.stderr)
        return 2
    if errors:
        print(f"runtime-externals.json may only grow (baseline: {desc}):", file=sys.stderr)
        for e in errors:
            print(f"  - {e}", file=sys.stderr)
        print(
            f"  Deprecate first: add the specifier to {DEPRECATED} with a reason, ship that to "
            "prod, then remove it. A web pod still serves panels built for the old list.",
            file=sys.stderr,
        )
        return 1
    print(f"runtime-externals: no removals vs {desc}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
