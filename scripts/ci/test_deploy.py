"""scripts/deploy.sh from the laptop to the VM and back, with git for real and docker, gh, ssh
and curl pretended (fakes/docker says how). What must hold: nothing stops before everything
that can fail has passed, and one command leads back, with or without a migration."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parents[2]
FAKES = Path(__file__).parent / "fakes"

GH = '#!/bin/sh\necho "$FAKE_GATE"\n'
CURL = "#!/bin/sh\nexit 0\n"
# What sshd does with `ssh … bash -s`: the program comes in on stdin.
SSH = '#!/bin/sh\necho "$@" >> "$FAKE_SSH_LOG"\nexec bash -s\n'


class Vm:
    def __init__(self, tmp: Path) -> None:
        self.tmp = tmp
        self.origin, self.laptop, self.vm = tmp / "origin", tmp / "laptop", tmp / "vm"
        self.state_file = tmp / "docker.json"
        self.bin = tmp / "bin"
        self.bin.mkdir()
        for name, text in {"gh": GH, "curl": CURL, "ssh": SSH}.items():
            (self.bin / name).write_text(text)
            (self.bin / name).chmod(0o755)
        shutil.copy(FAKES / "docker", self.bin / "docker")
        self.env = {
            **{k: v for k, v in os.environ.items() if not k.startswith(("DEPLOY_", "GIT_"))},
            "PATH": f"{self.bin}:{os.environ['PATH']}",
            "FAKE_DOCKER_STATE": str(self.state_file),
            "FAKE_SSH_LOG": str(tmp / "ssh.log"),
            "FAKE_GATE": "success",
            "DEPLOY_HOST": "vm.example",
            "DEPLOY_USER": "deploy",
            "DEPLOY_PORT": "2222",
            "DEPLOY_DIR": str(self.vm),
            "DEPLOY_WAIT_JOBS_SECONDS": "0",
            "DEPLOY_MIN_FREE_GB": "0",
            "OPS_POLL_SECONDS": "0.05",
            "READY_SECONDS": "5",
            "GIT_CONFIG_GLOBAL": "/dev/null",
            "GIT_AUTHOR_NAME": "t",
            "GIT_AUTHOR_EMAIL": "t@example.org",
            "GIT_COMMITTER_NAME": "t",
            "GIT_COMMITTER_EMAIL": "t@example.org",
        }
        self.git(tmp, "init", "-q", "--bare", "-b", "main", str(self.origin))
        self.git(tmp, "clone", "-q", str(self.origin), str(self.laptop))
        self.git(self.laptop, "switch", "-qc", "main")
        for name in ("deploy.sh", "deploy-remote.sh", "prepare-upgrade.sh", "lib/ops.sh"):
            target = self.laptop / "scripts" / name
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy(ROOT / "scripts" / name, target)
        for name in ("docker-compose.yml", "docker-compose.prod.yml", "infra/caddy/Caddyfile"):
            (self.laptop / name).parent.mkdir(parents=True, exist_ok=True)
            (self.laptop / name).write_text("one\n")
        (self.laptop / ".gitignore").write_text(".env\n.backup/\n")
        self.first = self.commit("0001")
        self.git(tmp, "clone", "-q", str(self.origin), str(self.vm))
        (self.vm / ".env").write_text("AUTH_SECRET=x\n")

        def container(name: str) -> dict[str, Any]:
            return {"image": f"{name}:old", "id": f"{name}@{self.first}", "state": "running"}

        self.write(
            images={"mate-api:latest": f"mate-api@{self.first}"},
            containers={
                "api": container("mate-api"),
                "web": container("mate-web"),
                "keycloak": container("mate-keycloak"),
                "proxy": {"state": "running", "health": "healthy"},
            },
            db={"schema": "0001", "users": ["anna"]},
            kcdb={"users": ["anna"]},
            jobs={"running": 0, "ends_after": None},
            heads={self.first: "0001"},
            broken=[],
            fail=[],
            log=[],
        )

    def git(self, where: Path, *args: str) -> str:
        out = subprocess.run(
            ["git", *args], cwd=where, env=self.env, check=True, capture_output=True, text=True
        )
        return out.stdout.strip()

    def commit(self, schema: str, file: str = "", *, push: bool = True) -> str:
        """A version whose newest migration is *schema*."""
        versions = self.laptop / "apps/api/alembic/versions"
        versions.mkdir(parents=True, exist_ok=True)
        (versions / f"{schema}_x.py").write_text(schema)
        changed = self.laptop / (file or "app.py")
        changed.write_text(changed.read_text() + "x\n" if changed.exists() else "x\n")
        self.git(self.laptop, "add", "-A")
        self.git(self.laptop, "commit", "-qm", schema)
        if push:
            self.git(self.laptop, "push", "-q", "origin", "main")
        sha = self.git(self.laptop, "rev-parse", "HEAD")
        if self.state_file.exists():
            self.change(lambda s: s["heads"].update({sha: schema}))
        return sha

    @property
    def docker(self) -> dict[str, Any]:
        return json.loads(self.state_file.read_text())

    def write(self, **state: Any) -> None:
        self.state_file.write_text(json.dumps(state))

    def change(self, edit: Callable[[dict[str, Any]], Any]) -> None:
        state = self.docker
        edit(state)
        self.write(**state)

    def deploy(self, *args: str, **env: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            ["bash", str(self.laptop / "scripts/deploy.sh"), *args],
            env={**self.env, **env},
            capture_output=True,
            text=True,
            timeout=60,
        )

    def runs(self, sha: str) -> bool:
        """*sha* is what serves users, and what a manual `docker compose up` would start."""
        docker = self.docker
        services = ("api", "web", "keycloak")
        return (
            all(docker["containers"][s]["state"] == "running" for s in services)
            and docker["containers"]["api"]["id"] == f"mate-api@{sha}"
            and docker["images"]["mate-api:latest"] == f"mate-api@{sha}"
            and self.git(self.vm, "rev-parse", "HEAD") == sha
            and not (self.vm / ".backup/lock").exists()
        )

    def untouched(self) -> bool:
        stopped = [c for c in self.docker["log"] if " stop" in c or " up " in c]
        return not stopped and self.docker["containers"]["api"]["id"].endswith(self.first)


@pytest.fixture
def vm(tmp_path: Path) -> Vm:
    return Vm(tmp_path)


def test_deploys_main_and_keeps_two_versions(vm: Vm) -> None:
    second = vm.commit("0002")
    result = vm.deploy()
    assert result.returncode == 0, result.stdout + result.stderr
    assert vm.runs(second)
    assert vm.docker["db"]["schema"] == "0002"
    assert "-p 2222 deploy@vm.example bash -s" in (vm.tmp / "ssh.log").read_text()
    log = vm.docker["log"]
    order = [next(i for i, c in enumerate(log) if word in c) for word in ("build", "stop", " up ")]
    dump = next(i for i, c in enumerate(log) if "pg_dump" in c)
    assert order == sorted(order), "stops only after the build"
    assert order[1] < dump < order[2], "dumps between the stop and the migration"

    third = vm.commit("0002", "infra/caddy/Caddyfile")
    assert vm.deploy().returncode == 0
    assert any("restart proxy" in c for c in vm.docker["log"]), "a mounted file is read at start"
    fourth = vm.commit("0002")
    assert vm.deploy().returncode == 0
    tags = {i for i in vm.docker["images"] if i.startswith("mate-api:")}
    assert tags == {f"mate-api:{third}", f"mate-api:{fourth}", "mate-api:latest"}
    assert len(list((vm.vm / ".backup/deploy").glob("dump-*"))) == 2


@pytest.mark.parametrize(
    ("prepare", "env", "message"),
    [
        (lambda vm: vm.git(vm.laptop, "switch", "-qc", "feature"), {}, "Only main"),
        (lambda vm: (vm.laptop / "app.py").write_text("y"), {}, "uncommitted"),
        (lambda vm: vm.commit("0002", push=False), {}, "not origin/main"),
        (None, {"FAKE_GATE": "failure"}, "CI gate"),
        (None, {"FAKE_GATE": "in_progress"}, "CI gate"),
        (None, {"FAKE_GATE": "missing"}, "CI gate"),
    ],
)
def test_refuses_before_it_connects(
    vm: Vm, prepare: Callable[[Vm], Any] | None, env: dict[str, str], message: str
) -> None:
    if prepare:
        prepare(vm)
    result = vm.deploy(**env)
    assert result.returncode != 0
    assert message in result.stderr
    assert not (vm.tmp / "ssh.log").exists()


@pytest.mark.parametrize("step", ["config", "preflight", "build", "settings"])
def test_a_failure_before_the_switch_stops_nothing(vm: Vm, step: str) -> None:
    vm.commit("0002")
    # The live files are fine: only the new version refuses.
    vm.change(lambda s: s["fail"].append(step))
    result = vm.deploy(MATE_PROJECT="mate")
    assert result.returncode != 0
    assert vm.untouched()
    assert not (vm.vm / ".backup/lock").exists()


def test_dry_run_reports_and_changes_nothing(vm: Vm) -> None:
    vm.commit("0002")
    result = vm.deploy("--dry-run")
    assert result.returncode == 0, result.stderr
    assert "0002_x.py" in result.stdout
    assert vm.untouched()
    assert not any("build" in c.split() for c in vm.docker["log"])
    assert vm.git(vm.vm, "rev-parse", "HEAD") == vm.first


def test_prepare_makes_an_old_installation_ready_and_loses_nothing(vm: Vm) -> None:
    vm.commit("0002")
    (vm.vm / ".env").write_text(
        "TLS_CERT_DIR=/certs\nAPP_DB_PASSWORD=mate\nUSER_TRACKING_ONBOARDING=force\n"
        "AUTH_SECRET=a-real-secret-of-this-machine\nPUBLIC=kept"  # no newline at the end
    )
    vm.change(lambda s: s.update(old_usage=7))
    result = vm.deploy("--prepare")
    assert result.returncode == 0, result.stdout + result.stderr
    assert vm.untouched()

    text = (vm.vm / ".env").read_text()
    env = dict(line.split("=", 1) for line in text.splitlines())
    assert env["PUBLIC"] == "kept" and env["AUTH_SECRET"] == "a-real-secret-of-this-machine"
    assert env["USER_TRACKING_ONBOARDING"] == "on", "force would track objectors after a rollback"
    assert env["MATE_UID"] == str(os.getuid())
    new = [k for k in env if k.endswith(("PASSWORD", "SECRET", "KEY")) and k != "AUTH_SECRET"]
    assert len(new) == 5 and all(len(env[k]) >= 32 for k in new)
    assert not [k for k in new if env[k] in result.stdout + result.stderr], "a secret in the log"
    assert (vm.vm / ".env").stat().st_mode & 0o077 == 0
    for name in ("OPERATOR_EMAIL", "PRIVACY_CONTACT", "deletes 7 events"):
        assert name in result.stdout
    record = vm.vm / ".backup/deploy"
    assert len(list(record.glob("usage-*.dump"))) == 1
    assert "APP_DB_PASSWORD=mate\n" in next(record.glob("env-*")).read_text()

    assert vm.deploy("--prepare").returncode == 0
    assert (vm.vm / ".env").read_text() == text, "a second run changes nothing"

    # The databases learn their new passwords while nothing uses them.
    assert vm.deploy().returncode == 0
    assert vm.docker["sql"] == [
        f"alter user mate password '{env['APP_DB_PASSWORD']}';",
        f"alter user keycloak password '{env['KEYCLOAK_DB_PASSWORD']}';",
    ]


def test_prepare_never_writes_a_keycloak_password_that_keycloak_refused(vm: Vm) -> None:
    vm.change(lambda s: s["fail"].append("kcadm"))
    result = vm.deploy("--prepare")
    assert result.returncode == 0, result.stdout + result.stderr
    assert "KEYCLOAK_ADMIN_PASSWORD" not in (vm.vm / ".env").read_text()
    assert "KEYCLOAK_ADMIN_PASSWORD: change it in the Keycloak admin console" in result.stdout


def test_running_jobs_are_waited_for_or_interrupted_on_request(vm: Vm) -> None:
    second = vm.commit("0002")
    vm.change(lambda s: s["jobs"].update(running=2))
    refused = vm.deploy()
    assert refused.returncode != 0
    assert "2 jobs are still running" in refused.stdout
    assert vm.untouched()

    vm.change(lambda s: s["jobs"].update(ends_after=3))
    assert vm.deploy(DEPLOY_WAIT_JOBS_SECONDS="30").returncode == 0
    assert vm.runs(second)

    third = vm.commit("0002")
    vm.change(lambda s: s["jobs"].update(running=1, ends_after=None))
    assert vm.deploy("--interrupt-jobs").returncode == 0
    assert vm.runs(third)


def test_a_failed_dump_starts_the_old_version_again(vm: Vm) -> None:
    vm.commit("0002")
    vm.change(lambda s: s["fail"].append("dump"))
    assert vm.deploy().returncode != 0
    assert vm.docker["containers"]["api"]["state"] == "running"
    assert vm.docker["db"]["schema"] == "0001"
    assert vm.git(vm.vm, "rev-parse", "HEAD") == vm.first


def test_rollback_after_a_migration_keeps_what_users_entered(vm: Vm) -> None:
    vm.commit("0002")
    assert vm.deploy().returncode == 0
    vm.change(lambda s: s["db"]["users"].append("ben"))
    result = vm.deploy("--rollback")
    assert result.returncode == 0, result.stdout + result.stderr
    assert vm.runs(vm.first)
    assert vm.docker["db"] == {"schema": "0001", "users": ["anna", "ben"]}
    # There is one way back, not a toggle between two versions.
    assert vm.deploy("--rollback").returncode != 0
    assert vm.runs(vm.first)


def test_rollback_without_a_migration_leaves_the_database_alone(vm: Vm) -> None:
    vm.commit("0001")
    assert vm.deploy().returncode == 0
    assert vm.deploy("--rollback").returncode == 0
    assert vm.runs(vm.first)
    assert not any("downgrade" in c or "rename" in c for c in vm.docker["log"])


def test_rollback_of_a_version_that_never_started_restores_the_dump(vm: Vm) -> None:
    """Its migration may be half done or not reversible, and nobody has used it. A second
    broken attempt in between must not make the first one the way back."""
    for schema in ("0002", "0003"):
        broken = vm.commit(schema)
        vm.change(lambda s, sha=broken: s["broken"].append(sha))
        failed = vm.deploy()
        assert failed.returncode != 0
        assert "--rollback" in failed.stdout
    result = vm.deploy("--rollback")
    assert result.returncode == 0, result.stdout + result.stderr
    assert vm.runs(vm.first)
    assert vm.docker["db"] == {"schema": "0001", "users": ["anna"]}
    assert not any("downgrade" in c for c in vm.docker["log"])


def test_a_migration_without_a_way_back_asks_before_it_loses_data(vm: Vm) -> None:
    second = vm.commit("0002")
    assert vm.deploy().returncode == 0
    vm.change(lambda s: (s["db"]["users"].append("ben"), s["fail"].append("downgrade")))
    refused = vm.deploy("--rollback")
    assert refused.returncode != 0
    assert "--restore-dump" in refused.stdout
    assert vm.runs(second), "still up on the newer version"
    assert vm.docker["db"]["users"] == ["anna", "ben"]

    assert vm.deploy("--rollback", "--restore-dump").returncode == 0
    assert vm.runs(vm.first)
    assert vm.docker["db"] == {"schema": "0001", "users": ["anna"]}


def test_the_temporary_server_of_a_first_start_is_not_ready(tmp_path: Path) -> None:
    """The postgres image first runs a server that answers on the socket only, then stops it.
    A restore on an empty machine took it for the database and broke off."""
    docker = tmp_path / "docker"
    docker.write_text('#!/bin/sh\ncase "$*" in *" -h 127.0.0.1"*) exit 2 ;; esac\nexit 0\n')
    docker.chmod(0o755)
    ready = subprocess.run(
        ["bash", "-c", f". {ROOT}/scripts/lib/ops.sh; db_ready app-db mate"],
        env={**os.environ, "PATH": f"{tmp_path}:{os.environ['PATH']}"},
        check=False,
    )
    assert ready.returncode == 2
