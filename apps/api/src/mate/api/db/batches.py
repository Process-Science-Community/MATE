"""Delete many rows without one long transaction.

A daily clean-up can meet millions of rows the first time it runs. One ``DELETE`` over all
of them would hold SQLite's only write lock (nobody could save anything meanwhile) and
bloat PostgreSQL, so rows go in batches with a commit after each.
"""

from __future__ import annotations

import asyncio
from collections.abc import Sequence
from typing import Any

from sqlalchemy import ColumnElement, CursorResult, delete, select, tuple_
from sqlalchemy.ext.asyncio import AsyncSession

BATCH_ROWS = 5000


async def delete_in_batches(
    session: AsyncSession,
    model: Any,
    where: Sequence[ColumnElement[bool]],
    *,
    batch_rows: int | None = None,
) -> int:
    """Delete the matching rows of ``model``. Commits as it goes; returns how many went."""
    batch_rows = batch_rows or BATCH_ROWS
    key = list(model.__table__.primary_key.columns)
    column = key[0] if len(key) == 1 else tuple_(*key)
    statement = (
        delete(model)
        .where(column.in_(select(*key).where(*where).limit(batch_rows)))
        .execution_options(synchronize_session=False)
    )
    removed = 0
    while True:
        result = await session.execute(statement)
        await session.commit()
        count = result.rowcount if isinstance(result, CursorResult) else 0
        removed += max(count, 0)
        if count < batch_rows:
            return removed
        await asyncio.sleep(0)  # let requests in between two batches


__all__ = ["BATCH_ROWS", "delete_in_batches"]
