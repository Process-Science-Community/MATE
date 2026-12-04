"""`mate-api --uds` (01-foundation F4): the multi-process harness drives real
processes over Unix sockets, so the flag must serve the real app."""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import tempfile
import time
from collections.abc import Iterator
from pathlib import Path

import httpx
import pytest

REPO = Path(__file__).resolve().parents[3]


@pytest.fixture
def sock() -> Iterator[Path]:
    """A socket path under a short temp dir: pytest's tmp_path on macOS is longer
    than AF_UNIX allows (104 bytes), so binding there fails before the app starts."""
    d = Path(tempfile.mkdtemp(prefix="mate-uds-"))
    try:
        yield d / "api.sock"
    finally:
        shutil.rmtree(d, ignore_errors=True)


def _migrated_env(tmp_path: Path, **extra: str) -> dict[str, str]:
    """A fresh SQLite DB and an empty modules dir, migrated as `make lite` does."""
    modules = tmp_path / "modules"
    modules.mkdir()
    env = {
        **os.environ,
        "DATA_DIR": str(tmp_path / "data"),
        "DATABASE_URL": f"sqlite+aiosqlite:///{tmp_path / 'meta.db'}",
        "MODULES_DIR": str(modules),
        **extra,
    }
    subprocess.run(
        [sys.executable, "-m", "alembic", "-c", "apps/api/alembic.ini", "upgrade", "head"],
        cwd=REPO,
        env=env,
        check=True,
        capture_output=True,
    )
    return env


def test_cli_uds_serves_health(tmp_path: Path, sock: Path) -> None:
    env = _migrated_env(tmp_path)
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
        started = True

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


def test_cli_exits_nonzero_when_startup_fails(tmp_path: Path, sock: Path) -> None:
    """A failed lifespan startup must not look like a clean exit: k8s, compose
    `restart: on-failure` and `alembic ... && exec mate-api` all read the exit code.
    `uvicorn.Server.run()` returns normally after "Application startup failed", so
    the CLI has to turn that into uvicorn's STARTUP_FAILURE (3) itself."""
    # MODULES_REQUIRED names a module that does not exist: the lifespan raises
    # ModulesRequiredError after the DB and the bus are up (a real startup abort).
    env = _migrated_env(tmp_path, MODULES_REQUIRED="no_such_module")
    proc = subprocess.run(
        [sys.executable, "-m", "mate.api.cli", "--uds", str(sock)],
        cwd=REPO,
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
    )
    out = proc.stdout + proc.stderr
    assert "modules.required_failed" in out, out
    assert proc.returncode == 3, (proc.returncode, out[-2000:])
