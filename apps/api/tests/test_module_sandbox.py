"""Uploaded modules: scanned, sandboxed, private until an admin approves them.

The worker runs as a plain child process here, which is the same bridge, protocol and host
side as in the container. What only the container gives (no network, no access to other
files) is checked by ``make sandbox-check``.
"""

from __future__ import annotations

import io
import json
import zipfile

import pytest
from httpx import AsyncClient

from tests.guide_text import GUIDE_FILENAME, minimal_guide
from tests.test_admin_modules import admin_client  # noqa: F401  (fixture)
from tests.test_modules_loader import _seed_sample_log
from tests.test_modules_per_user import (
    OTHER_USER_ID,
    _add_install_row,
    _await_job,
    _install_row_source,
    _remove_install_row,
)

MOD = "sandbox_probe"

MANIFEST = f"""\
id: {MOD}
name: Sandbox probe
version: 0.1.0
category: other
requirements:
  event_log:
    required_columns: [case_id, activity, timestamp]
    min_events: 1
    min_cases: 1
provides: []
consumes: []
dependencies:
  python:
    packages: []
    inherit: [pandas]
    isolation: in_process
"""

SOURCE = f'''\
import os

from pydantic import BaseModel

from mate.sdk import Module, ModuleContext, job, route


class Body(BaseModel):
    factor: int
    label: str = "x"


class Probe(Module):
    id = "{MOD}"

    @route.get("/count")
    async def count(self, ctx: ModuleContext, activity: str | None = None, limit: int = 10):
        rows = await ctx.event_log.duckdb_fetch(
            "SELECT count(*) FROM events WHERE ? IS NULL OR activity = ?", [activity, activity]
        )
        frame = await ctx.event_log.pandas()
        return {{"sql": rows[0][0], "pandas": len(frame), "limit": limit + 1}}

    @route.post("/scale")
    async def scale(self, ctx: ModuleContext, body: Body):
        return {{"value": body.factor * 2, "label": body.label}}

    @route.get("/environment")
    async def environment(self, ctx: ModuleContext):
        return dict(os.environ)

    @route.get("/pid")
    async def pid(self, ctx: ModuleContext):
        return {{"pid": os.getpid()}}

    @route.get("/remember")
    async def remember(self, ctx: ModuleContext):
        await ctx.cache.set("numbers", {{"a": [1, 2]}})
        return await ctx.cache.get("numbers")

    @route.get("/raw/{{method}}")
    async def raw(self, ctx: ModuleContext, method: str):
        """Skips the SDK and asks the host directly, as hostile code would."""
        log = ctx.event_log
        params = {{"ctx_token": log._token, "sql": "SELECT 1", "params": [], "topic": "x"}}
        params |= {{"key": "k", "value": {{"kind": "pickle", "b64": "gASVAA=="}}}}
        try:
            return {{"result": await log._conn.send_request(method, params)}}
        except Exception as exc:
            return {{"error": str(exc)}}

    @job(title="Work")
    async def work(self, ctx: ModuleContext):
        await ctx.progress.update(0.5, "half")
        await ctx.cache.set("done", True)
'''


def _archive(files: dict[str, str | bytes]) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as zf:
        for name, content in files.items():
            zf.writestr(f"{MOD}/{name}", content)
        zf.writestr(f"__MACOSX/{MOD}/._module.py", b"\0")  # as Finder's Compress adds
        zf.writestr(f"{MOD}/__pycache__/module.cpython-312.pyc", b"stale")
    return buffer.getvalue()


def _probe(**changes: str | bytes) -> bytes:
    files: dict[str, str | bytes] = {
        "manifest.yaml": MANIFEST,
        "module.py": SOURCE,
        GUIDE_FILENAME: minimal_guide("Sandbox probe"),
    }
    files.update({k.replace("__", "."): v for k, v in changes.items()})
    return _archive(files)


async def _install(client: AsyncClient, archive: bytes) -> dict:
    resp = await client.post(
        "/api/v1/modules/install", files={"file": (f"{MOD}.zip", archive, "application/zip")}
    )
    assert resp.status_code == 202, resp.text
    return await _await_job(client, resp.json()["job_id"])


async def _uninstall(client: AsyncClient) -> None:
    await client.delete(f"/api/v1/modules/{MOD}")


@pytest.mark.asyncio
async def test_an_uploaded_module_works_and_gets_nothing_else(
    client_with_sample_mod: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = client_with_sample_mod
    monkeypatch.setenv("AUTH_CLIENT_SECRET", "must-not-leak")
    job = await _install(client, _probe())
    assert job["status"] == "completed", job
    base = f"/api/v1/modules/{MOD}"
    log_id = await _seed_sample_log(client)
    try:
        count = await client.get(f"{base}/count", params={"log_id": log_id, "limit": 4})
        assert count.json() == {"sql": 9, "pandas": 9, "limit": 5}
        bad = await client.get(f"{base}/count", params={"log_id": log_id, "limit": "many"})
        assert bad.status_code == 422

        scaled = await client.post(f"{base}/scale", params={"log_id": log_id}, json={"factor": 4})
        assert scaled.json() == {"value": 8, "label": "x"}
        remembered = await client.get(f"{base}/remember", params={"log_id": log_id})
        assert remembered.json() == {"a": [1, 2]}

        # `isolation: in_process` in the manifest is not the module's choice.
        import os

        assert (await client.get(f"{base}/pid")).json()["pid"] != os.getpid()
        environment = (await client.get(f"{base}/environment")).json()
        assert "must-not-leak" not in json.dumps(environment)
        assert not {"DATABASE_URL", "DATA_DIR"} & environment.keys()

        for method, refusal in (
            ("ctx.event_log.duckdb_fetch", "unknown method"),
            ("ctx.event_log.materialize", "unknown method"),
            ("ctx.bus.emit", "unknown method"),
            ("ctx.registry.call", "unknown method"),
            ("ctx.cache.set", "only cache JSON"),  # a pickle would run code in the API
        ):
            raw = await client.get(f"{base}/raw/{method}", params={"log_id": log_id})
            assert refusal in raw.json().get("error", "").lower().replace("json", "JSON"), raw.text
    finally:
        await _uninstall(client)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("changes", "reason"),
    [
        ({"helper__py": "from mate.api.config import get_settings\n"}, "platform"),
        ({"notes__txt": "-----BEGIN RSA PRIVATE KEY-----\nabc\n"}, "notes.txt"),
        ({"module__py": "raise RuntimeError('boom at import')\n"}, "boom at import"),
        (
            {
                "manifest__yaml": MANIFEST.replace(
                    "packages: []", 'packages: ["x @ https://e.org/x"]'
                )
            },
            "PyPI",
        ),
        ({"big__txt": b"0" * (201 * 1024**2)}, "too large"),
    ],
    ids=["platform-internals", "secret", "crash", "url-dependency", "archive-bomb"],
)
async def test_a_refused_upload_names_the_reason_and_keeps_the_old_version(
    client_with_sample_mod: AsyncClient, changes: dict[str, str | bytes], reason: str
) -> None:
    client = client_with_sample_mod
    assert (await _install(client, _probe()))["status"] == "completed"
    try:
        job = await _install(client, _probe(**changes))
        assert job["status"] == "failed"
        assert reason in job["error"]
        assert (await client.get(f"/api/v1/modules/{MOD}/pid")).status_code == 200
    finally:
        await _uninstall(client)


@pytest.mark.asyncio
async def test_private_until_approved_and_withdrawn_again(
    admin_client: AsyncClient,  # noqa: F811
) -> None:
    client = admin_client
    await _add_install_row(OTHER_USER_ID, "sample_mod")  # creates the account
    admin = f"/api/v1/admin/modules/{MOD}"
    assert (await _install(client, _probe()))["status"] == "completed"
    try:
        # Nobody else gets it, not even by an admin's hand.
        assert (await client.put(f"{admin}/default", json={"is_default": True})).status_code == 409
        forced = await client.post(f"{admin}/installs", json={"user_id": OTHER_USER_ID})
        assert forced.status_code == 409

        asked = await client.post(f"/api/v1/modules/{MOD}/review/request", json={"note": "please"})
        assert asked.json()["status"] == "requested"
        review = (await client.get(f"{admin}/review")).json()
        assert "GET /count" in review["report"]["routes"]
        assert "module.py" in [f["path"] for f in (await client.get(f"{admin}/source")).json()]
        source = await client.get(f"{admin}/source/module.py")
        assert "class Probe" in source.json()["text"]
        outside = await client.get(f"{admin}/source/..%2F..%2Fmetadata.db")
        assert outside.status_code == 404

        stale = {"approve": True, "content_hash": "of-another-version"}
        assert (await client.put(f"{admin}/review", json=stale)).status_code == 409
        decision = {"approve": True, "content_hash": review["content_hash"]}
        approved = (await client.put(f"{admin}/review", json=decision)).json()
        assert (approved["review_status"], approved["is_default"]) == ("approved", True)
        assert await _install_row_source(OTHER_USER_ID, MOD) is not None

        # Everyone has it now: its code can only change after a withdrawal.
        changed = _probe(module__py=SOURCE + "# v2\n")
        assert (await _install(client, changed))["status"] == "failed"
        withdrawn = await client.put(f"{admin}/review", json={**decision, "approve": False})
        assert withdrawn.json()["is_default"] is False
        assert await _install_row_source(OTHER_USER_ID, MOD) is None
        assert (await _install(client, changed))["status"] == "completed"
        again = (await client.get(f"/api/v1/modules/{MOD}/review")).json()
        assert again["status"] == "private"
    finally:
        await client.put(
            f"{admin}/review",
            json={
                "approve": False,
                "content_hash": (await client.get(f"{admin}/review")).json()["content_hash"],
            },
        )
        await _uninstall(client)


@pytest.mark.asyncio
async def test_someone_elses_upload_does_not_exist_for_you(
    client_with_sample_mod: AsyncClient,
) -> None:
    client = client_with_sample_mod
    assert (await _install(client, _probe()))["status"] == "completed"
    from tests.conftest import TEST_USER_ID

    await _add_install_row(OTHER_USER_ID, MOD)
    await _remove_install_row(TEST_USER_ID, MOD)
    try:
        for path in ("pid", "manifest", "review"):
            assert (await client.get(f"/api/v1/modules/{MOD}/{path}")).status_code == 404, path
        # ... and its id is taken.
        assert (await _install(client, _probe(notes__txt="v2")))["status"] == "failed"
    finally:
        await _add_install_row(TEST_USER_ID, MOD)
        await _remove_install_row(OTHER_USER_ID, MOD)
        await _uninstall(client)
