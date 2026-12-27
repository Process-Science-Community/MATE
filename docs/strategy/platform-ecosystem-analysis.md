# MATE as an ecosystem: what four papers imply

**Status:** analysis, 2026-12-27. Nothing in §5 is built. The owner asked for an analysis first.
**Goal under test:** a researcher downloads MATE, develops a module with little effort and gets
it onto the shared platform, where business partners use it.
**Related:** [`hub-roadmap.md`](./hub-roadmap.md) (what is planned and built),
[`../MODULE_REVIEW.md`](../MODULE_REVIEW.md) (how a module gets in today).

How to read this: "the paper says" is in the source. "For MATE" is our conclusion. Statements
about MATE were checked against commit `e4df0b2` by reading the code. The researcher's path was
also walked in a fresh clone (§3).

## 1. Result

1. **MATE protects the platform better than it helps the people on it.** Sandbox, scan, review
   and version rules exist. What is missing is what makes outsiders take part: a first result
   without cloning the monorepo, a contact, feedback, visible use, credit.
2. **The two ends of the chain do not meet.** A partner cannot tell which version and settings
   produced a number, and cannot tell the author that it is wrong. The author does not learn
   that anyone used the module; only administrators see usage.
3. **"Hugging Face for process science" describes half of the goal.** It fits researchers who
   exchange logs and methods. It does not fit partners, who come with a question and not with
   the name of an algorithm.
4. **The strongest offer to both sides is evaluation in the field.** Researchers need it for
   their papers and partners get methods they cannot buy. No feature supports it today.

Order of work: a small set first (A1 to A3, B1, B2, C1 in §5), then one pilot with one partner (§7).
Everything else waits for what the pilot shows.

## 2. What the papers say, and how far they carry

| Paper | Core | Strength of evidence |
| --- | --- | --- |
| Tiwana, Konsynski, Bush 2010, *Platform Evolution*, [doi:10.1287/isre.1100.0323](https://doi.org/10.1287/isre.1100.0323) | Architecture, governance and environment evolve together. They must fit each other. | Research commentary. A framework and open questions, no data. |
| Ghazawneh, Henfridsson 2013, *Boundary resources*, [doi:10.1111/j.1365-2575.2012.00406.x](https://doi.org/10.1111/j.1365-2575.2012.00406.x) | An owner steers through tools and rules (SDK, API, review). Each either opens the platform (*resourcing*) or controls it (*securing*). Attending to only one is "a dead end". | One case, Apple's iPhone 2007–2010, from public sources, chosen as an extreme case. |
| Grisold et al. 2023, *IS research as a platform*, [doi:10.1177/02683962221130429](https://doi.org/10.1177/02683962221130429) | A field should share data and methods as a platform: a core of data and method layers, with modules for data, computations, analyses and patterns around it. | Opinion paper. It proposes recognised publication types for data and methods as the incentive and leaves the start-up problem open. |
| Brennig 2025, *Knowledge-Aware Process Mining*, dissertation, Paderborn | Logs lack the knowledge in people's heads. Capture it as text, link it to the case, keep the contributor. Organisations need maturity first. | Best grounded in practice of the four: 27 interviews, 72 workshops and 3 companies behind the design principles, in a paper still under review. "Maturity first" is the author's position, not a test result. The language-model parts are prototypes. Our copy holds only the summary, not the seven papers. |

**What does not transfer**

- Apple offered developers reach: a store in front of every iPhone user. MATE has no comparable
  reach yet. A researcher's currency is citations, data and evidence that a method works.
- Apple blocked tools that also served other platforms (*sovereignty securing*). MATE should not
  copy that. It has no installed base to protect, and a module that also runs in a notebook
  costs its author less. The price, which Tiwana et al. name: authors can also leave easily. So
  MATE has to be the place where a module finds users, review and citations.
- None of the four shows that a given feature will help. Tiwana et al. look only at the
  developer side, so the partner side (§3.2) is outside their scope.

**What transfers well**

- When the official tools fall short, developers build their own (*self-resourcing*), and Apple's
  SDK was the reaction. Watch what researchers build around the MATE SDK.
- Developers criticised Apple's review as irrational. Give a reason for every review decision.
- Tiwana et al. argue that a modular architecture can replace control over *how* something is
  built, together with control over *results*. The sandbox provides the first half. Review of
  sandboxed modules could therefore move from reading all code to checking results.

## 3. Where MATE stands

### 3.1 The researcher

Walked on 2026-12-27 on a Mac with warm package caches, so a first download takes longer.

| Step | Finding |
| --- | --- |
| Clone and `make install` | 20 s, 1.3 GB on disk. Needs Git, make, uv, Node.js and pnpm |
| `make new`, `make test`, `make lite` | Worked at the first attempt. A 15-line route on a pandas DataFrame returned a result, and a save reloaded it |
| Call the route by hand | Fails with "Missing or invalid bearer token". The demo token is only in the source code. A wrong parameter name gives a bare 500 |
| Work without the clone | The SDK installs alone from its folder, but is not published. `mate-module test` then lacks pytest, pandas, DuckDB and pyarrow, which it does not declare |
| Upload | Scan and private use worked in lite mode. Lite runs uploads without the sandbox, so success there does not prove that a module works when hosted |
| Get it to others | By pull request and a deploy started by hand, or by upload and approval. No notification in either direction inside MATE |

The local loop is good. The two ends are weak: getting in without the monorepo, and getting out
to other people.

### 3.2 The business partner

| Question a partner asks | Today |
| --- | --- |
| Which module answers my question? | `/modules` groups by technical category, without search. A log's module picker and the dashboard's card palette can be searched by name and description. MATE AI can route a typed question to a module, if the user has set up an AI provider |
| Can I trust it? | Sources and licence are in a popover. Nothing says how it was validated or how mature it is |
| Where does this number come from? | `log_module_runs` stores log revision and module version for precomputed results, but the API does not return them. A few modules store their own parameters. There is no common record a user can see or copy |
| Can I reproduce last month's figure? | Not in general. A module's stored results are overwritten. Only a published dataset freezes the results of its precomputing modules |
| Is my data safe with this module? | `isConfidentialSafe` is the author's own statement. 16 of 21 bundled modules claim to be safe, 3 say they are not, 2 say nothing |
| Something looks wrong. Whom do I tell? | Not the author. Manifests have no contact and the app has no report link. The manual names the public GitHub tracker, which needs an account there |
| May I use my employees' data? | MATE says nothing about it for logs a user uploads, although `agentsimulator` learns the behaviour of each resource. A checklist exists only for published datasets ([`dataset-hub-plan.md`](./dataset-hub-plan.md)) |

### 3.3 The framework applied

| Dimension (Tiwana et al.) | MATE | Assessment |
| --- | --- | --- |
| Decomposition: what is core, what is a module | Modules use one SDK. Core owns import, storage, jobs, sharing | Good. Do not move methods into the core |
| Modularity | Reviewed modules may share the API process. Uploads are isolated | Good for uploads |
| Design rules: stable, but not a straitjacket | Module versions are checked by CI. Since 2026-12-27 a module states the SDK versions it needs, and there is a deprecation rule | Gap closed before the first outside module |
| Decision rights | Two code owners for all pull requests, one approval is enough. Any administrator can approve an upload. A maintainer starts each deploy by hand | **Bottleneck** by design |
| Control | Input control (scan, approval) is strong. Output control, criteria by which a module's results are judged, is missing | **Gap** |
| Ownership | One university group, MIT licence | Fine now. Partners will ask who runs it in five years |
| Environment | pm4py, ProM and Ocelescope are other homes for the same authors | Bridges exist. Keep the cost of supporting both low |

## 4. Critical questions about the concept

**Does one approval mean two things?** Yes, and it should not. Approving an upload also puts the
module into every account (until 2026-12-27, `modules/reviews.py:decide`). "Safe to run" and "recommended to
everyone" are different judgements. As long as they are one, an admin has to refuse an
interesting prototype or clean up account by account afterwards. Tiwana et al. call the search for
the "just-right" level the *Goldilocks governance problem*.

**Who is the customer?** With partners, researchers and students on one instance, defaults
conflict. Students need every method. Partners need few, explained ones. This argues for a
curated entry for partners, not for a second product.

**Why would a researcher come?** Ease of use is necessary, not sufficient. pm4py is also easy.
Only MATE could offer users outside the author's group, evidence of use for a paper or grant
report, and a citable, versioned module. Grisold et al. make the same point: methods need to count
as publications.

**Why would a partner come?** Not for the number of modules. Commercial tools win on connectors
and support. MATE's advantage is methods that do not exist elsewhere, explained by the people
who invented them. That is a working relationship with software support, not self-service.

**Who answers at 9 a.m. on Monday?** Research code loses its author when the PhD ends. Partners
need to see whether a module is maintained. A retirement rule is part of the offer.

**Can confidential data live on the hosted instance?** That is a contract question before it is
a technical one. The maturity model in Brennig's dissertation lists, as advice for companies, a
short-term data usage agreement, a long-term one, and early involvement of the works council.
Expect partners to ask about all three. Data protection law applies too. MATE can
support this and cannot replace it; it needs qualified legal advice before the first partner
log. Tracking is a related risk: production forces it for all but one role
([hub-roadmap §7.1](./hub-roadmap.md#71-usage-tracking-and-privacy-process-thinking-course-3060-students)).

**Is there demand?** Unknown. No document in this repository records a partner's request. The
dissertation's review of 28 information systems papers found that most say little about real
requirements and usefulness. That describes MATE as well: 21 modules, no recorded field evaluation.

## 5. What to build

> **Built on 2026-12-27:** A1–A5, B1 first part (for every stored result, with its filter), B2 and
> C1. The SDK can be published and is not. Four roles argued about the five changes first; what
> that changed and what was turned down is in §9. Everything else in this section is open.

Sizes: S up to a day, M a few days, L more than a week. Rough guesses, not commitments.
**Before the pilot:** A1, A2, A3, B1 (first part), B2, C1. A4 and A5 are cheap and can go along.
**Only if the pilot shows the need:** everything else.

### A. First result without the monorepo

| # | Change | Why | Size |
| --- | --- | --- | --- |
| A1 | `mate-module run <folder> <log> <route>`: run a module on a file, print the result, no server. Build on `load_module` and `build_test_context` in `mate.sdk.testing` | Shortest path from idea to result, also from a notebook | S–M |
| A2 | Make the SDK ready to publish: a `[test]` extra, `mate-module test` on any folder, install steps (Python 3.12), the authoring guide reachable without the repository. **Publishing stays the owner's decision** | Today the SDK needs a repository checkout | M |
| A3 | Manifest field for the supported SDK range, checked at load with a clear message, plus a written deprecation rule | Has to be in the first published SDK, so before any release of A2 | M |
| A4 | Lite prints a ready `curl` line. A missing `log_id` gives 422. `validate` warns about leftover `TODO`s | The three stumbles from §3.1 | S |
| A5 | `mate-module validate` lists the sandbox limits a module breaks, and `DEV_LITE.md` names them. Running lite in the real sandbox would need Docker, which lite exists to avoid | "Works for me" should mean "works when hosted" | S–M |

### B. Trust in a result

| # | Change | Why | Size |
| --- | --- | --- | --- |
| B1 | **Origin of a result**, shown on module pages and dashboard cards, copyable as a citation. *First part:* module version, log revision and time for precomputed results, which are already stored. *Second part:* settings and filter for every result | Condition for using a number in a decision or a paper. C1 needs the first part | M, then L |
| B2 | Split approval: *available* (sandboxed, users add it themselves) and *recommended* (default for everyone) | Prototypes reach volunteers without being forced on all | M |
| B3 | Manifest: `answers` (questions in plain language) and a contact. Shown and searchable on `/modules` | Partners search by question. Today's `keywords` only serve MATE AI | M |
| B4 | Evidence set by the reviewer, not the author: *prototype*, *method checked against its source*, *used in the field*, with a link | A self-declared level is worth nothing | S–M |
| B5 | `isConfidentialSafe` confirmed in review and shown on the module | Today it is an unchecked claim | S |

### C. The way back to the author

| # | Change | Why | Size |
| --- | --- | --- | --- |
| C1 | "Give feedback" on a module page. Sends the text and the origin from B1. The user sees what is sent. No log data, no error text | Missing link of the whole chain. Replaces the "report button" in roadmap stage 2 | M |
| C2 | Author page: users, runs, failure rate, feedback. Totals only, hidden below a minimum number of users. Administrators already see installs, runs and duration; those numbers count jobs, not plain page calls | Owner decision 2026-12-27. With three partners a total identifies a partner, hence the minimum | M |
| C3 | Notification when a review is requested or decided | Today both sides have to keep looking | S–M |

C2 needs a link between a module and an account. Uploads have an uploader. Reviewed modules have
none, so B3's contact is not enough: an admin has to assign the account.

### D. Knowledge from the people in the process

The dissertation's principles need one thing the platform lacks: a place for what people know. Today
there is one free-text description per log. Modules cannot fill the gap, because they only read logs
and their cache is emptied when data changes.

| # | Change | Why | Size |
| --- | --- | --- | --- |
| D1 | Notes on a log, a case or an event: text, author, time. Readable by modules through the SDK. Kept beside the log, so that the original stays intact; the dissertation instead adds categorised attributes to the log | Capture, link to the case, keep the contributor | M–L |
| D2 | Let a column be marked as the outcome of a case | The earlier principle "process-external goals" (paper P3) | S |

Leave the rest to modules: finding similar cases, predictions from text, a model that asks for
missing knowledge. The dissertation did not study the effect of wrong model answers in depth and
leaves open whether people will contribute at all. **Build D1 only if the pilot asks for it.**

### E. Partners with their own installation (after the hosted path works)

| # | Change | Why | Size |
| --- | --- | --- | --- |
| E1 | Export an approved module as a file with checksum and review record, import it elsewhere through the existing upload | Reuses scan and sandbox. Content hash and review record already exist | M |
| E2 | Feedback as a file the partner reads before sending | Works without a connection between installations | S |

### Governance, to write rather than build

- **Roles:** who approves, who can overrule, how a third reviewer joins.
- **Life of a module:** when it counts as unmaintained, who may take over, how it is retired.
- **Security contact.** `MODULE_REVIEW.md` says "tell a maintainer directly" and names no address.
- **`CITATION.cff`** for MATE, and a DOI per module release, for example through Zenodo.

## 6. Not to build

- **Star ratings and rankings.** With few users they are noise, and they can be gamed.
- **A payment or marketplace system.** No demand shown.
- **A button "anonymise log".** Event logs can often be traced back to people through their
  sequence and times. Replacing names is pseudonymisation and must be called that.
- **Automatic reports from partner installations.** It would cost the trust it is meant to build.
- **A knowledge assistant in the core.** It can be a module.
- **More bundled methods.** 21 modules without a recorded partner is not a shortage of modules.

## 7. The pilot that decides the rest

After the first set from §5: **one researcher from outside the team and one partner, one question,
about six weeks.** This follows the dissertation's four guidelines: start from a real use case,
report design decisions, evaluate with field data, discuss and quantify the value.

**Before the partner's log arrives on the hosted instance:**

- a data agreement, checked by someone qualified;
- the open privacy items of [hub-roadmap §7.1](./hub-roadmap.md#71-usage-tracking-and-privacy-process-thinking-course-3060-students):
  a tracking notice, a correct privacy text, a policy page, a retention period. Partner accounts
  exempt from tracking;
- a module that fits the sandbox limits ([`modules/README.md` §11](../../modules/README.md#11-distribution)):
  Python, case-centric log, no own panel. Otherwise it goes in by pull request.

| Measure | Shows |
| --- | --- |
| Time from download to the first result on the researcher's own log | Whether A works |
| Days from submission to first use by someone else | Whether review is a bottleneck |
| Modules used by someone outside the author's group | Whether this is an ecosystem or a toolbox |
| Did the partner change a decision, and could they explain the number? What was it worth, in hours or money? | Whether B works, and the value |
| Feedback received, and answered | Whether C works |

With one partner, C2's minimum hides every number. The maintainers read them in the admin view.

If the partner gets no answer worth having, more platform features will not fix it.

## 8. Changes to the existing roadmap

- **Pitch:** keep Hugging Face for researchers. For partners: "research methods, tested on your
  question, with the people who developed them".
- **Stage 1** is missing SDK compatibility (A3) and use without the monorepo (A1, A2).
- **Stage 3**, research index, collections and federation, moves behind the pilot. Those serve a
  community that has to exist first.
- **Module card:** the plan asks for authors with ORCID. Add a contact and the questions a module
  answers. Author credit was removed from the manifest on purpose; a contact is a different thing.

## 9. Decisions

| Date | Decision (owner) |
| --- | --- |
| 2026-12-27 | Partners use both the hosted platform and their own installations. Hosted comes first |
| 2026-12-27 | Authors see totals and feedback that users send on purpose. Never names, logs or error texts |
| 2026-12-27 | SDK and platform are prepared for public download. Nothing is published without a further go |
| 2026-12-27 | This round is analysis only |

### The debate about the first five changes (2026-12-27)

Four reviewers (researcher, partner, operator, sceptic) each took a position on A1–A3, B1, B2 and
C1, answered each other, and a fifth decided. The reviewers were AI agents reading the code, not
real partners or researchers: this replaces neither the pilot nor a conversation with one.

| Adopted because of the debate | Raised by |
| --- | --- |
| New versions of an approved module wait beside the running one. Without it "users add it themselves" would take the module away from them at every fix | All four |
| Origin is written down when a result is stored, not worked out when it is shown. This also fixed a bug: on-demand modules kept serving results of their old version | Partner, sceptic |
| The author does not see the data revision or exact time of feedback, because repeated values link one person's messages | Partner |
| Correct texts on Performance, whose card claimed that running cases are left out | Partner, sceptic |
| 422 with a reason instead of a bare 500 when `log_id` is missing; `validate` names leftover TODOs and sandbox limits | Researcher |
| A true privacy text; a notice on modules that evaluate individual resources; search on `/modules` | Partner, operator |

| Turned down for now | Why |
| --- | --- |
| Authors reply to feedback | A second free-text channel nobody moderates. Look again after the pilot |
| Accounts for authors of bundled modules | None exist yet. Build with C2 |
| Module settings in the origin | Not stored with the result, and they can contain keys. The copied text says so |
| Plain-language questions per module (B3) | Needs good texts for 21 modules. Search is the first step |
| Merging or removing modules and the dataset hub | Nobody has usage data to decide on |

**Still disputed:** administrators see who sent feedback (needed against abuse, but personal data
with no agreed purpose yet), and 365 days of storage is a guess.

**Open:** which partner and which question for the pilot; the minimum number of users for C2; who
may review modules besides today's code owners; what partners sign before they upload a log; the
legal basis for feedback; a security contact and names for `CITATION.cff`.
