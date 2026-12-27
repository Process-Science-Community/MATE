"""Taking everything along and deleting the account (`/api/v1/account`)."""

from __future__ import annotations

import io
import json
import uuid
import zipfile
from collections.abc import AsyncIterator, Callable, Iterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from httpx import AsyncClient
from sqlalchemy import JSON, Boolean, DateTime, Float, Integer, delete, select

from .conftest import act_as, multi_user_client

ME = "aaaaaaaa-0000-7000-8000-00000000acc0"
OTHER = "bbbbbbbb-0000-7000-8000-00000000acc0"
KEY = "sk-export-must-not-contain-this"
MODULE = "acc_upload"
SHARED_MODULE = "acc_approved"


def _now() -> datetime:
    return datetime.now(UTC).replace(tzinfo=None)


def _build(model: Any, **given: Any) -> Any:
    """A row with something in every required column."""
    for column in model.__table__.columns:
        if column.key in given or column.nullable or column.default or column.server_default:
            continue
        if column.primary_key and isinstance(column.type, Integer) and not column.foreign_keys:
            continue
        kind = column.type
        given[column.key] = (
            _now()
            if isinstance(kind, DateTime)
            else {}
            if isinstance(kind, JSON)
            else True
            if isinstance(kind, Boolean)
            else 1
            if isinstance(kind, Integer | Float)
            else uuid.uuid4().hex[:32]
        )
    return model(**given)


async def _populate(uid: str) -> dict[str, str]:
    """An account with rows in every table that can hold some, files, and a stored key."""
    from mate.api import secret_box
    from mate.api.config import get_settings
    from mate.api.db import models as m
    from mate.api.db.engine import get_sessionmaker

    ids = {k: str(uuid.uuid4()) for k in ("log", "folder", "watch", "dash", "ds", "rev", "sess")}
    sealed = secret_box.seal(KEY)
    async with get_sessionmaker()() as s:

        async def add(*rows: Any) -> None:
            s.add_all(rows)
            await s.flush()

        await add(_build(m.Folder, id=ids["folder"], user_id=uid, name="Folder"))
        await add(_build(m.EventLog, id=ids["log"], user_id=uid, name="Süßes Log", status="ready"))
        await add(_build(m.WatchedFolder, id=ids["watch"], user_id=uid))
        await add(_build(m.WatchedFolderFile, watch_id=ids["watch"], log_id=ids["log"]))
        await add(_build(m.Job, user_id=uid, status="running", title="t"))
        await add(
            _build(
                m.ModuleConfig, user_id=uid, module_id="x", config_json={"ai": {"api_key": sealed}}
            ),
            _build(m.ModuleLayout, user_id=uid, log_id=ids["log"]),
            _build(m.LogModuleConfig, log_id=ids["log"]),
            _build(m.LogModuleRun, log_id=ids["log"], user_id=uid),
            _build(
                m.UserSetting,
                user_id=uid,
                key="ai.config",
                value_json={"openai": {"api_key": sealed}, "selected_model": "gpt"},
            ),
            _build(m.EventEdit, user_id=uid, log_id=ids["log"]),
            _build(m.UserQuota, user_id=uid, max_logs=5),
            _build(m.AnalyticsSession, id=ids["sess"], user_id=uid),
            _build(m.AnalyticsObject, user_id=uid),
            _build(m.AnalyticsObjectRelation, user_id=uid),
            _build(m.Dashboard, id=ids["dash"], user_id=uid, name="Board"),
            _build(m.ApiToken, user_id=uid, token_hash=uuid.uuid4().hex),
            _build(m.ModuleFeedback, sender_id=uid),
            _build(m.ControlPolicy, scope="setting", key="acc.test", updated_by=uid),
            _build(m.Team, id=ids["folder"], name="Team"),
        )
        event = _build(m.AnalyticsEvent, user_id=uid, session_id=ids["sess"], event_name="click")
        await add(event)
        await add(
            _build(m.AnalyticsEventObject, event_id=event.id, user_id=uid),
            _build(m.TeamMember, team_id=ids["folder"], user_id=uid),
            _build(
                m.DashboardShare, dashboard_id=ids["dash"], created_by=uid, target_user_id=OTHER
            ),
            _build(
                m.HubDataset,
                id=ids["ds"],
                namespace="acc",
                name=ids["ds"][:8],
                created_by=uid,
                disabled_by=uid,
            ),
        )
        await add(
            _build(
                m.HubDatasetRevision,
                id=ids["rev"],
                dataset_id=ids["ds"],
                created_by=uid,
                purged_by=uid,
            )
        )
        for module_id, status in ((MODULE, "private"), (SHARED_MODULE, "approved")):
            await add(
                _build(
                    m.ModuleReview,
                    module_id=module_id,
                    version="1",
                    status=status,
                    uploader_id=uid,
                    reviewer_id=uid,
                ),
                _build(m.ModuleInstall, user_id=uid, module_id=module_id, source="upload"),
            )
        await s.commit()

    st = get_settings()
    for path in (
        st.event_logs_dir_for(uid) / ids["log"] / "original.csv",
        st.event_logs_dir_for(uid) / ids["log"] / "events.parquet",
        st.module_results_dir_for(uid) / ids["log"] / "x" / "summary.json",
        st.staging_dir_for(uid) / "token" / "original.csv",
        st.uploaded_modules_dir / MODULE / "module.py",
        st.uploaded_modules_dir / MODULE / ".venv" / "big.bin",
        st.uploaded_modules_dir / SHARED_MODULE / "module.py",
    ):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"content of " + path.name.encode())
    return ids


async def _rows_naming(uid: str) -> dict[str, int]:
    """Every column of every table that holds *uid* anywhere, also inside JSON."""
    from mate.api.db.engine import get_sessionmaker
    from mate.api.db.models import Base

    found: dict[str, int] = {}
    async with get_sessionmaker()() as s:
        for table in Base.metadata.sorted_tables:
            for row in (await s.execute(select(table))).mappings():
                for column, value in row.items():
                    if uid in str(value):
                        where = f"{table.name}.{column}"
                        found[where] = found.get(where, 0) + 1
    return found


def _paths_naming(uid: str) -> list[str]:
    from mate.api.config import get_settings

    root = get_settings().data_dir
    return [str(p) for p in root.rglob("*") if uid in str(p.relative_to(root))]


def _list_of_deletions() -> Path:
    from mate.api.config import get_settings

    return get_settings().data_dir / "deleted-accounts.txt"


async def _remove_seeded() -> None:
    from mate.api.db import models as m
    from mate.api.db.engine import get_sessionmaker

    async with get_sessionmaker()() as s:
        for table, where in (
            (m.HubDataset, m.HubDataset.namespace == "acc"),
            (m.ModuleReview, m.ModuleReview.module_id.in_((MODULE, SHARED_MODULE))),
            (m.ControlPolicy, m.ControlPolicy.key == "acc.test"),
            (m.DeletedAccount, m.DeletedAccount.user_id.in_((ME, OTHER))),
            (m.User, m.User.id.in_((ME, OTHER))),
        ):
            await s.execute(delete(table).where(where))
        await s.commit()


@pytest.fixture
async def app(
    monkeypatch: pytest.MonkeyPatch,
) -> AsyncIterator[tuple[AsyncClient, dict[str, Any]]]:
    from mate.api import main

    async def no_clean_up(_sessions: Any) -> None: ...

    # The clean-up at startup would remove seeded usage rows that no browser could have sent.
    monkeypatch.setattr(main, "retention_loop", no_clean_up)
    async with multi_user_client((ME, OTHER)) as (c, state):
        act_as(state, ME)
        yield c, state
    _list_of_deletions().unlink(missing_ok=True)
    await _remove_seeded()


async def _export(c: AsyncClient) -> zipfile.ZipFile:
    ticket = (await c.post("/api/v1/account/export")).json()["path"]
    resp = await c.get(ticket)
    assert resp.status_code == 200, resp.text
    assert (await c.get(ticket)).status_code == 404  # the link works once
    archive = zipfile.ZipFile(io.BytesIO(resp.content))
    assert archive.testzip() is None
    return archive


def _lines(archive: zipfile.ZipFile, name: str) -> list[dict[str, Any]]:
    return [json.loads(line) for line in archive.read(name).decode().splitlines()]


def test_every_table_about_a_person_is_exported_or_left_out_on_purpose() -> None:
    from mate.api.db.models import Base
    from mate.api.services.account_export import owned_tables

    about_people = {
        t.name
        for t in Base.metadata.sorted_tables
        if any(fk.column.table.name == "users" for fk in t.foreign_keys) or "user_id" in t.columns
    }
    left_out = {
        "control_policies",  # an admin's platform settings
        "deleted_accounts",  # empty while the account exists
    }
    exported = {model.__tablename__ for model, _ in owned_tables("x")}
    assert about_people - exported == left_out


async def test_export_holds_everything_but_keys(app: tuple[AsyncClient, dict[str, Any]]) -> None:
    c, _ = app
    ids = await _populate(ME)
    await _populate_other_marker(OTHER)
    from mate.api.config import get_settings

    # A module's folder may hold a link to somewhere else; it must not be followed.
    results = get_settings().module_results_dir_for(ME) / ids["log"] / "x"
    (results / "link.json").symlink_to(get_settings().data_dir / "metadata.db")
    (results / "dir").symlink_to(get_settings().data_dir)

    archive = await _export(c)
    names = set(archive.namelist())
    log = ids["log"]
    assert archive.read(f"files/event_logs/{log}/original.csv") == b"content of original.csv"
    assert f"files/event_logs/{log}/events.parquet" in names
    assert f"files/module_results/{log}/x/summary.json" in names
    assert f"uploaded_modules/{MODULE}/module.py" in names
    assert not any("link" in n or "/dir/" in n or ".venv" in n for n in names)
    assert ME in archive.read("data/account.json").decode()

    from mate.api.services.account_export import owned_tables

    for model, _ in owned_tables(ME):
        folder = "data/usage" if model.__tablename__.startswith("analytics_") else "data"
        assert _lines(archive, f"{folder}/{model.__tablename__}.ndjson"), model
    assert _lines(archive, "data/process_logs.ndjson")[0]["name"] == "Süßes Log"

    everything = b"".join(archive.read(n) for n in names)
    assert KEY.encode() not in everything and b"enc:v1:" not in everything
    assert b"token_hash" not in everything
    assert b"belongs to the other account" not in everything
    (setting,) = _lines(archive, "data/user_settings.ndjson")
    assert setting["value_json"]["openai"] == {"api_key_set": True}
    (config,) = _lines(archive, "data/module_configs.ndjson")
    assert config["secrets_set"] == ["ai.api_key"]


async def _populate_other_marker(uid: str) -> None:
    from mate.api.db.engine import get_sessionmaker
    from mate.api.db.models import EventLog

    async with get_sessionmaker()() as s:
        s.add(
            _build(EventLog, id=str(uuid.uuid4()), user_id=uid, name="belongs to the other account")
        )
        await s.commit()


async def test_export_pages_through_large_tables(
    app: tuple[AsyncClient, dict[str, Any]], monkeypatch: pytest.MonkeyPatch
) -> None:
    from mate.api.db.engine import get_sessionmaker
    from mate.api.db.models import AnalyticsEvent, AnalyticsObjectRelation
    from mate.api.services import account_export

    monkeypatch.setattr(account_export, "_PAGE", 3)
    async with get_sessionmaker()() as s:
        for i in range(8):
            s.add(_build(AnalyticsEvent, user_id=ME, event_name=f"e{i}"))
            # Four key columns that share their first values: the page border falls between them.
            s.add(
                AnalyticsObjectRelation(
                    user_id=ME, src_object_id="a", tgt_object_id=f"b{i // 4}", qualifier=f"q{i % 4}"
                )
            )
        await s.commit()
    archive = await _export(app[0])
    events = _lines(archive, "data/usage/analytics_events.ndjson")
    assert [e["event_name"] for e in events] == [f"e{i}" for i in range(8)]
    relations = _lines(archive, "data/usage/analytics_object_relations.ndjson")
    assert len({(r["tgt_object_id"], r["qualifier"]) for r in relations}) == len(relations) == 8


async def test_a_slow_export_holds_no_database_connection(
    app: tuple[AsyncClient, dict[str, Any]], borrowed_connections: Callable[[], int]
) -> None:
    from mate.api.db.engine import get_sessionmaker
    from mate.api.db.models import User
    from mate.api.services.account_export import _ndjson

    rows = _ndjson(get_sessionmaker(), User, User.id == ME)
    before = borrowed_connections()
    assert await anext(rows)
    assert borrowed_connections() == before  # type: ignore[attr-defined]


async def test_export_links_expire_and_run_one_at_a_time(
    app: tuple[AsyncClient, dict[str, Any]], monkeypatch: pytest.MonkeyPatch
) -> None:
    from mate.api.routes import account

    c, _ = app
    first = (await c.post("/api/v1/account/export")).json()["path"]
    second = (await c.post("/api/v1/account/export")).json()["path"]
    assert (await c.get(first)).status_code == 404  # replaced by the second
    monkeypatch.setattr(account, "_running", {ME})
    assert (await c.get(second)).status_code == 409
    monkeypatch.setattr(account, "_running", {"a", "b", "c"})
    assert (await c.post("/api/v1/account/export")).status_code == 503
    monkeypatch.setattr(account, "_running", set())
    monkeypatch.setattr(account, "TICKET_SECONDS", -1)
    expired = (await c.post("/api/v1/account/export")).json()["path"]
    assert (await c.get(expired)).status_code == 404


@pytest.fixture
def keycloak(monkeypatch: pytest.MonkeyPatch) -> Iterator[list[str]]:
    from mate.api.auth import keycloak_admin as ka

    calls: list[str] = []

    async def delete_user(self: Any, user_id: str) -> ka.KeycloakDeleteResult:
        calls.append(user_id)
        return ka.KeycloakDeleteResult(deleted=True)

    monkeypatch.setattr(ka.KeycloakAdmin, "delete_user", delete_user)
    yield calls


async def _delete(c: AsyncClient, confirm: str = "DELETE") -> Any:
    return await c.request("DELETE", "/api/v1/account", json={"confirm": confirm})


async def test_deleting_the_account_leaves_no_row_and_no_file(
    app: tuple[AsyncClient, dict[str, Any]], keycloak: list[str]
) -> None:
    from mate.api.config import get_settings
    from mate.api.db.engine import get_sessionmaker
    from mate.api.db.models import (
        DeletedAccount,
        HubDataset,
        HubDatasetRevision,
        ModuleReview,
        User,
    )

    c, _ = app
    ids = await _populate(ME)
    assert len(await _rows_naming(ME)) > 25  # the seed reaches every table

    summary = (await c.get("/api/v1/account/summary")).json()
    assert (summary["event_logs"], summary["running_jobs"]) == (1, 1)
    assert (summary["published_datasets"], summary["approved_modules"]) == (1, 1)

    for wrong in ("", "delete", "yes"):
        assert (await _delete(c, wrong)).status_code == 422
    done = await _delete(c)
    assert done.status_code == 200, done.text
    assert done.json() == {
        "deleted": True,
        "sign_in_account_removed": True,
        "files_pending": False,
    }
    assert keycloak == [ME]

    assert await _rows_naming(ME) == {"deleted_accounts.user_id": 1}
    assert _paths_naming(ME) == []
    uploads = get_settings().uploaded_modules_dir
    assert not (uploads / MODULE).exists()
    async with get_sessionmaker()() as s:
        # What others use stays, without the person.
        assert (await s.get_one(HubDataset, ids["ds"])).created_by is None
        assert (await s.get_one(HubDatasetRevision, ids["rev"])).purged_by is None
        assert (await s.get_one(ModuleReview, SHARED_MODULE)).status == "approved"
        assert (uploads / SHARED_MODULE / "module.py").exists()
        assert await s.get(User, OTHER) is not None
        assert (await s.get_one(DeletedAccount, ME)).files_removed is True
    assert (await _delete(c)).status_code == 404


async def test_a_reviewer_account_cannot_be_deleted(
    app: tuple[AsyncClient, dict[str, Any]],
) -> None:
    c, state = app
    act_as(state, ME, ("user", "reviewer"))
    assert (await c.get("/api/v1/account/summary")).json()["can_delete"] is False
    assert (await _delete(c)).status_code == 403


async def test_an_old_token_does_not_bring_the_account_back(
    app: tuple[AsyncClient, dict[str, Any]],
    keycloak: list[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from fastapi import HTTPException

    from mate.api.auth import dependencies as deps
    from mate.api.auth.deleted_accounts import deletion
    from mate.api.db.engine import get_sessionmaker
    from mate.api.db.models import User

    claims: dict[str, object] = {}

    async def decode(_token: str) -> dict[str, object]:
        return claims

    monkeypatch.setattr(deps, "_decode_token", decode)

    async def sign_in(**given: object) -> int:
        claims.clear()
        claims.update({"sub": ME, **given})
        async with get_sessionmaker()() as s:
            try:
                await deps.get_current_user_and_claims("t", s)
            except HTTPException as exc:
                return exc.status_code
        return 200

    signed_in = int(datetime.now(UTC).timestamp()) - 600
    assert await sign_in(auth_time=signed_in, iat=signed_in) == 200
    with deletion(ME):  # a request that arrives while the deletion runs
        assert await sign_in(auth_time=signed_in, iat=signed_in) == 409
    assert (await _delete(app[0])).status_code == 200

    # The browser renewed its token after the deletion: still the old sign-in.
    later = int(datetime.now(UTC).timestamp()) + 60
    assert await sign_in(auth_time=signed_in, iat=later) == 401
    assert await sign_in(iat=signed_in) == 401
    assert await sign_in() == 401
    async with get_sessionmaker()() as s:
        assert await s.get(User, ME) is None
    # Signing in again starts a new account.
    assert await sign_in(auth_time=later, iat=later) == 200


async def test_a_restored_backup_does_not_bring_a_deleted_account_back(
    app: tuple[AsyncClient, dict[str, Any]], keycloak: list[str]
) -> None:
    from datetime import timedelta

    from mate.api.auth.keycloak_admin import get_keycloak_admin
    from mate.api.db.engine import get_sessionmaker
    from mate.api.db.models import DeletedAccount, User
    from mate.api.jobs.runtime import get_job_runtime
    from mate.api.modules.loader import get_module_loader
    from mate.api.services.user_deletion import finish_deletions, repeat_deletions

    async def restored(created_at: datetime | None) -> None:
        """The state of a backup: it knows nothing of the deletion, the files are back."""
        await _remove_seeded()
        if created_at is not None:
            async with get_sessionmaker()() as s:
                s.add_all([User(id=ME, created_at=created_at), User(id=OTHER)])
                await s.commit()
            await _populate(ME)

    async def start() -> int:
        return await repeat_deletions(
            get_sessionmaker(), get_job_runtime(), get_module_loader(), get_keycloak_admin()
        )

    await _populate(ME)
    assert (await _delete(app[0])).status_code == 200

    await restored(_now() - timedelta(days=3))
    assert await start() == 1
    assert keycloak == [ME, ME]
    assert await _rows_naming(ME) == {"deleted_accounts.user_id": 1}
    assert _paths_naming(ME) == []
    assert await start() == 0

    # The backup is from after the deletion, but its files are older.
    await restored(None)
    (left := _list_of_deletions().parent / "users" / ME / "x").mkdir(parents=True)
    assert await start() == 0
    await finish_deletions(get_sessionmaker())
    assert not left.exists()

    # Someone who signed in again after the deletion keeps the new account.
    await restored(_now() + timedelta(seconds=1))
    assert await start() == 0
    assert _paths_naming(ME)

    # A table with a deletion the list does not have (written by a version before it).
    _list_of_deletions().write_text("not a line\n")
    async with get_sessionmaker()() as s:
        await s.merge(DeletedAccount(user_id=OTHER, deleted_at=_now(), files_removed=True))
        await s.commit()
    assert await start() == 0
    assert OTHER in _list_of_deletions().read_text()


async def test_files_that_could_not_be_removed_are_retried(
    app: tuple[AsyncClient, dict[str, Any]],
    keycloak: list[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from datetime import timedelta

    from mate.api.db.engine import get_sessionmaker
    from mate.api.db.models import DeletedAccount
    from mate.api.services import user_deletion

    await _populate(ME)
    real = user_deletion.remove_files

    def broken(_user_id: str) -> None:
        raise OSError("disk says no")

    monkeypatch.setattr(user_deletion, "remove_files", broken)
    done = (await _delete(app[0])).json()
    assert (done["deleted"], done["files_pending"]) == (True, True)
    assert _paths_naming(ME)
    monkeypatch.setattr(user_deletion, "remove_files", real)
    assert await user_deletion.finish_deletions(get_sessionmaker()) == 0
    assert _paths_naming(ME) == []

    # The record itself goes once no old sign-in can still be valid.
    async with get_sessionmaker()() as s:
        row = await s.get_one(DeletedAccount, ME)
        assert row.files_removed is True
        row.deleted_at -= user_deletion.KEEP_RECORD + timedelta(days=1)
        await s.commit()
    line = _list_of_deletions().read_text()
    assert ME in line
    old = datetime.fromisoformat(line.split()[0]) - user_deletion.KEEP_RECORD - timedelta(days=1)
    _list_of_deletions().write_text(f"{old.isoformat()} {ME}\n")
    assert await user_deletion.finish_deletions(get_sessionmaker()) == 1
    assert _list_of_deletions().read_text() == ""


@pytest.mark.parametrize("odd", ["", ".", "..", "a/b", "../x"])
def test_an_odd_id_never_deletes_a_parent_folder(odd: str, tmp_path: Path) -> None:
    from mate.api.services.user_deletion import remove_files

    with pytest.raises(ValueError):
        remove_files(odd)
