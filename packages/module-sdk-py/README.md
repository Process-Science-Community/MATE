# mate-sdk

Python SDK for writing Mate modules. **It is not published on PyPI yet**: install it from a wheel or from a checkout of the repository. Python 3.12 is required.

```
pip install "./packages/module-sdk-py[test]"        # from a checkout of the repository
pip install "mate_sdk-0.3.0-py3-none-any.whl[test]" # from a wheel (uv build --package mate-sdk)

mate-module new my_module                            # scaffold modules/my_module
mate-module validate modules/my_module               # manifest, HOW_TO_USE.md, layout.json
mate-module test modules/my_module                   # its tests, with fakes for the platform
mate-module run modules/my_module /summary --log events.csv --case id --activity step --timestamp at
```

The `[test]` extra adds pytest, pandas, pyarrow, DuckDB and lxml, which `test` and `run` need. The base install stays light. `run` calls one route on a CSV or XES log in your process, with the platform's import normalisation, and prints JSON. It has no sandbox, filters or other modules, so it does not prove that the module works hosted. A module folder from someone else runs with your rights, and a log you may not pass on must not go through a module you have not read. Run `mate-module run <folder>` alone to list a module's routes.

How to write a module: [`modules/README.md`](../../modules/README.md). What a reviewer checks and what the SDK promises to keep: [`docs/MODULE_REVIEW.md`](../../docs/MODULE_REVIEW.md), including the [deprecation rule](../../docs/MODULE_REVIEW.md#deprecation-rule).

What the package contains:

- `Module`, `SubModule`, `ModuleContext` with its Protocols, `Cancelled`, and the `@route` / `@on_event` / `@job` decorators.
- `mate-module` (`mate.sdk.cli`): `new`, `validate`, `list`, `scan`, `widget`, `test <folder>` and `run <folder>`.
- `mate.sdk.testing`: `build_test_context`, `sample_log` and `load_module` for module tests without the platform.
- `mate.sdk.layout`: `ModuleLayout` / `LayoutItem`, the schema of a module's declarative `layout.json` page.
- `mate.sdk.guide`: the checker for `HOW_TO_USE.md`.
- `mate.sdk.scan`, `mate.sdk.versioning` and `mate.sdk.upload`: the security scan, the version rules and the `sdk:` range check, and what an uploaded module may use.

`mate.sdk.ingest`, `mate.sdk.run` and `mate.sdk.upload` are internal and not covered by the deprecation rule.

The version is `__version__` in `src/mate/sdk/__init__.py`, the only place it is written.
