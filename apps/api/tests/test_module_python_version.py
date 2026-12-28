"""Per-module Python-version handling (installer pinning + validation) and the
subprocess job/event metadata round-trip.

These are pure unit tests - they mock `installer._run` so no real `uv` runs, and
exercise `SubprocessModule._install_stubs` directly so no worker is spawned. The
end-to-end subprocess path (real venv + worker + DataFrame materialise) is left
to a manual/Docker smoke test since it needs uv and a real event log.
"""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path

import pytest
from packaging.specifiers import InvalidSpecifier

from mate.api.modules import installer
from mate.api.modules.installer import ModuleInstallError, host_satisfies, install_module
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
    ok_none, host = host_satisfies(None)
    assert ok_none is True
    assert host.startswith(f"{sys.version_info.major}.{sys.version_info.minor}")
    # A spec that includes the running interpreter passes; one that excludes it fails.
    assert host_satisfies(f">={host}")[0] is True
    assert host_satisfies(f"<{host}")[0] is False
    # Malformed specifier surfaces as InvalidSpecifier (caller maps to a clear error).
    with pytest.raises(InvalidSpecifier):
        host_satisfies(">=not-a-version")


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
    # `ctx.event_log.pandas()` failed with "No module named 'pyarrow'" on the first call.
    assert '"pyarrow' in pyproject
    # The SDK is installed into the worker venv so the worker can import
    # mate.sdk (+ its deps) under its own interpreter.
    assert any("module-sdk-py" in part for c in calls for part in c)
    # subprocess cache key is not host-salted.
    assert ":" not in (tmp_path / ".installed-hash").read_text().strip()


@pytest.mark.asyncio
async def test_missing_packages_are_noted_until_an_install_works(
    tmp_path: Path, monkeypatch
) -> None:
    """An in_process module starts without them, and only the log said why it then failed."""
    m = _manifest(packages=["foo"])

    async def no_network(_cmd: list[str]) -> tuple[int, str]:
        return 1, "no route to host"

    monkeypatch.setattr(installer, "_run", no_network)
    assert await install_module(tmp_path, m) is None
    assert "no route to host" in installer.install_problems[m.id]

    monkeypatch.setattr(installer, "_run", _fake_run_factory([]))
    await install_module(tmp_path, m)
    assert m.id not in installer.install_problems


@pytest.mark.asyncio
async def test_a_changed_dependency_reaches_the_install(tmp_path: Path, monkeypatch) -> None:
    """`uv` installs what `pyproject.toml` says. The file written for the first install used to
    stay, so a package added to the manifest later was reported as installed and was missing."""
    monkeypatch.setattr(installer, "_run", _fake_run_factory([]))
    pyproject = tmp_path / "pyproject.toml"

    await install_module(tmp_path, _manifest(packages=["foo==1"], isolation="subprocess"))
    await install_module(tmp_path, _manifest(packages=["foo==2", "bar"], isolation="subprocess"))
    assert '"foo==2"' in pyproject.read_text()
    assert '"bar"' in pyproject.read_text()
    assert "foo==1" not in pyproject.read_text()

    # The author's own file is theirs.
    pyproject.write_text("[project]\nname = 'mine'\n")
    await install_module(tmp_path, _manifest(packages=["foo==3"], isolation="subprocess"))
    assert pyproject.read_text() == "[project]\nname = 'mine'\n"


@pytest.mark.asyncio
async def test_a_kept_venv_gets_the_new_sdk(tmp_path: Path, monkeypatch) -> None:
    """The platform checks a manifest's `sdk` range against its own SDK, so the worker must
    not go on with the copy from before the platform update."""
    calls: list[list[str]] = []
    monkeypatch.setattr(installer, "_run", _fake_run_factory(calls))
    m = _manifest(packages=["foo"], isolation="subprocess")
    site = await install_module(tmp_path, m)
    assert site is not None
    (site / "mate" / "sdk").mkdir(parents=True)
    stamp = tmp_path / ".venv" / ".mate-sdk"
    assert stamp.exists()

    calls.clear()
    assert await install_module(tmp_path, m) == site
    assert calls == []

    # Same version number, other source: what a platform update between two SDK releases brings.
    monkeypatch.setattr(installer, "_sdk_fingerprint", lambda: "newer")
    assert await install_module(tmp_path, m) == site
    assert calls == [installer._sdk_install_command(tmp_path / ".venv")]
    calls.clear()
    assert await install_module(tmp_path, m) == site
    assert calls == []

    # A venv from before the stamp existed is brought up to date once.
    stamp.unlink()
    assert await install_module(tmp_path, m) == site
    assert len(calls) == 1


@pytest.mark.asyncio
async def test_the_new_sdk_reaches_a_kept_venv_without_network(tmp_path: Path, monkeypatch) -> None:
    """uv needs the network to build the SDK. An upgrade on a server without it left the worker
    on the old copy, and the module did not start."""
    monkeypatch.setattr(installer, "_run", _fake_run_factory([]))
    m = _manifest(packages=["foo"], isolation="subprocess")
    site = await install_module(tmp_path, m)
    assert site is not None
    (site / "mate" / "sdk").mkdir(parents=True)
    (site / "mate" / "sdk" / "decorators.py").write_text("old = True\n")
    stamp = tmp_path / ".venv" / ".mate-sdk"
    stamp.write_text("older")

    async def offline(cmd: list[str]) -> tuple[int, str]:
        return 1, "error: Failed to fetch"

    monkeypatch.setattr(installer, "_run", offline)
    assert await install_module(tmp_path, m) == site
    current = installer._sdk_project_root() / "src" / "mate" / "sdk" / "decorators.py"
    assert (site / "mate" / "sdk" / "decorators.py").read_text() == current.read_text()
    assert stamp.read_text() == "older"  # the next start tries the real installation again


@pytest.mark.asyncio
@pytest.mark.parametrize("isolation", ["in_process", "subprocess"])
async def test_a_failed_rebuild_is_repeated_at_the_next_start(
    tmp_path: Path, monkeypatch, isolation: str
) -> None:
    """The hash of the earlier installation used to stay, so the half-built venv passed as
    finished and the module stayed broken after the network was back."""
    works = _fake_run_factory([])
    monkeypatch.setattr(installer, "_run", works)
    m = _manifest(packages=["foo"], isolation=isolation)
    assert await install_module(tmp_path, m) is not None
    (tmp_path / ".venv" / "bin" / "python3").unlink()  # its interpreter is gone

    async def no_packages(cmd: list[str]) -> tuple[int, str]:
        return (1, "no route to host") if "install" in cmd else await works(cmd)

    monkeypatch.setattr(installer, "_run", no_packages)
    if isolation == "subprocess":
        with pytest.raises(ModuleInstallError, match="no route to host"):
            await install_module(tmp_path, m)
    else:
        assert await install_module(tmp_path, m) is None

    calls: list[list[str]] = []
    monkeypatch.setattr(installer, "_run", _fake_run_factory(calls))
    assert await install_module(tmp_path, m) is not None
    assert any("install" in c for c in calls)


@pytest.mark.asyncio
async def test_the_authors_changed_requirements_are_installed(tmp_path: Path, monkeypatch) -> None:
    """uv installs what the author's `pyproject.toml` lists, so the manifest alone does not say
    whether the venv is current."""
    calls: list[list[str]] = []
    monkeypatch.setattr(installer, "_run", _fake_run_factory(calls))
    pyproject = tmp_path / "pyproject.toml"
    m = _manifest(packages=["foo"], isolation="in_process")

    pyproject.write_text('[project]\nversion = "1"\ndependencies = ["foo==1"]\n')
    await install_module(tmp_path, m)
    (tmp_path / ".venv" / ".mate-requires").unlink()  # from before the stamp: kept, not rebuilt
    calls.clear()
    await install_module(tmp_path, m)
    pyproject.write_text('[project]\nversion = "2"\ndependencies = ["foo==1"]\n')
    await install_module(tmp_path, m)
    assert calls == []

    pyproject.write_text('[project]\nversion = "2"\ndependencies = ["foo==2"]\n')
    await install_module(tmp_path, m)
    assert any("install" in c for c in calls)


# A build backend without requirements: the real uv installs the module without network.
_BACKEND = """
import zipfile

def build_wheel(wheel_directory, config_settings=None, metadata_directory=None):
    name = "tiny-1-py3-none-any.whl"
    with zipfile.ZipFile(f"{wheel_directory}/{name}", "w") as wheel:
        wheel.writestr("tiny.py", "answer = 42")
        wheel.writestr("tiny-1.dist-info/METADATA", "Metadata-Version: 2.1\\nName: tiny\\nVersion: 1\\n")
        wheel.writestr("tiny-1.dist-info/WHEEL", "Wheel-Version: 1.0\\nRoot-Is-Purelib: true\\nTag: py3-none-any\\n")
        wheel.writestr("tiny-1.dist-info/RECORD", "")
    return name
"""


def _author_pyproject(dependencies: str) -> str:
    return (
        '[build-system]\nrequires = []\nbuild-backend = "backend"\nbackend-path = ["."]\n'
        f'[project]\nname = "tiny"\nversion = "1"\ndependencies = [{dependencies}]\n'
    )


@pytest.mark.asyncio
async def test_the_old_venv_stays_when_the_new_one_cannot_be_built(tmp_path: Path) -> None:
    """Real uv, real failure. The working venv used to be deleted first, so a module whose
    dependencies had changed was down until a later start found the network again."""
    (tmp_path / "backend.py").write_text(_BACKEND)
    pyproject = tmp_path / "pyproject.toml"
    m = _manifest(isolation="in_process")

    async def answer() -> str:
        python = str(tmp_path / ".venv" / "bin" / "python3")
        return (await installer.run_command([python, "-c", "import tiny; print(tiny.answer)"]))[1]

    pyproject.write_text(_author_pyproject(""))
    site = await install_module(tmp_path, m)
    assert await answer() == "42\n"

    pyproject.write_text(_author_pyproject('"gone @ file:///does/not/exist-1-py3-none-any.whl"'))
    for _ in range(2):  # the second start finds what the first failure left
        assert await install_module(tmp_path, m) == site
        assert await answer() == "42\n"
        assert not (tmp_path / ".installed-hash").exists()  # so the next start tries again
        assert not (tmp_path / ".previous").exists()

    # The process ends in the middle of a build.
    (tmp_path / ".previous").mkdir()
    (tmp_path / ".venv").rename(tmp_path / ".previous" / ".venv")
    (tmp_path / ".venv").mkdir()
    assert await install_module(tmp_path, m) == site
    assert await answer() == "42\n"

    pyproject.write_text(_author_pyproject("").replace('"1"', '"2"'))
    assert await install_module(tmp_path, m) == site
    assert (tmp_path / ".installed-hash").exists()
    assert not (tmp_path / ".previous").exists()


@pytest.mark.asyncio
async def test_a_cancelled_build_brings_the_old_venv_back(tmp_path: Path, monkeypatch) -> None:
    works = _fake_run_factory([])
    monkeypatch.setattr(installer, "_run", works)
    await install_module(tmp_path, _manifest(packages=["foo==1"], isolation="in_process"))
    (tmp_path / ".venv" / "old").touch()

    async def hangs(cmd: list[str]) -> tuple[int, str]:
        await works(cmd)
        await asyncio.Event().wait()
        raise AssertionError

    monkeypatch.setattr(installer, "_run", hangs)
    changed = _manifest(packages=["foo==2"], isolation="in_process")
    with pytest.raises(TimeoutError):
        async with asyncio.timeout(0.05):
            await install_module(tmp_path, changed)
    assert (tmp_path / ".venv" / "old").exists()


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
