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

Prebuilt mode (``MODULES_PREBUILT=true``, the api image): bundled modules under
``settings.modules_dir`` had their venvs built at image build time, so
`install_module` only verifies them (`verify_prebuilt`) and never writes or runs
`uv`; a mismatch raises `ModulePrebuiltMismatch`. Uploads keep the normal path.
The image build splits the install in two (`install_module_deps_only`, then
`install_module`) so the dependency layer is cached across code-only commits.
"""

from __future__ import annotations

import asyncio
import shutil
import subprocess
import sys
import tomllib
from dataclasses import dataclass
from pathlib import Path
from typing import cast

import structlog
from packaging.specifiers import InvalidSpecifier, SpecifierSet
from packaging.version import Version

from mate.api.config import get_settings
from mate.sdk.manifest import Manifest

log = structlog.get_logger(__name__)


class ModuleInstallError(RuntimeError):
    """Raised when a module's venv cannot be materialised in a way that will
    actually work - e.g. an in_process module whose ``requires-python``
    excludes the platform interpreter. The loader catches this and skips the
    module so it never gets imported in-process (an ABI mismatch would crash
    the host)."""


class ModulePrebuiltMismatch(ModuleInstallError):  # noqa: N818 - public name
    """Prebuilt mode found a baked venv (or jar stamp) that does not match the
    manifest or interpreter, or was asked to (re)install. Never repaired at
    runtime: the image must be rebuilt."""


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


def _host_satisfies(requires_python: str | None) -> tuple[bool, str]:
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


def _synthesise_pyproject(
    folder: Path, manifest: Manifest, *, requires_python: str, packages: list[str]
) -> None:
    """Create a minimal pyproject if the author didn't supply one.

    *requires_python* and *packages* are resolved per isolation mode by the
    caller (in_process pins to the host interpreter and installs only the
    private packages; subprocess keeps the manifest's spec and folds
    ``inherit`` names into the deps since there's no shared interpreter to
    inherit from across a process boundary).
    """
    target = folder / "pyproject.toml"
    if target.exists():
        return
    deps = "\n".join(f'    "{p}",' for p in packages)
    content = f"""[build-system]
requires = ["hatchling"]
build-backend = "hatchling.build"

[project]
name = "ff-mod-{manifest.id.replace("_", "-")}"
version = "{manifest.version}"
requires-python = "{requires_python}"
dependencies = [
{deps}
]

[tool.hatch.build.targets.wheel]
bypass-selection = true
"""
    target.write_text(content)


async def _run(cmd: list[str]) -> tuple[int, str]:
    proc = await asyncio.create_subprocess_exec(
        *cmd,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
    )
    out, _ = await proc.communicate()
    text = out.decode("utf-8", errors="replace") if out else ""
    return proc.returncode or 0, text


@dataclass(frozen=True)
class _VenvPlan:
    """How a module's venv is built and which ``.installed-hash`` it must carry."""

    is_subprocess: bool
    python_arg: str
    synth_requires: str
    synth_packages: list[str]
    expected: str


def _plan_venv(folder: Path, manifest: Manifest) -> _VenvPlan | None:
    """Resolve interpreter, synthesised metadata and cache key for *manifest*.

    Returns None when the module needs no venv (in_process with no private deps
    and no authored ``pyproject.toml``). Raises ModuleInstallError when an
    in_process ``requires-python`` excludes the platform interpreter.
    """
    py = manifest.dependencies.python
    is_subprocess = py.isolation == "subprocess"
    # in_process with no private deps just uses the platform's packages via the
    # import finder - no venv needed. A subprocess module ALWAYS needs a venv
    # (at minimum the SDK, to run its worker in its own interpreter).
    if not is_subprocess and not py.packages and not (folder / "pyproject.toml").exists():
        return None

    # in_process modules are imported into THIS interpreter, so their venv must
    # be ABI-identical to it - pin to sys.executable and treat requires-python
    # as a validation gate. subprocess modules run in their own process, so
    # requires-python selects their (possibly different) interpreter and the
    # `inherit` names must be installed into the venv (no shared interpreter to
    # inherit from across a process boundary).
    host_tag = f"{sys.version_info.major}.{sys.version_info.minor}"
    expected = manifest.dependencies_hash()
    if py.isolation == "in_process":
        try:
            ok, host = _host_satisfies(py.requires_python)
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
        # Fold the host interpreter into the cache key so a venv built under a
        # different platform Python (e.g. a host-mode 3.13 venv bind-mounted
        # into a 3.12 container) rebuilds instead of being wrongly reused.
        return _VenvPlan(
            is_subprocess=False,
            python_arg=sys.executable,
            synth_requires=f"=={sys.version_info.major}.{sys.version_info.minor}.*",
            synth_packages=list(py.packages),
            expected=f"{expected}:{host_tag}",
        )
    return _VenvPlan(
        is_subprocess=True,
        python_arg=py.requires_python or ">=3.12",
        synth_requires=py.requires_python or ">=3.12",
        synth_packages=list(py.packages) + list(py.inherit),
        expected=expected,
    )


def _venv_problem(folder: Path, plan: _VenvPlan) -> str | None:
    """Why the venv in *folder* is unusable for *plan*, or None when it is usable.

    The hash file alone is not enough: the venv itself must exist and match.
    """
    site = _venv_site_packages(folder)
    if not site.exists():
        return f"no site-packages at {site}"
    if not (folder / ".venv" / "bin" / "python3").exists():
        return "no .venv/bin/python3"
    # Belt-and-braces: an in_process venv must match the running Python.
    if not plan.is_subprocess:
        have = _venv_python_version(folder)
        if have != (sys.version_info.major, sys.version_info.minor):
            return (
                f"venv interpreter {have} differs from the platform "
                f"{sys.version_info.major}.{sys.version_info.minor}"
            )
    # A subprocess venv must also actually carry the SDK: an interrupted prior
    # build can leave the hash + a venv missing `mate.sdk`, which makes the
    # worker crash on import and never signal ready.
    if plan.is_subprocess and not (site / "mate" / "sdk").exists():
        return "mate.sdk is not installed in the worker venv"
    return None


def prebuilt_applies(folder: Path) -> bool:
    """True when *folder* is a bundled module baked into an immutable image.

    Prebuilt mode (``MODULES_PREBUILT=true``) covers only folders under
    ``settings.modules_dir``; uploads (``uploaded_modules_dir``) keep the normal
    install path so lite and VM uploads still work.
    """
    settings = get_settings()
    if not settings.modules_prebuilt:
        return False
    return folder.resolve().is_relative_to(settings.modules_dir.resolve())


def verify_prebuilt(folder: Path, manifest: Manifest) -> Path | None:
    """Check the baked venv of *folder* without writing anything.

    Returns the venv site-packages, or None for a module that needs no venv.
    Raises ModulePrebuiltMismatch when the image was built for another manifest
    or interpreter, or the venv is incomplete: prebuilt mode never installs.
    """
    plan = _plan_venv(folder, manifest)
    if plan is None:
        return None
    hash_file = _hash_path(folder)
    have = hash_file.read_text().strip() if hash_file.exists() else None
    if have != plan.expected:
        raise ModulePrebuiltMismatch(
            f"Module {manifest.id!r}: image was built for a different manifest/interpreter "
            f"(have {have}, need {plan.expected}). Rebuild the image; prebuilt mode never "
            "installs at runtime."
        )
    problem = _venv_problem(folder, plan)
    if problem is not None:
        raise ModulePrebuiltMismatch(
            f"Module {manifest.id!r}: the prebuilt venv is incomplete ({problem}). Rebuild the "
            "image; prebuilt mode never installs at runtime."
        )
    log.debug("modules.installer.prebuilt_ok", module_id=manifest.id)
    return _venv_site_packages(folder)


async def install_module(folder: Path, manifest: Manifest, *, force: bool = False) -> Path | None:
    """Create an isolated venv and install module deps if needed.

    Returns the venv site-packages path, or None when no Python deps are
    declared or installation failed. In prebuilt mode (``prebuilt_applies``)
    it only verifies the baked venv (``verify_prebuilt``) and never writes.
    """
    if prebuilt_applies(folder):
        if force:
            raise ModulePrebuiltMismatch(
                f"Module {manifest.id!r}: force reinstall is not allowed in prebuilt mode"
            )
        return verify_prebuilt(folder, manifest)
    try:
        return await _install(folder, manifest, force=force, deps_only=False)
    except _UvStepError as exc:
        log.error(exc.event, module_id=manifest.id, output=exc.output)
        return None


async def install_module_deps_only(folder: Path, manifest: Manifest) -> None:
    """Build-time only (image layer 2): create the venv and install its
    dependencies, but not the module project, and write no ``.installed-hash``.

    The result depends only on the manifest (and an authored
    ``pyproject.toml``), so the heavy dependency layer stays cached across
    code-only commits. A later ``install_module`` (layer 3) then installs only
    the project with ``--no-deps``. Never called at runtime.
    """
    if prebuilt_applies(folder):
        raise ModulePrebuiltMismatch(
            f"Module {manifest.id!r}: a dependency install is not allowed in prebuilt mode"
        )
    try:
        await _install(folder, manifest, force=True, deps_only=True)
    except _UvStepError as exc:
        raise ModuleInstallError(
            f"Module {manifest.id!r}: dependency install failed ({exc.event}):\n{exc.output}"
        ) from exc


class _UvStepError(Exception):
    def __init__(self, event: str, output: str) -> None:
        super().__init__(event)
        self.event = event
        self.output = output


async def _uv(cmd: list[str], event: str) -> None:
    rc, out = await _run(cmd)
    if rc != 0:
        raise _UvStepError(event, out)


def _deps_marker(folder: Path) -> Path:
    """Stamp of a dependency-only install, inside the venv (a build artefact)."""
    return folder / ".venv" / ".mate-deps-hash"


def _project_dependencies(folder: Path) -> list[str]:
    """``[project].dependencies`` of the module's (authored or synthesised)
    ``pyproject.toml`` - the same set a full ``uv pip install <folder>`` resolves."""
    data = tomllib.loads((folder / "pyproject.toml").read_text())
    project = data.get("project")
    if not isinstance(project, dict):
        return []
    deps = cast("dict[str, object]", project).get("dependencies")
    if not isinstance(deps, list):
        return []
    return [str(d) for d in cast("list[object]", deps)]


async def _install(
    folder: Path, manifest: Manifest, *, force: bool, deps_only: bool
) -> Path | None:
    """The installer proper. ``deps_only`` is image layer 2 (venv + dependencies,
    no project, no hash); otherwise it is today's full install, which skips the
    venv + dependency steps when a matching dependency-only install is present.
    Raises _UvStepError when a ``uv`` step fails."""
    plan = _plan_venv(folder, manifest)
    if plan is None:
        return None

    hash_file = _hash_path(folder)
    venv_dir = folder / ".venv"
    if (
        not deps_only
        and not force
        and hash_file.exists()
        and hash_file.read_text().strip() == plan.expected
        and _venv_problem(folder, plan) is None
    ):
        log.debug("modules.installer.skip_unchanged", module_id=manifest.id)
        return _venv_site_packages(folder)

    _synthesise_pyproject(
        folder, manifest, requires_python=plan.synth_requires, packages=plan.synth_packages
    )

    marker = _deps_marker(folder)
    deps_ready = not deps_only and marker.exists() and marker.read_text().strip() == plan.expected
    log.info(
        "modules.installer.start",
        module_id=manifest.id,
        packages=plan.synth_packages,
        deps_only=deps_only,
        deps_ready=deps_ready,
    )

    if deps_ready:
        # Layer 3 on top of a dependency-only install: the deps are in place,
        # install just the project (and refresh the SDK, whose code may have
        # changed since layer 2).
        await _uv(
            ["uv", "pip", "install", "--no-deps", "--python", str(venv_dir), str(folder)],
            "modules.installer.failed",
        )
        if plan.is_subprocess:
            await _uv(
                [
                    "uv",
                    "pip",
                    "install",
                    "--no-deps",
                    "--reinstall",
                    "--python",
                    str(venv_dir),
                    str(_sdk_project_root()),
                ],
                "modules.installer.sdk_install_failed",
            )
    else:
        # Wipe a stale venv so `uv venv` starts clean (broken symlinks from a
        # previous container won't confuse it).
        if venv_dir.exists():
            shutil.rmtree(venv_dir, ignore_errors=True)

        # Step 1 - create the venv. in_process pins to the host interpreter
        # path; subprocess passes the requires-python spec so uv picks it.
        # `--allow-existing` so a stray file lingering in the target (e.g.
        # macOS Finder/Spotlight re-creating `.DS_Store` inside a bind-mounted
        # module dir between the rmtree above and this call) doesn't make
        # `uv venv` bail with "directory exists, but it's not a virtual
        # environment".
        await _uv(
            ["uv", "venv", str(venv_dir), "--python", plan.python_arg, "--allow-existing"],
            "modules.installer.venv_failed",
        )

        # Step 2 - install the dependencies. A full install takes the project
        # (and all its declared deps) in one `uv pip install <dir>`, which reads
        # pyproject.toml without creating or requiring a lock file. A
        # dependency-only install takes the same dependency list, but not the
        # project.
        if deps_only:
            deps = _project_dependencies(folder)
            if deps:
                await _uv(
                    ["uv", "pip", "install", "--python", str(venv_dir), *deps],
                    "modules.installer.failed",
                )
        else:
            await _uv(
                ["uv", "pip", "install", "--python", str(venv_dir), str(folder)],
                "modules.installer.failed",
            )

        if plan.is_subprocess:
            # The worker runs in its own interpreter and imports `mate.sdk` (+
            # its deps pydantic/pyyaml/structlog), which it can't borrow from
            # the platform across the process/ABI boundary - install them
            # natively into the worker venv (the SDK requires-python is >=3.12,
            # so it installs on any selected interpreter).
            await _uv(
                ["uv", "pip", "install", "--python", str(venv_dir), str(_sdk_project_root())],
                "modules.installer.sdk_install_failed",
            )

    if deps_only:
        marker.write_text(plan.expected)
        log.info("modules.installer.deps_complete", module_id=manifest.id)
        return None

    hash_file.write_text(plan.expected)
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


def remove_module_artifacts(folder: Path) -> None:
    """Wipe `.venv/`, `.dist/`, `.installed-hash`, `node_modules/`. The
    manifest and `module.py` are kept - only build artefacts go.
    """
    for name in (".venv", ".dist", "node_modules", ".installed-hash"):
        target = folder / name
        if target.is_dir():
            shutil.rmtree(target, ignore_errors=True)
        elif target.exists():
            target.unlink(missing_ok=True)
