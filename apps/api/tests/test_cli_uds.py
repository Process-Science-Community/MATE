"""`mate-api --uds` (01-foundation F4): the multi-process harness drives real
processes over Unix sockets, so the flag must serve the real app."""

from __future__ import annotations

import os
import subprocess
import sys
import time
from pathlib import Path

import httpx
import pytest

REPO = Path(__file__).resolve().parents[3]


def test_cli_uds_serves_health(tmp_path: Path) -> None:
    sock = tmp_path / "api.sock"
    modules = tmp_path / "modules"
    modules.mkdir()
    env = {
        **os.environ,
        "DATA_DIR": str(tmp_path / "data"),
        "DATABASE_URL": f"sqlite+aiosqlite:///{tmp_path / 'meta.db'}",
        "MODULES_DIR": str(modules),
    }
    # Boot as `make lite` does: migrate, then serve.
    subprocess.run(
        [sys.executable, "-m", "alembic", "-c", "apps/api/alembic.ini", "upgrade", "head"],
        cwd=REPO,
        env=env,
        check=True,
        capture_output=True,
    )
    proc = subprocess.Popen(
        [sys.executable, "-m", "mate.api.cli", "--uds", str(sock)],
        cwd=REPO,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
    )
    try:
        deadline = time.monotonic() + 60
        status = None
        with httpx.Client(transport=httpx.HTTPTransport(uds=str(sock)), base_url="http://m") as c:
            while time.monotonic() < deadline and proc.poll() is None:
                if sock.exists():
                    try:
                        status = c.get("/health").status_code
                        break
                    except httpx.TransportError:
                        pass
                time.sleep(0.05)
        assert status == 200, proc.stdout.read().decode() if proc.poll() is not None else status
    finally:
        proc.terminate()
        proc.wait(20)


def test_cli_passes_graceful_shutdown_setting_to_uvicorn(monkeypatch: pytest.MonkeyPatch) -> None:
    """k8s gives in-flight streams 60 s (API_GRACEFUL_SHUTDOWN_S, 03-bus §3.9);
    a hard-coded uvicorn timeout would cut them at 10 s."""
    from mate.api import cli
    from mate.api.config import get_settings

    seen: dict[str, object] = {}

    class _Server:
        should_exit = False

        def __init__(self, config: object) -> None:
            pass

        def run(self) -> None:
            pass

    def _config(*args: object, **kwargs: object) -> object:
        seen.update(kwargs)
        return object()

    monkeypatch.setattr(get_settings(), "api_graceful_shutdown_s", 60)
    monkeypatch.setattr(cli.uvicorn, "Config", _config)
    monkeypatch.setattr(cli.uvicorn, "Server", _Server)
    monkeypatch.setattr(cli, "set_shutdown_probe", lambda probe: None)  # process-global
    monkeypatch.setattr(sys, "argv", ["mate-api", "--uds", "/tmp/never.sock"])
    cli.main()
    assert seen["timeout_graceful_shutdown"] == 60
