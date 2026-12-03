"""Postgres test databases: one migrated template, cheap clones per session and test.

The template is built with the real ``alembic upgrade head`` (the real ``env.py``
and the whole revision chain), so every pg-lane run also proves the migration
chain on Postgres the way production runs it. Clones come from that template
with ``CREATE DATABASE ... TEMPLATE``, which takes a fraction of a second.

Algorithm (01-foundation §3.2):

1. ``key`` hashes every revision file, ``env.py`` and ``SEED_VERSION``; the
   template is ``mate_tpl_<key>``, so a changed migration builds a new template.
2. Template build and every clone run under one session advisory lock, so
   xdist workers never race the build and a clone never sees "source database
   is being accessed by other users" (no retries).
3. The template is built as ``<tpl>_build`` and renamed only when complete: a
   crashed build never leaves a half-built template that looks valid. Leftover
   ``*_build`` databases of any key are dropped under the lock (no build can be
   running while it is held).

Cleanup: old ``mate_tpl_<key>`` templates (one per migration change) and the
``mate_s_*``/``mate_f_*`` clones of a killed run are not collected here, because
another run on the same server may still be using them. CI starts a fresh
container per job; locally ``bash scripts/ci/pg_up.sh --reset`` recreates the
``mate-ci-pg`` container, and a long-lived ``MATE_TEST_PG_URL`` server is cleaned
by its owner (templates need ``ALTER DATABASE ... IS_TEMPLATE false`` before DROP).
"""

from __future__ import annotations

import contextlib
import hashlib
import os
import subprocess
import sys
import uuid
from collections.abc import Callable, Generator
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

import asyncpg
import psycopg
from psycopg import sql
from sqlalchemy import Engine, create_engine
from sqlalchemy.engine import URL, make_url

from mate.api.db.ha_ids import LockNs

REPO = Path(__file__).resolve().parents[4]
_ALEMBIC_INI = REPO / "apps" / "api" / "alembic.ini"
_ALEMBIC_DIR = REPO / "apps" / "api" / "alembic"

# Bump when the rows seeded into the template change (the seed callback is not
# part of the hash input).
SEED_VERSION = 1

_TEMPLATE_LOCK_NS = int(LockNs.TEST_TEMPLATE)

Driver = Literal["asyncpg", "psycopg"]


@dataclass(frozen=True)
class PgServer:
    """A Postgres server reachable with a role that has CREATEDB."""

    host: str
    port: int
    user: str
    password: str
    admin_db: str

    @classmethod
    def from_url(cls, url: str) -> PgServer:
        u = make_url(url)
        if u.get_backend_name() != "postgresql":
            raise ValueError(f"MATE_TEST_PG_URL is not a postgresql URL: {u!r}")
        return cls(
            host=u.host or "127.0.0.1",
            port=u.port or 5432,
            user=u.username or "postgres",
            password=u.password if isinstance(u.password, str) else "",
            admin_db=u.database or "postgres",
        )

    def connect(self, dbname: str | None = None) -> psycopg.Connection[Any]:
        """An autocommit psycopg connection (CREATE/DROP DATABASE refuse transactions)."""
        return psycopg.connect(
            host=self.host,
            port=self.port,
            user=self.user,
            password=self.password,
            dbname=dbname or self.admin_db,
            autocommit=True,
        )

    def database(self, name: str) -> PgDatabase:
        return PgDatabase(
            name=name, host=self.host, port=self.port, user=self.user, password=self.password
        )


def server_from_env() -> PgServer:
    url = os.environ.get("MATE_TEST_PG_URL")
    if not url:
        raise RuntimeError("MATE_TEST_PG_URL is not set; run the pg lane with `make ci-pg`")
    return PgServer.from_url(url)


@dataclass(frozen=True)
class PgDatabase:
    """One database on the test server, with async helpers for assertions."""

    name: str
    host: str
    port: int
    user: str
    password: str

    def url(self, driver: Driver = "asyncpg", *, port: int | None = None) -> str:
        """SQLAlchemy URL; ``port`` points it elsewhere (for example a proxy)."""
        return URL.create(
            f"postgresql+{driver}",
            username=self.user,
            password=self.password,
            host=self.host,
            port=port or self.port,
            database=self.name,
        ).render_as_string(hide_password=False)

    async def _conn(self) -> asyncpg.Connection:
        return await asyncpg.connect(
            host=self.host,
            port=self.port,
            user=self.user,
            password=self.password,
            database=self.name,
        )

    async def execute(self, query: str, *args: object) -> str:
        conn = await self._conn()
        try:
            return await conn.execute(query, *args)
        finally:
            await conn.close()

    async def fetch(self, query: str, *args: object) -> list[asyncpg.Record]:
        conn = await self._conn()
        try:
            return await conn.fetch(query, *args)
        finally:
            await conn.close()

    async def fetchval(self, query: str, *args: object) -> object:
        conn = await self._conn()
        try:
            return await conn.fetchval(query, *args)
        finally:
            await conn.close()

    async def terminate_backends(self, *, application_name: str | None = None) -> int:
        """Kill this database's backends; ``application_name`` matches an instance id
        as the suffix of ``kind:<id>``, so every pool of that instance goes."""
        query = (
            "SELECT count(pg_terminate_backend(pid)) FROM pg_stat_activity"
            " WHERE datname = $1 AND pid <> pg_backend_pid()"
        )
        args: list[object] = [self.name]
        if application_name is not None:
            query += " AND application_name LIKE '%:' || $2"
            args.append(application_name)
        killed = await self.fetchval(query, *args)
        assert isinstance(killed, int)
        return killed


def template_key() -> str:
    h = hashlib.sha256()
    for path in [*sorted((_ALEMBIC_DIR / "versions").glob("*.py")), _ALEMBIC_DIR / "env.py"]:
        h.update(path.name.encode())
        h.update(b"\0")
        h.update(path.read_bytes())
    h.update(f"seed:{SEED_VERSION}".encode())
    return h.hexdigest()[:12]


@contextlib.contextmanager
def _template_lock(server: PgServer) -> Generator[psycopg.Connection[Any]]:
    with server.connect() as conn:
        conn.execute("SELECT pg_advisory_lock(%s, 0)", (_TEMPLATE_LOCK_NS,))
        try:
            yield conn
        finally:
            conn.execute("SELECT pg_advisory_unlock(%s, 0)", (_TEMPLATE_LOCK_NS,))


def _exists(conn: psycopg.Connection[Any], name: str) -> bool:
    return (
        conn.execute("SELECT 1 FROM pg_database WHERE datname = %s", (name,)).fetchone() is not None
    )


def _drop(conn: psycopg.Connection[Any], name: str) -> None:
    conn.execute(sql.SQL("DROP DATABASE IF EXISTS {} WITH (FORCE)").format(sql.Identifier(name)))


def _drop_crashed_builds(conn: psycopg.Connection[Any]) -> None:
    """Drop every ``mate_tpl_*_build``; call only while holding the template lock."""
    rows = conn.execute(
        "SELECT datname FROM pg_database WHERE datname LIKE %s", (r"mate\_tpl\_%\_build",)
    ).fetchall()
    for (name,) in rows:
        _drop(conn, name)


def alembic(
    database_url: str, *args: str, env: dict[str, str] | None = None
) -> subprocess.CompletedProcess[str]:
    """Run ``alembic <args>`` in a subprocess against ``database_url`` (any backend)."""
    return subprocess.run(
        [sys.executable, "-m", "alembic", "-c", str(_ALEMBIC_INI), *args],
        cwd=REPO,
        env={**os.environ, "DATABASE_URL": database_url, **(env or {})},
        capture_output=True,
        text=True,
        timeout=300,
        check=False,
    )


def alembic_ok(database_url: str, *args: str, env: dict[str, str] | None = None) -> None:
    """``alembic <args>`` that must succeed."""
    proc = alembic(database_url, *args, env=env)
    if proc.returncode != 0:
        raise RuntimeError(
            f"alembic {' '.join(args)} failed (exit {proc.returncode}):\n{proc.stderr[-4000:]}"
        )


def alembic_upgrade_head(database_url: str) -> None:
    """``alembic upgrade head`` in a subprocess, exactly as the migrate Job runs it."""
    alembic_ok(database_url, "upgrade", "head")


def ensure_template(server: PgServer, seed: Callable[[Engine], None]) -> str:
    """Name of the migrated + seeded template for the current revisions, built once."""
    tpl = f"mate_tpl_{template_key()}"
    build = f"{tpl}_build"
    with _template_lock(server) as conn:
        if _exists(conn, tpl):
            return tpl
        _drop_crashed_builds(conn)
        conn.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(build)))
        alembic_upgrade_head(server.database(build).url("asyncpg"))
        engine = create_engine(server.database(build).url("psycopg"), future=True)
        try:
            seed(engine)
        finally:
            engine.dispose()
        conn.execute(
            sql.SQL("ALTER DATABASE {} RENAME TO {}").format(
                sql.Identifier(build), sql.Identifier(tpl)
            )
        )
        conn.execute(
            sql.SQL("ALTER DATABASE {} WITH IS_TEMPLATE true ALLOW_CONNECTIONS false").format(
                sql.Identifier(tpl)
            )
        )
    return tpl


def clone(server: PgServer, template: str, name: str) -> PgDatabase:
    """A fresh database copied from ``template`` (``template0`` gives an empty one)."""
    with _template_lock(server) as conn:
        _drop(conn, name)
        conn.execute(
            sql.SQL("CREATE DATABASE {} TEMPLATE {} STRATEGY FILE_COPY").format(
                sql.Identifier(name), sql.Identifier(template)
            )
        )
    return server.database(name)


def drop(server: PgServer, name: str) -> None:
    with server.connect() as conn:
        _drop(conn, name)


@contextlib.contextmanager
def temp_database(server: PgServer, template: str, prefix: str = "mate_f") -> Generator[PgDatabase]:
    """A clone that is dropped (connections and all) when the block exits."""
    db = clone(server, template, f"{prefix}_{uuid.uuid4().hex[:12]}")
    try:
        yield db
    finally:
        drop(server, db.name)


def session_db_name() -> str:
    run = os.environ.get("PYTEST_XDIST_TESTRUNUID") or uuid.uuid4().hex
    return f"mate_s_{run[:8]}_{os.environ.get('PYTEST_XDIST_WORKER', 'main')}"
