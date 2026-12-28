"""/api/v1/modules - list manifests, per-log availability, get/put config.

Module-defined routes are mounted by the loader (phase 5) directly onto the
app under ``/api/v1/modules/{id}/...`` - they do **not** go through this
router; this router covers the platform's own module-meta surface.
"""

from __future__ import annotations

import hashlib
import re
import tempfile
from pathlib import Path
from typing import Annotated, Any

from fastapi import APIRouter, File, HTTPException, Query, Request, Response, UploadFile, status
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from mate.api.auth import CurrentUserDep, get_owned_event_log
from mate.api.auth.dependencies import ensure_not_sandboxed
from mate.api.config import get_settings
from mate.api.db.models import (
    EventLog,
    LogModuleConfig,
    ModuleConfig,
    ModuleLayout,
    ModuleReview,
    UserSetting,
)
from mate.api.db.session import SessionDep
from mate.api.db.upsert import upsert_insert
from mate.api.hub.gate import ensure_log_usable
from mate.api.jobs.runtime import get_job_runtime
from mate.api.modules import ModuleLoader, config_secrets, feedback, get_module_loader
from mate.api.modules.availability import Availability
from mate.api.modules.cards import (
    MODEL_LOCK_SENTINEL,
    card_key,
    card_owned_keys,
    derive_cards,
    resolve_card_overlays,
)
from mate.api.modules.dataset_config import (
    dataset_keys,
    dataset_parts,
    drop_inherited,
    invalidate_inheriting_logs,
    invalidate_log,
    invalidating_keys,
    validate_config,
)
from mate.api.modules.defaults import (
    DEFAULTS_SEEDED_KEY,
    get_admin_default_ids,
    get_excluded_default_ids,
)
from mate.api.modules.feedback import AuthorFeedback, FeedbackBody
from mate.api.modules.guides import has_guide, read_guide
from mate.api.modules.install_jobs import JOB_TYPE_UPLOAD
from mate.api.modules.installs import (
    record_install,
    seed_default_modules,
    user_module_ids,
    user_owns_module,
)
from mate.api.modules.reviews import ReviewPayload, require_review, review_payload
from mate.api.modules.sandbox import is_sandboxed, sandbox_mode, uploads_active
from mate.api.modules.uninstall import uninstall_for_user
from mate.api.policy import SCOPE_CARD, resolve
from mate.api.schemas.common import UtcDateTime
from mate.api.schemas.event_logs import LogModel
from mate.api.sharing import user_can_access_log_module
from mate.api.storage import admission
from mate.sdk.layout import LAYOUT_FILENAME
from mate.sdk.layout import ModuleLayout as FileModuleLayout
from mate.sdk.manifest import Artifact, Manifest, Source
from mate.sdk.module import SubModule

# UserSetting key holding the per-user record of which default module ids have
# already been offered to a user (a JSON list). Seeding grants only the defaults
# that are new since the last visit, so a freshly bundled module reaches
# existing users automatically while a default the user intentionally removed
# stays gone (its id is already in the recorded set). Legacy rows hold a bare
# `true` (the old one-shot "seeded at least once" flag). Shared with the admin
# default-declaration path via `modules.defaults`.
_DEFAULTS_SEEDED_KEY = DEFAULTS_SEEDED_KEY

router = APIRouter(prefix="/modules", tags=["modules"])


async def _assert_owns_module(session: SessionDep, user_id: str, module_id: str) -> None:
    """404 unless *user_id* has *module_id* installed.

    Module code is shared in-process, so a non-owner could otherwise read a
    module's manifest/config they never installed. 404 (not 403) avoids
    leaking which module ids exist.
    """
    if not await user_owns_module(session, user_id, module_id):
        raise HTTPException(status_code=404, detail=f"Module {module_id!r} is not installed.")


def _module_folder(loader: ModuleLoader, module_id: str) -> Path | None:
    """The loaded module's folder, or ``None`` if it isn't loaded.

    Read defensively: some tests register stub entries in ``loader.loaded`` that
    carry no ``discovered`` record.
    """
    folder = getattr(getattr(loader.loaded.get(module_id), "discovered", None), "folder", None)
    return folder if isinstance(folder, Path) else None


def _has_page(loader: ModuleLoader, module_id: str, has_panel: bool) -> bool:
    """A TSX panel or a declarative ``layout.json`` renders the module page."""
    folder = _module_folder(loader, module_id)
    return has_panel or (folder is not None and (folder / LAYOUT_FILENAME).is_file())


def _is_uploaded(loader: ModuleLoader, module_id: str) -> bool:
    folder = _module_folder(loader, module_id)
    return folder is not None and is_sandboxed(folder)


def _submodule(loader: ModuleLoader, module_id: str) -> SubModule | None:
    return getattr(loader.loaded.get(module_id), "submodule", None)


def _has_guide(loader: ModuleLoader, module_id: str) -> bool:
    if (sub := _submodule(loader, module_id)) is not None:
        return sub.guide is not None
    folder = _module_folder(loader, module_id)
    return folder is not None and has_guide(folder)


async def _reconcile_default_modules(
    session: AsyncSession, user_id: str, default_ids: set[str]
) -> None:
    """Grant *user_id* any default modules not previously offered to them.

    The set of already-offered default ids is recorded per user. On each visit
    we grant only the defaults that are new since last time, then extend the
    record - so a newly bundled default shows up for existing users without a
    re-seed, while a default the user intentionally uninstalled is not brought
    back (its id is already in the recorded set).

    A legacy row stores a bare ``True`` (the old one-shot flag); we can't recover
    which ids it covered, so it is treated as "nothing recorded" and the full
    current default set is reconciled once. That can re-grant a default removed
    *before* this upgrade, but only that once - afterwards the row is an id list
    and removals stick.
    """
    row = await session.get(UserSetting, (user_id, _DEFAULTS_SEEDED_KEY))
    tracked = row is not None and isinstance(row.value_json, list)
    recorded: set[str] = set(row.value_json) if tracked else set()  # type: ignore[arg-type]
    new_ids = default_ids - recorded
    if not new_ids and tracked:
        return

    await seed_default_modules(session, user_id, new_ids)
    merged = sorted(recorded | default_ids)
    if row is None:
        # A first page view sends several of these at once; whoever is first writes the row.
        await session.execute(
            upsert_insert(session, UserSetting)
            .values(user_id=user_id, key=_DEFAULTS_SEEDED_KEY, value_json=merged)
            .on_conflict_do_nothing()
        )
    else:
        row.value_json = merged


async def reconcile_user_default_modules(
    session: AsyncSession, loader: ModuleLoader, user_id: str
) -> None:
    """Grant *user_id* the effective default modules (see ``_reconcile_default_modules``).

    Effective defaults = bundled ids + admin-declared ids (the latter filtered to
    actually-loaded modules so we never seed an id that can't be listed), minus
    the ids an admin withheld. Also used by the sample-content seeder, which has
    to install the defaults before the account's first visit.
    """
    admin_ids = await get_admin_default_ids(session)
    withheld = await get_excluded_default_ids(session)
    effective_defaults = (loader.default_module_ids | (admin_ids & set(loader.loaded))) - withheld
    await _reconcile_default_modules(session, user_id, effective_defaults)


def _evaluates_resources(manifest: Manifest) -> bool:
    """Whether the module cannot work without `resource`, so it is about the individual
    people or machines behind the events. shortcut: a module that only uses the column
    when it is there is not marked; needs a declaration in the manifest."""
    return "resource" in manifest.requirements.event_log.required_columns


class ModuleSummary(BaseModel):
    id: str
    name: str
    version: str
    category: str
    description: str | None = None
    about: str | None = None
    # Cited works (max 20), each `{title, fullCitation, url?}`. The manifest has
    # no author fields - the citation string carries the author names.
    source: list[Source] = Field(default_factory=list)
    # Optional named links (max 20) - repo, dataset, demo, released model.
    artifacts: list[Artifact] = Field(default_factory=list)
    license: str | None = None
    # Search terms from the manifest, not shown.
    keywords: list[str] = Field(default_factory=list)
    evaluates_resources: bool = False
    provides: list[str]
    consumes: list[str]
    has_frontend: bool
    # Uploaded here rather than shipped with the platform: runs in the sandbox, and
    # `GET /modules/{id}/review` has its scan report and approval state.
    is_uploaded: bool = False
    # An account uploaded it and still exists, so feedback has an author to reach.
    has_author: bool = False
    # Whether the module ships a `HOW_TO_USE.md` (the topbar's "How to use"
    # panel). Compulsory for new modules; false only for a module that was
    # installed before the rule - `GET /modules/{id}/guide` serves the text.
    has_guide: bool = False
    # Whether the module page renders the platform's log-scoped filter bar above
    # the panel (manifest `frontend.log_filter`). Folds in whether there is a page
    # at all (a panel or a `layout.json`): with neither there is nothing to filter.
    supports_log_filter: bool = True
    enabled: bool = True
    is_confidential_safe: bool = False
    # The module has settings that apply per event log (``ui.scope: dataset``),
    # edited on the log's Settings tab via ``/datasets/{log_id}/config``.
    has_dataset_settings: bool = False
    availability: Availability | None = None
    # Modules that must have computed for a log before this one's panel can show
    # data - itself when it precomputes, plus what it needs first (chained producers,
    # hard `requirements.modules`), in dependency order. Empty means the module needs
    # no gate: it computes inline or on an explicit user action. The UI gates a
    # module page / dashboard card on exactly these (`/event-logs/{id}/module-runs`).
    precompute_deps: list[str] = Field(default_factory=list)


class ModuleConfigPayload(BaseModel):
    config: dict[str, Any] = {}
    enabled: bool = True
    # Set by GET/PUT: True only when *every* settings card the module exposes is
    # admin-locked (back-compat "whole module is controlled" flag). Ignored on
    # PUT input.
    controlled_by_admin: bool = False
    # Set by GET/PUT: per-card lock state, ``{card_id: locked}`` for each card
    # the module exposes (config / ai / model). The detail page disables each
    # card independently from this. Ignored on PUT input.
    controlled_cards: dict[str, bool] = {}
    # Set by GET/PUT: which secrets are stored (``ai.api_key`` or a property name). The
    # values themselves never leave the server; see ``modules/config_secrets.py`` for how
    # a PUT keeps, replaces or removes one.
    secrets_set: list[str] = []


@router.get("", response_model=list[ModuleSummary])
async def list_modules(
    session: SessionDep,
    user: CurrentUserDep,
    log_id: Annotated[str | None, Query()] = None,
) -> list[ModuleSummary]:
    try:
        loader = get_module_loader()
    except HTTPException:
        return []
    manifests = loader.manifests()
    if not manifests:
        return []

    # Lazily reconcile the per-user default set. We do it here (not in the auth
    # layer) because this is the path that already holds both the loader and a
    # session, and it runs on every visit to the modules surface. Effective
    # defaults = bundled ids + admin-declared ids (the latter filtered to
    # actually-loaded modules so we never seed an id that can't be listed).
    await reconcile_user_default_modules(session, loader, user.id)

    # Per-user visibility: only modules this user has installed. The loader
    # holds every module loaded into the process (shared), so we intersect.
    owned = await user_module_ids(session, user.id)
    manifests = [m for m in manifests if m.id in owned]
    if not manifests:
        return []

    avail_map: dict[str, Availability] = {}
    if log_id is not None:
        log_row = await get_owned_event_log(session, log_id, user.id)
        avail_map = loader.availability_for(
            detected_schema=log_row.detected_schema,
            events_count=log_row.events_count,
            cases_count=log_row.cases_count,
            installed_module_ids=owned,
            log_model=log_row.log_model,
        )

    rows = await session.execute(
        select(ModuleConfig.module_id, ModuleConfig.enabled).where(ModuleConfig.user_id == user.id)
    )
    enabled_map: dict[str, bool] = {module_id: enabled for module_id, enabled in rows.all()}
    with_author = set(
        await session.scalars(
            select(ModuleReview.module_id).where(ModuleReview.uploader_id.is_not(None))
        )
    )

    return [
        ModuleSummary(
            id=m.id,
            name=m.name,
            version=m.version,
            category=m.category,
            description=m.description,
            about=m.about,
            source=list(m.source),
            artifacts=list(m.artifacts),
            license=m.license,
            keywords=list(m.keywords),
            evaluates_resources=_evaluates_resources(m),
            provides=list(m.provides),
            consumes=list(m.consumes),
            has_frontend=bool(m.frontend.panel),
            is_uploaded=_is_uploaded(loader, m.id),
            has_author=m.id in with_author,
            has_guide=_has_guide(loader, m.id),
            supports_log_filter=_has_page(loader, m.id, bool(m.frontend.panel))
            and m.frontend.log_filter,
            enabled=enabled_map.get(m.id, m.default_enabled),
            is_confidential_safe=m.is_confidential_safe,
            has_dataset_settings=bool(dataset_keys(m)),
            availability=avail_map.get(m.id),
            precompute_deps=loader.precompute_deps(m.id, owned),
        )
        for m in manifests
    ]


class UnavailableModule(BaseModel):
    """A module the caller has that does not run. The reason is for admins (Admin → Modules)."""

    id: str
    name: str


@router.get("/not-running", response_model=list[UnavailableModule])
async def list_not_running(session: SessionDep, user: CurrentUserDep) -> list[UnavailableModule]:
    """The caller's modules that failed to start or whose worker keeps crashing. The first
    kind is missing from ``GET /modules``, which looks as if it had been removed."""
    loader = get_module_loader()
    broken = loader.problems().keys() & await user_module_ids(session, user.id)
    found: list[UnavailableModule] = []
    for mid in sorted(broken):
        known = loader.loaded.get(mid) or loader.load_errors.get(mid, (None,))[0]
        found.append(UnavailableModule(id=mid, name=known.manifest.name if known else mid))
    return found


class CatalogModule(BaseModel):
    """A module the caller can add. No uploader or reviewer name."""

    id: str
    name: str
    version: str
    category: str
    description: str | None = None
    keywords: list[str] = Field(default_factory=list)
    # Reviewed upload, runs in the sandbox. False: ships with the platform.
    is_uploaded: bool
    is_recommended: bool
    reviewed_at: UtcDateTime | None = None
    # Declared by the author, not checked.
    is_confidential_safe: bool = False
    evaluates_resources: bool = False


async def _catalog(
    session: AsyncSession, loader: ModuleLoader, user_id: str
) -> list[CatalogModule]:
    """Loaded modules *user_id* does not have and may add: approved uploads, and what
    ships with the platform unless an admin withheld it."""
    owned = await user_module_ids(session, user_id)
    withheld = await get_excluded_default_ids(session)
    recommended = loader.default_module_ids | await get_admin_default_ids(session)
    approved = {
        r.module_id: r
        for r in await session.scalars(
            select(ModuleReview).where(ModuleReview.status == "approved")
        )
    }
    found: list[CatalogModule] = []
    for m in loader.manifests():
        if m.id in owned or _submodule(loader, m.id) is not None:
            continue
        uploaded = _is_uploaded(loader, m.id)
        if m.id in withheld and not uploaded:
            continue
        review = approved.get(m.id) if uploaded else None
        if review is None and (uploaded or m.id not in loader.default_module_ids):
            continue
        found.append(
            CatalogModule(
                id=m.id,
                name=m.name,
                version=m.version,
                category=m.category,
                description=m.description,
                keywords=list(m.keywords),
                is_uploaded=uploaded,
                is_recommended=m.id in recommended,
                reviewed_at=review.reviewed_at if review is not None else None,
                is_confidential_safe=m.is_confidential_safe,
                evaluates_resources=_evaluates_resources(m),
            )
        )
    return sorted(found, key=lambda m: m.name.lower())


@router.get("/catalog", response_model=list[CatalogModule])
async def list_catalog(session: SessionDep, user: CurrentUserDep) -> list[CatalogModule]:
    """What the caller can add to their account."""
    return await _catalog(session, get_module_loader(), user.id)


@router.post("/{module_id}/add", status_code=status.HTTP_204_NO_CONTENT)
async def add_from_catalog(module_id: str, session: SessionDep, user: CurrentUserDep) -> None:
    """Add a module from the catalogue to the caller's own account. ``DELETE`` removes it."""
    loader = get_module_loader()
    async with await loader.id_lock(module_id):  # an admin may be withdrawing it
        if module_id not in {m.id for m in await _catalog(session, loader, user.id)}:
            raise HTTPException(status_code=404, detail=f"Module {module_id!r} cannot be added.")
        await record_install(session, user.id, module_id, source="catalog")
        await session.commit()
    await loader.bus.publish(
        "module.installed", {"id": module_id, "source": "catalog", "user_id": user.id}
    )


class DashboardCard(BaseModel):
    """One placeable card the Dashboards palette can drop onto a board.

    Aggregated from every owned module's ``frontend.widgets`` so the palette
    can render the full catalog without loading any bundle - the bundle itself
    is fetched lazily by ``useWidget(module_id, widget_id)`` when the card is
    actually mounted.
    """

    module_id: str
    module_name: str
    widget_id: str
    title: str
    description: str | None = None
    icon: str | None = None
    default_w: int = 6
    default_h: int = 8
    # Whether the card can be resized on a dashboard. When false the card is a
    # fixed size (locked to `default_w`/`default_h`); when true it can be resized
    # no smaller than `min_w`/`min_h`.
    resizable: bool = True
    # Smallest size the card may be resized to, in units of the fixed 12-column
    # grid. Ignored when the card is not resizable.
    min_w: int = 2
    min_h: int = 3
    # Absolute pixel floors. These are what make a minimum real: a grid unit is
    # only a size once the board's width is known, so the canvas resolves these
    # against the measured width and takes whichever floor is larger. 0 = the
    # widget declares none.
    min_px_w: int = 0
    min_px_h: int = 0
    # Per-card settings schema (same dialect as module `config_schema`). The
    # palette renders a settings form from this for each placed card in edit
    # mode. ``None`` ⇒ the card has no options beyond its title.
    config_schema: dict[str, Any] | None = None
    # Structured help behind the card's ⓘ: {what, read, computed, docs_url}.
    # Passed through verbatim from the manifest.
    help: dict[str, Any] | None = None
    # The module views this card can render, and the config keys each exposes:
    # [{id, title, description, exposes: [...]}]. Empty = one implicit view.
    views: list[dict[str, Any]] = Field(default_factory=list)
    # The figures a multi-KPI card shows, so a placement can pick a subset:
    # [{id, title, info, default}]. Empty = the card is not KPI-structured.
    kpis: list[dict[str, Any]] = Field(default_factory=list)
    # Drill target for "open in module" and in-card clicks:
    # {module_id, params, label, enabled}. ``None`` ⇒ the platform still offers
    # the declaring module with no params.
    drill: dict[str, Any] | None = None
    # Whether this widget ships its own settings component. The URL is
    # conventional (`assets/widget-<id>-settings.js`), so the client only needs
    # to know whether to fetch it.
    has_settings_entry: bool = False
    # Log data model(s) this card applies to. The Dashboards palette only shows
    # a card whose models include the board's model (case-centric vs OCEL).
    log_models: list[LogModel] = Field(default_factory=lambda: ["case_centric"])


@router.get("/cards", response_model=list[DashboardCard])
async def list_cards(session: SessionDep, user: CurrentUserDep) -> list[DashboardCard]:
    """Catalog of every card exposed by the modules this user owns.

    Powers the Dashboards palette. Ordering is stable (module, then declared
    widget order) so the palette doesn't reshuffle between loads.
    """
    try:
        loader = get_module_loader()
    except HTTPException:
        return []
    manifests = loader.manifests()
    if not manifests:
        return []

    owned = await user_module_ids(session, user.id)
    cards: list[DashboardCard] = []
    for m in manifests:
        if m.id not in owned:
            continue
        for w in m.frontend.widgets:
            cards.append(
                DashboardCard(
                    module_id=m.id,
                    module_name=m.name,
                    widget_id=w.id,
                    title=w.title or w.id.replace("-", " ").replace("_", " ").title(),
                    description=w.description,
                    icon=w.icon,
                    default_w=w.default_w,
                    default_h=w.default_h,
                    resizable=w.resizable,
                    min_w=w.min_w,
                    min_h=w.min_h,
                    min_px_w=w.min_px_w,
                    min_px_h=w.min_px_h,
                    config_schema=w.config_schema,
                    help=w.help.model_dump(exclude_none=True) if w.help else None,
                    views=[v.model_dump() for v in w.views],
                    kpis=[k.model_dump(exclude_none=True) for k in w.kpis],
                    drill=w.drill.model_dump(exclude_none=True) if w.drill else None,
                    has_settings_entry=w.settings_entry is not None,
                    log_models=w.log_models,
                )
            )
    return cards


@router.get("/{module_id}/manifest")
async def get_manifest(module_id: str, session: SessionDep, user: CurrentUserDep) -> dict[str, Any]:
    await _assert_owns_module(session, user.id, module_id)
    try:
        loader = get_module_loader()
    except HTTPException as exc:
        raise exc
    loaded = loader.loaded.get(module_id)
    if loaded is None:
        raise HTTPException(
            status_code=404,
            detail=f"Module {module_id!r} is not loaded.",
        )
    return loaded.manifest.model_dump(by_alias=True)


class ModuleGuide(BaseModel):
    module_id: str
    # The module's `HOW_TO_USE.md`, verbatim. The web app renders it in the
    # topbar's "How to use" panel; the manual builds a chapter from the same file.
    markdown: str


@router.get("/{module_id}/guide", response_model=ModuleGuide)
async def get_guide(module_id: str, session: SessionDep, user: CurrentUserDep) -> ModuleGuide:
    """The module's how-to-use guide, read from disk on every request so an edit
    shows up without a reload. 404 when the module isn't installed for this user
    (same rule as ``/manifest``) or ships no guide."""
    await _assert_owns_module(session, user.id, module_id)
    loader = get_module_loader()
    folder = _module_folder(loader, module_id)
    if (sub := _submodule(loader, module_id)) is not None:
        markdown = sub.guide  # its folder holds the parent's guide
    else:
        markdown = read_guide(folder) if folder is not None else None
    if markdown is None:
        raise HTTPException(
            status_code=404, detail=f"Module {module_id!r} has no how-to-use guide."
        )
    return ModuleGuide(module_id=module_id, markdown=markdown)


@router.get("/{module_id}/config-schema")
async def get_config_schema(
    module_id: str, session: SessionDep, user: CurrentUserDep
) -> dict[str, Any]:
    await _assert_owns_module(session, user.id, module_id)
    try:
        loader = get_module_loader()
    except HTTPException as exc:
        raise exc
    loaded = loader.loaded.get(module_id)
    if loaded is None:
        raise HTTPException(
            status_code=404,
            detail=f"Module {module_id!r} is not loaded.",
        )
    return loaded.manifest.config_schema or {}


@router.get("/{module_id}/config", response_model=ModuleConfigPayload)
async def get_config(
    module_id: str, session: SessionDep, user: CurrentUserDep
) -> ModuleConfigPayload:
    await _assert_owns_module(session, user.id, module_id)
    loaded = get_module_loader().loaded.get(module_id)
    default_enabled = loaded.manifest.default_enabled if loaded else True
    row = await session.get(ModuleConfig, (user.id, module_id))
    # Always return the user's real enabled state (falling back to the
    # manifest's default_enabled only when there's no saved row) - a locked card
    # no longer forces default_enabled the way the old whole-module lock did.
    base_cfg = dict(row.config_json) if (row is not None and row.config_json) else {}
    enabled = row.enabled if row is not None else default_enabled
    if loaded is None:
        return ModuleConfigPayload(
            config=config_secrets.masked(None, base_cfg),
            enabled=enabled,
            secrets_set=config_secrets.secrets_set(None, base_cfg),
        )
    base_cfg = await get_module_loader().inherited_config(session, module_id, user.id) | base_cfg
    # Per-user config with each admin-locked card's shared value overlaid, plus
    # the per-card lock map the detail page uses to disable cards independently.
    cfg, controlled = await resolve_card_overlays(session, loaded.manifest, base_cfg, user.id)
    return ModuleConfigPayload(
        config=config_secrets.masked(loaded.manifest, cfg),
        enabled=enabled,
        controlled_by_admin=bool(controlled) and all(controlled.values()),
        controlled_cards=controlled,
        secrets_set=config_secrets.secrets_set(loaded.manifest, cfg),
    )


@router.put("/{module_id}/config", response_model=ModuleConfigPayload)
async def put_config(
    module_id: str,
    payload: ModuleConfigPayload,
    session: SessionDep,
    user: CurrentUserDep,
) -> ModuleConfigPayload:
    await _assert_owns_module(session, user.id, module_id)
    loaded = get_module_loader().loaded.get(module_id)
    row = await session.get(ModuleConfig, (user.id, module_id))
    existing = dict(row.config_json) if (row is not None and row.config_json) else {}

    # No blanket 403: a user may still edit unlocked cards. Each admin-locked
    # card is read-only, so keep the user's stored slice for it and ignore the
    # incoming change (the shared admin value wins at runtime via _make_context)
    # - locking a card never destroys the user's saved value for it.
    result = dict(payload.config or {})
    controlled: dict[str, bool] = {}
    if loaded is not None:
        cards = derive_cards(loaded.manifest)
        for card in cards:
            _, locked = await resolve(
                session, SCOPE_CARD, card_key(module_id, card.card_id), user.id
            )
            controlled[card.card_id] = bool(locked)
            if not locked:
                continue
            for k in card_owned_keys(card, cards, {**existing, **result}):
                if k in existing:
                    result[k] = existing[k]
                else:
                    result.pop(k, None)
    # The loader-runtime sentinel is never persisted, even if a client echoes it.
    result.pop(MODEL_LOCK_SENTINEL, None)
    # Clients send the whole form. A value the submodule inherits is not stored, so it keeps
    # following the parent; one it already has of its own stays.
    inherited = await get_module_loader().inherited_config(session, module_id, user.id)
    result = {
        k: v
        for k, v in result.items()
        if k not in inherited or v != inherited[k] or (k in existing and existing[k] == v)
    }
    if loaded is not None:
        # Only what this request changes: a stale stored value must not block a save.
        _reject_invalid(loaded.manifest, {k: v for k, v in result.items() if existing.get(k) != v})
    result = config_secrets.for_storage(loaded.manifest if loaded else None, result, existing)

    if row is None:
        row = ModuleConfig(
            user_id=user.id,
            module_id=module_id,
            config_json=result,
            enabled=payload.enabled,
        )
        session.add(row)
    else:
        row.config_json = result
        row.enabled = payload.enabled
    await session.commit()

    if loaded is None:
        return ModuleConfigPayload(
            config=config_secrets.masked(None, result),
            enabled=payload.enabled,
            secrets_set=config_secrets.secrets_set(None, result),
        )
    # Dataset keys here are the defaults of every log of this user that sets none:
    # those logs' cached results were computed with the old value.
    changed = {k for k in existing.keys() | result.keys() if existing.get(k) != result.get(k)}
    await invalidate_inheriting_logs(session, loaded.manifest, user.id, changed)
    cfg, controlled = await resolve_card_overlays(
        session, loaded.manifest, inherited | result, user.id
    )
    return ModuleConfigPayload(
        config=config_secrets.masked(loaded.manifest, cfg),
        enabled=payload.enabled,
        controlled_by_admin=bool(controlled) and all(controlled.values()),
        controlled_cards=controlled,
        secrets_set=config_secrets.secrets_set(loaded.manifest, cfg),
    )


def _reject_invalid(manifest: Any, values: dict[str, Any]) -> None:
    """422 when *values* break the module's ``config_schema`` (type, range, enum)."""
    errors = validate_config(manifest, values)
    if errors:
        raise HTTPException(status_code=422, detail="Invalid settings: " + "; ".join(errors))


class DatasetConfigPayload(BaseModel):
    """A log's dataset-scoped module settings (``ui.scope: dataset`` keys).

    On PUT only ``overrides`` is read, and only its keys change: a value is stored
    on the log, ``null`` resets the key to the owner's default. Clients send just what
    the user changed, so a stale copy never reverts settings saved elsewhere.
    """

    # What the module computes with for this log (defaults + overrides, with any
    # admin-locked value on top). Keys with neither fall back to the schema default.
    config: dict[str, Any] = {}
    # The log owner's per-user values - what applies without an override.
    defaults: dict[str, Any] = {}
    # The values stored on the log itself.
    overrides: dict[str, Any] = {}
    # Only the log owner may change a log's settings.
    editable: bool = False
    # The module's settings card is admin-locked for this user.
    locked: bool = False


async def _dataset_config_payload(
    session: AsyncSession, module_id: str, log: EventLog, user_id: str
) -> DatasetConfigPayload:
    loaded = get_module_loader().loaded.get(module_id)
    if loaded is None:
        raise HTTPException(status_code=404, detail=f"Module {module_id!r} is not loaded.")
    keys = dataset_keys(loaded.manifest)
    defaults, overrides = await dataset_parts(session, loaded.manifest, log)
    cfg, controlled = await resolve_card_overlays(
        session, loaded.manifest, {**defaults, **overrides}, user_id
    )
    return DatasetConfigPayload(
        config={k: v for k, v in cfg.items() if k in keys},
        defaults=defaults,
        overrides=overrides,
        editable=log.user_id == user_id,
        locked=bool(controlled.get("config")),
    )


@router.get("/{module_id}/datasets/{log_id}/config", response_model=DatasetConfigPayload)
async def get_dataset_config(
    module_id: str, log_id: str, session: SessionDep, user: CurrentUserDep
) -> DatasetConfigPayload:
    # Readable by anyone who can read this module's results on the log (a shared
    # board's viewer sees the values the owner's results were computed with).
    if not await user_can_access_log_module(session, log_id, user.id, module_id):
        raise HTTPException(status_code=404, detail="Event log not found.")
    log = await session.get(EventLog, log_id)
    assert log is not None  # user_can_access_log_module checked it
    await ensure_log_usable(session, log)
    return await _dataset_config_payload(session, module_id, log, user.id)


@router.put("/{module_id}/datasets/{log_id}/config", response_model=DatasetConfigPayload)
async def put_dataset_config(
    module_id: str,
    log_id: str,
    payload: DatasetConfigPayload,
    session: SessionDep,
    user: CurrentUserDep,
) -> DatasetConfigPayload:
    log = await get_owned_event_log(session, log_id, user.id)
    await _assert_owns_module(session, user.id, module_id)
    loaded = get_module_loader().loaded.get(module_id)
    if loaded is None:
        raise HTTPException(status_code=404, detail=f"Module {module_id!r} is not loaded.")
    keys = dataset_keys(loaded.manifest)
    # Locked until the commit: concurrent saves of different keys must both survive. The
    # row is created first, because one that does not exist cannot be locked.
    await session.execute(
        upsert_insert(session, LogModuleConfig)
        .values(log_id=log_id, module_id=module_id, config_json={})
        .on_conflict_do_nothing()
    )
    row = await session.get_one(LogModuleConfig, (log_id, module_id), with_for_update=True)
    before = dict(row.config_json or {})
    # An admin-locked settings card is read-only: keep what the log stores.
    _, locked = await resolve(session, SCOPE_CARD, card_key(module_id, "config"), user.id)
    if locked:
        after = before
    else:
        incoming = {k: v for k, v in payload.overrides.items() if k in keys}
        _reject_invalid(loaded.manifest, incoming)
        defaults, _ = await dataset_parts(session, loaded.manifest, log)
        after = {k: v for k, v in before.items() if k not in incoming}
        after.update(drop_inherited(loaded.manifest, incoming, defaults))

    if after != before:
        row.config_json = after
        await session.commit()
        # Results are not keyed by config: drop (and re-run) what the old values made.
        changed = {k for k in before.keys() | after.keys() if before.get(k) != after.get(k)}
        if changed & invalidating_keys(loaded.manifest):
            await invalidate_log(session, module_id, user.id, log_id)
    return await _dataset_config_payload(session, module_id, log, user.id)


class InstallJobResponse(BaseModel):
    job_id: str


_ALLOWED_UPLOAD_SUFFIXES = (".zip", ".tar", ".tar.gz", ".tgz")


def _has_allowed_upload_suffix(name: str) -> bool:
    lowered = name.lower()
    return any(lowered.endswith(s) for s in _ALLOWED_UPLOAD_SUFFIXES)


MODULE_UPLOAD_DISABLED_DETAIL = (
    "Module upload is turned off on this platform. Modules ship through a reviewed "
    "pull request into the MATE repository; to run an unpublished module, use lite "
    "mode locally (docs/DEV_LITE.md)."
)
MODULE_UPLOAD_UNCONTAINED_DETAIL = (
    "This is a development instance without the sandbox container: an uploaded module can "
    "reach your files and the network. Only upload code you trust."
)
_MAX_ARCHIVE_BYTES = 50 * 1024**2


class ModuleUploadStatus(BaseModel):
    enabled: bool
    detail: str | None = None


@router.get("/install/status", response_model=ModuleUploadStatus)
async def install_upload_status(user: CurrentUserDep) -> ModuleUploadStatus:
    """Whether this instance accepts module archive uploads (MODULE_UPLOAD_ENABLED and
    a sandbox to run them in), so the web app can explain the alternative instead of
    offering a dead form."""
    enabled = uploads_active()
    if enabled and sandbox_mode() == "process":
        return ModuleUploadStatus(enabled=True, detail=MODULE_UPLOAD_UNCONTAINED_DETAIL)
    return ModuleUploadStatus(
        enabled=enabled, detail=None if enabled else MODULE_UPLOAD_DISABLED_DETAIL
    )


@router.post("/install", response_model=InstallJobResponse, status_code=status.HTTP_202_ACCEPTED)
async def install_from_upload(
    user: CurrentUserDep, file: Annotated[UploadFile, File()]
) -> InstallJobResponse:
    """Accept a zip / tar.gz, persist it to a staging dir, and submit a job
    that unpacks and registers the module. Returns the job id so the dock can
    stream progress (`GET /api/v1/events` SSE filtered by `job.*`).

    The job scans the module, then installs it in the sandbox for this user only
    (`modules/install_jobs.py`, `modules/sandbox.py`).
    """
    if not uploads_active():
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN, detail=MODULE_UPLOAD_DISABLED_DETAIL
        )
    # Sandboxed accounts (SANDBOXED_ROLES, e.g. `reviewer`) may use the installed
    # modules but not add code of their own.
    ensure_not_sandboxed(user, "Module upload")
    filename = file.filename or "upload"
    if not _has_allowed_upload_suffix(filename):
        raise HTTPException(
            status_code=400,
            detail=f"Unsupported archive format. Accepted: {', '.join(_ALLOWED_UPLOAD_SUFFIXES)}.",
        )
    # Counted again, unpacked, once it is installed.
    async with admission.admit(user.id, size=file.size):
        return await _submit_install(user.id, file, filename)


async def _submit_install(user_id: str, file: UploadFile, filename: str) -> InstallJobResponse:
    settings = get_settings()
    staging_dir = settings.data_dir / "module-uploads"
    staging_dir.mkdir(parents=True, exist_ok=True)
    # `Path.suffix` of `x.tar.gz` is `.gz`, which the unpacker does not know.
    suffix = next(s for s in _ALLOWED_UPLOAD_SUFFIXES if filename.lower().endswith(s))
    fd, raw_path = tempfile.mkstemp(prefix="upload-", suffix=suffix, dir=staging_dir)
    archive_path = Path(raw_path)
    # Stream the upload to disk so we don't hold huge payloads in memory.
    try:
        with open(fd, "wb") as out:
            while chunk := await file.read(1024 * 1024):
                out.write(chunk)
                if out.tell() > _MAX_ARCHIVE_BYTES:
                    raise HTTPException(
                        status_code=413,
                        detail=f"The archive is larger than {_MAX_ARCHIVE_BYTES // 1024**2} MB.",
                    )
    except Exception:
        archive_path.unlink(missing_ok=True)
        raise
    runtime = get_job_runtime()
    job_id = await runtime.submit(
        type_=JOB_TYPE_UPLOAD,
        user_id=user_id,
        title=f"Install module - {filename}",
        subtitle="Checking and installing",
        payload={"archive_path": str(archive_path), "original_name": filename},
    )
    return InstallJobResponse(job_id=job_id)


@router.get("/{module_id}/review", response_model=ReviewPayload | None)
async def get_module_review(
    module_id: str, session: SessionDep, user: CurrentUserDep
) -> ReviewPayload | None:
    """Scan report and approval state of an uploaded module; ``null`` for a module that
    ships with the platform."""
    await _assert_owns_module(session, user.id, module_id)
    row = await session.get(ModuleReview, module_id)
    return review_payload(row, user.id) if row is not None else None


@router.post("/{module_id}/feedback", status_code=status.HTTP_204_NO_CONTENT)
async def send_feedback(
    module_id: str, body: FeedbackBody, session: SessionDep, user: CurrentUserDep
) -> None:
    """Send a message about a module to its uploader and the admins."""
    await _assert_owns_module(session, user.id, module_id)
    await feedback.store(session, module_id, user.id, body)
    await session.commit()


@router.get("/{module_id}/feedback", response_model=list[AuthorFeedback])
async def read_feedback(
    module_id: str, session: SessionDep, user: CurrentUserDep
) -> list[AuthorFeedback]:
    """What others wrote, for the person who uploaded the module. Without names."""
    review = await session.get(ModuleReview, module_id)
    if review is None or review.uploader_id != user.id:
        raise HTTPException(status_code=404, detail=f"Module {module_id!r} is not yours.")
    return await feedback.for_author(session, module_id)


class ReviewRequestBody(BaseModel):
    note: str | None = Field(default=None, max_length=2000)


@router.post("/{module_id}/review/request", response_model=ReviewPayload)
async def request_module_review(
    module_id: str, body: ReviewRequestBody, session: SessionDep, user: CurrentUserDep
) -> ReviewPayload:
    """Ask the admins to release the uploaded module for every account."""
    await _assert_owns_module(session, user.id, module_id)
    row = await require_review(session, module_id)
    if row.uploader_id != user.id:
        raise HTTPException(403, "Only the person who uploaded the module can ask for its release.")
    if row.status == "approved":
        raise HTTPException(409, "This version is already approved.")
    row.status = "requested"
    row.request_note = body.note
    await session.commit()
    return review_payload(row, user.id)


class ModuleLayoutPayload(BaseModel):
    layout: dict[str, Any] = Field(default_factory=dict)


class ModuleFileLayoutPayload(BaseModel):
    layout: dict[str, Any] | None = None


def read_module_file_layout(folder: Path | None) -> dict[str, Any] | None:
    """The module's declarative ``layout.json`` (validated), read fresh, or None."""
    if folder is None:
        return None
    try:
        layout = FileModuleLayout.load(folder)
    except (ValueError, OSError) as exc:
        raise HTTPException(status_code=422, detail=f"Invalid layout.json: {exc}") from exc
    return layout.model_dump(mode="json", exclude_none=True) if layout is not None else None


@router.get("/{module_id}/layout", response_model=ModuleFileLayoutPayload)
async def get_module_layout(
    module_id: str,
    session: SessionDep,
    user: CurrentUserDep,
    log_id: Annotated[str | None, Query(min_length=1)] = None,
) -> ModuleFileLayoutPayload:
    """Without ``log_id``: the module's declarative page layout
    (``modules/<id>/layout.json``, read fresh each call), ``null`` when it ships
    none. With ``log_id``: the saved layout JSON for this `(user, log, module)`
    triple, or an empty object if none saved (§7.7).
    """
    await _assert_owns_module(session, user.id, module_id)
    if log_id is None:
        return ModuleFileLayoutPayload(
            layout=read_module_file_layout(_module_folder(get_module_loader(), module_id))
        )
    await get_owned_event_log(session, log_id, user.id)
    row = await session.get(ModuleLayout, (user.id, log_id, module_id))
    return ModuleFileLayoutPayload(layout=row.layout_json if row else {})


@router.put("/{module_id}/layout", response_model=ModuleLayoutPayload)
async def put_module_layout(
    module_id: str,
    session: SessionDep,
    user: CurrentUserDep,
    payload: ModuleLayoutPayload,
    log_id: Annotated[str, Query(..., min_length=1)],
) -> ModuleLayoutPayload:
    await _assert_owns_module(session, user.id, module_id)
    await get_owned_event_log(session, log_id, user.id)
    row = await session.get(ModuleLayout, (user.id, log_id, module_id))
    if row is None:
        row = ModuleLayout(
            user_id=user.id, log_id=log_id, module_id=module_id, layout_json=payload.layout
        )
        session.add(row)
    else:
        row.layout_json = payload.layout
    await session.commit()
    return payload


@router.get("/readme")
async def get_modules_readme(user: CurrentUserDep) -> FileResponse:
    """Serve the live ``modules/README.md`` (the module-authoring contract).

    Read straight from disk on every request - the download always mirrors the
    checked-in guide, no bundled snapshot. ``filename`` makes it an attachment.
    """
    loader = get_module_loader()
    readme = (loader.modules_dir / "README.md").resolve()
    if not readme.is_file():
        raise HTTPException(status_code=404, detail="README not found.")
    return FileResponse(
        readme,
        media_type="text/markdown",
        filename="README.md",
        headers={"Cache-Control": "no-store"},
    )


@router.get("/{module_id}/assets/{asset_path:path}")
async def get_module_asset(
    module_id: str, asset_path: str, request: Request, user: CurrentUserDep
) -> Response:
    """Serve a file from the loaded module's `.dist/` (§5.4).

    The frontend dynamic loader fetches `panel.js` / `widget-*.js` from this
    route, runs them through a CJS shim that resolves `require(...)` against
    `window.__FF_RUNTIME__`. Layout matches what
    `apps/web/scripts/bundle-modules.mjs` writes at build time / dev watch.

    Resolved from the *loaded* module's folder rather than a fixed root so it
    serves defaults (repo `modules/`) and uploads (`uploaded_modules/`) alike.

    Bundles are multi-MB, so answer conditional requests: `private, no-cache`
    lets the browser store the body but forces an ETag revalidation per use -
    a dev watch-rebuild or prod upgrade (new mtime/size) is picked up on the
    next load, while an unchanged bundle costs a ~200B 304 instead of the file.
    """
    loader = get_module_loader()
    await loader.require_usable(module_id, user.id)
    loaded = loader.loaded.get(module_id)
    if loaded is None:
        raise HTTPException(status_code=404, detail="Module not found.")
    dist_root = (loaded.discovered.folder / ".dist").resolve()
    # Reject path traversal - resolve() collapses `..` so the prefix check is
    # what actually enforces containment.
    candidate = (dist_root / asset_path).resolve()
    try:
        candidate.relative_to(dist_root)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail="Invalid asset path.") from exc
    if not candidate.is_file():
        raise HTTPException(status_code=404, detail="Asset not found.")
    # Same mtime-size ETag formula as Starlette's FileResponse (which sets the
    # header but never answers 304 itself).
    stat = candidate.stat()
    etag_base = f"{stat.st_mtime}-{stat.st_size}".encode()
    etag = f'"{hashlib.md5(etag_base, usedforsecurity=False).hexdigest()}"'
    hashed = re.fullmatch(r"panel-[A-Z0-9]{8}\.js", asset_path)
    caching = "max-age=31536000, immutable" if hashed else "no-cache"
    cache_headers = {"Cache-Control": f"private, {caching}", "ETag": etag}
    if_none_match = request.headers.get("if-none-match")
    if if_none_match is not None:
        tags = {t.strip().removeprefix("W/") for t in if_none_match.split(",")}
        if "*" in tags or etag in tags:
            return Response(status_code=304, headers=cache_headers)
    # Force application/javascript so the browser executes the file as JS
    # even if the on-disk extension is unusual.
    media_type = "application/javascript" if candidate.suffix == ".js" else None
    return FileResponse(candidate, media_type=media_type, headers=cache_headers)


class RestoreDefaultsResponse(BaseModel):
    restored: list[str]


@router.post("/restore-defaults", response_model=RestoreDefaultsResponse)
async def restore_defaults(session: SessionDep, user: CurrentUserDep) -> RestoreDefaultsResponse:
    """Re-add any default modules the user has removed (idempotent).

    Only ever *adds* the shared defaults - never touches custom uploads.
    Publishes ``module.installed`` per re-added id so other tabs refresh their
    listing.
    """
    loader = get_module_loader()
    # `default_module_ids` is computed from discovery (before install/import), so
    # a default that failed to install or import is in that set but absent from
    # `loaded`. Restrict to actually-loaded modules - otherwise we'd write an
    # install row and report "restored" for a module that never appears in the
    # listing (which only shows loaded manifests). Admin-declared defaults are
    # restored too.
    admin_ids = await get_admin_default_ids(session)
    withheld = await get_excluded_default_ids(session)
    default_ids = {
        mid for mid in (loader.default_module_ids | admin_ids) if mid in loader.loaded
    } - withheld
    owned = await user_module_ids(session, user.id)
    missing = sorted(default_ids - owned)
    if missing:
        await seed_default_modules(session, user.id, missing)
        await session.commit()
        for module_id in missing:
            await loader.bus.publish(
                "module.installed",
                {"id": module_id, "source": "default", "user_id": user.id},
            )
    return RestoreDefaultsResponse(restored=missing)


@router.delete("/{module_id}", status_code=status.HTTP_204_NO_CONTENT)
async def uninstall(module_id: str, session: SessionDep, user: CurrentUserDep) -> None:
    # Per-user uninstall: drop this user's ownership record. The shared
    # on-disk artifact and in-process load are only torn down once the last
    # owner removes it - other users keep using it untouched. Bundled and
    # admin-declared defaults are protected from teardown (their shared code
    # must survive for everyone else).
    await _assert_owns_module(session, user.id, module_id)
    loader = get_module_loader()
    protected = loader.default_module_ids | await get_admin_default_ids(session)
    await uninstall_for_user(session, loader, user.id, module_id, protected_ids=protected)
