"""Readiness: can this process do its work right now?

``/health`` only proves that the process answers. This checks what a request needs:
the database, writable and sufficient disk space, a job runtime that picks jobs up and
the identity provider's signing keys. It is reachable without a login, so
:class:`ReadinessProbe` runs the checks once for any number of callers and reuses the
answer for a few seconds.
"""

from __future__ import annotations

import asyncio
import os
import shutil
import time
from collections.abc import Awaitable, Callable

import httpx
import structlog
from sqlalchemy import text

from mate.api.config import get_settings
from mate.api.db.engine import get_engine
from mate.api.jobs.runtime import get_job_runtime
from mate.api.schemas.common import ReadinessCheck, ReadinessReport

log = structlog.get_logger("readiness")

_CHECK_TIMEOUT_S = 2.0
_REUSE_S = 5.0

Check = Callable[[], Awaitable[None]]


async def _database() -> None:
    async with get_engine().connect() as connection:
        await connection.execute(text("SELECT 1"))


async def _disk() -> None:
    settings = get_settings()
    path = settings.data_dir
    free_mb = (await asyncio.to_thread(shutil.disk_usage, path)).free // 2**20
    if free_mb < settings.readiness_min_free_mb:
        raise RuntimeError(f"{free_mb} MB free, {settings.readiness_min_free_mb} MB needed")
    if not os.access(path, os.W_OK):
        raise RuntimeError("the data directory is not writable")


async def _jobs() -> None:
    if not get_job_runtime().is_alive():
        raise RuntimeError("no job worker is running")


async def _signing_keys() -> None:
    settings = get_settings()
    if settings.demo_mode:  # nobody logs in through Keycloak
        return
    async with httpx.AsyncClient(timeout=_CHECK_TIMEOUT_S) as client:
        response = await client.get(settings.keycloak_jwks_url)
    response.raise_for_status()
    if not response.json().get("keys"):
        raise RuntimeError("the identity provider returned no signing keys")


CHECKS: dict[str, Check] = {
    "database": _database,
    "disk": _disk,
    "jobs": _jobs,
    "signing_keys": _signing_keys,
}


async def _run(name: str, check: Check) -> ReadinessCheck:
    try:
        await asyncio.wait_for(check(), timeout=_CHECK_TIMEOUT_S)
    except TimeoutError:
        return ReadinessCheck(name=name, ok=False, detail=f"no answer in {_CHECK_TIMEOUT_S:g} s")
    except RuntimeError as exc:
        return ReadinessCheck(name=name, ok=False, detail=str(exc))
    except Exception as exc:
        # The type only: a driver's message can carry the host, the user or the URL.
        return ReadinessCheck(name=name, ok=False, detail=type(exc).__name__)
    return ReadinessCheck(name=name, ok=True)


class ReadinessProbe:
    def __init__(self) -> None:
        self._lock = asyncio.Lock()
        self._report: ReadinessReport | None = None
        self._checked_at = 0.0

    def _fresh(self) -> ReadinessReport | None:
        return self._report if time.monotonic() - self._checked_at < _REUSE_S else None

    async def report(self) -> ReadinessReport:
        if (report := self._fresh()) is not None:
            return report
        async with self._lock:
            if (report := self._fresh()) is not None:
                return report
            checks = await asyncio.gather(*(_run(name, check) for name, check in CHECKS.items()))
            report = ReadinessReport(ready=all(c.ok for c in checks), checks=checks)
            failed = {c.name: c.detail for c in checks if not c.ok}
            previous = self._report
            if failed and (previous is None or previous.checks != report.checks):
                log.warning("readiness.not_ready", **failed)
            elif not failed and previous is not None and not previous.ready:
                log.info("readiness.recovered")
            self._report, self._checked_at = report, time.monotonic()
            return report
