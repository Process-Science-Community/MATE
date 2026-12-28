"""/api/v1/event-logs/{log_id}/modules/{module_id}/origin - where a result comes from.

Which module version computed the stored results, when, and on which state of the log's
data. Read from what `ResultCache` noted when it wrote them, never reconstructed: a module
update or a data change after the computation must not relabel an old result.

``/origin/method`` is the same for a report or a paper: everything a second person needs to
repeat the result, as JSON and as a text to cite, and what is missing for that.
"""

from __future__ import annotations

import asyncio
import hashlib
from datetime import UTC
from functools import lru_cache
from pathlib import Path
from typing import Annotated, Any

from fastapi import APIRouter, Header, HTTPException
from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncSession

from mate.api.auth import CurrentUser, CurrentUserDep
from mate.api.build import UNKNOWN
from mate.api.db.models import EventLog
from mate.api.db.session import SessionDep
from mate.api.hub.gate import ensure_log_usable, source_dataset_for
from mate.api.ingest.storage import log_paths
from mate.api.modules import get_module_loader
from mate.api.modules.cache import (
    STAMP_SUFFIX,
    Stamp,
    filter_variant,
    result_dir,
)
from mate.api.modules.dataset_config import recorded_settings, unrecorded_settings
from mate.api.modules.event_editing import cells_edited
from mate.api.modules.installs import user_owns_module
from mate.api.modules.loader import decode_event_filter_header
from mate.api.schemas.common import UtcDateTime
from mate.api.sharing import user_can_access_log_module
from mate.api.storage import eviction
from mate.api.storage import sync as storage_sync
from mate.sdk.manifest import Source

router = APIRouter(prefix="/event-logs/{log_id}/modules/{module_id}/origin", tags=["event-logs"])


class ComputedOrigin(BaseModel):
    """What the newest stored results have in common. Null: not recorded."""

    data_revision: int | None = None
    module_version: str | None = None
    # A module can store several results, each when it is first asked for.
    first_at: UtcDateTime | None = None
    last_at: UtcDateTime | None = None


class OriginDataset(BaseModel):
    slug: str
    title: str
    revision: int


class ModuleOrigin(BaseModel):
    module_id: str
    module_name: str
    # The version installed now; `computed.module_version` is the one that computed.
    module_version: str
    sources: list[Source]
    # Null for someone who sees the log through a shared dashboard.
    log_name: str | None
    data_revision: int
    # Set for a copy of a published dataset (owner only, like the log's name).
    dataset: OriginDataset | None = None
    filter_active: bool
    # The conditions, for the log's owner only.
    filter: list[dict[str, Any]] | None = None
    # False when the results are from another state of the log: the filter of that time
    # was not recorded.
    filter_recorded: bool
    # Null: nothing is stored, the module computed when it was opened.
    computed: ComputedOrigin | None


def _stored(
    folder: Path, submodule: str | None = None
) -> tuple[ComputedOrigin | None, dict[str, Stamp]]:
    """What the stored results have in common, and the stamp of each that has one. A parent
    and its submodules share a folder; only the results of the one that is asked for count."""
    if not folder.is_dir():
        return None, {}
    with eviction.LeaseDir(folder):
        keys = {
            p.stem
            for p in folder.iterdir()
            if p.is_file()
            and p.suffix in (".json", ".parquet", ".bin")
            and not p.name.startswith("__")
        }
        stamps: dict[str, Stamp] = {}
        for key in sorted(keys):
            try:
                stamp = Stamp.parse((folder / f"{key}{STAMP_SUFFIX}").read_text())
            except (OSError, ValueError):
                continue
            made_by = (stamp.submodule or {}).get("id")
            if made_by != submodule and made_by is not None:
                keys.discard(key)
            elif made_by == submodule and stamp.revision >= 0:  # below: being written
                version = (stamp.submodule or {}).get("version") or stamp.module_version
                stamps[key] = stamp._replace(module_version=version)
    if not keys:
        return None, {}
    if not stamps:
        return ComputedOrigin(), {}
    revision = max(s.revision for s in stamps.values())
    group = [s for s in stamps.values() if s.revision == revision]
    timed = [s for s in group if s.computed_at is not None]
    if not timed:
        return ComputedOrigin(data_revision=revision), stamps
    newest = max(timed, key=lambda s: s.computed_at)  # type: ignore[arg-type,return-value]
    times = [s.computed_at for s in timed if s.module_version == newest.module_version]
    return ComputedOrigin(
        data_revision=revision,
        module_version=newest.module_version,
        first_at=min(t for t in times if t),
        last_at=newest.computed_at,
    ), stamps


@router.get("", response_model=ModuleOrigin)
async def get_module_origin(
    log_id: str,
    module_id: str,
    session: SessionDep,
    user: CurrentUserDep,
    event_filter: Annotated[str | None, Header(alias="X-FF-Event-Filter")] = None,
) -> ModuleOrigin:
    """Where the module's results for this log come from. Reads only: it starts no run."""
    origin, _stamps = await _origin(session, user, log_id, module_id, event_filter)
    return origin


async def _origin(
    session: AsyncSession, user: CurrentUser, log_id: str, module_id: str, event_filter: str | None
) -> tuple[ModuleOrigin, dict[str, Stamp]]:
    if not await user_can_access_log_module(session, log_id, user.id, module_id):
        raise HTTPException(status_code=404, detail="Event log not found.")
    log = await session.get_one(EventLog, log_id)
    await ensure_log_usable(session, log)
    is_owner = log.user_id == user.id
    loader = get_module_loader()
    loaded = loader.loaded.get(module_id)
    if loaded is None or (is_owner and not await user_owns_module(session, user.id, module_id)):
        raise HTTPException(status_code=404, detail=f"Module {module_id!r} is not installed.")

    override = decode_event_filter_header(event_filter)
    filters = override if override is not None else (log.active_filter or [])
    owner = loader.cache_owner(module_id)
    folder = result_dir(
        log.user_id, log_id, owner, filter_variant(override) if override is not None else None
    )
    await asyncio.to_thread(storage_sync.hydrate_existing_sync, folder)
    computed, stamps = await asyncio.to_thread(
        _stored, folder, module_id if owner != module_id else None
    )
    revision = int(log.data_revision or 0)
    # Every committed filter raises the revision, and a page or dashboard filter has its own
    # results. Without a recorded revision only a log that never changed is certain.
    filter_recorded = (
        override is not None
        or computed is None
        or computed.data_revision == revision
        or (computed.data_revision is None and revision <= 1)
    )

    dataset = await source_dataset_for(session, log) if is_owner else None
    origin = ModuleOrigin(
        module_id=module_id,
        module_name=loaded.manifest.name,
        module_version=loader.run_version(module_id) or loaded.manifest.version,
        sources=list(loaded.manifest.source),
        log_name=log.name if is_owner else None,
        data_revision=revision,
        dataset=(
            OriginDataset(slug=dataset.slug, title=dataset.title, revision=dataset.revision)
            if dataset is not None
            else None
        ),
        filter_active=bool(filters),
        filter=filters if is_owner else None,
        filter_recorded=filter_recorded,
        computed=computed,
    )
    return origin, stamps


# ── the method behind a result ───────────────────────────────────────────────

_MATE = (
    "MATE: a modular process mining platform. European Research Center for Information "
    "Systems (ERCIS), University of Münster. https://github.com/Process-Science-Community/MATE"
)
_OP_LABELS = {
    "contains": "contains",
    "equals": "=",
    "gte": "≥",
    "lte": "≤",
    "is_null": "is empty",
    "is_not_null": "is not empty",
    "in": "is any of",
}
# A module can store a result per parameter; the newest are enough to identify a figure.
_MAX_RESULTS = 100


class MethodLog(BaseModel):
    """The log a result was computed on, without its name: enough to recognise the file."""

    format: str | None
    # SHA-256 of the file that was uploaded. Null when it is no longer there.
    sha256: str | None
    events: int | None
    cases: int | None
    # Which column was read as case, activity, timestamp and so on.
    column_roles: dict[str, Any] | None
    # Cells were changed in MATE: the uploaded file alone does not give this result.
    edited: bool


class StoredResult(BaseModel):
    key: str
    data_revision: int
    module_version: str | None
    computed_at: UtcDateTime | None
    settings: dict[str, Any] | None


class ResultMethod(ModuleOrigin):
    """How a result was produced: for a report, a paper or a second person."""

    # The settings the stored results were computed with. Null: not recorded, or they
    # differ (then `results` has them one by one), or the reader is not the log's owner.
    settings: dict[str, Any] | None = None
    # The versions that computed, or with nothing stored those that run now.
    software: dict[str, str] | None = None
    log: MethodLog | None = None
    results: list[StoredResult] = []
    # What someone who repeats this has to find out elsewhere.
    not_recorded: list[str]
    # The same as text, with the references.
    text: str


@lru_cache(maxsize=256)
def _sha256(path: str, _size: int, _changed: int) -> str:
    with Path(path).open("rb") as file:
        return hashlib.file_digest(file, "sha256").hexdigest()


def _file_hash(folder: Path) -> str | None:
    with eviction.LeaseDir(folder):
        for path in sorted(folder.glob("original.*")):
            stat = path.stat()
            return _sha256(str(path), stat.st_size, stat.st_mtime_ns)
    return None


def _describe_filter(origin: ModuleOrigin, with_values: bool) -> str:
    if not origin.filter_recorded:
        return "not recorded"
    if not origin.filter_active:
        return "none"
    if not origin.filter:
        return "active"
    if not with_values:
        fields = ", ".join(dict.fromkeys(str(f.get("field")) for f in origin.filter))
        count = len(origin.filter)
        return f"{count} {'condition' if count == 1 else 'conditions'} on {fields}"
    parts: list[str] = []
    for entry in origin.filter:
        value: Any = entry.get("value")
        if value is None:
            value = ""
        shown = ", ".join(map(str, value)) if isinstance(value, list) else str(value)
        op = str(entry.get("op"))
        parts.append(f"{entry.get('field')} {_OP_LABELS.get(op, op)} {shown}".strip())
    return "; ".join(parts)


def _text(method: ResultMethod, with_values: bool, citation: str | None) -> str:
    """What was run first, then the method behind it, then what is missing."""
    computed = method.computed
    version = computed.module_version if computed else method.module_version
    revision = computed.data_revision if computed else method.data_revision
    if computed is None:
        when = "Nothing is stored: the module computes when it is opened"
    elif computed.last_at is None:
        when = "Time of computation not recorded"
    else:
        at = computed.last_at
        at = at.replace(tzinfo=UTC) if at.tzinfo is None else at.astimezone(UTC)
        when = f"Computed {at:%Y-%m-%d %H:%M} UTC"
    lines = [
        f"{method.module_name} ({method.module_id}) {version or '(version not recorded)'}, MATE. "
        f"Log: {method.log_name or '(name omitted)'}, "
        f"data revision {'not recorded' if revision is None else revision}. "
        f"Filter: {_describe_filter(method, with_values)}. {when}."
    ]
    if method.settings:
        values = ", ".join(
            f"{key} = {'default' if value is None else value}"
            for key, value in method.settings.items()
        )
        lines.append(f"Settings: {values}.")
    if method.log is not None:
        log = method.log
        lines.append(
            f"Log file: {(log.format or 'unknown format').upper()}, {log.events or 0} events"
            + (f" in {log.cases} cases" if log.cases is not None else "")
            + (f", SHA-256 {log.sha256}" if log.sha256 else ", no longer available")
            + (
                f". Columns: {renamed}"
                if (
                    renamed := ", ".join(
                        f"{column} read as {role}"
                        for role, column in (log.column_roles or {}).items()
                        if column != role
                    )
                )
                else ""
            )
            + (". Cells were edited in MATE afterwards." if log.edited else ".")
        )
    if method.dataset is not None:
        lines.append(
            f'The log is a copy of the MATE dataset "{method.dataset.title}" '
            f"({method.dataset.slug}), revision {method.dataset.revision}."
            + (f" Cite it as: {citation}" if citation else "")
        )
    if method.software:
        lines.append(
            "Computed with: " + ", ".join(f"{k} {v}" for k, v in method.software.items()) + "."
        )
    if method.sources:
        lines.append("Method:")
        lines += [
            f"{s.full_citation} {s.url}"
            if s.url and s.url not in s.full_citation
            else s.full_citation
            for s in method.sources
        ]
    lines += ["Software:", _MATE, "Not recorded: " + "; ".join(method.not_recorded) + "."]
    return "\n".join(lines)


@router.get("/method", response_model=ResultMethod)
async def get_result_method(
    log_id: str,
    module_id: str,
    session: SessionDep,
    user: CurrentUserDep,
    log_name: bool = False,
    filter_values: bool = False,
    event_filter: Annotated[str | None, Header(alias="X-FF-Event-Filter")] = None,
) -> ResultMethod:
    """How the module's results for this log were produced, to cite or repeat them.

    The name of the log and the values of the filter are in it only on request: the export
    is made to be passed on. A reader who is not the log's owner gets neither, nor the
    settings and the log's details."""
    origin, stamps = await _origin(session, user, log_id, module_id, event_filter)
    log = await session.get_one(EventLog, log_id)
    is_owner = log.user_id == user.id
    module = get_module_loader().loaded[module_id]
    manifest = module.manifest

    computed = origin.computed
    settings: dict[str, Any] | None = None
    software: dict[str, str] | None = module.software if computed is None else None
    settings_differ = False
    if computed is None:
        config = await get_module_loader().resolved_config(session, module_id, user.id, log)
        settings = recorded_settings(manifest, config)
    else:
        current = [
            s
            for s in stamps.values()
            if s.revision == computed.data_revision and s.module_version == computed.module_version
        ]
        known = [s.settings for s in current if s.settings is not None]
        settings_differ = any(s != known[0] for s in known)
        if known and len(known) == len(current) and not settings_differ:
            settings = known[0]
        if current:
            software = max(current, key=lambda s: str(s.computed_at)).software

    missing = ["choices made on the module's page, such as the selected view or algorithm"]
    if settings_differ and is_owner:
        missing.append("one set of settings, because the stored results used different ones")
    elif not is_owner:
        missing.append("settings and details of the log, which only its owner sees")
    elif settings is None:
        missing.append("the module's settings")
    if other := unrecorded_settings(manifest):
        missing.append(f"account settings ({', '.join(other)})")
    if manifest.ai_models is not None:
        missing.append("the AI model")
    if software is None:
        missing.append("the software versions")
    elif (commit := software.get("commit", UNKNOWN)) == UNKNOWN:
        missing.append("the commit of MATE")
    elif commit.endswith("-dirty"):
        missing.append("changes to MATE's source after that commit")
    if origin.dataset is None:
        missing.append("a public copy of the log")

    details: MethodLog | None = None
    citation: str | None = None
    if is_owner:
        folder = log_paths(log_id, log.user_id).root
        await storage_sync.hydrate_original(log.user_id, log_id)
        details = MethodLog(
            format=log.source_format,
            sha256=await asyncio.to_thread(_file_hash, folder),
            events=log.events_count,
            cases=log.cases_count,
            column_roles=log.column_roles,
            edited=await cells_edited(session, log),
        )
        dataset = await source_dataset_for(session, log)
        citation = dataset.citation if dataset is not None else None

    newest = sorted(stamps.items(), key=lambda kv: str(kv[1].computed_at), reverse=True)
    hidden = {} if filter_values or origin.filter is None else {"value"}
    method = ResultMethod(
        **origin.model_dump(exclude={"log_name", "filter", "sources"}),
        sources=origin.sources,
        log_name=origin.log_name if log_name else None,
        filter=(
            [{k: v for k, v in f.items() if k not in hidden} for f in origin.filter]
            if origin.filter is not None
            else None
        ),
        settings=settings if is_owner else None,
        software=software,
        log=details,
        results=[
            StoredResult(
                key=key,
                data_revision=stamp.revision,
                module_version=stamp.module_version,
                computed_at=stamp.computed_at,
                settings=stamp.settings,
            )
            for key, stamp in newest[:_MAX_RESULTS]
        ]
        if is_owner
        else [],
        not_recorded=missing,
        text="",
    )
    method.text = _text(method, filter_values, citation)
    return method
