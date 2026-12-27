#!/usr/bin/env python3
"""Restore drill: back up a small instance, restore it on a clean one, compare both.

    python3 scripts/ci/backup_drill.py        # needs Docker, restic and uv; part of `make ci-ops`

Both instances run the production compose files with their own project names, volumes and
ports. In place of the API, the first one has a writer that keeps adding a row and then a
file, so a backup whose database and files are not from the same moment is noticed.

Compared from the outside, not with the scripts' own checks: every row of both databases and
every byte of data/. Before: files that belong to root, from an older installation, are handed
over at the first start. Then: a restore over existing data is refused, `--replace` works, and the
newest migration can be undone and applied again on the restored database.
"""

from __future__ import annotations

import hashlib
import os
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
PROJECT = os.environ.get("DRILL_PROJECT", "mate-ops-test")
PORTS = {"a": "54314", "b": "54315"}
REBUILT = ("uv-python", "duckdb-tmp", "web-sessions")  # must not be in a backup

OVERRIDE = """
services:
  preflight: {container_name: !reset null}
  app-db:
    container_name: !reset null
    ports: ["127.0.0.1:${DRILL_PORT}:5432"]
  keycloak-db: {container_name: !reset null}
  api:
    container_name: !reset null
    build: !reset null
    image: postgres:16-alpine
    init: true
    healthcheck: !reset null
    depends_on: !override {app-db: {condition: service_healthy}}
    volumes: !override ["./data:/data"]
    environment: {PGHOST: app-db, PGUSER: mate, PGDATABASE: mate, PGPASSWORD: "${APP_DB_PASSWORD}"}
    entrypoint: ["sh", "-c"]
    command:
      - >-
        n=0; while :; do n=$$((n + 1));
        psql -qc "insert into drill_ticks values ($$n)" && : > /data/ticks/$$n; done
"""

SEED = """
insert into users (id, email, preferred_username, name, created_at, last_seen_at)
  select 'user-' || u, 'u' || u || '@example.org', 'u' || u,
         E'line\\nbreak "quoted" \\\\. ; \\t tab', now(), now() from generate_series(1, 3) u;
insert into process_logs (id, user_id, name, status, created_at)
  select 'log-' || u || '-' || l, 'user-' || u, 'log ' || l, 'ready', now()
  from generate_series(1, 3) u, generate_series(1, 20) l;
create table drill_ticks (n int primary key);
"""
KEYCLOAK_SEED = """
create table user_entity (id text primary key, email text);
insert into user_entity select g::text, 'a' || g from generate_series(1, 50) g;
create table "Odd Name" (a int);
insert into "Odd Name" values (1), (2);
"""


class Instance:
    def __init__(self, root: Path, name: str) -> None:
        self.dir = root / name
        self.dir.mkdir()
        self.port = PORTS[name]
        self.env = {
            **{k: v for k, v in os.environ.items() if k in ("PATH", "HOME", "DOCKER_CONFIG")},
            **{k: v for k, v in os.environ.items() if k.startswith("DRILL_")},
            "MATE_DIR": str(self.dir),
            "MATE_PROJECT": f"{PROJECT}-{name}",
            "MATE_COMPOSE_FILES": "docker-compose.yml docker-compose.prod.yml drill.yml",
            "DRILL_PORT": self.port,
            "OPS_ENV_FILE": "/dev/null",
            "OPS_POLL_SECONDS": "1",
            "BACKUP_STATE_DIR": str(root / "state"),
            "RESTIC_REPOSITORY": str(root / "repository"),
            "BACKUP_ALLOW_LOCAL": "1",
            "RESTIC_PASSWORD_FILE": str(root / "password"),
            "RESTIC_CACHE_DIR": str(root / "cache"),
        }
        for path in ("docker-compose.yml", "docker-compose.prod.yml"):
            shutil.copy(REPO / path, self.dir)
        for path in ("infra", "scripts"):
            shutil.copytree(REPO / path, self.dir / path)
        (self.dir / "modules").mkdir()
        (self.dir / "drill.yml").write_text(OVERRIDE)

    def run(self, *cmd: str, ok: bool = True, **env: str) -> subprocess.CompletedProcess[str]:
        out = subprocess.run(
            cmd,
            cwd=self.dir,
            env={**self.env, **env},
            capture_output=True,
            text=True,
            stdin=subprocess.DEVNULL,
        )
        if ok and out.returncode:
            raise SystemExit(
                f"FAILED ({out.returncode}): {' '.join(cmd)}\n{out.stdout}{out.stderr}"
            )
        return out

    def compose(self, *args: str, ok: bool = True) -> str:
        files = [a for f in self.env["MATE_COMPOSE_FILES"].split() for a in ("-f", f)]
        project = ("-p", self.env["MATE_PROJECT"])
        return self.run("docker", "compose", *project, *files, *args, ok=ok).stdout

    def sql(self, service: str, name: str, sql: str) -> str:
        psql = ("psql", "-U", name, "-d", name, "-v", "ON_ERROR_STOP=1", "-qAtc", sql)
        return self.compose("exec", "-T", service, *psql).strip()

    def rows(self, service: str, name: str) -> str:
        dump = ("pg_dump", "-U", name, "-d", name, "--inserts", "--exclude-table=drill_ticks")
        # Recent versions write a random token per dump, in lines with a backslash.
        lines = self.compose("exec", "-T", service, *dump).splitlines()
        return "\n".join(sorted(line for line in lines if not line.startswith("\\")))

    def files(self) -> dict[str, str]:
        data = self.dir / "data"
        return {
            str(p.relative_to(data)): hashlib.sha256(p.read_bytes()).hexdigest()
            for p in data.rglob("*")
            if p.is_file() and p.relative_to(data).parts[0] != "ticks"
        }

    def alembic(self, *args: str) -> None:
        password = next(
            line.split("=", 1)[1]
            for line in (self.dir / ".env").read_text().splitlines()
            if line.startswith("APP_DB_PASSWORD=")
        )
        url = f"postgresql+asyncpg://mate:{password}@127.0.0.1:{self.port}/mate"
        out = subprocess.run(
            ["uv", "run", "alembic", "-c", "apps/api/alembic.ini", *args],
            cwd=REPO,
            env={**os.environ, "DATABASE_URL": url, "DATA_DIR": str(self.dir / "alembic")},
            capture_output=True,
            text=True,
        )
        if out.returncode:
            raise SystemExit(f"FAILED: alembic {' '.join(args)}\n{out.stdout}{out.stderr}")


def check(ok: bool, what: str) -> None:
    print(("ok    " if ok else "WRONG ") + what, flush=True)
    if not ok:
        raise SystemExit(1)


def seed(a: Instance) -> None:
    a.run("bash", "infra/bootstrap-vm.sh", "--files-only", TLS_CERT_DIR="/certs")
    data = a.dir / "data"
    for u in range(1, 4):
        for log in range(1, 21):
            folder = data / f"users/user-{u}/event_logs/log-{u}-{log}"
            folder.mkdir(parents=True)
            (folder / "events.parquet").write_bytes(os.urandom(50_000))
    for path in ("uploaded_modules/m/module.py", "uploaded_modules/m/.venv/x", "datasets/d/e"):
        (data / path).parent.mkdir(parents=True, exist_ok=True)
        (data / path).write_text(path)
    for folder in REBUILT:
        (data / folder).mkdir(exist_ok=True)
        (data / folder / "x").write_text(folder)
    (data / "ticks").mkdir()
    old = data / "users/user-1/event_logs/log-1-1"
    if sys.platform == "linux":  # elsewhere a mount has no owners of its own
        # An installation from when the containers ran as root.
        mount = f"{data}:/data"
        chown = ("chown", "-R", "0:0", "/data/users")
        a.run("docker", "run", "--rm", "-v", mount, "postgres:16-alpine", *chown)
        check(old.stat().st_uid == 0, "data/ belongs to root before the first start")
    a.compose("up", "-d", "--wait", "app-db", "keycloak-db")
    check(old.stat().st_uid == os.getuid(), "data/ belongs to the user of the containers")
    a.alembic("upgrade", "head")
    a.sql("app-db", "mate", SEED)
    a.sql("keycloak-db", "keycloak", KEYCLOAK_SEED)
    a.compose("up", "-d", "api")


def drill(root: Path) -> None:
    (root / "password").write_text("drill")
    a, b = Instance(root, "a"), Instance(root, "b")
    try:
        seed(a)
        print(a.run("bash", "scripts/backup.sh", "run").stdout, flush=True)
        ticks = int(a.sql("app-db", "mate", "select count(*) from drill_ticks"))
        time.sleep(1)
        after = int(a.sql("app-db", "mate", "select count(*) from drill_ticks"))
        check(after > ticks > 0, "the api runs again after the backup")
        a.compose("stop", "api")

        print(b.run("bash", "scripts/restore.sh", "--no-start").stdout, flush=True)
        for service, name in (("app-db", "mate"), ("keycloak-db", "keycloak")):
            rows = a.rows(service, name)
            check(rows == b.rows(service, name), f"{name}: {len(rows.splitlines())} lines equal")
        wanted = {
            p: digest
            for p, digest in a.files().items()
            if p.split("/")[0] not in REBUILT and ".venv" not in p
        }
        check(len(wanted) == 62 and wanted == b.files(), f"data/: {len(wanted)} files equal")
        written = {int(p.name) for p in (b.dir / "data/ticks").iterdir()}
        known = {int(n) for n in b.sql("app-db", "mate", "select n from drill_ticks").splitlines()}
        check(
            bool(written) and written <= known and len(known - written) <= 1,
            f"one moment: {len(known)} rows, {len(written)} files written with them",
        )
        env = (a.dir / ".env").read_bytes()
        check((b.dir / ".env").read_bytes() == env, ".env came back")

        again = b.run("bash", "scripts/restore.sh", "--no-start", ok=False)
        check(
            again.returncode != 0 and "already holds data" in again.stderr,
            "a restore over data is refused",
        )
        b.sql("app-db", "mate", "delete from process_logs")
        (b.dir / "data/users/new").write_text("written after the backup")
        deleted = b.dir / "data/deleted-accounts.txt"
        deleted.write_text("2026-12-27T12:00:00 user-1\n")
        b.run("bash", "scripts/restore.sh", "--replace", "--no-start")
        check(
            deleted.read_text() == "2026-12-27T12:00:00 user-1\n",
            "an account deleted since the backup is still on the list the api starts with",
        )
        deleted.unlink()
        check(
            b.rows("app-db", "mate") == a.rows("app-db", "mate") and b.files() == wanted,
            "--replace puts the backup back",
        )
        check(
            any(b.dir.glob("data.before-restore-*/users/new")),
            "and keeps what was there before",
        )
        b.alembic("downgrade", "-1")
        b.alembic("upgrade", "head")
        check(
            b.sql("app-db", "mate", "select count(*) from process_logs") == "60",
            "the newest migration can be undone and applied again",
        )
    finally:
        for instance in (a, b):
            if (instance.dir / ".env").exists():  # else nothing of it was started
                instance.compose("--profile", "*", "down", "--volumes", "-t", "1", ok=False)


def main() -> int:
    for tool in ("docker", "restic", "uv"):
        if not shutil.which(tool):
            print(f"{tool} is required for the drill", file=sys.stderr)
            return 1
    started = time.monotonic()
    with tempfile.TemporaryDirectory(prefix="mate-drill-") as tmp:
        drill(Path(tmp).resolve())
    print(f"drill passed in {time.monotonic() - started:.0f} s")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
