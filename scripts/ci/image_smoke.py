#!/usr/bin/env python3
"""Run a built image the way the cluster does and check that it serves.

    python3 scripts/ci/image_smoke.py --image REF --kind landing
    python3 scripts/ci/image_smoke.py --build --kind landing   # build from this checkout first

Every container runs with the cluster's constraints (Gatekeeper hardened_default):
`--read-only --cap-drop ALL --security-opt no-new-privileges --user <uid>:<gid>`, with a
tmpfs only where the manifests mount an emptyDir. A write anywhere else fails here
before it fails in a pod. Spec: docs/k8s/ha/06-images-ci.md §3.7.

Kinds implemented so far: landing (HA I11). The others land with their image steps.
Stdlib only; exit 0 = every assertion held, 1 = a failure (printed), 2 = usage/docker error.
"""

from __future__ import annotations

import argparse
import http.client
import os
import subprocess
import sys
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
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


@dataclass
class Runner:
    image: str
    kind: str
    host: str = "127.0.0.1"
    port: int = 0
    container: str = ""
    failures: list[str] = field(default_factory=list)

    def expect(self, ok: bool, what: str) -> None:
        print(f"  {'ok  ' if ok else 'FAIL'} {what}")
        if not ok:
            self.failures.append(what)

    def get(self, path: str) -> tuple[int, dict[str, str]]:
        conn = http.client.HTTPConnection(self.host, self.port, timeout=10)
        try:
            # Accept-Encoding as a browser sends it, so gzip is exercised too.
            conn.request("GET", path, headers={"Accept-Encoding": "gzip"})
            resp = conn.getresponse()
            resp.read()
            return resp.status, {k.lower(): v for k, v in resp.getheaders()}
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


KINDS: dict[str, Kind] = {
    "landing": Kind(
        dockerfile="landing/Dockerfile",
        uid="101:101",
        port=8080,
        tmpfs=("/tmp",),
        check=check_landing,
    ),
}


def build(kind: str, tag: str) -> None:
    spec = KINDS[kind]
    print(f"--- build {spec.dockerfile} -> {tag}", flush=True)
    rc = subprocess.call(
        ["docker", "build", "-f", spec.dockerfile, "-t", tag, "."],
        cwd=REPO,
        env={**os.environ, "DOCKER_BUILDKIT": "1"},
    )
    if rc != 0:
        raise SystemExit(f"image_smoke: docker build failed (rc={rc})")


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
            # A random host port: on the loopback for a local daemon, on all of the
            # daemon host's interfaces for a remote (dind) one.
            "-p",
            f"127.0.0.1::{spec.port}" if r.host == "127.0.0.1" else str(spec.port),
        ]
        for path in spec.tmpfs:
            cmd += ["--tmpfs", path]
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
