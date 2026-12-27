"""Where a result comes from: what `ResultCache` notes with an entry, and what
`GET /event-logs/{log_id}/modules/{module_id}/origin` says about it."""

from __future__ import annotations

import base64
import json
from pathlib import Path
from typing import Any

import pytest
from httpx import AsyncClient

from mate.api.auth.dependencies import CurrentUser, get_current_user
from mate.api.modules import get_module_loader
from mate.api.modules.cache import DataVersion, ResultCache, result_dir
from mate.api.storage import sync

from .conftest import TEST_USER_ID
from .test_modules_loader import _seed_sample_log
from .test_sharing_module_scope import RECIPIENT, STRANGER, _seed

FILTER = [{"field": "activity", "op": "equals", "value": "register order"}]


def _cache(root: Path, revision: int, version: str | None) -> ResultCache:
    data = DataVersion(revision, None)
    return ResultCache("log", "mod", "user", root=root, data_version=data, module_version=version)


@pytest.mark.asyncio
async def test_a_result_of_another_module_version_is_not_current(tmp_path: Path) -> None:
    await _cache(tmp_path, 3, "1.0.0").set("kpis", {"n": 1})
    assert await _cache(tmp_path, 3, "1.0.0").is_current("kpis")
    assert not await _cache(tmp_path, 3, "1.0.1").is_current("kpis")
    assert not await _cache(tmp_path, 4, "1.0.0").is_current("kpis")
    assert await _cache(tmp_path, 3, None).is_current("kpis")

    # A run that started before the data changed neither replaces nor deletes the newer one.
    await _cache(tmp_path, 2, "1.0.0").set("kpis", {"n": 0})
    await _cache(tmp_path, 2, "1.0.0").delete("kpis")
    assert await _cache(tmp_path, 3, "1.0.0").get("kpis") == {"n": 1}


@pytest.mark.asyncio
async def test_stamps_from_before_versions_were_recorded_still_count(tmp_path: Path) -> None:
    cache = _cache(tmp_path, 5, "2.0.0")
    await cache.set("kpis", {"n": 1})
    stamp = cache.dir / "kpis.rev"
    for text, current in (("5", True), ("4", False), ("-1", False), ("", False), ("{}", False)):
        stamp.write_text(text)
        assert await cache.is_current("kpis") is current, text


async def _origin(client: AsyncClient, log_id: str, **headers: str) -> dict[str, Any]:
    url = f"/api/v1/event-logs/{log_id}/modules/sample_mod/origin"
    resp = await client.get(url, headers=headers)
    assert resp.status_code == 200, resp.text
    return resp.json()


@pytest.mark.asyncio
async def test_origin_follows_the_stored_result_not_the_current_state(
    client_with_sample_mod: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = client_with_sample_mod
    log_id = await _seed_sample_log(client)
    before = await _origin(client, log_id)
    assert before["computed"] is None
    assert not result_dir(TEST_USER_ID, log_id, "sample_mod").exists()  # reading leaves no trace

    route = "/api/v1/modules/sample_mod/cached-count"
    assert (await client.get(route, params={"log_id": log_id})).status_code == 200
    first = await _origin(client, log_id)
    version = first["module_version"]
    assert first["computed"]["module_version"] == version
    assert first["computed"]["data_revision"] == first["data_revision"]
    assert first["computed"]["first_at"] == first["computed"]["last_at"] is not None
    assert (first["filter_active"], first["filter_recorded"]) == (False, True)

    # A result without a stamp: certain only as long as the log never changed.
    stamps = list(result_dir(TEST_USER_ID, log_id, "sample_mod").glob("*.rev"))
    kept = {p: p.read_text() for p in stamps}
    for p in stamps:
        p.unlink()
    unstamped = await _origin(client, log_id)
    assert unstamped["computed"]["data_revision"] is None
    assert unstamped["filter_recorded"] is True
    for p, text in kept.items():
        p.write_text(text)

    # An update of the module does not relabel what the old version computed.
    monkeypatch.setattr(get_module_loader().loaded["sample_mod"].manifest, "version", "9.9.9")
    updated = await _origin(client, log_id)
    assert updated["module_version"].startswith("9.9.9")
    assert updated["computed"]["module_version"] == version

    # Neither does a filter committed afterwards.
    committed = await client.put(
        f"/api/v1/event-logs/{log_id}/active-filter", json={"filter": FILTER}
    )
    assert committed.status_code == 200
    after = await _origin(client, log_id)
    assert after["data_revision"] == after["computed"]["data_revision"] + 1
    assert after["filter"] == FILTER
    assert after["filter_recorded"] is False

    # A dashboard's own filter has its own results.
    own = base64.b64encode(json.dumps({"filter": FILTER}).encode()).decode()
    assert (await _origin(client, log_id, **{"X-FF-Event-Filter": own}))["computed"] is None


@pytest.mark.parametrize("remote", [False, True])
def test_asking_for_the_origin_creates_no_folder_in_s3_mode(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, remote: bool
) -> None:
    fetched: list[Path] = []

    def download(_key: str, dest: Path, **_kw: object) -> int:
        fetched.append(dest)
        return 1

    monkeypatch.setattr(sync, "is_s3", lambda: True)
    monkeypatch.setattr(sync, "rel_key", lambda d: d.name)
    monkeypatch.setattr(sync, "_hydrated", set[str]())
    monkeypatch.setattr(sync.s3, "prefix_nonempty", lambda _key: remote)
    monkeypatch.setattr(sync.s3, "download_prefix", download)
    folder = tmp_path / "variant"
    sync.hydrate_existing_sync(folder)
    assert (folder.exists(), bool(fetched), bool(sync._hydrated)) == (remote, remote, remote)


@pytest.mark.asyncio
async def test_a_share_shows_the_origin_without_naming_the_log(
    client_with_sample_mod: AsyncClient,
) -> None:
    from mate.api.db.engine import get_sessionmaker
    from mate.api.db.models import EventLog

    client = client_with_sample_mod
    log_id = await _seed("sample_mod")
    async with get_sessionmaker()() as session:
        (await session.get_one(EventLog, log_id)).active_filter = FILTER
        await session.commit()
    app = client._transport.app  # type: ignore[attr-defined]
    original = app.dependency_overrides[get_current_user]
    url = f"/api/v1/event-logs/{log_id}/modules/sample_mod/origin"

    def _be(user_id: str) -> None:
        user = CurrentUser(
            id=user_id, email="x@m.local", preferred_username="x", name="x", roles=("user",)
        )
        app.dependency_overrides[get_current_user] = lambda: user

    try:
        _be(RECIPIENT)
        seen = (await client.get(url)).json()
        assert (seen["log_name"], seen["filter"], seen["filter_active"]) == (None, None, True)
        assert "shared-log" not in json.dumps(seen)
        assert "register order" not in json.dumps(seen)
        _be(STRANGER)
        assert (await client.get(url)).status_code == 404
    finally:
        app.dependency_overrides[get_current_user] = original


@pytest.mark.asyncio
async def test_a_route_that_needs_a_log_says_so(client_with_sample_mod: AsyncClient) -> None:
    base = "/api/v1/modules/sample_mod"
    missing = await client_with_sample_mod.get(f"{base}/count")
    assert missing.status_code == 422
    assert "log_id" in missing.json()["detail"]
    assert (await client_with_sample_mod.get(f"{base}/ping")).status_code == 200
