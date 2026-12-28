"""Where a result comes from: what `ResultCache` notes with an entry, and what
`GET /event-logs/{log_id}/modules/{module_id}/origin` says about it."""

from __future__ import annotations

import base64
import hashlib
import json
import subprocess
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest
from httpx import AsyncClient

from mate.api.auth.dependencies import CurrentUser, get_current_user
from mate.api.build import build_commit
from mate.api.ingest.storage import log_paths
from mate.api.modules import get_module_loader
from mate.api.modules.cache import (
    DataVersion,
    ResultCache,
    module_software,
    result_dir,
    software_versions,
)
from mate.api.modules.loader import LoadedModule
from mate.api.storage import sync

from .conftest import TEST_USER_ID
from .test_modules_loader import _seed_sample_log
from .test_sharing_module_scope import RECIPIENT, STRANGER, _seed

FILTER = [{"field": "activity", "op": "equals", "value": "register order"}]


def _cache(root: Path, revision: int, version: str | None, *, ai: bool = False) -> ResultCache:
    return ResultCache(
        "log",
        "mod",
        "user",
        root=root,
        data_version=DataVersion(revision, None),
        module_version=version,
        current_only=ai,
    )


@pytest.mark.asyncio
async def test_a_result_of_another_module_version_is_not_current(tmp_path: Path) -> None:
    await _cache(tmp_path, 3, "1.0.0").set("kpis", {"n": 1})
    assert await _cache(tmp_path, 3, "1.0.0").is_current("kpis")
    assert not await _cache(tmp_path, 3, "1.0.1").is_current("kpis")
    assert not await _cache(tmp_path, 4, "1.0.0").is_current("kpis")
    assert await _cache(tmp_path, 3, None).is_current("kpis")
    # What a user waited or paid for outlives an update, but not a change of the data.
    assert await _cache(tmp_path, 3, "1.0.1").is_current("kpis", since="1.0.0")
    assert not await _cache(tmp_path, 3, "1.0.2").is_current("kpis", since="1.0.1")
    assert not await _cache(tmp_path, 4, "1.0.1").is_current("kpis", since="1.0.0")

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


@pytest.mark.asyncio
async def test_a_result_from_before_the_stamps_is_of_an_unknown_older_version(
    tmp_path: Path,
) -> None:
    """An installation upgraded from a release without stamps: the performance page went on
    showing figures that a later version of the module corrected."""
    cache = _cache(tmp_path, 1, "1.0.5")
    await cache.set("kpis", {"n": 1})
    (cache.dir / "kpis.rev").unlink()
    assert not await cache.is_current("kpis")
    assert not await cache.is_current("kpis", since="1.0.0")
    assert await cache.is_current("kpis", since="0")  # what the module keeps from any version


@pytest.mark.asyncio
async def test_ai_reads_the_older_result_the_module_still_shows(tmp_path: Path) -> None:
    await _cache(tmp_path, 1, "1.1.0").set("run", {"n": 1})
    ai = _cache(tmp_path, 1, "1.1.1", ai=True)
    assert await ai.get("run") is None
    assert not await ai.exists("run")
    assert await ai.is_current("run", since="1.1.0")
    assert await ai.get("run") == {"n": 1}
    assert await ai.exists("run")

    # After a change of the data the module accepts nothing, so there is nothing to read.
    ai = _cache(tmp_path, 2, "1.1.1", ai=True)
    assert not await ai.is_current("run", since="1.1.0")
    assert await ai.get("run") is None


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
        asked = {"log_name": True, "filter_values": True}
        method = await client.get(f"{url}/method", params=asked)
        assert method.status_code == 200
        assert "shared-log" not in method.text and "register order" not in method.text
        body = method.json()
        assert (body["log"], body["settings"], body["results"]) == (None, None, [])
        _be(STRANGER)
        assert (await client.get(url)).status_code == 404
        assert (await client.get(f"{url}/method")).status_code == 404
    finally:
        app.dependency_overrides[get_current_user] = original


def test_recorded_settings_never_contain_a_secret_or_an_account_setting() -> None:
    from mate.api.modules.dataset_config import recorded_settings, unrecorded_settings
    from mate.sdk.manifest import Manifest

    dataset = {"scope": "dataset"}
    manifest = Manifest(
        id="m",
        name="m",
        version="1.0.0",
        category="other",
        config_schema={
            "type": "object",
            "properties": {
                "k": {"type": "integer", "default": 2, "ui": dataset},
                "threshold": {"type": "number", "ui": dataset},
                "api_key": {"type": "string", "ui": {**dataset, "widget": "secret"}},
                "token": {"type": "string", "ui": {**dataset, "widget": "password"}},
                "server": {"type": "string"},
            },
        },
    )
    config = {"threshold": 0.7, "api_key": "S1", "token": "S2", "server": "S3", "ai": {"key": "S4"}}
    assert recorded_settings(manifest, config) == {"k": 2, "threshold": 0.7}
    assert unrecorded_settings(manifest) == ["api_key", "server", "token"]


SETTINGS_SCHEMA = {
    "type": "object",
    "properties": {
        "k": {"type": "integer", "default": 2, "ui": {"scope": "dataset", "invalidates": False}},
        "server": {"type": "string", "ui": {"widget": "password"}},
    },
}


@pytest.mark.asyncio
async def test_the_method_names_the_settings_of_the_result_not_the_current_ones(
    client_with_sample_mod: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = client_with_sample_mod
    manifest = get_module_loader().loaded["sample_mod"].manifest
    monkeypatch.setattr(manifest, "config_schema", SETTINGS_SCHEMA)
    log_id = await _seed_sample_log(client)
    url = f"/api/v1/event-logs/{log_id}/modules/sample_mod/origin/method"

    async def method(**params: Any) -> dict[str, Any]:
        resp = await client.get(url, params=params)
        assert resp.status_code == 200, resp.text
        return resp.json()

    async def configure(k: int) -> None:
        resp = await client.put(
            f"/api/v1/modules/sample_mod/datasets/{log_id}/config", json={"overrides": {"k": k}}
        )
        assert resp.status_code == 200, resp.text

    empty = await method()
    assert (empty["computed"], empty["settings"]) == (None, {"k": 2})
    assert "Nothing is stored" in empty["text"]

    await configure(5)
    await client.get("/api/v1/modules/sample_mod/cached-count", params={"log_id": log_id})
    await configure(7)
    out = await method()
    assert out["settings"] == {"k": 5}
    assert [r["key"] for r in out["results"]] == ["count"]
    assert "Settings: k = 5." in out["text"]
    assert out["software"]["mate"] and out["software"]["pm4py"] in out["text"]
    assert out["software"]["commit"] == build_commit() and build_commit() in out["text"]
    assert any("server" in line for line in out["not_recorded"])

    # The file is recognisable, its name is not in it unless asked for.
    original = next(log_paths(log_id, TEST_USER_ID).root.glob("original.*"))
    assert out["log"]["sha256"] == hashlib.sha256(original.read_bytes()).hexdigest()
    name = (await _origin(client, log_id))["log_name"]
    assert out["log_name"] is None and name not in out["text"]
    named = await method(log_name=True)
    assert named["log_name"] == name and name in named["text"]

    # An older result without settings is not given the current ones.
    stamp = result_dir(TEST_USER_ID, log_id, "sample_mod") / "count.rev"
    old = json.loads(stamp.read_text())
    stamp.write_text(json.dumps({k: old[k] for k in ("revision", "module_version")}))
    before = await method()
    assert (before["settings"], before["software"]) == (None, None)
    assert "the module's settings" in before["not_recorded"]

    # The values of a filter only on request, the condition always.
    own = base64.b64encode(json.dumps({"filter": FILTER}).encode()).decode()
    for asked in (False, True):
        resp = await client.get(
            url, params={"filter_values": asked}, headers={"X-FF-Event-Filter": own}
        )
        assert "1 condition on activity" in resp.text or asked
        assert ("register order" in resp.text) is asked


def test_the_build_names_its_commit(monkeypatch: pytest.MonkeyPatch) -> None:
    """The image's build argument wins; a tag like "latest" is no commit; a checkout asks git."""
    commit = "0123456789abcdef0123456789abcdef01234567"
    for given, told in ((commit, commit), ("latest", "unknown"), ("", "unknown")):
        build_commit.cache_clear()
        monkeypatch.setenv("MATE_COMMIT", given)
        assert build_commit() == told
    monkeypatch.delenv("MATE_COMMIT")
    build_commit.cache_clear()
    head = subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=Path(__file__).parent, capture_output=True, text=True
    )
    assert head.returncode != 0 or build_commit().removesuffix("-dirty") == head.stdout.strip()


@pytest.mark.asyncio
async def test_a_route_that_needs_a_log_says_so(client_with_sample_mod: AsyncClient) -> None:
    base = "/api/v1/modules/sample_mod"
    missing = await client_with_sample_mod.get(f"{base}/count")
    assert missing.status_code == 422
    assert "log_id" in missing.json()["detail"]
    assert (await client_with_sample_mod.get(f"{base}/ping")).status_code == 200


def test_a_module_is_cited_with_its_own_libraries(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A subprocess module with pandas 2 was cited with the platform's pandas 3."""
    site = tmp_path / "lib" / "python3.13" / "site-packages"
    for name in ("pandas-2.2.2", "Some_Method-1.4", "not_asked_for-9.9"):
        (site / f"{name}.dist-info").mkdir(parents=True)
    (tmp_path / "pyvenv.cfg").write_text("home = /opt\nversion_info = 3.13.5\n")
    platform = software_versions()
    declared = ["pandas>=2,<3", "some-method @ git+https://example.org/x.git"]

    apart = module_software(site, declared, own_process=True)
    assert apart["python"] == "3.13.5"
    assert (apart["pandas"], apart["some-method"]) == ("2.2.2", "1.4")
    assert apart["commit"] == platform["commit"]
    assert "pm4py" not in apart and "not-asked-for" not in apart

    # In the API's process both copies can be the one that computed.
    shared = module_software(site, declared, own_process=False)
    assert shared["python"] == platform["python"]
    assert shared["pandas"] == platform["pandas"]
    assert shared["pandas (module's own)"] == "2.2.2"

    # An upload runs on the platform's packages with its own from `.deps` on top. It was cited
    # without pandas and without the packages it asked for.
    upload = tmp_path / "upload"
    monkeypatch.setattr("mate.api.modules.loader.is_sandboxed", lambda folder: folder == upload)
    (upload / ".deps" / "networkx-3.3.dist-info").mkdir(parents=True)
    python = SimpleNamespace(packages=["networkx==3.3"], isolation="subprocess")
    loaded = SimpleNamespace(
        discovered=SimpleNamespace(folder=upload),
        manifest=SimpleNamespace(
            dependencies=SimpleNamespace(python=python), runtime=SimpleNamespace(kind="python")
        ),
    )
    cited = LoadedModule.software.func(cast(LoadedModule, loaded))
    assert (cited["networkx"], cited["pandas"]) == ("3.3", platform["pandas"])


@pytest.mark.asyncio
async def test_only_an_edited_log_is_cited_as_edited(client_with_sample_mod: AsyncClient) -> None:
    """Every log with a committed filter was cited as "cells were edited", and a duplicate
    of an edited log as the unchanged file."""
    client = client_with_sample_mod
    log_id = await _seed_sample_log(client)
    base = "/api/v1/event-logs"

    async def edited(log: str) -> bool:
        out = (await client.get(f"{base}/{log}/modules/sample_mod/origin/method")).json()
        assert ("Cells were edited" in out["text"]) is out["log"]["edited"]
        return out["log"]["edited"]

    committed = await client.put(f"{base}/{log_id}/active-filter", json={"filter": FILTER})
    assert committed.status_code == 200, committed.text
    assert not await edited(log_id)

    patched = await client.patch(
        f"{base}/{log_id}/events/0", json={"field": "activity", "value": "something else"}
    )
    assert patched.status_code == 200, patched.text
    assert await edited(log_id)
    copy = (await client.post(f"{base}/{log_id}/duplicate")).json()["id"]
    assert await edited(copy)
