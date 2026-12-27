# Documentation index

Every markdown doc in the repo, what it covers, and when to read it.

## Root (stay there by convention)

| File | What it is |
| --- | --- |
| [`/README.md`](../README.md) | Entry point: choosing a setup (`make up`, `make lite`, prod overlay), bundled modules, configuration, data layout. Read first. |
| [`/AGENT.md`](../AGENT.md) | Orientation for coding agents: commands, architecture summary, conventions, current direction. |
| [`/CLAUDE.md`](../CLAUDE.md) | Claude Code project memory: imports `AGENT.md` and adds the verification and CI rules. Kept in root because the tool loads it from there. |
| [`/PRODUCT.md`](../PRODUCT.md) | Product definition for design tooling (users, brand personality, design principles, accessibility targets). Read by the `impeccable` design skill's context script — must stay in root. |
| [`/CONTRIBUTING.md`](../CONTRIBUTING.md), [`/SECURITY.md`](../SECURITY.md) | How to contribute, how to report a vulnerability. |
| [`/CITATION.cff`](../CITATION.cff) | How to cite MATE. Papers behind the methods: [`REFERENCES.md`](./REFERENCES.md). |

`tasks.md` (root) is a gitignored personal scratchpad, not documentation.

## `docs/`

| File | What it is |
| --- | --- |
| [`INSTRUCTIONS.md`](./INSTRUCTIONS.md) | The design spec: tech-stack rationale, storage strategy, repo layout, the full module system (§5), API surface, frontend structure, job/progress architecture. The "why" behind everything; code docstrings cite its section numbers. |
| [`DEPLOY.md`](./DEPLOY.md) | Prod deploy runbook for the uni VM: proxy chain, secrets + realm setup, resource limits, Neo4j sidecar, verify checklist, update procedure, MCP server enablement. |
| [`REVIEWER_ACCESS.md`](./REVIEWER_ACCESS.md) | Anonymous conference-reviewer accounts: login URL, tracking exemption, preloaded sample content, isolation, expiry, VM steps. For the ICPM demo review; access ended on 14 Dec 2026. |
| [`MCP.md`](./MCP.md) | MCP server **consumer** reference: endpoint, auth (PAT/OAuth), scopes, tool catalog, data wall, client setup. Operator-side setup lives in `DEPLOY.md` ("MCP server"). |
| [`MODULE_REVIEW.md`](./MODULE_REVIEW.md) | How a module gets into Mate: requirements, who checks what, the security scan, version rules, uploaded vs. reviewed modules. |
| [`ci/README.md`](./ci/README.md) | CI design and verification rules: lanes, the change planner (`scripts/ci/plan.py`), declared test inputs, pyright ratchet, baseline and cost measurements. |
| [`DEV_LITE.md`](./DEV_LITE.md) | Lite dev mode: `make lite` (native, low-memory, `MODULES=`), the module creation flow, debugging recipes, troubleshooting. |
| [`strategy/hub-roadmap.md`](./strategy/hub-roadmap.md) | The plan: vision, order of work, proposed success measures, Hugging Face comparison (publishing vs. sandboxed execution), concept mapping, staged roadmap (module upload off → safe PR flow → sandboxed runner → hub), decisions log, and the open operational items (tracking/privacy, large case-study log). **Start here when continuing that work.** |
| [`strategy/platform-ecosystem-analysis.md`](./strategy/platform-ecosystem-analysis.md) | Critical look at MATE as an ecosystem of researchers and business partners, based on four papers: gaps, ranked proposals, what not to build, and the pilot that decides. Analysis only, nothing in it is built. |
| [`strategy/module-model-plan.md`](./strategy/module-model-plan.md) | **Superseded in part (2026-12-26): upload stays, in a sandbox.** Plan for replacing per-user module install/upload with a repo-only catalog plus a per-user active flag. |
| [`strategy/dataset-hub-plan.md`](./strategy/dataset-hub-plan.md) | Dataset hub (published event logs, copy-on-use) modelled on Hugging Face: owner decisions, implementation status (Stage 1a + 1b implemented), HF comparison, licensing and privacy, discovery, staged rollout with the course case-study log first. Publishing steps on prod: [`DEPLOY.md`](./DEPLOY.md#publishing-a-dataset-the-course-log). |
| [`strategy/extensibility-strategy.md`](./strategy/extensibility-strategy.md) | Forward plan for polyglot modules, isolation tiers, ProM integration and the MCP server. |
| [`design/polyglot-module-architecture.md`](./design/polyglot-module-architecture.md) | Original RFC for modules in other languages. The contract that was built is [`modules/PROTOCOL.md`](../modules/PROTOCOL.md). |
| [`design/prom-integration-module.md`](./design/prom-integration-module.md) | Original proposal for a ProM module. What was built is described in [`modules/prom_bridge/README.md`](../modules/prom_bridge/README.md). |
| [`architecture/mcp-server-design.md`](./architecture/mcp-server-design.md) | Original architecture proposal for the MCP server. Current behaviour: [`MCP.md`](./MCP.md). |
| [`REFERENCES.md`](./REFERENCES.md) | The papers behind the bundled modules, with DOIs. |
| [`S3_OFFLOAD.md`](./S3_OFFLOAD.md) | S3 storage design doc (all phases implemented): local cache + eviction, bypass-hole closure, migration + quota, hydration performance, and the still-open multi-node seams. Storage code docstrings cite it. |

## The published manual

| File | What it is |
| --- | --- |
| [`landing/docs/content/`](../landing/docs/content/) | The user-facing manual — what this index describes in one line, those chapters explain in full. Seven numbered files, one per sidebar group (the *Module guides* group comes from `modules/*/HOW_TO_USE.md`); run `make docs` after every edit. |
| [`landing/README.md`](../landing/README.md) | The landing page: deployment, preview, screenshots. |
| [`landing/docs/`](../landing/docs/README.md) | The generator (`build.mjs`), the authoring guide with the component reference, and the generated `site/` — never edit `site/` by hand. |

## `modules/`

| File | What it is |
| --- | --- |
| [`modules/README.md`](../modules/README.md) | The module authoring contract: manifest schema, SDK surface, events/capabilities, panels, checklists. Read this to build a module. |
| [`modules/CATALOG.md`](../modules/CATALOG.md) | Every module with version, log type, runtime and license. Generated by `make catalog`, never edit by hand. |
| [`modules/HOW_TO_USE.template.md`](../modules/HOW_TO_USE.template.md) | Template for a module's user guide. |
| [`modules/PROTOCOL.md`](../modules/PROTOCOL.md) | Wire protocol between the platform host and non-Python module workers (JVM today; Node/R reserved). |
| [`modules/SIDECAR_SERVICES.md`](../modules/SIDECAR_SERVICES.md) | How a module ships with its own long-running container (compose profiles, e.g. the Neo4j graph sidecar). |

Every module carries a `HOW_TO_USE.md`, its user guide in one fixed format (shown behind the **How to use** button in the app and published in the manual under *Module guides*; the format is in [`modules/README.md`](../modules/README.md) §2). Some modules also keep a `README.md` for developer and provenance notes (e.g. `modules/actor_performance/`). A module that changed since version rules were introduced has a `CHANGELOG.md` ([`MODULE_REVIEW.md`](./MODULE_REVIEW.md#versions)).

## Next to the code

| File | What it is |
| --- | --- |
| [`apps/api/README.md`](../apps/api/README.md) | Running the API on its own. |
| [`apps/web/UI.md`](../apps/web/UI.md) | UI system: page primitives, typography, spacing, tokens. |
| [`packages/module-sdk-py/README.md`](../packages/module-sdk-py/README.md) | What the Python module SDK ships. |
| [`infra/keycloak/themes/README.md`](../infra/keycloak/themes/README.md) | The Keycloak login theme: structure, local testing, upgrades. |

## Conventions

- Code comments cite docs by bare filename + section (`INSTRUCTIONS.md §5.1`, `DEPLOY.md §4b`, `S3_OFFLOAD.md`) — those files live here in `docs/`, except the `modules/` ones.
- New platform-level docs go in `docs/`; module-authoring docs go in `modules/`; root stays limited to the files above.
