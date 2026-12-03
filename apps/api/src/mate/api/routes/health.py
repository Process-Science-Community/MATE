"""Health probes and their check registry (04-state-storage §3.8.3, 00-overview §4.4).

- ``GET /health``: static 200; compose, ``make lite``, the harness, the k8s startupProbe.
- ``GET /health/live``: 200 unless a registered liveness check fails (livenessProbe).
- ``GET /health/ready``: 200 iff startup finished, shutdown has not begun, the schema
  gate passed and every registered readiness check passes; else 503 (readinessProbe).

No probe touches the database: a failover must not restart or unready every pod.
Other components register checks during the lifespan (jobs J3/J9: worker draining,
fenced, claim-loop stalled) with ``register_readiness`` / ``register_liveness``; a
check returns True when healthy, and one that raises counts as failing. The
lifespan clears the registry on teardown.
"""

from __future__ import annotations

from collections.abc import Callable

import structlog
from fastapi import APIRouter
from fastapi.responses import JSONResponse

from mate.api import __version__
from mate.api.config import get_settings
from mate.api.instance import pod_name
from mate.api.schemas.common import HealthResponse
from mate.api.shutdown import is_ready as startup_finished
from mate.api.shutdown import is_shutting_down

log = structlog.get_logger(__name__)

CheckFn = Callable[[], bool]

_readiness: dict[str, CheckFn] = {}
_liveness: dict[str, CheckFn] = {}
_schema_ok = False


def register_readiness(name: str, fn: CheckFn) -> None:
    """Add a readiness check; ``/health/ready`` is 503 while it returns False."""
    if name in _readiness:
        raise ValueError(f"readiness check {name!r} registered twice")
    _readiness[name] = fn


def register_liveness(name: str, fn: CheckFn) -> None:
    """Add a liveness check; ``/health/live`` is 503 while it returns False."""
    if name in _liveness:
        raise ValueError(f"liveness check {name!r} registered twice")
    _liveness[name] = fn


def clear_checks() -> None:
    """Drop every registered check (lifespan teardown)."""
    _readiness.clear()
    _liveness.clear()


def set_schema_ok(ok: bool) -> None:
    """Set by the lifespan once the schema gate passed (04 §3.8.3)."""
    global _schema_ok
    _schema_ok = ok


def _failing(checks: dict[str, CheckFn]) -> list[str]:
    failing: list[str] = []
    for name, fn in list(checks.items()):
        try:
            ok = bool(fn())
        except Exception as exc:
            log.warning("health.check_raised", check=name, error=f"{type(exc).__name__}: {exc}")
            ok = False
        if not ok:
            failing.append(name)
    return failing


def readiness_failures() -> list[str]:
    """Why this process is not ready; empty when it is."""
    reasons: list[str] = []
    if is_shutting_down():
        reasons.append("shutting_down")
    elif not startup_finished():
        reasons.append("starting")
    if not _schema_ok:
        reasons.append("schema")
    reasons.extend(_failing(_readiness))
    return reasons


router = APIRouter(tags=["meta"])


@router.get("/health", response_model=HealthResponse)
async def health() -> HealthResponse:
    return HealthResponse(status="ok", version=__version__)


@router.get("/health/live", include_in_schema=False)
async def health_live() -> JSONResponse:
    failing = _failing(_liveness)
    body: dict[str, object] = {"status": "alive" if not failing else "failing", "pod": pod_name()}
    if failing:
        body["failing"] = failing
    return JSONResponse(body, status_code=503 if failing else 200)


@router.get("/health/ready", include_in_schema=False)
async def health_ready() -> JSONResponse:
    failing = readiness_failures()
    body: dict[str, object] = {
        "status": "ready" if not failing else "not_ready",
        "pod": pod_name(),
        "role": get_settings().role,
    }
    if failing:
        body["failing"] = failing
    return JSONResponse(body, status_code=503 if failing else 200)
