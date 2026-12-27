"""Every account runs the models in the shared folder, and a SavedModel can hold operations
that read and write files. So a normal account must neither add nor delete one."""

from __future__ import annotations

import asyncio
import io
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi import HTTPException, UploadFile
from modules.cv4cdd import module


@pytest.mark.parametrize("action", ["upload", "delete"])
def test_only_an_administrator_changes_the_shared_models(
    action: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(module, "MODEL_ROOT", tmp_path)
    (tmp_path / "shared").mkdir()
    (tmp_path / "shared" / "saved_model.pb").write_bytes(b"x")
    ctx: Any = SimpleNamespace(is_admin=False)
    cv4cdd = module.Cv4cddModule()
    call = {
        "upload": lambda: cv4cdd.upload_model(
            ctx, UploadFile(io.BytesIO(b"x"), filename="mine.tar.zst")
        ),
        "delete": lambda: cv4cdd.delete_model(ctx, "shared"),
    }[action]
    with pytest.raises(HTTPException) as refused:
        asyncio.run(call())
    assert refused.value.status_code == 403
    assert [p.name for p in tmp_path.iterdir()] == ["shared"]
