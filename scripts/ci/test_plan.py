"""Tests for the CI planner (scripts/ci/plan.py) and check_externals_growth.py.

The planner decides which checks a PR skips, so it is guarded like product code:
each rule has a case here, unknown input must widen to the full suite, and the
API suite's out-of-tree file reads must be declared (the import graph cannot see
a test that reads `apps/web/lib/foo.ts` from disk).
"""

from __future__ import annotations

import ast
import fnmatch
import json
import re
import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))

import check_externals_growth as cx
import image_smoke
from plan import (
    API_DECLARED_INPUTS,
    API_NARROW_INPUTS,
    BRIDGE_HOST_PATHS,
    IMAGE_INPUTS,
    IMAGE_JOBS,
    LANES,
    NON_GATING_LANES,
    REPO,
    _match,
    plan_for,
    write_github_output,
)

MODS = ["discovery", "conformance", "pcomp"]


def lanes(*files: str) -> set[str]:
    return set(plan_for(list(files), MODS).lanes)


def test_docs_only_runs_nothing() -> None:
    assert lanes("docs/DEPLOY.md", "README.md", "papers/x.pdf", "landing/index.html") == set()


def test_unknown_path_forces_full() -> None:
    p = plan_for(["some/new/thing.toml"], MODS)
    assert p.full and set(p.lanes) == set(LANES) and set(p.modules) == set(MODS)
    assert set(p.images) == set(IMAGE_INPUTS)  # a full run builds and smokes every image
    assert p.unknown == ["some/new/thing.toml"]


@pytest.mark.parametrize(
    "path", [".github/workflows/ci.yml", "scripts/ci/plan.py", "Makefile", "pyproject.toml"]
)
def test_ci_contract_forces_full(path: str) -> None:
    p = plan_for([path], MODS)
    assert p.full and set(p.lanes) == set(LANES)


def test_api_source_selects_pg_lane() -> None:
    # Postgres-only behaviour (SKIP LOCKED, NOTIFY, advisory locks, ON CONFLICT) is
    # spread over apps/api; an api change that skipped the pg lane would ship untested.
    assert lanes("apps/api/src/mate/api/routes/admin.py") == {"static", "api", "pg"}
    assert lanes("apps/api/alembic/versions/0018_hub_datasets.py") == {"static", "api", "pg"}
    assert "pg" in lanes("packages/module-sdk-py/src/mate/sdk/context.py")
    assert "pg" in lanes("uv.lock")


@pytest.mark.parametrize(
    "path",
    [
        "apps/web/components/foo.tsx",  # web only
        "modules/pcomp/HOW_TO_USE.md",  # api-narrow-input (guide tests)
        "apps/web/lib/runtime-externals.json",  # api-declared-input
        "modules/discovery/module.py",  # module-manifest-consumer
    ],
)
def test_web_only_and_guide_only_do_not_select_pg(path: str) -> None:
    # None of these can change database behaviour; selecting pg here would make
    # the lane always-on and cost feedback time for nothing.
    assert "pg" not in lanes(path)


def test_sdk_change_runs_every_module_suite() -> None:
    p = plan_for(["packages/module-sdk-py/src/mate/sdk/context.py"], MODS)
    assert set(p.modules) == set(MODS) and {"static", "api", "modules"} <= set(p.lanes)


def test_module_change_selects_only_that_module() -> None:
    p = plan_for(["modules/discovery/module.py"], MODS)
    assert set(p.modules) == {"discovery"}
    assert {"static", "api", "modules"} == set(p.lanes)


def test_module_guide_change_runs_guide_checks_only() -> None:
    p = plan_for(["modules/pcomp/HOW_TO_USE.md"], MODS)
    assert set(p.lanes) == {"static", "api"} and not p.modules
    assert "apps/api/tests/test_module_guides.py" in p.api_targets


def test_narrowing_loses_to_a_full_api_selection() -> None:
    p = plan_for(["modules/pcomp/HOW_TO_USE.md", "apps/api/src/mate/api/main.py"], MODS)
    assert p.api_targets == []  # whole suite


def test_module_panel_runs_web() -> None:
    assert "web" in lanes("modules/discovery/panel/index.tsx")


def test_web_only_change_skips_api() -> None:
    assert lanes("apps/web/components/foo.tsx") == {"web"}


@pytest.mark.parametrize(
    "path",
    [
        "apps/web/lib/session/pg-store.ts",
        "apps/web/lib/session/pg-store.pg.test.ts",
        "apps/web/auth.ts",
        "apps/web/lib/server-auth.ts",
        "apps/web/app/api/auth/[...nextauth]/route.ts",
        "apps/web/app/logout/route.ts",
        "apps/web/package.json",
        "pnpm-lock.yaml",
    ],
)
def test_web_session_store_runs_the_pg_lane(path: str) -> None:
    # The pg session store is only exercised by `*.pg.test.ts` in the pg lane; a
    # store, driver or wiring change that ran only the web lane would ship untested.
    assert {"web", "pg"} <= lanes(path)


def test_every_web_pg_test_is_selected_by_its_own_change() -> None:
    # A `*.pg.test.ts` outside WEB_PG_INPUTS would never select the lane that runs it.
    pg_tests = sorted(
        str(p.relative_to(REPO))
        for p in (REPO / "apps/web").rglob("*.pg.test.ts")
        if "node_modules" not in p.parts
    )
    assert pg_tests, "the web session stores have Postgres tests"
    for path in pg_tests:
        assert "pg" in lanes(path), f"{path} does not select the pg lane"


def test_web_files_a_pg_test_drives_select_the_pg_lane() -> None:
    # The web pg tests also drive session callers outside lib/session (auth.ts, route
    # handlers, lib/server-auth). A change to one of those that selected only the web
    # lane would skip the only tests of its store behaviour: list it in WEB_PG_INPUTS.
    web = REPO / "apps/web"
    driven: set[str] = set()
    for test in web.rglob("*.pg.test.ts"):
        if "node_modules" in test.parts:
            continue
        for spec in re.findall(r"""["']@/([^"']+)["']""", test.read_text()):
            for candidate in (f"{spec}.ts", f"{spec}.tsx", f"{spec}/index.ts"):
                if (web / candidate).is_file():
                    driven.add(f"apps/web/{candidate}")
    assert "apps/web/lib/server-auth.ts" in driven, "the scan finds the W2 pg tests' imports"
    for path in sorted(driven):
        assert "pg" in lanes(path), f"{path} is driven by a web pg test but does not select pg"


def test_web_file_read_by_api_tests_runs_api() -> None:
    assert lanes("apps/web/lib/runtime-externals.json") == {"web", "api", "static"}


def test_landing_site_read_by_api_tests_runs_api() -> None:
    p = plan_for(["landing/docs/site/guides.json"], MODS)
    assert set(p.lanes) == {"api"} and p.api_targets == ["apps/api/tests/test_module_guides.py"]


def test_python_outside_owners_gets_lint() -> None:
    assert lanes("landing/docs/gen-endpoints.py") == {"static"}


def test_ops_inputs_run_api() -> None:
    assert lanes("docker-compose.yml") == {"api", "pg"}
    assert lanes(".env.example") == {"api", "pg"}
    assert lanes("infra/keycloak/realm.json") == {"api", "pg"}


@pytest.mark.parametrize(
    "path",
    [
        "deploy/base/kustomization.yaml",
        "deploy/overlays/prod/params.env",
        "deploy/policy/hardened.rego",
        "deploy/components/images/RELEASE",
        "deploy/schemas/core/deployment-apps-v1.json",
        "deploy/tests/test_manifests.py",
        "infra/patroni/Dockerfile",
        "infra/ops/pgdump-to-s3.sh",
        "infra/keycloak/tools.Dockerfile",
        "infra/keycloak/patch-realm-urls.sh",
    ],
)
def test_deploy_inputs_run_the_manifest_checks(path: str) -> None:
    # Unknown before K1 (full suite) or ops-input (api + pg, which never render a manifest).
    p = plan_for([path], MODS)
    assert not p.full and p.unknown == []
    assert "static" in p.lanes and "api" not in p.lanes and "pg" not in p.lanes


def test_other_infra_still_runs_api() -> None:
    # test_social_login_config.py reads this script; the deploy rule must not swallow it.
    assert lanes("infra/keycloak/configure-social-idps.sh") == {"api", "pg"}


@pytest.mark.parametrize(
    "path", ["landing/Dockerfile", "landing/nginx.conf", "landing/Dockerfile.dockerignore"]
)
def test_landing_image_definition_runs_its_smoke(path: str) -> None:
    # landing/** is otherwise NO_LANE: without this rule an nginx.conf that writes
    # outside /tmp (dies on the read-only rootfs) or emits absolute redirects
    # (Location: http://<pod>:8080/...) merges without ever being run.
    p = plan_for([path], MODS)
    assert set(p.lanes) == {"image"} and set(p.images) == {"landing"}


@pytest.mark.parametrize(
    ("path", "also"),
    [
        # Each also keeps the lanes it selected before it was an image input.
        ("apps/api/Dockerfile", {"api"}),
        ("modules/discovery/manifest.yaml", {"api", "modules"}),
        ("modules/pcomp/pyproject.toml", {"api", "modules"}),
        ("apps/api/src/mate/api/modules/installer.py", {"api", "static"}),
        ("apps/api/src/mate/api/modules/runtimes/jvm.py", {"api", "jvm"}),
        ("apps/web/scripts/bundle-modules.mjs", {"web"}),
        ("apps/web/scripts/bundler/package-lock.json", {"web"}),
    ],
)
def test_api_image_definition_runs_its_smoke(path: str, also: set[str]) -> None:
    # The api image bakes every module venv, the panel bundles and the prebuilt
    # mode: a manifest dep that needs a writable HOME, or a bundler that stops
    # failing the build on a broken panel, only shows up when the image runs
    # read-only. Without these rules such a change merges unbuilt.
    p = plan_for([path], MODS)
    assert set(p.images) == {"api"}
    assert {"image", *also} <= set(p.lanes)


def test_dockerignore_rebuilds_every_image_built_from_the_repo_root() -> None:
    # It filters the build context of both root-context images (landing has its own).
    p = plan_for([".dockerignore"], MODS)
    assert set(p.images) == {"api", "web"} and set(p.lanes) == {"image"}


@pytest.mark.parametrize(
    ("path", "also"),
    [
        ("apps/web/Dockerfile", {"web"}),
        ("pnpm-lock.yaml", {"web", "pg"}),
        ("package.json", {"web"}),
        ("apps/web/next.config.ts", {"web"}),
        ("apps/web/package.json", {"web", "pg"}),
    ],
)
def test_web_image_definition_runs_its_smoke(path: str, also: set[str]) -> None:
    # The web image runs read-only as uid 10001 behind tini: a lockfile that no
    # longer matches (the image resolved other versions and `next build` failed its
    # typecheck), a config that drops the standalone output or a Dockerfile whose
    # PID 1 swallows SIGTERM only fails when the image is built and run.
    p = plan_for([path], MODS)
    assert "web" in p.images
    assert {"image", *also} <= set(p.lanes)


def test_web_app_code_does_not_rebuild_the_web_image() -> None:
    p = plan_for(["apps/web/app/page.tsx"], MODS)
    assert "image" not in p.lanes and not p.images


def test_module_code_does_not_rebuild_the_api_image() -> None:
    # Code is covered by the module's own suite; only manifest/pyproject decide venvs.
    p = plan_for(["modules/discovery/module.py"], MODS)
    assert "image" not in p.lanes and not p.images


def test_image_inputs_name_real_files_and_smoke_kinds() -> None:
    # A renamed Dockerfile or moved input would otherwise silently stop selecting its smoke.
    tracked = subprocess.run(
        ["git", "ls-files"], cwd=REPO, capture_output=True, text=True, check=True
    ).stdout.splitlines()
    for kind, inputs in IMAGE_INPUTS.items():
        assert kind in image_smoke.KINDS, f"no image_smoke.py kind for planner image {kind!r}"
        assert image_smoke.KINDS[kind].dockerfile in inputs
        for pattern in inputs:
            assert any(_match(f, [pattern]) for f in tracked), f"stale image input: {pattern}"


def _workflow_jobs() -> dict[str, dict[str, object]]:
    import yaml

    doc = yaml.safe_load((REPO / ".github/workflows/ci.yml").read_text(encoding="utf-8"))
    return doc["jobs"]


def test_workflow_gate_counts_every_gating_lane_and_builds_every_image(tmp_path: Path) -> None:
    # The planner and ci.yml must agree, or a selected check silently never runs or
    # never counts: a lane dropped from the gate's `needs` or its result loop passes
    # PRs it should block; the non-gating image lane slipping into the gate before its
    # two green weeks on main blocks PRs on an unproven job; a new image kind with no
    # job (or a job reading the wrong output) is "selected" and never built.
    jobs = _workflow_jobs()
    gating = [lane for lane in LANES if lane not in NON_GATING_LANES]
    gate = jobs["gate"]
    assert set(gate["needs"]) == {"plan", *gating}  # type: ignore[index]
    gate_script = gate["steps"][0]["run"]  # type: ignore[index]
    loop = re.search(r"for lane in (\(.*?\)):", gate_script)
    assert loop and list(ast.literal_eval(loop.group(1))) == gating
    for lane in gating:
        assert jobs[lane]["if"] == f"needs.plan.outputs.run_{lane} == 'true'"

    owned = [k for kinds in IMAGE_JOBS.values() for k in kinds]
    assert sorted(owned) == sorted(IMAGE_INPUTS), "each image kind needs exactly one CI job"
    plan_outputs = jobs["plan"]["outputs"]  # type: ignore[index]
    for job in IMAGE_JOBS:
        out = f"images_{job.removeprefix('image_')}"
        assert plan_outputs[out] == f"${{{{ steps.plan.outputs.{out} }}}}"  # type: ignore[index]
        assert jobs[job]["if"] == f"needs.plan.outputs.{out} != ''"
        assert f"needs.plan.outputs.{out}" in json.dumps(jobs[job]["steps"])
        assert job not in gate["needs"]  # type: ignore[operator]

    # The outputs those jobs read carry exactly the kinds the plan selected.
    dest = tmp_path / "out"
    write_github_output(plan_for(["landing/nginx.conf"], MODS), str(dest))
    outputs = dict(line.split("=", 1) for line in dest.read_text().splitlines())
    assert outputs["images_api"] == "" and outputs["images_small"] == "landing"
    write_github_output(plan_for(["some/new/thing.toml"], MODS), str(dest))
    outputs = dict(line.split("=", 1) for line in dest.read_text().splitlines())
    assert outputs["images_api"] == "api" and outputs["images_small"] == "landing web"


def test_jvm_sdk_runs_jvm_only() -> None:
    assert lanes("packages/module-sdk-jvm/build.gradle.kts") == {"jvm"}


@pytest.mark.parametrize(
    "path",
    [
        # 7c9f31f changed this file alone and broke every JVM precompute; the
        # JVM conformance cases never ran because no rule selected the jvm lane.
        "apps/api/src/mate/api/modules/event_log_access.py",
        "apps/api/src/mate/api/modules/ctx_rpc.py",
        "apps/api/src/mate/api/modules/runtimes/jvm.py",
        "apps/api/tests/fixtures/conformance_worker/module.py",
    ],
)
def test_bridge_host_change_runs_jvm_conformance(path: str) -> None:
    assert {"api", "jvm"} <= lanes(path)


def test_bridge_host_paths_exist() -> None:
    for pat in BRIDGE_HOST_PATHS:
        base = pat[:-3] if pat.endswith("/**") else pat
        assert (REPO / base).exists(), f"stale bridge host path: {pat}"


def test_uv_lock_runs_python_not_web() -> None:
    p = plan_for(["uv.lock"], MODS)
    assert "web" not in p.lanes and set(p.modules) == set(MODS)


def test_plan_is_deterministic() -> None:
    files = ["modules/pcomp/a.py", "apps/web/x.tsx", "docs/a.md"]
    assert plan_for(files, MODS).to_json() == plan_for(list(reversed(files)), MODS).to_json()


# --- declared-input guard --------------------------------------------------------

_ROOT_ALIAS = re.compile(r"^\s*(\w+)\s*=\s*(.*parents\[3\].*)$")
_ALIAS_DEF = re.compile(r"^\s*(\w+)\s*=\s*(\w+)((?:\s*/\s*\"[^\"]+\")+)\s*$")
_LIT = re.compile(r"\"([^\"]+)\"")


def _out_of_tree_reads() -> set[str]:
    """Repo-relative prefixes the API tests build from the repo root."""
    return {path for path, _ in _reads_by_test()}


def _reads_by_test() -> set[tuple[str, str]]:
    """(repo-relative path or glob, reading test file) pairs."""
    found: set[tuple[str, str]] = set()
    for test in sorted((REPO / "apps/api/tests").glob("*.py")):
        src = test.read_text(encoding="utf-8")
        alias: dict[str, str] = {}
        usage_lines: list[str] = []
        for line in src.splitlines():
            m = _ROOT_ALIAS.match(line)
            if not m and not _ALIAS_DEF.match(line):
                usage_lines.append(line)
            if m:
                tail = m.group(2).split("parents[3]", 1)[1]
                segs = _LIT.findall(tail.split(".")[0] if "." in tail and "/" not in tail else tail)
                alias[m.group(1)] = "/".join(segs)
                continue
            m = _ALIAS_DEF.match(line)
            if m and m.group(2) in alias:
                alias[m.group(1)] = "/".join(
                    s for s in [alias[m.group(2)], *_LIT.findall(m.group(3))] if s
                )
        # Alias definitions are not reads; only uses of an alias are.
        usage = "\n".join(usage_lines)
        for name, base in alias.items():
            # Segments: "literal", f"..." or a variable; the last two become `*`.
            seg = r"(?:f?\"[^\"]+\"|[A-Za-z_]\w*)"
            pattern = rf"\b{name}\b((?:\s*/\s*{seg})*)\)?(?:\s*\.r?glob\(\"([^\"]+)\"\))?"
            for m in re.finditer(pattern, usage):
                segs = [
                    t[1:-1] if t.startswith('"') else "*"
                    for t in re.findall(r'f?"[^"]+"|[A-Za-z_]\w*', m.group(1))
                ]
                path = "/".join(s for s in [base, *segs] if s)
                if path:
                    found.add((path, str(test.relative_to(REPO))))
                    if m.group(2):  # a glob below the path: record the pattern too
                        found.add((f"{path}/{m.group(2)}", str(test.relative_to(REPO))))
    return found


# One concrete file per narrowed pattern, used to ask "does this read cover it?".
_NARROW_PROBES: dict[str, list[str]] = {
    "modules/*.md": [
        f"{p.parent.relative_to(REPO)}/HOW_TO_USE.md"
        for p in sorted((REPO / "modules").glob("*/manifest.yaml"))
    ],
    "landing/docs/site/**": ["landing/docs/site/guides.json"],
}


def _covers(read: str, probe: str, all_reads: set[str]) -> bool:
    if any(ch in read for ch in "*?["):
        return fnmatch.fnmatchcase(probe, read)
    if read == probe:
        return True
    # A bare directory read covers everything below it, unless the same test only
    # ever globs it for something narrower (recorded as a separate glob entry).
    return probe.startswith(read + "/") and not any(
        r.startswith(read + "/") and any(ch in r for ch in "*?[") for r in all_reads
    )


def test_narrowed_inputs_have_no_other_readers() -> None:
    assert set(_NARROW_PROBES) == set(API_NARROW_INPUTS)
    reads = _reads_by_test()
    by_test: dict[str, set[str]] = {}
    for path, test in reads:
        by_test.setdefault(test, set()).add(path)
    bad = []
    for pattern, probes in _NARROW_PROBES.items():
        allowed = set(API_NARROW_INPUTS[pattern])
        for test, paths in by_test.items():
            if test in allowed:
                continue
            for path in paths:
                if any(_covers(path, probe, paths) for probe in probes):
                    bad.append(f"{test} reads {path}")
    assert not bad, (
        "These API tests read inputs that API_NARROW_INPUTS sends to other tests only. "
        f"Add the test to the pattern's list in scripts/ci/plan.py: {bad}"
    )


def test_guard_finds_known_reads() -> None:
    reads = _out_of_tree_reads()
    assert "apps/web/lib/runtime-externals.json" in reads
    assert any(r.startswith("landing/docs/site") for r in reads)


def test_api_out_of_tree_reads_are_declared() -> None:
    missing = []
    for path in sorted(_out_of_tree_reads()):
        if path.startswith("apps/api"):
            continue
        # A prefix (directory) read: any file below it must select the API suite.
        probe = path if "." in path.rsplit("/", 1)[-1] else f"{path}/__probe__.txt"
        selected = lanes(probe)
        # JVM build outputs (conformance jars) only exist after `make jvm`; the jvm lane
        # builds them and runs test_worker_conformance.py itself.
        if "api" not in selected and not (
            path.startswith("packages/module-sdk-jvm/") and "jvm" in selected
        ):
            missing.append(path)
    assert not missing, (
        "apps/api/tests read these paths but a change to them would skip the API suite. "
        f"Add them to API_DECLARED_INPUTS in scripts/ci/plan.py: {missing}"
    )


def test_declared_inputs_exist() -> None:
    for pat in API_DECLARED_INPUTS:
        base = pat[:-3] if pat.endswith("/**") else pat
        assert (REPO / base).exists(), f"stale declared input: {pat}"
        assert _match(base if not pat.endswith("/**") else base + "/x", [pat])


# --- runtime-externals growth (check_externals_growth.py) ------------------------


def test_externals_files_run_the_growth_check() -> None:
    # The check lives in the static lane; a change to either file must reach it.
    assert "static" in lanes("apps/web/lib/runtime-externals.json")
    assert lanes("apps/web/lib/runtime-externals.deprecated.json") == {"web", "static"}


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@t", *args],
        cwd=repo,
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()


def _commit_externals(
    repo: Path, externals: list[str], deprecated: dict[str, str] | None = None
) -> str:
    lib = repo / Path(cx.EXTERNALS).parent
    lib.mkdir(parents=True, exist_ok=True)
    (repo / cx.EXTERNALS).write_text(json.dumps(externals))
    (repo / cx.DEPRECATED).write_text(json.dumps(deprecated or {}))
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "externals")
    return _git(repo, "rev-parse", "HEAD")


@pytest.fixture
def ext_repo(tmp_path: Path) -> Path:
    _git(tmp_path, "init", "-q", "-b", "main")
    return tmp_path


def test_externals_removal_requires_prior_deprecation(ext_repo: Path) -> None:
    # A web pod still serves panels bundled against the deployed list: dropping a
    # specifier those bundles import makes them throw at mount. Removal is allowed
    # only once the *deployed* version already deprecated it.
    base = _commit_externals(ext_repo, ["react", "d3-hierarchy"])

    _commit_externals(ext_repo, ["react"])
    assert cx.check(ext_repo, base) == [
        f"'d3-hierarchy' was removed but is not in {cx.DEPRECATED} at the baseline"
    ]

    # Deprecating in the same change as the removal is not a prior deprecation.
    _commit_externals(ext_repo, ["react"], {"d3-hierarchy": "panels moved to elk"})
    assert len(cx.check(ext_repo, base)) == 1

    deployed = _commit_externals(
        ext_repo, ["react", "d3-hierarchy"], {"d3-hierarchy": "panels moved to elk"}
    )
    _commit_externals(ext_repo, ["react", "recharts"])  # remove + grow
    assert cx.check(ext_repo, deployed) == []


def test_externals_baseline_is_the_prod_release(ext_repo: Path) -> None:
    released = _commit_externals(ext_repo, ["react", "sonner"])
    main_tip = _commit_externals(ext_repo, ["react"], {"sonner": "unused"})

    # No prod release yet: the fallback ref (its merge base with HEAD).
    sha, _ = cx.resolve_baseline(ext_repo, prod_ref="deploy/prod", fallback_ref="main")
    assert sha == main_tip

    # Prod runs an older commit: that is what the change must stay compatible with,
    # so main's later deprecation does not count yet.
    _git(ext_repo, "branch", "deploy/prod", released)
    _git(ext_repo, "checkout", "-q", "deploy/prod")
    (ext_repo / cx.RELEASE).parent.mkdir(parents=True)
    (ext_repo / cx.RELEASE).write_text(f"source_sha={released}\napi_inputs=0\n")
    _git(ext_repo, "add", "-A")
    _git(ext_repo, "commit", "-qm", "deploy")
    _git(ext_repo, "checkout", "-q", "main")
    _commit_externals(ext_repo, [])  # drops sonner and react

    sha, _ = cx.resolve_baseline(ext_repo, prod_ref="deploy/prod", fallback_ref="main")
    assert sha == released
    assert len(cx.check(ext_repo, sha)) == 2

    # An unresolvable baseline is an error, never a silent pass.
    with pytest.raises(cx.BaselineError):
        cx.resolve_baseline(ext_repo, prod_ref="nope", fallback_ref="nope")
