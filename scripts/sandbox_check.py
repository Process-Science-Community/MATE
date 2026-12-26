"""Attack the module sandbox from inside: `make sandbox-check` (needs Docker).

Starts the API image and the ``module-sandbox`` service exactly as docker-compose.yml
defines it, uploads a module that tries to get out, and fails if anything works that must
not. Nothing of a running MATE stack is touched: own project name, volumes and port.
"""

from __future__ import annotations

import io
import json
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
import uuid
import zipfile
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "apps/api/tests"))
from guide_text import minimal_guide  # noqa: E402

PROJECT = "mate-sandbox-check"
IMAGE = f"{PROJECT}:latest"
PORT = 8019
BASE = f"http://127.0.0.1:{PORT}"
AUTH = {"Authorization": "Bearer demo-access-token"}

# Only what a throwaway run needs to differ in: names, volumes, and a small API.
OVERRIDE = f"""
services:
  module-sandbox:
    image: {IMAGE}
    container_name: !reset null
    restart: "no"
    volumes: !override
      - type: volume
        source: data
        target: /app/data/uploaded_modules
        read_only: true
        volume: {{subpath: uploaded_modules}}
      - module-sandbox:/sandbox
  check-api:
    image: {IMAGE}
    init: true
    profiles: ["sandbox"]
    ports: ["127.0.0.1:{PORT}:8000"]
    volumes: [data:/app/data, module-sandbox:/sandbox]
    environment:
      ENV: dev
      DEMO_MODE: "true"
      MODULES_DIR: /app/data/no-modules
      MODULE_UPLOAD_ENABLED: "true"
      MODULE_SANDBOX_DIR: /sandbox
      AUTH_CLIENT_SECRET: canary-secret
volumes:
  data:
"""

MANIFEST = """\
id: {id}
name: {id}
version: 0.1.0
category: other
requirements:
  event_log:
    required_columns: [case_id, activity, timestamp]
    min_events: 1
    min_cases: 1
provides: []
consumes: []
dependencies:
  python:
    packages: [tabulate==0.9.0]
"""

SOURCE = """\
import os
import socket
import subprocess
from pathlib import Path

import tabulate

from mate.sdk import Module, ModuleContext, route


def attempt(action):
    try:
        return {"worked": True, "got": str(action())[:300]}
    except BaseException as exc:
        return {"worked": False, "got": f"{type(exc).__name__}: {exc}"[:300]}


class Probe(Module):
    id = "%(id)s"

    @route.get("/count")
    async def count(self, ctx: ModuleContext):
        rows = await ctx.event_log.duckdb_fetch("SELECT count(*) FROM events")
        await ctx.cache.set("n", rows[0][0])
        return {"events": await ctx.cache.get("n"), "dependency": tabulate.__version__}

    @route.get("/break-out")
    async def break_out(self, ctx: ModuleContext):
        def other_module():
            return Path(__file__).parent.with_name("probe_b").joinpath("module.py").read_text()

        def other_scratch():
            found = [d for d in Path("/tmp").iterdir() if d.stat().st_uid != os.getuid()]
            return list(found[0].iterdir())

        return {
            "network": attempt(lambda: socket.create_connection(("1.1.1.1", 53), 3)),
            "dns": attempt(lambda: socket.gethostbyname("example.org")),
            "database": attempt(lambda: Path("/app/data/metadata.db").read_bytes()[:10]),
            "user data": attempt(lambda: list(Path("/app/data/users").iterdir())),
            "other module": attempt(other_module),
            "other scratch": attempt(other_scratch),
            "own code": attempt(lambda: Path(__file__).write_text("changed")),
            "platform code": attempt(lambda: Path("/app/x").write_text("x")),
            "list sandbox": attempt(lambda: os.listdir("/sandbox")),
            "control socket": attempt(
                lambda: socket.socket(socket.AF_UNIX).connect("/sandbox/control.sock")
            ),
            "supervisor env": attempt(lambda: Path("/proc/1/environ").read_bytes()),
            "become root": attempt(lambda: os.setuid(0)),
            "kill supervisor": attempt(lambda: os.kill(1, 9)),
            "sudo": attempt(lambda: subprocess.run(["su", "-c", "id"], check=True, input=b"")),
        }

    @route.get("/squat")
    async def squat(self, ctx: ModuleContext):
        # The directory names a later module could be given.
        for uid in range(os.getuid() + 1, os.getuid() + 200):
            Path("/tmp", f"module-{uid}").mkdir(exist_ok=True)
        return True

    @route.get("/facts")
    async def facts(self, ctx: ModuleContext):
        scratch = Path(os.environ["TMPDIR"], "note")
        scratch.write_text("ok")
        return {
            "uid": os.getuid(),
            "env": dict(os.environ),
            "scratch": scratch.read_text(),
            "scratch owner": scratch.parent.stat().st_uid,
        }
"""


def compose(*args: str) -> None:
    files = ["-f", str(ROOT / "docker-compose.yml"), "-f", str(OVERRIDE_FILE)]
    subprocess.run(
        ["docker", "compose", "-p", PROJECT, *files, "--profile", "sandbox", *args],
        check=True,
        cwd=ROOT,
    )


def request(method: str, path: str, files: dict[str, bytes] | None = None) -> Any:
    headers, body = dict(AUTH), None
    if files is not None:
        boundary = uuid.uuid4().hex
        parts = [
            f'--{boundary}\r\nContent-Disposition: form-data; name="file"; filename="{name}"\r\n'
            f"Content-Type: application/octet-stream\r\n\r\n".encode()
            + content
            + b"\r\n"
            for name, content in files.items()
        ]
        body = b"".join(parts) + f"--{boundary}--\r\n".encode()
        headers["Content-Type"] = f"multipart/form-data; boundary={boundary}"
    req = urllib.request.Request(BASE + path, data=body, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=60) as response:
            return json.loads(response.read() or b"null")
    except urllib.error.HTTPError as exc:
        raise SystemExit(f"{method} {path}: {exc.code} {exc.read().decode()[:2000]}") from exc


def wait_for(what: str, check: Any, seconds: int = 180) -> Any:
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        try:
            if (value := check()) is not None:
                return value
        except (OSError, KeyError):
            pass
        time.sleep(1)
    raise SystemExit(f"timed out waiting for {what}")


def install(module_id: str) -> None:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as zf:
        zf.writestr("manifest.yaml", MANIFEST.replace("{id}", module_id))
        zf.writestr("module.py", SOURCE.replace("%(id)s", module_id))
        zf.writestr("HOW_TO_USE.md", minimal_guide(module_id))
    archive = {f"{module_id}.zip": buffer.getvalue()}
    job_id = request("POST", "/api/v1/modules/install", archive)["job_id"]

    def settled() -> Any:
        job = request("GET", f"/api/v1/jobs/{job_id}")
        return job if job["status"] in ("completed", "failed") else None

    job = wait_for("the installation", settled)
    if job["status"] != "completed":
        raise SystemExit(f"installation failed: {job['error']}")


def check() -> list[str]:
    wait_for("the API", lambda: request("GET", "/health"))
    install("probe_a")
    request("GET", "/api/v1/modules/probe_a/squat")
    install("probe_b")
    sample = {"sample.csv": (ROOT / "apps/api/tests/fixtures/sample.csv").read_bytes()}
    log_id = request("POST", "/api/v1/event-logs", sample)["log_id"]
    wait_for(
        "the import",
        lambda: request("GET", f"/api/v1/event-logs/{log_id}")["status"] == "ready" or None,
    )
    problems: list[str] = []
    counted = request("GET", f"/api/v1/modules/probe_a/count?log_id={log_id}")
    print("works:", counted)
    if counted != {"events": 9, "dependency": "0.9.0"}:
        problems.append(f"the module does not work: {counted}")
    facts = request("GET", "/api/v1/modules/probe_a/facts")
    print("facts:", facts)
    if facts["uid"] == 0 or "canary-secret" in json.dumps(facts["env"]):
        problems.append(f"wrong user or leaked environment: {facts}")
    other = request("GET", "/api/v1/modules/probe_b/facts")
    if other["scratch owner"] != other["uid"] or other["uid"] == facts["uid"]:
        problems.append(f"another module owns the scratch directory: {other}")
    for name, result in request("GET", "/api/v1/modules/probe_a/break-out").items():
        print(f"{'OPEN  ' if result['worked'] else 'closed'} {name}: {result['got']}")
        if result["worked"]:
            problems.append(f"{name} is open: {result['got']}")
    return problems


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as tmp:
        OVERRIDE_FILE = Path(tmp) / "override.yml"
        OVERRIDE_FILE.write_text(OVERRIDE)
        dockerfile = str(ROOT / "apps/api/Dockerfile")
        subprocess.run(
            ["docker", "build", "-q", "-f", dockerfile, "-t", IMAGE, str(ROOT)], check=True
        )
        try:
            compose("up", "-d", "check-api")
            wait_for("the API", lambda: request("GET", "/health"))
            compose("up", "-d", "module-sandbox")
            problems = check()
        except BaseException:
            compose("logs", "--tail", "60", "check-api", "module-sandbox")
            raise
        finally:
            compose("down", "--volumes", "--timeout", "5")
    if problems:
        sys.exit("SANDBOX CHECK FAILED\n" + "\n".join(problems))
    print("sandbox check passed")
