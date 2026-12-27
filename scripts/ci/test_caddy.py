"""The production proxy configuration, run by a real Caddy in front of three stub servers.

Uses the `caddy` on PATH, else takes the binary out of the image production runs (Docker on
Linux). Run: `make ci-ops-docker`.
"""

from __future__ import annotations

import http.client
import os
import re
import shutil
import socket
import ssl
import subprocess
import threading
import time
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
MB = 1_000_000


def caddy_binary(folder: Path) -> str:
    if found := shutil.which("caddy"):
        return found
    prod = (REPO / "docker-compose.prod.yml").read_text()
    image = re.search(r"image: (caddy:\S+)", prod)
    assert image
    box = subprocess.run(
        ["docker", "create", image[1]], capture_output=True, text=True, check=True
    ).stdout.strip()
    try:
        subprocess.run(["docker", "cp", f"{box}:/usr/bin/caddy", str(folder)], check=True)
    finally:
        subprocess.run(["docker", "rm", box], check=True, stdout=subprocess.DEVNULL)
    return str(folder / "caddy")


def upstream(name: str) -> ThreadingHTTPServer:
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            left = int(self.headers.get("Content-Length") or 0)
            while left and (chunk := self.rfile.read(min(left, 1 << 20))):
                left -= len(chunk)
            self.send_response(200)
            self.end_headers()
            self.wfile.write(name.encode())

        do_POST = do_GET  # noqa: N815 (the name http.server looks for)

        def log_message(self, format: str, *args: object) -> None: ...

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


@pytest.fixture(scope="module")
def port(tmp_path_factory: pytest.TempPathFactory) -> Iterator[int]:
    root = tmp_path_factory.mktemp("caddy")
    servers = {name: upstream(name) for name in ("api", "web", "keycloak")}
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        own = probe.getsockname()[1]
    config = (REPO / "infra/caddy/Caddyfile").read_text()
    changes = {"\n:443 {": f"\n:{own} {{", "/srv/landing": str(REPO / "landing")}
    changes["{\n\t# We ship"] = "{\n\tadmin off\n\t# We ship"
    for name, internal in (("api", 8000), ("web", 3000), ("keycloak", 8080)):
        changes[f"{name}:{internal}"] = f"127.0.0.1:{servers[name].server_port}"
    for old, new in changes.items():
        assert old in config, f"{old!r} is gone from the Caddyfile; update this test"
        config = config.replace(old, new)
    (root / "Caddyfile").write_text(config)
    subprocess.run(
        [
            "openssl",
            "req",
            "-x509",
            "-newkey",
            "rsa:2048",
            "-nodes",
            "-days",
            "1",
            "-subj",
            "/CN=x",
            "-keyout",
            str(root / "privkey.pem"),
            "-out",
            str(root / "fullchain.pem"),
        ],
        check=True,
        capture_output=True,
    )
    args = [
        caddy_binary(root),
        "run",
        "--adapter",
        "caddyfile",
        "--config",
        str(root / "Caddyfile"),
    ]
    env = {**os.environ, "TLS_CERT_DIR": str(root), "XDG_DATA_HOME": str(root / "d")}
    env["XDG_CONFIG_HOME"] = str(root / "c")
    with (root / "log").open("w") as log:
        proxy = subprocess.Popen(args, env=env, stderr=log)
    try:
        deadline = time.monotonic() + 15
        while True:
            assert proxy.poll() is None, (root / "log").read_text()[-2000:]
            assert time.monotonic() < deadline, "caddy does not listen"
            try:
                socket.create_connection(("127.0.0.1", own), 1).close()
                break
            except OSError:
                time.sleep(0.05)
        yield own
    finally:
        proxy.terminate()
        proxy.wait(10)
        for server in servers.values():
            server.shutdown()


def ask(port: int, path: str, size: int = 0) -> tuple[int, str, dict[str, str]]:
    context = ssl._create_unverified_context()
    connection = http.client.HTTPSConnection("127.0.0.1", port, context=context, timeout=30)
    try:
        connection.request("POST" if size else "GET", path, body=bytes(size) if size else None)
        response = connection.getresponse()
        headers = {k.lower(): v for k, v in response.getheaders()}
        return response.status, response.read().decode(errors="replace"), headers
    finally:
        connection.close()


@pytest.mark.parametrize(
    ("path", "server"),
    [
        ("/api/v1/event-logs", "api"),
        ("/health", "api"),
        ("/health/ready", "api"),
        ("/mcp", "api"),
        ("/.well-known/oauth-protected-resource", "api"),
        ("/auth/realms/flows-funds", "keycloak"),
        ("/processes", "web"),
        ("/api/auth/session", "web"),
        # Only the two probes: nothing else at the API's root is public.
        ("/health/other", "web"),
        ("/openapi.json", "web"),
    ],
)
def test_each_path_reaches_its_server(port: int, path: str, server: str) -> None:
    status, body, _ = ask(port, path)
    assert (status, body) == (200, server)


def test_the_admin_console_is_not_public(port: int) -> None:
    assert ask(port, "/auth/admin/")[0] == 404
    assert ask(port, "/auth/realms/master")[0] == 404


@pytest.mark.parametrize(
    ("path", "size", "status"),
    [
        ("/api/v1/event-logs", 40 * MB, 200),
        ("/api/v1/modules/cv4cdd/models", 40 * MB, 200),
        ("/api/v1/dashboards", 6 * MB, 200),
        ("/api/v1/dashboards", 40 * MB, 413),
        ("/mcp", 40 * MB, 413),
        ("/processes", 6 * MB, 413),
        ("/auth/realms/flows-funds/protocol/openid-connect/token", 6 * MB, 413),
    ],
)
def test_request_bodies_are_limited(port: int, path: str, size: int, status: int) -> None:
    try:
        assert ask(port, path, size)[0] == status
    except (BrokenPipeError, ConnectionResetError, ssl.SSLError):
        # The proxy may hang up on the rest of a body it has already refused.
        assert status == 413


def test_security_headers(port: int) -> None:
    _, _, web = ask(port, "/processes")
    assert web["x-frame-options"] == "SAMEORIGIN"
    # The web app sends its own policy with a nonce per page; a second one would block it.
    assert "content-security-policy" not in web
    assert web["x-content-type-options"] == "nosniff"
    assert web["strict-transport-security"].startswith("max-age=")
    assert "camera=()" in web["permissions-policy"]
    assert web["cache-control"] == "no-store"
    # Set by the API and Keycloak themselves; a second policy would restrict theirs.
    assert "content-security-policy" not in ask(port, "/api/v1/x")[2]
