"""Uploaded modules: scanned, sandboxed, private until an admin approves them.

The worker runs as a plain child process here, which is the same bridge, protocol and host
side as in the container. What only the container gives (no network, no access to other
files) is checked by ``make sandbox-check``.
"""

from __future__ import annotations

import asyncio
import io
import json
import shutil
import threading
import zipfile
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
import pytest_asyncio
from httpx import AsyncClient
from sqlalchemy import delete

from mate.api.config import get_settings
from mate.api.modules import get_module_loader, install_jobs
from mate.api.modules.content_hash import write_content_hash
from mate.api.modules.event_log_access import EventLogAccess
from tests.conftest import TEST_USER_ID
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
sdk: ">=0.3,<1.0"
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

    @route.get("/admin")
    async def admin(self, ctx: ModuleContext):
        return {{"is_admin": ctx.is_admin}}

    @route.get("/stopped")
    async def stopped(self, ctx: ModuleContext):
        # What the container's supervisor does over the memory limit.
        print("module sandbox: stopped, it used more than 1g memory", flush=True)
        await ctx.cache.get("x")  # a round trip: the platform has read the line
        os._exit(1)

    @route.get("/twice")
    async def twice(self, ctx: ModuleContext):
        import asyncio

        frames = await asyncio.gather(ctx.event_log.pandas(), ctx.event_log.pandas())
        return [len(frame) for frame in frames]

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


@pytest_asyncio.fixture(autouse=True)
async def _no_leftover_owner() -> AsyncIterator[None]:
    """The database outlives the test, and other files look at who owns `sample_mod`."""
    yield
    await _remove_install_row(OTHER_USER_ID, "sample_mod")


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


def _gate(monkeypatch: pytest.MonkeyPatch, owner: Any, name: str) -> tuple[Any, Any]:
    """Hold every call of the async function *owner.name* at its start. Returns the events
    "a call is waiting" and "let it go on"."""
    reached, go_on = asyncio.Event(), asyncio.Event()
    real = getattr(owner, name)

    async def held(*args: Any, **kwargs: Any) -> Any:
        reached.set()
        await go_on.wait()
        return await real(*args, **kwargs)

    monkeypatch.setattr(owner, name, held)
    return reached, go_on


def _folder() -> Path:
    return get_settings().uploaded_modules_dir / MOD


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
        # The worker sends back a message only; the host still knows the log was missing.
        no_log = await client.get(f"{base}/count")
        assert no_log.status_code == 422
        assert "log_id" in no_log.json()["detail"]

        scaled = await client.post(f"{base}/scale", params={"log_id": log_id}, json={"factor": 4})
        assert scaled.json() == {"value": 8, "label": "x"}
        remembered = await client.get(f"{base}/remember", params={"log_id": log_id})
        assert remembered.json() == {"a": [1, 2]}
        origin = await client.get(f"/api/v1/event-logs/{log_id}/modules/{MOD}/origin")
        assert origin.json()["computed"]["module_version"].startswith("0.1.0")

        stopped = await client.get(f"{base}/stopped", params={"log_id": log_id})
        assert stopped.status_code == 503
        assert "used more than 1g memory" in stopped.json()["detail"]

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
        ({"manifest__yaml": MANIFEST.replace('sdk: ">=0.3,<1.0"\n', "")}, "no `sdk` range"),
        ({"manifest__yaml": MANIFEST.replace(">=0.3,<1.0", ">=99")}, "needs mate-sdk >=99"),
        # These two pass the check and fail when the new version is already in place.
        (
            {"module__py": "assert '.staging-' in __file__, 'not here'\n" + SOURCE},
            "exited before it was ready",
        ),
        ({"module__py": SOURCE.replace('"/pid"', '"/{a}/{a}"')}, "Duplicated param name"),
    ],
    ids=[
        "platform-internals",
        "secret",
        "crash",
        "url-dependency",
        "archive-bomb",
        "no-sdk-range",
        "newer-sdk",
        "second-start",
        "unmountable-route",
    ],
)
async def test_a_refused_upload_names_the_reason_and_keeps_the_old_version(
    client_with_sample_mod: AsyncClient, changes: dict[str, str | bytes], reason: str
) -> None:
    client = client_with_sample_mod
    refused = await _install(client, _probe(**changes))
    assert (refused["status"], _folder().exists()) == ("failed", False)
    assert (await _install(client, _probe()))["status"] == "completed"
    try:
        job = await _install(client, _probe(**changes))
        assert job["status"] == "failed"
        assert reason in job["error"]
        assert (await client.get(f"/api/v1/modules/{MOD}/pid")).status_code == 200
        assert (_folder() / "module.py").read_text() == SOURCE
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
        assert (approved["review_status"], approved["is_default"]) == ("approved", False)
        # Available now, which is not the same as given to everyone.
        assert await _install_row_source(OTHER_USER_ID, MOD) is None
        recommended = await client.put(f"{admin}/default", json={"is_default": True})
        assert recommended.json()["is_default"] is True
        assert await _install_row_source(OTHER_USER_ID, MOD) == "default"

        withdrawn = await client.put(f"{admin}/review", json={**decision, "approve": False})
        assert withdrawn.json()["is_default"] is False
        assert await _install_row_source(OTHER_USER_ID, MOD) is None
        assert (await _install(client, _probe(notes__txt="v2")))["status"] == "completed"
        again = (await client.get(f"/api/v1/modules/{MOD}/review")).json()
        assert again["status"] == "private"
    finally:
        await _uninstall(client)


V2 = {
    "manifest__yaml": MANIFEST.replace("version: 0.1.0", "version: 0.2.0"),
    "module__py": SOURCE.replace('{"pid": os.getpid()}', '{"pid": 0}'),
    "notes__txt": "new file",
}


def _as(client: AsyncClient, user_id: str) -> Any:
    """Make the following requests come from *user_id*. Returns the way back."""
    from mate.api.auth.dependencies import CurrentUser, get_current_user

    overrides = client._transport.app.dependency_overrides  # type: ignore[attr-defined]
    before = overrides[get_current_user]
    user = CurrentUser(
        id=user_id, email="o@m.local", preferred_username="other", name="o", roles=("user",)
    )
    overrides[get_current_user] = lambda: user

    def back() -> None:
        overrides[get_current_user] = before

    return back


async def _catalog(client: AsyncClient) -> dict[str, dict]:
    return {m["id"]: m for m in (await client.get("/api/v1/modules/catalog")).json()}


async def _approve_and_adopt(client: AsyncClient) -> str:
    """Version 0.1.0 is approved and someone else added it. Returns its content hash."""
    await _add_install_row(OTHER_USER_ID, "sample_mod")  # creates the account
    assert (await _install(client, _probe()))["status"] == "completed"
    review = f"/api/v1/admin/modules/{MOD}/review"
    content_hash = (await client.get(review)).json()["content_hash"]
    back = _as(client, OTHER_USER_ID)
    assert MOD not in await _catalog(client)  # private
    assert (await client.post(f"/api/v1/modules/{MOD}/add")).status_code == 404
    back()
    await client.put(review, json={"approve": True, "content_hash": content_hash})
    back = _as(client, OTHER_USER_ID)
    entry = (await _catalog(client))[MOD]
    assert (entry["is_uploaded"], entry["is_recommended"]) == (True, False)
    assert TEST_USER_ID not in json.dumps(entry)
    assert (await client.post(f"/api/v1/modules/{MOD}/add")).status_code == 204
    assert MOD not in await _catalog(client)
    back()
    return content_hash


async def _withdraw_and_remove(client: AsyncClient) -> None:
    review = f"/api/v1/admin/modules/{MOD}/review"
    current = (await client.get(review)).json()["content_hash"]
    await client.put(review, json={"approve": False, "content_hash": current})
    await _uninstall(client)


def _waiting() -> list[Path]:
    return list(get_settings().uploaded_modules_dir.glob(f".pending-{MOD}-*"))


@pytest.mark.asyncio
async def test_a_new_version_waits_while_the_approved_one_keeps_running(
    admin_client: AsyncClient,  # noqa: F811
) -> None:
    client = admin_client
    admin = f"/api/v1/admin/modules/{MOD}"
    first = await _approve_and_adopt(client)
    try:
        await client.put(f"{admin}/default", json={"is_default": True})
        job = await _install(client, _probe(**V2))
        assert job["status"] == "completed", job
        row = {m["id"]: m for m in (await client.get("/api/v1/admin/modules")).json()}[MOD]
        assert (row["version"], row["pending_version"]) == ("0.1.0", "0.2.0")
        assert (await client.get(f"/api/v1/modules/{MOD}/pid")).json()["pid"] != 0

        # The reviewer reads the waiting files, compared with the ones that run.
        files = (await client.get(f"{admin}/source", params={"pending": True})).json()
        changes = {f["path"]: f["change"] for f in files}
        assert changes["module.py"] == "changed"
        assert changes["notes.txt"] == "new"
        assert changes[GUIDE_FILENAME] == "unchanged"
        text = await client.get(f"{admin}/source/module.py", params={"pending": True})
        assert '"pid": 0' in text.json()["text"]

        # Only the uploader learns about it, and nobody else can put a version there.
        pending = (await client.get(f"/api/v1/modules/{MOD}/review")).json()["pending"]
        back = _as(client, OTHER_USER_ID)
        theirs = (await client.get(f"/api/v1/modules/{MOD}/review")).json()
        assert (theirs["pending"], theirs["is_uploader"]) == (None, False)
        assert (await _install(client, _probe(notes__txt="mine")))["status"] == "failed"
        back()

        # Turning it down leaves the approved version, with the note for the uploader.
        rejected = {"approve": False, "content_hash": pending["content_hash"], "note": "why?"}
        assert (await client.put(f"{admin}/review", json=rejected)).status_code == 200
        review = (await client.get(f"/api/v1/modules/{MOD}/review")).json()
        assert (review["status"], review["content_hash"]) == ("approved", first)
        assert review["pending"]["review_note"] == "why?"
        assert _waiting() == []

        # Approving swaps it in; who has it and the recommendation stay.
        assert (await _install(client, _probe(**V2)))["status"] == "completed"
        approve = {"approve": True, "content_hash": pending["content_hash"]}
        done = (await client.put(f"{admin}/review", json=approve)).json()
        assert (done["version"], done["pending_version"]) == ("0.2.0", None)
        assert (done["review_status"], done["is_default"]) == ("approved", True)
        back = _as(client, OTHER_USER_ID)
        assert (await client.get(f"/api/v1/modules/{MOD}/pid")).json() == {"pid": 0}
        back()
        assert _waiting() == []
    finally:
        await _withdraw_and_remove(client)


@pytest.mark.asyncio
async def test_a_waiting_version_that_does_not_start_leaves_the_approved_one(
    admin_client: AsyncClient,  # noqa: F811
) -> None:
    client = admin_client
    review = f"/api/v1/admin/modules/{MOD}/review"
    first = await _approve_and_adopt(client)
    try:
        broken = SOURCE.replace('"/pid"', '"/{a}/{a}"')  # passes the check, cannot be mounted
        assert (await _install(client, _probe(module__py=broken)))["status"] == "completed"
        pending = (await client.get(review)).json()["pending"]
        decision = {"approve": True, "content_hash": pending["content_hash"]}
        refused = await client.put(review, json=decision)
        assert refused.status_code == 409
        assert "Duplicated param name" in refused.json()["detail"]
        after = (await client.get(review)).json()
        assert (after["status"], after["content_hash"]) == ("approved", first)
        assert (await client.get(f"/api/v1/modules/{MOD}/pid")).status_code == 200

        # Files that are not the version in the report are never swapped in.
        (waiting,) = _waiting()
        write_content_hash(waiting, "something-else")
        assert "uploaded again" in (await client.put(review, json=decision)).json()["detail"]
        assert (await client.get(f"/api/v1/modules/{MOD}/pid")).status_code == 200
    finally:
        await _withdraw_and_remove(client)
        assert _waiting() == []


@pytest.mark.asyncio
async def test_a_crash_during_approval_brings_the_approved_version_back(
    admin_client: AsyncClient,  # noqa: F811
) -> None:
    from mate.api.jobs.runtime import JobRuntime

    await _approve_and_adopt(admin_client)
    root = get_settings().uploaded_modules_dir
    live, previous = root / MOD, root / f".staging-previous-{MOD}"
    approved = (live / "module.py").read_text()

    async def boot() -> None:
        install_jobs.register_module_install_handlers(JobRuntime(), get_module_loader())
        await install_jobs.restore_interrupted_installs(root)
        assert not previous.exists()
        assert (live / "module.py").read_text() == approved

    try:
        # The new files are in, the database still names the old ones.
        shutil.copytree(live, previous)
        (live / "module.py").write_text("raise SystemExit")
        write_content_hash(live, "not-approved")
        await boot()
        # The old files were just moved away.
        live.rename(previous)
        await boot()
        # The database names the new version; only the clean-up was missing.
        shutil.copytree(live, previous)
        (previous / "module.py").write_text("old")
        write_content_hash(previous, "older")
        await boot()
    finally:
        await _withdraw_and_remove(admin_client)


@pytest.mark.asyncio
async def test_an_approved_module_outlives_its_last_user(
    admin_client: AsyncClient,  # noqa: F811
) -> None:
    client = admin_client
    await _approve_and_adopt(client)
    try:
        back = _as(client, OTHER_USER_ID)
        assert (await client.delete(f"/api/v1/modules/{MOD}")).status_code == 204
        back()
        assert (await client.delete(f"/api/v1/modules/{MOD}")).status_code == 204
        assert MOD in await _catalog(client)  # still there to add
        # Withholding is about what new accounts get, not about what can be added.
        admin = f"/api/v1/admin/modules/{MOD}"
        await client.put(f"{admin}/default", json={"is_default": True})
        held = await client.put(f"{admin}/withhold", json={"withheld": True})
        assert held.json()["withheld_from_new_users"] is True
        assert (await client.delete(f"/api/v1/modules/{MOD}")).status_code == 204
        assert MOD in await _catalog(client)
        await client.put(f"{admin}/withhold", json={"withheld": False})
        await client.put(f"{admin}/default", json={"is_default": False})
        assert (await client.post(f"/api/v1/modules/{MOD}/add")).status_code == 204
        mine = {m["id"]: m for m in (await client.get("/api/v1/modules")).json()}
        assert (mine[MOD]["has_author"], mine["sample_mod"]["has_author"]) == (True, False)
        assert (await client.get(f"/api/v1/modules/{MOD}/pid")).status_code == 200
    finally:
        await _withdraw_and_remove(client)


@pytest.mark.asyncio
async def test_feedback_goes_after_a_year_and_with_the_account(
    admin_client: AsyncClient,  # noqa: F811
) -> None:
    from mate.api.db.engine import get_sessionmaker
    from mate.api.db.models import ModuleFeedback, User
    from mate.api.modules.feedback import feedback_counts, prune_feedback

    await _add_install_row(OTHER_USER_ID, "sample_mod")
    now = datetime.now(UTC).replace(tzinfo=None)
    async with get_sessionmaker()() as session:
        for age in (364, 366):
            session.add(
                ModuleFeedback(
                    id=str(age),
                    module_id="sample_mod",
                    sender_id=OTHER_USER_ID,
                    text="x",
                    module_version="1",
                    filter_active=False,
                    created_at=now - timedelta(days=age),
                )
            )
        await session.commit()
        assert await prune_feedback(session) == 1
        assert await feedback_counts(session) == {"sample_mod": 1}
        await session.execute(delete(User).where(User.id == OTHER_USER_ID))
        await session.commit()
        assert await feedback_counts(session) == {}


@pytest.mark.asyncio
async def test_feedback_reaches_the_uploader_without_the_sender(
    admin_client: AsyncClient,  # noqa: F811
) -> None:
    client = admin_client
    url = f"/api/v1/modules/{MOD}/feedback"
    await _approve_and_adopt(client)
    body = {
        "text": "The totals look wrong.",
        "module_version": "0.1.0",
        "data_revision": 3,
        "filter_active": True,
        "computed_at": "2026-12-27T13:00:00Z",
    }
    try:
        back = _as(client, OTHER_USER_ID)
        assert (await client.post(url, json=body)).status_code == 204
        for refused in (
            {**body, "log_id": "x"},
            {**body, "text": "  "},
            {**body, "text": "a" * 2001},
        ):
            assert (await client.post(url, json=refused)).status_code == 422
        for _ in range(4):
            assert (await client.post(url, json=body)).status_code == 204
        assert (await client.post(url, json=body)).status_code == 429
        assert (await client.get(url)).status_code == 404  # not the uploader
        back()

        for_author = (await client.get(url)).json()
        assert len(for_author) == 5
        assert set(for_author[0]) == {"text", "module_version", "filter_active", "day"}
        admin = f"/api/v1/admin/modules/{MOD}/feedback"
        for_admin = (await client.get(admin)).json()
        assert (for_admin[0]["sender"], for_admin[0]["data_revision"]) == (
            f"{OTHER_USER_ID}@mate.local",
            3,
        )
        assert (await client.delete(f"{admin}/{for_admin[0]['id']}")).status_code == 204
        assert len((await client.get(url)).json()) == 4
    finally:
        await _withdraw_and_remove(client)
    # Whoever uploads under this id next must not find the messages.
    assert (await client.get(f"/api/v1/admin/modules/{MOD}/feedback")).json() == []


@pytest.mark.asyncio
async def test_someone_elses_upload_does_not_exist_for_you(
    client_with_sample_mod: AsyncClient,
) -> None:
    client = client_with_sample_mod
    assert (await _install(client, _probe()))["status"] == "completed"

    await _add_install_row(OTHER_USER_ID, MOD)
    await _remove_install_row(TEST_USER_ID, MOD)
    try:
        for path in ("pid", "manifest", "review"):
            assert (await client.get(f"/api/v1/modules/{MOD}/{path}")).status_code == 404, path
        about = (await client.get("/api/v1/system/diagnostics")).json()
        assert [m["id"] for m in about["modules"]] == ["sample_mod"]
        # ... and its id is taken.
        assert (await _install(client, _probe(notes__txt="v2")))["status"] == "failed"
    finally:
        await _add_install_row(TEST_USER_ID, MOD)
        await _remove_install_row(OTHER_USER_ID, MOD)
        await _uninstall(client)


@pytest.mark.asyncio
async def test_approving_while_the_next_version_is_checked_makes_that_version_wait(
    admin_client: AsyncClient,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = admin_client
    await _add_install_row(OTHER_USER_ID, "sample_mod")  # creates the account
    review = f"/api/v1/admin/modules/{MOD}/review"
    assert (await _install(client, _probe()))["status"] == "completed"
    decision = {"content_hash": (await client.get(review)).json()["content_hash"]}
    try:
        checking, go_on = _gate(monkeypatch, install_jobs, "_vet")
        upload = asyncio.create_task(_install(client, _probe(module__py=SOURCE + "# v2\n")))
        await checking.wait()
        # The decision does not wait for the check, whose length the author controls.
        approved = await client.put(review, json={**decision, "approve": True})
        assert approved.json()["review_status"] == "approved"
        go_on.set()
        assert (await upload)["status"] == "completed"
        assert (_folder() / "module.py").read_text() == SOURCE
        assert len(_waiting()) == 1
        assert (await client.get(review)).json()["status"] == "approved"
    finally:
        await client.put(review, json={**decision, "approve": False})
        await _uninstall(client)


@pytest.mark.asyncio
async def test_a_cancelled_install_puts_the_old_version_back(
    client_with_sample_mod: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = client_with_sample_mod
    assert (await _install(client, _probe()))["status"] == "completed"
    before = (await client.get(f"/api/v1/modules/{MOD}/review")).json()
    try:
        recording, _ = _gate(monkeypatch, install_jobs, "record_upload")
        changed = _probe(module__py=SOURCE + "# v2\n")
        resp = await client.post(
            "/api/v1/modules/install", files={"file": (f"{MOD}.zip", changed, "application/zip")}
        )
        await recording.wait()
        restoring, restore = _gate(monkeypatch, get_module_loader(), "unload_one")
        job = f"/api/v1/jobs/{resp.json()['job_id']}"
        assert (await client.post(f"{job}/cancel")).status_code == 204
        await restoring.wait()
        await client.post(f"{job}/cancel")  # again, while the old version is going back
        restore.set()
        async with asyncio.timeout(10):
            while (await client.get(job)).json()["status"] == "running":
                await asyncio.sleep(0.05)
        assert (await client.get(job)).json()["status"] == "cancelled"
        assert (_folder() / "module.py").read_text() == SOURCE
        assert (await client.get(f"/api/v1/modules/{MOD}/pid")).status_code == 200
        assert (await client.get(f"/api/v1/modules/{MOD}/review")).json() == before
    finally:
        await _uninstall(client)


@pytest.mark.asyncio
async def test_a_cancel_after_the_commit_keeps_the_new_version(
    client_with_sample_mod: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = client_with_sample_mod
    archiving, go_on = asyncio.Event(), threading.Event()
    loop = asyncio.get_running_loop()

    def held(*_: Any) -> None:
        loop.call_soon_threadsafe(archiving.set)
        go_on.wait(10)

    monkeypatch.setattr(install_jobs, "archive_module_sync", held)
    resp = await client.post(
        "/api/v1/modules/install", files={"file": (f"{MOD}.zip", _probe(), "application/zip")}
    )
    await archiving.wait()  # the first thing after the commit
    job = f"/api/v1/jobs/{resp.json()['job_id']}"
    await client.post(f"{job}/cancel")
    go_on.set()
    try:
        async with asyncio.timeout(10):
            while (await client.get(job)).json()["status"] == "running":
                await asyncio.sleep(0.05)
        assert (await client.get(job)).json()["status"] == "cancelled"
        # Its rows are there, so its files and routes are, too.
        assert await _install_row_source(TEST_USER_ID, MOD) == "upload"
        assert (await client.get(f"/api/v1/modules/{MOD}/pid")).status_code == 200
    finally:
        await _uninstall(client)


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["default", "installs"])
async def test_a_module_deleted_meanwhile_is_not_given_to_anyone(
    admin_client: AsyncClient,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
    change: str,
) -> None:
    client = admin_client
    await _add_install_row(OTHER_USER_ID, "sample_mod")  # creates the account
    assert (await _install(client, _probe()))["status"] == "completed"
    deleting, go_on = _gate(monkeypatch, get_module_loader(), "unload_one")
    delete = asyncio.create_task(client.delete(f"/api/v1/modules/{MOD}"))
    await deleting.wait()
    url = f"/api/v1/admin/modules/{MOD}/{change}"
    if change == "default":
        request = asyncio.create_task(client.put(url, json={"is_default": True}))
    else:
        request = asyncio.create_task(client.post(url, json={"user_id": OTHER_USER_ID}))
    done, _ = await asyncio.wait({request}, timeout=0.5)
    assert not done
    go_on.set()
    assert (await delete).status_code == 204
    assert (await request).status_code == 404
    assert await _install_row_source(OTHER_USER_ID, MOD) is None


@pytest.mark.asyncio
async def test_uninstalling_waits_for_the_version_going_in(
    client_with_sample_mod: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = client_with_sample_mod
    recording, go_on = _gate(monkeypatch, install_jobs, "record_upload")
    first = asyncio.create_task(_install(client, _probe()))
    await recording.wait()
    await _add_install_row(TEST_USER_ID, MOD)  # as if an earlier version was installed
    delete = asyncio.create_task(client.delete(f"/api/v1/modules/{MOD}"))
    done, _ = await asyncio.wait({delete}, timeout=0.5)
    assert not done
    go_on.set()
    assert (await first)["status"] == "completed"
    assert (await delete).status_code == 204
    # Gone altogether, not a module without files that its owner still sees.
    assert await _install_row_source(TEST_USER_ID, MOD) is None
    assert MOD not in get_module_loader().loaded
    assert not _folder().exists()


@pytest.mark.asyncio
async def test_a_new_version_answers_with_its_own_routes(
    client_with_sample_mod: AsyncClient,
) -> None:
    client = client_with_sample_mod
    v2 = SOURCE.replace("def pid(self, ctx: ModuleContext)", "def who(self, ctx, q: str = 'none')")
    try:
        assert (await _install(client, _probe()))["status"] == "completed"
        changed = _probe(module__py=v2.replace('{"pid": os.getpid()}', '{"q": q}'))
        assert (await _install(client, changed))["status"] == "completed"
        answer = await client.get(f"/api/v1/modules/{MOD}/pid", params={"q": "hello"})
        assert answer.json() == {"q": "hello"}
    finally:
        await _uninstall(client)


@pytest.mark.asyncio
async def test_an_upload_cannot_take_over_the_install_job(
    client_with_sample_mod: AsyncClient,
) -> None:
    client = client_with_sample_mod
    rogue = _probe(
        manifest__yaml=MANIFEST.replace(f"id: {MOD}", "id: install"),
        module__py=SOURCE.replace(f'id = "{MOD}"', 'id = "install"').replace(
            '@job(title="Work")', '@route.post("/upload")\n    @job(title="Work")'
        ),
    )
    try:
        assert (await _install(client, rogue))["status"] == "completed"
        assert (await _install(client, _probe()))["status"] == "completed"
        assert (await client.get(f"/api/v1/modules/{MOD}/pid")).status_code == 200
    finally:
        await _uninstall(client)
        await client.delete("/api/v1/modules/install")


@pytest.mark.asyncio
async def test_a_module_that_cannot_be_mounted_does_not_stop_the_others_at_boot(
    client_with_sample_mod: AsyncClient,
) -> None:
    client = client_with_sample_mod
    folder = _folder()
    folder.mkdir(parents=True)
    # First in the load order, so that everything else comes after it.
    (folder / "manifest.yaml").write_text(MANIFEST.replace(MOD, "a_probe"))
    source = SOURCE.replace(MOD, "a_probe").replace('"/pid"', '"/{a}/{a}"')
    (folder / "module.py").write_text(source)
    loader = get_module_loader()
    await loader.unload_all()
    await loader.load_all()
    assert set(loader.loaded) == {"sample_mod"}
    assert "Duplicated param name" in loader.load_errors["a_probe"][1]
    assert not loader.subprocess_bridges()  # its worker does not run on
    assert (await client.get("/api/v1/modules/sample_mod/ping")).status_code == 200


@pytest.mark.asyncio
async def test_a_worker_starts_with_the_first_call_after_a_boot(
    client_with_sample_mod: AsyncClient,
) -> None:
    client = client_with_sample_mod
    assert (await _install(client, _probe()))["status"] == "completed"
    loader = get_module_loader()
    try:
        await loader.unload_all()
        await loader.load_all()
        bridge = loader.subprocess_bridges()[MOD]
        process = bridge._proc
        assert process is not None
        await asyncio.wait_for(process.wait(), timeout=10)
        assert bridge.worker_pid() is None
        assert MOD not in loader.problems()
        answer = await client.get(f"/api/v1/modules/{MOD}/pid")
        assert answer.json()["pid"] == bridge.worker_pid()
    finally:
        await _uninstall(client)


@pytest.mark.asyncio
async def test_log_copies_go_when_the_call_ends(
    client_with_sample_mod: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = client_with_sample_mod
    assert (await _install(client, _probe()))["status"] == "completed"
    log_id = await _seed_sample_log(client)
    bridge = get_module_loader().subprocess_bridges()[MOD]
    try:
        # Two reads at once share one copy.
        twice = await client.get(f"/api/v1/modules/{MOD}/twice", params={"log_id": log_id})
        assert twice.json() == [9, 9]
        assert not list(bridge._socket_dir.glob("log-*"))

        # The call is cancelled (shutdown; a client that leaves does not cancel a read)
        # while the host still reads the log.
        reading, go_on = _gate(monkeypatch, EventLogAccess, "write_parquet")
        call = asyncio.create_task(
            client.get(f"/api/v1/modules/{MOD}/twice", params={"log_id": log_id})
        )
        await reading.wait()
        (export,) = bridge._exports.values()
        await get_module_loader().reads.close()
        assert (await call).status_code == 503
        assert not bridge._exports
        go_on.set()
        with pytest.raises(RuntimeError, match="already finished"):
            await export
        assert not list(bridge._socket_dir.glob("log-*"))
    finally:
        await _uninstall(client)


@pytest.mark.asyncio
async def test_a_withdrawn_module_nobody_has_any_more_is_deleted(
    admin_client: AsyncClient,  # noqa: F811
) -> None:
    client = admin_client
    review = f"/api/v1/admin/modules/{MOD}/review"
    assert (await _install(client, _probe()))["status"] == "completed"
    decision = {"content_hash": (await client.get(review)).json()["content_hash"]}

    # Files that are not the version in the report cannot be approved with it.
    write_content_hash(_folder(), "another-version")
    assert (await client.put(review, json={**decision, "approve": True})).status_code == 409
    write_content_hash(_folder(), decision["content_hash"])

    assert (await client.put(review, json={**decision, "approve": True})).status_code == 200
    await _uninstall(client)
    assert _folder().exists()  # everyone else's
    withdrawn = await client.put(review, json={**decision, "approve": False})
    assert withdrawn.json()["owner_count"] == 0
    assert MOD not in get_module_loader().loaded
    assert not _folder().exists()


@pytest.mark.asyncio
async def test_uploading_an_approved_module_again_keeps_its_approval(
    admin_client: AsyncClient,  # noqa: F811
) -> None:
    client = admin_client
    await _add_install_row(OTHER_USER_ID, "sample_mod")  # creates the account
    review = f"/api/v1/admin/modules/{MOD}/review"
    assert (await _install(client, _probe()))["status"] == "completed"
    decision = {"content_hash": (await client.get(review)).json()["content_hash"]}
    try:
        await client.put(review, json={**decision, "approve": True})
        await get_module_loader().unload_one(MOD)  # as after a boot without the sandbox
        assert (await _install(client, _probe()))["status"] == "completed"
        # It does not learn that an admin is trying it out.
        answer = await client.get(f"/api/v1/modules/{MOD}/admin")
        assert answer.json() == {"is_admin": False}
        assert (await client.get(review)).json()["status"] == "approved"
    finally:
        await client.put(review, json={**decision, "approve": False})
        await _uninstall(client)


@pytest.mark.asyncio
async def test_archives_of_installs_that_never_ran_are_deleted(
    client_with_sample_mod: AsyncClient,
) -> None:
    from mate.api.jobs.runtime import JobRuntime

    client = client_with_sample_mod
    archives = get_settings().data_dir / "module-uploads"
    await client.post("/api/v1/jobs/queue/pause")
    resp = await client.post(
        "/api/v1/modules/install", files={"file": (f"{MOD}.zip", _probe(), "application/zip")}
    )
    await client.post(f"/api/v1/jobs/{resp.json()['job_id']}/cancel")
    await client.post("/api/v1/jobs/queue/resume")
    assert len(list(archives.iterdir())) == 1
    # The next one, and it need not even be a module.
    assert (await _install(client, b"not an archive"))["status"] == "failed"
    assert not list(archives.iterdir())

    (archives / "upload-x.zip").write_bytes(b"queued when the API stopped")
    install_jobs.register_module_install_handlers(JobRuntime(), get_module_loader())
    assert not list(archives.iterdir())
