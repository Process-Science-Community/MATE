"""Liveness and readiness: what they check, and what an anonymous caller may learn."""

from __future__ import annotations

import asyncio
import json
import logging
import threading
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest
from httpx import ASGITransport, AsyncClient

from mate.api.config import get_settings
from mate.api.jobs.runtime import get_job_runtime
from mate.api.system import readiness


@pytest.fixture
def key_server(monkeypatch: pytest.MonkeyPatch) -> Iterator[list[str]]:
    """An identity provider that serves one signing key; yields the paths asked for."""
    asked: list[str] = []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            asked.append(self.path)
            self.send_response(200)
            self.end_headers()
            self.wfile.write(json.dumps({"keys": [{"kid": "k1"}]}).encode())

        def log_message(self, format: str, *args: object) -> None:
            pass

    server = HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    monkeypatch.setattr(get_settings(), "demo_mode", False)
    monkeypatch.setattr(
        get_settings(), "keycloak_jwks_url", f"http://127.0.0.1:{server.server_port}/certs"
    )
    monkeypatch.setattr(get_settings(), "readiness_min_free_mb", 1)
    # These tests are about the answers, not about how fast a busy test machine gives them.
    monkeypatch.setattr(readiness, "_CHECK_TIMEOUT_S", 30.0)
    yield asked
    server.shutdown()
    server.server_close()


@pytest.mark.asyncio
async def test_health_ok(client: AsyncClient) -> None:
    resp = await client.get("/health")
    assert resp.status_code == 200
    body = resp.json()
    assert body["status"] == "ok"
    assert "version" in body


@pytest.mark.asyncio
async def test_modules_empty(client: AsyncClient) -> None:
    resp = await client.get("/api/v1/modules")
    assert resp.status_code == 200
    assert resp.json() == []


@pytest.mark.asyncio
async def test_ready_asks_once_for_many_callers(client: AsyncClient, key_server: list[str]) -> None:
    """The route is public: a flood of requests must not become a flood of checks."""
    answers = await asyncio.gather(*(client.get("/health/ready") for _ in range(20)))
    assert {(a.status_code, a.text) for a in answers} == {(200, '{"status":"ready"}')}
    assert key_server == ["/certs"]


@pytest.mark.asyncio
@pytest.mark.parametrize("broken", ["database", "disk", "jobs", "signing_keys"])
async def test_not_ready_names_the_cause_to_admins_only(
    broken: str,
    client: AsyncClient,
    key_server: list[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from mate.api.auth import get_current_user

    from .conftest import make_user

    if broken == "database":

        def _refused() -> None:
            raise ConnectionRefusedError("db.internal:5432 user=mate")

        monkeypatch.setattr(readiness, "get_engine", _refused)
    elif broken == "disk":
        monkeypatch.setattr(get_settings(), "readiness_min_free_mb", 10**9)
    elif broken == "jobs":
        await get_job_runtime().stop()
    else:
        monkeypatch.setattr(get_settings(), "keycloak_jwks_url", "http://127.0.0.1:9/certs")

    anonymous = await client.get("/health/ready")
    assert (anonymous.status_code, anonymous.json()) == (503, {"status": "not_ready"})
    assert (await client.get("/health")).status_code == 200, "liveness must not depend on it"

    app = client._transport.app  # type: ignore[attr-defined]
    app.dependency_overrides[get_current_user] = lambda: make_user("someone")
    assert (await client.get("/api/v1/system/readiness")).status_code == 403
    app.dependency_overrides[get_current_user] = lambda: make_user("boss", ("user", "admin"))
    report = (await client.get("/api/v1/system/readiness")).json()
    assert [c["name"] for c in report["checks"] if not c["ok"]] == [broken]
    assert "db.internal" not in json.dumps(report)


@pytest.mark.asyncio
async def test_ready_without_startup_is_not_ready() -> None:
    """Before the lifespan ran there is no job runtime: 503, not a crash."""
    from mate.api.main import create_app

    transport = ASGITransport(app=create_app())
    async with AsyncClient(transport=transport, base_url="http://testserver") as bare:
        assert (await bare.get("/health/ready")).status_code == 503


def test_log_lines_are_json_without_the_probes(capsys: pytest.CaptureFixture[str]) -> None:
    """A traceback stays one line for the log reader; passing probes leave no line."""
    from mate.api.system.log_format import configure_stdlib_logging

    root, access, httpx_log = (logging.getLogger(n) for n in ("", "uvicorn.access", "httpx"))
    before = (root.handlers[:], root.level, access.filters[:], httpx_log.level)
    try:
        configure_stdlib_logging("info")
        line = '%s - "%s %s HTTP/%s" %d'
        access.info(line, "1.2.3.4", "GET", "/health/ready", "1.1", 200)
        access.info(line, "1.2.3.4", "GET", "/health/ready", "1.1", 503)
        try:
            raise ValueError("first\nsecond")
        except ValueError:
            root.exception("failed")
    finally:
        root.handlers[:], access.filters[:] = before[0], before[2]
        root.setLevel(before[1])
        httpx_log.setLevel(before[3])
    probe, failure = (json.loads(text) for text in capsys.readouterr().err.splitlines())
    assert probe["event"].endswith('"GET /health/ready HTTP/1.1" 503')
    assert (failure["event"], failure["level"]) == ("failed", "error")
    assert "second" in failure["exception"]
