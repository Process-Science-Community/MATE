"""Materialise per-module Python deps via `uv venv` + `uv pip install` (§5.4).

For each discovered module:

  - If the manifest's `dependencies.python.packages` is empty *and* the
    module folder doesn't already contain a `pyproject.toml`, we skip - the
    module imports nothing beyond stdlib + inherits + SDK.
  - Otherwise we synthesise a minimal `pyproject.toml` (when the author
    didn't supply one), create an isolated venv, and install deps into it.
  - A content-hash of the dependencies block is cached at
    `modules/<folder>/.installed-hash`. Re-runs skip when the hash matches.

We use `uv venv` + `uv pip install` rather than `uv sync` to avoid writing
a lock file, which fails on macOS Docker Desktop bind mounts due to atomic-
write restrictions on the VirtioFS layer.

When `manifest.dependencies.python.isolation == "subprocess"` the loader
spawns a worker from the module's own venv via
`mate.api.modules.subprocess_host.SubprocessBridge` (§5.4). The
installer itself doesn't care about the mode - it just guarantees the
venv exists; choosing in-process vs. subprocess is the loader's call.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import re
import shutil
import subprocess
import sys
import tomllib
from pathlib import Path

import structlog
from packaging.specifiers import InvalidSpecifier, SpecifierSet
from packaging.version import Version

from mate.sdk import __version__ as SDK_VERSION  # noqa: N812
from mate.sdk.manifest import Manifest

log = structlog.get_logger(__name__)


class ModuleInstallError(RuntimeError):
    """Raised when a module's venv cannot be materialised in a way that will
    actually work - e.g. an in_process module whose ``requires-python``
    excludes the platform interpreter. The loader catches this and skips the
    module so it never gets imported in-process (an ABI mismatch would crash
    the host)."""


def _hash_path(folder: Path) -> Path:
    return folder / ".installed-hash"


def _venv_python_version(folder: Path) -> tuple[int, int] | None:
    """(major, minor) of the venv's interpreter, read from pyvenv.cfg, or None
    when there's no venv yet."""
    cfg = folder / ".venv" / "pyvenv.cfg"
    if not cfg.exists():
        return None
    for line in cfg.read_text().splitlines():
        key, _, val = line.partition("=")
        if key.strip() == "version_info":
            parts = val.strip().split(".")
            if len(parts) >= 2:
                return int(parts[0]), int(parts[1])
    return None


def _venv_site_packages(folder: Path) -> Path:
    """Return the site-packages path for the venv in *folder*.

    Uses the venv's own Python version (from pyvenv.cfg) so a subprocess venv
    on a different Python than the platform gets the correct path; falls back
    to the platform version when there's no venv yet.
    """
    ver = _venv_python_version(folder)
    major, minor = ver if ver is not None else (sys.version_info.major, sys.version_info.minor)
    return folder / ".venv" / "lib" / f"python{major}.{minor}" / "site-packages"


# Public alias: the loader needs a module's site-packages to build the
# `ctx.run_in_process` offload metadata (§8.3).
venv_site_packages = _venv_site_packages


def host_satisfies(requires_python: str | None) -> tuple[bool, str]:
    """Whether the running interpreter satisfies *requires_python*.

    Returns ``(ok, host_version)``. An empty/None spec is always satisfied. A
    malformed spec raises ``InvalidSpecifier`` (the caller turns it into a
    clear manifest error). The full ``major.minor.micro`` is used so
    ``>=3.12.4``-style specs evaluate correctly, and prereleases are allowed so
    an RC host isn't spuriously rejected.
    """
    host = f"{sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}"
    if not requires_python:
        return True, host
    spec = SpecifierSet(requires_python)
    return spec.contains(Version(host), prereleases=True), host


def _sdk_project_root() -> Path:
    """Directory of the `mate-sdk` package (the one with its `pyproject.toml`) -
    installed into subprocess venvs so the worker can import the SDK + its deps
    under its own interpreter."""
    import mate.sdk

    # .../packages/module-sdk-py/src/mate/sdk/__init__.py -> packages/module-sdk-py
    return Path(mate.sdk.__file__).resolve().parents[3]


def _sdk_fingerprint() -> str:
    """Changes with the SDK's version, its dependencies and any of its source files. The
    version alone is not enough: the SDK also changes between two releases, and a worker on
    the older copy fails to start ("'RouteSpec' object has no attribute ...")."""
    root = _sdk_project_root()
    digest = hashlib.sha256(SDK_VERSION.encode())
    for path in [root / "pyproject.toml", *sorted((root / "src" / "mate" / "sdk").rglob("*.py"))]:
        digest.update(path.relative_to(root).as_posix().encode())
        digest.update(path.read_bytes())
    return digest.hexdigest()


def _sdk_stamp(venv_dir: Path) -> Path:
    return venv_dir / ".mate-sdk"


def _sdk_install_command(venv_dir: Path) -> list[str]:
    # `--reinstall-package` also rebuilds: uv would reuse its wheel of the same version.
    return [
        *("uv", "pip", "install", "--python", str(venv_dir)),
        *("--reinstall-package", "mate-sdk", str(_sdk_project_root())),
    ]


def _write_stamp(path: Path, text: str) -> None:
    """A stamp only saves work at the next start: a full or read-only disk must not keep a
    module that is otherwise fine from loading."""
    try:
        path.write_text(text)
    except OSError as exc:
        log.warning("modules.installer.stamp_failed", path=str(path), error=str(exc))


async def _update_sdk(venv_dir: Path, site: Path, module_id: str) -> None:
    """Bring a kept worker venv to the platform's SDK, the one the manifest's `sdk` range was
    checked against."""
    stamp, current = _sdk_stamp(venv_dir), _sdk_fingerprint()
    if stamp.exists() and stamp.read_text().strip() == current:
        return
    rc, out = await _run(_sdk_install_command(venv_dir))
    if rc == 0:
        _write_stamp(stamp, current)
        return
    log.warning("modules.installer.sdk_update_failed", module_id=module_id, output=out)
    # uv needs the network for the SDK's build backend. The SDK is plain Python, so its files
    # do without, unless its dependencies changed; no stamp, so the next start tries uv again.
    with contextlib.suppress(OSError):
        await asyncio.to_thread(
            shutil.copytree,
            _sdk_project_root() / "src" / "mate" / "sdk",
            site / "mate" / "sdk",
            dirs_exist_ok=True,
            ignore=shutil.ignore_patterns("__pycache__"),
        )


# First line of a `pyproject.toml` the platform wrote. Such a file follows the manifest; one
# without the line is the author's and is never touched.
_GENERATED = (
    "# Written by MATE from manifest.yaml. Remove this line to maintain the file yourself.\n"
)


def _author_requirements(folder: Path) -> str:
    """What the author's own `pyproject.toml` asks for, which is what uv installs; "" when the
    platform wrote the file. Not the whole file: its version changes with every release."""
    target = folder / "pyproject.toml"
    if not target.exists() or (text := target.read_text(encoding="utf-8")).startswith(_GENERATED):
        return ""
    try:
        project = tomllib.loads(text).get("project", {})
    except tomllib.TOMLDecodeError:
        return ""  # uv explains it at the next install
    return json.dumps([project.get("requires-python"), project.get("dependencies")])


def _synthesise_pyproject(
    folder: Path, manifest: Manifest, *, requires_python: str, packages: list[str]
) -> None:
    """Write a minimal pyproject from the manifest if the author didn't supply one.

    *requires_python* and *packages* are resolved per isolation mode by the
    caller (in_process pins to the host interpreter and installs only the
    private packages; subprocess keeps the manifest's spec and folds
    ``inherit`` names into the deps since there's no shared interpreter to
    inherit from across a process boundary).
    """
    target = folder / "pyproject.toml"
    if target.exists() and not (own := target.read_text(encoding="utf-8")).startswith(_GENERATED):
        # The install reads this file, not the manifest: say so instead of installing the old set.
        if missing := [p for p in packages if p not in own]:
            log.warning(
                "modules.installer.pyproject_differs", module_id=manifest.id, missing=missing
            )
        return
    deps = "\n".join(f'    "{p}",' for p in packages)
    content = f"""{_GENERATED}[build-system]
requires = ["hatchling"]
build-backend = "hatchling.build"

[project]
name = "ff-mod-{manifest.id.replace("_", "-")}"
version = "{manifest.version}"
requires-python = "{requires_python}"
dependencies = [
{deps}
]

[tool.hatch.metadata]
allow-direct-references = true

[tool.hatch.build.targets.wheel]
bypass-selection = true
"""
    try:
        target.write_text(content)
    except OSError:
        target.unlink(missing_ok=True)  # cut off (full disk), it would pass as the author's own
        raise


async def _run(cmd: list[str]) -> tuple[int, str]:
    proc = await asyncio.create_subprocess_exec(
        *cmd,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
    )
    try:
        out, _ = await proc.communicate()
    except asyncio.CancelledError:
        with contextlib.suppress(ProcessLookupError):
            proc.kill()  # it must not write on into a folder that is being cleaned up
        await proc.wait()
        raise
    text = out.decode("utf-8", errors="replace") if out else ""
    return proc.returncode or 0, text


# Public alias: the sandbox installs its own way but runs the same tool.
run_command = _run


# Module id -> why its packages could not be installed, for a module that runs all the same: on
# its old packages, or without the ones it imports late. For admins; the text can name paths.
install_problems: dict[str, str] = {}


def _install_failed(manifest: Manifest, output: str) -> None:
    if manifest.dependencies.python.isolation == "subprocess":
        raise ModuleInstallError(
            f"Installing the packages of module {manifest.id!r} failed:\n{output[-2000:]}"
        )


async def install_module(folder: Path, manifest: Manifest, *, force: bool = False) -> Path | None:
    """Create an isolated venv and install module deps if needed.

    Returns the venv site-packages path. If a changed venv cannot be built, that is
    the old one and the next start tries again. Without an old one it is None for
    an in_process module, which may still work without the package it imports late;
    a subprocess module cannot start without its venv, so there the failure raises.
    None also when no Python deps are declared.
    """
    install_problems.pop(manifest.id, None)
    py = manifest.dependencies.python
    is_subprocess = py.isolation == "subprocess"
    # in_process with no private deps just uses the platform's packages via the
    # import finder - no venv needed. A subprocess module ALWAYS needs a venv
    # (at minimum the SDK, to run its worker in its own interpreter).
    if not is_subprocess and not py.packages and not (folder / "pyproject.toml").exists():
        return None

    # Resolve the interpreter + synthesized metadata per isolation mode.
    # in_process modules are imported into THIS interpreter, so their venv must
    # be ABI-identical to it - pin to sys.executable and treat requires-python
    # as a validation gate. subprocess modules run in their own process, so
    # requires-python selects their (possibly different) interpreter and the
    # `inherit` names must be installed into the venv (no shared interpreter to
    # inherit from across a process boundary).
    host_tag = f"{sys.version_info.major}.{sys.version_info.minor}"
    if py.isolation == "in_process":
        try:
            ok, host = host_satisfies(py.requires_python)
        except InvalidSpecifier as exc:
            raise ModuleInstallError(
                f"Module {manifest.id!r} has a malformed "
                f"dependencies.python.requires-python ({py.requires_python!r}): {exc}. "
                "Fix the specifier in manifest.yaml."
            ) from exc
        if not ok:
            raise ModuleInstallError(
                f"Module {manifest.id!r} declares requires-python {py.requires_python!r} but "
                f"the platform runs Python {host}, which does not satisfy it. in_process "
                "modules share the platform interpreter and cannot run on a different Python. "
                f"Either relax requires-python to include {host} (e.g. drop the upper bound), "
                "or set dependencies.python.isolation: subprocess to run on your own interpreter."
            )
        python_arg = sys.executable
        synth_requires = f"=={sys.version_info.major}.{sys.version_info.minor}.*"
        synth_packages = list(py.packages)
    else:  # subprocess
        python_arg = py.requires_python or ">=3.12"
        synth_requires = py.requires_python or ">=3.12"
        synth_packages = list(py.packages) + list(py.inherit)
        # `ctx.event_log.pandas()` reads the log from a Parquet file the platform hands over.
        # That is the platform's doing, so its reader is not the author's to know and list.
        names = {
            re.split(r"[^A-Za-z0-9._-]", p.strip(), maxsplit=1)[0].lower() for p in synth_packages
        }
        if names & {"pandas", "pm4py"} and "pyarrow" not in names:
            synth_packages.append("pyarrow>=17")

    expected = manifest.dependencies_hash()
    if py.isolation == "in_process":
        # Fold the host interpreter into the cache key so a venv built under a
        # different platform Python (e.g. a host-mode 3.13 venv bind-mounted
        # into a 3.12 container) rebuilds instead of being wrongly reused.
        expected = f"{expected}:{host_tag}"
    _undo_interrupted_build(folder)
    hash_file = _hash_path(folder)
    venv_dir = folder / ".venv"
    requirements, requirements_stamp = _author_requirements(folder), venv_dir / ".mate-requires"
    same_requirements = (
        not requirements_stamp.exists() or requirements_stamp.read_text() == requirements
    )
    works = _venv_works(folder, manifest)
    if (
        works
        and not force
        and same_requirements
        and hash_file.exists()
        and hash_file.read_text().strip() == expected
    ):
        site = _venv_site_packages(folder)
        if is_subprocess:
            await _update_sdk(venv_dir, site, manifest.id)
        if not requirements_stamp.exists():  # a venv from before this stamp
            _write_stamp(requirements_stamp, requirements)
        log.debug("modules.installer.skip_unchanged", module_id=manifest.id)
        return site

    log.info("modules.installer.start", module_id=manifest.id, packages=synth_packages)

    # The working venv steps aside and comes back if the new one cannot be built (no network,
    # full disk). It is not built elsewhere and moved here instead: the scripts in a venv
    # contain its path.
    keep = works and (hash_file.exists() or requirements_stamp.exists())  # a finished one
    aside = _aside(folder)
    moved = False
    problem: str | None = "cancelled"
    try:
        if keep:
            _write_stamp(requirements_stamp, "")
            aside.parent.mkdir(exist_ok=True)
        # First: if a step below fails, the next start must not take the venv for a current one.
        hash_file.unlink(missing_ok=True)
        if keep:
            venv_dir.rename(aside)
            moved = True
        else:
            # `uv venv` starts clean (broken symlinks from a previous container won't confuse it).
            shutil.rmtree(venv_dir, ignore_errors=True)
        _synthesise_pyproject(
            folder, manifest, requires_python=synth_requires, packages=synth_packages
        )
        problem = await _build_venv(folder, venv_dir, python_arg, with_sdk=is_subprocess)
    except OSError as exc:
        if not keep:
            raise
        problem = str(exc)
    finally:
        if problem is not None and (moved or not keep):
            shutil.rmtree(venv_dir, ignore_errors=True)
        if problem is not None and moved:
            _bring_back(folder)

    if problem is not None:
        log.error(
            "modules.installer.failed", module_id=manifest.id, runs_on_old=keep, output=problem
        )
        if not keep:
            _install_failed(manifest, problem)
            install_problems[manifest.id] = f"Its packages are missing.\n{problem[-2000:]}"
            return None
        install_problems[manifest.id] = f"It runs on its old packages.\n{problem[-2000:]}"
        site = _venv_site_packages(folder)
        if is_subprocess:
            await _update_sdk(venv_dir, site, manifest.id)
        return site

    _write_stamp(requirements_stamp, requirements)
    _write_stamp(hash_file, expected)
    shutil.rmtree(aside.parent, ignore_errors=True)
    site = _venv_site_packages(folder)
    if not site.exists():
        log.warning(
            "modules.installer.site_packages_missing",
            module_id=manifest.id,
            expected=str(site),
        )
        return None
    log.info("modules.installer.complete", module_id=manifest.id, site=str(site))
    return site


def _venv_works(folder: Path, manifest: Manifest) -> bool:
    site = _venv_site_packages(folder)
    if not (site.exists() and (folder / ".venv" / "bin" / "python3").exists()):
        return False
    if manifest.dependencies.python.isolation == "in_process":
        # It is imported here, so it must match the running Python.
        return _venv_python_version(folder) == sys.version_info[:2]
    # An interrupted build can leave a venv without `mate.sdk`: the worker would crash on
    # import and never signal ready.
    return (site / "mate" / "sdk").exists()


def _aside(folder: Path) -> Path:
    """Where the old venv waits. Still named `.venv`: that is what the hot reload, the module
    archive, the content hash and `.gitignore` leave out."""
    return folder / ".previous" / ".venv"


def _bring_back(folder: Path) -> None:
    aside = _aside(folder)
    aside.rename(folder / ".venv")
    shutil.rmtree(aside.parent, ignore_errors=True)


def _undo_interrupted_build(folder: Path) -> None:
    """The process ended while a venv was being built: the old one goes back, unless the new
    one was finished."""
    if not _aside(folder).exists():
        return
    if _hash_path(folder).exists():
        shutil.rmtree(_aside(folder).parent, ignore_errors=True)
        return
    shutil.rmtree(folder / ".venv", ignore_errors=True)
    _bring_back(folder)


async def _build_venv(
    folder: Path, venv_dir: Path, python_arg: str, *, with_sdk: bool
) -> str | None:
    """Build the module's venv; returns what went wrong, or None."""
    # in_process pins to the host interpreter path; subprocess passes the requires-python
    # spec so uv picks/auto-downloads it. `--allow-existing` so a stray file lingering in the
    # target (e.g. macOS Finder/Spotlight re-creating `.DS_Store` inside a bind-mounted
    # module dir) doesn't make `uv venv` bail with "directory exists, but it's not a virtual
    # environment".
    steps = [
        ["uv", "venv", str(venv_dir), "--python", python_arg, "--allow-existing"],
        # Reads pyproject.toml and installs its dependencies without a lock file.
        ["uv", "pip", "install", "--python", str(venv_dir), str(folder)],
    ]
    if with_sdk:
        # The worker runs in its own interpreter and imports `mate.sdk` (+ its
        # deps pydantic/pyyaml/structlog), which it can't borrow from the
        # platform across the process/ABI boundary - install them natively into
        # the worker venv (the SDK requires-python is >=3.12, so it installs on
        # any selected interpreter).
        steps.append(_sdk_install_command(venv_dir))
    for step in steps:
        rc, out = await _run(step)
        if rc != 0:
            return out or f"{' '.join(step[:3])} ended with code {rc}"
    if with_sdk:
        _write_stamp(_sdk_stamp(venv_dir), _sdk_fingerprint())
    return None


def remove_module_artifacts(folder: Path) -> None:
    """Wipe `.venv/`, `.previous/`, `.dist/`, `.installed-hash`, `node_modules/`. The
    manifest and `module.py` are kept - only build artefacts go.
    """
    for name in (".venv", ".previous", ".deps", ".dist", "node_modules", ".installed-hash"):
        target = folder / name
        if target.is_dir():
            shutil.rmtree(target, ignore_errors=True)
        elif target.exists():
            target.unlink(missing_ok=True)
