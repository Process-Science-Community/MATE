"""Where uploaded modules run.

A module from the repository is reviewed code and runs with the platform's rights. An
uploaded one is not: whatever its manifest asks for, it runs in a worker that is reached
only through the worker bridge, in one of two places.

- ``container``: the ``module-sandbox`` container (``MODULE_SANDBOX_DIR``). No network, no
  secrets, no database, read-only root, one system user per module.
- ``process``: a child of the API with a cleaned environment. For development only
  (``ENV=dev``): it finds the same bugs, but contains nothing.

The bridge itself is narrower than for a reviewed module, in both places: no event bus, no
calls to other modules, no SQL on the host, no pickles, no paths outside the export. The
module gets a copy of the log the caller may read, and gives back JSON.
"""

from __future__ import annotations

import asyncio
import functools
import itertools
import json
import os
import re
import shutil
import struct
import sys
import uuid
from collections.abc import Callable
from pathlib import Path
from typing import Any, Literal, cast

from mate.api.config import get_settings
from mate.api.modules import subprocess_worker
from mate.api.modules.ctx_rpc import make_ctx_dispatcher
from mate.api.modules.installer import ModuleInstallError, host_satisfies, run_command
from mate.api.modules.runtimes.base import WorkerLaunchSpec
from mate.api.modules.sandbox_supervisor import CONTROL_SOCKET, SCRATCH_ROOT, UID_MAX, UID_MIN
from mate.api.modules.subprocess_host import SubprocessBridge, SubprocessHostError
from mate.sdk.manifest import Manifest, ManifestFrontend
from mate.sdk.upload import upload_limits

SandboxMode = Literal["container", "process"]

# Dependencies of a sandboxed module, layered over the platform's packages.
DEPS_DIR = ".deps"
_DEPS_HASH = ".installed-hash"
_MAX_DEPS_BYTES = 1024**3
_MAX_CACHE_BYTES = 32 * 1024**2
_CONNECT_TIMEOUT_S = 15.0

# Tests run with ENV=prod defaults; only they flip this.
ALLOW_PROCESS_OUTSIDE_DEV = False

_HANDLER_NAME = re.compile(r"[A-Za-z][A-Za-z0-9_]{0,63}")
_LOG_LEVELS = {"debug", "info", "warning", "error"}
_ROUTE_METHODS = {"GET", "POST", "PUT", "PATCH", "DELETE"}

_bridge_count = itertools.count()


def sandbox_mode() -> SandboxMode | None:
    """Where uploaded modules run here, or ``None`` if they cannot run at all."""
    settings = get_settings()
    if settings.module_sandbox_dir is not None:
        return "container"
    if settings.env == "dev" or ALLOW_PROCESS_OUTSIDE_DEV:
        return "process"
    return None


def uploads_active() -> bool:
    return get_settings().module_upload_enabled and sandbox_mode() is not None


def remove_leftovers() -> None:
    """Drop sockets and log copies of workers whose API process did not stop cleanly."""
    root = get_settings().module_sandbox_dir
    for folder in root.glob("m-*") if root is not None else ():
        shutil.rmtree(folder, ignore_errors=True)


def is_sandboxed(folder: Path) -> bool:
    """Every module below ``data/uploaded_modules`` and nothing else."""
    return folder.resolve().is_relative_to(get_settings().uploaded_modules_dir.resolve())


# ---------------------------------------------------------------------------
# Manifest and dependencies
# ---------------------------------------------------------------------------


def sandbox_manifest(manifest: Manifest) -> Manifest:
    """*manifest* without what an uploaded module does not get: React code in the user's
    browser, the platform's AI keys, large model files, work on every import."""
    dependencies = manifest.dependencies.model_copy(deep=True)
    dependencies.python.isolation = "subprocess"  # nothing may pick an in-process path
    dependencies.python.execution = "thread"
    return manifest.model_copy(
        update={
            "dependencies": dependencies,
            "frontend": ManifestFrontend(log_filter=manifest.frontend.log_filter),
            "ai_models": None,
            "model_store": None,
            "precompute": "lazy",
        }
    )


def require_sandboxable(manifest: Manifest) -> list[str]:
    """Raise if the module cannot run in the sandbox; return notes on what is left out."""
    limits = upload_limits(manifest)
    if limits.blockers:
        raise ModuleInstallError(limits.blockers[0])
    py = manifest.dependencies.python
    ok, host = host_satisfies(py.requires_python)
    if not ok:
        raise ModuleInstallError(
            f"The module needs Python {py.requires_python}, uploaded modules run on {host}."
        )
    return limits.notes


async def install_dependencies(folder: Path, manifest: Manifest) -> None:
    """Put the module's packages into ``.deps``. Wheels only, so nothing the author or a
    package maintainer wrote runs during the installation. Idempotent."""
    require_sandboxable(manifest)
    packages = manifest.dependencies.python.packages
    deps, marker = folder / DEPS_DIR, folder / _DEPS_HASH
    expected = f"sandbox:{manifest.dependencies_hash()}:{sys.version_info[0]}.{sys.version_info[1]}"
    if marker.is_file() and marker.read_text() == expected and (deps.is_dir() or not packages):
        return
    shutil.rmtree(deps, ignore_errors=True)
    if packages:
        command = ["uv", "pip", "install", "--no-config", "--no-build"]
        command += ["--python", sys.executable, "--target", str(deps), "--", *packages]
        code, output = await run_command(command)
        if code != 0:
            shutil.rmtree(deps, ignore_errors=True)
            raise ModuleInstallError(f"Installing the dependencies failed:\n{output[-2000:]}")
        size = sum(f.lstat().st_size for f in deps.rglob("*") if not f.is_dir())
        if size > _MAX_DEPS_BYTES:
            shutil.rmtree(deps, ignore_errors=True)
            raise ModuleInstallError("The dependencies are larger than 1 GB.")
    marker.write_text(expected)


# ---------------------------------------------------------------------------
# Bridge
# ---------------------------------------------------------------------------


def hand_over(path: Path, uid: int, mode: int) -> None:
    """Give *uid* the group part of *mode* on *path*, and nobody else anything.

    As root by handing the group over (each module's user has a group of the same number).
    The API of a deployment is not root and may not do that, so there *uid* gets an entry in
    the file's access control list, which an owner may write.
    """
    if os.geteuid() == 0:
        os.chown(path, 0, uid)
        path.chmod(mode)
        return
    problem: object = "not Linux"
    if sys.platform == "linux":
        try:
            os.setxattr(path, "system.posix_acl_access", _acl(uid, mode))
            return
        except OSError as exc:  # a file system without access control lists
            problem = exc
    raise SubprocessHostError(
        f"Uploaded modules cannot run: the file system of {path.parent} has no access "
        f"control lists ({problem}). See docs/DEPLOY.md, section 4b-3."
    )


def _acl(uid: int, mode: int) -> bytes:
    """A POSIX access list in the kernel's format (linux/posix_acl_xattr.h): the owner's part
    of *mode* for the owner, the group's part for *uid*, nothing for group and others."""
    owner, reader, nobody = mode >> 6 & 7, mode >> 3 & 7, 0xFFFFFFFF
    user_obj, user, group_obj, mask, other = 0x01, 0x02, 0x04, 0x10, 0x20
    entries = [
        (user_obj, owner, nobody),
        (user, reader, uid),
        (group_obj, 0, nobody),
        (mask, reader, nobody),
        (other, 0, nobody),
    ]
    return struct.pack("<I", 2) + b"".join(struct.pack("<HHI", *entry) for entry in entries)


class SandboxBridge(SubprocessBridge):
    """A worker bridge that trusts nothing the worker says."""

    def __init__(self, manifest: Manifest, folder: Path) -> None:
        worker = (sys.executable, "-I", "-u", "-B", str(Path(subprocess_worker.__file__)))
        super().__init__(manifest, folder, WorkerLaunchSpec(argv=worker))
        # Call token -> its copy of the log; one per call, however often it asks.
        self._exports: dict[str, asyncio.Task[dict[str, str]]] = {}
        self._uid = 0
        mode = sandbox_mode()
        if mode is None:
            raise SubprocessHostError("This platform has no sandbox for uploaded modules.")
        self._mode: SandboxMode = mode
        if mode == "container":
            shutil.rmtree(self._socket_dir, ignore_errors=True)
            root = get_settings().module_sandbox_dir
            assert root is not None
            # A user and a directory per bridge, not per module: the trial start of a new
            # version must not disturb the running one.
            self._uid = UID_MIN + next(_bridge_count) % (UID_MAX - UID_MIN + 1)
            self._socket_dir = root / f"m-{uuid.uuid4().hex[:12]}"
            self._socket_dir.mkdir(mode=0o750)
            self._socket_path = self._socket_dir / "rpc.sock"
            self._hand_over(self._socket_dir, 0o750)
            self._hand_over(folder, 0o750)
        else:
            self._scratch = self._socket_dir / "scratch"
            self._scratch.mkdir(mode=0o700)

    def _hand_over(self, path: Path, mode: int) -> None:
        """Let the module's user (and no other module) read *path*. It stays the API's, so
        a worker cannot swap it for a link while the API writes."""
        if self._mode == "container":
            hand_over(path, self._uid, mode)

    async def _launch_process(self, cmd: list[str]) -> asyncio.subprocess.Process:
        self._hand_over(self._socket_path, 0o660)
        cmd = [*cmd, str(self.folder / DEPS_DIR)]
        if self._mode == "container":
            # A new name for every start: all modules can write to the parent directory, so
            # one that knew the name could create the directory first.
            self._scratch = SCRATCH_ROOT / f"module-{uuid.uuid4().hex}"
        env = {
            "PATH": "/usr/local/bin:/usr/bin:/bin",
            "HOME": str(self._scratch),
            "TMPDIR": str(self._scratch),
            "MPLCONFIGDIR": str(self._scratch),
            "NUMBA_CACHE_DIR": str(self._scratch),
            "LANG": "C.UTF-8",
            "OMP_NUM_THREADS": "2",
            "OPENBLAS_NUM_THREADS": "2",
        }
        if self._mode == "process":
            return await asyncio.create_subprocess_exec(
                *cmd,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                env=env,
                cwd=str(self._scratch),
                start_new_session=True,
            )
        remote = await _RemoteWorker.start({"uid": self._uid, "argv": cmd, "env": env})
        return cast(asyncio.subprocess.Process, remote)

    async def _on_ready(self, params: dict[str, Any]) -> Any:
        problem = _handler_problem(params.get("handlers"))
        if problem is not None:
            self._ready_error = f"{self.manifest.id!r} declares an invalid handler: {problem}"
            self._ready_evt.set()
            return False
        # No AI guidance: its text would reach a language model as an instruction.
        return await super()._on_ready({**params, "guidance": None})

    def _ctx_meta(self, ctx: Any) -> dict[str, Any]:
        # No `is_admin`: it could behave while an admin tries it out, and there is nothing
        # server-wide it may manage. `ctx.is_admin` is False for everyone.
        return {
            "sandbox": True,
            "log_id": ctx.log_id,
            "module_id": ctx.module_id,
            "workdir": str(self._scratch),
            "config": ctx.config.value,
            "active_filter": _active_filter(ctx),
        }

    def _ctx_dispatcher(self) -> dict[str, Callable[[dict[str, Any]], Any]]:
        allowed = {
            "ctx.cache.exists",
            "ctx.cache.is_current",
            "ctx.cache.delete",
            "ctx.progress.update",
            "ctx.cancel.check",
        }
        full = make_ctx_dispatcher(self._ctx_registry.get, self._is_cancelled)
        handlers = {name: full[name] for name in allowed}

        async def export(params: dict[str, Any]) -> dict[str, str]:
            token = params["ctx_token"]
            ctx = self._ctx_registry[token]
            if token not in self._exports:
                self._exports[token] = asyncio.create_task(
                    self._export_log(self._export_dir(token), ctx)
                )
            return await self._exports[token]

        async def cache_get(params: dict[str, Any]) -> Any:
            value = await self._ctx_registry[params["ctx_token"]].cache.get(params["key"])
            return {"kind": "json", "value": value}

        async def cache_set(params: dict[str, Any]) -> None:
            envelope = params["value"]
            # Anything but JSON would be a pickle, which runs code when it is opened.
            if not isinstance(envelope, dict) or envelope.get("kind") != "json":
                raise TypeError("An uploaded module can only cache JSON values.")
            value = envelope.get("value")
            # shortcut: caps one value, not the number of keys; add a per-module total
            # when uploads fill the disk.
            if len(json.dumps(value)) > _MAX_CACHE_BYTES:
                raise ValueError("The cached value is larger than 32 MB.")
            await self._ctx_registry[params["ctx_token"]].cache.set(params["key"], value)

        async def logger_log(params: dict[str, Any]) -> None:
            if params.get("level") in _LOG_LEVELS:
                await full["ctx.logger.log"](params)

        return {
            **handlers,
            "ctx.event_log.export": self._unless_cancelled(export),
            "ctx.cache.get": self._unless_cancelled(cache_get),
            "ctx.cache.set": self._unless_cancelled(cache_set),
            "ctx.logger.log": logger_log,
        }

    def _unless_cancelled(self, fn: Callable[[dict[str, Any]], Any]) -> Callable[..., Any]:
        check = make_ctx_dispatcher(self._ctx_registry.get, self._is_cancelled)["ctx.cancel.check"]

        @functools.wraps(fn)
        async def wrapped(params: dict[str, Any]) -> Any:
            await check(params)
            return await fn(params)

        return wrapped

    def _export_dir(self, token: str) -> Path:
        return self._socket_dir / f"log-{token}"

    async def _export_log(self, folder: Path, ctx: Any) -> dict[str, str]:
        """Copy the log the call is about into *folder*, for its worker to read."""
        async with ctx.event_log as log_access:
            folder.mkdir(mode=0o750)
            files = {"events": folder / "events.parquet"}
            await log_access.write_parquet(files["events"])
            if log_access.cases_path.is_file():
                files["cases"] = folder / "cases.parquet"
                await asyncio.to_thread(shutil.copyfile, log_access.cases_path, files["cases"])
        for path in files.values():
            self._hand_over(path, 0o640)
        self._hand_over(folder, 0o750)
        return {name: str(path) for name, path in files.items()}

    def _call_finished(self, token: str) -> None:
        export = self._exports.pop(token, None)
        if export is None:
            return

        def remove(_: object) -> None:
            shutil.rmtree(self._export_dir(token), ignore_errors=True)

        if export.done():
            remove(export)
        else:  # the call was cancelled, but the copy is still being written
            export.add_done_callback(remove)


def _active_filter(ctx: Any) -> Any:
    try:
        return ctx.event_log.active_filter
    except Exception:  # no log bound, or an AI caller that may not see it
        return None


def _handler_problem(handlers: Any) -> str | None:
    """Why the handler list is unusable. The names become attributes and the paths routes
    of the API, so they are checked like user input."""
    if not isinstance(handlers, list) or len(handlers) > 200:
        return "the list is malformed"
    for entry in handlers:
        name = str(entry.get("attr"))
        if not _HANDLER_NAME.fullmatch(name) or name == "id" or name.startswith("guidance"):
            return f"{name[:80]!r} is not a usable name"
        route = entry.get("route")
        if route and (
            route.get("method") not in _ROUTE_METHODS
            or not re.fullmatch(r"(/[A-Za-z0-9_.{}-]+)+", str(route.get("path")))
            or ".." in route["path"]
        ):
            return f"{name!r} has an unusable route"
        for param in (route or {}).get("params") or []:
            if not _HANDLER_NAME.fullmatch(str(param.get("name"))):
                return f"{name!r} has an unusable parameter"
        if entry.get("job"):
            entry["job"]["result_url"] = None  # a link in the UI, not the module's to set
    return None


class _RemoteWorker:
    """The part of ``asyncio.subprocess.Process`` the bridge uses, for a worker started by
    the supervisor in the sandbox container. Closing the connection ends the worker."""

    pid = 0  # another container's process: nothing here may signal it by number

    def __init__(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        self._writer = writer
        self.stdout = reader
        self.stderr = asyncio.StreamReader()
        self.stderr.feed_eof()

    @classmethod
    async def start(cls, request: dict[str, Any]) -> _RemoteWorker:
        root = get_settings().module_sandbox_dir
        assert root is not None
        deadline = asyncio.get_running_loop().time() + _CONNECT_TIMEOUT_S
        while True:  # the container may start a moment after the API
            try:
                reader, writer = await asyncio.open_unix_connection(str(root / CONTROL_SOCKET))
                break
            except OSError as exc:
                if asyncio.get_running_loop().time() > deadline:
                    raise SubprocessHostError(
                        "The module sandbox is not running (compose profile `sandbox`)."
                    ) from exc
                await asyncio.sleep(0.5)
        writer.write(json.dumps(request).encode() + b"\n")
        await writer.drain()
        return cls(reader, writer)

    @property
    def returncode(self) -> int | None:
        return -9 if self.stdout.at_eof() else None

    def kill(self) -> None:
        self._writer.close()

    terminate = kill

    async def wait(self) -> int:
        while self.returncode is None:
            await asyncio.sleep(0.05)
        return self.returncode


async def trial_start(folder: Path, manifest: Manifest) -> list[str]:
    """Start the module once and stop it again; return its routes. Raises with the
    module's own output when it does not come up."""
    bridge = SandboxBridge(manifest, folder)
    try:
        await bridge.start()
        return [
            f"{h['route']['method']} {h['route']['path']}"
            for h in bridge.handlers_meta
            if h.get("route")
        ]
    except SubprocessHostError as exc:
        output = "\n".join(bridge.last_output)
        raise ModuleInstallError(f"The module does not start. {exc}\n{output}") from exc
    finally:
        await bridge.stop()
