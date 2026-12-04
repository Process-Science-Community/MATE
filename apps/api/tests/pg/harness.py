"""Multi-process harness: real ``mate-api`` processes on one Postgres (01-foundation §3.3, F4).

Each ``Instance`` is ``python -m mate.api.cli --uds <sock>``, the real entrypoint, with
its own ``DATA_DIR`` (emptyDir semantics), real JWT auth against a local ``TestIdP``,
and the database reached through a ``FlakyProxy`` so a test can simulate a Patroni
failover. Every wait is a condition poll with a deadline; there are no fixed sleeps.

What it cannot simulate: async-replication commit loss and a clock jump on a new
primary (staging drills cover those).
"""

from __future__ import annotations

import asyncio
import base64
import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Literal

import httpx
import jwt
from cryptography.hazmat.primitives.asymmetric import rsa

from ._db import REPO, PgDatabase
from ._proxy import FlakyProxy

Role = Literal["api", "worker", "all"]


async def wait_until(
    pred: Callable[[], Awaitable[bool]],
    *,
    timeout_s: float,
    interval_s: float = 0.05,
    what: str,
) -> None:
    """Poll ``pred`` until it returns True; raise ``TimeoutError`` naming ``what``."""
    deadline = time.monotonic() + timeout_s
    while True:
        if await pred():
            return
        if time.monotonic() >= deadline:
            raise TimeoutError(f"timed out after {timeout_s}s waiting for {what}")
        await asyncio.sleep(interval_s)


# --------------------------------------------------------------------------- #
# Test IdP: an RSA key and a JWKS endpoint on 127.0.0.1.
# --------------------------------------------------------------------------- #


def _b64(n: int) -> str:
    raw = n.to_bytes((n.bit_length() + 7) // 8, "big")
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()


class TestIdP:
    __test__ = False  # not a pytest test class

    def __init__(self) -> None:
        self._key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        self.kid = uuid.uuid4().hex[:16]
        pub = self._key.public_key().public_numbers()
        jwks = {
            "keys": [
                {
                    "kty": "RSA",
                    "kid": self.kid,
                    "use": "sig",
                    "alg": "RS256",
                    "n": _b64(pub.n),
                    "e": _b64(pub.e),
                }
            ]
        }
        body = json.dumps(jwks).encode()

        class _Handler(BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, format: str, *args: Any) -> None:
                return

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        port = self._server.server_address[1]
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()
        self.issuer = f"http://127.0.0.1:{port}/realms/test"
        self.jwks_url = f"{self.issuer}/protocol/openid-connect/certs"
        self.audience = "mate-test-api"

    def token(
        self,
        user_id: str,
        *,
        roles: tuple[str, ...] = ("user",),
        email: str | None = None,
        ttl_s: int = 900,
        signing_key: Any = None,
    ) -> str:
        now = int(time.time())
        claims = {
            "sub": user_id,
            "iss": self.issuer,
            "aud": self.audience,
            "iat": now,
            "exp": now + ttl_s,
            "email": email or f"{user_id[:8]}@test.local",
            "preferred_username": user_id[:8],
            "realm_access": {"roles": list(roles)},
        }
        return jwt.encode(
            claims, signing_key or self._key, algorithm="RS256", headers={"kid": self.kid}
        )

    def env(self) -> dict[str, str]:
        return {
            "KEYCLOAK_ISSUER": self.issuer,
            "KEYCLOAK_JWKS_URL": self.jwks_url,
            "KEYCLOAK_AUDIENCE": self.audience,
        }

    def close(self) -> None:
        self._server.shutdown()
        self._server.server_close()


# --------------------------------------------------------------------------- #
# Fake S3 (moto server), one bucket per test.
# --------------------------------------------------------------------------- #


class FakeS3:
    def __init__(self, endpoint: str, bucket: str) -> None:
        self.endpoint = endpoint
        self.bucket = bucket

    def client(self) -> Any:
        import boto3

        return boto3.client(
            "s3",
            endpoint_url=self.endpoint,
            aws_access_key_id="test",
            aws_secret_access_key="test",
            region_name="us-east-1",
        )

    def env(self) -> dict[str, str]:
        return {
            "STORAGE_MODE": "s3",
            "STORAGE_S3_ENDPOINT": self.endpoint,
            "STORAGE_S3_BUCKET": self.bucket,
            "STORAGE_S3_ACCESS_KEY": "test",
            "STORAGE_S3_SECRET_KEY": "test",
            "STORAGE_S3_REGION": "us-east-1",
            "STORAGE_S3_PATH_STYLE": "true",
            "STORAGE_S3_USE_SSL": "false",
        }


# --------------------------------------------------------------------------- #
# Instances and the cluster.
# --------------------------------------------------------------------------- #


@dataclass
class Instance:
    name: str
    role: str
    instance_id: str
    data_dir: Path
    uds: Path
    log_path: Path
    env: dict[str, str] = field(repr=False)
    proc: subprocess.Popen[bytes] | None = field(default=None, repr=False)
    restarts: int = 0

    def client(self, token: str | None = None, *, timeout_s: float = 30.0) -> httpx.AsyncClient:
        headers = {"Authorization": f"Bearer {token}"} if token else {}
        return httpx.AsyncClient(
            transport=httpx.AsyncHTTPTransport(uds=str(self.uds)),
            base_url="http://mate",
            headers=headers,
            timeout=timeout_s,
        )

    def _start(self) -> None:
        self.uds.unlink(missing_ok=True)
        log = self.log_path.open("ab")
        self.proc = subprocess.Popen(
            [sys.executable, "-m", "mate.api.cli", "--uds", str(self.uds)],
            cwd=REPO,
            env=self.env,
            stdout=log,
            stderr=subprocess.STDOUT,
            start_new_session=True,  # its own process group, for group signals
        )
        log.close()

    @property
    def running(self) -> bool:
        return self.proc is not None and self.proc.poll() is None

    async def wait_healthy(self, timeout_s: float = 60.0) -> None:
        async def healthy() -> bool:
            if not self.running:
                raise RuntimeError(f"{self.name} exited early:\n{self.logs()}")
            if not self.uds.exists():
                return False
            try:
                async with self.client(timeout_s=2) as c:
                    return (await c.get("/health")).status_code == 200
            except httpx.TransportError:
                return False

        try:
            await wait_until(healthy, timeout_s=timeout_s, what=f"{self.name} /health")
        except TimeoutError as exc:
            raise TimeoutError(f"{exc}\n--- {self.name} log ---\n{self.logs()}") from exc

    def _signal(self, sig: signal.Signals) -> None:
        if self.proc is not None and self.proc.poll() is None:
            os.killpg(self.proc.pid, sig)

    def sigterm(self) -> None:
        self._signal(signal.SIGTERM)

    def sigkill(self) -> None:
        self._signal(signal.SIGKILL)

    async def wait_exit(self, timeout_s: float) -> int:
        assert self.proc is not None
        proc = self.proc

        async def exited() -> bool:
            return proc.poll() is not None

        await wait_until(exited, timeout_s=timeout_s, what=f"{self.name} to exit")
        rc = proc.returncode
        assert rc is not None
        return rc

    def logs(self, tail: int = 200) -> str:
        try:
            lines = self.log_path.read_text(errors="replace").splitlines()
        except FileNotFoundError:
            return ""
        return "\n".join(lines[-tail:])


class Cluster:
    def __init__(
        self,
        db: PgDatabase,
        tmp_path: Path,
        *,
        idp: TestIdP,
        proxy: FlakyProxy,
        s3: FakeS3 | None = None,
        modules: tuple[str, ...] = (),
        base_env: Mapping[str, str] | None = None,
    ) -> None:
        self.db = db
        self.root = tmp_path
        self.idp = idp
        self.proxy = proxy
        self.s3 = s3
        self.base_env = dict(base_env or {})
        self.instances: list[Instance] = []
        self.modules_dir = tmp_path / "modules"
        self.modules_dir.mkdir(parents=True, exist_ok=True)
        # The instances' sockets live in a short dir of their own: an AF_UNIX path
        # holds at most 104 bytes on macOS (108 on Linux), and pytest's ``tmp_path``
        # under macOS's per-user temp dir is longer than that.
        self.sock_dir = Path(tempfile.mkdtemp(prefix="mate-uds-"))
        for mod in modules:
            shutil.copytree(REPO / "modules" / mod, self.modules_dir / mod)

    def token(self, user_id: str, roles: tuple[str, ...] = ("user",)) -> str:
        return self.idp.token(user_id, roles=roles)

    def _env(
        self, name: str, role: Role, restarts: int, data_dir: Path, extra: Mapping[str, str]
    ) -> dict[str, str]:
        # Start from a clean slate: nothing from the test process's own app env leaks in.
        inherited = {
            k: v
            for k, v in os.environ.items()
            if k
            in (
                "PATH",
                "HOME",
                "LANG",
                "LC_ALL",
                "TMPDIR",
                "UV_CACHE_DIR",
                "VIRTUAL_ENV",
                "SSL_CERT_FILE",
                "REQUESTS_CA_BUNDLE",
            )
        }
        env = {
            **inherited,
            "DATABASE_URL": self.db.url("asyncpg", port=self.proxy.port),
            "DATA_DIR": str(data_dir),
            "MODULES_DIR": str(self.modules_dir),
            "MATE_INSTANCE_ID": f"{name}-{restarts}",
            # One pod per instance name, kept across restarts (a k8s pod / compose
            # container restarted in place): a restarted `all` instance retires its
            # predecessor's worker row, never another instance's.
            "POD_NAME": name,
            "MATE_ROLE": role,
            "WORKER_CONCURRENCY": "1",
            "DB_POOL_SIZE": "2",
            "DB_MAX_OVERFLOW": "2",
            "DB_BACKUP_IN_APP": "false",
            "PYTHONUNBUFFERED": "1",
            **self.idp.env(),
            **(self.s3.env() if self.s3 else {}),
        }
        env.update(self.base_env)
        env.update(extra)
        return env

    async def start(
        self,
        name: str,
        *,
        role: Role = "all",
        env: Mapping[str, str] | None = None,
        wait: bool = True,
    ) -> Instance:
        data_dir = self.root / name / "data"
        data_dir.mkdir(parents=True, exist_ok=True)
        inst = Instance(
            name=name,
            role=role,
            instance_id=f"{name}-0",
            data_dir=data_dir,
            uds=self.sock_dir / f"{name}.sock",
            log_path=self.root / f"{name}.log",
            env=self._env(name, role, 0, data_dir, env or {}),
        )
        inst._start()
        self.instances.append(inst)
        if wait:
            await inst.wait_healthy()
        return inst

    async def restart(
        self, inst: Instance, *, keep_data: bool, env: Mapping[str, str] | None = None
    ) -> Instance:
        if inst.running:
            inst.sigterm()
            await inst.wait_exit(30)
        inst.restarts += 1
        if not keep_data:
            shutil.rmtree(inst.data_dir, ignore_errors=True)
            inst.data_dir.mkdir(parents=True)
        inst.instance_id = f"{inst.name}-{inst.restarts}"
        inst.env = self._env(inst.name, inst.role, inst.restarts, inst.data_dir, env or {})  # type: ignore[arg-type]
        inst._start()
        await inst.wait_healthy()
        return inst

    async def stop_all(self) -> None:
        for inst in self.instances:
            inst.sigterm()
        for inst in self.instances:
            if inst.proc is None:
                continue
            try:
                await inst.wait_exit(20)
            except TimeoutError:
                inst.sigkill()
                await inst.wait_exit(10)
        shutil.rmtree(self.sock_dir, ignore_errors=True)
