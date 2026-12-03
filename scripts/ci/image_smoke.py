#!/usr/bin/env python3
"""Run a built image the way the cluster does and check that it serves.

    python3 scripts/ci/image_smoke.py --image REF --kind {api,landing,web}
    python3 scripts/ci/image_smoke.py --build --kind landing   # build from this checkout first

Every container runs with the cluster's constraints (Gatekeeper hardened_default):
`--read-only --cap-drop ALL --security-opt no-new-privileges --user <uid>:<gid>`, with a
tmpfs only where the manifests mount an emptyDir. A write anywhere else fails here
before it fails in a pod. Spec: docs/k8s/ha/06-images-ci.md §3.7.

Kinds implemented so far: api (HA I4), web (HA I7), landing (HA I11). The others land
with their image steps.
Stdlib only; exit 0 = every assertion held, 1 = a failure (printed), 2 = usage/docker error.
"""

from __future__ import annotations

import argparse
import gzip
import http.client
import json
import os
import re
import subprocess
import sys
import threading
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, cast
from urllib.parse import urlparse

REPO = Path(__file__).resolve().parents[2]

# Condition polls only (no fixed sleeps): the deadline bounds how long a container
# may take to answer its probe before the smoke counts it as broken.
READY_DEADLINE_S = 30.0


@dataclass(frozen=True)
class Kind:
    dockerfile: str
    uid: str
    port: int
    tmpfs: tuple[str, ...]
    check: Callable[[Runner], None]
    env: dict[str, str] = field(default_factory=dict)
    # A kind that needs more than "start one container, probe it" (fixtures, one-off
    # containers, restarts) runs its whole smoke itself; `check` is then unused.
    smoke: Callable[[str], int] | None = None


@dataclass
class Runner:
    image: str
    kind: str
    host: str = "127.0.0.1"
    port: int = 0
    container: str = ""
    failures: list[str] = field(default_factory=list)
    logs: list[str] = field(default_factory=list)  # container output, for the stray-write scan
    metrics: dict[str, object] = field(default_factory=dict)

    def expect(self, ok: bool, what: str) -> None:
        print(f"  {'ok  ' if ok else 'FAIL'} {what}")
        if not ok:
            self.failures.append(what)

    def get(self, path: str, headers: dict[str, str] | None = None) -> tuple[int, dict[str, str]]:
        status, h, _ = self.request("GET", path, headers=headers)
        return status, h

    def request(
        self,
        method: str,
        path: str,
        body: bytes | None = None,
        headers: dict[str, str] | None = None,
        timeout: float = 10,
    ) -> tuple[int, dict[str, str], bytes]:
        conn = http.client.HTTPConnection(self.host, self.port, timeout=timeout)
        try:
            # Accept-Encoding as a browser sends it, so gzip is exercised too.
            conn.request(
                method, path, body=body, headers={"Accept-Encoding": "gzip", **(headers or {})}
            )
            resp = conn.getresponse()
            data = resp.read()
            headers = {k.lower(): v for k, v in resp.getheaders()}
            if headers.get("content-encoding") == "gzip":
                data = gzip.decompress(data)
            return resp.status, headers, data
        finally:
            conn.close()

    def exec(self, *cmd: str) -> str:
        return docker("exec", self.container, *cmd).stdout


def docker(*args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
    return subprocess.run(["docker", *args], capture_output=True, text=True, check=check)


def docker_host() -> str:
    """Where published ports are reachable: the daemon's host for a remote/dind daemon."""
    url = os.environ.get("DOCKER_HOST", "")
    if url.startswith("tcp://"):
        return urlparse(url).hostname or "127.0.0.1"
    return "127.0.0.1"


# --- landing -----------------------------------------------------------------

LANDING_HEADERS = {
    "x-content-type-options": "nosniff",
    "referrer-policy": "strict-origin-when-cross-origin",
    "x-frame-options": "SAMEORIGIN",
}


def check_landing(r: Runner) -> None:
    status, _ = r.get("/healthz")
    r.expect(status == 200, f"/healthz -> 200 (got {status})")

    status, h = r.get("/")
    r.expect(status == 200, f"/ -> 200 (got {status})")
    r.expect(h.get("content-type", "").startswith("text/html"), "/ is text/html")
    for name, value in LANDING_HEADERS.items():
        r.expect(h.get(name) == value, f"/ has {name}: {value} (got {h.get(name)!r})")
    # The HTML must never be cached (the VM sends the same); a cached page keeps
    # pointing at replaced assets.
    r.expect(
        h.get("cache-control") == "no-store",
        f"/ Cache-Control no-store ({h.get('cache-control')!r})",
    )
    r.expect(h.get("content-encoding") == "gzip", "/ is gzip-compressed")

    assets = sorted(r.exec("ls", "/usr/share/nginx/html/assets").split())
    asset = next((a for a in assets if "." in a), None)
    r.expect(asset is not None, "the image carries landing/assets/")
    if asset:
        status, h = r.get(f"/assets/{asset}")
        r.expect(status == 200, f"/assets/{asset} -> 200 (got {status})")
        r.expect(
            h.get("cache-control") == "public, max-age=3600",
            f"/assets/* Cache-Control public, max-age=3600 (got {h.get('cache-control')!r})",
        )
        r.expect(h.get("x-content-type-options") == "nosniff", "/assets/* keeps nosniff")

    # Behind the gateway the pod's host:port means nothing to a browser: the
    # redirect must be relative, as Caddy's is.
    status, h = r.get("/docs")
    r.expect(status == 308, f"/docs -> 308 (got {status})")
    r.expect(h.get("location") == "/docs/", f"/docs Location is /docs/ (got {h.get('location')!r})")
    status, _ = r.get("/docs/")
    r.expect(status == 200, f"/docs/ -> 200 (got {status})")

    # Sources and build inputs are not part of the site.
    for path in ("/nginx.conf", "/Dockerfile", "/README.md", "/docs/build.mjs", "/docs/content/"):
        status, _ = r.get(path)
        r.expect(status == 404, f"{path} -> 404 (got {status})")


# --- api -----------------------------------------------------------------------
# docs/k8s/ha/06-images-ci.md §3.3 (writable paths) and §4.2 (contract): uid 10001,
# emptyDirs at /tmp (exec: module workers, the JVM) and /app/data, the RWX volume at
# /app/shared. Everything else is the read-only image.

API_UID = "10001:10001"
API_TMPFS = ("/tmp:exec", "/app/data:uid=10001,gid=10001", "/app/shared:uid=10001,gid=10001")
API_INDEX = "/app/modules/.prebuilt-index.json"
API_TOKEN = {"Authorization": "Bearer demo-access-token"}  # the DEMO_MODE sentinel
# Fixture database, not the image under test, so it runs unhardened. Postgres 16 as
# in the spec; the alpine variant is the one compose and `make ci-pg` already pull.
PG_IMAGE = os.environ.get("SMOKE_PG_IMAGE", "postgres:16-alpine")
# What the cluster sets on every api pod, plus the smoke's demo login. ENV=dev because
# config.py refuses DEMO_MODE under ENV=prod (the image default), and the demo token
# is the only way in without a Keycloak.
API_ENV = {
    "ENV": "dev",
    "DEMO_MODE": "true",
    "DEMO_ADMIN": "true",
    "MODULES_REQUIRED": "*",
    "STORAGE_MODE": "local",
    "MATE_CV4CDD_MODEL_DIR": "/app/shared/cv4cdd-models",
}
# One module per path a precompute can take, with the index fields that make it that
# path (re-checked, so a module changing kind cannot hollow the smoke out).
# `performance` (the spec's pick) has no precompute job; `complexity` stands in for
# "in_process, no venv".
API_RUN_MODULES: dict[str, dict[str, object]] = {
    "complexity": {"runtime": "python", "isolation": "in_process", "venv": False},
    "discovery": {"runtime": "python", "isolation": "in_process", "venv": True},
    "performance_java": {"runtime": "jvm"},
}
API_HEALTH_DEADLINE_S = 600.0  # §3.7; the measured value sizes the startupProbe
API_RUN_DEADLINE_S = 300.0
API_STOP_DEADLINE_S = 30.0
# A write outside the tmpfs mounts fails with EROFS (EACCES where the image is
# root-owned a-w); code that swallows the error still logs it. A hit means a path has
# to move to /tmp, /app/data or /app/shared.
STRAY_WRITE = re.compile(r"Read-only file system|\[Errno 30\]|\[Errno 13\] Permission denied")


def hardened(uid: str, tmpfs: tuple[str, ...]) -> list[str]:
    """The pod securityContext as docker flags (Gatekeeper hardened_default)."""
    flags = ["--read-only", "--cap-drop", "ALL", "--security-opt", "no-new-privileges"]
    flags += ["--user", uid]
    for path in tmpfs:
        flags += ["--tmpfs", path]
    return flags


def env_flags(env: dict[str, str]) -> list[str]:
    return [f for k, v in env.items() for f in ("-e", f"{k}={v}")]


def smoke_xes(cases: int = 60) -> bytes:
    """An XES log big enough for every module's minimum-size gate (discovery needs 50
    events, performance_java 10): `cases` traces of 5 events, two variants, four
    resources. apps/api/tests/fixtures/sample.xes has 9 events, too few."""
    t0 = 1_767_225_600  # 2026-01-01T00:00:00Z
    acts = ("register", "check", "decide", "notify", "archive")
    out = ['<?xml version="1.0" encoding="UTF-8"?>', '<log xes.version="1.0">']
    for c in range(cases):
        out.append(f'<trace><string key="concept:name" value="case-{c}"/>')
        seq = acts if c % 3 else ("register", "decide", "check", "notify", "archive")
        for i, act in enumerate(seq):
            ts = time.strftime(
                "%Y-%m-%dT%H:%M:%SZ", time.gmtime(t0 + c * 3600 + i * 780 + (c % 7) * 60)
            )
            out.append(
                f'<event><string key="concept:name" value="{act}"/>'
                f'<string key="org:resource" value="r{(c + i) % 4}"/>'
                f'<date key="time:timestamp" value="{ts}"/></event>'
            )
        out.append("</trace>")
    out.append("</log>")
    return "\n".join(out).encode()


def multipart(field_name: str, filename: str, payload: bytes) -> tuple[bytes, str]:
    boundary = f"mate-smoke-{uuid.uuid4().hex}"
    head = (
        f'--{boundary}\r\nContent-Disposition: form-data; name="{field_name}"; '
        f'filename="{filename}"\r\nContent-Type: application/octet-stream\r\n\r\n'
    )
    body = head.encode() + payload + f"\r\n--{boundary}--\r\n".encode()
    return body, f"multipart/form-data; boundary={boundary}"


def _mib(text: str) -> float:
    m = re.fullmatch(r"([\d.]+)\s*([KMGT]?i?B)", text)
    if not m:
        return 0.0
    scale = {"B": 1 / 2**20, "KiB": 1 / 1024, "MiB": 1.0, "GiB": 1024.0, "TiB": 2.0**20}
    return float(m.group(1)) * scale.get(m.group(2), 0.0)


class Sampler(threading.Thread):
    """Peak /tmp (du) and memory every 2 s while the smoke drives the api: inputs
    for the emptyDir sizeLimit and the container limits (§3.7 (3))."""

    def __init__(self, container: str) -> None:
        super().__init__(daemon=True)
        self.container = container
        self.done = threading.Event()
        self.peak_tmp_kib = 0
        self.peak_mem = ("0B", 0.0)

    def run(self) -> None:
        while not self.done.is_set():
            du = docker("exec", self.container, "du", "-sk", "/tmp", check=False).stdout.split()
            if du and du[0].isdigit():
                self.peak_tmp_kib = max(self.peak_tmp_kib, int(du[0]))
            stats = docker(
                "stats", "--no-stream", "--format", "{{.MemUsage}}", self.container, check=False
            )
            mem = stats.stdout.split("/")[0].strip()
            if _mib(mem) > self.peak_mem[1]:
                self.peak_mem = (mem, _mib(mem))
            self.done.wait(2)


def wait_http(r: Runner, path: str, deadline_s: float) -> float:
    """Seconds until `path` answers 200; RuntimeError if the container exits first."""
    start = time.monotonic()
    last = "no answer"
    while time.monotonic() - start < deadline_s:
        state = docker("inspect", "-f", "{{.State.Running}}", r.container).stdout.strip()
        if state != "true":
            raise RuntimeError(f"container exited before {path} answered 200 ({last})")
        try:
            status, _ = r.get(path)
            if status == 200:
                return time.monotonic() - start
            last = f"HTTP {status}"
        except OSError as exc:
            last = str(exc)
        time.sleep(0.5)  # poll interval of a deadline-bounded condition poll
    raise RuntimeError(f"{path} not 200 within {deadline_s:.0f}s ({last})")


def sigterm_exits_zero(r: Runner, deadline_s: float) -> None:
    """`docker kill -s TERM` (what the kubelet sends): the container must exit 0 within
    *deadline_s*. A PID 1 that does not forward the signal never exits on its own; k8s
    would SIGKILL it at the end of the grace period."""
    start = time.monotonic()
    docker("kill", "--signal", "TERM", r.container)
    try:
        waited = subprocess.run(
            ["docker", "wait", r.container], capture_output=True, text=True, timeout=deadline_s
        )
        code = waited.stdout.strip()
    except subprocess.TimeoutExpired:
        code = "none (still running)"
    stop_s = time.monotonic() - start
    r.metrics["sigterm_exit_s"] = round(stop_s, 1)
    r.expect(
        code == "0",
        f"SIGTERM: exit {code} after {stop_s:.1f}s (want 0 within {deadline_s:.0f}s)",
    )


def json_call(r: Runner, method: str, path: str, payload: object = None) -> tuple[int, Any]:
    body = None if payload is None else json.dumps(payload).encode()
    headers = {**API_TOKEN, "Content-Type": "application/json"}
    status, _, data = r.request(method, path, body=body, headers=headers, timeout=60)
    try:
        return status, json.loads(data) if data else None
    except ValueError:
        return status, data.decode(errors="replace")


def run_api(r: Runner, name: str, network: str, flags: list[str]) -> None:
    """Start the api detached (default CMD) and point `r` at its published port."""
    r.container = docker(
        "run", "-d", "--name", name, "--network", network, *flags, "-p", publish(r, 8000), r.image
    ).stdout.strip()
    mapped = docker("port", r.container, "8000/tcp", check=False).stdout.split()
    if not mapped:
        raise RuntimeError(f"{name} exited at start (no published port)")
    r.port = int(mapped[0].rsplit(":", 1)[1])


def oneoff(r: Runner, network: str, flags: list[str], *cmd: str) -> int:
    out = docker("run", "--rm", "--network", network, *flags, r.image, *cmd, check=False)
    r.logs.append(out.stdout + out.stderr)
    return out.returncode


def collect_logs(r: Runner) -> str:
    logs = docker("logs", r.container, check=False)
    r.logs.append(logs.stdout + logs.stderr)
    return logs.stdout + logs.stderr


def check_api_modules(r: Runner, index: dict[str, dict[str, Any]]) -> None:
    status, listed = json_call(r, "GET", "/api/v1/modules")
    ids = {m["id"] for m in listed} if status == 200 and isinstance(listed, list) else set()
    missing = sorted(set(index) - ids)
    r.expect(
        status == 200 and not missing,
        f"/api/v1/modules lists all {len(index)} indexed ids (status {status}, missing {missing})",
    )

    panels = {m: str(e["panel_sha256"]) for m, e in index.items() if e.get("panel_sha256")}
    r.expect(bool(panels), f"the index records panel bundles ({len(panels)})")
    bad: list[str] = []
    for mid, sha in sorted(panels.items()):
        path = f"/api/v1/modules/{mid}/assets/panel.js"
        status, h = r.get(path, API_TOKEN)
        etag = h.get("etag", "")
        # The content ETag is the indexed sha256 of the baked bundle (§3.4): equal
        # across replicas of one image, different whenever the bytes differ.
        if status != 200 or etag != f'"sha256-{sha[:32]}"':
            bad.append(f"{mid}: {status} etag={etag!r}")
            continue
        status, _ = r.get(path, {**API_TOKEN, "If-None-Match": etag})
        if status != 304:
            bad.append(f"{mid}: revalidation {status}")
    r.expect(not bad, f"{len(panels)} panel.js: 200 + content ETag, 304 on If-None-Match {bad}")


def check_api_runs(r: Runner, index: dict[str, dict[str, Any]]) -> None:
    for mid, want in API_RUN_MODULES.items():
        got = {k: index.get(mid, {}).get(k) for k in want}
        r.expect(got == want, f"{mid} is still a {want} module (index: {got})")

    body, ctype = multipart("file", "smoke.xes", smoke_xes())
    headers = {**API_TOKEN, "Content-Type": ctype}
    status, _, data = r.request("POST", "/api/v1/event-logs", body, headers, timeout=60)
    r.expect(status == 202, f"upload smoke.xes -> 202 (got {status})")
    if status != 202:
        return
    log_id = json.loads(data)["log_id"]

    deadline = time.monotonic() + API_RUN_DEADLINE_S
    log_status = None
    while time.monotonic() < deadline and log_status not in ("ready", "failed"):
        _, detail = json_call(r, "GET", f"/api/v1/event-logs/{log_id}")
        log_status = detail.get("status") if isinstance(detail, dict) else None
        time.sleep(0.5)  # poll interval of a deadline-bounded condition poll
    r.expect(log_status == "ready", f"the log imports (status {log_status})")
    if log_status != "ready":
        return

    runs_path = f"/api/v1/event-logs/{log_id}/module-runs"
    for mid in API_RUN_MODULES:
        status, _ = json_call(r, "POST", f"{runs_path}/{mid}", {})
        r.expect(status == 200, f"POST module-runs/{mid} -> 200 (got {status})")
    states: dict[str, tuple[str, str | None]] = {}
    while time.monotonic() < deadline:
        _, runs = json_call(r, "GET", runs_path)
        if isinstance(runs, list):
            states = {
                s["module_id"]: (s["status"], s.get("error"))
                for s in cast("list[dict[str, Any]]", runs)
                if s["module_id"] in API_RUN_MODULES
            }
        settled = [st for st, _ in states.values() if st not in ("queued", "running", "idle")]
        if len(settled) == len(API_RUN_MODULES):
            break
        time.sleep(1)  # poll interval of a deadline-bounded condition poll
    for mid in API_RUN_MODULES:
        st, err = states.get(mid, ("missing", None))
        why = f", {str(err)[:200]}" if err else ""
        r.expect(st == "ready", f"{mid} computes to ready (status {st}{why})")


def smoke_api(image: str) -> int:
    run_id = uuid.uuid4().hex[:8]
    network = f"mate-smoke-{run_id}"
    pg = f"mate-smoke-pg-{run_id}"
    volume = f"mate-smoke-data-{run_id}"
    r = Runner(image=image, kind="api", host=docker_host())
    containers: list[str] = []
    flags = hardened(API_UID, API_TMPFS)
    docker("network", "create", network)
    print(f"--- smoke api: {image} (read-only, uid {API_UID}, tmpfs {API_TMPFS})", flush=True)
    try:
        # (1) The baked artefacts verify and import with nothing writable but the mounts.
        rc = oneoff(
            r, network, flags, "python", "-m", "mate.api.modules.prebuild", "--verify", "--import"
        )
        r.expect(rc == 0, f"prebuild --verify --import exits 0 (rc {rc})")
        rc = oneoff(
            r, network, flags, "/app/modules/cv4cdd/.venv/bin/python", "-c", "import tensorflow"
        )
        r.expect(rc == 0, f"the cv4cdd venv imports tensorflow (rc {rc})")
        out = docker("run", "--rm", *flags, image, "cat", API_INDEX, check=False)
        index: dict[str, dict[str, Any]] = (
            json.loads(out.stdout)["modules"] if out.returncode == 0 else {}
        )
        r.expect(bool(index), f"{API_INDEX} lists the prebuilt modules ({len(index)})")

        # (2) Postgres: migrate as the migrate Job does (a one-off of the same image),
        # then serve with every module required.
        containers.append(pg)
        docker(
            "run",
            "-d",
            "--name",
            pg,
            "--network",
            network,
            "-e",
            "POSTGRES_PASSWORD=smoke",
            PG_IMAGE,
        )
        deadline = time.monotonic() + 60
        while docker(
            "exec", pg, "pg_isready", "-h", "127.0.0.1", "-U", "postgres", check=False
        ).returncode:
            if time.monotonic() > deadline:
                raise RuntimeError("the postgres fixture is not ready within 60s")
            time.sleep(0.5)  # poll interval of a deadline-bounded condition poll
        pg_env = env_flags(
            {**API_ENV, "DATABASE_URL": f"postgresql+asyncpg://postgres:smoke@{pg}:5432/postgres"}
        )
        rc = oneoff(
            r,
            network,
            [*flags, *pg_env],
            "alembic",
            "-c",
            "apps/api/alembic.ini",
            "upgrade",
            "head",
        )
        r.expect(rc == 0, f"alembic upgrade head (one-off, as the migrate Job) exits 0 (rc {rc})")

        api = f"mate-smoke-api-{run_id}"
        containers.append(api)
        run_api(r, api, network, [*flags, *pg_env])
        startup_s = wait_http(r, "/health", API_HEALTH_DEADLINE_S)
        r.metrics["startup_s"] = round(startup_s, 1)
        r.expect(True, f"/health 200 after {startup_s:.1f}s (Postgres, MODULES_REQUIRED=*)")
        sampler = Sampler(r.container)
        sampler.start()
        try:
            check_api_modules(r, index)
            check_api_runs(r, index)
        finally:
            sampler.done.set()
            sampler.join()
        r.metrics["peak_tmp_kib"] = sampler.peak_tmp_kib
        r.metrics["peak_mem"] = sampler.peak_mem[0]

        # (4) SIGTERM reaches uvicorn through tini (no -g) and the lifespan drains.
        sigterm_exits_zero(r, API_STOP_DEADLINE_S)
        log_text = collect_logs(r)
        r.expect("Application shutdown complete" in log_text, "the lifespan shutdown ran")

        # (5) Single host: the default SQLite URL on a data volume uid 10001 owns
        # (a fresh named volume copies the image's /app/data ownership).
        docker("volume", "create", volume)
        lite_flags = [
            *hardened(API_UID, tuple(t for t in API_TMPFS if not t.startswith("/app/data"))),
            "--mount",
            f"type=volume,src={volume},dst=/app/data",
            *env_flags({k: v for k, v in API_ENV.items() if k != "MODULES_REQUIRED"}),
        ]
        rc = oneoff(
            r, network, lite_flags, "alembic", "-c", "apps/api/alembic.ini", "upgrade", "head"
        )
        r.expect(rc == 0, f"SQLite: alembic upgrade head exits 0 (rc {rc})")
        lite = f"mate-smoke-api-lite-{run_id}"
        containers.append(lite)
        run_api(r, lite, network, lite_flags)
        lite_s = wait_http(r, "/health", API_HEALTH_DEADLINE_S)
        r.expect(True, f"SQLite (default DATABASE_URL): /health 200 after {lite_s:.1f}s")
        collect_logs(r)
    except (RuntimeError, OSError, ValueError, KeyError, subprocess.SubprocessError) as exc:
        r.expect(False, f"{type(exc).__name__}: {exc}")
        if r.container:
            collect_logs(r)
    finally:
        # Nothing tried to write outside the mounts, in any container of the run.
        hits = sorted(
            {
                line.strip()[:200]
                for text in r.logs
                for line in text.splitlines()
                if STRAY_WRITE.search(line)
            }
        )
        shown = "".join(f"\n         {h}" for h in hits[:10])
        r.expect(
            not hits, f"no write outside /tmp, /app/data, /app/shared ({len(hits)} lines){shown}"
        )
        if r.failures:
            print("--- container logs (last 60 lines each)", file=sys.stderr)
            for text in r.logs:
                print("\n".join(text.splitlines()[-60:]), file=sys.stderr)
        for name in containers:
            docker("rm", "-f", name, check=False)
        docker("volume", "rm", "-f", volume, check=False)
        docker("network", "rm", network, check=False)
    for key, value in r.metrics.items():
        print(f"  metric {key}={value}")
    print(f"--- api: {'FAILED: ' + '; '.join(r.failures) if r.failures else 'all checks passed'}")
    return 1 if r.failures else 0


# --- web -----------------------------------------------------------------------
# docs/k8s/ha/05-web.md §3.7 and 06-images-ci.md §4.2: uid 10001, emptyDirs at /tmp and
# /app/apps/web/.next/cache, nothing else writable.

WEB_UID = "10001:10001"
WEB_TMPFS = ("/tmp", "/app/apps/web/.next/cache:uid=10001,gid=10001")
# What the web Deployment sets that the server needs to boot and to answer an
# unauthenticated request (cookie session mode: no store, no Postgres). The values are
# placeholders; nothing here talks to a Keycloak.
WEB_ENV = {
    "AUTH_SECRET": "image-smoke-only-not-a-secret-0123456789abcdef",
    "AUTH_URL": "http://localhost:3000",
    "AUTH_TRUST_HOST": "true",
    "KEYCLOAK_ISSUER": "http://keycloak.invalid/auth/realms/flows-funds",
    "KEYCLOAK_CLIENT_ID": "flows-funds-web",
    "KEYCLOAK_CLIENT_SECRET": "image-smoke",
    "INTERNAL_API_URL": "http://api.invalid:8000",
    # The drain window before exit on SIGTERM (lib/lifecycle.ts); short here, 10 s in k8s.
    "WEB_SHUTDOWN_DELAY_S": "1",
}
WEB_STOP_DEADLINE_S = 1 + 5.0  # WEB_SHUTDOWN_DELAY_S + 5 (05-web.md W6)
# Node reports a write to the read-only rootfs as EROFS (EACCES where a-w); Python as
# Errno 30/13. Code that swallows the error still logs it.
NODE_STRAY_WRITE = re.compile(r"EROFS|EACCES|read-only file system", re.IGNORECASE)


def check_web(r: Runner) -> None:
    revision = docker(
        "inspect", "-f", '{{index .Config.Labels "org.opencontainers.image.revision"}}', r.image
    ).stdout.strip()
    status, _, body = r.request("GET", "/healthz")
    build = json.loads(body).get("build") if status == 200 else None
    r.expect(status == 200, f"/healthz -> 200 (got {status})")
    # The build SHA the image was made from reaches the probe (MATE_BUILD_SHA <- GIT_SHA).
    r.expect(build == (revision or "dev"), f"/healthz build is {revision or 'dev'!r} ({build!r})")

    status, h = r.get("/")
    r.expect(200 <= status < 400, f"/ -> 200 or 3xx (got {status})")
    location = h.get("location", "")
    # Behind the gateway the pod's host:port means nothing to a browser.
    r.expect(
        not location.startswith("http://0.0.0.0") and ":3000" not in location,
        f"/ redirect does not leak the pod address ({location!r})",
    )

    manifest = json.loads(r.exec("cat", "/app/apps/web/.next/build-manifest.json"))
    chunk = next(iter(manifest.get("rootMainFiles") or manifest["pages"]["/_app"]), None)
    r.expect(chunk is not None, "the build manifest names a root chunk")
    if chunk:
        status, h = r.get(f"/_next/{chunk}")
        r.expect(status == 200, f"/_next/{chunk} -> 200 (got {status})")
        r.expect(
            "immutable" in h.get("cache-control", ""),
            f"/_next/static is cached immutable ({h.get('cache-control')!r})",
        )

    # PID 1 is tini and Next leaves SIGTERM to lib/lifecycle.ts: drain, then exit 0
    # (an `sh -c` PID 1 never forwards the signal; k8s then SIGKILLs at the grace end).
    sigterm_exits_zero(r, WEB_STOP_DEADLINE_S)
    logs = docker("logs", r.container, check=False)
    hits = [
        line for line in (logs.stdout + logs.stderr).splitlines() if NODE_STRAY_WRITE.search(line)
    ]
    shown = "".join(f"\n         {h[:200]}" for h in hits[:10])
    r.expect(not hits, f"no write outside /tmp and .next/cache ({len(hits)} log lines){shown}")


KINDS: dict[str, Kind] = {
    "api": Kind(
        dockerfile="apps/api/Dockerfile",
        uid=API_UID,
        port=8000,
        tmpfs=API_TMPFS,
        check=lambda r: None,
        smoke=smoke_api,
    ),
    "landing": Kind(
        dockerfile="landing/Dockerfile",
        uid="101:101",
        port=8080,
        tmpfs=("/tmp",),
        check=check_landing,
    ),
    "web": Kind(
        dockerfile="apps/web/Dockerfile",
        uid=WEB_UID,
        port=3000,
        tmpfs=WEB_TMPFS,
        check=check_web,
        env=WEB_ENV,
    ),
}


def build(kind: str, tag: str) -> None:
    spec = KINDS[kind]
    print(f"--- build {spec.dockerfile} -> {tag}", flush=True)
    sha = subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=REPO, capture_output=True, text=True, check=False
    ).stdout.strip()
    rc = subprocess.call(
        ["docker", "build", "-f", spec.dockerfile, "--build-arg", f"GIT_SHA={sha}", "-t", tag, "."],
        cwd=REPO,
        env={**os.environ, "DOCKER_BUILDKIT": "1"},
    )
    if rc != 0:
        raise SystemExit(f"image_smoke: docker build failed (rc={rc})")


def publish(r: Runner, port: int) -> str:
    """A random host port: on the loopback for a local daemon, on all of the daemon
    host's interfaces for a remote (dind) one."""
    return f"127.0.0.1::{port}" if r.host == "127.0.0.1" else str(port)


def wait_ready(r: Runner, path: str) -> None:
    deadline = time.monotonic() + READY_DEADLINE_S
    last = "no answer"
    while time.monotonic() < deadline:
        state = docker("inspect", "-f", "{{.State.Running}}", r.container).stdout.strip()
        if state != "true":
            raise RuntimeError("container exited before it became ready")
        try:
            status, _ = r.get(path)
            if status == 200:
                return
            last = f"HTTP {status}"
        except OSError as exc:
            last = str(exc)
        time.sleep(0.2)  # poll interval of a deadline-bounded condition poll
    raise RuntimeError(f"{path} not ready within {READY_DEADLINE_S:.0f}s ({last})")


def smoke(image: str, kind: str) -> int:
    spec = KINDS[kind]
    if spec.smoke is not None:
        return spec.smoke(image)
    run_id = uuid.uuid4().hex[:8]
    network = f"mate-smoke-{run_id}"
    r = Runner(image=image, kind=kind, host=docker_host())
    docker("network", "create", network)
    try:
        cmd = [
            "run",
            "-d",
            "--name",
            f"mate-smoke-{kind}-{run_id}",
            "--network",
            network,
            "--read-only",
            "--cap-drop",
            "ALL",
            "--security-opt",
            "no-new-privileges",
            "--user",
            spec.uid,
            "-p",
            publish(r, spec.port),
        ]
        for path in spec.tmpfs:
            cmd += ["--tmpfs", path]
        cmd += env_flags(spec.env)
        r.container = docker(*cmd, image).stdout.strip()
        print(f"--- smoke {kind}: {image} (read-only, uid {spec.uid})", flush=True)
        try:
            mapped = docker("port", r.container, f"{spec.port}/tcp", check=False).stdout.split()
            if not mapped:
                raise RuntimeError("container exited at start (no published port)")
            r.port = int(mapped[0].rsplit(":", 1)[1])
            wait_ready(r, "/healthz")
            spec.check(r)
        except RuntimeError as exc:
            r.expect(False, str(exc))
        if r.failures:
            print("--- container log", file=sys.stderr)
            logs = docker("logs", r.container, check=False)
            print(logs.stdout + logs.stderr, file=sys.stderr)
    finally:
        if r.container:
            docker("rm", "-f", r.container, check=False)
        docker("network", "rm", network, check=False)
    for key, value in r.metrics.items():
        print(f"  metric {key}={value}")
    print(
        f"--- {kind}: {'FAILED: ' + '; '.join(r.failures) if r.failures else 'all checks passed'}"
    )
    return 1 if r.failures else 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    ap.add_argument("--kind", required=True, choices=sorted(KINDS))
    src = ap.add_mutually_exclusive_group(required=True)
    src.add_argument("--image", help="image reference to test")
    src.add_argument("--build", action="store_true", help="build the kind's Dockerfile first")
    args = ap.parse_args(argv)

    try:
        docker("version", "--format", "{{.Server.Version}}")
    except (OSError, subprocess.CalledProcessError) as exc:
        print(f"image_smoke: docker is not available: {exc}", file=sys.stderr)
        return 2

    image = args.image
    if args.build:
        image = f"mate-smoke/{args.kind}:local"
        build(args.kind, image)
    return smoke(image, args.kind)


if __name__ == "__main__":
    raise SystemExit(main())
