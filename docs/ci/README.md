# CI and verification

How Mate's checks are organised, why, and the rules every change follows. The
short form of the rules lives in [`CLAUDE.md`](../../CLAUDE.md); this file is the
rationale and the measurements behind them.

Sources this design adapts (not copies):
[Making OpenClaw CI faster and 95% cheaper](https://vincent.build/openclaw-ci-cost-reduction/)
and its [`ci.yml`](https://github.com/openclaw/openclaw/blob/a7d05c7af04aa17ac57c994da238d0c60f058ca6/.github/workflows/ci.yml),
and [How the Claude Code team thinks about verification](https://claude.dev/blog/how-the-claude-code-team-thinks-about-verification/).

## 1. Shape

```
pull_request ─► plan ──► static ─┐
                 │ ──► api     ─┤
                 │ ──► postgres ┤  (the API suite again, when all of it is selected)
 (scripts/ci/    │ ──► modules ─┼─► CI gate   (the one required check)
  plan.py)       │ ──► web     ─┤
                 │ ──► jvm     ─┤
                 │ ──► ops     ─┤
                 └ ──► images  ─┘
```

| Lane | `make` target | What it proves | Local time (4 cores) |
|---|---|---|---|
| `static` | `ci-static` | ruff lint + format, module manifests, `HOW_TO_USE.md` guides, module versions + security scan (`module_checks.py`, rules in [`MODULE_REVIEW.md`](../MODULE_REVIEW.md)), planner tests, dependency audit, pyright ratchet, SDK wheel proof | 23 s, of which the proof 9 s |
| `api` | `ci-api` | `apps/api/tests` (1129 tests on 2026-12-26), parallel via pytest-xdist | 62 s (176 s serial), measured with 981 tests |
| `postgres` | `ci-postgres` | the whole API suite on PostgreSQL 16, production's database: real migrations instead of `create_all`, real transactions. Needs Docker, starts its own container. Runs with `api`, unless that was narrowed to named files | 60 s, `api` on the same machine (8 cores) 32 s; both about 80 s with `-n 4` |
| `modules` | `ci-modules` | each selected `modules/<id>/tests` on the platform env | ~60 s, measured with 16 suites (19 on 2026-12-26) |
| `web` | `ci-web` | npm audit of what ships ([`web_audit.py`](../../scripts/ci/web_audit.py): fails on a critical/high advisory with a fix older than 7 days, warns if npm does not answer) + ESLint for `apps/web` and the module panels + `tsc --noEmit` + esbuild of every module panel + a check that their Tailwind classes compile + browser and server agree on the names the usage log may contain | 12-25 s, of which the audit 1 s and ESLint 5 s |
| `jvm` | `ci-jvm` | `make jvm` (incl. SDK unit tests) + cross-runtime conformance, on JDK 21 | see §6 |
| `ops` | `ci-ops`, `ci-ops-docker` | what production promises: the merged compose files (secrets required, limits fit the VM, one public port), shellcheck, the deploy script and rollback against a pretended docker, the alerts; with containers: a real Caddy with the production configuration, and a backup restored on a clean stack with every row and file compared | 34 s; containers' part see §4 |
| `images` | `ci-images` | the images build and start as in production (not root). For the api image that is `make sandbox-check`, the attacks on the module sandbox | see §4 |

CI runs exactly the `make ci-*` targets, so a local run is the same check.

**Local output.** `make check-changed` prints one line per lane. A lane that fails also prints the
failing test ids or `file:line` findings, at most 20; the full log is in `.ci-logs/<lane>.log`.
`VERBOSE=1` streams everything. `make ci-plan` names at most five reasons, `make ci-plan JSON=1`
gives all of them. Measured 2026-12-27 on a diff of 458 files: the plan went from 184,795 to 769
bytes.

**Copied module code.** The complexity modules share files that are byte-identical copies, because
a module cannot import from another one. `module_checks.py` (`VENDORED`) fails when the copies
drift apart. Change all of them, or take the pair off the list and say why.

**SDK wheel proof** (`scripts/ci/sdk_wheel_proof.py`, the last step of `ci-static`, so
`make check-changed` runs it too). It builds the `mate-sdk` wheel, installs `mate-sdk[test]` into a
clean venv outside the repository and runs `mate-module new`, `validate`, `test` and `run` there.
Nothing else shows that the SDK works without the monorepo: a file missing from the wheel, a
dependency or an extra that is not declared. Measured 2026-12-27, local, warm uv cache: the
proof takes 9 s (build 0.2, install 0.1, `test` 7.5, `run` 0.4); with an empty uv cache 18.5 s
(install 9.3). `make ci-static` goes from 13 s to 22.5 s. Correctness: the only check of the
wheel. Feedback time: static stays far below the `api` lane, so the critical path does not move.
Compute: +9 to 19 runner-seconds per `static` run, no new job. Shortcut: it runs whenever
`static` runs (any Python change), not only for SDK changes; a path rule for it would save about
9 s per run and is one more thing to keep right.

**Dependency audit** (`scripts/ci/audit_deps.py`, a step of `ci-static`). It asks osv.dev about
every package in `uv.lock` and fails for a finding that is rated high or critical *and* fixed in
a newer version. Findings without a fix or with a lower rating are printed only. It judges a
change only if that change touches `uv.lock`: an advisory published overnight must not turn an
unrelated pull request red. The weekly run audits the lock in any case, so it is the one that
reports new advisories. If osv.dev does not answer after three tries, the step fails and says
that the audit did not run. Not covered: `pnpm-lock.yaml`, and packages a module installs into
its own venv from its manifest.
Measured 2026-12-27, local: 1.3 s when `uv.lock` changed (one batch query plus one request per
advisory), 0.3 s when not. Correctness: the lock before this change had 57 blocking findings, the
one after it none. Feedback time: `static` stays far below `api`, the critical path does not move.
Compute: about 1 runner-second, no new job.

| Event | What runs |
|---|---|
| PR (any push, drafts included) | lanes selected by the planner |
| push to `main` | full suite (low volume, about 3 commits a day, keeps every main commit's evidence) |
| weekly schedule (Mon 04:17 UTC) | full suite, catches runner/toolchain drift no diff triggers |
| `workflow_dispatch` | full suite |

Rollback switch: set repository variable `MATE_CI_SELECTION=full` and every PR runs
the full suite. No workflow edit needed.

## 2. Selection rules (`scripts/ci/plan.py`)

Deterministic: same diff and same rules give the same plan. Every lane carries the
names of the rules that selected it (shown in the job summary).

- **Unknown path -> full suite.** A path no rule recognises never skips anything.
- **CI contract -> full suite.** `.github/workflows/ci.yml`, `scripts/ci/**`, `Makefile`,
  root `pyproject.toml`, `.python-version`.
- `apps/api/**` -> static + whole API suite. **No per-test selection inside the API
  suite**: `conftest.py` boots the whole app for most tests, and tests read files
  across the repo (see below), so a test-level import graph would be unsound.
- `packages/module-sdk-py/**`, `uv.lock` -> static + API + every module suite.
- `modules/<id>/**` -> static + API (it loads every bundled manifest) + that module's
  suite; frontend files add `web`; `performance_java` adds `jvm`.
- The host side of the worker bridge (`BRIDGE_HOST_PATHS`: `ctx_rpc.py`, `subprocess_*.py`,
  `sandbox*.py`, `event_log_access.py`, ...) -> `jvm` in addition, because only that lane
  runs the JVM conformance cases.
- `modules/**/*.md`, `landing/docs/site/**` -> guide validation + only the API test
  files listed in `API_NARROW_INPUTS` (they are the only readers, guarded below).
- `apps/web/**`, TS packages, `pnpm-lock.yaml` -> web. The API suite is added only for
  the web files it reads (`API_DECLARED_INPUTS`).
- compose files, `.env.example`, `infra/**`, `scripts/**` -> ops + API suite (its tests read
  several of them). The Dockerfiles, `pnpm-lock.yaml` and the migrations add `ops`
  (`OPS_INPUTS`): it compares versions in them, and its restore drill runs the migrations.
- `images` builds only the images whose inputs changed (`IMAGE_INPUTS`): the Dockerfile, the
  lockfiles, `.dockerignore`, the bundler, and for the api image the sandbox. **Not** application
  source: a change there that breaks `next build` but not `tsc` shows on `main`, where every image
  is built, and a red `main` cannot be deployed.
- Prose (`docs/**`, top-level `*.md`, `landing/**`, agent/editor config) and the sample data
  (`data/demo/**`, `simulated_data/**`) -> nothing but the plan and the gate.

### Declared out-of-tree inputs (the guard)

An import graph cannot see a test that reads `apps/web/lib/runtime-externals.json`
from disk. `scripts/ci/test_plan.py` scans every API test for repo-root path
building (`parents[3] / "x" / ...`, aliases, globs, variable segments) and fails if:

- a path an API test reads would *not* select the API suite (`API_DECLARED_INPUTS`), or
- a narrowed input (`API_NARROW_INPUTS`) is read by a test that is not in its list.

Both failures say which constant to edit. When adding a test that reads a file
outside `apps/api`, expect this guard to fail once and declare the input. Never
work around it by skipping.

Both guards were checked against planted faults: removing one declared input,
and the `ocel_discovery` test that copies a whole module folder. Each was caught.

### Backtest

`python3 scripts/ci/backtest.py` replays history through the planner. On the 164
non-merge commits up to 2026-12-27:

- owner recall: **350/350**. Every test file changed in a commit is still selected
  when only that commit's non-test files are planned. Tests of modules that no longer
  exist are not counted, nor is `4cdd3dc`, which put an unrelated test fix into a prose commit
  (`NOT_EVIDENCE` in the script).
- full suite 20%, nothing to run 18%, API suite 81% (32 of those narrowed to named
  test files), module suites 30%, web 37%, jvm 24%, ops 39%, images 22%.

Re-run it after changing rules. A `MISS` is a rule bug: fix the rule or widen it.

## 3. Baseline (2026-11-18, before this CI existed)

- The only workflow was `pages.yml` (landing deploy). **No check ran on PRs or main.**
- Result of that: `main` had drifted: 1 ruff error, 4 unformatted files (fixed in
  the commit that introduced CI), **306 pyright strict errors** in 31 files,
  `next lint` unconfigured (interactive prompt, so not a usable gate), and **2 failing
  `discovery` layout-router tests** (deterministic `KeyError` in
  `modules/discovery/layout/obstacles.py`, reproduced 3/3).
- API suite: 981 passed / 20 skipped in 171 s serial; 55-71 s with `-n 4`, identical
  results across 4 parallel runs (including one under CPU contention).
- Module suites: 16 suites, ~60 s total, cv4cdd 25 s the largest.
  `concept_drift_explainer` collects nothing on the platform env (its deps live only
  in the module's own venv); the lane reports this as a warning, never as a pass.

## 4. Cost and feedback time

**Measured on GitHub** (run [44275332842](https://github.com/Process-Science-Community/MATE/actions/runs/44275332842),
full suite, ubuntu-latest, warm caches, 2026-11-18):

| Job | Job wall time | of which the `make` step | Queue |
|---|---|---|---|
| plan | 5 s | - | 3 s |
| static | 30 s | 15 s | 3 s |
| web | 28 s | 9 s | 3 s |
| modules | 55 s | 42 s | 3 s |
| jvm | 84 s | 66 s | 3 s |
| api | 97 s | 84 s | 3 s |
| CI gate | 4 s | - | 3 s |

- Feedback time for a full run: about **1 min 50 s** from push to gate (critical path
  plan → api → gate). The API lane is the critical path; serial it would be ~3 min longer.
- Compute for a full run: ~5 runner-minutes. Per-job overhead (start, checkout, cached
  `uv sync`/`pnpm install`) is **13-19 s**, not the 40 s I assumed before measuring.
- Replaying the 87 non-merge commits up to 2026-11-18 with these measured job times: always-full ≈ 454
  runner-min, with selection ≈ 168 runner-min (**63% less**), and 60% fewer jobs.
  Conservative: a partial module selection is still priced as the full 55 s job. A docs-only PR (18% of
  history) costs plan + gate, about 10 s.

Compute for public repositories on GitHub-hosted runners is free. The cost here is
mainly **feedback time**, and the shared queue when agents push in parallel.

**Added on 2026-12-26** (measured on a Mac with 8 cores, not on GitHub yet; update this
after the first run there):

| | Before | After |
|---|---|---|
| Correctness | API suite on SQLite only | also on PostgreSQL 16. It found a lost update when two people save a log's first module settings at the same moment |
| | `ocelescope_bridge`: 2 tests run, 16 skip | 18 run. They found that a new plugin was read twice |
| Feedback time | critical path is `api` | `postgres` runs next to `api` and takes about as long. `modules` takes about 90 s longer when it includes `ocelescope_bridge` (24 s installation, 70 s tests), which makes it the critical path of a full run |
| Compute | ~5 runner-minutes, 7 jobs | about 8, 8 jobs |

**Added on 2026-12-27**: the lanes `ops` and `images`. Nothing was removed or narrowed.

| | Before | After |
|---|---|---|
| Correctness | compose files, proxy configuration, deploy script, backup and Dockerfiles: no check | each has one. Planted and caught: limits above the VM's memory, a public secret the preflight accepts, the development realm in production, a backup whose rows and files are from different moments |
| Feedback time | critical path `api` | unchanged for application code. `images` becomes the critical path where it runs |
| Compute | 8 jobs in a full run | 10. Of 164 past commits, 39 % would have run `ops` and 22 % `images` (20 % are full runs anyway) |

`ci-ops` takes 34 s (8 cores), the proxy test 4 s, the restore drill 20 s with local databases
instead of containers. Image pulls, the drill in containers and all of `images` are **not
measured**: Docker did not run on the machine this was written on. Fill them in after the first
run on GitHub.

The database of the `postgres` lane runs without durability, JIT and passwords. With them the same suite took
three times as long as on SQLite.

## 5. Rules (also in CLAUDE.md)

1. **Run the cheap checks before pushing.** `make check-changed` runs what CI would
   run for your diff. Don't spend shared CI on a lint error you could catch locally.
2. **Preserve required checks.** `CI gate` is the required check. Never weaken a lane,
   gate condition or ratchet to make a change pass.
3. **When selection is uncertain, run the full suite.** Add rules that widen, never
   rules that skip on a guess. New file reads from outside `apps/api` get declared.
4. **No flaky-test workarounds.** No `skip`, `xfail`, sleeps or retries to get green.
   Fix the root cause; if that's impossible, delete the test and record why in the commit.
5. **Make every test earn its place.** A test must name the behaviour it protects
   and fail for a believable bug. Prefer consolidating to adding. Deleting a
   redundant test is a deliverable; deleting the only guard for a contract is not.
6. **Ratchets only go one way.** `scripts/ci/pyright-baseline.json` may only fall:
   after fixing type errors, run `uv run python scripts/ci/pyright_ratchet.py --update`.
7. **Measure, don't assume.** Changing CI means re-running `backtest.py` and reporting
   lane times before and after, with correctness, feedback time and compute side by side.
8. **Verification means running the change.** Tests are necessary, not sufficient:
   for UI or flow changes, drive the app (`make lite`, `make e2e`) and say what you saw.
9. **Three strikes, then a human.** If a check still fails after three honest fix
   attempts, stop and report what failed, what you tried and why it didn't work.

## 6. Known gaps and next steps

- **Branch protection: enabled (2026-11-18).** Ruleset `main protection` on `main`:
  PR required, `CI gate` required and branch up to date, no force pushes or deletion,
  empty bypass list. `.github/CODEOWNERS` (added 2026-12-26) asks the maintainers for a
  review, but the ruleset as recorded here does not require one. So nothing stops a PR from editing `.github/workflows/` or `scripts/ci/`
  (a PR runs the workflow from its own head), so review those paths with extra care.
- **JVM SDK deadlock on JDK 17: fixed** (found by the first CI run, 2026-11-18).
  `WireConnection` read and wrote one blocking `SocketChannel` through
  `Channels.newInputStream`/`newOutputStream`; on JDK 17 those adapters hold the
  channel's `blockingLock()` while blocked in `read`, so every write from another
  thread waited forever (all 6 `WireConnectionTest` cases hung on 17, passed on 21).
  It now reads/writes the channel directly. The `jvm` lane builds on JDK 21 (what
  production ships) and re-runs the SDK tests on JDK 17 (the documented minimum),
  and `WireConnectionTest` has a 30 s timeout so a regression fails instead of hanging.
- **`modules/` is outside pyright's scope** (`[tool.pyright] include` covers
  `apps/api/src` and `packages/module-sdk-py/src` only), so the ratchet does not
  guard module code. Ruff does.
- **The ProM image is not built** in CI (`modules/prom_bridge/server`): it is optional and
  downloads 220 MB of packages from GitHub releases.
- **One known backtest miss** (`4cdd3dc`): a commit that changed `AGENT.md` and, unrelated, one
  API test. Prose selects nothing; no rule should change for it.
- **Module suites run on the platform env**, so module-only dependencies make tests
  skip. Running each suite in its materialised module venv would close that gap. Closed
  for `ocelescope_bridge`, whose tests need its own runtime: with `CI` set they install it
  instead of skipping.
- **Playwright e2e (`make e2e`)** is not in CI: it needs a running lite stack.
  A scheduled or `workflow_dispatch` lane is the cheapest next step.
- Track PR-open to merge (agent cycle time) next to the per-lane times in §4, so
  CI changes are judged on delivery and not only on runner-minutes.
- Actions on Node 20 (`checkout@v4`, `setup-uv@v6`, `setup-java@v4`,
  `setup-gradle@v4`) emit a deprecation warning; bump them when Node-24 majors are verified.
