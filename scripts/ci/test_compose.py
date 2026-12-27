"""What the compose files promise about production, checked on the merged configuration.

Needs the docker CLI with the compose plugin, not a running daemon: `docker compose config`
only reads files. Run: `make ci-ops`.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest

REPO = Path(__file__).resolve().parents[2]
PROD = ("docker-compose.yml", "docker-compose.prod.yml")
SECRETS = {
    "AUTH_SECRET": "a" * 32,
    "KEYCLOAK_CLIENT_SECRET": "b" * 32,
    "KEYCLOAK_ADMIN_PASSWORD": "c" * 32,
    "KEYCLOAK_DB_PASSWORD": "d" * 32,
    "APP_DB_PASSWORD": "e" * 32,
}
VM_MEMORY_GIB = 15  # what Linux reports on the 16 GB VM
HOST_RESERVE_GIB = 3  # system, page cache, the image build of a deployment


@pytest.fixture(scope="module", autouse=True)
def _needs_compose() -> None:
    # A failure, not a skip: a lane without its tool must not look green.
    assert shutil.which("docker"), "the docker CLI with the compose plugin is required"


def clean_env(**values: str) -> dict[str, str]:
    """Only what docker needs, so a developer's exported variables cannot decide a test."""
    keep = {k: v for k, v in os.environ.items() if k in ("PATH", "HOME", "DOCKER_CONFIG")}
    return {**keep, **values}


def compose(tree: Path, files: tuple[str, ...], **env: str) -> subprocess.CompletedProcess[str]:
    args = [a for f in files for a in ("-f", f)]
    return subprocess.run(
        ["docker", "compose", *args, "config", "--format", "json"],
        cwd=tree,
        env=clean_env(**env),
        capture_output=True,
        text=True,
    )


@pytest.fixture(scope="module")
def tree(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """The compose files beside an empty .env: the checkout's own .env must not be read."""
    root = tmp_path_factory.mktemp("compose")
    for path in [*REPO.glob("docker-compose*.yml"), *REPO.glob("compose*.yml")]:
        shutil.copy(path, root)
    (root / ".env").touch()
    return root


@pytest.fixture(scope="module")
def prod(tree: Path) -> dict[str, Any]:
    out = compose(
        tree, PROD, TLS_CERT_DIR="/certs", COMPOSE_PROFILES="sandbox,graph,prom", **SECRETS
    )
    assert out.returncode == 0, out.stderr
    return json.loads(out.stdout)["services"]


@pytest.mark.parametrize("files", [PROD[:1], (PROD[0], "compose.dev.yml")])
def test_the_local_stack_needs_no_configuration(tree: Path, files: tuple[str, ...]) -> None:
    out = compose(tree, files)
    assert out.returncode == 0, out.stderr


def test_a_deployed_image_knows_its_commit(tree: Path) -> None:
    """scripts/deploy-remote.sh names the images after the commit and passes nothing else."""
    out = compose(tree, PROD, TLS_CERT_DIR="/certs", MATE_IMAGE_TAG="c0ffee1234567", **SECRETS)
    assert out.returncode == 0, out.stderr
    built = json.loads(out.stdout)["services"]["api"]["build"]["args"]
    assert built["MATE_COMMIT"] == "c0ffee1234567"


@pytest.mark.parametrize("missing", [*SECRETS, "TLS_CERT_DIR"])
def test_production_does_not_start_without(tree: Path, missing: str) -> None:
    env = {**SECRETS, "TLS_CERT_DIR": "/certs"}
    del env[missing]
    out = compose(tree, PROD, **env)
    assert out.returncode != 0 and missing in out.stderr


def test_only_the_proxy_is_reachable_from_outside(prod: dict[str, Any]) -> None:
    published = {name: s["ports"] for name, s in prod.items() if s.get("ports")}
    assert list(published) == ["proxy"]
    assert [p["published"] for p in published["proxy"]] == ["443"]


def test_every_container_has_a_memory_limit_and_they_fit_the_vm(prod: dict[str, Any]) -> None:
    unlimited = [name for name, s in prod.items() if not s.get("mem_limit")]
    assert unlimited == []
    # One-shots end before the load comes; neo4j and prom are optional and documented as
    # needing room of their own.
    extra = {"preflight", "keycloak-config", "neo4j", "prom"}
    total = sum(int(s["mem_limit"]) for name, s in prod.items() if name not in extra) / 2**30
    assert total <= VM_MEMORY_GIB - HOST_RESERVE_GIB, f"{total:.1f} GiB"


def test_logs_of_every_container_are_rotated(prod: dict[str, Any]) -> None:
    unbounded = [
        name
        for name, s in prod.items()
        if "max-size" not in s.get("logging", {}).get("options", {})
    ]
    assert unbounded == []


def test_application_containers_are_not_root(prod: dict[str, Any]) -> None:
    for name in ("api", "web"):
        assert prod[name]["user"].split(":")[0] not in ("0", "root", "")
        assert "no-new-privileges:true" in prod[name]["security_opt"]


def test_everything_with_a_secret_waits_for_the_preflight(prod: dict[str, Any]) -> None:
    """A database that starts first would be created with the bad password and keep it."""
    for name in ("app-db", "keycloak-db", "keycloak", "api", "web"):
        assert prod[name]["depends_on"]["preflight"]["condition"] == (
            "service_completed_successfully"
        ), name


def test_production_never_imports_the_development_realm(prod: dict[str, Any]) -> None:
    sources = {v["target"]: v["source"] for v in prod["keycloak"]["volumes"]}
    assert sources["/opt/keycloak/data/import"].endswith("infra/keycloak/realm-prod")


def preflight(**env: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["sh", str(REPO / "infra/preflight.sh"), "--check"],
        env=clean_env(PREFLIGHT_SECRETS="1", **env),
        capture_output=True,
        text=True,
    )


def published_defaults() -> set[tuple[str, str]]:
    """(variable, value) of every default a reader of this public repository knows."""
    text = "\n".join((REPO / f).read_text() for f in PROD)
    found = {(n, v) for n, v in re.findall(r"\$\{(\w+):-([^}]+)\}", text) if n in SECRETS}
    realm = json.loads((REPO / "infra/keycloak/realm-export/flows-funds-realm.json").read_text())
    found |= {("KEYCLOAK_CLIENT_SECRET", c["secret"]) for c in realm["clients"] if c.get("secret")}
    for line in (REPO / ".env.example").read_text().splitlines():
        name, eq, value = line.partition("=")
        value = value.split(" #")[0].strip().strip("\"'")
        if eq and name in SECRETS and value:
            found.add((name, value))
    return found


def test_preflight_rejects_every_published_default() -> None:
    assert preflight(**SECRETS).returncode == 0
    defaults = published_defaults()
    assert {name for name, _ in defaults} == set(SECRETS), "the scan no longer finds them all"
    for name, value in defaults:
        out = preflight(**{**SECRETS, name: value})
        assert out.returncode == 1 and name in out.stderr, f"{name}={value} was accepted"


def test_preflight_and_the_api_agree_on_the_encryption_key(prod: dict[str, Any]) -> None:
    """The api refuses a short one at its start, when the old version is already stopped."""
    assert "SECRETS_ENCRYPTION_KEY" in prod["preflight"]["environment"]
    good, short = "k" * 32, "too-short"
    for value, code in ((good, 0), (f"{good},{good}", 0), (short, 1), (f"{good}, {short}", 1)):
        out = preflight(**SECRETS, SECRETS_ENCRYPTION_KEY=value)
        assert out.returncode == code, value
        assert short not in out.stdout + out.stderr
    assert "note: without SECRETS_ENCRYPTION_KEY" in preflight(**SECRETS).stdout


@pytest.fixture(scope="module")
def bootstrapped(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """infra/bootstrap-vm.sh in a fresh checkout, stopped before it needs a server."""
    root = tmp_path_factory.mktemp("vm")
    shutil.copytree(REPO / "infra", root / "infra")
    shutil.copytree(REPO / "scripts/lib", root / "scripts/lib")
    shutil.copy(REPO / ".env.example", root)
    # Written by a run on this machine, not part of a checkout.
    (root / "infra/keycloak/realm-prod/flows-funds-realm.json").unlink(missing_ok=True)
    # The script asks Docker whether databases exist already; in this checkout none do.
    tools = root / "tools"
    tools.mkdir()
    (tools / "docker").write_text("#!/bin/sh\nexit 0\n")
    (tools / "docker").chmod(0o755)
    out = subprocess.run(
        ["bash", "infra/bootstrap-vm.sh", "--files-only"],
        cwd=root,
        env=clean_env(PATH=f"{tools}:{os.environ['PATH']}"),
        capture_output=True,
        text=True,
        stdin=subprocess.DEVNULL,
    )
    assert out.returncode == 0, out.stdout + out.stderr
    return root


def env_file(path: Path) -> dict[str, str]:
    pairs = (line.partition("=") for line in path.read_text().splitlines() if "=" in line)
    return {k: v.split(" #")[0].strip().strip("\"'") for k, _, v in pairs if not k.startswith("#")}


def test_bootstrap_writes_secrets_that_production_accepts(bootstrapped: Path) -> None:
    env = env_file(bootstrapped / ".env")
    out = preflight(**{name: env.get(name, "") for name in SECRETS})
    assert out.returncode == 0, out.stderr
    assert len({env[name] for name in SECRETS}) == len(SECRETS), "a secret is used twice"
    assert (bootstrapped / ".env").stat().st_mode & 0o077 == 0


def test_the_production_realm_has_no_known_credentials(bootstrapped: Path) -> None:
    path = bootstrapped / "infra/keycloak/realm-prod/flows-funds-realm.json"
    text = path.read_text()
    realm = json.loads(text)
    humans = [u["username"] for u in realm.get("users", []) if not u.get("serviceAccountClientId")]
    assert humans == []
    assert "REPLACE" not in text
    known = {value for _, value in published_defaults()}
    assert not known & {c.get("secret") for c in realm["clients"]}
    web = next(c for c in realm["clients"] if c["clientId"] == "flows-funds-web")
    assert "localhost" not in json.dumps(web)
    assert web["secret"] == env_file(bootstrapped / ".env")["KEYCLOAK_CLIENT_SECRET"]


def test_images_build_with_the_versions_ci_tests_with() -> None:
    ci = (REPO / ".github/workflows/ci.yml").read_text()
    api, web = ((REPO / f"apps/{a}/Dockerfile").read_text() for a in ("api", "web"))
    uv = re.search(r'UV_VERSION: "([^"]+)"', ci)
    pnpm = re.search(r'PNPM_VERSION: "([^"]+)"', ci)
    assert uv and pnpm
    assert f"uv:{uv[1]}" in api
    assert f"pnpm@{pnpm[1]}" in web
    assert "--frozen-lockfile" in web


def test_the_panel_bundler_in_the_image_is_the_one_from_the_lockfile() -> None:
    """The image installs its bundler from its own small lockfile (infra/web-bundler)."""
    wanted = json.loads((REPO / "infra/web-bundler/package.json").read_text())["dependencies"]
    lock = (REPO / "pnpm-lock.yaml").read_text()
    for name, version in wanted.items():
        assert re.search(rf"^  '?{re.escape(name)}@{re.escape(version)}'?:", lock, re.M), (
            f"{name}@{version} is not what pnpm-lock.yaml has"
        )
