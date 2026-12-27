"""0022_deleted_accounts: going back a version and upgrading again cleans the usage rows that
the older version recorded in between."""

from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest
import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations

from mate.api.services.usage_retention import SANITIZED_KEY


def test_downgrade_forgets_that_the_usage_log_was_cleaned(monkeypatch: pytest.MonkeyPatch) -> None:
    path = Path(__file__).resolve().parents[1] / "alembic/versions/0022_deleted_accounts.py"
    spec = importlib.util.spec_from_file_location("mig_0022", path)
    assert spec is not None and spec.loader is not None
    migration = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(migration)
    with sa.create_engine("sqlite://").connect() as conn:
        conn.exec_driver_sql("CREATE TABLE system_settings (key VARCHAR PRIMARY KEY)")
        conn.execute(
            sa.text("INSERT INTO system_settings VALUES (:done), ('other')"),
            {"done": SANITIZED_KEY},
        )
        monkeypatch.setattr(migration, "op", Operations(MigrationContext.configure(conn)))
        migration.upgrade()
        migration.downgrade()
        assert conn.exec_driver_sql("SELECT key FROM system_settings").scalars().all() == ["other"]
