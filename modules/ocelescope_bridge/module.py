"""Ocelescope Bridge - run any Ocelescope plugin on a MATE object-centric log.

Ocelescope (https://www.ocelescope.org) plugins are Python packages whose
``Plugin`` class exposes ``@plugin_method`` functions: OCEL (and earlier
results) in, Ocelescope resources out. This module runs them unchanged.

Process model
    Plugin code never runs inside the MATE API process. ``runner/run.py`` is
    started per request in the bridge's own venv (``runner/.venv``, Python
    3.13 + ``ocelescope[plugin]``, set up by the *Set up runtime* job). That
    keeps Ocelescope's dependency pins (pm4py, duckdb, polars, ...) away from
    the platform's, and a crashing or leaking plugin only takes its own
    process down.

Plugins
    Installed by the operator: a plugin ``.zip`` (as ``ocelescope build``
    produces it) or an unpacked plugin package in the plugin directory
    (``MATE_OCELESCOPE_PLUGIN_DIR``, default ``modules/ocelescope_bridge/plugins``).
    Only administrators install one (``POST /plugins``): a plugin is arbitrary
    code that runs with the server's file access.

Modules
    Every installed plugin is a MATE module of its own (``PluginModule``, brought
    along through ``Module.submodules``): own tile, page, settings and guide. The
    bridge's page only manages the runtime and the plugins.

Results
    Each run is stored in ``ctx.cache`` (per user and log) with its views and
    the exchange files of its outputs, so a later method can take an earlier
    result as input (Ocelescope's resource chaining) and an OCEL output can be
    downloaded as OCEL 2.0 SQLite. A data change of the log clears them like
    any other module result.
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import hashlib
import json
import os
import re
import shutil
import signal
import sys
import tempfile
import time
import zipfile
from pathlib import Path
from typing import Any

from fastapi import HTTPException, UploadFile
from fastapi.responses import Response
from pydantic import BaseModel, Field

from mate.sdk import Module, ModuleContext, SubModule, job, route

MODULE_DIR = Path(__file__).resolve().parent
RUNNER_DIR = MODULE_DIR / "runner"
RUNNER_SCRIPT = RUNNER_DIR / "run.py"
REQUIREMENTS = RUNNER_DIR / "requirements.txt"
# The exact versions a new runtime gets. Not part of the hash: a new pin alone does not
# make an installed runtime outdated.
CONSTRAINTS = RUNNER_DIR / "constraints.txt"
RUNNER_PYTHON_SPEC = "3.13"  # what Ocelescope itself ships on (python:3.13 image)

# A stored output file above this size is not kept (no chaining / download).
MAX_STORED_FILE_BYTES = 64 * 1024 * 1024
MAX_RUNS_KEPT = 50
# The job type `module.<id>.run` has to fit the platform's 64-character column.
MAX_MODULE_ID_LENGTH = 64 - len("module..run")
MAX_PLUGIN_ZIP_BYTES = 200 * 1024 * 1024

# One runtime install at a time; one writer of a log's run index at a time.
_install_lock = asyncio.Lock()
_index_lock = asyncio.Lock()
_describe_lock = asyncio.Lock()
# Choice lists are computed outside the job queue, and each takes a process of about 300 MB.
_computed_slots = asyncio.Semaphore(2)
# Runs in progress in this process; any other "running" entry of an index was interrupted.
_active_runs: set[str] = set()


def plugin_dir() -> Path:
    return Path(os.environ.get("MATE_OCELESCOPE_PLUGIN_DIR") or MODULE_DIR / "plugins")


def _venv_dir() -> Path:
    return RUNNER_DIR / ".venv"


def runner_python() -> Path:
    bindir = "Scripts" if sys.platform == "win32" else "bin"
    return _venv_dir() / bindir / ("python.exe" if sys.platform == "win32" else "python")


def _requirements_hash() -> str:
    return hashlib.sha256(REQUIREMENTS.read_bytes() + RUNNER_PYTHON_SPEC.encode()).hexdigest()


def _hash_file() -> Path:
    return _venv_dir() / ".bridge-installed-hash"


def runtime_ready() -> bool:
    hf = _hash_file()
    return (
        runner_python().exists() and hf.exists() and hf.read_text().strip() == _requirements_hash()
    )


class RunnerError(Exception):
    def __init__(self, message: str, trace: str | None = None) -> None:
        super().__init__(message)
        self.trace = trace


async def invoke_runner(
    command: str, request: dict[str, Any], *, timeout: float, ctx: ModuleContext | None = None
) -> dict[str, Any]:
    """Run ``run.py <command>`` in the runner venv and return its JSON response."""
    if not runtime_ready():
        raise RunnerError(
            "The Ocelescope runtime is not set up yet. Run 'Set up runtime' on the module page."
        )
    with tempfile.TemporaryDirectory(prefix="ocelescope-req-") as tmp:
        req_path, res_path, log_path = (
            Path(tmp) / n for n in ("request.json", "response.json", "log")
        )
        req_path.write_text(json.dumps(request))
        # A file, not a pipe: what a plugin prints must not pile up in the API's memory.
        with log_path.open("wb") as log:
            proc = await asyncio.create_subprocess_exec(
                str(runner_python()),
                "-I",  # isolated: never import from the CWD or user site
                str(RUNNER_SCRIPT),
                command,
                str(req_path),
                str(res_path),
                stdout=log,
                stderr=asyncio.subprocess.STDOUT,
                cwd=tmp,
                env={**_runner_env(), "PYTHONUNBUFFERED": "1"},
                # Own process group, so a kill also reaches what the plugin spawned.
                start_new_session=True,
            )
        try:
            await _wait(proc, timeout, ctx)
        except TimeoutError as exc:
            raise RunnerError(f"Ocelescope plugin timed out after {int(timeout)} s") from exc
        if not res_path.exists():
            with log_path.open("rb") as log:
                log.seek(max(0, log_path.stat().st_size - 4000))
                tail = log.read().decode(errors="replace")
            raise RunnerError(f"Ocelescope runner exited with code {proc.returncode}", tail)
        res = json.loads(await asyncio.to_thread(res_path.read_bytes))
    if not res.get("ok"):
        raise RunnerError(res.get("error") or "Ocelescope runner failed", res.get("trace"))
    return res


def _runner_env() -> dict[str, str]:
    # Only what a Python process needs: the plugin gets no platform secrets.
    keep = ("PATH", "HOME", "LANG", "LC_ALL", "TMPDIR", "TZ", "SYSTEMROOT")
    return {k: v for k, v in os.environ.items() if k in keep}


async def _wait(
    proc: asyncio.subprocess.Process, timeout: float, ctx: ModuleContext | None
) -> None:
    """Wait for *proc*; kill it on timeout or when the job is cancelled."""
    ended = asyncio.ensure_future(proc.wait())
    deadline = time.monotonic() + timeout
    try:
        while not (await asyncio.wait({ended}, timeout=1.0))[0]:
            if ctx is not None:
                await ctx.check_cancelled()
            if time.monotonic() > deadline:
                raise TimeoutError
    finally:
        _kill(proc)  # after a normal end too: the plugin may have left processes behind
        await asyncio.wait({ended})


def _kill(proc: asyncio.subprocess.Process) -> None:
    with contextlib.suppress(ProcessLookupError, PermissionError):
        os.killpg(proc.pid, signal.SIGKILL)


async def install_runtime(progress: Any = None) -> str:
    """Create ``runner/.venv`` with ``requirements.txt`` (idempotent)."""
    async with _install_lock:
        if runtime_ready():
            return "already set up"
        return await _install(progress)


async def _install(progress: Any) -> str:
    uv = shutil.which("uv")
    if uv is None:
        raise RunnerError("The 'uv' binary is not on PATH; it is needed to build the runtime.")
    venv = _venv_dir()
    shutil.rmtree(venv, ignore_errors=True)
    steps = [
        [uv, "venv", str(venv), "--python", RUNNER_PYTHON_SPEC],
        [
            *(uv, "pip", "install", "--python", str(venv)),
            *("-r", str(REQUIREMENTS), "-c", str(CONSTRAINTS)),
        ],
    ]
    for n, cmd in enumerate(steps):
        if progress is not None:
            await progress.update(
                n / len(steps), "Creating Python environment" if n == 0 else "Installing Ocelescope"
            )
        proc = await asyncio.create_subprocess_exec(
            *cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT
        )
        out, _ = await proc.communicate()
        if proc.returncode != 0:
            raise RunnerError(f"{' '.join(cmd[:3])} failed", out.decode(errors="replace")[-4000:])
    _hash_file().write_text(_requirements_hash())
    return "installed"


# Describe results are reused until the plugin directory or runtime changes.
_describe_cache: dict[str, Any] = {}


def _plugin_dir_fingerprint() -> str:
    d = plugin_dir()
    parts = [_requirements_hash(), hashlib.sha256(RUNNER_SCRIPT.read_bytes()).hexdigest()]
    if d.is_dir():
        for entry in sorted(d.iterdir()):
            if entry.name.startswith("."):
                continue
            parts.append(entry.name)
            # Per entry: rglob follows a linked plugin folder only as its starting point.
            for p in sorted(entry.rglob("*")) if entry.is_dir() else [entry]:
                # Reading a plugin writes __pycache__ into its folder; that is no change.
                if "__pycache__" in p.parts or p.is_dir():
                    continue
                st = p.stat()
                parts.append(f"{p.relative_to(d)}:{st.st_size}:{st.st_mtime_ns}")
    return hashlib.sha256("|".join(parts).encode()).hexdigest()


async def describe_plugins() -> dict[str, Any]:
    """Every installed plugin, each with the id of the module that runs it."""
    async with _describe_lock:  # requests that arrive together start one process, not one each
        return await _describe_plugins()


async def _describe_plugins() -> dict[str, Any]:
    fp = _plugin_dir_fingerprint()
    if _describe_cache.get("fp") != fp:
        d = plugin_dir()
        d.mkdir(parents=True, exist_ok=True)
        # Kept on disk too, so a restart does not import every plugin again.
        saved = d / ".described.json"
        try:
            known = json.loads(saved.read_text())
        except (OSError, ValueError):
            known = {}
        if known.get("fp") != fp:
            res = await invoke_runner("describe", {"plugin_dir": str(d)}, timeout=300)
            known = {"fp": fp, "plugins": res["plugins"], "errors": res["errors"]}
            if not known["errors"]:  # a failed plugin gets another try next time
                tmp = saved.with_suffix(f".tmp{os.getpid()}")
                tmp.write_text(json.dumps(known))
                tmp.replace(saved)
        _describe_cache.update(fp=fp, value=_with_module_ids(known["plugins"], known["errors"]))
    return _describe_cache["value"]


def _with_module_ids(plugins: list[dict[str, Any]], errors: list[dict[str, str]]) -> dict[str, Any]:
    """One module per plugin: of two installed versions the newer one runs.

    The plugin's class name is its identity. The `.zip` name changes with the
    version, and the package folder is often still the template's.
    """
    by_module: dict[str, dict[str, Any]] = {}
    room = MAX_MODULE_ID_LENGTH - len(f"{OcelescopeBridge.id}_")
    for plugin in plugins:
        slug = re.sub(r"[^a-z0-9]+", "_", plugin["name"].lower()).strip("_") or "plugin"
        if len(slug) > room:  # the hash keeps two long names with the same start apart
            slug = f"{slug[: room - 9]}_{hashlib.sha256(slug.encode()).hexdigest()[:8]}"
        plugin["module_id"] = f"{OcelescopeBridge.id}_{slug}"
        other = by_module.get(plugin["module_id"])
        if other is not None:
            older, newer = sorted((other, plugin), key=lambda p: _version_key(p["version"]))
            errors.append(
                {
                    "id": older["id"],
                    "error": f"not used: {newer['id']} is the same plugin "
                    f"in version {newer['version']}. Remove one of them.",
                }
            )
            plugin = newer
        by_module[plugin["module_id"]] = plugin
    return {"plugins": list(by_module.values()), "errors": errors}


def _version_key(version: str) -> list[int]:
    return [int(n) for n in re.findall(r"\d+", version)]


def _find_method(plugin: dict[str, Any], method: str) -> dict[str, Any]:
    meth = next((m for m in plugin["methods"] if m["name"] == method), None)
    if meth is None:
        raise HTTPException(404, f"Plugin {plugin['label']!r} has no method {method!r}.")
    return meth


async def export_ocel(ctx: ModuleContext, target: Path) -> None:
    """Write the log's four OCEL tables (pm4py layout) as parquet into *target*."""
    if ctx.object_log is None:
        raise HTTPException(400, "Ocelescope plugins need an object-centric (OCEL) log.")
    target.mkdir(parents=True, exist_ok=True)
    async with ctx.object_log as ol:
        for name in ("events", "objects", "relations", "o2o"):  # one in memory at a time
            df = await getattr(ol, f"{name}_pandas")()
            if df is not None:
                await asyncio.to_thread(df.to_parquet, target / f"{name}.parquet", index=False)


def _http_error(exc: RunnerError) -> HTTPException:
    return HTTPException(502, {"message": str(exc), "trace": exc.trace})


# --------------------------------------------------------------------------
# Request models
# --------------------------------------------------------------------------


class ComputedRequest(BaseModel):
    method: str
    providers: list[str]
    input: dict[str, Any] = Field(default_factory=dict)


class RunRequest(BaseModel):
    method: str
    config: dict[str, Any] = Field(default_factory=dict)
    # input name -> earlier outputs, each "<run_id>:<output index>"
    resources: dict[str, list[str]] = Field(default_factory=dict)


# --------------------------------------------------------------------------
# Module
# --------------------------------------------------------------------------


class OcelescopeBridge(Module):
    id = "ocelescope_bridge"
    # The `describe_plugins` result the loaded plugin modules come from.
    _synced: dict[str, Any] | None = None

    async def submodules(self) -> list[SubModule]:
        """One module per installed plugin."""
        if not runtime_ready():
            return []
        described = await describe_plugins()
        self._synced = described
        return [
            SubModule(
                id=p["module_id"],
                name=p["label"],
                version=p["version"],
                description=_one_line(p["description"])
                or f"The Ocelescope plugin {p['label']} for object-centric (OCEL) logs.",
                about=f"An Ocelescope plugin with {_methods_text(p)}. It runs unchanged through "
                "the Ocelescope Bridge, in its own Python environment.",
                keywords=("ocelescope", "plugin", "ocel", *(m["label"] for m in p["methods"])),
                guide=plugin_guide(p),
                module=PluginModule(p["module_id"]),
            )
            for p in described["plugins"]
        ]

    @route.get("/status")
    async def status(self, ctx: ModuleContext) -> dict[str, Any]:
        d = plugin_dir()
        entries = d.iterdir() if d.is_dir() else ()
        installed = sorted(
            p.name
            for p in entries
            if not p.name.startswith(".") and (p.suffix == ".zip" or p.is_dir())
        )
        return {
            "runtime_ready": runtime_ready(),
            "is_admin": ctx.is_admin,
            # The server path is only of use (and only shown) to administrators.
            "plugin_dir": str(d) if ctx.is_admin else None,
            "installed": installed,
        }

    @route.post("/setup")
    @job(progress=True, long=True, title="Ocelescope Bridge - set up runtime", cancellable=False)
    async def setup(self, ctx: ModuleContext) -> dict[str, Any]:
        _require_admin(ctx)
        try:
            result = await install_runtime(ctx.progress)
        except RunnerError as exc:
            raise RuntimeError(f"{exc}\n{exc.trace or ''}") from exc
        await ctx.refresh_submodules()
        await ctx.progress.update(1.0, "Ready")
        return {"status": result}

    @route.post("/plugins")
    async def install_plugin(self, ctx: ModuleContext, file: UploadFile) -> dict[str, Any]:
        """Install an Ocelescope plugin .zip (administrators only)."""
        _require_admin(ctx)
        name = _plugin_file_name(file.filename or "")
        data = await file.read(MAX_PLUGIN_ZIP_BYTES + 1)
        if len(data) > MAX_PLUGIN_ZIP_BYTES:
            raise HTTPException(413, "The plugin file is larger than 200 MB.")
        _check_plugin_zip(data)
        d = plugin_dir()
        d.mkdir(parents=True, exist_ok=True)
        target = d / name
        backup = target.read_bytes() if target.exists() else None
        tmp = d / f".upload-{name}"
        tmp.write_bytes(data)
        tmp.replace(target)
        _describe_cache.clear()
        try:
            described = await describe_plugins()
        except RunnerError as exc:
            _restore(target, backup)
            raise _http_error(exc) from exc
        stem = Path(name).stem
        errors = [
            e
            for e in described["errors"]
            if e["id"] == name or e["id"].startswith(f"{_safe_id(stem)}__")
        ]
        loaded = [p for p in described["plugins"] if p["id"].startswith(f"{_safe_id(stem)}__")]
        if errors or not loaded:
            _restore(target, backup)
            _describe_cache.clear()
            detail = (
                "; ".join(e["error"] for e in errors) or "the archive contains no Ocelescope plugin"
            )
            raise HTTPException(422, f"Plugin not installed: {detail}")
        ctx.logger.info(
            "ocelescope.plugin_installed", file=name, plugins=[p["label"] for p in loaded]
        )
        await ctx.refresh_submodules()
        return {
            "installed": name,
            "plugins": [{"label": p["label"], "version": p["version"]} for p in loaded],
        }

    @route.delete("/plugins/{name}")
    async def remove_plugin(self, ctx: ModuleContext, name: str) -> dict[str, Any]:
        """Remove an installed plugin file or folder (administrators only)."""
        _require_admin(ctx)
        d = plugin_dir()
        target = d / name
        if name.startswith(".") or "/" in name or "\\" in name or not target.exists():
            raise HTTPException(404, "No such plugin.")
        if target.is_dir():
            shutil.rmtree(target)
        else:
            target.unlink()
        # The next `describe` deletes the unpacked copy, unless a run still imports from it.
        _describe_cache.clear()
        ctx.logger.info("ocelescope.plugin_removed", file=name)
        await ctx.refresh_submodules()
        return {"removed": name}

    @route.get("/plugins")
    async def plugins(self, ctx: ModuleContext) -> dict[str, Any]:
        if not runtime_ready():
            raise HTTPException(409, "The Ocelescope runtime is not set up yet.")
        try:
            described = await describe_plugins()
        except RunnerError as exc:
            raise _http_error(exc) from exc
        # The same object is returned until the plugin folder changes, so this
        # runs once per change made by hand (or after a failed start), not per request.
        if described is not self._synced:
            await ctx.refresh_submodules()
        return described


class PluginModule(Module):
    """One installed plugin as a MATE module (``OcelescopeBridge.submodules``)."""

    id = "ocelescope_bridge_plugin"  # each instance carries its own

    def __init__(self, module_id: str) -> None:
        self.module_id = module_id

    async def _plugin(self) -> dict[str, Any]:
        """The plugin as installed now, so a new version needs no new instance."""
        try:
            described = await describe_plugins()
        except RunnerError as exc:
            raise _http_error(exc) from exc
        for plugin in described["plugins"]:
            if plugin["module_id"] == self.module_id:
                return plugin
        raise HTTPException(404, "This Ocelescope plugin is no longer installed.")

    @route.get("/plugin")
    async def plugin(self, ctx: ModuleContext) -> dict[str, Any]:
        return await self._plugin()

    @route.get("/ocel-options")
    async def ocel_options(self, ctx: ModuleContext) -> dict[str, Any]:
        """Choices for Ocelescope's OCEL_FIELD inputs (object types, activities, ...)."""
        if ctx.object_log is None:
            raise HTTPException(400, "Ocelescope plugins need an object-centric (OCEL) log.")
        async with ctx.object_log as ol:
            objects = await ol.objects_pandas()
            events = await ol.events_pandas()
            relations = await ol.relations_pandas()
            o2o = await ol.o2o_pandas()

        def _counts(series: Any) -> list[dict[str, Any]]:
            vc = series.astype(str).value_counts()
            total = int(vc.sum()) or 1
            return [{"value": k, "share": int(v) / total} for k, v in vc.items()]

        def _attrs(df: Any) -> list[dict[str, Any]]:
            return [
                {"value": c, "share": 1.0} for c in df.columns if not str(c).startswith("ocel:")
            ]

        def _qualifiers(df: Any) -> list[dict[str, Any]]:
            if df is None or "ocel:qualifier" not in df.columns:
                return []
            named = df["ocel:qualifier"].dropna()
            return _counts(named[named != ""])

        ts = events["ocel:timestamp"] if "ocel:timestamp" in events.columns else None
        return {
            "object_type": _counts(objects["ocel:type"]),
            "event_type": _counts(events["ocel:activity"]),
            "event_attribute": _attrs(events),
            "object_attribute": _attrs(objects),
            "e2o_qualifier": _qualifiers(relations),
            "o2o_qualifier": _qualifiers(o2o),
            "time_range": [str(ts.min()), str(ts.max())] if ts is not None and len(ts) else None,
        }

    @route.post("/computed")
    async def computed(self, ctx: ModuleContext, body: ComputedRequest) -> dict[str, Any]:
        """Options for COMPUTED_SELECTION fields, computed by the plugin on this log."""
        plugin = await self._plugin()
        _find_method(plugin, body.method)
        # Kept with the log's results, so opening the page again starts no process.
        asked = json.dumps([_describe_cache.get("fp"), plugin["id"], body.model_dump()])
        key = f"computed:{hashlib.sha256(asked.encode()).hexdigest()[:32]}"
        if await ctx.cache.is_current(key):
            return await ctx.cache.get(key)
        try:
            async with _computed_slots:
                with tempfile.TemporaryDirectory(prefix="ocelescope-ocel-") as tmp:
                    await export_ocel(ctx, Path(tmp))
                    res = await invoke_runner(
                        "computed",
                        {
                            "plugin_dir": str(plugin_dir()),
                            "plugin_id": plugin["id"],
                            "method": body.method,
                            "providers": body.providers,
                            "input": body.input,
                            "ocel_dir": tmp,
                        },
                        timeout=300,
                    )
        except RunnerError as exc:
            raise _http_error(exc) from exc
        found = {"values": res["values"], "errors": res.get("errors", {})}
        if not found["errors"]:
            await ctx.cache.set(key, found)
        return found

    @route.get("/runs")
    async def runs(self, ctx: ModuleContext) -> dict[str, Any]:
        """This plugin's runs, and in ``others`` those of the log's other plugins:
        a method can take any plugin's earlier result of the right type as input."""
        runs = await _run_index(ctx)
        label = (await self._plugin())["label"]
        # Runs from before 0.2.0 carry no module id.
        own = [
            r
            for r in runs
            if r.get("module_id") == self.module_id
            or ("module_id" not in r and r["plugin_label"] == label)
        ]
        return {"runs": own, "others": [r for r in runs if r not in own]}

    @route.get("/runs/{run_id}")
    async def run_detail(self, ctx: ModuleContext, run_id: str) -> dict[str, Any]:
        run_id = _safe(run_id)
        run = await ctx.cache.get(f"run:{run_id}")
        if run is None:  # a run that failed outside the plugin has only its summary
            run = next(
                (r for r in await _run_index(ctx) if r["id"] == run_id and r["status"] == "failed"),
                None,
            )
        if run is None:
            raise HTTPException(404, "Run not found (it is cleared when the log's data changes).")
        return run

    @route.delete("/runs/{run_id}")
    async def delete_run(self, ctx: ModuleContext, run_id: str) -> dict[str, Any]:
        run_id = _safe(run_id)
        async with _index_lock:
            await _forget_run(ctx, run_id)
            await _store_runs(ctx, [r for r in await _stored_runs(ctx) if r["id"] != run_id])
        return {"deleted": run_id}

    @route.get("/runs/{run_id}/outputs/{index}/download")
    async def download(self, ctx: ModuleContext, run_id: str, index: int) -> Response:
        run = await ctx.cache.get(f"run:{_safe(run_id)}")
        if run is None or not 0 <= index < len(run["outputs"]):
            raise HTTPException(404, "Output not found.")
        out = run["outputs"][index]
        data = await _stored_file(ctx, _safe(run_id), index)
        if data is None:
            raise HTTPException(404, "This output was too large to keep.")
        ext = out.get("suffix") or (".sqlite" if out["kind"] == "ocel" else ".ocelescope")
        name = f"{run['plugin_label']}-{run['method_label']}-{index}{ext}".replace(" ", "_")
        return Response(
            data,
            media_type="application/octet-stream",
            headers={"Content-Disposition": f'attachment; filename="{name}"'},
        )

    @route.post("/run")
    @job(progress=True, long=True, title="Ocelescope plugin run", cancellable=True)
    async def run(self, ctx: ModuleContext, body: RunRequest) -> dict[str, Any]:
        run_id = _safe(str(getattr(ctx, "_ff_job_id", "") or f"r{int(time.time() * 1000)}"))
        plugin = await self._plugin()
        meth = _find_method(plugin, body.method)
        summary = {
            "id": run_id,
            "module_id": self.module_id,
            "plugin_id": plugin["id"],
            "plugin_label": plugin["label"],
            "plugin_version": plugin["version"],
            "method": meth["name"],
            "method_label": meth["label"],
            "created_at": time.time(),
            "status": "running",
            "outputs": [],
            "error": None,
        }
        started = time.monotonic()
        outputs: list[dict[str, Any]] = []
        _active_runs.add(run_id)
        try:
            await _upsert_summary(ctx, summary)
            with tempfile.TemporaryDirectory(prefix="ocelescope-run-") as tmp:
                work = Path(tmp)
                await ctx.progress.update(0.05, "Exporting the event log")
                needs_ocel = any(i["type"] == "ocel" for i in meth["inputs"])
                if needs_ocel:
                    await export_ocel(ctx, work / "ocel")
                resources = await _materialize_inputs(ctx, meth, body.resources, work / "in")
                await ctx.progress.update(0.2, f"Running {meth['label']}")
                timeout = float(ctx.config.get("run_timeout_minutes", 30)) * 60
                res = await invoke_runner(
                    "run",
                    {
                        "plugin_dir": str(plugin_dir()),
                        "plugin_id": plugin["id"],
                        "method": body.method,
                        "config": body.config,
                        "ocel_dir": str(work / "ocel"),
                        "resources": resources,
                        "out_dir": str(work / "out"),
                    },
                    timeout=timeout,
                    ctx=ctx,
                )
                await ctx.progress.update(0.9, "Storing results")
                for n, out in enumerate(res["outputs"]):
                    path = Path(out.pop("file"))
                    size = path.stat().st_size if path.is_file() else 0
                    out["stored"] = 0 < size <= MAX_STORED_FILE_BYTES
                    out["size"] = size
                    out["suffix"] = path.suffix
                    outputs.append(out)
                    if out["stored"]:
                        await ctx.cache.set(f"file:{run_id}:{n}", path.read_bytes())
            summary.update(
                status="done",
                outputs=[
                    {"kind": o["kind"], "label": o["label"], "schema_hash": o.get("schema_hash")}
                    for o in outputs
                ],
            )
            await ctx.cache.set(
                f"run:{run_id}",
                {**summary, "config": body.config, "inputs": body.resources, "outputs": outputs},
            )
            await _upsert_summary(ctx, summary)
        except RunnerError as exc:
            ctx.logger.warning(
                "ocelescope.run_failed", plugin=plugin["label"], method=meth["name"], error=str(exc)
            )
            summary.update(status="failed", error=str(exc))
            await ctx.cache.set(
                f"run:{run_id}", {**summary, "config": body.config, "trace": exc.trace}
            )
            await _upsert_summary(ctx, summary)
            raise RuntimeError(str(exc)) from exc
        except HTTPException as exc:
            summary.update(status="failed", error=str(exc.detail))
            await _upsert_summary(ctx, summary)
            raise RuntimeError(str(exc.detail)) from exc
        except BaseException as exc:  # a cancel is not an `Exception`
            stopped = not isinstance(exc, Exception)
            summary.update(
                status="failed",
                stopped=stopped and ctx.is_cancelled(),
                outputs=[],
                error="The run was stopped before it finished."
                if stopped
                else str(exc) or type(exc).__name__,
            )
            for n in range(len(outputs)):
                await ctx.cache.delete(f"file:{run_id}:{n}")
            with contextlib.suppress(OSError):  # the log may be gone; keep the original outcome
                await _upsert_summary(ctx, summary)
            raise
        finally:
            _active_runs.discard(run_id)
        ctx.logger.info(
            "ocelescope.run_done",
            plugin=plugin["label"],
            method=meth["name"],
            seconds=round(time.monotonic() - started, 1),
            outputs=len(outputs),
        )
        await ctx.progress.update(1.0, "Done")
        return {"run_id": run_id}


def _one_line(text: str | None) -> str:
    return " ".join((text or "").split())


def _methods_text(plugin: dict[str, Any]) -> str:
    n = len(plugin["methods"])
    return "1 method" if n == 1 else f"{n} methods"


def _md(text: str | None) -> str:
    """Plugin text as plain guide text: no markup, no HTML, one table cell."""
    return re.sub(r"[`*_<>|\[\]#\\]", " ", _one_line(text)).strip()


def plugin_guide(plugin: dict[str, Any]) -> str:
    """The plugin module's how-to-use guide, from what the plugin says about itself."""
    label = _md(plugin["label"]) or "this plugin"
    methods = []
    for m in plugin["methods"]:
        gives = ", ".join(_md(o["label"]) for o in m["outputs"])
        text = _md(m["description"]).rstrip(".") or "No description from the plugin"
        methods.append(
            f"- **{_md(m['label'])}**: {text}." + (f" Returns: {gives}." if gives else "")
        )
    about = _md(plugin["description"]).rstrip(".")[:300]
    return f"""# How to use {label}

{label} is an Ocelescope plugin that runs on your object-centric log. {about + "." if about else ""}

## When to use it

{chr(10).join(methods) or "- The plugin offers no methods."}

## Before you start

- It needs an object-centric (OCEL) log with at least 1 event.
- A method that builds on an earlier result needs that result first, from this plugin or another one.

## Settings

| Setting | Default | What it changes |
| --- | --- | --- |
| Run time limit (minutes) | 30 | A run that takes longer is stopped and marked as failed. Without a value here the limit saved on Ocelescope Bridge applies. |
| Method | The first method | Which method of the plugin runs. Its own settings appear below it. |

## Reading the results

Each run is a tab above the results, newest first. Graphs, tables, charts and images appear as cards; **Download** saves a result, and an event log the plugin returns downloads as OCEL 2.0. A failed run shows the plugin's error, with the full report under **Technical details**.

## Tips and limits

- When the log's data changes, the results are cleared. The 50 most recent runs per log are kept, across all plugins.
- Results above 64 MB are shown but not kept for downloads or as input for other methods.
- The plugin is third-party code. Check it before using it on confidential logs.

## Method

The plugin (version {_md(plugin["version"])}) runs unchanged through the Ocelescope Bridge, with the log in Ocelescope's own OCEL format. The plugin's authors describe the method itself.
"""


def _safe(run_id: str) -> str:
    cleaned = "".join(c for c in run_id if c.isalnum() or c in "-_")
    if not cleaned:
        raise HTTPException(400, "Invalid run id.")
    return cleaned[:64]


async def _run_index(ctx: ModuleContext) -> list[dict[str, Any]]:
    """The log's runs; one a server restart cut off counts as failed, not as running."""
    active = set(_active_runs)  # before the read: a run may finish while it is on its way
    runs = await _stored_runs(ctx)
    active |= _active_runs
    return [
        {**r, "status": "failed", "error": "The run was interrupted by a server restart."}
        if r["status"] == "running" and r["id"] not in active
        else r
        for r in runs
    ]


async def _stored_runs(ctx: ModuleContext) -> list[dict[str, Any]]:
    """The runs on the log's current data; a data change clears the ones before it."""
    runs = await ctx.cache.get("runs") or []
    return runs if await _on_current_data(ctx) else []


async def _on_current_data(ctx: ModuleContext) -> bool:
    """Whether the run index was made on the log's current data, by any version of the bridge:
    an update must not delete the results, as nothing computes them again by itself."""
    return await ctx.cache.is_current("runs", since="0")


async def _store_runs(ctx: ModuleContext, runs: list[dict[str, Any]]) -> None:
    kept = {r["id"] for r in runs}
    if not await _on_current_data(ctx):  # drop what the earlier data's runs left
        for old in await ctx.cache.get("runs") or []:
            if old["id"] not in kept:
                await _forget_run(ctx, old["id"])
    await ctx.cache.set("runs", runs)


async def _stored_file(ctx: ModuleContext, run_id: str, index: int) -> bytes | None:
    data = await ctx.cache.get(f"file:{run_id}:{index}")
    # Results from before 0.2.1 are base64 text.
    return base64.b64decode(data) if isinstance(data, str) else data


async def _upsert_summary(ctx: ModuleContext, summary: dict[str, Any]) -> None:
    async with _index_lock:
        await _upsert_summary_locked(ctx, summary)


async def _upsert_summary_locked(ctx: ModuleContext, summary: dict[str, Any]) -> None:
    # shortcut: the lock is per API process; with several API workers two runs
    # finishing in the same instant could still drop one summary (its result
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


async def _forget_run(ctx: ModuleContext, run_id: str) -> None:
    run = await ctx.cache.get(f"run:{run_id}")
    for n in range(len((run or {}).get("outputs", []))):
        await ctx.cache.delete(f"file:{run_id}:{n}")
    await ctx.cache.delete(f"run:{run_id}")


async def _materialize_inputs(
    ctx: ModuleContext, meth: dict[str, Any], given: dict[str, list[str]], target: Path
) -> dict[str, list[dict[str, str]]]:
    """Write the chosen earlier outputs to disk for the runner, type-checked."""
    target.mkdir(parents=True, exist_ok=True)
    out: dict[str, list[dict[str, str]]] = {}
    for io in meth["inputs"]:
        if io["type"] != "resource":
            continue
        refs = given.get(io["name"]) or []
        if not io["is_list"] and len(refs) > 1:
            raise HTTPException(400, f"Input {io['label']!r} takes one result.")
        if not refs and not io["is_optional"] and not io["is_list"]:
            raise HTTPException(400, f"Input {io['label']!r} needs an earlier result.")
        items = []
        for ref in refs:
            run_id, _, idx = ref.partition(":")
            run = await ctx.cache.get(f"run:{_safe(run_id)}")
            if run is None or not idx.isdigit() or int(idx) >= len(run.get("outputs", [])):
                raise HTTPException(400, f"Earlier result {ref!r} no longer exists.")
            output = run["outputs"][int(idx)]
            if output.get("schema_hash") not in io["schema_hashes"]:
                raise HTTPException(400, f"{output['label']!r} does not fit input {io['label']!r}.")
            data = await _stored_file(ctx, _safe(run_id), int(idx))
            if data is None:
                raise HTTPException(
                    400, f"{output['label']!r} was too large to keep; run it again."
                )
            suffix = "".join(
                c for c in output.get("suffix") or ".ocelescope" if c.isalnum() or c == "."
            )
            path = target / f"{_safe(run_id)}_{idx}{suffix}"
            path.write_bytes(data)
            items.append({"schema_hash": output["schema_hash"], "path": str(path)})
        out[io["name"]] = items
    return out


def _require_admin(ctx: ModuleContext) -> None:
    if not ctx.is_admin:
        raise HTTPException(
            403, "Only an administrator can manage the Ocelescope runtime and plugins."
        )


def _safe_id(name: str) -> str:
    # Must match run.py's plugin ids.
    return re.sub(r"[^A-Za-z0-9_]", "_", name)


def _plugin_file_name(filename: str) -> str:
    name = Path(filename).name
    if (
        not name.lower().endswith(".zip")
        or not re.fullmatch(r"[A-Za-z0-9._ -]+", name)
        or name.startswith(".")
    ):
        raise HTTPException(
            400, "Upload an Ocelescope plugin as a .zip file (letters, digits, . _ - in its name)."
        )
    return name


def _check_plugin_zip(data: bytes) -> None:
    """Reject anything that is not a plugin archive before it touches the plugin folder."""
    import io

    try:
        with zipfile.ZipFile(io.BytesIO(data)) as zf:
            names = zf.namelist()
            total = sum(i.file_size for i in zf.infolist())
    except zipfile.BadZipFile as exc:
        raise HTTPException(400, "The file is not a valid zip archive.") from exc
    if total > 1024 * 1024 * 1024:
        raise HTTPException(413, "The plugin unpacks to more than 1 GB.")
    for n in names:
        if n.startswith("/") or ".." in Path(n).parts:
            raise HTTPException(400, f"Unsafe path in the archive: {n}")
    if not any(len(Path(n).parts) == 2 and Path(n).name == "__init__.py" for n in names):
        raise HTTPException(
            400, "The archive has no plugin package (a top-level folder with __init__.py)."
        )


def _restore(target: Path, backup: bytes | None) -> None:
    if backup is None:
        target.unlink(missing_ok=True)
    else:
        target.write_bytes(backup)
