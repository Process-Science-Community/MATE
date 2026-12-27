"""``mate-module run``: call one route of a module on a log file, without the platform.

    mate-module run my_module                          # list the routes with their parameters
    mate-module run my_module /summary top=5           # on the bundled sample log
    mate-module run my_module /summary --log events.csv --case id --activity step
    mate-module run my_module POST:/recount --log events.xes.gz

The result is JSON on stdout, everything else goes to stderr. It runs the module in this
process, with the fakes of ``mate.sdk.testing`` and the same event-log normalisation as the
platform's importer. There is no sandbox, no filter and no other module, so a run here does
not prove that the module works hosted. A module folder from someone else runs with your
rights, and a log you are not allowed to pass on must not be run through a module you have
not read.
"""

from __future__ import annotations

import asyncio
import importlib.util
import inspect
import json
import re
import shutil
import sys
import traceback
import typing
import zlib
from collections.abc import Sequence
from dataclasses import dataclass
from importlib import metadata
from pathlib import Path
from typing import Any

from pydantic import PydanticUserError, TypeAdapter, ValidationError
from pydantic.fields import FieldInfo
from pydantic_core import to_jsonable_python

from mate.sdk.decorators import get_job_spec, get_route_spec
from mate.sdk.errors import ModuleError, ModuleManifestError
from mate.sdk.manifest import Manifest
from mate.sdk.module import Module

_METHODS = ("GET", "POST", "PUT", "PATCH", "DELETE")
_MAX_CACHE_BYTES = 32 * 1024**2  # what the upload sandbox accepts per cached value
_SAMPLE_NOTE = "using the bundled sample log (10 cases); pass --log FILE to use your own"
_ROLE_FLAGS = (("case_id", "--case"), ("activity", "--activity"), ("timestamp", "--timestamp"))


class UserError(Exception):
    """A mistake in how ``run`` was called: one line, no traceback."""


@dataclass(frozen=True)
class Route:
    method: str
    path: str
    handler: str  # attribute name on the module
    job: bool
    params: list[inspect.Parameter]  # everything after `ctx`, annotations resolved
    takes_any: bool = False  # the handler has `**kwargs`: any other key is passed as text

    @property
    def label(self) -> str:
        return f"{self.method} {self.path}"


def _say(text: str) -> None:
    print(text, file=sys.stderr)


def _type_name(annotation: Any) -> str:
    if annotation is inspect.Parameter.empty:
        return "any"
    if isinstance(annotation, type):
        return annotation.__name__
    return str(annotation).replace("typing.", "")


def _handler_params(bound: Any) -> list[inspect.Parameter]:
    params = list(inspect.signature(bound).parameters.values())[1:]
    try:  # `from __future__ import annotations` makes every annotation a string
        hints = typing.get_type_hints(bound.__func__, include_extras=True)
    except Exception:  # an unresolvable annotation is reported when its value is read
        hints = {}
    return [p.replace(annotation=hints.get(p.name, p.annotation)) for p in params]


def routes_of(module: Module) -> list[Route]:
    found: list[Route] = []
    for name in sorted(dir(type(module))):
        fn = getattr(type(module), name, None)
        spec = get_route_spec(fn)
        if spec is not None:
            every = _handler_params(getattr(module, name))
            params = [p for p in every if p.kind not in (p.VAR_POSITIONAL, p.VAR_KEYWORD)]
            takes_any = any(p.kind is p.VAR_KEYWORD for p in every)
            job = get_job_spec(fn) is not None
            found.append(Route(spec.method, spec.path, name, job, params, takes_any))
    return found


def _listing(routes: Sequence[Route]) -> str:
    lines: list[str] = []
    for r in sorted(routes, key=lambda r: (r.path, r.method)):
        lines.append(f"{r.method:<6} {r.path}{'  [job]' if r.job else ''}")
        for p in r.params:
            d = p.default
            if isinstance(d, FieldInfo):
                d = inspect.Parameter.empty if d.is_required() else d.get_default()
            default = "required" if d is p.empty else f"default {d!r}"
            lines.append(f"         {p.name}: {_type_name(p.annotation)}  ({default})")
        if r.takes_any:
            lines.append("         any other key=value, passed as text")
    return "\n".join(lines) or "this module has no routes"


def select_route(routes: Sequence[Route], arg: str) -> Route:
    """``/path``, ``path`` or ``METHOD:/path``. If several methods share a path, GET wins."""
    method, sep, rest = arg.partition(":")
    if not sep or "/" in method:  # no method prefix
        method, rest = "", arg
    elif method.upper() not in _METHODS:
        raise UserError(f"unknown method {method!r}; use one of {', '.join(_METHODS)}.")
    path = "/" + rest.strip("/")
    hits = [r for r in routes if "/" + r.path.strip("/") == path]
    if method:
        hits = [r for r in hits if r.method == method.upper()]
    if not hits:
        raise UserError(f"no route {arg!r}. Routes:\n{_listing(routes)}")
    if len(hits) > 1:
        gets = [r for r in hits if r.method == "GET"]
        if not gets:
            options = ", ".join(f"{r.method}:{r.path}" for r in hits)
            raise UserError(f"{path} exists for several methods; pick one: {options}.")
        hits = gets
    return hits[0]


def _convert(param: inspect.Parameter, raw: str) -> Any:
    annotation = param.annotation
    if annotation is inspect.Parameter.empty:
        try:
            return json.loads(raw)
        except ValueError:
            return raw
    if isinstance(param.default, FieldInfo):  # `= Query(None, ge=0)`: keep its constraints
        annotation = typing.Annotated[annotation, param.default]
    try:
        adapter = TypeAdapter(annotation)
    except PydanticUserError as exc:
        raise UserError(
            f"parameter {param.name!r} has type {_type_name(annotation)}, which cannot be "
            f"read from the command line ({exc.code})."
        ) from exc
    try:
        return adapter.validate_python(raw)
    except ValidationError as first:
        try:  # a model, list or dict is written as JSON
            return adapter.validate_json(raw)
        except ValidationError:
            msg = first.errors()[0]["msg"]
            raise UserError(
                f"parameter {param.name!r} ({_type_name(annotation)}): {msg}. Got {raw!r}."
            ) from None


def bind_params(route: Route, tokens: Sequence[str]) -> dict[str, Any]:
    """``key=value`` tokens -> handler kwargs, checked against the handler's signature."""
    given: dict[str, str] = {}
    for token in tokens:
        key, sep, value = token.partition("=")
        if not sep or not key:
            raise UserError(f"parameter {token!r} must be written key=value.")
        if key in given:
            raise UserError(f"parameter {key!r} is given twice.")
        given[key] = value
    names = [p.name for p in route.params]
    unknown = [k for k in given if k not in names]
    if unknown and not route.takes_any:
        valid = ", ".join(names) or "none, this route takes no parameters"
        raise UserError(f"unknown parameter {', '.join(map(repr, unknown))}. Valid: {valid}.")
    for placeholder in re.findall(r"{(\w+)(?::\w+)?}", route.path):
        if placeholder not in given:
            raise UserError(f"route {route.path} needs {placeholder}=<value>.")
    kwargs: dict[str, Any] = {k: given[k] for k in unknown}
    for p in route.params:
        if "UploadFile" in repr(p.annotation) and (p.name in given or p.default is p.empty):
            raise UserError(f"parameter {p.name!r} is a file upload, which run cannot provide.")
        if p.name in given:
            kwargs[p.name] = _convert(p, given[p.name])
        elif isinstance(p.default, FieldInfo):  # FastAPI's `Query(...)` is not a plain default
            if p.default.is_required():
                raise UserError(f"missing required parameter {p.name!r}.")
            kwargs[p.name] = p.default.get_default(call_default_factory=True)
        elif p.default is p.empty:
            raise UserError(f"missing required parameter {p.name!r}.")
    return kwargs


def _config_defaults(manifest: Manifest) -> dict[str, Any]:
    props = (manifest.config_schema or {}).get("properties")
    return {
        k: v["default"] for k, v in (props or {}).items() if isinstance(v, dict) and "default" in v
    }


def _config_overrides(items: Sequence[str]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for item in items:
        key, sep, value = item.partition("=")
        if not sep or not key:
            raise UserError(f"--config {item!r} must be written key=value.")
        try:
            out[key] = json.loads(value)
        except ValueError:
            out[key] = value
    return out


def load_log(path: Path | None, roles: dict[str, str]) -> tuple[Any, str]:
    """The event table of *path* as the platform's importer would store it (``roles``: role ->
    column name from the command line), plus a stderr line on how it was read."""
    from mate.sdk.ingest import MissingRolesError, normalise_events

    if path is None:
        from mate.sdk.testing import sample_log

        return sample_log().frame, _SAMPLE_NOTE
    import pandas as pd

    name = path.name.lower()
    if not name.endswith((".csv", ".xes", ".xes.gz")):
        raise UserError(f"{path.name}: run reads .csv, .xes and .xes.gz files.")
    try:
        if name.endswith(".csv"):
            # shortcut: comma-separated only; the platform also sniffs the delimiter.
            frame = pd.read_csv(path, dtype=str, keep_default_na=False)
        else:
            from mate.sdk.ingest.xes import parse_xes

            frame = parse_xes(path)[0]
    except (ValueError, SyntaxError, EOFError, zlib.error) as exc:  # lxml's is a SyntaxError
        raise UserError(f"{path.name} cannot be read: {exc}") from exc
    if frame.empty:
        raise UserError(f"{path.name} contains no events.")
    columns = [str(c) for c in frame.columns]
    flags = ", ".join(flag for _, flag in _ROLE_FLAGS)
    for role, column in roles.items():
        if column not in columns:
            raise UserError(f"{role} column {column!r} is not in the file. Columns: {columns}.")
    try:
        frame, info = normalise_events(frame, roles)
    except MissingRolesError as exc:
        raise UserError(f"{exc} Columns: {columns}. Name them with {flags}.") from exc
    if name.endswith(".csv") and "cost" in frame.columns:  # like the platform's CSV parser
        frame["cost"] = pd.to_numeric(frame["cost"], errors="coerce")
    if info.needs_review:
        guessed = ", ".join(
            f"{role}={info.column_roles[role]} ({info.column_role_quality[role]})"
            for role in info.column_roles
            if info.column_role_quality[role] in ("fuzzy", "fallback")
            and role in ("case_id", "activity", "timestamp")
        )
        raise UserError(
            f"the columns were only guessed: {guessed}. Columns: {columns}. Name them with {flags}."
        )
    used = ", ".join(f"{role}={col}" for role, col in info.column_roles.items())
    note = f"read {len(frame)} events; columns used: {used}"
    if info.rows_dropped_invalid_timestamp:
        note += f"; dropped {info.rows_dropped_invalid_timestamp} rows with an unreadable timestamp"
    if info.rows_dropped_missing_case:
        note += f"; dropped {info.rows_dropped_missing_case} rows without a case"
    return frame, note


def _check_requirements(manifest: Manifest, frame: Any) -> None:
    need = manifest.requirements.event_log
    for column in need.required_columns:
        if column not in frame.columns:
            raise UserError(f"the log has no {column!r} column, which this module requires.")
    if need.min_events and len(frame) < need.min_events:
        raise UserError(f"the log has {len(frame)} events, the module needs {need.min_events}.")
    cases = int(frame["case_id"].nunique())
    if need.min_cases and cases < need.min_cases:
        raise UserError(f"the log has {cases} cases, the module needs {need.min_cases}.")


async def _call(handler: Any, ctx: Any, *args: Any, **kwargs: Any) -> Any:
    if inspect.iscoroutinefunction(handler):
        return await handler(ctx, *args, **kwargs)
    return await asyncio.to_thread(handler, ctx, *args, **kwargs)


def _precompute_handlers(module: Module) -> list[Any]:
    """Job-backed ``@on_event("log.imported")`` handlers, which the hosted page runs first."""
    from mate.sdk.decorators import get_event_sub

    found: list[Any] = []
    for name in sorted(dir(type(module))):
        fn = getattr(type(module), name, None)
        sub = get_event_sub(fn)
        if sub is not None and sub.topic == "log.imported" and get_job_spec(fn) is not None:
            found.append(getattr(module, name))
    return found


def _other_versions(manifest: Manifest) -> list[str]:
    """Declared packages this process has in another version: the module ran without its own
    environment, so the figures can differ from the hosted ones."""
    from packaging.requirements import InvalidRequirement, Requirement

    out: list[str] = []
    for spec in manifest.dependencies.python.packages:
        try:
            wanted = Requirement(spec)
            here = metadata.version(wanted.name)
        except (InvalidRequirement, metadata.PackageNotFoundError):
            continue
        if not wanted.specifier.contains(here, prereleases=True):
            out.append(
                f"ran with {wanted.name} {here}, the manifest asks for {wanted.specifier}: "
                "install that version here to get the hosted result."
            )
    return out


def _warn_cache(cache: dict[str, Any]) -> None:
    for key, value in cache.items():
        try:
            size = len(json.dumps(value))
        except (TypeError, ValueError):
            _say(
                f"warning: cache value {key!r} is not JSON ({type(value).__name__}): "
                "works as a reviewed module, fails as an upload."
            )
            continue
        if size > _MAX_CACHE_BYTES:
            _say(
                f"warning: cache value {key!r} is {size // 1024**2} MB, over the 32 MB an "
                "upload may cache: works as a reviewed module, fails as an upload."
            )


def _import_hint(exc: ModuleNotFoundError, manifest: Manifest) -> UserError:
    python = manifest.dependencies.python
    packages = " ".join(f'"{p}"' for p in [*python.packages, *python.inherit])
    return UserError(
        f"the module imports {exc.name!r}, which is not installed here. Install the packages "
        f"its manifest lists: pip install {packages or '<none listed in manifest.yaml>'}"
    )


def _preflight(path: Path | None) -> None:
    needed = ["pandas", "pyarrow", "duckdb"]
    if path is not None and path.name.lower().endswith((".xes", ".xes.gz")):
        needed.append("lxml")
    missing = [n for n in needed if importlib.util.find_spec(n) is None]
    if missing:
        raise UserError(
            f"{', '.join(missing)} not installed. Install what `run` needs: "
            'pip install "mate-sdk[test]"'
        )


async def _run(args: Any) -> int:
    from mate.sdk.testing import build_test_context, load_module, register_frame

    folder = Path(args.folder)
    manifest = Manifest.load_yaml(folder / "manifest.yaml")
    if manifest.requirements.event_log.log_model != "case_centric":
        raise UserError("run supports case-centric modules only, this one is object-centric.")
    if manifest.runtime.kind != "python":
        raise UserError(f"run supports Python modules only, this one is {manifest.runtime.kind!r}.")
    try:
        module = load_module(folder)
    except ModuleNotFoundError as exc:
        raise _import_hint(exc, manifest) from exc
    routes = routes_of(module)
    if args.route is None:
        print(_listing(routes))
        return 0

    route = select_route(routes, args.route)
    kwargs = bind_params(route, args.params)
    config = _config_defaults(manifest) | _config_overrides(args.config)
    log_path = Path(args.log) if args.log else None
    _preflight(log_path)
    roles = {
        role: value
        for (role, _), value in zip(
            _ROLE_FLAGS, (args.case, args.activity, args.timestamp), strict=True
        )
        if value
    }
    frame, note = load_log(log_path, roles)
    _check_requirements(manifest, frame)
    _say(note)

    log = register_frame(frame)
    ctx = await build_test_context(log=log, module_id=manifest.id, config=config)
    try:
        try:
            if route.method == "GET":
                for handler in _precompute_handlers(module):
                    _say(f"running {handler.__name__} first: the hosted page does the same")
                    payload = {
                        "log_id": log.id,
                        "user_id": ctx.user_id,
                        "detected_schema": {},
                        "events_count": len(frame),
                        "cases_count": int(frame["case_id"].nunique()),
                        "fixed_columns": [],
                    }
                    await _call(handler, ctx, payload)
            if manifest.requirements.modules or any(
                topic.endswith(".completed") for topic in manifest.consumes
            ):
                _say("this module waits for other modules; they are not available here")
            result = await _call(getattr(module, route.handler), ctx, **kwargs)
        except ModuleNotFoundError as exc:
            raise _import_hint(exc, manifest) from exc
        except Exception:
            _say(f"the module failed in {route.label}:")
            traceback.print_exc()
            return 1
        cache: dict[str, Any] = getattr(ctx.cache, "data", {})
        _warn_cache(cache)
        if route.job:
            _say(f"job finished; it cached: {', '.join(cache) or 'nothing'}")
        # allow_nan=False: the API cannot return NaN either.
        indent = 2 if sys.stdout.isatty() else None
        try:
            text = json.dumps(to_jsonable_python(result), allow_nan=False, indent=indent)
        except (ValueError, TypeError) as exc:
            raise UserError(f"the result is not JSON the API could return: {exc}") from exc
        print(text)
        for difference in _other_versions(manifest):
            _say(difference)
        _say("no sandbox, no filters, no other modules: this does not prove it works hosted.")
        return 0
    finally:
        shutil.rmtree(ctx.workdir, ignore_errors=True)


def run_command(args: Any) -> int:
    try:
        return asyncio.run(_run(args))
    except UserError as exc:
        _say(f"error: {exc}")
    except (ModuleManifestError, ModuleError, OSError) as exc:
        _say(f"error: {exc}")
    except ModuleNotFoundError as exc:
        _say(f"error: importing the module failed, {exc.name!r} is not installed.")
    return 1
