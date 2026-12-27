# Contributing

- **A module** (a method, a view, an algorithm): start with
  [`docs/MODULE_REVIEW.md`](docs/MODULE_REVIEW.md) (what it must meet, who checks it) and
  [`modules/README.md`](modules/README.md) (how to build it). Propose it as a *Module submission*
  issue before you write a lot of code.
- **The platform**: open an issue first for anything larger than a fix.
- **A security problem**: [`SECURITY.md`](SECURITY.md), never a public issue.

```bash
make install          # needs uv, pnpm and Node; a JDK only for JVM modules
make lite             # run it without Docker, demo login: docs/DEV_LITE.md
make check-changed    # the checks CI will run on your change
```

`make check-changed` has to pass before a pull request, and you should have run the change itself.
Rules for tests and shared code are in [`CLAUDE.md`](CLAUDE.md); they hold for people as well.

Only contribute code and data you may publish under the [MIT license](LICENSE). Never commit a real
event log, a password or a key. If you copy code from a paper's repository, keep its license file
and name the source.
