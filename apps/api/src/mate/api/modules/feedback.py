"""Feedback about a module: from someone who uses it to its uploader and the admins.

One-way and small on purpose. The uploader must not learn who wrote or on which data: they
get the text, the module version, whether a filter was active, and the day. Admins also see
the account, because abuse could not be handled otherwise. Entries go after a year.
"""

from __future__ import annotations

import uuid
from collections.abc import Mapping
from datetime import UTC, date, datetime, timedelta

from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict, Field, field_validator
from sqlalchemy import CursorResult, delete, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from mate.api.db.models import ModuleFeedback, User
from mate.api.schemas.common import UtcDateTime

MAX_PER_DAY = 5
KEEP_DAYS = 365


class FeedbackBody(BaseModel):
    """Exactly what the dialog showed before sending. Anything else is refused."""

    model_config = ConfigDict(extra="forbid")

    text: str = Field(min_length=1, max_length=2000)
    module_version: str = Field(max_length=64)
    data_revision: int | None = Field(default=None, ge=0)
    filter_active: bool
    computed_at: datetime | None = None

    @field_validator("text")
    @classmethod
    def _not_blank(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("Write something first.")
        return value.strip()


class AuthorFeedback(BaseModel):
    """What the uploader may read. No id and no revision: a value that repeats would link
    one person's messages."""

    text: str
    module_version: str
    filter_active: bool
    day: date


class AdminFeedback(BaseModel):
    id: str
    sender: str
    text: str
    module_version: str
    data_revision: int | None
    filter_active: bool
    computed_at: UtcDateTime | None
    created_at: UtcDateTime


def _now() -> datetime:
    return datetime.now(UTC).replace(tzinfo=None)


async def store(session: AsyncSession, module_id: str, sender_id: str, body: FeedbackBody) -> None:
    """Keep one message (no commit); 429 when the sender wrote enough about it today."""
    # One at a time per sender, so that parallel requests cannot pass the limit together.
    await session.get(User, sender_id, with_for_update=True)
    recent = await session.scalar(
        select(func.count())
        .select_from(ModuleFeedback)
        .where(
            ModuleFeedback.module_id == module_id,
            ModuleFeedback.sender_id == sender_id,
            ModuleFeedback.created_at > _now() - timedelta(days=1),
        )
    )
    if int(recent or 0) >= MAX_PER_DAY:
        raise HTTPException(
            status_code=429,
            detail=f"You can send {MAX_PER_DAY} messages per module in 24 hours.",
        )
    at = body.computed_at
    session.add(
        ModuleFeedback(
            id=str(uuid.uuid4()),
            module_id=module_id,
            sender_id=sender_id,
            text=body.text,
            module_version=body.module_version,
            data_revision=body.data_revision,
            filter_active=body.filter_active,
            computed_at=at.astimezone(UTC).replace(tzinfo=None) if at else None,
            created_at=_now(),
        )
    )


async def for_author(session: AsyncSession, module_id: str) -> list[AuthorFeedback]:
    rows = await session.scalars(
        select(ModuleFeedback)
        .where(ModuleFeedback.module_id == module_id)
        .order_by(ModuleFeedback.created_at.desc())
    )
    return [
        AuthorFeedback(
            text=r.text,
            module_version=r.module_version,
            filter_active=r.filter_active,
            day=r.created_at.date(),
        )
        for r in rows
    ]


async def for_admins(session: AsyncSession, module_id: str) -> list[AdminFeedback]:
    rows = await session.execute(
        select(ModuleFeedback, User)
        .join(User, User.id == ModuleFeedback.sender_id)
        .where(ModuleFeedback.module_id == module_id)
        .order_by(ModuleFeedback.created_at.desc())
    )
    return [
        AdminFeedback(
            id=r.id,
            sender=user.preferred_username or user.email or user.id,
            text=r.text,
            module_version=r.module_version,
            data_revision=r.data_revision,
            filter_active=r.filter_active,
            computed_at=r.computed_at,
            created_at=r.created_at,
        )
        for r, user in rows.tuples()
    ]


async def feedback_counts(session: AsyncSession) -> Mapping[str, int]:
    rows = await session.execute(
        select(ModuleFeedback.module_id, func.count()).group_by(ModuleFeedback.module_id)
    )
    return {module_id: int(n) for module_id, n in rows.tuples()}


async def delete_feedback(session: AsyncSession, module_id: str, feedback_id: str) -> bool:
    row = await session.get(ModuleFeedback, feedback_id)
    if row is None or row.module_id != module_id:
        return False
    await session.delete(row)
    return True


async def prune_feedback(session: AsyncSession) -> int:
    result = await session.execute(
        delete(ModuleFeedback).where(ModuleFeedback.created_at < _now() - timedelta(days=KEEP_DAYS))
    )
    await session.commit()
    return result.rowcount if isinstance(result, CursorResult) else 0
