"""``mate-api-migrate`` and ``schema_status`` on SQLite (04-state-storage §3.13.1, S4).

The CLI runs as the installed console script in a subprocess, exactly as the migrate
Job and compose's ``migrate`` service run it. Postgres behaviour (lock timeout,
late DB, two migrators) is ``tests/pg/test_migrate_cli_pg.py``.
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

from sqlalchemy import Engine, create_engine, text

from mate.api.db import migrate

from .conftest import stamp_image_head

MIGRATE = Path(sys.executable).parent / "mate-api-migrate"


def _run(db: Path, **env: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [str(MIGRATE)],
        cwd=db.parent,  # not the repo root: the packaged alembic.ini is found anyway
        env={**os.environ, "DATABASE_URL": f"sqlite+aiosqlite:///{db}", **env},
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        timeout=300,
        check=False,
    )


def _engine(db: Path) -> Engine:
    return create_engine(f"sqlite:///{db}")


def _versions(db: Path) -> list[str]:
    engine = _engine(db)
    try:
        with engine.connect() as conn:
            return sorted(
                r for (r,) in conn.execute(text("SELECT version_num FROM alembic_version"))
            )
    finally:
        engine.dispose()


def _attempts(out: str) -> int:
    return out.count("mate-api-migrate: attempt ")


def test_schema_status_ahead_behind_ok(tmp_path: Path) -> None:
    """The one predicate the migrate Job exits on and the startup gate waits on."""
    (head,) = migrate.image_heads()
    previous = migrate.script_directory().get_revision(head).down_revision
    assert isinstance(previous, str)
    engine = _engine(tmp_path / "s.db")
    try:
        with engine.connect() as conn:
            assert migrate.schema_status(conn) == "behind"  # no alembic_version at all
        for revs, want in [
            ([previous], "behind"),
            ([head], "ok"),
            (["9999_from_a_newer_release"], "ahead"),
        ]:
            stamp_image_head(engine, revs)
            with engine.connect() as conn:
                assert migrate.schema_status(conn) == want, revs
    finally:
        engine.dispose()


def test_cli_migrates_to_head_then_is_a_noop(tmp_path: Path) -> None:
    """An empty database ends at this image's head (exit 0); a second run, as a retried
    Job or the next compose start, applies nothing and still exits 0."""
    db = tmp_path / "m.db"
    first = _run(db)
    assert first.returncode == 0, first.stdout[-3000:]
    assert "Running upgrade" in first.stdout
    assert _versions(db) == sorted(migrate.image_heads())
    second = _run(db)
    assert second.returncode == 0, second.stdout[-3000:]
    assert "Running upgrade" not in second.stdout
    assert _attempts(second.stdout) == 1


def test_cli_leaves_a_newer_schema_alone(tmp_path: Path) -> None:
    """An N-1 image's Job (rollback, re-sync) against a database a newer release
    migrated succeeds without touching it: plain ``alembic upgrade head`` fails there
    with "Can't locate revision", which would fail the ArgoCD sync of the rollback."""
    db = tmp_path / "a.db"
    engine = _engine(db)
    try:
        stamp_image_head(engine, ["9999_from_a_newer_release"])
    finally:
        engine.dispose()
    proc = _run(db)
    assert proc.returncode == 0, proc.stdout[-3000:]
    assert "ahead of this image" in proc.stdout
    assert _versions(db) == ["9999_from_a_newer_release"]


def test_cli_does_not_retry_a_broken_migration(tmp_path: Path) -> None:
    """A failure no retry can fix (here: a DB stamped at 0018 without its tables) exits
    1 after one attempt, so the Job fails fast instead of burning its retry budget."""
    (head,) = migrate.image_heads()
    previous = migrate.script_directory().get_revision(head).down_revision
    assert isinstance(previous, str)
    db = tmp_path / "b.db"
    engine = _engine(db)
    try:
        stamp_image_head(engine, [previous])
    finally:
        engine.dispose()
    proc = _run(db, MATE_MIGRATION_RETRIES="2")
    assert proc.returncode == migrate.EXIT_FAILED, proc.stdout[-3000:]
    assert _attempts(proc.stdout) == 1, proc.stdout[-3000:]
    assert _versions(db) == [previous]
