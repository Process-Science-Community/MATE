"""Shared test fixtures.

The API is run against an isolated DATA_DIR per test session so SQLite, the
job runtime, and any Parquet output land in a tmp dir.

Backends (01-foundation §3.2): ``MATE_TEST_DB=sqlite`` (default) builds the
session DB with ``create_all``; ``MATE_TEST_DB=pg`` clones it from a template
migrated with ``alembic upgrade head`` on the server in ``MATE_TEST_PG_URL``.
Tests marked ``pg`` need that server and are deselected when the URL is unset;
``pg_parity`` files run on whichever backend ``MATE_TEST_DB`` selects.
"""

from __future__ import annotations

import asyncio
import contextlib
import os
import shutil
from collections.abc import AsyncIterator, Iterator
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest
from httpx import ASGITransport, AsyncClient

if TYPE_CHECKING:
    from mate.api.storage.config import StorageSettings


@pytest.fixture(scope="session")
def event_loop() -> Iterator[asyncio.AbstractEventLoop]:
    loop = asyncio.new_event_loop()
    yield loop
    loop.close()


TEST_USER_ID = "00000000-0000-7000-8000-000000000001"
TEST_USER_EMAIL = "test@mate.local"

# --------------------------------------------------------------------------- #
# Backend switch and the pg deselection guard.
# --------------------------------------------------------------------------- #

_PG_TESTS_DIR = Path(__file__).parent / "pg"
_PG_DESELECTED = pytest.StashKey[int]()


def _test_db() -> str:
    return os.environ.get("MATE_TEST_DB", "sqlite")


def pytest_configure(config: pytest.Config) -> None:
    backend = _test_db()
    if backend not in ("sqlite", "pg"):
        raise pytest.UsageError(f"MATE_TEST_DB must be 'sqlite' or 'pg', got {backend!r}")
    if backend == "pg" and not os.environ.get("MATE_TEST_PG_URL"):
        raise pytest.UsageError("MATE_TEST_DB=pg needs MATE_TEST_PG_URL (run `make ci-pg`)")


@pytest.hookimpl(tryfirst=True)  # before `-m` selection, so it sees the added marker
def pytest_collection_modifyitems(config: pytest.Config, items: list[pytest.Item]) -> None:
    for item in items:
        if _PG_TESTS_DIR in item.path.parents:
            item.add_marker(pytest.mark.pg)
    if os.environ.get("MATE_TEST_PG_URL"):
        return
    # No server: deselect, never skip. A skip would read as "ran and was fine".
    keep = [i for i in items if i.get_closest_marker("pg") is None]
    dropped = [i for i in items if i.get_closest_marker("pg") is not None]
    config.stash[_PG_DESELECTED] = len(dropped)
    if dropped:
        config.hook.pytest_deselected(items=dropped)
        items[:] = keep


def pytest_sessionfinish(session: pytest.Session) -> None:
    # xdist: workers collect, the controller prints; hand the count over.
    workeroutput = getattr(session.config, "workeroutput", None)
    if workeroutput is not None:
        workeroutput["pg_deselected"] = session.config.stash.get(_PG_DESELECTED, 0)


@pytest.hookimpl(optionalhook=True)
def pytest_testnodedown(node: Any, error: object) -> None:
    n = int(getattr(node, "workeroutput", {}).get("pg_deselected", 0))
    config: pytest.Config = node.config
    config.stash[_PG_DESELECTED] = max(config.stash.get(_PG_DESELECTED, 0), n)


def pytest_terminal_summary(terminalreporter: Any, config: pytest.Config) -> None:
    n = config.stash.get(_PG_DESELECTED, 0)
    if n:
        terminalreporter.write_line(f"{n} Postgres tests deselected; run make ci-pg", yellow=True)


def live_job_owner() -> str | None:
    """``worker_id`` for a ``running`` job row a test inserts by hand: the app's own
    job runtime when one runs, else None.

    Under the J3 claim queue a ``running`` row owned by no live worker is a dead
    owner's job, and the app's ``jobs.dead_owner_sweep`` tick (every few seconds)
    settles it - mid-test, if the tick falls there. Owned by the app's live
    worker it stays ``running`` (the owner's heartbeat only touches jobs it runs).
    """
    from mate.api.jobs.runtime import get_job_runtime

    try:
        return get_job_runtime().worker_id
    except RuntimeError:
        return None


def seed_test_user(engine: Any) -> None:
    """Insert the ``TEST_USER_ID`` row route handlers expect (JWT is stubbed out)."""
    from datetime import UTC, datetime

    from sqlalchemy.orm import Session

    from mate.api.db.models import User

    with Session(engine) as s:
        if s.get(User, TEST_USER_ID) is None:
            s.add(
                User(
                    id=TEST_USER_ID,
                    email=TEST_USER_EMAIL,
                    preferred_username="test",
                    name="Test User",
                    created_at=datetime.now(UTC).replace(tzinfo=None),
                    last_seen_at=datetime.now(UTC).replace(tzinfo=None),
                )
            )
            s.commit()


def stamp_image_head(engine: Any, revisions: Any = None) -> None:
    """Set ``alembic_version`` to ``revisions`` (default: this checkout's heads)."""
    from sqlalchemy import text

    from mate.api.db.migrate import image_heads

    revs = sorted(image_heads()) if revisions is None else list(revisions)
    with engine.begin() as conn:
        conn.execute(
            text(
                "CREATE TABLE IF NOT EXISTS alembic_version "
                "(version_num VARCHAR(32) NOT NULL PRIMARY KEY)"
            )
        )
        conn.execute(text("DELETE FROM alembic_version"))
        for rev in revs:
            conn.execute(text("INSERT INTO alembic_version (version_num) VALUES (:r)"), {"r": rev})


@pytest.fixture(scope="session")
def session_data_dir(tmp_path_factory: pytest.TempPathFactory) -> Iterator[Path]:
    root = tmp_path_factory.mktemp("ff-data")
    (root / "users" / TEST_USER_ID / "event_logs").mkdir(parents=True)
    (root / "users" / TEST_USER_ID / "module_results").mkdir(parents=True)
    yield root
    shutil.rmtree(root, ignore_errors=True)


@pytest.fixture(scope="session", autouse=True)
def _configure_env(session_data_dir: Path) -> Iterator[None]:
    os.environ["DATA_DIR"] = str(session_data_dir)
    os.environ["WORKER_CONCURRENCY"] = "1"
    # Upload is off by default (no sandbox); the upload tests exercise the
    # feature itself, test_module_upload_toggle covers the off switch.
    os.environ["MODULE_UPLOAD_ENABLED"] = "true"
    # Default modules dir: an empty subdir so unrelated tests don't see the fixture mod.
    empty_modules = session_data_dir / "modules-empty"
    empty_modules.mkdir(exist_ok=True)
    os.environ["MODULES_DIR"] = str(empty_modules)
    from mate.api import config as cfg

    if _test_db() == "pg":
        # The template already holds the migrated schema and the test user.
        from .pg import _db

        server = _db.server_from_env()
        template = _db.ensure_template(server, seed=seed_test_user)
        session_db = _db.clone(server, template, _db.session_db_name())
        os.environ["DATABASE_URL"] = session_db.url("asyncpg")
        # Keep each xdist worker inside the lane's connection budget (§3.4).
        os.environ["DB_POOL_SIZE"] = "3"
        os.environ["DB_MAX_OVERFLOW"] = "2"
        cfg.get_settings.cache_clear()
        try:
            yield
        finally:
            _db.drop(server, session_db.name)
        return

    os.environ["DATABASE_URL"] = f"sqlite+aiosqlite:///{session_data_dir}/metadata.db"
    # Force the lru_cache'd settings to be re-read.
    cfg.get_settings.cache_clear()

    from sqlalchemy import create_engine

    from mate.api.db.dialect import sync_url
    from mate.api.db.models import Base

    engine = create_engine(sync_url(os.environ["DATABASE_URL"]), future=True)
    Base.metadata.create_all(engine)
    # create_all == head: stamp it, as `alembic upgrade head` would, so the
    # lifespan's schema gate (04 §3.8.3) passes.
    stamp_image_head(engine)
    # Seed the test user so route handlers don't need to JIT-create one (the
    # JIT path goes through JWT validation, which we stub out below).
    seed_test_user(engine)
    engine.dispose()

    yield


if _test_db() == "pg":

    @pytest.fixture(autouse=True)
    async def _dispose_engine_in_test_loop() -> AsyncIterator[None]:
        """Close the app engine's pool inside the loop that opened it.

        pytest-asyncio gives every test its own event loop. asyncpg connections are
        bound to the loop they were opened in, so a pooled connection left over from
        an earlier test fails with "attached to a different loop" (aiosqlite runs in
        a thread and never noticed). The ``client`` fixture's lifespan already
        disposes; this covers tests that use ``get_sessionmaker()`` directly.
        """
        yield
        from mate.api.db.engine import dispose_engine

        await dispose_engine()


@pytest.fixture(scope="session")
def _sync_engine(_configure_env: None) -> Iterator[Any]:
    """A plain sync engine on the session DB, for fixtures that run outside a loop."""
    from sqlalchemy import create_engine

    from mate.api.db.dialect import sync_url

    engine = create_engine(sync_url(os.environ["DATABASE_URL"]), future=True)
    yield engine
    engine.dispose()


@pytest.fixture(autouse=True)
def _reset_admin_module_defaults(_sync_engine: Any) -> None:
    """Drop the admin module-default overrides before every test.

    ``modules.default_ids`` / ``modules.default_excluded_ids`` are *system*-wide
    ``SystemSetting`` rows living in the session-scoped SQLite DB, so an admin
    test that withholds a bundled default (``test_admin_modules.py``) reshapes
    the effective default set for every test that runs after it - which is how
    ``test_modules_per_user.py`` came to pass alone but fail in a full run.
    Clearing them up front keeps default resolution independent of file order.
    The admin ``precompute`` overrides get the same treatment: one test flipping a
    module to eager must not make it run on every later import.
    """
    from sqlalchemy import delete
    from sqlalchemy.orm import Session

    from mate.api.db.models import SystemSetting
    from mate.api.modules.defaults import (
        ADMIN_DEFAULTS_KEY,
        EXCLUDED_DEFAULTS_KEY,
        PRECOMPUTE_OVERRIDES_KEY,
    )

    with Session(_sync_engine) as s:
        s.execute(
            delete(SystemSetting).where(
                SystemSetting.key.in_(
                    [ADMIN_DEFAULTS_KEY, EXCLUDED_DEFAULTS_KEY, PRECOMPUTE_OVERRIDES_KEY]
                )
            )
        )
        s.commit()


def _override_current_user_for_tests(app) -> None:
    """Bypass JWT validation by overriding ``get_current_user`` in the app.

    All routes that depend on ``CurrentUserDep`` route through
    ``mate.api.auth.dependencies.get_current_user``. FastAPI's
    ``dependency_overrides`` swaps it out at the app level - far cleaner than
    forging a token + JWKS for every test.
    """
    from mate.api.auth.dependencies import (
        CurrentUser,
        get_current_user,
    )

    fake_user = CurrentUser(
        id=TEST_USER_ID,
        email=TEST_USER_EMAIL,
        preferred_username="test",
        name="Test User",
        roles=("user",),
    )

    async def _fake_current_user():
        return fake_user

    app.dependency_overrides[get_current_user] = _fake_current_user


@pytest.fixture
async def client() -> AsyncIterator[AsyncClient]:
    from mate.api.main import create_app

    app = create_app()
    _override_current_user_for_tests(app)
    transport = ASGITransport(app=app)
    async with (
        AsyncClient(transport=transport, base_url="http://testserver") as c,
        app.router.lifespan_context(app),
    ):
        yield c


async def _seed_module_installs_for_test_user() -> None:
    """Grant the test user ownership of every loaded module.

    Module visibility is per-user (``module_installs``); the loader loads the
    fixture module into the process but doesn't record ownership. Real installs
    do that in the install job - here we seed it so the sample module shows up
    in the test user's listing.
    """
    from mate.api.db.engine import get_sessionmaker
    from mate.api.modules import get_module_loader
    from mate.api.modules.installs import record_install

    loader = get_module_loader()
    sm = get_sessionmaker()
    async with sm() as session:
        for manifest in loader.manifests():
            await record_install(session, TEST_USER_ID, manifest.id, "upload")
        await session.commit()


@contextlib.asynccontextmanager
async def _sample_mod_client(
    tmp_path: Path, *, seed: bool, mod: str = "sample_mod", admin: bool = False
) -> AsyncIterator[AsyncClient]:
    """Spin up the app with a fixture module (`mod`) as a default module.

    Copies the fixture into a tmp dir and points MODULES_DIR at it for the
    duration so `mod` is treated as a repo default (it lives under the defaults
    root). ``seed`` pre-grants the test user ownership of every loaded module
    (skip it to exercise the lazy default-seeding path).
    """
    src = Path(__file__).parent / "fixtures" / "modules" / mod
    dst = tmp_path / "modules" / mod
    shutil.copytree(src, dst)

    prev_modules = os.environ.get("MODULES_DIR")
    os.environ["MODULES_DIR"] = str(tmp_path / "modules")

    from mate.api import config as cfg

    cfg.get_settings.cache_clear()
    # Uploads land under the shared session data_dir; clear the root so a
    # successful upload in one test isn't rediscovered/loaded by the next.
    shutil.rmtree(cfg.get_settings().uploaded_modules_dir, ignore_errors=True)

    try:
        from mate.api.main import create_app

        app = create_app()
        _override_current_user_for_tests(app)
        if admin:
            from mate.api.auth.dependencies import CurrentUser, get_current_user

            admin_user = CurrentUser(
                id=TEST_USER_ID,
                email=TEST_USER_EMAIL,
                preferred_username="test",
                name="Test User",
                roles=("user", "admin"),
            )

            async def _admin_user() -> CurrentUser:
                return admin_user

            app.dependency_overrides[get_current_user] = _admin_user
        transport = ASGITransport(app=app)
        async with (
            AsyncClient(transport=transport, base_url="http://testserver") as c,
            app.router.lifespan_context(app),
        ):
            if seed:
                await _seed_module_installs_for_test_user()
            yield c
    finally:
        if prev_modules is None:
            os.environ.pop("MODULES_DIR", None)
        else:
            os.environ["MODULES_DIR"] = prev_modules
        cfg.get_settings.cache_clear()


@pytest.fixture
async def client_with_sample_mod(tmp_path: Path) -> AsyncIterator[AsyncClient]:
    async with _sample_mod_client(tmp_path, seed=True) as c:
        yield c


@pytest.fixture
async def client_with_sample_mod_fresh(tmp_path: Path) -> AsyncIterator[AsyncClient]:
    """Test user NOT pre-seeded - exercises lazy default seeding."""
    async with _sample_mod_client(tmp_path, seed=False) as c:
        yield c


@pytest.fixture
async def admin_client_with_sample_cards(tmp_path: Path) -> AsyncIterator[AsyncClient]:
    """Admin-role app with the `sample_cards` fixture (config + ai + model cards)
    loaded - for the per-card admin-control tests. The admin user is also the
    module owner, so it can both lock cards (admin API) and view them (/config)."""
    async with _sample_mod_client(tmp_path, seed=True, mod="sample_cards", admin=True) as c:
        yield c


# --------------------------------------------------------------------------- #
# Multi-user harness: one app, the current identity swapped mid-test.
# --------------------------------------------------------------------------- #


def make_user(uid: str, roles: tuple[str, ...] = ("user",)):
    from mate.api.auth.dependencies import CurrentUser

    return CurrentUser(
        id=uid,
        email=f"{uid}@mate.local",
        preferred_username=uid[:8],
        name=uid[:8],
        roles=roles,
    )


async def seed_users(user_ids: tuple[str, ...]) -> None:
    from datetime import UTC, datetime

    from mate.api.db.engine import get_sessionmaker
    from mate.api.db.models import User

    now = datetime.now(UTC).replace(tzinfo=None)
    async with get_sessionmaker()() as s:
        for uid in user_ids:
            if await s.get(User, uid) is None:
                s.add(
                    User(
                        id=uid,
                        email=f"{uid}@mate.local",
                        preferred_username=uid[:8],
                        name=uid[:8],
                        created_at=now,
                        last_seen_at=now,
                    )
                )
        await s.commit()


@contextlib.asynccontextmanager
async def multi_user_client(
    user_ids: tuple[str, ...] = (),
    *,
    mods: tuple[str, ...] = (),
    tmp_path: Path | None = None,
) -> AsyncIterator[tuple[AsyncClient, dict[str, Any]]]:
    """App whose current user is ``state["user"]`` (switch with :func:`act_as`).

    Starts as ``TEST_USER_ID`` with role ``user``; ``user_ids`` are seeded as
    ``users`` rows. ``mods`` (fixture module names, needs ``tmp_path``) are loaded
    as defaults and installed for every listed user.
    """
    from mate.api import config as cfg

    prev_modules = os.environ.get("MODULES_DIR")
    if mods:
        assert tmp_path is not None, "mods need tmp_path"
        for name in mods:
            shutil.copytree(
                Path(__file__).parent / "fixtures" / "modules" / name,
                tmp_path / "modules" / name,
            )
        os.environ["MODULES_DIR"] = str(tmp_path / "modules")
        cfg.get_settings.cache_clear()
        shutil.rmtree(cfg.get_settings().uploaded_modules_dir, ignore_errors=True)
    try:
        from mate.api.auth.dependencies import get_current_user
        from mate.api.main import create_app

        app = create_app()
        state: dict[str, Any] = {"user": make_user(TEST_USER_ID)}

        async def _current():
            return state["user"]

        app.dependency_overrides[get_current_user] = _current
        transport = ASGITransport(app=app)
        async with (
            AsyncClient(transport=transport, base_url="http://testserver") as c,
            app.router.lifespan_context(app),
        ):
            await seed_users(user_ids)
            if mods:
                from mate.api.db.engine import get_sessionmaker
                from mate.api.modules import get_module_loader
                from mate.api.modules.installs import record_install

                async with get_sessionmaker()() as session:
                    for uid in (TEST_USER_ID, *user_ids):
                        for manifest in get_module_loader().manifests():
                            await record_install(session, uid, manifest.id, "upload")
                    await session.commit()
            yield c, state
    finally:
        if mods:
            if prev_modules is None:
                os.environ.pop("MODULES_DIR", None)
            else:
                os.environ["MODULES_DIR"] = prev_modules
            cfg.get_settings.cache_clear()


def act_as(state: dict[str, Any], uid: str, roles: tuple[str, ...] = ("user",)) -> None:
    state["user"] = make_user(uid, roles)


# --------------------------------------------------------------------------- #
# S3 storage against moto: one server per test module, a bucket per test.
# ``bucket`` is the settings a ``GenerationStore`` (a "pod") takes; ``s3_mode``
# also switches the process default store to it (STORAGE_MODE=s3).
# --------------------------------------------------------------------------- #


@pytest.fixture(scope="module")
def moto_endpoint() -> Iterator[str]:
    from moto.server import ThreadedMotoServer

    server = ThreadedMotoServer(ip_address="127.0.0.1", port=0, verbose=False)
    server.start()
    host, port = server.get_host_and_port()
    try:
        yield f"http://{host}:{port}"
    finally:
        server.stop()


@pytest.fixture
def bucket(moto_endpoint: str) -> StorageSettings:
    import uuid

    from mate.api.storage import s3
    from mate.api.storage.config import StorageSettings

    settings = StorageSettings(
        mode="s3",
        endpoint_url=moto_endpoint,
        bucket=f"gen-{uuid.uuid4().hex[:12]}",
        region="us-east-1",
        access_key="test",
        secret_key="test",
        path_style=True,
        use_ssl=False,
        prefix="mate",
    )
    s3.make_client(settings).create_bucket(Bucket=settings.bucket)
    return settings


@pytest.fixture
def s3_mode(bucket: StorageSettings, monkeypatch: pytest.MonkeyPatch) -> Iterator[StorageSettings]:
    from mate.api import config
    from mate.api.storage import config as storage_config

    env = {
        "STORAGE_MODE": "s3",
        "STORAGE_S3_ENDPOINT": bucket.endpoint_url or "",
        "STORAGE_S3_BUCKET": bucket.bucket or "",
        "STORAGE_S3_ACCESS_KEY": "test",
        "STORAGE_S3_SECRET_KEY": "test",
        "STORAGE_S3_REGION": "us-east-1",
        "STORAGE_S3_USE_SSL": "false",
        "STORAGE_S3_PREFIX": "mate",
    }
    for k, v in env.items():
        monkeypatch.setenv(k, v)
    config.get_settings.cache_clear()
    storage_config.invalidate()
    yield bucket
    monkeypatch.undo()
    config.get_settings.cache_clear()
    storage_config.invalidate()
