"""/api/v1/usage - the usage log: what is recorded, for whom, and how to stop it.

Whether an account is recorded is decided in ``services/usage_config.py`` and enforced
here for every batch, whatever the browser believes. What may be stored is decided in
``services/usage_sanitizer.py``. How long it stays: ``services/usage_retention.py``.
"""

from __future__ import annotations

import contextlib
import json
import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Literal

import structlog
from fastapi import APIRouter, HTTPException, Request, Response, status
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import FileResponse, StreamingResponse
from pydantic import BaseModel, Field, ValidationError
from sqlalchemy import ColumnElement, delete, func, select
from starlette.background import BackgroundTask

from mate.api.auth import CurrentUser, CurrentUserDep
from mate.api.config import get_settings
from mate.api.db.engine import get_sessionmaker
from mate.api.db.models import (
    AnalyticsEvent,
    AnalyticsObject,
    AnalyticsObjectRelation,
    AnalyticsSession,
)
from mate.api.db.session import SessionDep
from mate.api.db.upsert import upsert_insert
from mate.api.middleware.usage import privacy_signal
from mate.api.schemas.common import UtcDateTime, utc_isoformat
from mate.api.services import usage_config, usage_sanitizer
from mate.api.services.analytics_objects import (
    ObjectRef,
    derive_client_objects,
    persist_event_objects,
)
from mate.api.services.tracking_exemption import is_tracking_exempt, roles_exempt
from mate.api.services.usage_config import EffectiveUsageConfig, UsageConfig

log = structlog.get_logger(__name__)
# Path deliberately neutral (`/usage` instead of `/analytics`) so default
# ad-blocker filter lists (EasyPrivacy etc.) don't drop our requests with
# `net::ERR_BLOCKED_BY_CLIENT`.
router = APIRouter(prefix="/usage", tags=["usage"])

MAX_BATCH_EVENTS = 500
MAX_BATCH_BYTES = 256 * 1024


# --------------------------------------------------------------------------
# Config
# --------------------------------------------------------------------------


class UsageConfigOut(BaseModel):
    """Whether this account is recorded, and what the notice has to say."""

    enabled: bool
    # True until the account has answered the current notice. Nothing is recorded before.
    notice_required: bool
    # What the notice preselects (USER_TRACKING_ONBOARDING).
    onboarding_mode: Literal["on", "off"]
    # An admin took this account out of tracking: never recorded, never asked.
    tracking_exempt: bool
    # Days until an event is deleted. ``max_retention_days`` is the platform's limit.
    retention_days: int
    max_retention_days: int
    capture_clicks: bool
    capture_perf: bool
    capture_errors: bool
    capture_inputs: bool
    capture_keyboard: bool
    capture_pointer: bool
    anon_user_id_seed: str


class UsageConfigIn(BaseModel):
    """A change to the account's choice. What is left out stays as it is."""

    enabled: bool | None = None
    # The account has read the notice and this request carries its answer.
    notice_acknowledged: bool = False
    retention_days: int | None = Field(default=None, ge=1, le=3650)
    capture_clicks: bool | None = None
    capture_perf: bool | None = None
    capture_errors: bool | None = None
    capture_inputs: bool | None = None
    capture_keyboard: bool | None = None
    capture_pointer: bool | None = None


def _out(cfg: EffectiveUsageConfig) -> UsageConfigOut:
    return UsageConfigOut.model_validate(
        cfg.model_dump() | {"max_retention_days": get_settings().usage_retention_days}
    )


async def _user_exempt(session: SessionDep, user: CurrentUser) -> bool:
    """Exemption for a request-time principal: its live roles count too."""
    return roles_exempt(user.roles) or await is_tracking_exempt(session, user.id)


@router.get("/config", response_model=UsageConfigOut)
async def get_config(session: SessionDep, user: CurrentUserDep) -> UsageConfigOut:
    cfg = await usage_config.load_config(session, user.id)
    return _out(usage_config.effective(cfg, exempt=await _user_exempt(session, user)))


@router.put("/config", response_model=UsageConfigOut)
async def put_config(
    payload: UsageConfigIn, session: SessionDep, user: CurrentUserDep
) -> UsageConfigOut:
    """Switching off works at once and always. Switching on also needs the notice answered."""
    exempt = await _user_exempt(session, user)
    await usage_config.load_config(session, user.id)
    # Locked, so two changes at once cannot undo an opt-out.
    before = await usage_config.load_config_for_update(session, user.id)
    now = datetime.now(UTC).replace(tzinfo=None)
    update: dict[str, Any] = payload.model_dump(
        exclude={"enabled", "notice_acknowledged"}, exclude_none=True
    )
    if payload.enabled is not None:
        update["choice"] = payload.enabled
    if payload.notice_acknowledged:
        update |= {"notice_version": usage_config.NOTICE_VERSION, "notice_at": now}
    after = before.model_copy(update=update)
    turned_on = usage_config.effective(after, exempt=exempt).enabled
    if turned_on and not usage_config.effective(before, exempt=exempt).enabled:
        after = after.model_copy(update={"recording_since": now})
    await usage_config.save_config(session, user.id, after)
    return _out(usage_config.effective(after, exempt=exempt))


# --------------------------------------------------------------------------
# Ingest
# --------------------------------------------------------------------------


EventType = Literal[
    "page",
    "click",
    "custom",
    "error",
    "perf",
    "form",
    # UI-log action families (Abb & Rehse model): changed fields, keyboard combos,
    # sampled pointer traces/scrolls, clipboard ops, drag/drop, viewport changes.
    "input",
    "key",
    "pointer",
    "clipboard",
    "drag",
    "view",
]


class IngestEvent(BaseModel):
    event_type: EventType
    event_name: str
    occurred_at: datetime | None = None
    path: str | None = None
    properties: dict[str, Any] | None = None


class IngestSession(BaseModel):
    id: str = Field(pattern=r"^[A-Za-z0-9-]{1,36}$")
    anon_user_id: str
    started_at: datetime
    entry_path: str | None = None
    viewport_w: int | None = None
    viewport_h: int | None = None
    ua_class: str | None = None
    locale: str | None = None
    tz: str | None = None


class IngestPayload(BaseModel):
    session: IngestSession
    events: list[IngestEvent]


@router.post("/sync", status_code=status.HTTP_202_ACCEPTED)
async def ingest_events(request: Request, session: SessionDep, user: CurrentUserDep) -> Response:
    """Append a batch of events.

    Accepts ``application/json`` and ``text/plain`` (so ``navigator.sendBeacon``
    works without triggering a CORS preflight). Answers 204 and stores nothing if
    this account is not recorded - the check that does not depend on the browser.
    Everything stored went through ``usage_sanitizer`` first.
    """
    cfg = await usage_config.effective_config(session, user.id)
    # The live role check covers a role granted after this process first saw
    # the account (the persisted flag is synced once per process).
    if not cfg.enabled or roles_exempt(user.roles) or privacy_signal(request.scope):
        return Response(status_code=status.HTTP_204_NO_CONTENT)

    raw = await request.body()
    if not raw:
        raise HTTPException(status_code=400, detail="Empty body")
    if len(raw) > MAX_BATCH_BYTES:
        raise HTTPException(status_code=413, detail="Batch too large")
    try:
        body = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise HTTPException(status_code=400, detail=f"Invalid JSON: {exc}") from exc

    try:
        payload = IngestPayload.model_validate(body)
    except ValidationError as exc:
        # Which field, never its content.
        fields = sorted({".".join(str(part) for part in e["loc"]) for e in exc.errors()})[:5]
        raise HTTPException(status_code=422, detail=f"Invalid fields: {fields}") from exc
    if not payload.events:
        return Response(status_code=status.HTTP_202_ACCEPTED)
    if len(payload.events) > MAX_BATCH_EVENTS:
        raise HTTPException(status_code=413, detail=f"Batch exceeds {MAX_BATCH_EVENTS} events")

    # Reject events claiming a different anon id than the configured seed -
    # prevents replay from clients with stale state after a wipe.
    if payload.session.anon_user_id != cfg.anon_user_id_seed:
        return Response(status_code=status.HTTP_204_NO_CONTENT)

    now = datetime.now(UTC).replace(tzinfo=None)
    meta = payload.session

    sess_row = await session.get(AnalyticsSession, meta.id)
    if sess_row is not None and sess_row.user_id != user.id:
        # Another user's session id collision - refuse silently.
        return Response(status_code=status.HTTP_204_NO_CONTENT)
    # Pointer traces are excluded from the session's event_count so "avg
    # events per session" stays a measure of discrete interactions, not of
    # how long the mouse moved.
    counted = sum(1 for e in payload.events if e.event_type != "pointer")
    # One statement: the first two batches of a visit can arrive together (the timer's and the
    # one a closing page sends).
    stmt = upsert_insert(session, AnalyticsSession).values(
        id=meta.id,
        user_id=user.id,
        anon_user_id=meta.anon_user_id,
        started_at=_past(meta.started_at, now),
        last_seen_at=now,
        entry_path=usage_sanitizer.safe_page_path(meta.entry_path),
        event_count=counted,
    )
    await session.execute(
        stmt.on_conflict_do_update(
            index_elements=["id"],
            set_={"last_seen_at": now, "event_count": AnalyticsSession.event_count + counted},
            where=AnalyticsSession.user_id == user.id,
        )
    )

    ua_class = usage_sanitizer.safe_ua_class(meta.ua_class)
    rows: list[AnalyticsEvent] = []
    for e in payload.events:
        name, properties = usage_sanitizer.safe_client_event(
            e.event_type, e.event_name, e.properties
        )
        rows.append(
            AnalyticsEvent(
                user_id=user.id,
                session_id=meta.id,
                anon_user_id=meta.anon_user_id,
                source="client",
                event_type=e.event_type,
                event_name=name,
                path=usage_sanitizer.safe_page_path(e.path),
                properties=properties,
                viewport_w=usage_sanitizer.safe_viewport(meta.viewport_w),
                viewport_h=usage_sanitizer.safe_viewport(meta.viewport_h),
                ua_class=ua_class,
                locale=usage_sanitizer.safe_locale(meta.locale),
                tz=usage_sanitizer.safe_tz(meta.tz),
                occurred_at=_past(e.occurred_at, now),
                server_received_at=now,
            )
        )
    session.add_all(rows)
    # Materialise the OCEL object layer (Abb & Rehse model): flush for event
    # ids, then upsert ui_element/ui_group/application/system/user/task rows,
    # their part_of hierarchy, and the event->object links.
    await session.flush()
    event_refs: list[tuple[int, list[ObjectRef]]] = []
    all_relations: set[tuple[str, str, str]] = set()
    for row in rows:
        refs, relations = derive_client_objects(
            path=row.path,
            properties=row.properties,
            anon_user_id=payload.session.anon_user_id,
            ua_class=ua_class,
        )
        event_refs.append((row.id, refs))
        all_relations |= relations
    await persist_event_objects(
        session, user_id=user.id, event_refs=event_refs, relations=all_relations
    )
    await session.commit()
    return Response(status_code=status.HTTP_202_ACCEPTED)


def _past(dt: datetime | None, now: datetime) -> datetime:
    """The browser's time, unless its clock runs ahead or is far behind.

    Retention counts from this time, so a date in the future would keep an event forever.
    """
    if dt is None:
        return now
    naive = dt.astimezone(UTC).replace(tzinfo=None) if dt.tzinfo is not None else dt
    return naive if now - timedelta(days=2) <= naive <= now else now


# --------------------------------------------------------------------------
# Summary / export / wipe
# --------------------------------------------------------------------------


class TypeCount(BaseModel):
    event_type: str
    count: int


class AnalyticsSummary(BaseModel):
    enabled: bool
    total_events: int
    total_sessions: int
    sessions_last_30d: int
    oldest_event: UtcDateTime | None
    newest_event: UtcDateTime | None
    by_type: list[TypeCount]


@router.get("/summary", response_model=AnalyticsSummary)
async def get_summary(session: SessionDep, user: CurrentUserDep) -> AnalyticsSummary:
    cfg = usage_config.effective(
        await usage_config.load_config(session, user.id), exempt=await _user_exempt(session, user)
    )

    total_events = (
        await session.scalar(
            select(func.count())
            .select_from(AnalyticsEvent)
            .where(AnalyticsEvent.user_id == user.id)
        )
    ) or 0
    total_sessions = (
        await session.scalar(
            select(func.count())
            .select_from(AnalyticsSession)
            .where(AnalyticsSession.user_id == user.id)
        )
    ) or 0
    cutoff = datetime.now(UTC).replace(tzinfo=None) - timedelta(days=30)
    sessions_30d = (
        await session.scalar(
            select(func.count())
            .select_from(AnalyticsSession)
            .where(
                AnalyticsSession.user_id == user.id,
                AnalyticsSession.last_seen_at >= cutoff,
            )
        )
    ) or 0

    oldest = await session.scalar(
        select(func.min(AnalyticsEvent.occurred_at)).where(AnalyticsEvent.user_id == user.id)
    )
    newest = await session.scalar(
        select(func.max(AnalyticsEvent.occurred_at)).where(AnalyticsEvent.user_id == user.id)
    )

    by_type_rows = (
        await session.execute(
            select(AnalyticsEvent.event_type, func.count())
            .where(AnalyticsEvent.user_id == user.id)
            .group_by(AnalyticsEvent.event_type)
            .order_by(func.count().desc())
        )
    ).all()

    return AnalyticsSummary(
        enabled=cfg.enabled,
        total_events=int(total_events),
        total_sessions=int(total_sessions),
        sessions_last_30d=int(sessions_30d),
        oldest_event=oldest,
        newest_event=newest,
        by_type=[TypeCount(event_type=t, count=int(c)) for t, c in by_type_rows],
    )


class WipeResponse(BaseModel):
    deleted_events: int
    deleted_sessions: int
    new_anon_user_id_seed: str


@router.delete("/sync", response_model=WipeResponse)
async def wipe_events(session: SessionDep, user: CurrentUserDep) -> WipeResponse:
    events_deleted = (
        await session.scalar(
            select(func.count())
            .select_from(AnalyticsEvent)
            .where(AnalyticsEvent.user_id == user.id)
        )
    ) or 0
    sessions_deleted = (
        await session.scalar(
            select(func.count())
            .select_from(AnalyticsSession)
            .where(AnalyticsSession.user_id == user.id)
        )
    ) or 0
    await session.execute(delete(AnalyticsEvent).where(AnalyticsEvent.user_id == user.id))
    await session.execute(delete(AnalyticsSession).where(AnalyticsSession.user_id == user.id))
    # E2O rows cascade with their events; the object registry + O2O hierarchy
    # are user-keyed and need explicit deletes.
    await session.execute(delete(AnalyticsObject).where(AnalyticsObject.user_id == user.id))
    await session.execute(
        delete(AnalyticsObjectRelation).where(AnalyticsObjectRelation.user_id == user.id)
    )

    cfg: UsageConfig = (await usage_config.load_config(session, user.id)).model_copy(
        update={"anon_user_id_seed": str(uuid.uuid4())}
    )
    await usage_config.save_config(session, user.id, cfg)

    return WipeResponse(
        deleted_events=int(events_deleted),
        deleted_sessions=int(sessions_deleted),
        new_anon_user_id_seed=cfg.anon_user_id_seed,
    )


def event_to_dict(ev: AnalyticsEvent) -> dict[str, Any]:
    """Flatten one ``AnalyticsEvent`` row into a JSON-serialisable dict.

    The single source of truth for the export row shape - reused by the per-user
    NDJSON dump here and the admin cross-user NDJSON/CSV exports
    (``routes/admin.py``) so the two never drift. ``user_id`` is included because
    admin exports span users; the per-user export simply emits its own id.
    """
    return {
        "id": ev.id,
        "user_id": ev.user_id,
        "session_id": ev.session_id,
        "anon_user_id": ev.anon_user_id,
        "source": ev.source,
        "event_type": ev.event_type,
        "event_name": ev.event_name,
        "duration_ms": ev.duration_ms,
        "path": ev.path,
        "referrer": ev.referrer,
        "properties": ev.properties,
        "viewport_w": ev.viewport_w,
        "viewport_h": ev.viewport_h,
        "ua_class": ev.ua_class,
        "locale": ev.locale,
        "tz": ev.tz,
        "occurred_at": utc_isoformat(ev.occurred_at),
        "server_received_at": utc_isoformat(ev.server_received_at),
    }


ExportFormat = Literal["ndjson", "ocel-json", "ocel-sqlite", "ocel-xml"]


@router.get("/export")
async def export_events(
    session: SessionDep, user: CurrentUserDep, format: ExportFormat = "ndjson"
) -> Response:
    """Dump the caller's UI log - flat NDJSON (default) or object-centric OCEL 2.0.

    The OCEL variants (Abb & Rehse reference model, ocel-standard.org 2.0
    JSON/SQLite/XML) are written by pm4py to a private temp file that is
    deleted once the download finishes; the same library reads them back, so an
    export re-imports into Mate as an OCEL event log.
    """
    if format != "ndjson":
        from mate.api.services import analytics_ocel

        fmt = format.removeprefix("ocel-")
        assert fmt in ("json", "sqlite", "xml")
        filters: list[ColumnElement[bool]] = [AnalyticsEvent.user_id == user.id]
        frame = await analytics_ocel.load_ui_log(session, filters)
        if not frame.events:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="No events to export")
        path = await run_in_threadpool(
            lambda: analytics_ocel.write_ocel_tmp(analytics_ocel.build_ocel(frame), fmt)
        )
        return FileResponse(
            path,
            media_type=analytics_ocel.media_type(fmt),
            filename=analytics_ocel.download_name(fmt),
            background=BackgroundTask(_unlink_quiet, path),
        )

    async def _lines() -> AsyncIterator[str]:
        async for event in iter_events(user.id):
            yield json.dumps(event_to_dict(event), default=str) + "\n"

    return StreamingResponse(
        _lines(),
        media_type="application/x-ndjson",
        headers={"Content-Disposition": 'attachment; filename="mate-usage-log.ndjson"'},
    )


async def iter_events(user_id: str, *, page_size: int = 1000) -> AsyncIterator[AnalyticsEvent]:
    """All stored events of one account, oldest first, a page at a time."""
    last_id = 0
    while True:
        async with get_sessionmaker()() as session:
            page = list(
                await session.scalars(
                    select(AnalyticsEvent)
                    .where(AnalyticsEvent.user_id == user_id, AnalyticsEvent.id > last_id)
                    .order_by(AnalyticsEvent.id)
                    .limit(page_size)
                )
            )
        for event in page:
            yield event
        if len(page) < page_size:
            return
        last_id = page[-1].id


def _unlink_quiet(path: Path) -> None:
    with contextlib.suppress(FileNotFoundError):
        path.unlink()
