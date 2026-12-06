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
 (scripts/ci/    │ ──► modules ─┤
  plan.py)       │ ──► web     ─┼─► CI gate   (the one required check)
                 │ ──► jvm     ─┤
                 │ ──► pg      ─┘
                 │ ──► image_api    ┐  image lane: shows on the PR, not in the
                 └ ──► image_small  ┘  gate yet (§8)
```

| Lane | `make` target | What it proves | Local time (4 cores) |
|---|---|---|---|
| `static` | `ci-static` | ruff lint + format, module manifests, `HOW_TO_USE.md` guides, planner tests, pyright ratchet, `deploy-validate` (k8s manifests) | 25 s |
| `api` | `ci-api` | `apps/api/tests` (981 tests), parallel via pytest-xdist | 62 s (176 s serial) |
| `modules` | `ci-modules` | each selected `modules/<id>/tests` on the platform env | ~60 s for all 16 |
| `web` | `ci-web` | `tsc --noEmit` for `apps/web` + esbuild of every module panel | 5-17 s |
| `jvm` | `ci-jvm` | `make jvm` (incl. SDK unit tests) + cross-runtime conformance, on JDK 21 | see §6 |
| `pg` | `ci-pg` | Postgres 16: `alembic upgrade head` on PG, `pg` tests, `pg_parity` files on PG | 38 s incl. container start (image cached); `api` 64 s on the same box |
| `image` | none: `image_smoke.py --build --kind <k>` (`make check-changed` runs it) | builds the selected images (api, web, landing) and runs each read-only as the cluster does (§8) | see §8 |

CI runs exactly the `make ci-*` targets (the image lane: `image_smoke.py --build --kind <k>`,
as `run_lanes.py` does), so a local run is the same check.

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
- `modules/**/*.md`, `landing/docs/site/**` -> guide validation + only the API test
  files listed in `API_NARROW_INPUTS` (they are the only readers, guarded below).
- `apps/web/**`, TS packages, `pnpm-lock.yaml` -> web. The API suite is added only for
  the web files it reads (`API_DECLARED_INPUTS`).
- `deploy/**`, `infra/patroni/**`, `infra/ops/**`, `infra/keycloak/tools.Dockerfile`,
  `infra/keycloak/patch-realm-urls.sh` -> static (`DEPLOY_INPUTS`): `make deploy-validate`
  renders both overlays, runs `kubeconform -strict` against the vendored schemas in
  `deploy/schemas/`, `conftest` against `deploy/policy/`, and `deploy/tests/`. The tools
  are pinned in `scripts/ci/deploy_tools.sh`; `make deploy-tools` installs them into `.venv/bin`
  (linux/darwin, amd64/arm64). `make deploy-dryrun` adds a server-side
  dry-run on a local kind cluster (not in CI).
- compose files, `.env.example`, other `infra/**`, `scripts/**` -> API suite (tests read
  several of them; there is no dedicated ops lane).
- `pg` follows every whole-suite API reason (`api-owner`, `sdk-py`, `python-lock`,
  `ops-input`, `PG_REASONS` in `plan.py`), never the narrow ones (guides, web files
  read by API tests, module manifests). Postgres-only behaviour (SKIP LOCKED, NOTIFY,
  advisory locks, `ON CONFLICT`, time zones) is spread over `apps/api`, so a narrower
  path list would be a recall risk; the lane runs in parallel with `api`.
- Image inputs (`IMAGE_INPUTS`: Dockerfiles, `.dockerignore`, `modules/*/manifest.yaml` and
  `pyproject.toml`, the module installer/prebuild/runtimes, the panel bundler, the web
  lockfile/workspace/`package.json`s/`next.config.ts`, `landing/{Dockerfile,nginx.conf}`)
  -> the `image` lane (`image_api` or `image_small`, §8) on top of the lanes the path
  already selects.
- Prose (`docs/**`, top-level `*.md`, other `landing/**`, `papers/**`, agent/editor config)
  -> nothing but the plan and the gate.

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

`python3 scripts/ci/backtest.py` replays history through the planner. On the 87
non-merge commits up to 2026-11-18:

- owner recall: **404/404**. Every test file changed in a commit is still selected
  when only that commit's non-test files are planned.
- full suite 14%, nothing to run 18%, API suite 80% (30 of those narrowed to the
  guide tests), module suites 18%, web 29%, jvm 14%.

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
- Replaying the 87 commits with these measured job times: always-full ≈ 454
  runner-min, with selection ≈ 168 runner-min (**63% less**), and 60% fewer jobs.
  Conservative: a partial module selection is still priced as the full 55 s job. A docs-only PR (18% of
  history) costs plan + gate, about 10 s.

Compute for public repositories on GitHub-hosted runners is free. The cost here is
mainly **feedback time**, and the shared queue when agents push in parallel.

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
  empty bypass list. **CODEOWNERS deferred** until the project has more contributors.
  Until then nothing stops a PR from editing `.github/workflows/` or `scripts/ci/`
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
- **Image lane not in the gate yet** (§8). It joins `CI gate` after two green weeks on
  `main` (HA I15); until then a red `image_api`/`image_small` is visible on the PR but
  does not block it. Compose files still run the API suite only.
- **No ESLint gate.** `next lint` has no config. Add one (prefer a non-interactive flat
  config) before gating on it.
- **Module suites run on the platform env**, so module-only dependencies make tests
  skip. Running each suite in its materialised module venv would close that gap.
- **Playwright e2e (`make e2e`)** is not in CI: it needs a running lite stack.
  A scheduled or `workflow_dispatch` lane is the cheapest next step.
- Track PR-open to merge (agent cycle time) next to the per-lane times in §4, so
  CI changes are judged on delivery and not only on runner-minutes.
- Actions on Node 20 (`checkout@v4`, `setup-uv@v6`, `setup-java@v4`,
  `setup-gradle@v4`) emit a deprecation warning; bump them when Node-24 majors are verified.

## 7. Postgres lane (`pg`)

Production runs Postgres; the `api` lane runs SQLite. The `pg` lane closes that gap
(HA spec `docs/k8s/ha/01-foundation.md` §3.1-3.2).

- **Server:** `scripts/ci/pg_up.sh` starts (or reuses) container `mate-ci-pg`, Postgres 16
  on `127.0.0.1:55432`, tmpfs data, `fsync=off`, `timezone=UTC`, `max_connections=400`,
  and prints the DSN. With `MATE_TEST_PG_URL` set it waits for that server instead. With
  neither docker nor the URL it exits 2: the lane never skips. `--reset` recreates the
  container, which is also the cleanup for old `mate_tpl_<key>` templates and the clones
  of killed runs (they are not collected automatically, since another run on the same
  server may still use them). The image is `postgres:16-alpine` pinned by its multi-arch index
  digest in `pg_up.sh`; `MATE_CI_PG_IMAGE` overrides it. CI uses the same script (not a `services:` container, which cannot take
  server args and would differ from local).
- **Schema:** a template DB built once per revision set with the real
  `alembic upgrade head` (`apps/api/tests/pg/_db.py`), then cloned per xdist worker
  (session DB) and per test (`pg_db`). So every pg run also runs the migration chain on
  Postgres, as the deploy does.
- **Markers:** `pg` = needs Postgres (everything under `apps/api/tests/pg/` gets it);
  `pg_parity` = an existing test file that runs on both backends (`MATE_TEST_DB`).
  `make ci-pg` runs `-m "pg or pg_parity"` with `MATE_TEST_DB=pg`.
- **Without a server** (`make test`, `make ci-api`, local `make check-changed`): `pg`
  items are deselected, not skipped, and the run prints
  `N Postgres tests deselected; run make ci-pg`. Locally `run_lanes.py` reports the lane
  as `NOT RUN` when `pg_up.sh --check` finds neither docker nor `MATE_TEST_PG_URL` and
  prints a closing warning; that is not a pass. `make ci` (`--full`) exits 1 in that case,
  because a full run that skipped a lane is not a full green. CI (`CI=true`) always runs it.
- **Parity guard:** `apps/api/tests/test_migrations_parity.py` migrates an empty DB to
  head and diffs it against `models.py` on both backends (`KNOWN_DRIFT` may only shrink).
- **Budget:** the `pg` job's wall time must stay at or below the `api` job's (97 s), so the
  critical path does not change. If it grows past that, trim the `pg_parity` set by
  `--durations`, never the `pg` tests.

Planner effect (backtest over the 135 non-merge commits up to 2026-12-03): before, the
lanes ran static 61 %, api 79 %, modules 19 %, web 27 %, jvm 16 %; after, the same plus
`pg` on 64 commits (47 %). Owner recall 271/271 before and after. First run on a real Postgres 16 (local, 4 cores,
fresh container): 148 tests (the `pg` tests plus the ten §3.2 `pg_parity` files) in 38 s
wall, under the `api` lane's 64 s on the same machine, so the critical path is unchanged.
CI wall time and runner minutes are recorded from the first CI run of the lane.

## 8. Image lane (`image`)

Builds the container images on GitHub before merge (GitLab only sees code after
merge) and runs `scripts/ci/image_smoke.py` against each: read-only rootfs, non-root
uid, `cap-drop ALL`, tmpfs only at the emptyDir paths (HA spec
`docs/k8s/ha/06-images-ci.md` §3.6 GitHub-side guard, §3.7 smoke).

- **Selection:** `IMAGE_INPUTS` in `plan.py`, the image-defining paths only
  (Dockerfiles, `.dockerignore`, module manifests/pyprojects, the installer, prebuild and
  runtimes, the panel bundler, the web lockfile/workspace/Next config, landing nginx).
  Module and app code is covered by its own lane. CI-contract changes, `main` and the
  weekly run build every image. The spec's other guard paths (`infra/**/Dockerfile`,
  `infra/patroni/**`, `infra/neo4j/**`, `.gitlab-ci.yml`) join with their images (HA I9,
  I10, I12, I13), each with an `image_smoke.py` kind; `scripts/ci/image_*.py` is CI
  contract already (full suite).
- **Jobs:** `IMAGE_JOBS` in `plan.py`. `image_api` (the ~8 GB image, the long build)
  runs alone; `image_small` builds web and landing. No disk cleanup step (measured
  below: not needed, and it cost 110 s). Each job builds every kind the plan gave it and fails at the
  end if any failed. `test_plan.py` checks that every image kind has exactly one job and
  that the gate's `needs` are exactly the gating lanes.
- **No layer cache, no push.** Every run is a cold build: the api image alone would fill
  most of the repo's 10 GB Actions cache and evict the uv, pnpm and Gradle caches. Add a
  cache only from measurements.
- **Not in `CI gate` yet** (`NON_GATING_LANES` in `plan.py`): it joins after two green
  weeks on `main`. The plan summary marks it "not in the CI gate yet".
- **Locally** `make check-changed` runs the same commands; without a docker daemon the
  lane is NOT RUN. On arm64 Macs the api build fails in `pcomp`'s `wasserstein` build
  (a known local failure); the amd64 runners are the reference.

**Measured on GitHub**: two `workflow_dispatch` runs on `k8s/ha-foundation`, full suite,
ubuntu-latest, cold image builds. Run A
([47500261296](https://github.com/Process-Science-Community/MATE/actions/runs/47500261296),
`2feb8fb`, 2026-12-05) still had a disk-cleanup step; run B
([47701714638](https://github.com/Process-Science-Community/MATE/actions/runs/47701714638),
`1cf7120`, 2026-12-06) is the current job without it.

| Job | Run A | Run B | Image (disk / compressed) |
|---|---|---|---|
| `image_api` | 537 s = cleanup 110 + build 342 + smoke 80 | 537 s = build 439 + smoke 90 | 7.68 GB / 1.79 GB |
| `image_small` | 132 s: landing 4 + <1, web 117 + 3 | 114 s | landing 105 MB, web 339 MB |

api smoke (run A / B): `/health` 200 after 6.2 / 8.8 s on Postgres, SIGTERM exit 0.4 s,
peak memory 575 / 606 MiB, peak `/tmp` 0 KiB.

- **Disk:** the runner has a 145 GB root disk with 87 GB free at job start. After the
  api build + smoke `/` holds 19 GB more (run B: 58 → 77 GB used, 68 GB free); that is
  the end-of-job reading, the peak during the build is not sampled. (`docker system df`
  then reports 24 GB of images and 14 GB of build cache; they share layers and do not add
  up to the `df` delta.) The HA spec's cleanup step (06-images-ci.md §3.6, "frees ≈ 30
  GB") freed 26 GB in 110 s in run A, headroom nothing needed, so it was dropped. Each job
  prints `df` before and after every image, so a shrinking runner disk shows in the log.
- **Build-time variance:** the same cold api build took 342 s and 439 s on two runs, so
  dropping the cleanup did not shorten run B's job; it removes 110 s of fixed work, and
  runner and package-index speed dominate the rest. Two samples are not a distribution;
  the two weeks on `main` before gate entry give one.
- **Feedback time:** unchanged. `CI gate` does not wait for the image jobs; it passed
  4 min 0 s (A) and 3 min 57 s (B) after the dispatch (critical path plan → pg ~220 s →
  gate), while `image_api` finished ~5 min later. A full run is ~9 min to the last job.
- **Compute:** a full run is 1265 (A) / 1259 (B) runner-s, of which the image jobs are
  669 / 651 s. The last full run before the lane
  ([46452128959](https://github.com/Process-Science-Community/MATE/actions/runs/46452128959),
  2026-11-30, no `pg` lane yet) was 323 runner-s, 138 s wall. A PR that selects only web
  or landing image inputs adds ~2 min of one runner; an api image input adds ~9 min.
  Public repo: free runners, so the cost is queue share, not money.
- **Correctness:** planner selection unchanged (`backtest.py`: owner recall 429/429 over
  207 commits; the image lane is selected on 44 of them, 21%). Both image jobs green on
  both runs; no layer cache, so every number above is a cold build.
- **Timeouts:** `image_api` 30 min (3.4x the slowest measured 530 s build + smoke),
  `image_small` 15 min (6.8x 132 s).
- **Gate entry:** two green weeks of the image jobs on `main` (push + weekly), then add
  `image_api`/`image_small` to the gate's `needs` and drop `image` from `NON_GATING_LANES`
  (`test_plan.py` checks the two together).
