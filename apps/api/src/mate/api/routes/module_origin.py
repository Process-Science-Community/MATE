"""/api/v1/event-logs/{log_id}/modules/{module_id}/origin - where a result comes from.

Which module version computed the stored results, when, and on which state of the log's
data. Read from what `ResultCache` noted when it wrote them, never reconstructed: a module
update or a data change after the computation must not relabel an old result.
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Annotated, Any

from fastapi import APIRouter, Header, HTTPException
from pydantic import BaseModel

from mate.api.auth import CurrentUserDep
from mate.api.db.models import EventLog
from mate.api.db.session import SessionDep
from mate.api.hub.gate import ensure_log_usable, source_dataset_for
from mate.api.modules import get_module_loader
from mate.api.modules.cache import STAMP_SUFFIX, Stamp, filter_variant, result_dir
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


def _stored(folder: Path) -> ComputedOrigin | None:
    if not folder.is_dir():
        return None
    with eviction.LeaseDir(folder):
        keys = {
            p.stem
            for p in folder.iterdir()
            if p.is_file()
            and p.suffix in (".json", ".parquet", ".bin")
            and not p.name.startswith("__")
        }
        stamps: list[Stamp] = []
        for key in keys:
            try:
                stamp = Stamp.parse((folder / f"{key}{STAMP_SUFFIX}").read_text())
            except (OSError, ValueError):
                continue
            if stamp.revision >= 0:  # below: being written
                stamps.append(stamp)
    if not keys:
        return None
    if not stamps:
        return ComputedOrigin()
    revision = max(s.revision for s in stamps)
    group = [s for s in stamps if s.revision == revision]
    timed = [s for s in group if s.computed_at is not None]
    if not timed:
        return ComputedOrigin(data_revision=revision)
    newest = max(timed, key=lambda s: s.computed_at)  # type: ignore[arg-type,return-value]
    times = [s.computed_at for s in timed if s.module_version == newest.module_version]
    return ComputedOrigin(
        data_revision=revision,
        module_version=newest.module_version,
        first_at=min(t for t in times if t),
        last_at=newest.computed_at,
    )


@router.get("", response_model=ModuleOrigin)
async def get_module_origin(
    log_id: str,
    module_id: str,
    session: SessionDep,
    user: CurrentUserDep,
    event_filter: Annotated[str | None, Header(alias="X-FF-Event-Filter")] = None,
) -> ModuleOrigin:
    """Where the module's results for this log come from. Reads only: it starts no run."""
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
    computed = await asyncio.to_thread(_stored, folder)
    revision = int(log.data_revision or 0)
    # Every committed filter raises the revision, and a page or dashboard filter has its own
    # results. Without a recorded revision only a log that never changed is certain.
    filter_recorded = (
        override is not None
        or computed is None
        or computed.data_revision == revision
        or (computed.data_revision is None and revision <= 1)
    )
    if computed is not None and owner != module_id:
        # A submodule shares its parent's folder. shortcut: its own entries are not told
        # apart, so nothing is claimed about the time; needs the submodule id in the stamp.
        computed = ComputedOrigin()

    dataset = await source_dataset_for(session, log) if is_owner else None
    return ModuleOrigin(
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
