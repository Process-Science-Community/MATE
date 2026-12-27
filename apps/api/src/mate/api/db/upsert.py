"""Dialect-aware ``INSERT`` for upserts.

``ON CONFLICT`` is dialect-specific in SQLAlchemy: a statement built with
``sqlalchemy.dialects.sqlite.insert`` carries SQLite's conflict clause, which
the PostgreSQL compiler can't render (``'OnConflictDoNothing' object has no
attribute 'constraint_target'``). Both dialects expose the same
``on_conflict_do_nothing`` / ``on_conflict_do_update(index_elements, set_)`` /
``excluded`` API, so callers pick the constructor from the session's bind and
stay otherwise unchanged.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.ext.asyncio import AsyncSession

from mate.api.db.models import UserSetting


def upsert_insert(session: AsyncSession, table: Any) -> Any:
    """Return an ``INSERT`` for *table* that supports ``ON CONFLICT`` on the
    session's database (PostgreSQL in prod, SQLite in dev/tests)."""
    if session.get_bind().dialect.name == "postgresql":
        return pg_insert(table)
    return sqlite_insert(table)


async def save_user_setting(
    session: AsyncSession, user_id: str, key: str, value: Any, *, replace: bool = True
) -> None:
    """Store one setting in one statement: a new account sends several first requests at once,
    and reading first would let two of them insert the same row. ``replace=False`` leaves a
    value that is already there. Does not commit."""
    stmt = upsert_insert(session, UserSetting).values(
        user_id=user_id,
        key=key,
        value_json=value,
        updated_at=datetime.now(UTC).replace(tzinfo=None),
    )
    if replace:
        stmt = stmt.on_conflict_do_update(
            index_elements=["user_id", "key"],
            set_={"value_json": stmt.excluded.value_json, "updated_at": stmt.excluded.updated_at},
        )
    else:
        stmt = stmt.on_conflict_do_nothing()
    await session.execute(stmt)
