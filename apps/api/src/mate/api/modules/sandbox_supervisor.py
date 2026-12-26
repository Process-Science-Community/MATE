"""PID-1-side of the module sandbox: starts and stops workers inside the container.

Runs in the ``module-sandbox`` container (no network, read-only root, no secrets, all
capabilities dropped but SETUID/SETGID). The API connects to ``<dir>/control.sock`` once
per worker and sends one JSON line ``{"uid": 20001, "argv": [...], "env": {...}}``. This
process starts that command as that user and copies its output back. The connection *is*
the worker's lifetime: when the API closes it, or the worker exits, every process of the
user is killed and everything it left in ``/tmp`` removed.

Stdlib only and never imported by the API: it is run by file path::

    python -I -u sandbox_supervisor.py serve /sandbox
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import resource
import shutil
import signal
import sys
from pathlib import Path
from typing import Any

CONTROL_SOCKET = "control.sock"
SCRATCH_ROOT = Path("/tmp")
# Uids the API hands out, one per module. Never root, never a uid of the image.
UID_MIN, UID_MAX = 20001, 59999

_LIMITS = {
    resource.RLIMIT_CORE: 0,
    resource.RLIMIT_NOFILE: 1024,
    resource.RLIMIT_NPROC: 512,  # counts threads
    resource.RLIMIT_FSIZE: 2 * 1024**3,
}


def _start(argv: list[str]) -> None:
    """Child side, already running as the module's user: limits, scratch dir, exec."""
    for limit, value in _LIMITS.items():
        resource.setrlimit(limit, (value, value))
    # Through the environment, not argv, which other modules can read. Fails if it exists:
    # then it is not ours.
    scratch = Path(os.environ["TMPDIR"])
    scratch.mkdir(mode=0o700)
    os.chdir(scratch)
    os.execv(argv[0], argv)


def _clean() -> None:
    """Child side: kill everything else this user runs, then drop its files."""
    with contextlib.suppress(ProcessLookupError):
        os.kill(-1, signal.SIGKILL)
    for entry in SCRATCH_ROOT.iterdir():
        with contextlib.suppress(OSError):
            if entry.lstat().st_uid != os.getuid():
                continue
            if entry.is_dir() and not entry.is_symlink():
                shutil.rmtree(entry, ignore_errors=True)
            else:
                entry.unlink()


async def _as_user(uid: int, *args: str, **kwargs: object) -> asyncio.subprocess.Process:
    return await asyncio.create_subprocess_exec(
        sys.executable,
        "-I",
        __file__,
        *args,
        user=uid,
        group=uid,
        extra_groups=[],
        umask=0o077,
        start_new_session=True,
        stdin=asyncio.subprocess.DEVNULL,
        **kwargs,  # type: ignore[arg-type]
    )


async def _serve_one(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
    uid = 0
    try:
        request = json.loads(await reader.readline())
        uid = int(request["uid"])
        if not UID_MIN <= uid <= UID_MAX:
            uid = 0
            raise ValueError("uid out of range")
        await (await _as_user(uid, "clean")).wait()  # leftovers of a previous worker
        proc = await _as_user(
            uid,
            "start",
            *map(str, request["argv"]),
            env={str(k): str(v) for k, v in request["env"].items()},
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
        )
        assert proc.stdout is not None

        async def copy_output(stream: asyncio.StreamReader) -> None:
            while chunk := await stream.read(65536):
                writer.write(chunk)
                await writer.drain()

        tasks: list[asyncio.Task[Any]] = [
            asyncio.create_task(copy_output(proc.stdout)),
            asyncio.create_task(proc.wait()),
            asyncio.create_task(reader.read()),  # returns when the API hangs up
        ]
        _, pending = await asyncio.wait(tasks[1:], return_when=asyncio.FIRST_COMPLETED)
        if tasks[1] not in pending:  # exited by itself: pass on its last words
            await asyncio.wait([tasks[0]], timeout=2)
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
    except Exception as exc:
        with contextlib.suppress(Exception):
            writer.write(f"module sandbox: {type(exc).__name__}: {exc}\n".encode())
            await writer.drain()
    finally:
        if uid:
            await (await _as_user(uid, "clean")).wait()
        writer.close()


async def _serve(root: Path) -> None:
    # Modules' own directories below are 0750 root:<uid>; nobody may list them.
    root.chmod(0o711)
    path = root / CONTROL_SOCKET
    path.unlink(missing_ok=True)
    os.umask(0o177)  # the control socket is for root only
    server = await asyncio.start_unix_server(_serve_one, path=str(path))
    os.umask(0o022)
    print(f"module sandbox ready at {path}", flush=True)
    async with server:
        await server.serve_forever()


if __name__ == "__main__":
    if sys.argv[1] == "start":
        _start(sys.argv[2:])
    elif sys.argv[1] == "clean":
        _clean()
    else:
        asyncio.run(_serve(Path(sys.argv[2])))
