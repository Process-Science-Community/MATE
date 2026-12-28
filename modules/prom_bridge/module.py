"""ProM Bridge - run ProM 6 plugins on a MATE event log, results in MATE's UI.

ProM (https://promtools.org) is the reference toolkit of process mining: its
plugins are Java, need Java 8 and are mostly written for ProM's Swing UI. They
run in the ``mate-prom`` sidecar (``server/``: ProM booted headlessly behind a
small HTTP API, one container, see ``modules/SIDECAR_SERVICES.md``). This
module is only the client.

Flow of a run
    1. The MATE log is written as XES and imported into the user's ProM
       *session* (one per user and log, an unguessable id kept in ctx.cache).
    2. The chosen plugin variant runs with its inputs: the log, earlier results
       (kept in the session, so a process tree can feed a later conversion), and
       settings from the form.
    3. Every result comes back with a ready-to-draw view; logs and Petri nets
       also as XES / PNML, stored in ctx.cache for download and for re-import
       when the sidecar lost the session (restart, idle expiry).

Isolation
    One sidecar serves every user. Sessions are in memory only, expire when
    idle, are addressed by ids the browser never sees, and are wiped when the
    log's data changes (the module cache is cleared, so a new session starts).
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import os
import re
import shutil
import tempfile
import time
import uuid
from collections.abc import Coroutine
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from weakref import WeakValueDictionary

import httpx
from fastapi import HTTPException, UploadFile
from fastapi.responses import Response
from pydantic import BaseModel, Field

from mate.sdk import Module, ModuleContext, job, route

DEFAULT_URL = "http://localhost:8095"
ENV_URL = "MATE_PROM_URL"
ENV_TOKEN = "MATE_PROM_TOKEN"

MAX_STORED_FILE_BYTES = 64 * 1024 * 1024
MAX_RUNS_KEPT = 50
MAX_DOT_BYTES = 2 * 1024 * 1024
MAX_EXTENSION_BYTES = 200 * 1024 * 1024

# One writer of a run index at a time.
_index_lock = asyncio.Lock()
# Per user and log: one session, and one import of the log into it.
_session_locks: WeakValueDictionary[str, asyncio.Lock] = WeakValueDictionary()
# Runs whose job is alive in this process. A stored "running" that is not here was cut off.
_active: set[str] = set()
INTERRUPTED = "MATE was restarted before this run finished. Run it again."


# --------------------------------------------------------------------------
# Connection
# --------------------------------------------------------------------------


@dataclass(frozen=True)
class Settings:
    url: str
    token: str


def resolve_settings(config: Any, env: Any = None, *, is_admin: bool = True) -> Settings:
    """Module config -> MATE_PROM_* environment -> local default.

    Module settings are per user. Where the operator names the engine (MATE_PROM_URL, always
    in Docker), only an administrator's own URL counts, so nobody else can point the server at
    an address of their choice. The operator's token never goes to another URL.
    """
    cfg = config or {}
    e = os.environ if env is None else env
    env_url = str(e.get(ENV_URL) or "").strip()
    if env_url and not is_admin:
        cfg = {}
    own_url = str(cfg.get("prom_url") or "").strip().rstrip("/")
    platform_url = (env_url or DEFAULT_URL).rstrip("/")
    token = str(cfg.get("token") or "").strip()
    if not token and own_url in ("", platform_url):
        token = str(e.get(ENV_TOKEN) or "").strip()
    return Settings(url=own_url or platform_url, token=token)


class ProMError(Exception):
    def __init__(self, message: str, status: int = 502, trace: str | None = None) -> None:
        super().__init__(message)
        self.status = status
        self.trace = trace


class ProMClient:
    """Thin async client of the mate-prom HTTP API (server/.../Server.java)."""

    def __init__(
        self, settings: Settings, transport: httpx.AsyncBaseTransport | None = None
    ) -> None:
        self.settings = settings
        headers = {"X-Mate-Prom-Token": settings.token} if settings.token else {}
        self._client = httpx.AsyncClient(
            base_url=settings.url, headers=headers, transport=transport, timeout=60.0
        )

    async def __aenter__(self) -> ProMClient:
        return self

    async def __aexit__(self, *exc: object) -> None:
        await self._client.aclose()

    async def _request(self, method: str, path: str, **kw: Any) -> httpx.Response:
        try:
            res = await self._client.request(method, path, **kw)
        except httpx.TimeoutException as exc:
            raise ProMError("The ProM engine did not answer in time.", 504) from exc
        except (httpx.RemoteProtocolError, httpx.ReadError) as exc:
            raise ProMError(
                "The ProM engine stopped while it worked on this. It starts again by itself. If it "
                "happens again with this plugin, the log or the model may need more memory than the "
                "engine has.",
                503,
            ) from exc
        except httpx.HTTPError as exc:
            raise ProMError(f"The ProM engine is not reachable. {START_HINT}", 503) from exc
        if res.status_code >= 400:
            try:
                body = res.json()
            except ValueError:
                body = {"error": res.text[:500]}
            message = body.get("error") or f"ProM engine error {res.status_code}"
            if res.status_code == 401:
                message = "The ProM engine rejected the access token (module setting 'Access token' / MATE_PROM_TOKEN)."
            raise ProMError(message, res.status_code, body.get("trace"))
        return res

    async def health(self) -> dict[str, Any]:
        return (await self._request("GET", "/health", timeout=5.0)).json()

    async def plugins(self) -> dict[str, Any]:
        return (await self._request("GET", "/plugins")).json()

    async def import_object(self, sid: str, kind: str, name: str, data: bytes) -> dict[str, Any]:
        res = await self._request(
            "POST",
            f"/sessions/{sid}/objects",
            params={"kind": kind, "name": name},
            content=data,
            headers={"Content-Type": "application/octet-stream"},
            timeout=600.0,
        )
        return res.json()

    async def object_exists(self, sid: str, key: str) -> bool:
        try:
            await self._request("GET", f"/sessions/{sid}/objects/{key}", timeout=10.0)
        except ProMError as exc:
            if exc.status == 404:
                return False
            raise
        return True

    async def run(
        self, sid: str, run_id: str, variant: str, inputs: list[dict], timeout_s: float
    ) -> dict[str, Any]:
        body = {
            "run_id": run_id,
            "variant": variant,
            "inputs": inputs,
            "timeout_seconds": int(timeout_s),
        }
        res = await self._request("POST", f"/sessions/{sid}/run", json=body, timeout=timeout_s + 60)
        return res.json()

    async def cancel(self, sid: str, run_id: str) -> None:
        await self._request("POST", f"/sessions/{sid}/cancel", params={"run": run_id}, timeout=10.0)

    async def export(self, sid: str, run_id: str, key: str) -> bytes:
        res = await self._request(
            "GET", f"/sessions/{sid}/objects/{key}/export", params={"run": run_id}, timeout=600.0
        )
        return res.content

    async def delete_object(self, sid: str, key: str) -> None:
        await self._request("DELETE", f"/sessions/{sid}/objects/{key}", timeout=10.0)

    async def extensions(self) -> dict[str, Any]:
        return (await self._request("GET", "/extensions", timeout=10.0)).json()

    async def install_extension(self, name: str, data: bytes) -> dict[str, Any]:
        res = await self._request(
            "PUT",
            f"/extensions/{name}",
            content=data,
            headers={"Content-Type": "application/octet-stream"},
            timeout=300.0,
        )
        return res.json()

    async def remove_extension(self, name: str) -> dict[str, Any]:
        return (await self._request("DELETE", f"/extensions/{name}", timeout=10.0)).json()

    async def restart(self) -> dict[str, Any]:
        return (await self._request("POST", "/restart", timeout=10.0)).json()


START_HINT = (
    "Start the ProM sidecar: COMPOSE_PROFILES=prom with docker compose, or "
    "modules/prom_bridge/server/run-local.sh for host-mode development."
)


def client_for(ctx: ModuleContext) -> ProMClient:
    return ProMClient(resolve_settings(ctx.config, is_admin=ctx.is_admin))


# --------------------------------------------------------------------------
# Catalog
# --------------------------------------------------------------------------

GROUPS: list[tuple[str, tuple[str, ...]]] = [
    ("Conformance", ("replay", "conformance", "align", "fitness", "precision")),
    ("Discovery", ("mine", "miner", "discover")),
    ("Organisational", ("social", "organi", "resource")),
    ("Event log", ("log", "filter", "trace", "abstraction", "attribute", "merge")),
    (
        "Model conversion",
        ("convert", "reduce", "pack", "simplify", "undouble", "remove", "expand", "create"),
    ),
]


def group_of(plugin: dict[str, Any]) -> str:
    if plugin.get("adapter"):
        return "Recommended"
    name = plugin["name"].lower()
    for group, words in GROUPS:
        if any(w in name for w in words):
            return group
    return "Other"


_catalog: dict[str, Any] = {}


async def catalog(client: ProMClient) -> dict[str, Any]:
    """The sidecar's plugin catalog, grouped; refetched when the sidecar's catalog changes."""
    health = await client.health()
    if (
        _catalog.get("hash") != health.get("catalog_hash")
        or _catalog.get("url") != client.settings.url
    ):
        raw = await client.plugins()
        plugins = []
        for p in raw["plugins"]:
            plugins.append({**p, "group": group_of(p)})
        order = [
            "Recommended",
            "Discovery",
            "Conformance",
            "Organisational",
            "Event log",
            "Model conversion",
            "Other",
        ]
        plugins.sort(key=lambda p: (order.index(p["group"]), p["name"].lower()))
        _catalog.update(
            hash=health.get("catalog_hash"), url=client.settings.url, value={"plugins": plugins}
        )
    return _catalog["value"]


def find_variant(cat: dict[str, Any], variant_id: str) -> tuple[dict, dict]:
    for p in cat["plugins"]:
        for v in p["variants"]:
            if v["id"] == variant_id:
                return p, v
    raise HTTPException(404, "This ProM plugin is not installed in the ProM engine.")


# --------------------------------------------------------------------------
# Request models
# --------------------------------------------------------------------------


class InputValue(BaseModel):
    """One plugin parameter: the MATE log, an earlier result, or a setting value."""

    source: str = Field(pattern="^(log|result|value)$")
    ref: str | None = None  # "<run_id>:<output index>" for source=result
    value: Any = None


class RunRequest(BaseModel):
    variant: str
    inputs: list[InputValue] = Field(default_factory=list)


# --------------------------------------------------------------------------
# Module
# --------------------------------------------------------------------------


class ProMBridge(Module):
    id = "prom_bridge"

    @route.get("/health")
    async def health(self, ctx: ModuleContext) -> dict[str, Any]:
        settings = resolve_settings(ctx.config, is_admin=ctx.is_admin)
        out: dict[str, Any] = {"url": settings.url if ctx.is_admin else None}
        async with ProMClient(settings) as client:
            try:
                h = await client.health()
            except ProMError as exc:
                status = "auth-failed" if exc.status == 401 else "unreachable"
                return {**out, "status": status, "detail": str(exc), "is_admin": ctx.is_admin}
        return {
            **out,
            "status": "ok",
            "is_admin": ctx.is_admin,
            "plugins": h.get("plugins"),
            "variants": h.get("runnable_variants"),
            "java": h.get("java"),
            "catalog_hash": h.get("catalog_hash"),
        }

    # Plugin jars (administrators only). A jar is arbitrary Java code that runs
    # in the engine with every user's data, so only admins may add one; it
    # loads at the engine's next start (POST /restart).
    @route.get("/extensions")
    async def extensions(self, ctx: ModuleContext) -> dict[str, Any]:
        _require_admin(ctx)
        async with client_for(ctx) as client:
            try:
                return await client.extensions()
            except ProMError as exc:
                raise _http(exc) from exc

    @route.post("/extensions")
    async def install_extension(self, ctx: ModuleContext, file: UploadFile) -> dict[str, Any]:
        _require_admin(ctx)
        name = Path(file.filename or "").name
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._+-]{0,120}\.(jar|zip)", name):
            raise HTTPException(
                400, "Upload a .jar or .zip whose name has only letters, digits and . _ + -"
            )
        data = await file.read(MAX_EXTENSION_BYTES + 1)
        if len(data) > MAX_EXTENSION_BYTES:
            raise HTTPException(413, "The file is larger than 200 MB.")
        async with client_for(ctx) as client:
            try:
                out = await client.install_extension(name, data)
            except ProMError as exc:
                raise _http(exc) from exc
        ctx.logger.info("prom.extension_installed", file=name, jars=out.get("installed"))
        return out

    @route.delete("/extensions/{name}")
    async def remove_extension(self, ctx: ModuleContext, name: str) -> dict[str, Any]:
        _require_admin(ctx)
        async with client_for(ctx) as client:
            try:
                out = await client.remove_extension(name)
            except ProMError as exc:
                raise _http(exc) from exc
        ctx.logger.info("prom.extension_removed", file=name)
        return out

    @route.post("/restart")
    async def restart(self, ctx: ModuleContext) -> dict[str, Any]:
        """Restart the engine so it loads changed jars. Sessions are lost; runs re-import their inputs."""
        _require_admin(ctx)
        async with client_for(ctx) as client:
            try:
                out = await client.restart()
            except ProMError as exc:
                raise _http(exc) from exc
        ctx.logger.info("prom.engine_restart")
        return out

    @route.get("/plugins")
    async def plugins(self, ctx: ModuleContext) -> dict[str, Any]:
        async with client_for(ctx) as client:
            try:
                return await catalog(client)
            except ProMError as exc:
                raise _http(exc) from exc

    @route.get("/runs")
    async def runs(self, ctx: ModuleContext) -> dict[str, Any]:
        return {"runs": await _stored_runs(ctx)}

    @route.get("/runs/{run_id}")
    async def run_detail(self, ctx: ModuleContext, run_id: str) -> dict[str, Any]:
        key = f"run:{_safe(run_id)}"
        run = await ctx.cache.get(key) if await _on_current_data(ctx, key) else None
        if run is None:  # still running, or cut off: only the list knows it
            run = next((r for r in await _stored_runs(ctx) if r["id"] == run_id), None)
        if run is None:
            raise HTTPException(404, "Run not found (it is cleared when the log's data changes).")
        # Engine object keys stay server-side.
        return {
            "inputs": [],
            "trace": None,
            **run,
            "outputs": [{k: v for k, v in o.items() if k != "key"} for o in run.get("outputs", [])],
        }

    @route.delete("/runs/{run_id}")
    async def delete_run(self, ctx: ModuleContext, run_id: str) -> dict[str, Any]:
        run_id = _safe(run_id)
        await _forget_run(ctx, run_id)
        async with _index_lock:
            runs = [r for r in await _stored_runs(ctx) if r["id"] != run_id]
            await _store_runs(ctx, runs)
        return {"deleted": run_id}

    @route.get("/runs/{run_id}/outputs/{index}/download")
    async def download(self, ctx: ModuleContext, run_id: str, index: int) -> Response:
        run = await ctx.cache.get(f"run:{_safe(run_id)}")
        if run is None or not 0 <= index < len(run["outputs"]):
            raise HTTPException(404, "Output not found.")
        out = run["outputs"][index]
        data = await ctx.cache.get(f"file:{_safe(run_id)}:{index}")
        if data is None:
            raise HTTPException(404, "This result has no file, or it was too large to keep.")
        name = (
            re.sub(r"[^A-Za-z0-9._-]+", "_", f"{run['plugin_label']}-{out['label']}")
            + out["export_suffix"]
        )
        return Response(
            base64.b64decode(data),
            media_type="application/octet-stream",
            headers={"Content-Disposition": f'attachment; filename="{name}"'},
        )

    @route.post("/run")
    @job(progress=True, long=True, title="ProM plugin run", cancellable=True)
    async def run(self, ctx: ModuleContext, body: RunRequest) -> dict[str, Any]:
        run_id = _safe(str(getattr(ctx, "_ff_job_id", "") or f"r{int(time.time() * 1000)}"))
        async with client_for(ctx) as client:
            try:
                plugin, variant = find_variant(await catalog(client), body.variant)
            except (ProMError, HTTPException) as exc:
                raise RuntimeError(_failure(ctx, exc)) from exc
            summary = {
                "id": run_id,
                "variant": variant["id"],
                "plugin_label": plugin["name"],
                "variant_label": variant["label"],
                "created_at": time.time(),
                "status": "running",
                "outputs": [],
                "error": None,
            }
            _active.add(run_id)
            started = time.monotonic()
            try:
                await _upsert_summary(ctx, summary)
                sid = await _session(ctx)
                inputs = await _prepare_inputs(ctx, client, sid, variant, body.inputs)
                await ctx.progress.update(0.3, f"Running {plugin['name']} in ProM")
                timeout = float(ctx.config.get("run_timeout_minutes", 25)) * 60
                call = client.run(sid, run_id, variant["id"], inputs, timeout)
                res = await _cancellable(ctx, client, sid, run_id, call)
                await ctx.progress.update(0.9, "Storing results")
                outputs = await _store_outputs(ctx, client, sid, run_id, res["outputs"])
            except BaseException as exc:  # a cancel is one, and must not leave "running" behind
                message = _failure(ctx, exc)
                trace = exc.trace if isinstance(exc, ProMError) else None
                ctx.logger.warning("prom.run_failed", plugin=plugin["name"], error=message)
                summary.update(status="failed", error=message, stopped=ctx.is_cancelled())
                await ctx.cache.set(
                    f"run:{run_id}", {**summary, "inputs": _jsonable(body.inputs), "trace": trace}
                )
                await _upsert_summary(ctx, summary)
                if isinstance(exc, ProMError | HTTPException):
                    raise RuntimeError(message) from exc
                raise
            finally:
                _active.discard(run_id)
        summary.update(
            status="done",
            seconds=res.get("seconds"),
            outputs=[{k: o[k] for k in ("label", "kind", "types", "java_type")} for o in outputs],
        )
        await ctx.cache.set(
            f"run:{run_id}",
            {
                **summary,
                "inputs": _jsonable(body.inputs),
                "outputs": outputs,
            },
        )
        await _upsert_summary(ctx, summary)
        ctx.logger.info(
            "prom.run_done",
            plugin=plugin["name"],
            seconds=round(time.monotonic() - started, 1),
            outputs=len(outputs),
        )
        await ctx.progress.update(1.0, "Done")
        return {"run_id": run_id}


# --------------------------------------------------------------------------
# Run steps
# --------------------------------------------------------------------------


def _failure(ctx: ModuleContext, exc: BaseException) -> str:
    if ctx.is_cancelled():
        return "The run was cancelled."
    if isinstance(exc, HTTPException):
        return str(exc.detail)
    if isinstance(exc, Exception):
        return str(exc) or type(exc).__name__
    return INTERRUPTED  # the server is shutting down


def _session_lock(ctx: ModuleContext) -> asyncio.Lock:
    return _session_locks.setdefault(f"{ctx.user_id}:{ctx.log_id}", asyncio.Lock())


async def _session(ctx: ModuleContext) -> str:
    """The ProM session of this user and log. The log's data changed: a new one, as the old
    one holds the earlier data (the engine drops it when idle)."""
    async with _session_lock(ctx):
        if await _on_current_data(ctx, "session"):
            return await ctx.cache.get("session")
        sid = uuid.uuid4().hex
        await ctx.cache.set("session", sid)
        return sid


async def _prepare_inputs(
    ctx: ModuleContext, client: ProMClient, sid: str, variant: dict, given: list[InputValue]
) -> list[dict[str, Any]]:
    params = variant["params"]
    if len(given) != len(params):
        raise HTTPException(400, f"The plugin takes {len(params)} parameters, got {len(given)}.")
    out: list[dict[str, Any]] = []
    for param, inp in zip(params, given, strict=True):
        label = param["name"]
        role = param["role"]
        if role == "setting":
            out.append({"value": inp.value})
            continue
        if inp.source == "log":
            if "log" not in param.get("kinds", []):
                raise HTTPException(400, f"{label!r} does not take an event log.")
            await ctx.progress.update(0.1, "Handing the event log to ProM")
            out.append({"key": await _log_key(ctx, client, sid)})
        elif inp.source == "result" and inp.ref:
            out.append({"key": await _result_key(ctx, client, sid, param, inp.ref)})
        else:
            raise HTTPException(400, f"{label!r} needs the event log or an earlier result.")
    return out


async def _log_key(ctx: ModuleContext, client: ProMClient, sid: str) -> str:
    async with _session_lock(ctx):
        key = await ctx.cache.get("log_key")
        if key and await client.object_exists(sid, key):
            return key
        with tempfile.TemporaryDirectory(prefix="prom-log-") as tmp:
            path = Path(tmp) / "log.xes"
            await write_xes(ctx, path)
            data = await asyncio.to_thread(path.read_bytes)
        res = await client.import_object(sid, "log", "log.xes", data)
        await ctx.cache.set("log_key", res["key"])
        return res["key"]


async def write_xes(ctx: ModuleContext, path: Path) -> None:
    """The current (filtered) MATE log as an XES file."""
    if ctx.event_log is None:
        raise HTTPException(400, "ProM plugins need a case-centric event log.")
    async with ctx.event_log as log:
        df = await log.pm4py()

    def _write() -> None:
        import pm4py

        # pm4py's row counters are no data of the log.
        renamed = df.drop(columns=[c for c in df.columns if c.startswith("@@")])
        if "resource" in df.columns and "org:resource" not in df.columns:
            renamed = renamed.rename(columns={"resource": "org:resource"})
        pm4py.write_xes(renamed, str(path), case_id_key="case:concept:name")

    await asyncio.to_thread(_write)


async def _result_key(
    ctx: ModuleContext, client: ProMClient, sid: str, param: dict, ref: str
) -> str:
    run_id, _, idx = ref.partition(":")
    run = await ctx.cache.get(f"run:{_safe(run_id)}")
    if run is None or not idx.isdigit() or int(idx) >= len(run.get("outputs", [])):
        raise HTTPException(400, f"The earlier result {ref!r} no longer exists.")
    out = run["outputs"][int(idx)]
    if not fits(param, out):
        raise HTTPException(400, f"{out['label']!r} does not fit {param['name']!r}.")
    if out.get("key") and await client.object_exists(sid, out["key"]):
        return out["key"]
    # The engine lost it (restart / idle expiry): re-import from the stored file.
    data = await ctx.cache.get(f"file:{_safe(run_id)}:{idx}")
    if data is None:
        raise HTTPException(
            400,
            f"{out['label']!r} is no longer held by the ProM engine (restarted or idle too long). "
            f"Run {run['plugin_label']!r} again.",
        )
    res = await client.import_object(
        sid, out["kind"], f"result{out['export_suffix']}", base64.b64decode(data)
    )
    out["key"] = res["key"]
    await ctx.cache.set(f"run:{_safe(run_id)}", run)
    return res["key"]


def fits(param: dict[str, Any], output: dict[str, Any]) -> bool:
    """Can *output* (an earlier result) be passed as *param*?"""
    if param["role"] == "input" and output.get("kind") in param.get("kinds", []):
        return True
    return param.get("java_type") in (output.get("types") or [])


async def _cancellable[T](
    ctx: ModuleContext, client: ProMClient, sid: str, run_id: str, call: Coroutine[Any, Any, T]
) -> T:
    """Await *call*; when the job ends first, the engine stops working on *run_id* too."""
    task = asyncio.ensure_future(call)
    try:
        while True:
            done, _ = await asyncio.wait({task}, timeout=1.0)
            if done:
                return task.result()
            await ctx.check_cancelled()
    finally:
        if not task.done():  # cancelled, or the server is shutting down
            with contextlib.suppress(ProMError):
                await client.cancel(sid, run_id)
            task.cancel()


async def _store_outputs(
    ctx: ModuleContext, client: ProMClient, sid: str, run_id: str, outputs: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    stored = []
    for n, out in enumerate(outputs):
        out["stored"] = False
        if out.get("export_suffix") and out.get("key"):
            call = client.export(sid, run_id, out["key"])
            try:
                data = await _cancellable(ctx, client, sid, run_id, call)
            except ProMError as exc:
                if exc.status != 504:
                    raise
                data = None  # too large to write in time: the result stays, without a file
            if data is not None:
                if len(data) <= MAX_STORED_FILE_BYTES:
                    await ctx.cache.set(f"file:{run_id}:{n}", base64.b64encode(data).decode())
                    out["stored"] = True
                out["size"] = len(data)
        view = out.get("view") or {}
        if view.get("type") == "dot":
            view["svg"] = await render_dot(view.get("dot") or "")
        stored.append(out)
    return stored


async def render_dot(dot: str) -> str | None:
    """SVG of a Graphviz source, or None when Graphviz is not installed."""
    exe = shutil.which("dot")
    if exe is None or not dot or len(dot) > MAX_DOT_BYTES:
        return None
    proc = await asyncio.create_subprocess_exec(
        exe,
        "-Tsvg",
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL,
    )
    try:
        out, _ = await asyncio.wait_for(proc.communicate(dot.encode()), timeout=30)
    except TimeoutError:
        proc.kill()
        return None
    return out.decode(errors="replace") if proc.returncode == 0 else None


# --------------------------------------------------------------------------
# Helpers
# --------------------------------------------------------------------------


def _require_admin(ctx: ModuleContext) -> None:
    if not ctx.is_admin:
        raise HTTPException(403, "Only an administrator can manage the ProM engine's plugin jars.")


def _http(exc: ProMError) -> HTTPException:
    status = exc.status if exc.status in (400, 401, 404, 409, 413, 422, 503, 504) else 502
    return HTTPException(status, {"message": str(exc), "trace": exc.trace})


def _safe(run_id: str) -> str:
    cleaned = "".join(c for c in run_id if c.isalnum() or c in "-_")
    if not cleaned:
        raise HTTPException(400, "Invalid run id.")
    return cleaned[:64]


def _jsonable(inputs: list[InputValue]) -> list[dict[str, Any]]:
    return [i.model_dump() for i in inputs]


async def _upsert_summary(ctx: ModuleContext, summary: dict[str, Any]) -> None:
    async with _index_lock:
        # shortcut: the lock is per API process; with several API workers two
        # runs finishing in the same instant could drop one summary (its result
        # stays readable by id). Move the index to the database if that happens.
        runs = [r for r in await _stored_runs(ctx) if r["id"] != summary["id"]]
        runs.insert(0, summary)
        for old in runs[MAX_RUNS_KEPT:]:
            await _forget_run(ctx, old["id"])
        await _store_runs(ctx, runs[:MAX_RUNS_KEPT])
        # The data changed during the run and a newer run has started: the cache keeps that
        # one's index, and nothing would ever clear what this run stored.
        if all(r["id"] != summary["id"] for r in await ctx.cache.get("runs") or []):
            await _forget_run(ctx, summary["id"])


async def _on_current_data(ctx: ModuleContext, key: str) -> bool:
    """Whether the entry was made on the log's current data, by any version of the bridge:
    an update must not delete the runs, as nothing computes them again by itself."""
    return await ctx.cache.is_current(key, since="0")


async def _stored_runs(ctx: ModuleContext) -> list[dict[str, Any]]:
    """The runs on the log's current data; a data change clears the ones before it."""
    if not await _on_current_data(ctx, "runs"):
        return []
    return [
        {**r, "status": "failed", "error": INTERRUPTED}
        if r["status"] == "running" and r["id"] not in _active
        else r
        for r in await ctx.cache.get("runs") or []
    ]


async def _store_runs(ctx: ModuleContext, runs: list[dict[str, Any]]) -> None:
    if not await _on_current_data(ctx, "runs"):  # drop what the earlier data's runs left
        kept = {r["id"] for r in runs}
        for old in await ctx.cache.get("runs") or []:
            if old["id"] not in kept:
                await _forget_run(ctx, old["id"])
    await ctx.cache.set("runs", runs)


async def _forget_run(ctx: ModuleContext, run_id: str) -> None:
    run = await ctx.cache.get(f"run:{run_id}")
    outputs = (run or {}).get("outputs", [])
    for n in range(len(outputs)):
        await ctx.cache.delete(f"file:{run_id}:{n}")
    await ctx.cache.delete(f"run:{run_id}")
    sid = await ctx.cache.get("session")
    keys = [o.get("key") for o in outputs if isinstance(o, dict) and o.get("key")]
    if sid and keys:
        try:
            async with client_for(ctx) as client:
                for key in keys:
                    await client.delete_object(sid, key)
        except ProMError:
            pass  # the engine is gone or restarted: nothing left to free
