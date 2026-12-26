"""MODULE_UPLOAD_ENABLED switches the in-platform module upload off.

It is off by default, and stays off where there is no sandbox to run uploaded code in.
"""

from __future__ import annotations

from collections.abc import Iterator

import pytest
from httpx import AsyncClient


def _set(monkeypatch: pytest.MonkeyPatch, value: str) -> None:
    from mate.api import config as cfg

    monkeypatch.setenv("MODULE_UPLOAD_ENABLED", value)
    cfg.get_settings.cache_clear()


@pytest.fixture
def _restore_settings() -> Iterator[None]:
    yield
    from mate.api import config as cfg

    cfg.get_settings.cache_clear()


def test_upload_is_off_by_default(monkeypatch: pytest.MonkeyPatch, _restore_settings: None) -> None:
    from mate.api.config import Settings

    monkeypatch.delenv("MODULE_UPLOAD_ENABLED", raising=False)
    assert Settings().module_upload_enabled is False


@pytest.mark.asyncio
async def test_disabled_upload_is_refused(
    client: AsyncClient, monkeypatch: pytest.MonkeyPatch, _restore_settings: None
) -> None:
    _set(monkeypatch, "false")

    status = await client.get("/api/v1/modules/install/status")
    assert status.status_code == 200
    body = status.json()
    assert body["enabled"] is False
    assert "pull request" in body["detail"]

    resp = await client.post(
        "/api/v1/modules/install",
        files={"file": ("evil.zip", b"PK\x05\x06" + b"\x00" * 18, "application/zip")},
    )
    assert resp.status_code == 403, resp.text
    assert "turned off" in resp.json()["detail"]


@pytest.mark.asyncio
async def test_enabled_status(
    client: AsyncClient, monkeypatch: pytest.MonkeyPatch, _restore_settings: None
) -> None:
    _set(monkeypatch, "true")
    body = (await client.get("/api/v1/modules/install/status")).json()
    assert body["enabled"] is True
    assert "without the sandbox container" in body["detail"]


@pytest.mark.asyncio
async def test_production_without_a_sandbox_refuses_uploads(
    client: AsyncClient, monkeypatch: pytest.MonkeyPatch, _restore_settings: None
) -> None:
    """The switch alone must never put unreviewed code next to the platform's data."""
    from mate.api.modules import sandbox

    monkeypatch.setattr(sandbox, "ALLOW_PROCESS_OUTSIDE_DEV", False)
    monkeypatch.setenv("MODULE_SANDBOX_DIR", "")  # as compose passes an unset variable
    _set(monkeypatch, "true")
    assert (await client.get("/api/v1/modules/install/status")).json()["enabled"] is False
    resp = await client.post("/api/v1/modules/install", files={"file": ("x.zip", b"PK")})
    assert resp.status_code == 403


_LEFTOVER_MANIFEST = (
    "id: leftover_upload\nname: Leftover\nversion: 0.0.1\ncategory: foundation\n"
    "requirements:\n  event_log:\n    required_columns: [case_id, activity, timestamp]\n"
    "    min_events: 1\n    min_cases: 1\n"
    "provides: []\nconsumes: []\n"
    "dependencies:\n  python:\n    inherit: []\n    isolation: in_process\n"
)
_LEFTOVER_MODULE = (
    'from mate.sdk import Module\n\nclass LeftoverModule(Module):\n    id = "leftover_upload"\n'
)


@pytest.mark.asyncio
@pytest.mark.parametrize("enabled", [False, True])
async def test_earlier_uploads_load_only_while_upload_is_on(
    enabled: bool, monkeypatch: pytest.MonkeyPatch, _restore_settings: None
) -> None:
    """A module uploaded while the switch was on must not load once it is off (and
    comes back on)."""
    import shutil

    from mate.api.config import get_settings
    from mate.api.main import create_app
    from mate.api.modules.loader import get_module_loader

    from .guide_text import GUIDE_FILENAME, minimal_guide

    _set(monkeypatch, "true" if enabled else "false")
    folder = get_settings().uploaded_modules_dir / "leftover_upload"
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "manifest.yaml").write_text(_LEFTOVER_MANIFEST)
    (folder / "module.py").write_text(_LEFTOVER_MODULE)
    (folder / GUIDE_FILENAME).write_text(minimal_guide("Leftover"))
    try:
        app = create_app()
        async with app.router.lifespan_context(app):
            assert ("leftover_upload" in get_module_loader().loaded) is enabled
    finally:
        shutil.rmtree(folder, ignore_errors=True)
