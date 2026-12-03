"""The model store: where models are listed, installed, loaded and deleted.

Images run read-only with several replicas, so the store moves to a shared volume via
``MATE_CV4CDD_MODEL_DIR``. Every entry point must follow it: a route that still used the
in-tree folder would upload into a read-only path (500) or list nothing, and detection
would report "no model" although one is installed.

The routes and the detection job run for real. Two things are replaced, both outside the
store contract: the ``.tar.zst`` codec (``zstandard`` lives in the module venv only, so the
archives here are plain tar) and the TensorFlow inference (``cv4cdd_core.run_detection``).
"""

from __future__ import annotations

import asyncio
import io
import sys
import tarfile
from pathlib import Path
from typing import Any

import pytest
from fastapi import HTTPException, UploadFile

from mate.sdk.testing import build_test_context, load_module, sample_log

MODULE_DIR = Path(__file__).resolve().parents[1]
ENV = "MATE_CV4CDD_MODEL_DIR"


@pytest.fixture(scope="module")
def cv4cdd() -> Any:
    return load_module(MODULE_DIR)


@pytest.fixture
def store(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, cv4cdd: Any) -> Path:
    root = tmp_path / "shared" / "cv4cdd-models"  # not created: the first upload must
    monkeypatch.setenv(ENV, str(root))
    mod = sys.modules[type(cv4cdd).__module__]

    def extract_plain_tar(archive: Path, dest: Path) -> None:
        with tarfile.open(archive) as tar:
            tar.extractall(dest, filter="data")

    monkeypatch.setattr(mod, "_extract_tar_zst", extract_plain_tar)
    return root


def _archive(marker: str) -> bytes:
    """A model archive the way they are published: the SavedModel wrapped in a folder."""
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as tar:
        for name, data in (("saved_model.pb", b"pb"), ("marker.txt", marker.encode())):
            info = tarfile.TarInfo(f"wrapped/{name}")
            info.size = len(data)
            tar.addfile(info, io.BytesIO(data))
    return buf.getvalue()


def _upload(data: bytes, filename: str = "winsim.tar.zst") -> UploadFile:
    return UploadFile(file=io.BytesIO(data), filename=filename)


def _in_tree_entries() -> set[str]:
    return {p.name for p in (MODULE_DIR / "model").iterdir()}


def test_model_root_env_override(cv4cdd: Any, store: Path) -> None:
    in_tree_before = _in_tree_entries()
    core = sys.modules[f"{type(cv4cdd).__module__}.cv4cdd_core"]
    loaded: list[Path] = []

    def fake_inference(*, model_path: Path, n_windows: int, **_: Any) -> dict[str, Any]:
        loaded.append(model_path)
        return {"drifts": [], "n_windows": n_windows, "overlay_png": b"", "similarity_png": b""}

    async def scenario() -> None:
        ctx = await build_test_context(sample_log(rows=200), module_id="cv4cdd")

        out = await cv4cdd.upload_model(ctx, _upload(_archive("a")))
        assert out["name"] == "winsim"
        assert (store / "winsim" / "saved_model.pb").is_file()
        assert [p.name for p in store.iterdir()] == ["winsim"]  # no staging left behind

        listed = await cv4cdd.list_models(ctx)
        assert [m["name"] for m in listed["models"]] == ["winsim"]
        assert listed["active"] == "winsim"

        # The load path: detection resolves the model inside the shared store.
        with pytest.MonkeyPatch.context() as mp:
            mp.setattr(core, "run_detection", fake_inference)
            await cv4cdd.detect(ctx)
        assert loaded == [store / "winsim"]

        assert await cv4cdd.delete_model(ctx, "winsim") == {"deleted": "winsim"}
        assert not (store / "winsim").exists()
        assert (await cv4cdd.list_models(ctx))["models"] == []

    asyncio.run(scenario())
    # The read-only image's module tree is never written.
    assert _in_tree_entries() == in_tree_before


def test_model_root_defaults_to_module_tree(cv4cdd: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    mod = sys.modules[type(cv4cdd).__module__]
    monkeypatch.delenv(ENV, raising=False)
    assert mod._model_root() == MODULE_DIR / "model"
    monkeypatch.setenv(ENV, "")  # an empty value from a manifest/overlay means "unset"
    assert mod._model_root() == MODULE_DIR / "model"


def test_concurrent_same_name_upload_conflicts(cv4cdd: Any, store: Path) -> None:
    # Two replicas (or two requests) both pass the "already exists?" check, then race
    # to install. The loser must get 409, not nest its files inside the winner's model.
    async def scenario() -> list[dict[str, Any] | BaseException]:
        ctx = await build_test_context(sample_log(rows=50), module_id="cv4cdd")
        return await asyncio.gather(
            cv4cdd.upload_model(ctx, _upload(_archive("first"))),
            cv4cdd.upload_model(ctx, _upload(_archive("second"))),
            return_exceptions=True,
        )

    results = asyncio.run(scenario())
    ok = [r for r in results if isinstance(r, dict)]
    conflicts = [r for r in results if isinstance(r, HTTPException) and r.status_code == 409]
    assert len(ok) == 1 and len(conflicts) == 1, results

    model = store / "winsim"
    assert sorted(p.name for p in model.iterdir()) == ["marker.txt", "saved_model.pb"]
    winner = "first" if results[0] is ok[0] else "second"
    assert (model / "marker.txt").read_text() == winner
    assert [p.name for p in store.iterdir()] == ["winsim"]
