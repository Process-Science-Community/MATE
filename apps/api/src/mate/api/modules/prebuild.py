"""Build (and verify) every bundled module's artefacts the way the api image does.

``python -m mate.api.modules.prebuild`` runs at image build time (spec
``docs/k8s/ha/06-images-ci.md`` §3.2):

1. Discovers the bundled modules under ``--modules-dir`` with the loader's own
   ``discover()`` + ``keep_only()`` (``MODULES_ONLY`` honoured). Uploads and
   entry-point modules are never included.
2. In topological order, materialises each one through ``runtime_for(m)`` with
   ``force=True`` and prebuilt mode off, so the normal installer path runs.
3. Imports each Python module's entry point in a fresh process, as the API
   would (in_process: platform interpreter + the venv finder; subprocess: the
   module venv's interpreter + the worker's import code), so an ``ImportError``
   fails the build rather than a pod.
4. Prints a table and exits 1 if any module failed (unless ``--allow-fail``).
5. Writes ``.prebuilt-index.json`` atomically, only on success.

``--deps-only`` is image layer 2: venvs and dependencies only (no project, no
hash, no import, no index). ``--verify [--import]`` runs the runtime checks in
prebuilt mode against the index and writes nothing.

Exit codes: 0 every module ok; 1 a module failed (or the index is unusable);
2 bad command-line usage (argparse).
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import json
import os
import subprocess
import sys
import tempfile
import time
import traceback
from collections.abc import Generator
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal, cast

import structlog

from mate.api.config import get_settings
from mate.api.modules import subprocess_worker
from mate.api.modules.discovery import DiscoveredModule, discover, keep_only, topo_sort
from mate.api.modules.installer import (
    ModuleInstallError,
    ModulePrebuiltMismatch,
    install_module_deps_only,
    verify_prebuilt,
)
from mate.api.modules.loader import PREBUILT_INDEX_NAME, read_prebuilt_index
from mate.api.modules.runtimes import runtime_for
from mate.sdk.errors import ModuleManifestError
from mate.sdk.manifest import Manifest

log = structlog.get_logger(__name__)

# Long enough for the heaviest import (TensorFlow) on a cold build machine.
_IMPORT_TIMEOUT_S = 600.0

# Run by the module venv's own interpreter (subprocess isolation): import the
# module exactly as `subprocess_worker.py` does, by loading that file by path so
# the `mate.api` package chain is never imported under the module's Python.
_SUBPROCESS_IMPORT = """
import importlib.util, sys
from pathlib import Path
worker, folder = sys.argv[1], sys.argv[2]
sys.path.insert(0, folder)
spec = importlib.util.spec_from_file_location("_mate_prebuild_worker", worker)
mod = importlib.util.module_from_spec(spec)
spec.loader.exec_module(mod)
mod._find_module_class(mod._import_module(Path(folder)))
"""


@dataclass(frozen=True)
class PrebuildResult:
    module_id: str
    runtime: Literal["python", "jvm"]
    isolation: Literal["in_process", "subprocess"] | None
    venv: bool
    installed_hash: str | None
    ok: bool
    error: str | None
    seconds: float


class PrebuildError(RuntimeError):
    """The run as a whole cannot proceed (e.g. no usable index to verify)."""


@contextlib.contextmanager
def _installer_mode(modules_dir: Path, *, prebuilt: bool) -> Generator[None]:
    """Point the settings at *modules_dir* with prebuilt mode on or off for the
    duration: the build must take the normal installer path whatever the
    caller's environment says, and verify must take the read-only one."""
    keys = ("MODULES_DIR", "MODULES_PREBUILT")
    saved = {k: os.environ.get(k) for k in keys}
    os.environ["MODULES_DIR"] = str(modules_dir)
    os.environ["MODULES_PREBUILT"] = "true" if prebuilt else "false"
    get_settings.cache_clear()
    try:
        yield
    finally:
        for k, v in saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        get_settings.cache_clear()


def _discover_bundled(
    modules_dir: Path, only: set[str] | None
) -> tuple[list[DiscoveredModule], list[PrebuildResult]]:
    """The modules a boot from *modules_dir* would load, in load order, plus a
    failed result for every bundled folder a boot would silently skip (invalid
    manifest, duplicate id, unsatisfiable requirement or cycle)."""
    root = modules_dir.resolve()
    discovered = [d for d in discover(modules_dir) if d.folder.resolve().is_relative_to(root)]
    discovered = keep_only(discovered, get_settings().modules_only_ids)
    if only:
        discovered = keep_only(discovered, only)
    kept_ids = {d.id for d in discovered}
    kept_folders = {d.folder.resolve() for d in discovered}
    failed: list[PrebuildResult] = []
    for entry in sorted(modules_dir.iterdir()):
        if not (entry / "manifest.yaml").is_file() or entry.name.startswith((".", "_")):
            continue
        if entry.resolve() in kept_folders:
            continue
        try:
            manifest = Manifest.load_yaml(entry / "manifest.yaml")
        except ModuleManifestError as exc:
            failed.append(_failed(entry.name, None, f"manifest.yaml does not validate: {exc}"))
            continue
        if manifest.id in kept_ids:
            failed.append(_failed(manifest.id, manifest, f"duplicate id in {entry}"))
    ordered = topo_sort(discovered)
    ordered_ids = {d.id for d in ordered}
    for d in discovered:
        if d.id not in ordered_ids:
            failed.append(
                _failed(
                    d.id,
                    d.manifest,
                    "dropped before install (unsatisfiable requirements.modules or a cycle)",
                )
            )
    return ordered, failed


def _shape(manifest: Manifest | None) -> tuple[Literal["python", "jvm"], str | None]:
    if manifest is None:
        return "python", None
    runtime = manifest.runtime.kind
    if runtime != "python":
        return runtime, None
    return runtime, manifest.dependencies.python.isolation


def _failed(
    module_id: str, manifest: Manifest | None, error: str, seconds: float = 0.0
) -> PrebuildResult:
    runtime, isolation = _shape(manifest)
    return PrebuildResult(
        module_id=module_id,
        runtime=runtime,
        isolation=cast('Literal["in_process", "subprocess"] | None', isolation),
        venv=False,
        installed_hash=None,
        ok=False,
        error=error,
        seconds=seconds,
    )


def _ok(
    d: DiscoveredModule, *, venv: bool, installed_hash: str | None, seconds: float
) -> PrebuildResult:
    runtime, isolation = _shape(d.manifest)
    return PrebuildResult(
        module_id=d.id,
        runtime=runtime,
        isolation=cast('Literal["in_process", "subprocess"] | None', isolation),
        venv=venv,
        installed_hash=installed_hash,
        ok=True,
        error=None,
        seconds=seconds,
    )


def _read_hash(folder: Path) -> str | None:
    hash_file = folder / ".installed-hash"
    return hash_file.read_text().strip() if hash_file.exists() else None


def _import_command(d: DiscoveredModule, site: Path | None) -> list[str] | None:
    """argv that imports *d*'s entry point in a fresh process, or None for a
    runtime with no Python entry point (JVM: materialize already validated the
    jar and the JRE)."""
    if d.manifest.runtime.kind != "python":
        return None
    if d.manifest.dependencies.python.isolation == "subprocess":
        venv_python = d.folder / ".venv" / "bin" / "python3"
        return [
            str(venv_python),
            "-B",
            "-c",
            _SUBPROCESS_IMPORT,
            str(Path(subprocess_worker.__file__)),
            str(d.folder),
        ]
    # -P: no cwd on sys.path (the loader never puts a module folder there).
    cmd = [sys.executable, "-B", "-P", "-m", "mate.api.modules.prebuild"]
    cmd += ["--import-one", str(d.folder)]
    if site is not None:
        cmd += ["--site", str(site)]
    return cmd


def _import_check(d: DiscoveredModule, site: Path | None) -> str | None:
    """Import *d* in a fresh process; the failure output, or None when it imports.
    No bytecode is written, so a verify run leaves the tree untouched."""
    cmd = _import_command(d, site)
    if cmd is None:
        return None
    env = dict(os.environ, PYTHONDONTWRITEBYTECODE="1")
    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=_IMPORT_TIMEOUT_S,
            env=env,
            check=False,
        )
    except subprocess.TimeoutExpired:
        return f"import timed out after {_IMPORT_TIMEOUT_S:.0f}s"
    except OSError as exc:
        return f"import could not start: {exc}"
    if proc.returncode == 0:
        return None
    tail = "\n".join((proc.stderr or proc.stdout or "").strip().splitlines()[-15:])
    return f"import failed (exit {proc.returncode}):\n{tail}"


async def prebuild_all(
    modules_dir: Path, *, deps_only: bool = False, only: set[str] | None = None
) -> list[PrebuildResult]:
    """Materialise every bundled module under *modules_dir* (normal installer
    path, ``force=True``) and import-check it. ``deps_only``: venv +
    dependencies only (image layer 2), no project, hash or import. Never raises
    for a module failure: each one comes back as a failed result."""
    with _installer_mode(modules_dir, prebuilt=False):
        ordered, results = _discover_bundled(modules_dir, only)
        for d in ordered:
            t0 = time.monotonic()
            try:
                if deps_only:
                    if d.manifest.runtime.kind == "python":
                        await install_module_deps_only(d.folder, d.manifest)
                    results.append(
                        _ok(d, venv=False, installed_hash=None, seconds=time.monotonic() - t0)
                    )
                    continue
                await runtime_for(d.manifest).materialize(d.folder, d.manifest, force=True)
                # `install_module` logs and returns None when a `uv` step fails;
                # the hash + venv checks of prebuilt mode turn that into an error.
                site = None
                if d.manifest.runtime.kind == "python":
                    try:
                        site = verify_prebuilt(d.folder, d.manifest)
                    except ModulePrebuiltMismatch as exc:
                        raise ModuleInstallError(
                            f"install did not complete (see the modules.installer log above): {exc}"
                        ) from exc
            except Exception as exc:
                results.append(
                    _failed(d.id, d.manifest, f"{type(exc).__name__}: {exc}", time.monotonic() - t0)
                )
                continue
            error = await asyncio.to_thread(_import_check, d, site)
            seconds = time.monotonic() - t0
            if error is not None:
                results.append(_failed(d.id, d.manifest, error, seconds))
                continue
            results.append(
                _ok(d, venv=site is not None, installed_hash=_read_hash(d.folder), seconds=seconds)
            )
    return results


async def _verify_one(
    d: DiscoveredModule, entry: dict[str, object], *, do_import: bool
) -> PrebuildResult:
    t0 = time.monotonic()
    try:
        site = await runtime_for(d.manifest).materialize(d.folder, d.manifest)
    except Exception as exc:
        return _failed(d.id, d.manifest, f"{type(exc).__name__}: {exc}", time.monotonic() - t0)
    have = _read_hash(d.folder)
    runtime, isolation = _shape(d.manifest)
    expected = {
        "runtime": runtime,
        "isolation": isolation,
        "installed_hash": have,
        "venv": site is not None,
    }
    drift = [
        f"{key} {entry.get(key)!r} in the index, {value!r} on disk"
        for key, value in expected.items()
        if entry.get(key) != value
    ]
    if drift:
        return _failed(d.id, d.manifest, "index mismatch: " + "; ".join(drift))
    if do_import:
        error = await asyncio.to_thread(_import_check, d, site)
        if error is not None:
            return _failed(d.id, d.manifest, error, time.monotonic() - t0)
    return _ok(d, venv=site is not None, installed_hash=have, seconds=time.monotonic() - t0)


def verify_all(modules_dir: Path, index_path: Path, *, do_import: bool) -> list[PrebuildResult]:
    """The runtime checks of prebuilt mode for every bundled module against the
    index at *index_path*, writing nothing. ``do_import`` also imports each
    module in a fresh process. Raises PrebuildError when the index is unusable."""
    try:
        index = read_prebuilt_index(index_path)
    except ValueError as exc:
        raise PrebuildError(str(exc)) from exc

    async def run() -> list[PrebuildResult]:
        with _installer_mode(modules_dir, prebuilt=True):
            ordered, results = _discover_bundled(modules_dir, None)
            seen = {d.id for d in ordered}
            for mid in sorted(index.keys() - seen):
                results.append(_failed(mid, None, "in the index but not discovered"))
            for d in ordered:
                entry = index.get(d.id)
                if entry is None:
                    results.append(
                        _failed(d.id, d.manifest, "discovered but not in the index (not baked)")
                    )
                    continue
                results.append(await _verify_one(d, entry, do_import=do_import))
            return results

    return asyncio.run(run())


def write_index(path: Path, results: list[PrebuildResult], *, build_sha: str) -> None:
    """Write the prebuilt index for the successful *results*, atomically (temp
    file in the same directory + ``os.replace``). ``panel_sha256`` is filled by
    the image's runtime stage once the panels stage has produced the bundles."""
    vi = sys.version_info
    data = {
        "schema": 1,
        "build_sha": build_sha,
        "python": f"{vi.major}.{vi.minor}.{vi.micro}",
        "created": datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "modules": {
            r.module_id: {
                "runtime": r.runtime,
                "isolation": r.isolation,
                "installed_hash": r.installed_hash,
                "venv": r.venv,
                "panel_sha256": None,
            }
            for r in sorted(results, key=lambda r: r.module_id)
            if r.ok
        },
    }
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w") as fh:
            json.dump(data, fh, indent=2, sort_keys=True)
            fh.write("\n")
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


def _print_table(results: list[PrebuildResult], allow_fail: set[str]) -> None:
    rows = sorted(results, key=lambda r: r.module_id)
    width = max([len("module"), *(len(r.module_id) for r in rows)])
    print(f"{'module':<{width}}  {'runtime':<7}  {'seconds':>8}  status", flush=True)
    for r in rows:
        if r.ok:
            status = "ok"
        elif r.module_id in allow_fail:
            status = "error (allowed)"
        else:
            status = "error"
        print(f"{r.module_id:<{width}}  {r.runtime:<7}  {r.seconds:>8.1f}  {status}")
    for r in rows:
        if not r.ok:
            print(f"\n--- {r.module_id} ---\n{r.error}", file=sys.stderr)
    sys.stdout.flush()


def _import_one(folder: Path, site: Path | None) -> int:
    """Child side of the in_process import check: register the module's venv
    with the finder and import its `Module` class exactly as the loader does."""
    from mate.api.modules.finder import get_finder
    from mate.api.modules.loader import import_module_class

    manifest = Manifest.load_yaml(folder / "manifest.yaml")
    if site is not None:
        get_finder().register(manifest.id, site, inherit=manifest.dependencies.python.inherit)
    try:
        import_module_class(folder, manifest)
    except BaseException:
        traceback.print_exc()
        return 1
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m mate.api.modules.prebuild",
        description="Build or verify the bundled modules' venvs and artefacts (image build).",
    )
    parser.add_argument("--modules-dir", type=Path, default=None)
    parser.add_argument("--index", type=Path, default=None)
    parser.add_argument("--deps-only", action="store_true", help="image layer 2: dependencies")
    parser.add_argument("--verify", action="store_true", help="check only, in prebuilt mode")
    parser.add_argument("--import", dest="do_import", action="store_true")
    parser.add_argument("--allow-fail", default="", help="csv of ids allowed to fail (not CI)")
    parser.add_argument("--import-one", type=Path, default=None, help=argparse.SUPPRESS)
    parser.add_argument("--site", type=Path, default=None, help=argparse.SUPPRESS)
    args = parser.parse_args(argv)

    if args.import_one is not None:
        return _import_one(args.import_one, args.site)
    if args.deps_only and args.verify:
        parser.error("--deps-only and --verify are exclusive")
    if args.do_import and not args.verify:
        parser.error("--import goes with --verify (the build always imports)")

    modules_dir: Path = (args.modules_dir or get_settings().modules_dir).resolve()
    index_path: Path = (args.index or modules_dir / PREBUILT_INDEX_NAME).resolve()
    allow_fail = {m.strip() for m in args.allow_fail.split(",") if m.strip()}

    if args.verify:
        try:
            results = verify_all(modules_dir, index_path, do_import=args.do_import)
        except PrebuildError as exc:
            print(f"prebuild --verify: {exc}", file=sys.stderr)
            return 1
    else:
        results = asyncio.run(prebuild_all(modules_dir, deps_only=args.deps_only))

    _print_table(results, allow_fail)
    if any(not r.ok and r.module_id not in allow_fail for r in results):
        return 1
    if not args.verify and not args.deps_only:
        write_index(index_path, results, build_sha=os.environ.get("MATE_BUILD_SHA") or "unknown")
        print(f"wrote {index_path}", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
