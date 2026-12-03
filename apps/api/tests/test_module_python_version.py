"""Per-module Python-version handling (installer pinning + validation), the
prebuilt (immutable image) mode, and the subprocess job/event metadata round-trip.

These are unit tests - they replace `installer._run` (the `uv` process boundary)
so no package index is needed, and exercise `SubprocessModule._install_stubs`
directly so no worker is spawned. Only the prebuilt never-writes test creates a
real venv (`uv venv`, offline). The end-to-end subprocess path (real venv +
worker + DataFrame materialise) is left to a manual/Docker smoke test since it
needs a package index and a real event log.
"""

from __future__ import annotations

import os
import stat
import sys
from collections.abc import Awaitable, Callable, Iterator
from pathlib import Path

import pytest
from packaging.specifiers import InvalidSpecifier

from mate.api.config import get_settings
from mate.api.modules import installer
from mate.api.modules.installer import (
    ModuleInstallError,
    ModulePrebuiltMismatch,
    _host_satisfies,
    install_module,
    install_module_deps_only,
)
from mate.sdk.manifest import Manifest


def _manifest(**python: object) -> Manifest:
    return Manifest.model_validate(
        {
            "id": "testmod",
            "name": "Test",
            "version": "0.1.0",
            "category": "foundation",
            "dependencies": {"python": python},
        }
    )


def _fake_run_factory(calls: list[list[str]]):
    """Stand in for `installer._run`: record the argv and fake a venv layout so
    the installer's post-checks (`_venv_site_packages(...).exists()` etc.) pass.
    The faked pyvenv.cfg always reports the *host* version, matching how
    `uv venv --python <sys.executable>` would resolve in_process."""

    async def fake_run(cmd: list[str]) -> tuple[int, str]:
        calls.append(cmd)
        if cmd[:2] == ["uv", "venv"]:
            venv = Path(cmd[2])
            (venv / "bin").mkdir(parents=True, exist_ok=True)
            (venv / "bin" / "python3").write_text("")
            mj, mn = sys.version_info.major, sys.version_info.minor
            (venv / "pyvenv.cfg").write_text(f"version_info = {mj}.{mn}.0\n")
            (venv / "lib" / f"python{mj}.{mn}" / "site-packages").mkdir(parents=True, exist_ok=True)
        return 0, ""

    return fake_run


def test_host_satisfies_relational() -> None:
    ok_none, host = _host_satisfies(None)
    assert ok_none is True
    assert host.startswith(f"{sys.version_info.major}.{sys.version_info.minor}")
    # A spec that includes the running interpreter passes; one that excludes it fails.
    assert _host_satisfies(f">={host}")[0] is True
    assert _host_satisfies(f"<{host}")[0] is False
    # Malformed specifier surfaces as InvalidSpecifier (caller maps to a clear error).
    with pytest.raises(InvalidSpecifier):
        _host_satisfies(">=not-a-version")


@pytest.mark.asyncio
async def test_install_in_process_pins_host_interpreter(tmp_path: Path, monkeypatch) -> None:
    calls: list[list[str]] = []
    monkeypatch.setattr(installer, "_run", _fake_run_factory(calls))
    m = _manifest(
        **{"requires-python": ">=3.12", "packages": ["leftpad"], "isolation": "in_process"}
    )

    site = await install_module(tmp_path, m)

    assert site is not None
    venv_cmd = next(c for c in calls if c[:2] == ["uv", "venv"])
    # Pinned to the exact running interpreter, NOT the open-ended spec.
    assert sys.executable in venv_cmd
    assert ">=3.12" not in venv_cmd
    # Synthesised pyproject pins requires-python to the host minor.
    pyproject = (tmp_path / "pyproject.toml").read_text()
    assert f'requires-python = "=={sys.version_info.major}.{sys.version_info.minor}.*"' in pyproject
    # Cache key is salted with the host tag so a different platform Python rebuilds.
    tag = f"{sys.version_info.major}.{sys.version_info.minor}"
    assert (tmp_path / ".installed-hash").read_text().strip().endswith(f":{tag}")


@pytest.mark.asyncio
async def test_install_in_process_rejects_incompatible_requires_python(
    tmp_path: Path, monkeypatch
) -> None:
    calls: list[list[str]] = []
    monkeypatch.setattr(installer, "_run", _fake_run_factory(calls))
    m = _manifest(**{"requires-python": ">=99.0", "packages": ["x"], "isolation": "in_process"})

    with pytest.raises(ModuleInstallError) as ei:
        await install_module(tmp_path, m)

    msg = str(ei.value)
    assert "isolation: subprocess" in msg
    assert "does not satisfy" in msg
    # Validation fails before any uv invocation.
    assert calls == []


@pytest.mark.asyncio
async def test_install_in_process_rejects_malformed_requires_python(
    tmp_path: Path, monkeypatch
) -> None:
    monkeypatch.setattr(installer, "_run", _fake_run_factory([]))
    m = _manifest(**{"requires-python": ">=abc", "packages": ["x"], "isolation": "in_process"})

    with pytest.raises(ModuleInstallError) as ei:
        await install_module(tmp_path, m)

    assert "malformed" in str(ei.value).lower()


@pytest.mark.asyncio
async def test_install_subprocess_uses_spec_and_folds_inherit(tmp_path: Path, monkeypatch) -> None:
    calls: list[list[str]] = []
    monkeypatch.setattr(installer, "_run", _fake_run_factory(calls))
    m = _manifest(
        **{
            "requires-python": ">=3.13",
            "packages": ["foo"],
            "inherit": ["pandas"],
            "isolation": "subprocess",
        }
    )

    site = await install_module(tmp_path, m)

    assert site is not None
    venv_cmd = next(c for c in calls if c[:2] == ["uv", "venv"])
    # The requested spec selects the interpreter; we do NOT pin to the host.
    assert ">=3.13" in venv_cmd
    assert sys.executable not in venv_cmd
    pyproject = (tmp_path / "pyproject.toml").read_text()
    assert 'requires-python = ">=3.13"' in pyproject
    # `inherit` names are installed into the venv (no shared interpreter to inherit from).
    assert '"foo"' in pyproject
    assert '"pandas"' in pyproject
    # The SDK is installed into the worker venv so the worker can import
    # mate.sdk (+ its deps) under its own interpreter.
    assert any("module-sdk-py" in part for c in calls for part in c)
    # subprocess cache key is not host-salted.
    assert ":" not in (tmp_path / ".installed-hash").read_text().strip()


@pytest.mark.asyncio
async def test_deps_only_then_full_install_keeps_dependency_layer(
    tmp_path: Path, monkeypatch
) -> None:
    """Image layer 2 installs only the dependencies (no project, no hash); the
    layer-3 install on top must keep that venv and add just the project, so a
    code-only commit never re-resolves TensorFlow and friends."""
    calls: list[list[str]] = []
    monkeypatch.setattr(installer, "_run", _fake_run_factory(calls))
    m = _manifest(**{"packages": ["foo"], "inherit": ["pandas"], "isolation": "subprocess"})
    venv = str(tmp_path / ".venv")

    await install_module_deps_only(tmp_path, m)

    assert not (tmp_path / ".installed-hash").exists()
    installs = [c for c in calls if c[:3] == ["uv", "pip", "install"]]
    # The dependency list of a full install (inherit folded in), without the project.
    assert ["uv", "pip", "install", "--python", venv, "foo", "pandas"] in installs
    assert not any(str(tmp_path) in c for c in installs)
    assert any("module-sdk-py" in part for c in installs for part in c)

    calls.clear()
    site = await install_module(tmp_path, m, force=True)

    assert site is not None
    assert not any(c[:2] == ["uv", "venv"] for c in calls)
    assert ["uv", "pip", "install", "--no-deps", "--python", venv, str(tmp_path)] in calls
    assert (tmp_path / ".installed-hash").read_text().strip() == m.dependencies_hash()


@pytest.fixture
def _settings_cache_reset() -> Iterator[None]:
    """Set up before (so torn down after) `monkeypatch`: the cached Settings are
    dropped once the env is restored, so no later test sees prebuilt mode."""
    yield
    get_settings.cache_clear()


@pytest.fixture
def modules_dir(_settings_cache_reset: None, tmp_path: Path, monkeypatch) -> Path:
    """A bundled-modules root (``MODULES_DIR``), prebuilt mode still off."""
    root = tmp_path / "modules"
    root.mkdir()
    monkeypatch.setenv("MODULES_DIR", str(root))
    monkeypatch.setenv("DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("MODULES_PREBUILT", "false")
    get_settings.cache_clear()
    return root


def _prebuilt_on(monkeypatch) -> None:
    monkeypatch.setenv("MODULES_PREBUILT", "true")
    get_settings.cache_clear()


def _real_venv_run(
    calls: list[list[str]],
) -> Callable[[list[str]], Awaitable[tuple[int, str]]]:
    """Run `uv venv` for real (offline: the interpreter is a path); record and
    succeed every `uv pip install` (that step needs a package index)."""
    real_run = installer._run

    async def run(cmd: list[str]) -> tuple[int, str]:
        calls.append(cmd)
        if cmd[:2] == ["uv", "venv"]:
            return await real_run(cmd)
        return 0, ""

    return run


def _tree_state(root: Path) -> dict[str, tuple[int, int]]:
    state = {str(root): (root.lstat().st_mtime_ns, 0)}
    for dirpath, dirnames, filenames in os.walk(root):
        for name in dirnames + filenames:
            st = (Path(dirpath) / name).lstat()
            state[str(Path(dirpath) / name)] = (st.st_mtime_ns, st.st_size)
    return state


def _set_writable(root: Path, writable: bool) -> None:
    """chmod -R a-w (or u+w back). Symlinks are skipped: chmod follows them, and
    the venv's python3 links to the platform interpreter."""
    paths = [root] + [Path(d) / n for d, ds, fs in os.walk(root) for n in ds + fs]
    for p in paths:
        st = p.lstat()
        if stat.S_ISLNK(st.st_mode):
            continue
        mode = stat.S_IMODE(st.st_mode)
        p.chmod(mode | stat.S_IWUSR if writable else mode & ~0o222)


@pytest.mark.asyncio
async def test_prebuilt_verify_never_writes(modules_dir: Path, monkeypatch) -> None:
    """On the image's read-only rootfs, materialising a baked module must only
    read: any write (or `uv` call) would crash the pod instead of starting it."""
    folder = modules_dir / "testmod"
    folder.mkdir()
    m = _manifest(**{"packages": ["leftpad"], "isolation": "in_process"})
    calls: list[list[str]] = []
    monkeypatch.setattr(installer, "_run", _real_venv_run(calls))
    built = await install_module(folder, m)  # the image build: normal path
    assert built is not None and built.exists()

    _prebuilt_on(monkeypatch)
    calls.clear()
    before = _tree_state(folder)
    _set_writable(folder, False)
    try:
        site = await install_module(folder, m)
    finally:
        _set_writable(folder, True)

    assert site == built
    assert calls == []
    assert _tree_state(folder) == before


@pytest.mark.asyncio
async def test_prebuilt_hash_mismatch_raises(modules_dir: Path, monkeypatch) -> None:
    """An image whose baked venv does not match the manifest fails the module
    (and with MODULES_REQUIRED the pod) instead of silently installing."""
    folder = modules_dir / "testmod"
    folder.mkdir()
    calls: list[list[str]] = []
    monkeypatch.setattr(installer, "_run", _fake_run_factory(calls))
    m = _manifest(**{"packages": ["leftpad"], "isolation": "in_process"})
    await install_module(folder, m)

    _prebuilt_on(monkeypatch)
    calls.clear()
    changed = _manifest(**{"packages": ["leftpad", "rightpad"], "isolation": "in_process"})
    with pytest.raises(ModulePrebuiltMismatch, match="Rebuild the image"):
        await install_module(folder, changed)
    with pytest.raises(ModulePrebuiltMismatch, match="force reinstall"):
        await install_module(folder, m, force=True)
    with pytest.raises(ModulePrebuiltMismatch):
        await install_module_deps_only(folder, m)

    assert calls == []


@pytest.mark.asyncio
async def test_prebuilt_scope_is_modules_dir_only(modules_dir: Path, monkeypatch) -> None:
    """Uploads live outside the image's modules dir and must still install (lite/VM)."""
    _prebuilt_on(monkeypatch)
    folder = get_settings().uploaded_modules_dir / "upmod"
    folder.mkdir(parents=True)
    calls: list[list[str]] = []
    monkeypatch.setattr(installer, "_run", _fake_run_factory(calls))
    m = _manifest(**{"packages": ["leftpad"], "isolation": "in_process"})

    site = await install_module(folder, m)

    assert site is not None
    assert any(c[:2] == ["uv", "venv"] for c in calls)
    assert (folder / ".installed-hash").exists()


def test_subprocess_stubs_carry_job_event_route_metadata() -> None:
    """The v1 'Sperre' is gone: a SubprocessModule rebuilds @route/@job/@on_event
    decorator metadata on its stubs so the loader binds them like an in_process
    module."""
    from mate.api.modules.subprocess_host import SubprocessModule
    from mate.sdk.decorators import get_event_sub, get_job_spec, get_route_spec

    class _DummyBridge:
        async def call_handler(self, *args, **kwargs):
            return None

    handlers_meta = [
        {
            "attr": "analyze",
            "route": {"method": "POST", "path": "/run", "name": None},
            "job": {
                "progress": True,
                "priority": 2,
                "cancellable": False,
                "result_url": None,
                "title": "Run",
                "subtitle": None,
            },
        },
        {
            "attr": "on_import",
            "on_event": {"topic": "log.imported"},
            "job": {
                "progress": False,
                "priority": 0,
                "cancellable": True,
                "result_url": None,
                "title": None,
                "subtitle": None,
            },
        },
    ]

    mod = SubprocessModule("testmod", handlers_meta, _DummyBridge())  # type: ignore[arg-type]

    route = get_route_spec(type(mod).analyze)
    assert route is not None and route.method == "POST" and route.path == "/run"
    job = get_job_spec(type(mod).analyze)
    assert job is not None
    assert job.progress is True and job.priority == 2 and job.cancellable is False
    assert job.title == "Run"

    sub = get_event_sub(type(mod).on_import)
    assert sub is not None and sub.topic == "log.imported"
    # A None title means the author used a callable; the loader falls back to a
    # static label, so the JobSpec is still attached.
    event_job = get_job_spec(type(mod).on_import)
    assert event_job is not None and event_job.title is None
