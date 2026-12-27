"""/api/v1/account - what a person can do with their own account: take all of it along
(``services/account_export.py``) and delete it (``services/user_deletion.py``)."""

from __future__ import annotations

import secrets
import time
from collections.abc import AsyncIterator
from contextlib import aclosing
from datetime import UTC, datetime
from typing import Annotated, Literal

import structlog
from fastapi import APIRouter, Depends, HTTPException, Path
from fastapi.responses import StreamingResponse
from pydantic import BaseModel
from sqlalchemy import func, select

from mate.api.auth import CurrentUserDep
from mate.api.auth.dependencies import ADMIN_ROLE, ensure_not_sandboxed, is_sandboxed
from mate.api.auth.keycloak_admin import KeycloakAdmin, get_keycloak_admin
from mate.api.db.engine import get_sessionmaker
from mate.api.db.models import (
    ApiToken,
    Dashboard,
    EventLog,
    HubDataset,
    Job,
    ModuleReview,
    User,
)
from mate.api.db.session import SessionDep
from mate.api.jobs.runtime import JobRuntime, get_job_runtime
from mate.api.modules import get_module_loader
from mate.api.services.account_export import stream_export
from mate.api.services.user_deletion import delete_user_and_all_data

log = structlog.get_logger(__name__)

router = APIRouter(prefix="/account", tags=["account"])

# A browser saves a large download only from a plain link, which cannot carry the bearer
# token. So the page asks for a link first: it works once, for a minute.
TICKET_SECONDS = 60
MAX_EXPORTS = 3
_tickets: dict[str, tuple[str, float]] = {}
_running: set[str] = set()


class ExportTicket(BaseModel):
    path: str
    expires_in_seconds: int = TICKET_SECONDS


def _ensure_free(user_id: str) -> None:
    if user_id in _running:
        raise HTTPException(status_code=409, detail="An export of your data is already running.")
    if len(_running) >= MAX_EXPORTS:
        raise HTTPException(
            status_code=503,
            detail="Other exports are running. Try again in a few minutes.",
            headers={"Retry-After": "120"},
        )


@router.post("/export", response_model=ExportTicket)
async def prepare_export(user: CurrentUserDep) -> ExportTicket:
    """A link that downloads everything MATE stores about the caller, as a zip."""
    _ensure_free(user.id)
    now = time.monotonic()
    for ticket, (owner, expires) in list(_tickets.items()):
        if owner == user.id or expires < now:
            del _tickets[ticket]
    ticket = secrets.token_urlsafe(32)
    _tickets[ticket] = (user.id, now + TICKET_SECONDS)
    return ExportTicket(path=f"/api/v1/account/export/{ticket}")


@router.get("/export/{ticket}", response_class=StreamingResponse)
async def download_export(ticket: Annotated[str, Path(max_length=64)]) -> StreamingResponse:
    user_id, expires = _tickets.pop(ticket, ("", 0.0))
    if not user_id or expires < time.monotonic():
        raise HTTPException(
            status_code=404, detail="This link has expired. Start the export again."
        )
    _ensure_free(user_id)

    async def body() -> AsyncIterator[bytes]:
        _running.add(user_id)
        try:
            async with aclosing(stream_export(get_sessionmaker(), user_id)) as parts:
                async for part in parts:
                    yield part
        finally:
            _running.discard(user_id)

    log.info("account.export_started", user_id=user_id)
    return StreamingResponse(
        body(),
        media_type="application/zip",
        headers={
            "Content-Disposition": (
                f'attachment; filename="mate-my-data-{datetime.now(UTC):%Y-%m-%d}.zip"'
            ),
            "Cache-Control": "no-store",
            # Keeps GZipMiddleware from compressing a zip, and from holding pieces back.
            "Content-Encoding": "identity",
        },
    )


class AccountSummary(BaseModel):
    """What the deletion dialog says will happen."""

    event_logs: int
    dashboards: int
    running_jobs: int
    api_tokens: int
    # Stay, without the link to the person.
    published_datasets: int
    approved_modules: int
    # A sign-in service MATE may manage: the sign-in account goes too.
    sign_in_account_removed: bool
    is_admin: bool
    # Sandboxed (reviewer) accounts are shared by several people and cannot be deleted here.
    can_delete: bool


def _keycloak_dep() -> KeycloakAdmin:
    return get_keycloak_admin()


def _runtime_dep() -> JobRuntime:
    return get_job_runtime()


_KeycloakDep = Annotated[KeycloakAdmin, Depends(_keycloak_dep)]
_RuntimeDep = Annotated[JobRuntime, Depends(_runtime_dep)]


@router.get("/summary", response_model=AccountSummary)
async def account_summary(
    user: CurrentUserDep, session: SessionDep, keycloak: _KeycloakDep
) -> AccountSummary:
    async def count(model: type, *where: object) -> int:
        query = select(func.count()).select_from(model).where(*where)  # type: ignore[arg-type]
        return int(await session.scalar(query) or 0)

    return AccountSummary(
        event_logs=await count(
            EventLog, EventLog.user_id == user.id, EventLog.deleted_at.is_(None)
        ),
        dashboards=await count(Dashboard, Dashboard.user_id == user.id),
        running_jobs=await count(
            Job, Job.user_id == user.id, Job.status.in_(("queued", "running"))
        ),
        api_tokens=await count(ApiToken, ApiToken.user_id == user.id, ApiToken.revoked.is_(False)),
        published_datasets=await count(HubDataset, HubDataset.created_by == user.id),
        approved_modules=await count(
            ModuleReview, ModuleReview.uploader_id == user.id, ModuleReview.status == "approved"
        ),
        sign_in_account_removed=keycloak.is_configured(),
        is_admin=ADMIN_ROLE in user.roles,
        can_delete=not is_sandboxed(user.roles),
    )


class DeleteAccountBody(BaseModel):
    confirm: Literal["DELETE"]


class DeleteAccountResponse(BaseModel):
    deleted: bool
    # False: the account of the sign-in service still exists, and signing in with it starts
    # a new, empty MATE account.
    sign_in_account_removed: bool
    # Some files are still there; MATE retries every day.
    files_pending: bool


@router.delete("", response_model=DeleteAccountResponse)
async def delete_account(
    body: DeleteAccountBody,
    user: CurrentUserDep,
    session: SessionDep,
    runtime: _RuntimeDep,
    keycloak: _KeycloakDep,
) -> DeleteAccountResponse:
    """Delete the caller's account and everything in it. Cannot be undone."""
    ensure_not_sandboxed(user, "Deleting the account")
    if await session.get(User, user.id) is None:
        raise HTTPException(status_code=404, detail="User not found.")
    report = await delete_user_and_all_data(
        session,
        runtime,
        get_module_loader(),
        keycloak,
        target_user_id=user.id,
        caller_id=user.id,
        self_service=True,
    )
    return DeleteAccountResponse(
        deleted=report.deleted,
        sign_in_account_removed=report.keycloak_deleted,
        files_pending=report.files_pending,
    )
