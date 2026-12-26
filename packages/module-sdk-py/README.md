# mate-sdk

Public Python SDK for Mate module authors. Re-exports `Module`, `SubModule`, `ModuleContext` with its Protocols, `Cancelled`, and the `@route` / `@on_event` / `@job` decorators.

Also ships:

- `mate-module` (`mate.sdk.cli`): `new <id> [--panel]` scaffolds a module, `validate [paths]` checks manifest, `HOW_TO_USE.md` and `layout.json`, `list [--markdown]` lists modules, `scan [paths]` runs the static security scan, `widget <id> <name>` adds a TSX widget, `test <id>` runs a module's tests.
- `mate.sdk.testing`: `build_test_context`, `sample_log` and `load_module` for module tests without the platform.
- `mate.sdk.layout`: `ModuleLayout` / `LayoutItem`, the schema of a module's declarative `layout.json` page.
- `mate.sdk.guide`: the checker for `HOW_TO_USE.md`.
- `mate.sdk.scan` and `mate.sdk.versioning`: the security scan and the version rules from [`docs/MODULE_REVIEW.md`](../../docs/MODULE_REVIEW.md).
