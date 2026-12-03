"""``mate-api-migrate``: the migrate Job's command, and the one schema check (04 §3.13.1).

The api never migrates on boot in containers (00-overview §4.8). The k8s migrate Job
and compose's one-shot ``migrate`` service run this instead:

1. ``alembic upgrade head`` in-process, with this image's ``alembic.ini`` and scripts
   (cwd-independent). ``alembic/env.py`` already retries the connect
   (``MATE_MIGRATION_CONNECT_TIMEOUT_S``), serialises migrators on
   ``pg_advisory_lock(LockNs.MIGRATIONS, 0)`` and fails DDL fast behind a long
   transaction (``MATE_MIGRATION_LOCK_TIMEOUT_MS``); this wrapper adds nothing there.
2. A transient failure (``lock_timeout`` hit, a connection lost or never made after
   env.py's own retry, a serialization failure or deadlock) retries the whole upgrade,
   while a rejected connect (wrong password, unknown role/database, pg_hba; see
   ``connect_rejected``, which env.py's connect retry uses too) fails at once,
   up to ``MATE_MIGRATION_RETRIES`` (10) more times with full-jitter backoff capped at
   2 s doubling to 30 s. Applied revisions are skipped on the next attempt.
3. Success means what the readiness gate means: afterwards ``schema_status()`` must be
   ``ok`` (or ``ahead``). A database already *ahead* of this image (an N-1 Job during a
   rollback) is left alone and is a success, not alembic's "Can't locate revision".

Exit codes: 0 schema ok/ahead; 1 a non-transient error (a failing migration, bad
config); 75 (``EX_TEMPFAIL``) transient errors outlasted every retry.

``schema_status``/``classify`` are the only implementation of "is this database at
this image's head"; the startup gate (``schema_gate.wait_for_schema``) reads the same
revisions with ``read_revisions`` and judges them with ``classify``.
"""

from __future__ import annotations

import argparse
import os
import random
import sqlite3
import sys
import time
from collections.abc import Iterable
from functools import cache
from pathlib import Path
from typing import Literal

from alembic import command
from alembic.config import Config
from alembic.script import ScriptDirectory
from alembic.util.exc import CommandError
from sqlalchemy import create_engine, inspect, pool, text
from sqlalchemy.engine import Connection
from sqlalchemy.exc import DBAPIError, OperationalError

from mate.api.config import get_settings
from mate.api.db.dialect import sync_url

SchemaState = Literal["ok", "ahead", "behind"]

# apps/api/alembic{,.ini}, shipped next to the source in the image (apps/api/Dockerfile).
_API_DIR = Path(__file__).resolve().parents[4]
ALEMBIC_DIR = _API_DIR / "alembic"
ALEMBIC_INI = _API_DIR / "alembic.ini"

EXIT_OK = 0
EXIT_FAILED = 1
EXIT_TEMPFAIL = 75  # sysexits.h EX_TEMPFAIL

DEFAULT_RETRIES = 10
BACKOFF_FIRST_S = 2.0
BACKOFF_MAX_S = 30.0

# SQLSTATEs worth another attempt: lock_timeout (55P03), serialization failure, deadlock,
# admin/crash shutdown and "starting up" of a failing-over primary, too many connections.
# Class 08 (connection exception) is transient too; see ``is_transient``.
_TRANSIENT_SQLSTATES = frozenset({"55P03", "40001", "40P01", "57P01", "57P02", "57P03", "53300"})

# The server refused *us*, not "not now": wrong password, unknown role or database,
# pg_hba reject. psycopg 3 reports these connect-time FATALs with ``sqlstate None``
# (there is no result object yet), so the server's message is all there is. Matched
# against libpq/server English messages; a localised server falls back to "transient".
_REJECTION_MARKERS = (
    "authentication failed",
    "no pg_hba.conf entry",
    "pg_hba.conf rejects connection",
    "does not exist",  # database "x" / role "x"
    "is not permitted to log in",
    "permission denied for database",
    "no password supplied",
)


# --------------------------------------------------------------------------- #
# Schema status (shared with the startup gate)
# --------------------------------------------------------------------------- #


@cache
def script_directory() -> ScriptDirectory:
    if not (ALEMBIC_DIR / "env.py").is_file():
        raise RuntimeError(f"alembic scripts not found at {ALEMBIC_DIR}")
    cfg = Config()
    cfg.set_main_option("script_location", str(ALEMBIC_DIR))
    return ScriptDirectory.from_config(cfg)


def image_heads() -> frozenset[str]:
    return frozenset(script_directory().get_heads())


def _known(script: ScriptDirectory, rev: str) -> bool:
    try:
        script.get_revision(rev)  # raises for a revision this image does not ship
    except Exception:
        return False
    return True


def classify(db_revisions: Iterable[str], script: ScriptDirectory | None = None) -> SchemaState:
    """Compare the DB's ``alembic_version`` rows with this image's scripts.

    ``ok``: at this image's head. ``ahead``: a revision this image does not ship, i.e.
    a newer release migrated (expand/contract keeps it compatible). ``behind``: an
    older revision of this image, or no ``alembic_version`` at all.
    """
    revs = frozenset(db_revisions)
    if not revs:
        return "behind"
    sd = script if script is not None else script_directory()
    if any(not _known(sd, r) for r in revs):
        return "ahead"
    return "ok" if revs == frozenset(sd.get_heads()) else "behind"


def read_revisions(conn: Connection) -> list[str]:
    if not inspect(conn).has_table("alembic_version"):
        return []
    return [str(r) for (r,) in conn.execute(text("SELECT version_num FROM alembic_version"))]


def schema_status(conn: Connection | None = None) -> SchemaState:
    """This database's schema relative to this image; opens a one-off connection to
    ``DATABASE_URL`` when ``conn`` is not given."""
    if conn is not None:
        return classify(read_revisions(conn))
    url = sync_url(get_settings().database_url)
    connect_args: dict[str, object] = {}
    if url.startswith("postgresql"):
        connect_args["connect_timeout"] = 10
    engine = create_engine(url, poolclass=pool.NullPool, connect_args=connect_args)
    try:
        with engine.connect() as c:
            return classify(read_revisions(c))
    finally:
        engine.dispose()


# --------------------------------------------------------------------------- #
# The CLI
# --------------------------------------------------------------------------- #


def _say(msg: str) -> None:
    print(f"mate-api-migrate: {msg}", file=sys.stderr, flush=True)


def connect_rejected(exc: BaseException) -> bool:
    """The server rejected the connection's credentials or target (a config error no
    retry fixes), as opposed to being unreachable, restarting or overloaded."""
    orig = exc.orig if isinstance(exc, DBAPIError) else exc
    code = getattr(orig, "sqlstate", None) or getattr(orig, "pgcode", None)
    if isinstance(code, str) and code:
        return code.startswith("28") or code == "3D000"
    if isinstance(orig, sqlite3.Error):
        return False
    msg = str(orig).lower()
    return any(marker in msg for marker in _REJECTION_MARKERS)


def is_transient(exc: BaseException) -> bool:
    """A failure a later attempt can get past without anyone changing anything."""
    if not isinstance(exc, DBAPIError):
        return False
    if connect_rejected(exc):
        return False
    if exc.connection_invalidated:
        return True
    orig = exc.orig
    code = getattr(orig, "sqlstate", None) or getattr(orig, "pgcode", None)
    if isinstance(code, str) and code:
        return code in _TRANSIENT_SQLSTATES or code.startswith("08")
    if isinstance(orig, sqlite3.Error):
        # SQLite's OperationalError also means "table already exists" or bad SQL.
        return "database is locked" in str(orig) or "database is busy" in str(orig)
    # No SQLSTATE: the driver never got an answer (refused, reset, timed out).
    return isinstance(exc, OperationalError)


def alembic_config() -> Config:
    cfg = Config(str(ALEMBIC_INI))
    cfg.set_main_option("script_location", str(ALEMBIC_DIR))
    return cfg


def _attempt() -> SchemaState:
    try:
        command.upgrade(alembic_config(), "head")
    except CommandError:
        # "Can't locate revision": a newer release already migrated. Nothing to do.
        if schema_status() == "ahead":
            return "ahead"
        raise
    return schema_status()


def _retries_from_env() -> int:
    raw = os.environ.get("MATE_MIGRATION_RETRIES", "")
    retries = DEFAULT_RETRIES if raw == "" else int(raw)
    if retries < 0:
        raise ValueError(f"MATE_MIGRATION_RETRIES must be >= 0, got {raw!r}")
    return retries


def run(*, retries: int) -> int:
    for n in range(retries + 1):
        _say(f"attempt {n + 1}/{retries + 1}: alembic upgrade head")
        try:
            state = _attempt()
        except Exception as exc:
            if not is_transient(exc):
                _say(f"failed: {type(exc).__name__}: {exc}")
                return EXIT_FAILED
            if n == retries:
                _say(f"giving up after {retries + 1} attempts: {type(exc).__name__}: {exc}")
                return EXIT_TEMPFAIL
            delay = random.uniform(0, min(BACKOFF_MAX_S, BACKOFF_FIRST_S * 2**n))
            _say(f"transient {type(exc).__name__}: {exc}; retrying in {delay:.1f}s")
            time.sleep(delay)
            continue
        if state == "behind":  # upgrade returned, yet the gate would keep pods waiting
            _say(f"upgrade finished but the database is not at {sorted(image_heads())}")
            return EXIT_FAILED
        if state == "ahead":
            _say("the database is ahead of this image (a newer release migrated): left alone")
        else:
            _say(f"schema at this image's head {sorted(image_heads())}")
        return EXIT_OK
    raise AssertionError("unreachable")


def main(argv: list[str] | None = None) -> int:
    argparse.ArgumentParser(
        prog="mate-api-migrate",
        description="alembic upgrade head with retries (k8s migrate Job, compose `migrate`).",
        epilog="Env: DATABASE_URL, MATE_MIGRATION_RETRIES (10), and alembic/env.py's "
        "MATE_MIGRATION_CONNECT_TIMEOUT_S (120), MATE_MIGRATION_LOCK_TIMEOUT_MS (5000).",
    ).parse_args(argv)
    try:
        retries = _retries_from_env()
    except ValueError as exc:
        _say(str(exc))
        return EXIT_FAILED
    return run(retries=retries)


if __name__ == "__main__":
    sys.exit(main())
