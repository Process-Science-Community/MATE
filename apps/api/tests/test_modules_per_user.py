"""Per-user module ownership: default seeding, restore, lock, upload guards.

Covers the multi-user module layer (§ per-user modules):

- a fresh user is auto-seeded the repo default set on first list;
- `restore-defaults` re-adds an intentionally-removed default;
- uninstalling a default removes only the user's row, never the repo code;
- uploads can't clobber a default id or another user's id.
"""

from __future__ import annotations

import asyncio
import io
import zipfile

import pytest
from httpx import AsyncClient
from sqlalchemy import delete

from tests.conftest import TEST_USER_ID
from tests.guide_text import GUIDE_FILENAME, minimal_guide

_DEFAULTS_SEEDED_KEY = "modules_defaults_seeded"
OTHER_USER_ID = "00000000-0000-7000-8000-0000000000ff"


def _module_zip(
    module_id: str,
    *,
    body_marker: str = "",
    with_guide: bool = True,
    guide_text: str | None = None,
) -> bytes:
    """A minimal, valid uploadable module archive declaring *module_id*.

    ``body_marker`` injects a comment into ``module.py`` so callers can produce
    byte-*different* variants under the *same* id (distinct content hash) to
    exercise the collision/reject paths. The default (empty) always yields
    byte-identical content for a given id, so two calls hash the same.

    The archive carries a valid ``HOW_TO_USE.md`` (compulsory for uploads);
    ``with_guide=False`` omits it and ``guide_text`` replaces it, to exercise the
    rejection paths.
    """
    marker = f"    # variant: {body_marker}\n" if body_marker else ""
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, mode="w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr(
            f"{module_id}/manifest.yaml",
            f"id: {module_id}\nname: {module_id}\nversion: 0.0.1\n"
            "sdk: '>=0.3,<1.0'\ncategory: foundation\n"
            "requirements:\n  event_log:\n    required_columns: [case_id, activity, timestamp]\n"
            "    min_events: 1\n    min_cases: 1\n"
            "provides: []\nconsumes: []\n"
            "dependencies:\n  python:\n    inherit: []\n    isolation: in_process\n",
        )
        zf.writestr(
            f"{module_id}/module.py",
            (
                "from mate.sdk import Module, ModuleContext, route\n\n"
                "class TheModule(Module):\n"
                f'    id = "{module_id}"\n'
                f"{marker}"
                "\n"
                '    @route.get("/ping")\n'
                "    async def ping(self, ctx: ModuleContext) -> dict[str, str]:\n"
                '        return {"id": ctx.module_id}\n'
            ),
        )
        if with_guide:
            zf.writestr(
                f"{module_id}/{GUIDE_FILENAME}",
                minimal_guide(module_id) if guide_text is None else guide_text,
            )
    return buf.getvalue()


async def _add_install_row(user_id: str, module_id: str, source: str = "upload") -> None:
    """Grant *user_id* ownership of *module_id* (creating the user if needed)."""
    from mate.api.db.engine import get_sessionmaker
    from mate.api.db.models import ModuleInstall, User

    sm = get_sessionmaker()
    async with sm() as s:
        if await s.get(User, user_id) is None:
            s.add(User(id=user_id, email=f"{user_id}@mate.local"))
            await s.flush()
        if await s.get(ModuleInstall, (user_id, module_id)) is None:
            s.add(ModuleInstall(user_id=user_id, module_id=module_id, source=source))
        await s.commit()


async def _remove_install_row(user_id: str, module_id: str) -> None:
    from mate.api.db.engine import get_sessionmaker
    from mate.api.db.models import ModuleInstall

    sm = get_sessionmaker()
    async with sm() as s:
        await s.execute(
            delete(ModuleInstall).where(
                ModuleInstall.user_id == user_id, ModuleInstall.module_id == module_id
            )
        )
        await s.commit()


async def _reset_user_modules(user_id: str = TEST_USER_ID) -> None:
    """Clear a user's install rows + the seeded flag for a deterministic slate."""
    from mate.api.db.engine import get_sessionmaker
    from mate.api.db.models import ModuleInstall, UserSetting

    sm = get_sessionmaker()
    async with sm() as s:
        await s.execute(delete(ModuleInstall).where(ModuleInstall.user_id == user_id))
        await s.execute(
            delete(UserSetting).where(
                UserSetting.user_id == user_id, UserSetting.key == _DEFAULTS_SEEDED_KEY
            )
        )
        await s.commit()


async def _install_row_source(user_id: str, module_id: str) -> str | None:
    from mate.api.db.engine import get_sessionmaker
    from mate.api.db.models import ModuleInstall

    sm = get_sessionmaker()
    async with sm() as s:
        row = await s.get(ModuleInstall, (user_id, module_id))
        return None if row is None else row.source


async def _set_seeded_record(value, user_id: str = TEST_USER_ID) -> None:
    """Force the per-user "defaults already offered" record to *value* (a list,
    a legacy bare ``True``, or ``None`` to clear)."""
    from mate.api.db.engine import get_sessionmaker
    from mate.api.db.models import UserSetting

    sm = get_sessionmaker()
    async with sm() as s:
        row = await s.get(UserSetting, (user_id, _DEFAULTS_SEEDED_KEY))
        if value is None:
            if row is not None:
                await s.delete(row)
        elif row is None:
            s.add(UserSetting(user_id=user_id, key=_DEFAULTS_SEEDED_KEY, value_json=value))
        else:
            row.value_json = value
        await s.commit()


async def _seeded_record(user_id: str = TEST_USER_ID):
    from mate.api.db.engine import get_sessionmaker
    from mate.api.db.models import UserSetting

    sm = get_sessionmaker()
    async with sm() as s:
        row = await s.get(UserSetting, (user_id, _DEFAULTS_SEEDED_KEY))
        return None if row is None else row.value_json


async def _await_job(client: AsyncClient, job_id: str) -> dict:
    for _ in range(50):
        d = await client.get(f"/api/v1/jobs/{job_id}")
        if d.status_code == 200 and d.json()["status"] in {"completed", "failed"}:
            return d.json()
        await asyncio.sleep(0.1)
    raise AssertionError(f"job {job_id} did not settle")


@pytest.mark.asyncio
async def test_list_modules_auto_seeds_defaults(
    client_with_sample_mod_fresh: AsyncClient,
) -> None:
    """A user with no install rows gets the repo defaults on first list."""
    await _reset_user_modules()

    resp = await client_with_sample_mod_fresh.get("/api/v1/modules")
    assert resp.status_code == 200
    assert "sample_mod" in [m["id"] for m in resp.json()]

    # The seeded row is tagged source="default" (not "upload").
    assert await _install_row_source(TEST_USER_ID, "sample_mod") == "default"


@pytest.mark.asyncio
async def test_parallel_first_requests_of_a_new_user_all_succeed(
    client_with_sample_mod_fresh: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The first page view asks for the module list several times at once. The request that
    comes second must not fail because the other one already recorded the defaults."""
    from mate.api.db.engine import get_sessionmaker
    from mate.api.routes import modules as routes

    await _reset_user_modules()
    real_seed = routes.seed_default_modules
    overtaken = False

    async def seed_after_a_faster_request(session, user_id, module_ids):
        nonlocal overtaken
        if not overtaken:
            overtaken = True
            async with get_sessionmaker()() as other:
                await routes._reconcile_default_modules(other, user_id, set(module_ids))
                await other.commit()
        await real_seed(session, user_id, module_ids)

    monkeypatch.setattr(routes, "seed_default_modules", seed_after_a_faster_request)
    resp = await client_with_sample_mod_fresh.get("/api/v1/modules")

    assert overtaken
    assert resp.status_code == 200, resp.text
    assert "sample_mod" in [m["id"] for m in resp.json()]
    assert await _seeded_record() == ["sample_mod"]


@pytest.mark.asyncio
async def test_list_grants_newly_bundled_default_to_seeded_user(
    client_with_sample_mod_fresh: AsyncClient,
) -> None:
    """A default that appears *after* a user was seeded is granted on next list.

    Simulate an already-seeded user whose recorded set predates `sample_mod`
    (e.g. it was bundled later): listing should grant it and extend the record.
    """
    await _reset_user_modules()
    # User previously seeded with some other default; `sample_mod` is "new".
    await _set_seeded_record(["some_old_default"])

    resp = await client_with_sample_mod_fresh.get("/api/v1/modules")
    assert resp.status_code == 200
    assert "sample_mod" in [m["id"] for m in resp.json()]
    assert await _install_row_source(TEST_USER_ID, "sample_mod") == "default"
    assert "sample_mod" in (await _seeded_record())


@pytest.mark.asyncio
async def test_list_legacy_bool_flag_migrates_and_reconciles(
    client_with_sample_mod_fresh: AsyncClient,
) -> None:
    """A legacy one-shot ``True`` flag reconciles the full set once, then becomes
    an id list so removals stick afterwards."""
    await _reset_user_modules()
    await _set_seeded_record(True)  # legacy flag, no ids recorded

    resp = await client_with_sample_mod_fresh.get("/api/v1/modules")
    assert resp.status_code == 200
    assert await _install_row_source(TEST_USER_ID, "sample_mod") == "default"
    record = await _seeded_record()
    assert isinstance(record, list) and "sample_mod" in record


@pytest.mark.asyncio
async def test_list_does_not_resurrect_removed_default(
    client_with_sample_mod: AsyncClient,
) -> None:
    """Once a default is in the recorded set, uninstalling it and re-listing must
    not bring it back (only explicit restore-defaults does)."""
    # First list records `sample_mod` as offered.
    assert (await client_with_sample_mod.get("/api/v1/modules")).status_code == 200
    assert "sample_mod" in (await _seeded_record())

    deleted = await client_with_sample_mod.delete("/api/v1/modules/sample_mod")
    assert deleted.status_code == 204

    resp = await client_with_sample_mod.get("/api/v1/modules")
    assert resp.status_code == 200
    assert "sample_mod" not in [m["id"] for m in resp.json()]
    assert await _install_row_source(TEST_USER_ID, "sample_mod") is None


@pytest.mark.asyncio
async def test_restore_defaults_re_adds_removed_default(
    client_with_sample_mod: AsyncClient,
) -> None:
    """Uninstalling a default (unlocked) then restoring re-grants ownership."""
    # Remove the default for this user.
    deleted = await client_with_sample_mod.delete("/api/v1/modules/sample_mod")
    assert deleted.status_code == 204
    assert await _install_row_source(TEST_USER_ID, "sample_mod") is None

    restored = await client_with_sample_mod.post("/api/v1/modules/restore-defaults")
    assert restored.status_code == 200
    assert "sample_mod" in restored.json()["restored"]
    assert await _install_row_source(TEST_USER_ID, "sample_mod") == "default"


@pytest.mark.asyncio
async def test_uninstall_default_keeps_repo_files(
    client_with_sample_mod: AsyncClient,
) -> None:
    """Uninstalling a default drops only the user's row - repo code survives."""
    from mate.api.config import get_settings

    module_py = get_settings().modules_dir / "sample_mod" / "module.py"
    assert module_py.exists()

    deleted = await client_with_sample_mod.delete("/api/v1/modules/sample_mod")
    assert deleted.status_code == 204

    # Ownership row gone, but the shared on-disk default code is untouched.
    assert await _install_row_source(TEST_USER_ID, "sample_mod") is None
    assert module_py.exists()


@pytest.mark.asyncio
async def test_upload_rejects_default_id(
    client_with_sample_mod: AsyncClient,
) -> None:
    """An upload whose id collides with a default must fail loudly and never
    overwrite the default's repo code."""
    from mate.api.config import get_settings

    module_py = get_settings().modules_dir / "sample_mod" / "module.py"
    before = module_py.read_text()

    resp = await client_with_sample_mod.post(
        "/api/v1/modules/install",
        files={"file": ("sample_mod.zip", _module_zip("sample_mod"), "application/zip")},
    )
    assert resp.status_code == 202
    body = await _await_job(client_with_sample_mod, resp.json()["job_id"])
    assert body["status"] == "failed", body
    msg = ((body.get("message") or "") + (body.get("error") or "")).lower()
    assert "default" in msg

    # The repo default's code was not clobbered.
    assert module_py.read_text() == before


async def _upload(client: AsyncClient, module_id: str, **zip_kwargs) -> dict:
    """Upload a module archive and return its settled job body."""
    resp = await client.post(
        "/api/v1/modules/install",
        files={
            "file": (f"{module_id}.zip", _module_zip(module_id, **zip_kwargs), "application/zip")
        },
    )
    assert resp.status_code == 202
    return await _await_job(client, resp.json()["job_id"])


@pytest.mark.asyncio
async def test_upload_same_module_shared_across_users(
    client_with_sample_mod: AsyncClient,
) -> None:
    """Two users uploading byte-identical code share one loaded instance; the
    second uploader gains ownership without a reload. The sameness check compares
    pristine content hashes, so it is immune to post-install folder mutation (a
    synthesised ``pyproject.toml`` landing in the loaded folder)."""
    from mate.api.config import get_settings
    from mate.api.modules import get_module_loader

    # User A (the test client) uploads and loads the module.
    body = await _upload(client_with_sample_mod, "shared_mod")
    assert body["status"] == "completed", body

    loader = get_module_loader()
    assert "shared_mod" in loader.loaded
    instance_before = loader.loaded["shared_mod"].instance

    # Simulate install-time mutation: a synthesised pyproject.toml lands in the
    # loaded folder. The pristine sidecar must keep this out of the comparison.
    target = get_settings().uploaded_modules_dir / "shared_mod"
    (target / "pyproject.toml").write_text("[project]\nname = 'x'\n")

    # Hand the module to OTHER as its sole owner; the client (user B) doesn't own it.
    await _remove_install_row(TEST_USER_ID, "shared_mod")
    await _add_install_row(OTHER_USER_ID, "shared_mod")

    # User B uploads the byte-identical module → reuse (not reject, not reload).
    body = await _upload(client_with_sample_mod, "shared_mod")
    assert body["status"] == "completed", body

    # Both own it; the loaded instance was reused, not re-instantiated.
    assert await _install_row_source(OTHER_USER_ID, "shared_mod") == "upload"
    assert await _install_row_source(TEST_USER_ID, "shared_mod") == "upload"
    assert loader.loaded["shared_mod"].instance is instance_before


@pytest.mark.asyncio
async def test_upload_rejects_other_users_id(
    client_with_sample_mod: AsyncClient,
) -> None:
    """An upload whose id is owned by another user but whose *code differs* must
    fail - shared in-process code can't diverge under one id."""
    from mate.api.modules import get_module_loader

    # A real, loaded install; then hand sole ownership to OTHER.
    assert (await _upload(client_with_sample_mod, "foreign_mod"))["status"] == "completed"
    assert "foreign_mod" in get_module_loader().loaded
    await _remove_install_row(TEST_USER_ID, "foreign_mod")
    await _add_install_row(OTHER_USER_ID, "foreign_mod")

    # User B uploads DIFFERENT code under the same id → reject.
    body = await _upload(client_with_sample_mod, "foreign_mod", body_marker="divergent")
    assert body["status"] == "failed", body
    msg = ((body.get("message") or "") + (body.get("error") or "")).lower()
    assert "different module" in msg or "rename" in msg


@pytest.mark.asyncio
async def test_upload_coowned_blocks_code_change(
    client_with_sample_mod: AsyncClient,
) -> None:
    """Once an id is co-owned, even the original owner can't change its code."""
    assert (await _upload(client_with_sample_mod, "co_mod"))["status"] == "completed"
    # A second user co-owns the identical code (as if they uploaded it too).
    await _add_install_row(OTHER_USER_ID, "co_mod")

    # The original owner (the client) tries to push a different version → reject.
    body = await _upload(client_with_sample_mod, "co_mod", body_marker="v2")
    assert body["status"] == "failed", body
    msg = ((body.get("message") or "") + (body.get("error") or "")).lower()
    assert "uninstall" in msg or "rename" in msg


@pytest.mark.asyncio
async def test_uninstall_coowned_keeps_shared_module(
    client_with_sample_mod: AsyncClient,
) -> None:
    """Uninstalling one of two owners leaves the shared code on disk + loaded -
    reuse grants a *real* ownership row that reference-counts the artifact."""
    from mate.api.config import get_settings
    from mate.api.db.engine import get_sessionmaker
    from mate.api.modules import get_module_loader
    from mate.api.modules.installs import owner_count

    assert (await _upload(client_with_sample_mod, "gc_mod"))["status"] == "completed"
    await _add_install_row(OTHER_USER_ID, "gc_mod")

    loader = get_module_loader()
    target = get_settings().uploaded_modules_dir / "gc_mod"
    assert target.exists() and "gc_mod" in loader.loaded

    # The client (one of two owners) uninstalls → the shared artifact survives.
    resp = await client_with_sample_mod.delete("/api/v1/modules/gc_mod")
    assert resp.status_code == 204

    sm = get_sessionmaker()
    async with sm() as s:
        assert await owner_count(s, "gc_mod") == 1
    assert target.exists(), "co-owned module wrongly torn down"
    assert "gc_mod" in loader.loaded
