# Security

**Report a vulnerability privately**: open a
[GitHub security advisory](https://github.com/Process-Science-Community/MATE/security/advisories/new).
Please do not use a public issue, and do not test against an instance you do not run yourself.
If the form is not available to you, open an issue that only asks for a private contact, without
details.

Say which commit you tested, how to reproduce the problem and what it allows. Never attach a real
event log.

**Supported**: the current `main` branch. There are no maintained older releases.

**What to know about the design**

- Modules under `modules/` are reviewed and run with the platform's rights. Uploaded modules are not
  reviewed and run in a sandbox: [`docs/MODULE_REVIEW.md`](docs/MODULE_REVIEW.md).
- Every account sees only its own data unless it was shared. A way around that is a vulnerability.
- What an operator has to set up: [`docs/DEPLOY.md`](docs/DEPLOY.md).
