"""PID-1-side of the module sandbox: starts and stops workers inside the container.

Runs in the ``module-sandbox`` container (no network, read-only root, no secrets, all
capabilities dropped but three). The API connects to ``<dir>/control.sock`` once
per worker and sends one JSON line ``{"uid": 20001, "argv": [...], "env": {...}}``. This
process starts that command as that user and copies its output back. The connection *is*
the worker's lifetime: when the API closes it, or the worker exits, every process of the
user is killed and everything it left in ``/tmp`` removed.

A module gets ``MODULE_SANDBOX_MODULE_MEMORY`` (processes plus temporary files) and
``MODULE_SANDBOX_MODULE_CPUS`` of the container's share, so one cannot starve the others:
over the memory limit its worker is stopped, over the CPU limit it is paused until its
average is back under it. What a module uses is read from ``/proc``, so this holds against
greedy and broken code and the usual tricks, not against every way to hide memory: a
container per module would. The capabilities: SETUID/SETGID to start a worker as its user,
KILL to pause and end it.

Stdlib only and never imported by the API: it is run by file path::

    python -I -u sandbox_supervisor.py serve /sandbox
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import math
import os
import resource
import shutil
import signal
import sys
import time
from collections import defaultdict
from collections.abc import Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, NamedTuple

CONTROL_SOCKET = "control.sock"
SCRATCH_ROOT = Path("/tmp")
_IN_MEMORY = (SCRATCH_ROOT, Path("/dev/shm"))
_CGROUP = Path("/sys/fs/cgroup")
_CLOCK_TICKS = os.sysconf("SC_CLK_TCK") if hasattr(os, "sysconf") else 100
# What an entry in /tmp counts besides its content: empty files use up its inodes.
_ENTRY_BYTES = 10 * 1024
TICK_SECONDS = 0.1
# Uids the API hands out, one per module. Never root, never a uid of the image.
UID_MIN, UID_MAX = 20001, 59999

_LIMITS = {
    resource.RLIMIT_CORE: 0,
    resource.RLIMIT_NOFILE: 1024,
    resource.RLIMIT_NPROC: 512,  # counts threads
    resource.RLIMIT_FSIZE: 2 * 1024**3,
}


def _bytes(size: str) -> int:
    """``512m`` / ``1g`` / plain bytes, the way docker-compose.yml writes them."""
    text = size.strip().lower().removesuffix("b")
    unit = {"k": 1024, "m": 1024**2, "g": 1024**3}.get(text[-1:], 1)
    return int(float(text.rstrip("kmg")) * unit)


class _Process(NamedTuple):
    pid: int
    folder: Path  # in /proc; of a thread if the main one has ended
    uid: int
    started: int
    cpu: float  # seconds
    anonymous: int  # bytes


def _stat(folder: Path) -> list[bytes]:
    return (folder / "stat").read_bytes().rpartition(b")")[2].split()


def _ended(thread: Path) -> bool:
    try:
        return _stat(thread)[0] in b"ZX"
    except OSError:
        return True


def _processes() -> Iterator[_Process]:
    """Every living process. As bytes: its name may hold anything but a line feed."""
    for proc in Path("/proc").iterdir():
        if not proc.name.isdigit():
            continue
        folder = proc
        try:
            stat = _stat(proc)
            if stat[0] in b"ZX":
                # The main thread may end before the others; its memory shows only in theirs.
                if int(stat[17]) < 2:
                    continue
                threads = (proc / "task").iterdir()
                folder = next((t for t in threads if not _ended(t)), proc)
            lines = (folder / "status").read_bytes().split(b"\n")
            status = dict(line.split(b":", 1) for line in lines if b":" in line)
        except OSError:  # gone in the meantime
            continue
        yield _Process(
            pid=int(proc.name),
            folder=folder,
            uid=int(status[b"Uid"].split()[0]),
            started=int(stat[19]),
            cpu=(int(stat[11]) + int(stat[12])) / _CLOCK_TICKS,
            anonymous=int(status.get(b"RssAnon", b"0").split()[0]) * 1024,
        )


@dataclass
class _Worker:
    """What one module uses right now, and how much CPU time it may still spend."""

    over_memory: asyncio.Event = field(default_factory=asyncio.Event)
    processes: list[_Process] = field(default_factory=list[_Process])
    cpu: dict[tuple[int, int], float] = field(default_factory=dict[tuple[int, int], float])
    credit: float = math.inf  # cut to the most a module may save up at the first look
    paused: bool = False
    measuring: asyncio.Task[None] | None = None
    measured_at: float = 0.0
    fine: int = 0  # sum of `anonymous` at which the exact number was below the limit
    helper: int = 0  # pid of the process that measures; it runs as the same user


_workers: dict[int, _Worker] = {}
# A new worker of a module starts only after the cleanup behind its previous one.
_turns: defaultdict[int, asyncio.Lock] = defaultdict(asyncio.Lock)


def _cgroup_value(file: str, key: str) -> int | None:
    try:
        lines = (_CGROUP / file).read_text().splitlines()
    except OSError:  # cgroup v1
        return None
    return next((int(line.split()[1]) for line in lines if line.startswith(f"{key} ")), None)


def _shared_memory() -> int:
    """Bytes of everything in memory that belongs to no single process: files in /tmp and
    /dev/shm, shared memory. Of all modules together."""
    disks = [os.statvfs(root) for root in _IN_MEMORY]
    used = sum((d.f_blocks - d.f_bfree) * d.f_frsize for d in disks)
    entries = disks[0].f_files - disks[0].f_ffree
    return max(used, _cgroup_value("memory.stat", "shmem") or 0) + entries * _ENTRY_BYTES


def _signal(worker: _Worker, signum: int) -> None:
    for process in worker.processes:
        if process.pid != worker.helper:
            with contextlib.suppress(ProcessLookupError):
                os.kill(process.pid, signum)


class _CpuMeter:
    """CPU seconds per module since the last look."""

    def __init__(self) -> None:
        self._last_total = self._total()
        self._unseen = 0.0

    @staticmethod
    def _total() -> float:
        usage = _cgroup_value("cpu.stat", "usage_usec")
        return 0.0 if usage is None else usage / 1e6 - time.process_time()

    def spent(self) -> dict[int, float]:
        total = self._total()
        spent: dict[int, float] = {}
        changes: dict[int, int] = {}
        for uid, worker in _workers.items():
            now = {(p.pid, p.started): p.cpu for p in worker.processes}
            spent[uid] = sum(max(0.0, cpu - worker.cpu.get(key, 0.0)) for key, cpu in now.items())
            changes[uid] = len(now.keys() ^ worker.cpu.keys())
            worker.cpu = now
        # A process that ends between two looks takes its last seconds with it. What the
        # container used and nobody shows is charged to those whose processes come and go.
        self._unseen = max(-0.1, self._unseen + total - self._last_total - sum(spent.values()))
        self._last_total = total
        if self._unseen > 0.05:
            if everyone := sum(changes.values()):
                for uid, count in changes.items():
                    spent[uid] += self._unseen * count / everyone
            self._unseen = 0.0
        return spent


async def _enforce(memory_limit: int, cpus: float) -> None:
    """Hold every running module to its share, ten times a second."""
    last = time.monotonic()
    meter = _CpuMeter()
    while True:
        await asyncio.sleep(TICK_SECONDS)
        now = time.monotonic()
        elapsed, last = now - last, now
        if not _workers:
            continue
        for worker in _workers.values():
            worker.processes = []
        for process in _processes():
            if process.uid in _workers:
                _workers[process.uid].processes.append(process)
        shared = _shared_memory()
        spent = meter.spent()
        for uid, worker in _workers.items():
            if worker.over_memory.is_set():
                continue
            # Up to one second of saved time, so a short burst is not slowed down.
            worker.credit = min(cpus, worker.credit + cpus * elapsed - spent[uid])
            # Both are upper bounds: pages shared after a fork count once per process here,
            # and the files may be another module's. The exact number costs a process.
            anonymous = sum(p.anonymous for p in worker.processes)
            due = worker.measuring is None and now - worker.measured_at > 1
            if due and anonymous + shared > memory_limit:
                worker.measuring = asyncio.create_task(_check_memory(uid, worker, memory_limit))
            # Must not grow further while it is probably over.
            held = worker.measuring is not None and anonymous > max(memory_limit, worker.fine)
            if worker.credit < 0 or held:
                worker.paused = True
                _signal(worker, signal.SIGSTOP)  # again each time: it may have new processes
            elif worker.paused:
                worker.paused = False
                _signal(worker, signal.SIGCONT)


async def _check_memory(uid: int, worker: _Worker, limit: int) -> None:
    anonymous = sum(p.anonymous for p in worker.processes)
    try:
        if await _memory_of(uid, worker) <= limit:
            worker.fine = anonymous
        elif _workers.get(uid) is worker:
            _signal(worker, signal.SIGSTOP)
            worker.over_memory.set()
    finally:
        worker.measured_at = time.monotonic()
        worker.measuring = None


async def _memory_of(uid: int, worker: _Worker) -> float:
    """Bytes the module uses; infinite if it keeps us from counting them."""
    try:
        proc = await _as_user(
            uid,
            "measure",
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
        )
    except OSError:  # no process left in the container: not this module's doing alone
        return 0
    worker.helper = proc.pid
    try:
        proc.send_signal(signal.SIGCONT)  # a pause may have caught it while it started
        out, _ = await asyncio.wait_for(proc.communicate(), 5)
        return int(out)
    except (TimeoutError, ValueError, ProcessLookupError):
        with contextlib.suppress(ProcessLookupError):
            proc.kill()
        return math.inf
    finally:
        worker.helper = 0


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
    for entry in _own_files():
        with contextlib.suppress(OSError):
            if not entry.is_dir() or entry.is_symlink():
                entry.unlink()
                continue
            entry.chmod(0o700)
            for folder, names, _ in os.walk(entry):
                for name in names:
                    with contextlib.suppress(OSError):
                        os.chmod(os.path.join(folder, name), 0o700)
            shutil.rmtree(entry, ignore_errors=True)


def _own_files() -> list[Path]:
    found: list[Path] = []
    for entry in (e for root in _IN_MEMORY for e in root.iterdir()):
        with contextlib.suppress(OSError):
            if entry.lstat().st_uid == os.getuid():
                found.append(entry)
    return found


def _measure() -> None:
    """Child side: print the bytes of memory this user occupies. Whatever it cannot read
    ends it without a number; only a module that hides something causes that."""
    files: dict[tuple[int, int], int] = {}  # by device and inode: a file counts once
    entries = 0

    def add(stat: os.stat_result) -> None:
        files[stat.st_dev, stat.st_ino] = stat.st_blocks * 512

    def unreadable(error: OSError) -> None:
        if not isinstance(error, FileNotFoundError):
            raise error

    for entry in _own_files():
        with contextlib.suppress(FileNotFoundError):
            add(entry.lstat())
        entries += 1
        for folder, folders, names in os.walk(entry, onerror=unreadable):
            entries += len(folders) + len(names)
            for name in names:
                with contextlib.suppress(FileNotFoundError):
                    add(os.lstat(os.path.join(folder, name)))
    total = entries * _ENTRY_BYTES
    in_memory = {os.stat(root).st_dev for root in _IN_MEMORY}
    mapped: dict[tuple[int, int], int] = {}
    for process in _processes():
        if process.uid != os.getuid() or process.pid == os.getpid():
            continue
        proc = process.folder
        try:
            total += _pss(proc / "smaps_rollup", b"Pss_Anon")
            for fd in (proc / "fd").iterdir():  # deleted but open files, and memfds
                with contextlib.suppress(FileNotFoundError):
                    if fd.stat().st_dev in in_memory or os.readlink(fd).startswith("/memfd:"):
                        add(fd.stat())
            if _pss(proc / "smaps_rollup", b"Pss_Shmem"):
                for key, size in _shared_mappings(proc / "smaps"):
                    mapped[key] = mapped.get(key, 0) + size
        except (FileNotFoundError, ProcessLookupError):  # ended
            continue
        except PermissionError:
            if any(p.pid == process.pid for p in _processes()):
                raise
    total += sum(files.values())
    total += sum(size for key, size in mapped.items() if key not in files)
    print(total)


def _pss(path: Path, name: bytes) -> int:
    """One kB field of a smaps file, in bytes."""
    for line in path.read_bytes().split(b"\n"):
        if line.startswith(name + b":"):
            return int(line.split()[1]) * 1024
    return 0


_SHARED = (b"/dev/zero", b"/SYSV", b"/memfd:", b"/tmp/", b"/dev/shm/")


def _shared_mappings(path: Path) -> Iterator[tuple[tuple[int, int], int]]:
    """Shared memory a process has mapped: (device, inode) and its part of the bytes."""
    key: tuple[int, int] | None = None
    for line in path.read_bytes().split(b"\n"):
        parts = line.split(maxsplit=5)
        if parts and not parts[0].endswith(b":"):  # the head of a mapping
            key = None
            if len(parts) == 6 and parts[5].startswith(_SHARED):
                major, minor = parts[3].split(b":")
                key = os.makedev(int(major, 16), int(minor, 16)), int(parts[4])
        elif key is not None and parts and parts[0] == b"Pss:":
            yield key, int(parts[1]) * 1024


async def _clean_up(uid: int) -> None:
    """End every process of the user and remove its files. The killing is done from here:
    a process of the same user could stop the one that cleans."""
    while True:
        for process in _processes():
            if process.uid == uid:
                with contextlib.suppress(ProcessLookupError):
                    os.kill(process.pid, signal.SIGKILL)
        with contextlib.suppress(OSError, TimeoutError):  # no process left; stopped by one
            proc = await _as_user(uid, "clean")
            await asyncio.wait_for(proc.wait(), 30)
            if proc.returncode == 0 and all(p.uid != uid for p in _processes()):
                return
        await asyncio.sleep(TICK_SECONDS)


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
    try:
        request = json.loads(await reader.readline())
        uid = int(request["uid"])
        if not UID_MIN <= uid <= UID_MAX:
            raise ValueError("uid out of range")
        async with _turns[uid]:
            await _run_worker(uid, request, reader, writer)
    except Exception as exc:
        with contextlib.suppress(Exception):
            writer.write(f"module sandbox: {type(exc).__name__}: {exc}\n".encode())
            await writer.drain()
    finally:
        writer.close()


async def _run_worker(
    uid: int, request: dict[str, Any], reader: asyncio.StreamReader, writer: asyncio.StreamWriter
) -> None:
    try:
        await _clean_up(uid)  # leftovers of a previous worker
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

        worker = _workers[uid] = _Worker()
        tasks: list[asyncio.Task[Any]] = [
            asyncio.create_task(copy_output(proc.stdout)),
            asyncio.create_task(proc.wait()),
            asyncio.create_task(reader.read()),  # returns when the API hangs up
            asyncio.create_task(worker.over_memory.wait()),
        ]
        _, pending = await asyncio.wait(tasks[1:], return_when=asyncio.FIRST_COMPLETED)
        if tasks[1] not in pending:  # exited by itself: pass on its last words
            await asyncio.wait([tasks[0]], timeout=2)
        if worker.over_memory.is_set():
            limit = os.environ["MODULE_SANDBOX_MODULE_MEMORY"]
            writer.write(f"\nmodule sandbox: stopped, it used more than {limit} memory\n".encode())
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(writer.drain(), 2)
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
    finally:
        _workers.pop(uid, None)  # before the cleanup, which runs as the same user
        await _clean_up(uid)


def _give_up(task: asyncio.Task[None]) -> None:
    print(f"module sandbox: enforcing the limits failed: {task.exception()!r}", flush=True)
    os._exit(1)


async def _serve(root: Path) -> None:
    # Shared with the API through this process's group, which no module's user is in: the
    # API makes the modules' directories here and connects to the control socket. A module's
    # own directory is readable to its user alone, and nobody else may list this one.
    os.chown(root, -1, os.getegid())
    root.chmod(0o771)
    path = root / CONTROL_SOCKET
    path.unlink(missing_ok=True)
    os.umask(0o117)
    server = await asyncio.start_unix_server(_serve_one, path=str(path))
    os.umask(0o022)
    print(f"module sandbox ready at {path}", flush=True)
    limits = _enforce(
        _bytes(os.environ["MODULE_SANDBOX_MODULE_MEMORY"]),
        float(os.environ["MODULE_SANDBOX_MODULE_CPUS"]),
    )
    enforcing = asyncio.create_task(limits)
    # Without the limits the sandbox must not go on: end, and let Docker restart it.
    enforcing.add_done_callback(_give_up)
    async with server:
        await server.serve_forever()


if __name__ == "__main__":
    if sys.argv[1] == "start":
        _start(sys.argv[2:])
    elif sys.argv[1] == "clean":
        _clean()
    elif sys.argv[1] == "measure":
        _measure()
    else:
        asyncio.run(_serve(Path(sys.argv[2])))
