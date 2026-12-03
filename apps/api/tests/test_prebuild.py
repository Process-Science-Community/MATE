"""Prebuild CLI (image build) and the MODULES_REQUIRED startup gate (HA I2).

Everything runs the real installer, runtimes, loader and lifespan. The only
fakes sit at process boundaries: the package index is a local wheel directory
(uv runs offline), the module project is built by an in-tree PEP 517 backend
(no hatchling download), and the `java -version` probe reports a JRE so the
JVM case runs on machines without Java.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import os
import shutil
import zipfile
from collections.abc import Iterator
from pathlib import Path

import pytest
from fastapi import HTTPException

from mate.api.config import get_settings
from mate.api.modules.loader import ModulesRequiredError, get_module_loader
from mate.api.modules.prebuild import main, prebuild_all, verify_all, write_index
from mate.api.modules.runtimes.jvm import JvmRuntime

FIXTURES = Path(__file__).parent / "fixtures" / "modules"


@pytest.fixture
def _settings_cache_reset() -> Iterator[None]:
    """Set up before `monkeypatch`, so torn down after it: no later test sees
    this test's MODULES_* env through the cached Settings."""
    yield
    get_settings.cache_clear()


def _record(name: str, data: bytes) -> str:
    digest = base64.urlsafe_b64encode(hashlib.sha256(data).digest()).rstrip(b"=").decode()
    return f"{name},sha256={digest},{len(data)}"


def _write_wheel(path: Path, files: dict[str, bytes], dist: str) -> None:
    """A minimal valid py3-none-any wheel (METADATA/WHEEL/RECORD + *files*)."""
    rows = [_record(n, d) for n, d in files.items()] + [f"{dist}/RECORD,,"]
    with zipfile.ZipFile(path, "w") as zf:
        for name, data in files.items():
            zf.writestr(name, data)
        zf.writestr(f"{dist}/RECORD", "\n".join(rows) + "\n")


def _wheel_files(name: str, version: str, requires: str = "") -> dict[str, bytes]:
    dist = f"{name}-{version}.dist-info"
    meta = f"Metadata-Version: 2.1\nName: {name}\nVersion: {version}\n{requires}"
    return {
        f"{dist}/METADATA": meta.encode(),
        f"{dist}/WHEEL": b"Wheel-Version: 1.0\nGenerator: test\nRoot-Is-Purelib: true\n"
        b"Tag: py3-none-any\n",
    }


# In-tree PEP 517 backend for the fixture module's own project: a metadata-only
# wheel that depends on `tinydep`, built without downloading a build backend.
_PROJECT_FILES = _wheel_files("ff_mod_vmod", "0.1.0", "Requires-Dist: tinydep\n")
_BACKEND = f"""
import base64, hashlib, zipfile

_FILES = {_PROJECT_FILES!r}


def build_wheel(wheel_directory, config_settings=None, metadata_directory=None):
    dist = "ff_mod_vmod-0.1.0.dist-info"
    rows = []
    for name, data in _FILES.items():
        digest = base64.urlsafe_b64encode(hashlib.sha256(data).digest()).rstrip(b"=").decode()
        rows.append(f"{{name}},sha256={{digest}},{{len(data)}}")
    rows.append(f"{{dist}}/RECORD,,")
    filename = "ff_mod_vmod-0.1.0-py3-none-any.whl"
    with zipfile.ZipFile(f"{{wheel_directory}}/{{filename}}", "w") as zf:
        for name, data in _FILES.items():
            zf.writestr(name, data)
        zf.writestr(f"{{dist}}/RECORD", "\\n".join(rows) + "\\n")
    return filename
"""


def _python_module(root: Path, mod_id: str, body: str, *, packages: list[str]) -> Path:
    folder = root / mod_id
    folder.mkdir(parents=True)
    deps = json.dumps({"packages": packages, "isolation": "in_process"})
    (folder / "manifest.yaml").write_text(
        f"id: {mod_id}\nname: {mod_id}\nversion: 0.1.0\ncategory: other\n"
        f"dependencies:\n  python: {deps}\n"
    )
    (folder / "module.py").write_text(
        f"{body}\nfrom mate.sdk import Module\n\n\nclass M(Module):\n    id = {mod_id!r}\n"
    )
    return folder


def _tree_state(root: Path) -> dict[str, tuple[int, int]]:
    state: dict[str, tuple[int, int]] = {}
    for dirpath, dirnames, filenames in os.walk(root):
        for name in [*dirnames, *filenames]:
            st = (Path(dirpath) / name).lstat()
            state[str(Path(dirpath) / name)] = (st.st_mtime_ns, st.st_size)
    return state


def test_prebuild_then_verify_roundtrip(
    _settings_cache_reset: None, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """What the image build bakes is exactly what the runtime accepts: a module
    built by `prebuild_all` and indexed by `write_index` passes `verify_all`
    (prebuilt mode, with imports), and verifying writes nothing, so it is safe
    on the image's read-only root filesystem."""
    wheels = tmp_path / "wheels"
    wheels.mkdir()
    _write_wheel(
        wheels / "tinydep-1.0-py3-none-any.whl",
        {**_wheel_files("tinydep", "1.0"), "tinydep/__init__.py": b"VALUE = 42\n"},
        "tinydep-1.0.dist-info",
    )
    monkeypatch.setenv("UV_OFFLINE", "1")
    monkeypatch.setenv("UV_NO_INDEX", "1")
    monkeypatch.setenv("UV_FIND_LINKS", str(wheels))
    monkeypatch.setenv("UV_CACHE_DIR", str(tmp_path / "uv-cache"))
    # Process boundary: report a JRE instead of running `java -version`.
    monkeypatch.setattr(JvmRuntime, "_probe", lambda self: (True, "test JRE 21", 21))

    root = tmp_path / "modules"
    vmod = _python_module(
        root, "vmod", "import tinydep\nassert tinydep.VALUE == 42", packages=["tinydep"]
    )
    (vmod / "_backend.py").write_text(_BACKEND)
    (vmod / "pyproject.toml").write_text(
        '[build-system]\nrequires = []\nbuild-backend = "_backend"\nbackend-path = ["."]\n\n'
        '[project]\nname = "ff-mod-vmod"\nversion = "0.1.0"\ndependencies = ["tinydep"]\n'
    )
    jmod = root / "jmod"
    (jmod / "dist").mkdir(parents=True)
    (jmod / "manifest.yaml").write_text(
        "id: jmod\nname: jmod\nversion: 0.1.0\ncategory: other\n"
        "runtime: {kind: jvm, jar: dist/mod.jar, requires-java: 17}\n"
    )
    with zipfile.ZipFile(jmod / "dist" / "mod.jar", "w") as zf:
        zf.writestr("META-INF/MANIFEST.MF", "Manifest-Version: 1.0\nMain-Class: mate.Main\n")

    results = asyncio.run(prebuild_all(root))

    by_id = {r.module_id: r for r in results}
    assert set(by_id) == {"vmod", "jmod"}
    assert all(r.ok for r in results), [r.error for r in results if not r.ok]
    assert by_id["vmod"].venv and by_id["vmod"].isolation == "in_process"
    assert by_id["vmod"].installed_hash == (vmod / ".installed-hash").read_text().strip()
    assert (by_id["jmod"].runtime, by_id["jmod"].venv) == ("jvm", False)

    index = root / ".prebuilt-index.json"
    write_index(index, results, build_sha="0" * 40)
    data = json.loads(index.read_text())
    assert data["schema"] == 1 and data["build_sha"] == "0" * 40
    assert data["modules"]["vmod"]["installed_hash"] == by_id["vmod"].installed_hash

    before = _tree_state(root)
    verified = verify_all(root, index, do_import=True)

    assert sorted(r.module_id for r in verified) == ["jmod", "vmod"]
    assert all(r.ok for r in verified), [r.error for r in verified if not r.ok]
    assert _tree_state(root) == before


def test_prebuild_fails_on_broken_module(
    _settings_cache_reset: None, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A module whose import fails breaks the image build (exit 1, no index),
    so the failure surfaces in CI instead of in a pod. `--allow-fail` is the
    explicit, per-id escape hatch: the build passes and the module is left out
    of the index (so MODULES_REQUIRED=* does not require it)."""
    root = tmp_path / "modules"
    _python_module(root, "good", "", packages=[])
    _python_module(root, "broken", 'raise ImportError("broken on purpose")', packages=[])
    index = tmp_path / "index.json"
    argv = ["--modules-dir", str(root), "--index", str(index)]

    assert main(argv) == 1
    assert not index.exists()
    assert "broken on purpose" in capsys.readouterr().err

    assert main([*argv, "--allow-fail", "broken"]) == 0
    assert set(json.loads(index.read_text())["modules"]) == {"good"}


async def test_required_module_failure_aborts_startup(
    _settings_cache_reset: None, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """MODULES_REQUIRED turns a module that fails to load from a logged skip
    into a failed startup, so a broken image never becomes Ready. A module
    that is not required may still fail without stopping the boot."""
    from mate.api.main import create_app

    root = tmp_path / "modules"
    shutil.copytree(FIXTURES / "sample_mod", root / "sample_mod")
    _python_module(root, "broken", 'raise ImportError("broken on purpose")', packages=[])
    monkeypatch.setenv("MODULES_DIR", str(root))

    monkeypatch.setenv("MODULES_REQUIRED", "sample_mod")
    get_settings.cache_clear()
    app = create_app()
    async with app.router.lifespan_context(app):
        loader = get_module_loader()
        assert "sample_mod" in loader.loaded
        assert "broken" in loader.load_errors

    monkeypatch.setenv("MODULES_REQUIRED", "*")
    get_settings.cache_clear()
    app = create_app()
    with pytest.raises(ModulesRequiredError, match="broken: ImportError: broken on purpose"):
        async with app.router.lifespan_context(app):
            pass
    # The aborted boot stopped what it had started.
    with pytest.raises(HTTPException):
        get_module_loader()
