"""Module loader - discovery → install → import → mount (§5.3).

Mounts each loaded module's:

  - ``@route.*`` handlers under ``/api/v1/modules/{id}/...`` (FastAPI handles
    sync→threadpool - §5.5).
  - ``@on_event`` handlers as bus subscribers (with SDK auto-wrap).
  - ``@job`` handlers on the platform `JobRuntime` and, when stacked under a
    route, replaces the route body with an enqueue-and-return-job-id stub.
  - Capabilities (``manifest.provides``) on the registry.

Modules with ``isolation: subprocess`` or a ``runtime:`` block get a stub that
proxies to their worker (``subprocess_host.py``); uploads always do, in the
sandbox (``sandbox.py``). ``hot_reload.py`` calls ``load_one`` / ``unload_one``.
"""

from __future__ import annotations

import asyncio
import base64
import binascii
import contextlib
import hashlib
import importlib.util
import inspect
import json
import shutil
import sys
import tempfile
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field, replace
from functools import cached_property
from pathlib import Path
from typing import Annotated, Any, NoReturn, cast, get_type_hints

import structlog
from fastapi import APIRouter, FastAPI, Header, HTTPException, Request
from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.datastructures import UploadFile
from starlette.routing import BaseRoute, compile_path

from mate.api.auth import ADMIN_ROLE, CurrentUser, CurrentUserDep
from mate.api.config import get_settings
from mate.api.db.engine import get_sessionmaker
from mate.api.db.models import EventLog, ModuleConfig
from mate.api.events import EventBus
from mate.api.hub.gate import ensure_external_ai_allowed, ensure_log_usable
from mate.api.jobs.runtime import JobHandle, JobRuntime
from mate.api.jobs.slots import ComputeTicket
from mate.api.modules import config_secrets
from mate.api.modules.availability import Availability
from mate.api.modules.availability import evaluate as evaluate_availability
from mate.api.modules.cache import DataVersion, ResultCache, filter_variant, module_software
from mate.api.modules.content_hash import module_content_hash
from mate.api.modules.dataset_config import (
    apply_dataset_config,
    dataset_keys,
    recorded_settings,
)
from mate.api.modules.discovery import DiscoveredModule, discover, keep_only, topo_sort
from mate.api.modules.event_filters import FILTER_OPS
from mate.api.modules.event_log_access import EventLogAccess, LogDataMissingError
from mate.api.modules.finder import get_finder, module_namespace, reset_finder
from mate.api.modules.guides import warn_on_guide_problems
from mate.api.modules.installer import ModuleInstallError, venv_site_packages
from mate.api.modules.installs import user_module_ids, user_owns_module
from mate.api.modules.job_logs import get_job_log_buffer
from mate.api.modules.job_worker import JobWorker
from mate.api.modules.object_centric_log_access import ObjectCentricLogAccess
from mate.api.modules.reads import PATIENCE_S, Gone, ReadFlights, busy_error, read_key
from mate.api.modules.registry import CapabilityRegistry
from mate.api.modules.runtimes import runtime_for
from mate.api.modules.sandbox import (
    DEPS_DIR,
    SandboxBridge,
    install_dependencies,
    is_sandboxed,
    remove_leftovers,
    sandbox_manifest,
    uploads_active,
)
from mate.api.modules.subprocess_host import SubprocessBridge
from mate.api.sharing import user_can_access_log_module, user_can_read_log_module
from mate.api.storage import admission
from mate.api.storage.free_space import ensure_free_space
from mate.api.tasks import spawn
from mate.sdk.context import ModuleContext
from mate.sdk.decorators import (
    JobSpec,
    RouteSpec,
    get_event_sub,
    get_job_spec,
    get_route_spec,
)
from mate.sdk.manifest import Manifest
from mate.sdk.module import Module, SubModule
from mate.sdk.versioning import sdk_problem

log = structlog.get_logger(__name__)

_MAX_ID_LENGTH = 64  # of the `module_id` columns; Postgres refuses more

# `(module_id, declared_topic, event_topic, user_id, event_payload)` - the hook the
# processing coordinator installs to decide whether a job-backed `@on_event`
# subscription really submits its job for this event (lazy module processing).
# `declared_topic` is the pattern the module subscribed with (possibly a
# wildcard), `event_topic` the concrete topic that fired. Without a dispatcher the
# loader submits for every event, as it always did.
PrecomputeDispatcher = Callable[[str, str, str, str, dict[str, Any]], Awaitable[None]]


def _event_job_type(module_id: str, topic: str) -> str:
    """The `JobRuntime` type a module's job-backed `@on_event(topic)` runs under."""
    return f"module.{module_id}.event.{topic.replace('.', '_')}"


def _topic_matches(pattern: str, topic: str) -> bool:
    """Whether a subscription `pattern` matches a concrete `topic`.

    Mirrors the bus fan-out logic (`events.bus._topic_matches`, kept private
    there) so a module that subscribes via a wildcard (`log.*`) is still counted
    as a subscriber of `log.imported`. Kept in sync deliberately - both decide
    the same thing for the same patterns.
    """
    if pattern in ("*", "**"):
        return True
    p_segs = pattern.split(".")
    t_segs = topic.split(".")
    for idx, seg in enumerate(p_segs):
        if seg == "**":
            return True
        if idx >= len(t_segs):
            return False
        if seg == "*":
            continue
        if seg != t_segs[idx]:
            return False
    return len(t_segs) >= len(p_segs)


def _match_path_template(template: str, path: str) -> dict[str, Any] | None:
    """Path params when a route template (`/data/{name}`, `{n:int}`) matches a
    concrete `path`, else None. Uses Starlette's own compiler, so a module output's
    `route` resolves server-side exactly as the mounted HTTP route would."""
    if "{" not in template:
        return None
    regex, _fmt, convertors = compile_path(template)
    m = regex.match(path)
    if m is None:
        return None
    return {k: convertors[k].convert(v) for k, v in m.groupdict().items()}


async def _dev_fingerprint(folder: Path) -> str | None:
    if get_settings().env != "dev":
        return None
    return (await asyncio.to_thread(module_content_hash, folder))[:12]


@dataclass
class LoadedModule:
    discovered: DiscoveredModule
    instance: Module
    sub_router: APIRouter
    handlers: dict[str, Callable[..., Awaitable[Any]]] = field(default_factory=dict)
    capabilities: list[str] = field(default_factory=list)
    # env=dev only: short hash of the module folder, salted into the run version
    # so a code edit marks earlier results stale (processing._version).
    dev_fingerprint: str | None = None
    # Set for a module another one brought along (`Module.submodules`); it lives
    # in the parent's folder and shares the parent's result cache.
    submodule: SubModule | None = None
    parent_id: str | None = None

    @property
    def id(self) -> str:
        return self.discovered.id

    @property
    def manifest(self) -> Manifest:
        return self.discovered.manifest

    @cached_property
    def software(self) -> dict[str, str]:
        """The versions the module's results are computed with."""
        python = self.manifest.dependencies.python
        folder = self.discovered.folder
        if is_sandboxed(folder):  # the platform's own packages, with the upload's on top
            return module_software(folder / DEPS_DIR, python.packages, own_process=False)
        return module_software(
            venv_site_packages(folder),
            python.packages,
            own_process=python.isolation == "subprocess" or self.manifest.runtime.kind == "jvm",
        )


# ---------------------------------------------------------------------------
# SDK protocol implementations bound to the platform runtime.
# ---------------------------------------------------------------------------


class _SdkBusAdapter:
    """Bridge `mate.sdk.context.EventBusProtocol` over our EventBus.

    Every emitted payload is stamped with the owning user's id (and the active
    log id) so the event stays inside that user's tenant: the `/events` SSE
    fan-out filters by `user_id`, and the loader's `@on_event` dispatch only
    delivers to handlers whose owning user matches. Without this stamp a module
    that emits an event would broadcast it to *every* connected user - a
    cross-tenant leak of whatever the payload carries.
    """

    def __init__(self, bus: EventBus, user_id: str, log_id: str = "") -> None:
        self._bus = bus
        self._user_id = user_id
        self._log_id = log_id

    async def emit(self, topic: str, payload: Any) -> None:
        if hasattr(payload, "model_dump"):
            payload = payload.model_dump()
        elif not isinstance(payload, dict):
            payload = {"value": payload}
        else:
            payload = dict(payload)
        # `user_id` is a reserved routing key - force it to the emitting user so
        # a module can't (by bug or by design) address another tenant. `log_id`
        # is a hint, so only fill it when the module didn't set one itself.
        payload["user_id"] = self._user_id
        if self._log_id:
            payload.setdefault("log_id", self._log_id)
        await self._bus.publish(topic, payload)

    async def subscribe(self, *patterns: str):
        # Module-author-facing subscribe is a syntactic helper around our
        # context-managed bus - return an async iterator. The lifetime of the
        # subscription matches the iterator's lifetime.
        async def _iter():
            async with self._bus.subscribe(patterns or ("*",)) as stream:
                async for env in stream:
                    yield env

        return _iter()


class _NoopProgress:
    async def update(
        self,
        current: float,
        message: str | None = None,
        *,
        total: float | None = None,
        stage: str | None = None,
    ) -> None:
        return None


class _NoopCancellation:
    """Default `CancellationProtocol`: never cancelled.

    Reused for contexts built outside a cancellable job (plain routes, event
    handlers without a job) so module code can always call ctx.is_cancelled() /
    ctx.check_cancelled() safely.
    """

    def is_cancelled(self) -> bool:
        return False

    async def check_cancelled(self) -> None:
        return None


_NOOP_CANCELLATION = _NoopCancellation()


class _JobCancellation:
    """Bridges the SDK `CancellationProtocol` onto a running job's `JobHandle`.

    `is_cancelled()` reads the cooperative token; `check_cancelled()` raises
    `JobCancelled` (a BaseException) via the handle, which the runtime turns into
    a clean `job.cancelled`. Given to in-process module job handlers so author
    code can poll cancel directly between progress ticks.
    """

    def __init__(self, handle: JobHandle) -> None:
        self._handle = handle

    def is_cancelled(self) -> bool:
        return self._handle.cancelled

    async def check_cancelled(self) -> None:
        self._handle.raise_if_cancelled()


class _JobProgressAdapter:
    """Wraps the platform `JobHandle.progress()` for module authors."""

    def __init__(self, handle: JobHandle) -> None:
        self._handle = handle

    async def update(
        self,
        current: float,
        message: str | None = None,
        *,
        total: float | None = None,
        stage: str | None = None,
    ) -> None:
        # Belt-and-suspenders: raise on a pending cancel before the fraction math
        # or the underlying progress publish (which also polls). Lets a module
        # soft-cancel at its next progress tick even via this adapter.
        self._handle.raise_if_cancelled()
        # Two reporting styles are supported. With an explicit `total`, `current`
        # is an absolute count (`4200 / 10000`). Without a `total`, a *float*
        # `current` in [0, 1] is read as a fraction and mapped onto 0-100 so the
        # bar is determinate (and gets a real ETA, since the rate/eta math keys
        # off `total`). An int `current` with no total stays a running counter
        # ("{n} processed") - so `update(current=1)` is "1 processed", not "100%".
        if total is None and isinstance(current, float) and 0.0 <= current <= 1.0:
            await self._handle.progress(round(current * 100), 100, stage=stage, message=message)
            return
        await self._handle.progress(
            int(current), int(total) if total else None, stage=stage, message=message
        )


class _ModuleConfigAdapter:
    def __init__(self, value: dict[str, Any]) -> None:
        self._value = dict(value)

    @property
    def value(self) -> dict[str, Any]:
        return dict(self._value)

    def get(self, key: str, default: Any = None) -> Any:
        return self._value.get(key, default)


class _BusForwardingLogger:
    """Wraps a structlog `BoundLogger` so every log call also fans out to the
    event bus as `module.log.<level>` - the per-module logs tail in Settings
    (§7.6.2) subscribes to that topic and filters by payload.module_id.

    We keep the structlog output too so server-side log aggregators stay
    untouched.
    """

    def __init__(
        self, base, bus: EventBus, module_id: str, user_id: str, job_id: str | None = None
    ) -> None:
        self._base = base
        self._bus = bus
        self._module_id = module_id
        self._user_id = user_id
        # Set when this logger belongs to a job invocation (precompute / @job /
        # route-job); None for direct route handlers. Drives the per-job ring.
        self._job_id = job_id

    def bind(self, **kwargs: Any) -> _BusForwardingLogger:
        return _BusForwardingLogger(
            self._base.bind(**kwargs), self._bus, self._module_id, self._user_id, self._job_id
        )

    def _emit(self, level: str, event: str, **kwargs: Any) -> None:
        getattr(self._base, level)(event, **kwargs)
        # Mirror into the per-job ring (admin Jobs tab). Synchronous + lock-guarded,
        # so unlike the bus publish below it also captures lines logged from inside
        # `asyncio.to_thread` module compute (no running loop there). Best-effort.
        if self._job_id:
            with contextlib.suppress(Exception):
                get_job_log_buffer().append(self._job_id, level, event, kwargs)
        # Best-effort: never let a logging side-effect break the handler.
        # `user_id` scopes the line to the owning tenant - the Settings logs
        # tail subscribes to `module.log.*` over the per-user WS, so without it
        # one user would see another's log fields (which can embed their data).
        with contextlib.suppress(Exception):
            spawn(
                self._bus.publish(
                    f"module.log.{level}",
                    {
                        "module_id": self._module_id,
                        "user_id": self._user_id,
                        "job_id": self._job_id,
                        "event": event,
                        "fields": kwargs,
                    },
                )
            )

    def debug(self, event: str, **kw: Any) -> None:
        self._emit("debug", event, **kw)

    def info(self, event: str, **kw: Any) -> None:
        self._emit("info", event, **kw)

    def warning(self, event: str, **kw: Any) -> None:
        self._emit("warning", event, **kw)

    def error(self, event: str, **kw: Any) -> None:
        self._emit("error", event, **kw)

    def exception(self, event: str, **kw: Any) -> None:
        self._emit("error", event, exc_info=True, **kw)


class _UserScopedRegistry:
    """Per-invocation view of the process-global `CapabilityRegistry`.

    The underlying registry holds every module loaded into the process -
    shared across all tenants. This view filters it down to the modules the
    *owning user* has installed, so cross-module RPC (`ctx.registry.call`),
    capability probing (`has`) and listing (`installed_modules`) can never
    reach a module another tenant installed. Module code only ever talks to
    its own user's modules.
    """

    def __init__(self, registry: CapabilityRegistry, allowed_module_ids: frozenset[str]) -> None:
        self._registry = registry
        self._allowed = allowed_module_ids

    def has(self, capability_or_module_id: str) -> bool:
        if capability_or_module_id in self._allowed:
            return True
        owner = self._registry.owner_of(capability_or_module_id)
        return owner is not None and owner in self._allowed

    def installed_modules(self) -> list[str]:
        return sorted(m for m in self._registry.installed_modules() if m in self._allowed)

    def visible_capabilities(self) -> list[str]:
        return [
            c
            for c in self._registry.capability_names()
            if (owner := self._registry.owner_of(c)) is not None and owner in self._allowed
        ]

    async def call(self, capability: str, **kwargs: Any) -> Any:
        owner = self._registry.owner_of(capability)
        if owner is None or owner not in self._allowed:
            # Same message whether the capability is unknown or just not the
            # caller's - avoids leaking which modules other tenants installed.
            raise LookupError(
                f"Capability {capability!r} is not provided by any module you have installed."
            )
        return await self._registry.call(capability, **kwargs)


def _resolve_dynamic(value: Any, log_id: str, module_id: str, fallback: str) -> str:
    """Resolve a `@job(title=...)` value that may be a callable.

    Authors can pass either a plain string or `(ctx_stub, payload) -> str`
    for runtime-formatted titles like *"Discovery - model.bpmn vs Order-to-
    Cash 2024"*. We feed the callable a minimal stub instead of the real
    ModuleContext (which doesn't exist yet at submission time - the job
    hasn't run) and the in-flight payload.
    """
    if value is None or isinstance(value, str):
        return str(value) if isinstance(value, str) else fallback
    if not callable(value):
        return fallback
    ctx_stub = {"log_id": log_id, "module_id": module_id}
    payload = {"log_id": log_id, "module_id": module_id}
    try:
        out = value(ctx_stub, payload)
        return str(out) if out is not None else fallback
    except Exception:
        log.exception("modules.job.dynamic_title_failed", module_id=module_id)
        return fallback


# Header carrying a dashboard's ephemeral event filter. It's a base64-encoded
# JSON object `{"filter": [{field, op, value?}, ...]}` - base64 so the filter
# values survive an HTTP header without escaping headaches. When present it
# *replaces* the log's persistent committed Events-tab filter for this one
# request (dashboards scope their own dataset; see the dashboards plan).
_EVENT_FILTER_HEADER = "X-FF-Event-Filter"


def _decode_event_filter_header(raw: str | None) -> list[dict[str, Any]] | None:
    """Decode the `X-FF-Event-Filter` header into a list of filter entries.

    Structurally lenient: malformed JSON, the wrong shape, or entries with a
    non-string `field` / an unknown `op` yield ``None`` (or are dropped), so a
    stale or hand-tampered header degrades to "no override" rather than 500.
    Column-name validation is left to ``EventLogAccess``, which drops filters
    referencing since-removed columns when it bakes the predicate.
    """
    if not raw:
        return None
    try:
        decoded = base64.b64decode(raw, validate=True)
        payload = json.loads(decoded)
    except (binascii.Error, ValueError, UnicodeDecodeError):
        log.warning("modules.event_filter_header_undecodable")
        return None
    entries = payload.get("filter") if isinstance(payload, dict) else None
    if not isinstance(entries, list):
        return None
    cleaned: list[dict[str, Any]] = []
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        field_name = entry.get("field")
        op = entry.get("op")
        if not isinstance(field_name, str) or op not in FILTER_OPS:
            continue
        cleaned.append(entry)
    return cleaned or None


# Public alias for first-party callers (module-outputs routes) that decode the
# ephemeral filter header the same way module routes do.
decode_event_filter_header = _decode_event_filter_header


def _extra_handler_params(bound_method: Callable[..., Any]) -> list[inspect.Parameter]:
    """Return a handler's parameters after `ctx`.

    The first param of every module handler is `ctx: ModuleContext`, which the
    loader supplies; everything after is forwarded from FastAPI's query string.

    Modules typically use `from __future__ import annotations`, which turns
    every annotation into a string. We resolve them via `get_type_hints` so
    FastAPI sees real classes (notably `UploadFile`, which it auto-detects as
    a form/file param only when it's a real type - a string `'UploadFile'`
    annotation silently degrades to a query param and the file arrives None.
    """
    try:
        sig = inspect.signature(bound_method)
    except (TypeError, ValueError):
        return []
    params = list(sig.parameters.values())
    if not params:
        return []
    try:
        hints = get_type_hints(
            bound_method.__func__ if hasattr(bound_method, "__func__") else bound_method,
            include_extras=True,
        )
    except Exception:
        hints = {}
    # `bound_method` is a bound instance method, so `self` is already removed.
    # Skip the first param (`ctx`) - what remains are the user kwargs.
    resolved: list[inspect.Parameter] = []
    for p in params[1:]:
        if p.name in hints:
            resolved.append(p.replace(annotation=hints[p.name]))
        else:
            resolved.append(p)
    return resolved


def _build_endpoint_signature(extras: list[inspect.Parameter]) -> inspect.Signature:
    """Build a FastAPI-friendly signature: `log_id` + auth + any forwarded kwargs.

    ``__ff_user`` is the Keycloak-validated user, injected via
    ``CurrentUserDep`` so module routes inherit auth without each module having
    to wire it up. The endpoint pops it out of kwargs before forwarding.
    """
    log_id_param = inspect.Parameter(
        "log_id",
        kind=inspect.Parameter.KEYWORD_ONLY,
        default=None,
        annotation=str | None,
    )
    user_param = inspect.Parameter(
        "__ff_user",
        kind=inspect.Parameter.KEYWORD_ONLY,
        default=inspect.Parameter.empty,
        annotation=CurrentUserDep,
    )
    # Ephemeral per-request filter override (used by dashboards). Injected as a
    # raw header value the endpoint decodes; absent for normal panel calls.
    event_filter_param = inspect.Parameter(
        "__ff_event_filter",
        kind=inspect.Parameter.KEYWORD_ONLY,
        default=None,
        annotation=Annotated[str | None, Header(alias=_EVENT_FILTER_HEADER)],
    )
    forwarded: list[inspect.Parameter] = []
    for p in extras:
        default = p.default if p.default is not inspect.Parameter.empty else None
        annotation = p.annotation if p.annotation is not inspect.Parameter.empty else (Any)
        forwarded.append(
            inspect.Parameter(
                p.name,
                kind=inspect.Parameter.KEYWORD_ONLY,
                default=default,
                annotation=annotation,
            )
        )
    request_param = inspect.Parameter(
        "__ff_request", kind=inspect.Parameter.KEYWORD_ONLY, annotation=Request
    )
    return inspect.Signature(
        parameters=[request_param, log_id_param, user_param, event_filter_param, *forwarded]
    )


# ---------------------------------------------------------------------------
# Loader
# ---------------------------------------------------------------------------


def module_run_version(loaded: Any) -> str:
    """The version a ``log_module_runs`` row records for a loaded module: the
    manifest version, salted with the code fingerprint in env=dev so a code edit
    makes earlier results stale."""
    fp = getattr(loaded, "dev_fingerprint", None)
    return f"{loaded.manifest.version}+dev.{fp}" if fp else loaded.manifest.version


class ModuleLoader:
    def __init__(
        self,
        modules_dir: Path,
        *,
        bus: EventBus,
        runtime: JobRuntime,
        registry: CapabilityRegistry,
        uploaded_modules_dir: Path | None = None,
        api_app: FastAPI | None = None,
    ) -> None:
        self.modules_dir = modules_dir
        # User uploads live in their own persistent root so they never mix with
        # or clobber the repo defaults. Falls back to a sibling of modules_dir
        # when not supplied (kept optional for tests / older call sites).
        self.uploaded_modules_dir = (
            uploaded_modules_dir
            if uploaded_modules_dir is not None
            else modules_dir.parent / "uploaded_modules"
        )
        self.bus = bus
        self.runtime = runtime
        self.registry = registry
        self.api_app = api_app
        self.loaded: dict[str, LoadedModule] = {}
        # Memoised `(folder, site_packages, module_file)` per module for
        # `ctx.run_in_process` offload (avoids re-reading pyvenv.cfg every call);
        # cleared per id on (re)load below.
        self._offload_meta_cache: dict[str, tuple[str, str, str] | None] = {}
        # Ids discovered under ``modules_dir`` at boot - the shared "default"
        # set every user is seeded with. Uploads added later via ``load_one``
        # must never land here, so it is only ever populated in ``load_all``.
        self.default_module_ids: set[str] = set()
        # id -> (discovered, "Type: message") for modules whose last install or
        # import failed; cleared on a successful (re)load. Read by the dev router.
        self.load_errors: dict[str, tuple[DiscoveredModule, str]] = {}
        # Folder name -> reason, for manifests that do not validate: nothing else is known
        # of those modules.
        self.invalid_manifests: dict[str, str] = {}
        # The app's route objects of each mounted module, for `unload_one`.
        self._routes: dict[str, list[BaseRoute]] = {}
        self._sub_event_tasks: list[asyncio.Task] = []
        self.reads = ReadFlights()
        self._bridges: dict[str, SubprocessBridge] = {}
        # Let the job runtime reach a subprocess module's worker on cancel. Two
        # phases: soft (flag the worker so its next ctx RPC raises → cooperative
        # wind-down), then hard (kill+respawn) only after a grace window for a
        # worker that ignored the soft signal (e.g. a native job with no poll
        # point). The cooperative token alone can't reach the worker process.
        self.runtime.set_subprocess_soft_canceller(self._soft_cancel_subprocess_job)
        self.runtime.set_subprocess_hard_canceller(self._hard_cancel_subprocess_job)
        # topic (as declared in `@on_event`) → module_ids subscribing to it.
        # Populated by `_bind_event`; consumed by `event_subscriber_module_ids`
        # so the import handler can freeze the set of modules a log must wait on.
        self._event_subscribers: dict[str, set[str]] = {}
        # Subset of the above limited to *job-backed* subscriptions (`@on_event`
        # stacked with `@job`). Only these create a `Job` row when the topic
        # fires, so only these may enter the precompute closure / readiness gate -
        # a fire-and-forget `@on_event` with no `@job` would otherwise strand a
        # log in `processing` forever (no job ever reaches a terminal status).
        self._precompute_subscribers: dict[str, set[str]] = {}
        # `@job` options per `(module_id, declared topic)` of those subscriptions,
        # so a job can be submitted outside the bus runner (`submit_precompute`).
        self._precompute_job_specs: dict[tuple[str, str], JobSpec] = {}
        # Installed by the processing coordinator at boot. When set, the bus
        # runners hand every job-backed event to it instead of submitting directly.
        self.precompute_dispatcher: PrecomputeDispatcher | None = None
        # Per-module-id locks serialising concurrent install/reload of one id
        # (see `id_lock`). Created lazily; never pruned (bounded by id count).
        self._id_locks: dict[str, asyncio.Lock] = {}
        self._id_locks_guard = asyncio.Lock()

    async def load_all(self) -> list[LoadedModule]:
        # Uploads load only while upload is on and there is a sandbox to run them in.
        # Their folders and install rows stay otherwise; they just don't load.
        roots = [self.modules_dir]
        if uploads_active():
            remove_leftovers()
            roots.append(self.uploaded_modules_dir)
        elif self.uploaded_modules_dir.is_dir():
            skipped = sorted(
                p.name
                for p in self.uploaded_modules_dir.iterdir()
                if (p / "manifest.yaml").is_file()
            )
            if skipped:
                log.warning(
                    "modules.loader.uploads_skipped",
                    reason="module upload is off or has no sandbox",
                    module_ids=skipped,
                )
        discovered = keep_only(
            discover(*roots, invalid=self.invalid_manifests), get_settings().modules_only_ids
        )
        discovered = [
            replace(d, manifest=sandbox_manifest(d.manifest)) if is_sandboxed(d.folder) else d
            for d in discovered
        ]
        # Snapshot which ids are repo defaults by *root* (not manifest source):
        # an upload already present on disk at boot must not be mistaken for a
        # default just because it discovers as "filesystem".
        defaults_root = self.modules_dir.resolve()
        self.default_module_ids = {
            d.id for d in discovered if d.folder.resolve().is_relative_to(defaults_root)
        }
        if not discovered:
            log.info("modules.loader.no_modules", dir=str(self.modules_dir))
            return []

        ordered = topo_sort(discovered)
        sortable = {d.id for d in ordered}
        for d in discovered:
            if d.id not in sortable:
                needs = sorted(set(d.manifest.requirements.modules) - sortable)
                self.load_errors[d.id] = (
                    d,
                    f"Needs {', '.join(needs)}: missing, not loadable, or in a dependency cycle.",
                )

        for d in ordered:
            try:
                await self._load(d)
                bridge = self._bridges.get(d.id)
                # A debugger attaches to the worker that is there after the start.
                if bridge is not None and not get_settings().debugpy_workers:
                    bridge.park()
            except ModuleInstallError as exc:
                # Expected environmental failures (missing toolchain, ABI
                # mismatch, missing jar) skip the module with the actionable
                # message - a stack trace here is noise, not signal.
                log.warning("modules.loader.install_skipped", module_id=d.id, error=str(exc))
            except Exception as exc:
                log.exception("modules.loader.load_failed", module_id=d.id, error=str(exc))

        for loaded in list(self.loaded.values()):
            await self._sync_submodules(loaded)

        self._warn_unprovided_precompute_subscriptions()

        for loaded in self.loaded.values():
            self._mount(loaded)

        if problems := self.problems():
            log.error("modules.loader.not_running", module_ids=sorted(problems))
        return list(self.loaded.values())

    def problems(self) -> dict[str, str]:
        """Module id -> why it does not run: it did not start, its manifest is invalid, or its
        worker crashed too often. The text can name server paths, so it is for admins."""
        failed = {mid: error for mid, (_, error) in self.load_errors.items()}
        crashed = {mid: b.failure for mid, b in self._bridges.items() if b.failure}
        broken = self.invalid_manifests | failed
        return {mid: why for mid, why in broken.items() if mid not in self.loaded} | crashed

    async def _load(self, d: DiscoveredModule) -> LoadedModule:
        """Install, start and bind one module, unmounted. If any of it fails or is
        cancelled, nothing of the module stays behind but its entry in `load_errors`."""
        try:
            if (problem := sdk_problem(d.manifest)) is not None:
                raise ModuleInstallError(problem)
            await self._materialize(d)
            instance = await self._instantiate(d)
            loaded = LoadedModule(
                discovered=d,
                instance=instance,
                sub_router=APIRouter(prefix=f"/modules/{d.id}", tags=[f"module:{d.id}"]),
                dev_fingerprint=await _dev_fingerprint(d.folder),
            )
            self.loaded[d.id] = loaded
            self._bind(loaded)
        except BaseException as exc:
            await self.unload_one(d.id)
            self.load_errors[d.id] = (d, f"{type(exc).__name__}: {exc}")
            raise
        self.load_errors.pop(d.id, None)
        self._offload_meta_cache.pop(d.id, None)
        self.registry.add_module(d.id)
        await self._seed_module_config(d.manifest)
        return loaded

    async def unload_all(self) -> None:
        await self.reads.close()
        for task in self._sub_event_tasks:
            task.cancel()
        await asyncio.gather(*self._sub_event_tasks, return_exceptions=True)
        self._sub_event_tasks.clear()

        for bridge in self._bridges.values():
            try:
                await bridge.stop()
            except Exception:
                log.exception("modules.subprocess.stop_failed")
        self._bridges.clear()

        for loaded in self.loaded.values():
            self.registry.remove_module(loaded.id)
        self.loaded.clear()
        self._event_subscribers.clear()
        self._precompute_subscribers.clear()
        self._precompute_job_specs.clear()
        reset_finder()

    async def id_lock(self, module_id: str) -> asyncio.Lock:
        """Lock serialising install, reload, uninstall and approval of a module id.

        Two concurrent uploads of the same id (especially a brand-new one) would
        otherwise race on the shared on-disk folder, the `uv venv` build, and the
        route mount - `worker_concurrency` defaults to 2 and the `JobRuntime`
        serialises nothing. The upload handler holds this across ownership check +
        `load_one` + record-owner, which also closes the `module_owned_by_other` ->
        `record_install` check/record TOCTOU; not while it vets the upload, so
        whoever else waits here waits for one module start at most.

        An `asyncio.Lock` suffices because we deploy single-process (no uvicorn
        `--workers`); more than one worker would need a filesystem/DB lock.
        """
        async with self._id_locks_guard:
            lock = self._id_locks.get(module_id)
            if lock is None:
                lock = asyncio.Lock()
                self._id_locks[module_id] = lock
            return lock

    async def load_one(
        self,
        folder: Path,
        manifest: Manifest,
    ) -> LoadedModule:
        """Load (or reload) a single module post-startup."""
        from mate.api.modules.discovery import DiscoveredModule

        # Boot goes through `discover()`, which warns; this is the hot-reload
        # path, which doesn't. A guide problem never blocks a load.
        warn_on_guide_problems(folder, manifest)
        existing = self.loaded.get(manifest.id)
        if existing is not None:
            await self.unload_one(manifest.id)

        if is_sandboxed(folder):
            manifest = sandbox_manifest(manifest)
        d = DiscoveredModule(folder=folder, manifest=manifest)
        loaded = await self._load(d)
        # Same root rule as `load_all`: a folder under the repo defaults root
        # (e.g. one created while the API runs) is a default; uploads never are.
        if folder.resolve().is_relative_to(self.modules_dir.resolve()):
            self.default_module_ids.add(d.id)
        self._mount(loaded)
        for child in await self._sync_submodules(loaded):
            self._mount(child)

        return loaded

    def _mount(self, loaded: LoadedModule) -> None:
        """Add a loaded module's routes to the app."""
        if self.api_app is None:
            return
        routes = self.api_app.router.routes
        before = len(routes)
        self.api_app.include_router(loaded.sub_router, prefix="/api/v1")
        self._routes[loaded.id] = routes[before:]
        self.api_app.openapi_schema = None  # so /openapi.json picks up the new routes

    def _unmount(self, module_id: str) -> None:
        """Take a module's routes off the app: Starlette matches the first one, so a
        leftover would answer for the next version with this one's parameters."""
        gone = {id(route) for route in self._routes.pop(module_id, ())}
        if self.api_app is None or not gone:
            return
        routes = self.api_app.router.routes
        routes[:] = [route for route in routes if id(route) not in gone]
        self.api_app.openapi_schema = None

    async def refresh_submodules(self, module_id: str, user_id: str) -> None:
        """`ctx.refresh_submodules`: load / unload what the module now brings along."""
        async with await self.id_lock(module_id):
            parent = self.loaded.get(module_id)
            if parent is None:
                return
            before = set(self._children(module_id))
            for child in await self._sync_submodules(parent):
                self._mount(child)
            after = set(self._children(module_id))
        # Only the acting user's open tabs refresh at once; everyone else gets the
        # change with their next module list.
        for topic, ids in (
            ("module.installed", after - before),
            ("module.uninstalled", before - after),
        ):
            for mid in sorted(ids):
                await self.bus.publish(topic, {"id": mid, "source": "default", "user_id": user_id})

    def cache_owner(self, module_id: str) -> str:
        """Whose result cache `module_id` uses: a submodule shares its parent's."""
        return getattr(self.loaded.get(module_id), "parent_id", None) or module_id

    def _children(self, module_id: str) -> list[str]:
        # Read defensively: some tests register stub entries in `loaded`.
        return [
            mid for mid, lm in self.loaded.items() if getattr(lm, "parent_id", None) == module_id
        ]

    async def _sync_submodules(self, parent: LoadedModule) -> list[LoadedModule]:
        """Make the loaded submodules of *parent* match `Module.submodules()`.

        Returns the newly loaded ones, unmounted. A failure keeps the parent and
        whatever it already brought along.
        """
        if parent.parent_id is not None or parent.id in self._bridges:
            return []  # a worker-backed module is a stub without `submodules`
        try:
            wanted = {sub.id: sub for sub in await parent.instance.submodules()}
        except Exception:
            log.exception("modules.submodules.failed", module_id=parent.id)
            return []
        for mid in self._children(parent.id):
            if self.loaded[mid].submodule != wanted.get(mid):
                await self.unload_one(mid)
                self.default_module_ids.discard(mid)
        added: list[LoadedModule] = []
        for sub in wanted.values():
            if sub.id in self.loaded and self.loaded[sub.id].parent_id == parent.id:
                continue
            if (
                not sub.id.startswith(f"{parent.id}_")
                or sub.id in self.loaded
                or len(sub.id) > _MAX_ID_LENGTH
            ):
                log.error("modules.submodules.bad_id", module_id=parent.id, submodule=sub.id)
                continue
            manifest = parent.manifest.model_copy(
                update={
                    "id": sub.id,
                    "name": sub.name,
                    "version": sub.version,
                    "description": sub.description,
                    "about": sub.about,
                    "keywords": list(sub.keywords),
                    "default_enabled": True,
                    # The parent's own: its topics, outputs and cards are not repeated.
                    "provides": [],
                    "outputs": [],
                    "frontend": parent.manifest.frontend.model_copy(update={"widgets": []}),
                }
            )
            loaded = LoadedModule(
                discovered=replace(parent.discovered, manifest=manifest),
                instance=sub.module,
                sub_router=APIRouter(prefix=f"/modules/{sub.id}", tags=[f"module:{sub.id}"]),
                dev_fingerprint=parent.dev_fingerprint,
                submodule=sub,
                parent_id=parent.id,
            )
            self._bind(loaded)
            self.loaded[sub.id] = loaded
            if parent.id in self.default_module_ids:
                self.default_module_ids.add(sub.id)
            self._offload_meta_cache.pop(sub.id, None)
            self.registry.add_module(sub.id)
            added.append(loaded)
        return added

    async def unload_one(self, module_id: str) -> bool:
        """Unmount a module's routes / event subscribers / capabilities and stop its
        worker. Its job handlers stay registered, but they are gated on
        `self.loaded`, so a job that was still queued fails cleanly.
        """
        for child in self._children(module_id):
            await self.unload_one(child)
            self.default_module_ids.discard(child)
        loaded = self.loaded.pop(module_id, None)
        self._offload_meta_cache.pop(module_id, None)
        self._unmount(module_id)
        # Before the check below: a module that failed to start has only this.
        bridge = self._bridges.pop(module_id, None)
        if bridge is not None:
            try:
                await bridge.stop()
            except Exception:
                log.exception("modules.subprocess.stop_failed", module_id=module_id)
        if loaded is None:
            return False
        # Cancel any per-module event subscriptions. We restart the lot since
        # we don't track ownership per task; phase-9 minimum.
        for task in self._sub_event_tasks:
            task.cancel()
        await asyncio.gather(*self._sub_event_tasks, return_exceptions=True)
        self._sub_event_tasks.clear()
        # Re-bind events for the remaining modules. Reset the subscriber index
        # first so the unloaded module's topics don't linger (it's rebuilt by
        # `_bind_event` for each remaining module below).
        self._event_subscribers.clear()
        self._precompute_subscribers.clear()
        self._precompute_job_specs.clear()
        for remaining in self.loaded.values():
            self._rebind_events(remaining)
        self.registry.remove_module(module_id)
        return True

    async def _soft_cancel_subprocess_job(self, job_id: str, module_id: str) -> None:
        """Runtime hook (phase 1): ask the module's worker to wind down.

        Flags the in-flight call so the worker's next ctx RPC fails with a cancel
        sentinel (which the worker reconstructs as `Cancelled`) - a cooperative
        stop, no kill. Returns immediately. No-op for in-process modules (no
        bridge): those cancel on the cooperative token alone.
        """
        bridge = self._bridges.get(module_id)
        if bridge is not None:
            await bridge.soft_cancel(job_id)

    async def _hard_cancel_subprocess_job(self, job_id: str, module_id: str) -> None:
        """Runtime hook (phase 2): hard-stop the worker by killing+respawning it.

        The escalation when the soft signal didn't land in the grace window
        (a native handler with no poll point). Clears the bridge's cancel flags
        afterwards so a reused worker isn't left poisoned."""
        bridge = self._bridges.get(module_id)
        if bridge is not None:
            try:
                await bridge.cancel_active()
            finally:
                bridge.clear_cancel(job_id)

    def _rebind_events(self, loaded: LoadedModule) -> None:
        for attr_name in dir(loaded.instance):
            event_sub = get_event_sub(getattr(type(loaded.instance), attr_name, None))
            if event_sub is None:
                continue
            job_spec = get_job_spec(getattr(type(loaded.instance), attr_name, None))
            self._bind_event(loaded, getattr(loaded.instance, attr_name), event_sub, job_spec)

    async def _seed_module_config(self, manifest: Manifest) -> None:
        """No-op since the multi-user migration.

        ``module_configs`` is now keyed by ``(user_id, module_id)`` - seeding
        without a user_id would either leave the row orphaned or require
        materialising defaults for every existing user. Instead, routes
        treat "no row" as ``enabled = manifest.default_enabled`` (see
        ``routes/modules.py`` GET ``/config`` and ``_make_context`` below).
        Kept around so existing call sites still link.
        """
        return None

    def manifests(self) -> list[Manifest]:
        return [m.manifest for m in self.loaded.values()]

    def subprocess_bridges(self) -> dict[str, SubprocessBridge]:
        """`{module_id: bridge}` for subprocess-isolated modules (read-only copy).

        Used by the admin resource sampler to read each worker's live PID and
        attribute measured CPU/RAM to it.
        """
        return dict(self._bridges)

    def event_subscriber_module_ids(self, topic: str) -> set[str]:
        """Module-ids whose `@on_event` handlers fire for `topic`.

        A subscription is registered under the *pattern* the module declared,
        which may be a wildcard (`log.*`). We match each registered pattern
        against the concrete `topic` with the same segment/wildcard semantics
        the bus uses (`events.bus._topic_matches`) so the import handler can
        freeze exactly the set of modules a log must wait on.
        """
        out: set[str] = set()
        for pattern, module_ids in self._event_subscribers.items():
            if _topic_matches(pattern, topic):
                out |= module_ids
        return out

    def precompute_subscriber_module_ids(self, topic: str) -> set[str]:
        """Like `event_subscriber_module_ids`, but only *job-backed* subscribers.

        These are the `@on_event` handlers stacked with `@job` that actually
        create a `Job` row when `topic` fires - the only ones the readiness gate
        may wait on (see `_precompute_subscribers`).
        """
        out: set[str] = set()
        for pattern, module_ids in self._precompute_subscribers.items():
            if _topic_matches(pattern, topic):
                out |= module_ids
        return out

    def _precompute_consumers(self, producer_id: str, candidates: set[str]) -> set[str]:
        """Modules in `candidates` whose job-backed `@on_event` fires for a topic
        `producer_id` emits.

        A producer emits its manifest `provides` topics plus the reserved
        `<id>.completed` event the platform auto-publishes when its precompute job
        succeeds (`modules.processing`). Capability names in `provides` that
        nobody `@on_event`-subscribes to simply yield no consumers.
        """
        loaded = self.loaded.get(producer_id)
        if loaded is None:
            return set()
        emitted = set(loaded.manifest.provides) | {f"{producer_id}.completed"}
        out: set[str] = set()
        for topic in emitted:
            out |= self.precompute_subscriber_module_ids(topic) & candidates
        out.discard(producer_id)
        return out

    def precompute_closure(
        self, import_topic: str, owned_ids: set[str]
    ) -> tuple[set[str], dict[str, set[str]]]:
        """The transitive set of precompute modules a log imported on `import_topic`
        will run, plus the consumer→producer dependency edges between them.

        Starts from the job-backed subscribers to `import_topic` (∩ the user's
        `owned_ids`) and walks the `provides`/`consumes` event graph: a module
        that emits `<x>.completed` (or any declared `provides` topic) pulls in the
        modules subscribed to it. Built from the *actual* subscription graph, so a
        phantom `consumes` (a topic no loaded module emits) is simply never
        reached. Frozen at import time so the gate stays deterministic.
        """
        roots = self.precompute_subscriber_module_ids(import_topic) & owned_ids
        nodes: set[str] = set(roots)
        edges: dict[str, set[str]] = {}
        frontier: list[str] = list(roots)
        while frontier:
            producer = frontier.pop()
            for consumer in self._precompute_consumers(producer, owned_ids):
                edges.setdefault(consumer, set()).add(producer)
                if consumer not in nodes:
                    nodes.add(consumer)
                    frontier.append(consumer)
        return nodes, edges

    def precompute_edges(self, nodes: set[str]) -> dict[str, set[str]]:
        """Consumer→producer dependency edges *among* a fixed `nodes` set.

        Lets the processing coordinator reason about cascade-skips over the
        frozen expected-module set without recomputing the whole closure.
        """
        edges: dict[str, set[str]] = {}
        for producer in nodes:
            for consumer in self._precompute_consumers(producer, nodes):
                edges.setdefault(consumer, set()).add(producer)
        return edges

    # -- on-demand precompute (lazy processing) ------------------------------

    def has_precompute(self, module_id: str) -> bool:
        """Whether `module_id` has any job-backed `@on_event` - i.e. a precompute
        job the processing coordinator can run for a log."""
        return any(module_id in ids for ids in self._precompute_subscribers.values())

    def precompute_declared_topics(self, module_id: str) -> list[str]:
        """The declared `@on_event` patterns behind `module_id`'s precompute jobs."""
        return sorted(t for (mid, t) in self._precompute_job_specs if mid == module_id)

    def precompute_subscription(self, module_id: str, topic: str) -> str | None:
        """The declared `@on_event` pattern under which `module_id` runs its
        precompute for a concrete `topic` (`log.imported`, `cv4cdd.completed`, ...).

        A module may subscribe through a wildcard, and its job type is named after
        the *declared* pattern, so a caller that submits a job needs that pattern,
        not the concrete topic. `None` when no job-backed subscription matches.
        """
        patterns = self.precompute_declared_topics(module_id)
        return next((p for p in patterns if _topic_matches(p, topic)), None)

    def chained_producers(self, module_id: str, owned_ids: set[str]) -> set[str]:
        """Modules in `owned_ids` whose output event (`<id>.completed` or a declared
        `provides` topic) triggers `module_id`'s job-backed handler."""
        return {
            producer
            for producer in owned_ids
            if producer != module_id
            and module_id in self._precompute_consumers(producer, {module_id})
        }

    def precompute_deps(self, module_id: str, owned_ids: set[str]) -> list[str]:
        """Every module that must have computed before `module_id` is usable,
        itself included when it has a precompute, in dependency order.

        Follows the chained-producer edges *and* the manifest's hard
        `requirements.modules` (restricted to `owned_ids` - a module the user never
        installed cannot run for them). A module with no precompute anywhere in
        that closure yields `[]` and needs no gate: it computes inline on demand,
        or on an explicit user action, exactly as before.
        """
        order: list[str] = []
        seen: set[str] = set()

        def visit(mid: str) -> None:
            if mid in seen:
                return
            seen.add(mid)
            for producer in sorted(self.chained_producers(mid, owned_ids)):
                visit(producer)
            loaded = self.loaded.get(mid)
            if loaded is not None:
                for required in loaded.manifest.requirements.modules:
                    if required in owned_ids:
                        visit(required)
            if self.has_precompute(mid):
                order.append(mid)

        visit(module_id)
        return order

    async def submit_precompute(
        self,
        module_id: str,
        topic: str,
        user_id: str,
        log_id: str,
        event_payload: dict[str, Any],
        *,
        parent_job_id: str | None = None,
        subtitle: str | None = None,
    ) -> str:
        """Submit the job behind `module_id`'s job-backed `@on_event(topic)`.

        `topic` is the *declared* pattern (see `precompute_subscription`). This is
        the one place that turns such a subscription into a `Job` - the bus runner
        (legacy path) and the processing coordinator both come through here, so a
        job carries the same type, title and priority however it was triggered.
        Returns the job id.
        """
        spec = self._precompute_job_specs.get((module_id, topic))
        if spec is None:
            raise LookupError(f"Module {module_id!r} has no job-backed @on_event({topic!r}).")
        return await self.runtime.submit(
            type_=_event_job_type(module_id, topic),
            user_id=user_id,
            title=_resolve_dynamic(spec.title, log_id, module_id, f"{module_id}.{topic}"),
            subtitle=subtitle
            or _resolve_dynamic(spec.subtitle, log_id, module_id, f"{module_id} · on {topic}"),
            module_id=module_id,
            payload={"log_id": log_id, "_event_payload": event_payload},
            priority=spec.priority,
            parent_job_id=parent_job_id,
        )

    def _warn_unprovided_precompute_subscriptions(self) -> None:
        """Warn for any job-backed `@on_event` whose topic no loaded module emits -
        a precompute job that can never be triggered (a phantom `consumes`).

        The reserved `<id>.completed` of every loaded module counts as provided
        (auto-emitted on success); import topics and wildcards are skipped.
        """
        import_topics = {"log.imported", "ocel.imported"}
        provided: set[str] = set()
        for loaded in self.loaded.values():
            provided |= set(loaded.manifest.provides)
            provided.add(f"{loaded.id}.completed")
        for topic, module_ids in self._precompute_subscribers.items():
            if topic in import_topics or "*" in topic:
                continue
            if topic not in provided:
                log.warning(
                    "modules.precompute_subscription_unprovided",
                    topic=topic,
                    subscribers=sorted(module_ids),
                )

    def availability_for(
        self,
        *,
        detected_schema: dict[str, Any] | None,
        events_count: int | None,
        cases_count: int | None,
        installed_module_ids: set[str] | None = None,
        log_model: str = "case_centric",
    ) -> dict[str, Availability]:
        # Resolve hard/soft module requirements against *this user's* installed
        # set, not every module loaded in the process. Otherwise a module would
        # show "available" because its dependency happens to be loaded for some
        # other tenant, even though the current user never installed it.
        ids = (
            installed_module_ids
            if installed_module_ids is not None
            else {m.id for m in self.loaded.values()}
        )
        return {
            m.id: evaluate_availability(
                m.manifest,
                detected_schema=detected_schema,
                events_count=events_count,
                cases_count=cases_count,
                installed_module_ids=ids,
                log_model=log_model,
            )
            for m in self.loaded.values()
            if installed_module_ids is None or m.id in ids
        }

    # -- internal -----------------------------------------------------------

    async def _materialize(self, d: DiscoveredModule) -> None:
        """Install what the module needs before it can start."""
        if is_sandboxed(d.folder):
            # Never on the platform's import path: its packages stay with its worker.
            await install_dependencies(d.folder, d.manifest)
            return
        site = await runtime_for(d.manifest).materialize(d.folder, d.manifest)
        if site is not None:
            get_finder().register(
                d.manifest.id, site, inherit=d.manifest.dependencies.python.inherit
            )

    async def _instantiate(self, d: DiscoveredModule) -> Module:
        """Build a `Module` instance - either in-process or via a subprocess
        bridge depending on the manifest's `isolation` setting (§5.4). An uploaded
        module always gets the sandbox bridge, whatever its manifest says."""
        if is_sandboxed(d.folder):
            sandbox = SandboxBridge(d.manifest, d.folder)
            self._bridges[d.id] = sandbox  # first, so that a failed start is cleaned up
            stub = await sandbox.start()
            # No `events.py`: importing it would run uploaded code in this process.
            return stub  # type: ignore[return-value]
        if d.manifest.dependencies.python.isolation == "subprocess":
            launch = runtime_for(d.manifest).launch_spec(d.folder, d.manifest)
            bridge = SubprocessBridge(d.manifest, d.folder, launch)
            self._bridges[d.id] = bridge
            instance = await bridge.start()
        else:
            instance = self._import_module_class(d)
        # Pick up any Pydantic event schemas the module ships (§5.7a). Done
        # post-instantiate so the in-process import side effects have run.
        self._register_module_events(d)
        return instance

    def _register_module_events(self, d: DiscoveredModule) -> None:
        """Optionally import `<folder>/events.py` and register its
        `EVENT_SCHEMAS: dict[str, type[BaseModel]]` mapping on the bus.

        Modules without an `events.py` are silently skipped - schema
        enforcement is opt-in. A malformed `EVENT_SCHEMAS` value logs a
        warning but does not abort the module load.
        """
        events_path = d.folder / "events.py"
        if not events_path.exists():
            return
        ns = f"{module_namespace(d.id)}.events"
        try:
            spec = importlib.util.spec_from_file_location(ns, events_path)
            if spec is None or spec.loader is None:
                return
            mod = importlib.util.module_from_spec(spec)
            sys.modules[ns] = mod
            spec.loader.exec_module(mod)
        except Exception:
            log.exception("modules.events.import_failed", module_id=d.id)
            return
        schemas = getattr(mod, "EVENT_SCHEMAS", None)
        if not isinstance(schemas, dict):
            return
        from pydantic import BaseModel as _BaseModel

        for topic, model in schemas.items():
            if not (
                isinstance(topic, str) and isinstance(model, type) and issubclass(model, _BaseModel)
            ):
                log.warning(
                    "modules.events.invalid_entry",
                    module_id=d.id,
                    topic=topic,
                )
                continue
            try:
                self.bus.register_schema(topic, model)
            except Exception:
                log.exception("modules.events.schema_conflict", module_id=d.id, topic=topic)

    def _import_module_class(self, d: DiscoveredModule) -> Module:
        ns = module_namespace(d.id)
        py_path = d.folder / "module.py"
        if not py_path.exists():
            raise FileNotFoundError(f"Module {d.id!r} is missing module.py at {py_path}.")
        # Treat the module folder as a package so module.py can use relative
        # imports (`from .serializers import ...`) for sibling files.
        spec = importlib.util.spec_from_file_location(
            ns, py_path, submodule_search_locations=[str(d.folder)]
        )
        if spec is None or spec.loader is None:
            raise ImportError(f"Cannot create import spec for {d.id!r} at {py_path}.")
        # Evict the previous load's package and submodules (`from .compute import
        # x`) so a hot reload re-executes edited sibling files, not cached ones.
        for name in [n for n in sys.modules if n == ns or n.startswith(ns + ".")]:
            del sys.modules[name]
        mod = importlib.util.module_from_spec(spec)
        sys.modules[ns] = mod
        spec.loader.exec_module(mod)

        # Find the `Module` subclass declared in this file.
        for value in mod.__dict__.values():
            if (
                inspect.isclass(value)
                and issubclass(value, Module)
                and value is not Module
                and value.__module__ == ns
            ):
                if value.id != d.id:
                    raise RuntimeError(
                        f"Module class id {value.id!r} does not match manifest id {d.id!r}."
                    )
                return value()
        raise RuntimeError(f"No Module subclass found in {py_path}.")

    def _bind(self, loaded: LoadedModule) -> None:
        for cap in loaded.manifest.provides:
            # Capabilities are bound lazily - module authors surface them via
            # @route handlers; mapping a capability name to a specific handler
            # is left as a phase 5.1 enhancement (no v1 module needs cross-
            # module RPC). For now we record them as "advertised by this module".
            self.registry.add_module(loaded.id)
            loaded.capabilities.append(cap)

        for attr_name in dir(loaded.instance):
            attr = getattr(loaded.instance, attr_name)
            if not callable(attr):
                continue
            route_spec = get_route_spec(getattr(type(loaded.instance), attr_name, None))
            event_sub = get_event_sub(getattr(type(loaded.instance), attr_name, None))
            job_spec = get_job_spec(getattr(type(loaded.instance), attr_name, None))

            if route_spec is not None:
                self._bind_route(loaded, attr, route_spec, job_spec)
            if event_sub is not None:
                self._bind_event(loaded, attr, event_sub, job_spec)

    def _bind_route(
        self,
        loaded: LoadedModule,
        bound_method: Callable[..., Any],
        spec: RouteSpec,
        job_spec: JobSpec | None,
    ) -> None:
        module_id = loaded.id
        router = loaded.sub_router
        # Resolve the implementation per call (see `_live_handler`) - a job queued
        # here can outlive a reload, so it must never capture the instance it was
        # bound against.
        attr_name = bound_method.__name__

        # Forward any handler kwargs (besides `ctx`) to FastAPI as query
        # params so module routes can take typed inputs without each module
        # re-declaring the FastAPI plumbing.
        extras = _extra_handler_params(bound_method)
        changes_log = spec.method.lower() != "get" and not spec.read_only

        if job_spec is None:

            async def _endpoint(**kwargs: Any) -> Any:
                handler = self._require_live_handler(module_id, attr_name)
                request: Request = kwargs.pop("__ff_request")
                log_id = kwargs.pop("log_id", None)
                user: CurrentUser = kwargs.pop("__ff_user")
                await self.require_usable(module_id, user.id)
                if log_id and changes_log:
                    await self._require_own_log(module_id, log_id, user.id)
                filter_override = _decode_event_filter_header(kwargs.pop("__ff_event_filter", None))
                shared = spec.method.lower() == "get"
                ticket = self.runtime.compute_ticket(
                    user.id, patience=None if shared else PATIENCE_S
                )
                ctx = await self._make_context(
                    module_id,
                    log_id or "",
                    user.id,
                    filter_override=filter_override,
                    is_admin=ADMIN_ROLE in user.roles,
                    ticket=ticket,
                )
                # The module keeps such a file in the user's folder.
                files = [v for v in kwargs.values() if isinstance(v, UploadFile)]
                try:
                    async with (
                        admission.admit(user.id, size=sum(f.size or 0 for f in files))
                        if files
                        else contextlib.nullcontext()
                    ):
                        return await self._answer(
                            handler,
                            ctx,
                            ticket,
                            kwargs,
                            shared=shared,
                            gone=request.is_disconnected,
                        )
                except HTTPException:
                    raise
                except Exception as exc:
                    # Decided by what the handler touched, not by the exception: a worker
                    # sends back only a message.
                    if (problem := _log_problem(ctx, loaded.manifest, exc)) is None:
                        raise
                    raise HTTPException(status_code=422, detail=problem) from exc

            _endpoint.__signature__ = _build_endpoint_signature(extras)  # type: ignore[attr-defined]
        else:
            static_title_default = (
                job_spec.title
                if isinstance(job_spec.title, str)
                else f"{module_id}.{spec.path.lstrip('/').replace('/', '.')}"
            )

            # Map of extra-arg name → annotation so the job runner can
            # re-hydrate Pydantic models from the serialized payload.
            extras_by_name = {p.name: p.annotation for p in extras}
            job_type = f"module.{module_id}.{spec.path.lstrip('/').replace('/', '.') or 'root'}"

            async def _job_handler(handle: JobHandle) -> None:
                ensure_free_space()
                handler = self._live_handler(module_id, attr_name)
                if handler is None:
                    raise RuntimeError(
                        f"Module {module_id!r} is not loaded - it was unloaded "
                        f"before this job ran. Retry once it is back."
                    )
                ctx = await self._make_context(
                    module_id,
                    handle.payload.get("log_id", ""),
                    handle.user_id,
                    progress=_JobProgressAdapter(handle),
                    cancellation=_JobCancellation(handle),
                    filter_override=handle.payload.get("_filter_override"),
                    job_id=handle.id,
                    is_admin=bool(handle.payload.get("_is_admin")),
                )
                # Tag the ctx with its job id so a subprocess bridge can map
                # the per-call RPC token → job id and target the soft cancel.
                ctx._ff_job_id = handle.id  # type: ignore[attr-defined]
                raw = handle.payload.get("_extras") or {}
                rebuilt: dict[str, Any] = {}
                for name, value in raw.items():
                    ann = extras_by_name.get(name)
                    if (
                        isinstance(ann, type)
                        and issubclass(ann, BaseModel)
                        and isinstance(value, dict)
                    ):
                        rebuilt[name] = ann.model_validate(value)
                    else:
                        rebuilt[name] = value
                try:
                    await self._invoke_handler(handler, ctx, **rebuilt)
                finally:
                    self.reads.changed(handle.user_id)

            # Bound once per (re)bind, not lazily on first request: a reload has
            # to overwrite the previous closure (`replace=True`), or the runtime
            # keeps running jobs against the module instance this loader replaced.
            long = job_spec.long
            self.runtime.register(
                job_type, _job_handler, replace=True, is_big=lambda _payload: long
            )

            async def _endpoint(**kwargs: Any) -> dict[str, str]:  # type: ignore[misc]
                kwargs.pop("__ff_request")
                ctx_log_id = kwargs.pop("log_id", None) or ""
                user: CurrentUser = kwargs.pop("__ff_user")
                await self.require_usable(module_id, user.id)
                if ctx_log_id:
                    # Every job, GET ones too: it works at the owner's expense.
                    await self._require_own_log(module_id, ctx_log_id, user.id)
                filter_override = _decode_event_filter_header(kwargs.pop("__ff_event_filter", None))
                # 404 rather than queueing a job that can only fail.
                self._require_live_handler(module_id, attr_name)

                # Serialize forwarded args into the job payload. Pydantic
                # models dump to dicts; primitives pass through. This is the
                # bridge between the HTTP request (where FastAPI parses the
                # body) and the background job (which only has a JSON blob).
                serialized_extras: dict[str, Any] = {}
                for name, value in kwargs.items():
                    if isinstance(value, BaseModel):
                        serialized_extras[name] = value.model_dump(mode="json")
                    else:
                        serialized_extras[name] = value

                # Resolve callable title/subtitle at submission time (§5.6).
                # The author's callable receives a stub ctx-like dict + the
                # payload so it can format e.g. the log's display name into
                # the job toast.
                resolved_title = _resolve_dynamic(
                    job_spec.title, ctx_log_id, module_id, static_title_default
                )
                resolved_subtitle = _resolve_dynamic(
                    job_spec.subtitle,
                    ctx_log_id,
                    module_id,
                    f"{module_id} · {spec.path}",
                )

                job_id = await self.runtime.submit(
                    type_=job_type,
                    user_id=user.id,
                    title=resolved_title,
                    subtitle=resolved_subtitle,
                    module_id=module_id,
                    payload={
                        "log_id": ctx_log_id,
                        "_extras": serialized_extras,
                        "_filter_override": filter_override,
                        "_is_admin": ADMIN_ROLE in user.roles,
                    },
                    priority=job_spec.priority,
                )
                return {"job_id": job_id}

            _endpoint.__signature__ = _build_endpoint_signature(extras)  # type: ignore[attr-defined]

        method = spec.method.lower()
        router.add_api_route(
            spec.path,
            _endpoint,
            methods=[method.upper()],
            name=spec.name or f"{module_id}_{method}_{spec.path}",
            response_model=spec.response_model,
        )

    def _bind_event(
        self,
        loaded: LoadedModule,
        bound_method: Callable[..., Any],
        sub_spec: Any,
        job_spec: JobSpec | None = None,
    ) -> None:
        topic = sub_spec.topic
        module_id = loaded.id
        # As in `_bind_route`: resolve the implementation per call so a reload
        # swaps it (see `_live_handler`).
        attr_name = bound_method.__name__
        # Record the subscription so `event_subscriber_module_ids` can answer
        # "which modules wait on `log.imported`?" at import time. A module may
        # subscribe via a wildcard (`log.*`) - kept verbatim and matched later.
        self._event_subscribers.setdefault(topic, set()).add(module_id)
        # Job-backed subscriptions are the only ones that produce a `Job` row, so
        # only they are precompute: the processing coordinator tracks a run per
        # (log, module) for exactly these.
        if job_spec is not None:
            self._precompute_subscribers.setdefault(topic, set()).add(module_id)
            self._precompute_job_specs[(module_id, topic)] = job_spec

        if job_spec is None:

            async def _runner() -> None:
                try:
                    async with self.bus.subscribe([topic]) as stream:
                        async for env in stream:
                            try:
                                event_user_id = env.payload.get("user_id")
                                if not event_user_id:
                                    # System events without user ownership are
                                    # only forwarded to module handlers that
                                    # don't need per-user paths.
                                    continue
                                # The bus is process-global, but a module must
                                # only react to events from users who installed
                                # it - otherwise user B's import would run user
                                # A's module against B's data.
                                if not await self._user_owns(event_user_id, module_id):
                                    continue
                                handler = self._live_handler(module_id, attr_name)
                                if handler is None:
                                    continue
                                ctx = await self._make_context(
                                    module_id,
                                    env.payload.get("log_id", ""),
                                    event_user_id,
                                )
                                await self._invoke_handler(handler, ctx, env.payload)
                            except Exception:
                                log.exception(
                                    "modules.event_handler_failed",
                                    module_id=module_id,
                                    topic=topic,
                                )
                except asyncio.CancelledError:
                    return

            self._sub_event_tasks.append(asyncio.create_task(_runner()))
            return

        # Stacked @on_event + @job - run handler through the JobRuntime so it
        # appears in the dock with progress, cancellation, etc.
        job_type = _event_job_type(module_id, topic)

        async def _job_handler(handle: JobHandle) -> None:
            ensure_free_space()
            handler = self._live_handler(module_id, attr_name)
            if handler is None:
                raise RuntimeError(
                    f"Module {module_id!r} is not loaded - it was unloaded "
                    f"before this job ran. Retry once it is back."
                )
            event_payload = handle.payload.get("_event_payload", {})
            ctx = await self._make_context(
                module_id,
                handle.payload.get("log_id", ""),
                handle.user_id,
                progress=_JobProgressAdapter(handle),
                cancellation=_JobCancellation(handle),
                job_id=handle.id,
            )
            ctx._ff_job_id = handle.id  # type: ignore[attr-defined]
            try:
                await self._invoke_handler(handler, ctx, event_payload)
            finally:
                self.reads.changed(handle.user_id)

        # `replace=True`: `_rebind_events` runs on every load/unload, and the
        # previous closure would otherwise keep serving this topic forever.
        long = job_spec.long
        self.runtime.register(job_type, _job_handler, replace=True, is_big=lambda _payload: long)

        async def _runner() -> None:
            try:
                async with self.bus.subscribe([topic]) as stream:
                    async for env in stream:
                        try:
                            log_id = env.payload.get("log_id", "")
                            event_user_id = env.payload.get("user_id")
                            if not event_user_id:
                                continue
                            # Only enqueue work for users who installed this
                            # module - see the no-job runner above.
                            if not await self._user_owns(event_user_id, module_id):
                                continue
                            # Lazy processing: the coordinator decides whether this
                            # event is worth a job (eager module, or one already
                            # computed for the log) and submits it itself.
                            dispatcher = self.precompute_dispatcher
                            if dispatcher is not None:
                                await dispatcher(
                                    module_id, topic, env.topic, event_user_id, env.payload
                                )
                                continue
                            await self.submit_precompute(
                                module_id,
                                topic,
                                event_user_id,
                                log_id,
                                env.payload,
                                # Link import-triggered children to the import job so
                                # the drawer can group them into a step checklist.
                                # Absent for non-import events → standalone job.
                                parent_job_id=env.payload.get("import_job_id"),
                            )
                        except Exception:
                            log.exception(
                                "modules.event_job_submit_failed",
                                module_id=module_id,
                                topic=topic,
                            )
            except asyncio.CancelledError:
                return

        self._sub_event_tasks.append(asyncio.create_task(_runner()))

    def _live_handler(self, module_id: str, attr_name: str) -> Callable[..., Any] | None:
        """The *currently loaded* bound method for `module_id.attr_name`.

        A module can be reloaded (hot reload in dev, module upgrade) underneath a
        queued job, a request in flight or an event subscription. Closing over the
        bound method pins those to the *original* instance. For a
        subprocess module that instance is a stub over a `SubprocessBridge`
        whose worker `unload_one` has already stopped, so every call died
        writing to a dead socket - surfacing as a raw
        `unable to perform operation on <UnixTransport closed=True ...>;
        the handler is closed` instead of anything actionable.

        Resolving per call means a reload swaps the implementation. `None` =
        the module is gone (unloaded) or no longer declares that handler; the
        caller turns that into a 404 / a failed job with a clear message.
        """
        loaded = self.loaded.get(module_id)
        if loaded is None:
            return None
        handler = getattr(loaded.instance, attr_name, None)
        return handler if callable(handler) else None

    def _require_live_handler(self, module_id: str, attr_name: str) -> Callable[..., Any]:
        handler = self._live_handler(module_id, attr_name)
        if handler is None:
            raise HTTPException(
                status_code=404,
                detail=f"Module {module_id!r} is not loaded (or no longer has {attr_name!r}).",
            )
        return handler

    async def _invoke_handler(
        self,
        bound_method: Callable[..., Any],
        ctx: ModuleContext,
        *args: Any,
        **kwargs: Any,
    ) -> Any:
        # _make_context mkdtemps a fresh workdir per invocation; delete it
        # once the handler is done so per-call scratch space doesn't pile up
        # (§5.5 "workdir: scratch space, auto-cleaned on completion").
        try:
            # A cancellable job (`ctx._ff_job_id` set) on a module that opted into
            # `execution: worker` runs in a throwaway killable child process, so a
            # native CPU loop is hard-cancellable - the `to_thread` path below
            # cannot be (a Python thread can't be killed). @route / non-job
            # handlers and `thread` modules keep the in-process path.
            job_id = getattr(ctx, "_ff_job_id", None)
            if job_id is not None and self._uses_worker_execution(ctx.module_id):
                meta = self._offload_meta(ctx.module_id)
                if meta is not None:
                    folder, site_packages, _module_file = meta
                    worker = JobWorker(
                        module_id=ctx.module_id,
                        folder=folder,
                        site_packages=site_packages,
                        job_id=job_id,
                    )
                    # A worker child is a heavy process like an offload: it waits
                    # for a pool slot (MODULE_PROCESS_POOL_SIZE / per user). Its
                    # ctx RPCs cannot start a nested offload, so this can't deadlock.
                    async with self.runtime.offload_slot():
                        return await worker.run(bound_method.__name__, ctx, args, kwargs)
            if inspect.iscoroutinefunction(bound_method):
                return await bound_method(ctx, *args, **kwargs)
            return await asyncio.to_thread(bound_method, ctx, *args, **kwargs)
        finally:
            shutil.rmtree(ctx.workdir, ignore_errors=True)

    async def _answer(
        self,
        handler: Callable[..., Any],
        ctx: ModuleContext,
        ticket: ComputeTicket,
        kwargs: dict[str, Any],
        *,
        shared: bool,
        restricted: bool = False,
        gone: Gone | None = None,
    ) -> Any:
        """Run a route's *handler* for one request (`reads.py`): a *shared* one (a GET) is
        computed once for all who ask the same at the same time."""

        ran = False

        async def _run() -> Any:
            nonlocal ran
            ran = True
            try:
                return await self._invoke_handler(handler, ctx, **kwargs)
            except LogDataMissingError as exc:
                raise HTTPException(404, "Event log not found, or not imported yet.") from exc
            except Exception as exc:
                # The refusal may arrive as a worker's plain error message.
                if ticket.refused:
                    raise busy_error() from exc
                raise
            finally:
                ticket.close()

        if not shared:
            try:
                return await _run()
            finally:
                self.reads.changed(ctx.user_id)
        key = read_key(
            module=ctx.module_id,
            # A reload replaces the instance; its answers may differ.
            handler=[handler.__name__, id(getattr(handler, "__self__", handler))],
            log=ctx.log_id,
            results=str(getattr(ctx.cache, "dir", "")),
            revision=getattr(ctx.cache, "revision", None),
            filter=None if restricted else getattr(ctx.event_log, "active_filter", None),
            config=ctx.config.value,
            admin=ctx.is_admin,
            restricted=restricted,
            params=kwargs,
        )
        if key is None:
            return await _run()
        limit = float(get_settings().job_execution_timeout_seconds) or None
        try:
            return await self.reads.read(key, ticket, _run, limit, gone)
        finally:
            if not ran:  # answered by another request's handler
                shutil.rmtree(ctx.workdir, ignore_errors=True)

    async def run_output_route(
        self,
        module_id: str,
        route: str,
        log_id: str,
        user_id: str,
        *,
        method: str = "get",
        filter_override: list[dict[str, Any]] | None = None,
        params: dict[str, Any] | None = None,
        restrict_event_log: bool = False,
    ) -> Any:
        """Invoke a loaded module's ``@route`` handler programmatically.

        The public entry the module-output layer uses to produce a module's data
        without an HTTP round-trip - it reuses the module's result cache and the
        ephemeral filter exactly like a real request. Returns the raw handler
        result (the module-output layer normalizes it into an envelope).
        ``restrict_event_log=True`` wires the AI/MCP data wall: the handler sees
        its result cache but every raw event-log accessor raises."""
        loaded = self.loaded.get(module_id)
        if loaded is None:
            raise ValueError(f"Module {module_id!r} is not loaded.")
        await self.require_usable(module_id, user_id)
        inst = loaded.instance
        handler: Callable[..., Any] | None = None
        path_params: dict[str, Any] = {}
        # An exact path wins; otherwise a templated route (`/data/{name}`) serves the
        # concrete output path (`/data/rows`) the way the HTTP router would.
        for exact in (True, False):
            for name in dir(inst):
                spec = get_route_spec(getattr(type(inst), name, None))
                if spec is None or spec.method.lower() != method.lower():
                    continue
                if exact:
                    if spec.path == route:
                        handler = getattr(inst, name)
                        break
                    continue
                matched = _match_path_template(spec.path, route)
                if matched is not None:
                    handler, path_params = getattr(inst, name), matched
                    break
            if handler is not None:
                break
        if handler is None:
            raise ValueError(f"No {method.upper()} route {route!r} on module {module_id!r}.")
        shared = method.lower() == "get"
        ticket = self.runtime.compute_ticket(user_id, patience=None if shared else PATIENCE_S)
        ctx = await self._make_context(
            module_id,
            log_id,
            user_id,
            filter_override=filter_override,
            restrict_event_log=restrict_event_log,
            ticket=ticket,
        )
        return await self._answer(
            handler,
            ctx,
            ticket,
            {**(params or {}), **path_params},
            shared=shared,
            restricted=restrict_event_log,
        )

    def _uses_worker_execution(self, module_id: str) -> bool:
        """Whether *module_id* is an in-process module that opted into per-job
        worker execution (`dependencies.python.execution: worker`) - so its jobs
        run in a killable child rather than the uncancellable thread pool."""
        lm = self.loaded.get(module_id)
        if lm is None or is_sandboxed(lm.discovered.folder):
            return False
        py = lm.manifest.dependencies.python
        if get_settings().dev_force_thread:
            # Lite dev: keep jobs in the API process so debugger breakpoints bind.
            return False
        return py.isolation == "in_process" and getattr(py, "execution", "thread") == "worker"

    async def require_usable(self, module_id: str, user_id: str) -> None:
        """404 for an uploaded module the user has not installed.

        Repository modules skip this: a viewer of a shared dashboard calls their routes
        without owning them. An upload is unreviewed code, private until approved."""
        loaded = self.loaded.get(module_id)
        if (
            loaded is not None
            and is_sandboxed(loaded.discovered.folder)
            and not await self._user_owns(user_id, module_id)
        ):
            raise HTTPException(status_code=404, detail=f"Module {module_id!r} is not loaded.")

    async def _require_own_log(self, module_id: str, log_id: str, user_id: str) -> None:
        """Refuse a route that changes something about a log to everyone but its owner.

        A shared dashboard lets a viewer read a module's results from the owner's folder
        (``_make_context``), and the same context would let a handler write there."""
        async with get_sessionmaker()() as session:
            row = await session.get(EventLog, log_id)
            if row is not None and row.deleted_at is None and row.user_id == user_id:
                return
            if await user_can_access_log_module(session, log_id, user_id, module_id):
                raise HTTPException(
                    status_code=403,
                    detail="This dashboard is shared with you for viewing. Only the owner "
                    "of the event log can change it or start an analysis on it.",
                )
        raise HTTPException(status_code=404, detail="Event log not found.")

    async def _user_owns(self, user_id: str, module_id: str) -> bool:
        """Whether *user_id* has *module_id* installed.

        Gate for the process-global event bus: a module subscribes once at
        load time but must only fire for events belonging to users who
        installed it. Failures fall closed (treat as not-owned) so a transient
        DB error never leaks one tenant's event into another's module.
        """
        try:
            sm = get_sessionmaker()
            async with sm() as session:
                return await user_owns_module(session, user_id, module_id)
        except Exception:
            log.exception("modules.ownership_check_failed", module_id=module_id)
            return False

    def _offload_meta(self, module_id: str) -> tuple[str, str, str] | None:
        """`(folder, site_packages, module_file)` a worker needs to import this
        module by path for `ctx.run_in_process`; None for an unknown module."""
        if module_id in self._offload_meta_cache:
            return self._offload_meta_cache[module_id]
        lm = self.loaded.get(module_id)
        meta: tuple[str, str, str] | None = None
        if lm is not None:
            folder = lm.discovered.folder
            meta = (
                str(folder),
                str(venv_site_packages(folder)),
                str(folder / "module.py"),
            )
        self._offload_meta_cache[module_id] = meta
        return meta

    def _bind_run_in_process(
        self, module_id: str, ticket: ComputeTicket | None = None
    ) -> Callable[..., Awaitable[Any]]:
        """Per-module `ctx.run_in_process`: offload that ships this module's
        import metadata so a spawned/forkserver worker can reach its functions."""
        meta = self._offload_meta(module_id)

        async def _run_in_process(fn: Any, /, *args: Any, **kwargs: Any) -> Any:
            if ticket is not None:
                return await self.runtime.run_offloaded_for(ticket, meta, fn, *args, **kwargs)
            return await self.runtime.run_offloaded(meta, fn, *args, **kwargs)

        return _run_in_process

    async def inherited_config(
        self, session: AsyncSession, module_id: str, user_id: str
    ) -> dict[str, Any]:
        """What a submodule takes over from its parent: the user's per-user values there
        for the settings both have. Empty for any other module."""
        from mate.api.modules.cards import resolve_card_overlays

        loaded = self.loaded.get(module_id)
        parent = self.loaded.get(getattr(loaded, "parent_id", None) or "")
        if loaded is None or parent is None:
            return {}
        row = await session.get(ModuleConfig, (user_id, parent.id))
        saved = dict(row.config_json) if row is not None and row.config_json else {}
        values, _ = await resolve_card_overlays(session, parent.manifest, saved, user_id)
        keys = set((loaded.manifest.config_schema or {}).get("properties") or {})
        return {k: values[k] for k in keys - dataset_keys(loaded.manifest) if k in values}

    async def resolved_config(
        self,
        session: AsyncSession,
        module_id: str,
        user_id: str,
        log: EventLog | None = None,
    ) -> dict[str, Any]:
        """The config a handler sees: the user's ``ModuleConfig`` row (over what a
        submodule inherits from its parent) with every
        admin-locked settings card overlaid (plus the lock sentinels).

        Per-user config is always the base; each admin-locked settings card
        (mate.api.modules.cards) overlays only the config_json slice it owns, so
        locking one card never drops another card's per-user value. A locked model
        card additionally gets the __model_admin_locked__ sentinel so the module's
        /models route renders read-only; a locked AI card the ai sentinel so a
        module's action routes can refuse.

        With ``log``, dataset-scoped keys (thresholds etc.) come from the log, not
        the caller; the card overlays go on top, so an admin lock still wins.
        """
        from mate.api.modules.cards import (
            AI_LOCK_SENTINEL,
            CARD_AI,
            CARD_MODEL,
            MODEL_LOCK_SENTINEL,
            resolve_card_overlays,
        )

        cfg_json = await self.inherited_config(session, module_id, user_id)
        row = await session.get(ModuleConfig, (user_id, module_id))
        if row is not None and row.config_json:
            cfg_json |= row.config_json
        loaded_mod = self.loaded.get(module_id)
        if loaded_mod is not None:
            if log is not None:
                cfg_json = await apply_dataset_config(session, loaded_mod.manifest, log, cfg_json)
            cfg_json, controlled_cards = await resolve_card_overlays(
                session, loaded_mod.manifest, cfg_json, user_id
            )
            if controlled_cards.get(CARD_MODEL):
                cfg_json[MODEL_LOCK_SENTINEL] = True
            if controlled_cards.get(CARD_AI):
                cfg_json[AI_LOCK_SENTINEL] = True
        return config_secrets.opened(loaded_mod.manifest if loaded_mod else None, cfg_json)

    async def _normalised_config(
        self,
        session: AsyncSession,
        module_id: str,
        user_id: str,
        log: EventLog | None = None,
        *,
        fresh: bool = False,
    ) -> dict[str, Any]:
        """The resolved config without lock sentinels and without keys whose value
        equals the manifest's ``config_schema`` default.

        The settings card saves the whole merged dict, so a user who pressed Save
        without changing anything stores the defaults explicitly; that must not
        count as a different config than an empty one.
        """
        from mate.api.modules.cards import AI_LOCK_SENTINEL, MODEL_LOCK_SENTINEL

        defaults: dict[str, Any] = {}
        loaded = self.loaded.get(module_id)
        schema: dict[str, Any] = (loaded.manifest.config_schema or {}) if loaded is not None else {}
        props: object = schema.get("properties")
        if isinstance(props, dict):
            for key, spec in cast("dict[str, object]", props).items():
                if isinstance(spec, dict) and "default" in spec:
                    defaults[key] = cast("dict[str, Any]", spec)["default"]
        resolved = (
            await self.resolved_config_for_fresh_account(session, module_id, user_id)
            if fresh
            else await self.resolved_config(session, module_id, user_id, log)
        )
        return {
            k: v
            for k, v in resolved.items()
            if k not in {MODEL_LOCK_SENTINEL, AI_LOCK_SENTINEL}
            and not (k in defaults and v == defaults[k])
        }

    async def resolved_config_for_fresh_account(
        self, session: AsyncSession, module_id: str, user_id: str
    ) -> dict[str, Any]:
        """What :meth:`resolved_config` gives an account that never saved this
        module's settings: no per-user row, only the admin-locked card overlays
        (e.g. a platform-wide pinned model)."""
        from mate.api.modules.cards import resolve_card_overlays

        loaded_mod = self.loaded.get(module_id)
        if loaded_mod is None:
            return {}
        cfg, _ = await resolve_card_overlays(session, loaded_mod.manifest, {}, user_id)
        return config_secrets.opened(loaded_mod.manifest, cfg)

    async def config_fingerprint(
        self, session: AsyncSession, module_id: str, user_id: str, log: EventLog | None
    ) -> str:
        """sha256 of the normalised config (:meth:`_normalised_config`).

        Stored on a dataset revision (never the config itself - an AI card may
        hold API keys) and compared on use: a student whose config differs from
        the curator's recomputes instead of reading the seeded results.
        """
        cfg = await self._normalised_config(session, module_id, user_id, log)
        return hashlib.sha256(json.dumps(cfg, sort_keys=True, default=str).encode()).hexdigest()

    async def config_is_default(
        self, session: AsyncSession, module_id: str, user_id: str, log: EventLog | None
    ) -> bool:
        """True if the config ``module_id`` runs with on ``log`` equals what an account that
        never changed it gets: the manifest defaults plus any admin-locked values.
        A platform-wide pinned model is part of everyone's config, so it must not
        make the curator's settings count as non-default."""
        return await self._normalised_config(
            session, module_id, user_id, log
        ) == await self._normalised_config(session, module_id, user_id, fresh=True)

    def run_version(self, module_id: str) -> str | None:
        """The version a ``log_module_runs`` row records for ``module_id``.

        The manifest version; in env=dev with a code fingerprint, a code edit makes
        earlier results stale.
        """
        loaded = self.loaded.get(module_id)
        return module_run_version(loaded) if loaded is not None else None

    async def _make_context(
        self,
        module_id: str,
        log_id: str,
        user_id: str,
        *,
        progress: Any | None = None,
        cancellation: Any | None = None,
        filter_override: list[dict[str, Any]] | None = None,
        job_id: str | None = None,
        restrict_event_log: bool = False,
        current_results_only: bool = False,
        is_admin: bool = False,
        ticket: ComputeTicket | None = None,
    ) -> ModuleContext:
        cfg_json: dict[str, Any] = {}
        owned_ids: set[str] = set()
        active_filter: list[dict[str, Any]] | None = None
        log_model: str = "case_centric"
        data_version: DataVersion | None = None
        # Whose data dir the bound log's Parquet is read from. Equals user_id for
        # an owned log; for a log reached through a shared dashboard it becomes
        # the owner's id so path resolution points at the owner's data. This is
        # the single sanctioned cross-account read widening - every other facet
        # of the context (per-user config, owned modules, bus) stays scoped to
        # the requesting user; only the log's dataset-scoped config keys follow
        # the log. See mate.api.sharing.user_can_read_log.
        storage_user_id = user_id
        try:
            sm = get_sessionmaker()
            async with sm() as session:
                # Per-user config is always the base; each admin-locked settings
                # card (mate.api.modules.cards) overlays only the config_json
                # slice it owns, so locking one card never drops another card's
                # per-user value (the old whole-module lock replaced the entire
                # blob and silently dropped the AI/model selection). A locked
                # model card additionally gets the __model_admin_locked__
                # sentinel so the module's /models route renders read-only. Each
                # card resolves defensively inside resolve_card_overlays, so a
                # single failed lookup degrades to the per-user value.
                # The applied Events-tab filter, so a module's view of the log
                # matches what the user committed (see EventLog.active_filter).
                log_row = await session.get(EventLog, log_id) if log_id else None
                log_readable = False
                if log_row is not None:
                    log_model = log_row.log_model
                    data_version = DataVersion.of(log_row)
                    if log_row.active_filter:
                        active_filter = log_row.active_filter
                    log_readable = log_row.user_id == user_id
                    # Not the owner? Only a shared dashboard bound to this
                    # log grants read; then read from the owner's dir.
                    if not log_readable and await user_can_read_log_module(
                        session, log_id, user_id, module_id
                    ):
                        storage_user_id = log_row.user_id
                        log_readable = True
                # Dataset-scoped keys come from a log the caller may read only.
                cfg_json = await self.resolved_config(
                    session, module_id, user_id, log_row if log_readable else None
                )
                # Modules this user has installed - scopes ctx.registry so
                # cross-module RPC can only reach the user's own modules.
                owned_ids = await user_module_ids(session, user_id)
        except Exception:
            cfg_json = {}

        running = self.loaded.get(module_id)
        settings = recorded_settings(running.manifest, cfg_json) if running is not None else None

        # Dataset takedown + egress gate. Outside the try above on purpose: that
        # block swallows every exception, and a withdrawn dataset must stop module
        # routes, @job handlers, shared-dashboard reads and AI guidance alike (none
        # of them pass through get_owned_event_log). No query for ordinary logs.
        if log_id:
            async with get_sessionmaker()() as gate_session:
                gate_row = await gate_session.get(EventLog, log_id)
                # Own, or granted by a share (storage_user_id moved to the owner). A
                # foreign log answers like one that does not exist, whatever the
                # handler does with it: its filter and settings are in the context
                # too, and a 410 would disclose that a withdrawn copy exists.
                if gate_row is None or gate_row.user_id not in (user_id, storage_user_id):
                    raise HTTPException(status_code=404, detail="Event log not found.")
                if gate_row.dataset_revision_id is not None:
                    await ensure_log_usable(gate_session, gate_row)
                    gate_mod = self.loaded.get(module_id)
                    ai = gate_mod.manifest.ai_models if gate_mod is not None else None
                    if ai is not None and (ai.llm is not None or ai.embedding is not None):
                        # A module with an AI card sends the log's data to an
                        # external provider - refuse it on a no-egress dataset.
                        await ensure_external_ai_allowed(gate_session, gate_row)

        # workdir is per-invocation; for v1 we use a temp dir scoped to the
        # process. A future enhancement: clean up after the call returns
        # (would need a context manager around the handler).
        workdir = Path(tempfile.mkdtemp(prefix=f"ff-mod-{module_id}-"))

        # A dashboard's ephemeral filter *replaces* the committed Events-tab
        # filter for this one request - the dashboard scopes its own dataset
        # from the raw log without mutating EventLog.active_filter.
        #
        # That also means it must NOT share the module's result cache: a cached
        # endpoint (e.g. performance's `kpis`) keys only on (log_id, module_id)
        # and judges freshness by the parquet mtime, which an ephemeral filter
        # never changes - so without a per-filter cache namespace it would serve
        # the *unfiltered* result and the dashboard filter would appear to do
        # nothing. Give each distinct ephemeral filter its own cache variant.
        cache_variant: str | None = None
        if filter_override is not None:
            active_filter = filter_override
            cache_variant = filter_variant(filter_override)

        # The sanctioned cross-log accessor (ctx.open_event_log). Modules that
        # compare logs need a *second* EventLogAccess; minting it here keeps the
        # tenant-isolation invariant in one place - we refuse any log the caller
        # doesn't own. The returned view mirrors the primary one: same user, the
        # target log's own committed Events-tab filter.
        #
        # An explicit `filters` list REPLACES that committed filter for this
        # view only - the same precedence the dashboard's ephemeral filter has
        # (`filter_override` above), and the mechanism behind an A/B comparison
        # of two *differently filtered* views of the same log. `[]` means "raw
        # log, ignore the committed filter"; `None` keeps the committed one.
        async def _open_event_log(
            other_log_id: str, filters: list[dict[str, Any]] | None = None
        ) -> EventLogAccess:
            sm_ = get_sessionmaker()
            async with sm_() as session:
                other = await session.get(EventLog, other_log_id)
                withdrawn = False
                if other is not None and other.dataset_revision_id is not None:
                    try:
                        await ensure_log_usable(session, other)
                    except HTTPException:
                        withdrawn = True
            if other is None or other.user_id != user_id or withdrawn:
                # Same response whether missing, another tenant's or withdrawn
                # (a disabled dataset) - never confirm what the caller can't read.
                raise PermissionError(f"Event log {other_log_id} not found.")
            if other.log_model == "object_centric":
                raise ValueError(
                    f"Event log {other_log_id} is object-centric; "
                    "open_event_log only serves case-centric logs."
                )
            applied = (other.active_filter or None) if filters is None else (filters or None)
            return EventLogAccess(other_log_id, user_id, applied, ticket=ticket)

        # Object-centric (OCEL) logs bind `object_log` and leave `event_log`
        # unbound; case-centric logs do the opposite. A module only ever runs
        # against the model it declares (availability gating), so it reaches for
        # exactly one of the two.
        object_centric = bool(log_id) and log_model == "object_centric"
        # AI/assistant callers pass restrict_event_log=True: the module keeps its
        # cache (its own precomputed outputs) but every raw event-log accessor
        # raises, so a guidance_payload() cannot exfiltrate XES/parquet rows into
        # an LLM prompt - no matter what it tries to read. object_log is denied the
        # same way for object-centric logs. Results from before a data change do not
        # exist for them.
        if restrict_event_log:
            event_log_access: Any = _RestrictedEventLog()
            object_log_access: Any = None
        elif object_centric:
            event_log_access = _UnboundEventLog()
            object_log_access = ObjectCentricLogAccess(log_id, storage_user_id, ticket=ticket)
        elif log_id:
            event_log_access = EventLogAccess(log_id, storage_user_id, active_filter, ticket=ticket)
            object_log_access = None
        else:
            event_log_access = _UnboundEventLog()
            object_log_access = None
        return ModuleContext(
            log_id=log_id,
            module_id=module_id,
            user_id=user_id,
            event_log=event_log_access,  # type: ignore[arg-type]
            object_log=object_log_access,  # type: ignore[arg-type]
            bus=_SdkBusAdapter(self.bus, user_id, log_id),  # type: ignore[arg-type]
            registry=_UserScopedRegistry(self.registry, frozenset(owned_ids)),  # type: ignore[arg-type]
            cache=(  # type: ignore[arg-type]
                # storage_user_id (not user_id): a shared dashboard's viewer must
                # land on the *owner's* result cache, same as event_log/object_log
                # above - the owner's precompute already wrote there. Keying on the
                # viewer's own id instead pointed at an always-empty directory, so
                # every card on a shared dashboard read as uncomputed for anyone
                # but the owner.
                ResultCache(
                    log_id,
                    self.cache_owner(module_id),
                    storage_user_id,
                    variant=cache_variant,
                    data_version=data_version,
                    current_only=current_results_only or restrict_event_log,
                    module_version=self.run_version(self.cache_owner(module_id)),
                    settings=settings,
                    software=running.software if running is not None else None,
                    submodule=(
                        {"id": module_id, "version": self.run_version(module_id) or ""}
                        if self.cache_owner(module_id) != module_id
                        else None
                    ),
                )
                if log_id
                else _UnboundCache()
            ),
            config=_ModuleConfigAdapter(cfg_json),
            progress=progress or _NoopProgress(),
            cancellation=cancellation or _NOOP_CANCELLATION,  # type: ignore[arg-type]
            is_admin=is_admin,
            logger=_BusForwardingLogger(  # type: ignore[arg-type]
                log.bind(module_id=module_id, log_id=log_id, user_id=user_id),
                self.bus,
                module_id,
                user_id,
                job_id,
            ),
            workdir=workdir,
            run_in_process=self._bind_run_in_process(module_id, ticket),  # type: ignore[arg-type]
            open_event_log=_open_event_log,  # type: ignore[arg-type]
            refresh_submodules=lambda: self.refresh_submodules(module_id, user_id),
        )


def _log_problem(ctx: ModuleContext, manifest: Manifest, exc: Exception) -> str | None:
    """Why a handler that failed had no usable log: none was named, or one of the other
    kind. ``None`` when the log is not the reason."""
    # `ctx.object_log` is None then, so there is nothing that could remember the access.
    no_objects = (
        manifest.requirements.event_log.log_model == "object_centric"
        and ctx.object_log is None
        and "NoneType" in str(exc)
    )
    if not ctx.log_id:
        unbound = (ctx.event_log, ctx.cache)
        if no_objects or any(getattr(part, "touched", False) for part in unbound):
            return "This route needs a log: add ?log_id=<id>."
        return None
    if getattr(ctx.event_log, "touched", False):
        return f"{manifest.name} needs a case-centric log. This one is object-centric."
    if no_objects:
        return f"{manifest.name} needs an object-centric log. This one is case-centric."
    return None


class _UnboundEventLog:
    """Placeholder used when a route handler isn't scoped to a specific log. Remembers
    that the handler asked for one (``_log_problem``)."""

    touched = False

    def _refuse(self) -> NoReturn:
        self.touched = True
        raise RuntimeError("This handler isn't scoped to a log_id.")

    async def __aenter__(self):
        self._refuse()

    async def __aexit__(self, *exc):
        return None

    async def pandas(self, *_, **__):  # type: ignore[no-untyped-def]
        self._refuse()

    async def polars(self):
        self._refuse()

    async def pm4py(self):
        self._refuse()

    async def duckdb_fetch(self, *_, **__):
        self._refuse()

    async def materialize_parquet(self):
        self._refuse()


class _RestrictedEventLog:
    """Event-log stand-in for AI/assistant contexts: every raw-data accessor
    raises. MATE AI may only see module *outputs* (``ctx.cache``) and curated
    aggregate metadata - never the underlying XES/parquet rows. Wired by
    ``_make_context(..., restrict_event_log=True)`` so a module's
    ``guidance_payload`` cannot leak raw events into an LLM prompt.
    """

    _MSG = (
        "Event-log data is not accessible here: MATE AI only receives module "
        "outputs and aggregate metadata, never raw event rows."
    )

    async def __aenter__(self):  # type: ignore[no-untyped-def]
        raise PermissionError(self._MSG)

    async def __aexit__(self, *exc):  # type: ignore[no-untyped-def]
        return None

    async def pandas(self, *_, **__):  # type: ignore[no-untyped-def]
        raise PermissionError(self._MSG)

    async def polars(self):  # type: ignore[no-untyped-def]
        raise PermissionError(self._MSG)

    async def pm4py(self):  # type: ignore[no-untyped-def]
        raise PermissionError(self._MSG)

    async def duckdb_fetch(self, *_, **__):  # type: ignore[no-untyped-def]
        raise PermissionError(self._MSG)

    async def materialize_parquet(self):  # type: ignore[no-untyped-def]
        raise PermissionError(self._MSG)

    @property
    def events_path(self):  # type: ignore[no-untyped-def]
        raise PermissionError(self._MSG)

    @property
    def cases_path(self):  # type: ignore[no-untyped-def]
        raise PermissionError(self._MSG)

    @property
    def active_filter(self):  # type: ignore[no-untyped-def]
        raise PermissionError(self._MSG)

    def __getattr__(self, name: str):  # type: ignore[no-untyped-def]
        # Catch-all so any other / future reader a module reaches for is denied
        # too (dunders skip __getattr__, so context-manager use still hits the
        # explicit __aenter__ above).
        raise PermissionError(self._MSG)


class _UnboundCache:
    touched = False

    async def get(self, *_):
        return None

    async def set(self, *_):
        self.touched = True
        raise RuntimeError("This handler isn't scoped to a log_id.")

    async def exists(self, *_):
        return False

    async def is_current(self, *_: object, **__: object):
        return False

    async def delete(self, *_):
        return None


_loader: ModuleLoader | None = None


def get_module_loader() -> ModuleLoader:
    if _loader is None:
        raise HTTPException(
            status_code=503,
            detail="Module loader not initialised - startup did not run.",
        )
    return _loader


def set_module_loader(loader: ModuleLoader | None) -> None:
    global _loader
    _loader = loader
