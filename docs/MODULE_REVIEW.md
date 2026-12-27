# How a module gets into Mate

What a module must meet, who checks it and how versions work. How to build one is in
[`modules/README.md`](../modules/README.md).

Everything lives in this repository: the code in `modules/<id>/`, the overview in
[`modules/CATALOG.md`](../modules/CATALOG.md), proposals as GitHub issues, reviews as pull
requests. There is no second module repository.

## Two ways to run a module

| | Reviewed module | Uploaded module |
| --- | --- | --- |
| How | Pull request into `modules/` | *Modules → Install a module* |
| Runs | Inside the platform, with its rights | In the sandbox: no network, no secrets, no database |
| Checked by | CI and a maintainer | Automatic scan. An administrator before others get it |
| Available to | Everyone, after the next deploy | The uploader. After approval every account can add it |
| Can use | Everything | Python, case-centric logs, `layout.json` pages ([limits](../modules/README.md#11-distribution)) |
| Good for | Finished modules | Trying something out, sharing a prototype |

Upload is available where the operator set up the sandbox.

Plugins an administrator adds inside `ocelescope_bridge` or `prom_bridge` are a third case.
They do not go through this process or the sandbox: the administrator who installs one vouches
for it. An Ocelescope plugin becomes a module of its own, available to everyone.

For an upload, the same blocking findings stop the installation, and a dependency that is
reported as malware does too. The uploader asks for the review on the module's page. An
administrator reads the code and the report under *Admin → Modules* and applies the
requirements below as far as they fit a prototype.

### Available is not recommended

Approving an upload says it is safe to run. It then appears for every account under
*Modules → Add modules*, and nobody gets it without adding it. The switch *Recommended* in
*Admin → Modules* is a second decision: every account gets the module, new ones too.

The approval counts for that version only. When the uploader installs a new one, it is checked
like the first and then **waits**: the approved version keeps running for everyone who has the
module. The administrator sees which files are new or changed. Approving swaps the version for
everyone and keeps the recommendation; if it does not start, the old one is put back. Rejecting
leaves the approved version. Withdrawing an approval takes the module away from everyone but the
uploader, and is the way to stop a module at once.

### Feedback

Everyone who has a module can write feedback on its page. The uploader reads the text, the module
version, whether a filter was active and the day. Administrators also see the account and delete
abuse. Feedback goes after 365 days, and with the module. For a module from this repository only
administrators receive it, because no account is linked to its author.

Before the first partner uses this, the operator has to settle the legal basis and name the
feedback in the privacy policy.

## From idea to release

1. **Propose.** Open a *Module submission* issue. A maintainer answers whether it fits and
   what to watch out for. Do this before you write a lot of code.
2. **Build.** `make new ID=my_module`, then `make lite MODULES=my_module`.
3. **Check.** `make check-changed` runs what CI runs.
4. **Pull request.** Link the issue. CI runs, a maintainer reviews.
5. **Merge.** The module is part of `main`. It reaches users with the next deploy, which a
   maintainer starts by hand. The deploy rebuilds what changed, so CI builds no images.

## Requirements

### Checked automatically

CI rejects a pull request that misses one of these. `make check-changed` shows the same
result locally.

| Requirement | Check |
| --- | --- |
| Valid `manifest.yaml`, `layout.json` and `HOW_TO_USE.md`. The panel and widget files exist | `mate-module validate` |
| New version and changelog entry for every change that ships | `scripts/ci/module_checks.py` |
| No blocking finding in the security scan | `mate-module scan` |
| The module's tests pass | `make test ID=<id>` |
| The panel and the widgets build | `make ci-web` |
| Catalogue is current | `make catalog` |

The build does not check types: a wrong prop or a wrong type in a panel passes CI, so the
reviewer looks for it.

**Blocking findings:** compiled binaries, symbolic links, code that is decoded and then
executed, credentials in a file, imports of `mate.api`, Python that does not parse, a
manifest that cannot be read, a dependency that is an installer option (starts with `-`).

**Findings for the reviewer:** network access, starting processes, reading the environment,
`eval`, pickles, Java archives, dependencies without a version limit or from outside PyPI,
raw HTML in a panel. These are allowed. The author explains each one in the pull request.

The scan helps the reader. It does not prove that code is safe, which is why a person
reads every pull request.

### Checked by a maintainer

- **Purpose.** It answers a question no existing module answers, or improves that module.
- **Method.** The result matches the cited source, shown by a test with a known result.
- **Safety.** The reviewer read all code and understands each scan finding. Data stays on
  the platform unless the guide says otherwise.
- **License.** The code and its dependencies may be distributed with this repository.
- **Dependencies.** Few, maintained, and pinned tightly enough to install the same next month.
- **Load.** A large log does not exhaust memory. Long work is a `@job` that can be cancelled.
- **Interface.** Clear labels, shared components, a guide a newcomer can follow.
- **Upkeep.** Someone is named who answers questions about it.

One maintainer approval is enough. A module that needs network access, credentials or a
container of its own needs two.

## Versions

`version` in `manifest.yaml` is `MAJOR.MINOR.PATCH`. What counts is what dashboards, saved
settings, other modules and MCP clients rely on:

| Change | Raise | From 1.4.2 |
| --- | --- | --- |
| An output, widget, setting, route or topic is removed or changes type. The module `id` changes. The module, an output or a widget accepts fewer logs (a new required column, a higher `min_events` or `min_cases`, a log model less) | major | 2.0.0 |
| One of those is added | minor | 1.5.0 |
| Anything else that ships: a fix, a faster query, a new look | patch | 1.4.3 |
| Only tests, `.md` files or dotfiles | nothing | 1.4.2 |

Before 1.0.0 the module is still finding its shape: a breaking change raises the minor
number, everything else the patch number.

CI compares the manifest and the routes with the target branch and names the lowest version
it accepts. It cannot see everything: a changed calculation with the same outputs is a
patch to CI. If old and new results should not be compared, raise the major number yourself.
If the SDK no longer accepts the manifest on the target branch, CI cannot compare the two and
asks for a breaking change's number.

A version never changes after the merge. To correct 1.4.3, release 1.4.4. To go back, revert
the commit and release the old code under a new number. Every version stays in the git
history, `git log -- modules/<id>/CHANGELOG.md` finds it.

Results are stored with the version that computed them. After an update Mate marks them as
outdated and computes them again when someone opens the module. The last line of a module page
and the ⓘ of a dashboard card show that version, the time and the state of the log.

## Deprecation rule

The SDK (`mate-sdk`, `mate.sdk.__version__`) has its own version. A module's `sdk:` range in
`manifest.yaml` names the SDK versions it was written for. The platform skips a module whose
range does not contain the installed SDK, and says so in its load errors; `mate-module
validate` reports the same.

Module authors rely on four things: a name in `mate.sdk.__all__`, a documented name in
`mate.sdk.testing`, an attribute of `ModuleContext`, and a key of `manifest.yaml`. Each of them
follows this rule:

1. It is announced as deprecated in a minor release: the SDK README and the docs name it and
   its replacement.
2. It is removed no earlier than two minor releases **and** six months after that announcement.
   Both must have passed.
3. From 1.0 on, a removal happens only in a major release.

Everything else is internal and can change in any release: modules such as `mate.sdk.ingest`,
`mate.sdk.run` and `mate.sdk.upload`, and anything whose name starts with an underscore.

CI enforces what it can. `apps/api/tests/test_sdk_surface.py` holds the recorded list of public
names and fails when one disappears; adding a name means adding it there. Nothing is deprecated
today, so there is no warning machinery yet: build it with the first deprecation.

## Problems after the merge

Fix or revert the module by pull request. Until that is deployed, an administrator can take
the module away from single users and keep it from new ones under *Admin → Modules*, and
withdraw the approval of an uploaded module there. A module from this repository cannot be
switched off for everyone at once.

Tell a maintainer about a security problem directly, not in a public issue.
