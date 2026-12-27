"""``mate-module``: scaffold, check and test modules from a shell.

    mate-module new my_module [--name "My module"] [--panel] [--dir modules]
    mate-module validate [PATH ...]      # default: every module under ./modules
    mate-module list [PATH ...]          # id, version, name, runtime, UI, folder
    mate-module list --markdown          # the module catalogue (modules/CATALOG.md)
    mate-module scan [PATH ...]          # static security scan (mate.sdk.scan)
    mate-module test my_module|FOLDER [--dir modules] [PYTEST_ARGS ...]
    mate-module run FOLDER [ROUTE] [key=value ...] [--log FILE] [--config key=value]
    mate-module widget my_module my-widget [--dir modules] [--title T] [--output O]

``widget`` writes ``widgets/MyWidget.tsx`` and adds its ``frontend.widgets`` entry to
``manifest.yaml`` as text (comments kept); on any failure the manifest is restored.

``validate`` checks ``manifest.yaml`` (incl. that widget entry files exist),
``HOW_TO_USE.md`` (``mate.sdk.guide``) and, when present, ``layout.json``: its schema,
that every card points at one of the module's own manifest ``outputs`` /
``frontend.widgets`` (a viz card without data is a problem), that ``controls`` keys are declared
(``params_schema`` / ``config_schema``) and that ``action`` routes exist in the source.
Exit status 0 when all pass, else 1. It also prints ``note:`` lines that do not change the
exit status: a missing ``sdk:`` range, a TODO left in ``manifest.yaml`` or ``HOW_TO_USE.md``,
and what would not work as an upload (``mate.sdk.upload``).

``run`` calls one route of a module on a log file in this process (``mate.sdk.run``).
"""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
from collections.abc import Sequence
from importlib import resources
from pathlib import Path
from typing import Any

from mate.sdk.errors import ModuleManifestError
from mate.sdk.guide import (
    NO_SETTINGS_SENTENCE,
    _module_dirs,  # pyright: ignore[reportPrivateUsage]
    check_guide,
)
from mate.sdk.layout import LAYOUT_FILENAME, ModuleLayout
from mate.sdk.manifest import Manifest
from mate.sdk.run import run_command
from mate.sdk.scan import scan_module, versioned_files
from mate.sdk.upload import upload_limits
from mate.sdk.versioning import parse_version, sdk_problem

# Stricter than the manifest's check (ASCII, starts with a letter) so the id is also a
# valid Python identifier part and folder name; every id it accepts passes the manifest.
_ID_RE = re.compile(r"[a-z][a-z0-9_]*")

_PANEL_FRONTEND = "\nfrontend:\n  panel: ./panel/index.tsx\n"


def _new(args: argparse.Namespace) -> int:
    module_id: str = args.id
    if not _ID_RE.fullmatch(module_id):
        print(
            f"error: module id {module_id!r} must be lowercase snake_case "
            "(a letter first, then letters, digits, underscores).",
            file=sys.stderr,
        )
        return 2
    target = Path(args.dir) / module_id
    if target.exists():
        print(f"error: {target} already exists; refusing to overwrite it.", file=sys.stderr)
        return 1
    words = module_id.split("_")
    name: str = args.name or " ".join(words).capitalize()
    values = {
        "__ID__": module_id,
        "__NAME_JSON__": json.dumps(name),  # a JSON string is valid YAML
        "__JOB_TITLE__": json.dumps(f"{name} - recount"),  # ... and a valid Python literal
        "__NAME__": name,
        "__CLASS__": "".join(w.capitalize() for w in words) + "Module",
        "__FRONTEND__": _PANEL_FRONTEND if args.panel else "",
    }
    files = {
        "manifest.yaml": "manifest.yaml.tmpl",
        "module.py": "module.py.tmpl",
        "HOW_TO_USE.md": "HOW_TO_USE.md.tmpl",
        "CHANGELOG.md": "CHANGELOG.md.tmpl",
        LAYOUT_FILENAME: "layout.json.tmpl",
        # Named after the module so several modules' tests never clash on pytest's
        # basename import when run together.
        f"tests/test_{module_id}.py": "test_module.py.tmpl",
    }
    if args.panel:
        files["panel/index.tsx"] = "panel.tsx.tmpl"
    templates = resources.files("mate.sdk").joinpath("templates")
    for dest, source in files.items():
        text = templates.joinpath(source).read_text(encoding="utf-8")
        for key, value in values.items():
            text = text.replace(key, value)
        out = target / dest
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(text, encoding="utf-8")
    print(
        f"created {target}\n"
        f"next: fill in the TODOs, then `mate-module test {target}`, "
        f"`mate-module validate {target}` and `mate-module run {target}`."
    )
    return 0


_WIDGET_ID_RE = re.compile(r"[a-z][a-z0-9-]*")


def _widget_entry_yaml(manifest: Manifest, widget_id: str, file: str, title: str) -> list[str]:
    """The manifest list item (unindented lines) for a new widget."""
    lines = [
        f"- id: {widget_id}",
        f"  entry: ./widgets/{file}",
        f"  title: {json.dumps(title)}",
        "  description: TODO - one line on what this card shows.",
        "  icon: BarChart3",
        "  default_w: 4",
        "  default_h: 8",
        "  min_px_w: 280",
        "  min_px_h: 200",
    ]
    if manifest.requirements.event_log.log_model == "object_centric":
        lines.append("  log_models: [object_centric]")
    return lines


def _indent(line: str) -> int:
    return len(line) - len(line.lstrip(" "))


def _is_content(line: str) -> bool:
    s = line.strip()
    return bool(s) and not s.startswith("#")


def _insert_widget(text: str, item: list[str]) -> str:
    """*text* with *item* appended to ``frontend.widgets``, edited as text so comments and
    key order survive. Handles: no ``frontend:``, ``frontend:`` without ``widgets:``,
    and an existing ``widgets:`` list (any key order)."""
    lines = text.splitlines()
    top = re.compile(r"frontend:[ \t]*(#.*)?")
    f = next((i for i, ln in enumerate(lines) if top.fullmatch(ln)), None)
    if f is None and any(re.match(r"frontend:[ \t]*[^ \t#]", ln) for ln in lines):
        # Flow style (`frontend: {...}`): appending a block would duplicate the key and
        # YAML keeps the last one, silently dropping the original frontend.
        raise ModuleManifestError("`frontend:` is not a block mapping; edit it by hand")
    if f is None:
        while lines and not lines[-1].strip():
            lines.pop()
        block = ["", "frontend:", "  widgets:", *(f"    {ln}" for ln in item)]
        return "\n".join(lines + block) + "\n"
    end = next(
        (i for i in range(f + 1, len(lines)) if _is_content(lines[i]) and _indent(lines[i]) == 0),
        len(lines),
    )
    children = [i for i in range(f + 1, end) if _is_content(lines[i])]
    child = _indent(lines[children[0]]) if children else 2
    key = re.compile(rf" {{{child}}}widgets:[ \t]*(#.*)?")
    w = next((i for i in children if key.fullmatch(lines[i])), None)
    if w is None:
        block = [f"{' ' * child}widgets:", *(f"{' ' * (child + 2)}{ln}" for ln in item)]
        return "\n".join(lines[: f + 1] + block + lines[f + 1 :]) + "\n"
    last, item_indent = w, child + 2
    for i in range(w + 1, end):
        if not _is_content(lines[i]):
            continue
        ind, s = _indent(lines[i]), lines[i].strip()
        if last == w:  # first entry: YAML allows `- ` at the key's own indent
            item_indent = ind if s.startswith("-") else child + 2
        if ind > child or (ind == child and s.startswith("-")):
            last = i
        else:
            break
    block = [f"{' ' * item_indent}{ln}" for ln in item]
    return "\n".join(lines[: last + 1] + block + lines[last + 1 :]) + "\n"


def _widget(args: argparse.Namespace) -> int:
    widget_id: str = args.widget_id
    if not _WIDGET_ID_RE.fullmatch(widget_id):
        print(
            f"error: widget id {widget_id!r} must be lowercase kebab-case "
            "(a letter first, then letters, digits, dashes).",
            file=sys.stderr,
        )
        return 2
    folder = Path(args.dir) / args.module_id
    path = folder / "manifest.yaml"
    try:
        manifest = Manifest.load_yaml(path)
    except (ModuleManifestError, OSError) as exc:
        print(f"error: cannot load {path}: {exc}", file=sys.stderr)
        return 1
    if any(w.id == widget_id for w in manifest.frontend.widgets):
        print(f"error: {path} already declares widget {widget_id!r}.", file=sys.stderr)
        return 1
    component = "".join(p.capitalize() for p in widget_id.split("-"))
    tsx = folder / "widgets" / f"{component}.tsx"
    if tsx.exists():
        print(f"error: {tsx} already exists; refusing to overwrite it.", file=sys.stderr)
        return 1
    outputs = {o.id: o for o in manifest.outputs}
    if args.output and args.output not in outputs:
        print(
            f"error: output {args.output!r} is not declared "
            f"(declared: {', '.join(outputs) or 'none'}).",
            file=sys.stderr,
        )
        return 1
    output = outputs.get(args.output) if args.output else next(iter(outputs.values()), None)
    title: str = args.title or " ".join(widget_id.split("-")).capitalize()
    route_note = (
        f"Reads the `{output.id}` output's route (manifest `outputs`)."
        if output
        else "TODO: point this at one of your module's @route.get paths."
    )
    values = {
        "__MODULE_ID__": args.module_id,
        "__WIDGET_ID__": widget_id,
        "__COMPONENT__": component,
        "__ROUTE__": output.route if output else "/TODO",
        "__ROUTE_NOTE__": route_note,
        "__TITLE__": title,
    }
    text = resources.files("mate.sdk").joinpath("templates", "widget.tsx.tmpl").read_text("utf-8")
    for k, v in values.items():
        text = text.replace(k, v)

    item = _widget_entry_yaml(manifest, widget_id, tsx.name, title)
    original = path.read_text(encoding="utf-8")
    try:
        path.write_text(_insert_widget(original, item), encoding="utf-8")
        reloaded = Manifest.load_yaml(path)
        if not any(
            w.id == widget_id and w.entry == f"./widgets/{tsx.name}"
            for w in reloaded.frontend.widgets
        ):
            raise ModuleManifestError("the new entry did not land under frontend.widgets")
    except Exception as exc:  # restore whatever went wrong, the manifest is the user's file
        path.write_text(original, encoding="utf-8")
        snippet = "\n".join(f"    {ln}" for ln in item)
        print(
            f"error: could not add the widget to {path} ({exc}); it is unchanged.\n"
            f"Add this under `frontend:` -> `widgets:` yourself:\n\n{snippet}",
            file=sys.stderr,
        )
        return 1
    tsx.parent.mkdir(parents=True, exist_ok=True)
    tsx.write_text(text, encoding="utf-8")
    print(
        f"created {tsx}\nadded widget {widget_id!r} to {path}\n"
        "next: edit the TSX; in `make lite` it shows up in the Studio palette's module group "
        "within a few seconds (switch back to the tab or press Reload). "
        "Then `make validate`."
    )
    return 0


def check_module(folder: Path) -> list[str]:
    """Every problem with the module in *folder* (empty = valid)."""
    try:
        manifest = Manifest.load_yaml(folder / "manifest.yaml")
    except (ModuleManifestError, OSError) as exc:
        return [f"manifest.yaml is invalid: {exc}"]
    try:
        parse_version(manifest.version)
        version_problems: list[str] = []
    except ValueError as exc:
        version_problems = [f"manifest.yaml: {exc}."]
    if problem := sdk_problem(manifest):
        version_problems.append(f"manifest.yaml: {problem}")
    missing = [
        f"manifest.yaml: widget {w.id!r} {key} {rel!r} does not exist."
        for w in manifest.frontend.widgets
        for key, rel in (("entry", w.entry), ("settings_entry", w.settings_entry))
        if rel and not (folder / rel).is_file()
    ]
    panel = manifest.frontend.panel
    if panel and not (folder / panel).is_file():
        missing.append(f"manifest.yaml: frontend.panel {panel!r} does not exist.")
    return (
        check_guide(folder, manifest.name)
        + version_problems
        + missing
        + _layout_problems(folder, manifest)
    )


# shortcut: mirrors the first `accepts` shape of the web vizzes (lib/visualizations);
# unknown ids say "table". Upgrade to a generated list if vizzes keep growing.
_VIZ_SHAPE = {
    "kpi-grid": "kpi",
    "number-tile": "kpi",
    "gauge": "kpi",
    "radial-bar": "kpi",
    "process-map": "graph",
    "petri-net": "graph",
    "tree": "tree",
    "tree-diagram": "tree",
}


def _layout_problems(folder: Path, manifest: Manifest) -> list[str]:
    try:
        layout = ModuleLayout.load(folder)
    except (ValueError, OSError) as exc:  # bad JSON and pydantic errors are ValueErrors
        return [f"{LAYOUT_FILENAME} is invalid: {exc}"]
    if layout is None:
        return []
    outputs = {o.id for o in manifest.outputs}
    widgets = {w.id for w in manifest.frontend.widgets}
    params = {k for o in manifest.outputs for k in _properties(o.params_schema)}
    config_keys = set(_properties(manifest.config_schema))
    problems: list[str] = []
    for item in layout.items:
        where = f"{LAYOUT_FILENAME}: card {item.i!r}"
        owner = item.output_ref.module_id if item.output_ref else item.module_id
        if owner not in (None, manifest.id):
            problems.append(f"{where} points at module {owner!r}; use this module's own data.")
        elif item.kind == "viz" and item.output_ref is None:
            shape = _VIZ_SHAPE.get(item.viz_id or "", "table")
            problems.append(
                f"{where} has no data yet; declare a {shape} output and bind it "
                f"(Studio: inspector -> Data)."
            )
        elif item.output_ref and item.output_ref.output_id not in outputs:
            problems.append(
                f"{where} uses output {item.output_ref.output_id!r}, which manifest "
                f"`outputs` does not declare (declared: {', '.join(sorted(outputs)) or 'none'})."
            )
        elif item.kind == "widget" and item.widget_id not in widgets:
            problems.append(
                f"{where} uses widget {item.widget_id!r}, which `frontend.widgets` does not "
                f"declare (declared: {', '.join(sorted(widgets)) or 'none'})."
            )
        elif item.kind == "controls":
            config_source = item.config.get("source", "params") == "config"
            known = config_keys if config_source else params
            schema = "`config_schema`" if config_source else "an output's `params_schema`"
            keys: list[str] = item.config.get("keys", [])
            if not known:
                problems.append(f"{where} has nothing to control; declare {schema}.")
            problems += [
                f"{where} controls {key!r}, which {schema} does not declare "
                f"(declared: {', '.join(sorted(known))})."
                for key in keys
                if known and key not in known
            ]
        elif item.kind == "action":
            route: str = item.config["route"]
            # shortcut: static source scan, upgrade to importing the class if routes are
            # built dynamically. Only the module's own source (not .venv, tests) and only
            # the quoted literal count.
            literals = (f'"{route}"', f"'{route}'")
            if not any(
                any(lit in p.read_text(encoding="utf-8", errors="replace") for lit in literals)
                for p in folder.rglob("*.py")
                if not _SCAN_SKIP.intersection(p.relative_to(folder).parts[:-1])
            ):
                problems.append(
                    f"{where} runs route {route!r}, which no .py file in the module mentions; "
                    f"add `@route.post({route!r})`."
                )
    return problems


_SCAN_SKIP = {".venv", "venv", ".dist", "node_modules", "__pycache__", "tests"}


def _properties(schema: dict[str, Any] | None) -> dict[str, Any]:
    props = (schema or {}).get("properties")
    return props if isinstance(props, dict) else {}


def module_notes(folder: Path) -> list[str]:
    """Things worth knowing that do not make a module invalid."""
    try:
        manifest = Manifest.load_yaml(folder / "manifest.yaml")
    except (ModuleManifestError, OSError):
        return []
    notes: list[str] = []
    if manifest.sdk is None:
        notes.append(
            'manifest.yaml has no `sdk:` range. A new upload needs one, e.g. sdk: ">=0.3,<1.0".'
        )
    for name in ("manifest.yaml", "HOW_TO_USE.md"):
        path = folder / name
        lines = (
            path.read_text(encoding="utf-8", errors="replace").splitlines()
            if path.is_file()
            else []
        )
        notes += [
            f"{name}:{n}: TODO left: {ln.strip()[:70]}"
            for n, ln in enumerate(lines, 1)
            if "TODO" in ln
        ]
    guide = folder / "HOW_TO_USE.md"
    settings = ", ".join(_properties(manifest.config_schema))
    if settings and guide.is_file() and NO_SETTINGS_SENTENCE in guide.read_text("utf-8", "replace"):
        notes.append(f"HOW_TO_USE.md says it has no settings, `config_schema` declares {settings}.")
    limits = upload_limits(manifest)
    notes += [f"as an upload: {reason}" for reason in [*limits.blockers, *limits.notes]]
    return notes


def _validate(args: argparse.Namespace) -> int:
    failed = checked = 0
    for folder in _module_dirs(args.paths or ["modules"]):
        checked += 1
        problems = check_module(folder)
        if problems:
            failed += 1
            print(f"FAIL {folder.name}")
            for problem in problems:
                print(f"  - {problem}")
        else:
            print(f"ok   {folder.name}")
        for note in module_notes(folder):
            print(f"  note: {note}")
    if not checked:
        print("error: no module folder (with a manifest.yaml) found.", file=sys.stderr)
        return 1
    print(f"\n{checked - failed}/{checked} module(s) valid.")
    return 1 if failed else 0


def _count(n: int, noun: str) -> str:
    return f"{n} {noun}{'' if n == 1 else 's'}" if n else ""


def _scan(args: argparse.Namespace) -> int:
    blocked = checked = 0
    for folder in _module_dirs(args.paths or ["modules"]):
        checked += 1
        findings = scan_module(folder, versioned_files(folder))
        blocking = [f for f in findings if f.severity == "block"]
        blocked += bool(blocking)
        shown = blocking if args.quiet else findings
        print(f"{'BLOCK' if blocking else 'ok   '} {folder.name} ({len(findings)} finding(s))")
        for finding in shown:
            print(f"  {finding}")
    if not checked:
        print("error: no module folder (with a manifest.yaml) found.", file=sys.stderr)
        return 1
    return 1 if blocked else 0


def catalog_markdown(paths: Sequence[str]) -> str:
    """The generated index of every module: what the repository offers, in which version."""
    lines = [
        "# Module catalogue",
        "",
        "Generated by `make catalog` from every `manifest.yaml`. Do not edit by hand.",
        "",
        "| Module | Version | Category | Logs | Runtime | License | What it does |",
        "| --- | --- | --- | --- | --- | --- | --- |",
    ]
    for folder in _module_dirs(paths):
        m = Manifest.load_yaml(folder / "manifest.yaml")
        runtime = "JVM" if m.runtime.kind == "jvm" else m.dependencies.python.isolation
        cells = [
            f"[{m.name}](./{folder.name}/HOW_TO_USE.md) (`{m.id}`)",
            m.version,
            m.category,
            m.requirements.event_log.log_model.replace("_", "-"),
            runtime,
            m.license or "-",
            " ".join((m.description or "-").split()),
        ]
        lines.append("| " + " | ".join(c.replace("|", "\\|") for c in cells) + " |")
    return "\n".join(lines) + "\n"


def _list(args: argparse.Namespace) -> int:
    if args.markdown:
        print(catalog_markdown(args.paths or ["modules"]), end="")
        return 0
    rows = [("ID", "VERSION", "NAME", "RUNTIME", "UI", "FOLDER")]
    for folder in _module_dirs(args.paths or ["modules"]):
        try:
            m = Manifest.load_yaml(folder / "manifest.yaml")
        except (ModuleManifestError, OSError):
            rows.append((folder.name, "?", "invalid manifest (see validate)", "", "", str(folder)))
            continue
        py = m.dependencies.python
        runtime = "jvm" if m.runtime.kind == "jvm" else f"{py.isolation}/{py.execution}"
        ui = [
            "panel" if m.frontend and m.frontend.panel else "",
            "layout" if (folder / LAYOUT_FILENAME).is_file() else "",
            _count(len(m.frontend.widgets) if m.frontend else 0, "widget"),
            _count(len(m.outputs), "output"),
        ]
        rows.append(
            (m.id, m.version, m.name, runtime, ", ".join(u for u in ui if u) or "-", str(folder))
        )
    if len(rows) == 1:
        print("error: no module folder (with a manifest.yaml) found.", file=sys.stderr)
        return 1
    widths = [max(len(r[i]) for r in rows) for i in range(len(rows[0]) - 1)]
    for r in rows:
        print("  ".join(c.ljust(w) for c, w in zip(r, widths, strict=False)) + "  " + r[-1])
    print(f"\n{len(rows) - 1} module(s).")
    return 0


def _test(args: argparse.Namespace) -> int:
    # A folder with a manifest is used as given; anything else is a module id under --dir.
    folder = Path(args.id)
    if not (folder / "manifest.yaml").is_file():
        folder = Path(args.dir) / args.id
    tests = folder / "tests"
    if not tests.is_dir():
        print(f"error: {tests} does not exist.", file=sys.stderr)
        return 1
    # No cache dir: a module with its own pyproject.toml becomes pytest's rootdir, and a
    # .pytest_cache written there would trigger hot reload.
    cmd = [sys.executable, "-m", "pytest", "-p", "no:cacheprovider", str(tests)]
    return subprocess.call([*cmd, *args.pytest_args])


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="mate-module", description="Scaffold, check and test Mate modules."
    )
    sub = parser.add_subparsers(dest="command", required=True)

    new = sub.add_parser("new", help="scaffold a minimal in_process Python module")
    new.add_argument("id", help="module id, lowercase snake_case")
    new.add_argument("--name", help="display name (default: from the id)")
    new.add_argument("--panel", action="store_true", help="also write a TSX panel")
    new.add_argument("--dir", default="modules", help="parent folder (default: modules)")
    new.set_defaults(func=_new)

    validate = sub.add_parser("validate", help="check manifest, HOW_TO_USE.md and layout.json")
    validate.add_argument("paths", nargs="*", help="module folders or roots (default: modules)")
    validate.set_defaults(func=_validate)

    lst = sub.add_parser("list", help="list modules: id, version, runtime, UI")
    lst.add_argument("paths", nargs="*", help="module folders or roots (default: modules)")
    lst.add_argument("--markdown", action="store_true", help="print the catalogue as markdown")
    lst.set_defaults(func=_list)

    scan = sub.add_parser("scan", help="static security scan; exit 1 on a blocking finding")
    scan.add_argument("paths", nargs="*", help="module folders or roots (default: modules)")
    scan.add_argument("--quiet", action="store_true", help="print blocking findings only")
    scan.set_defaults(func=_scan)

    widget = sub.add_parser("widget", help="scaffold a TSX widget and add it to the manifest")
    widget.add_argument("module_id")
    widget.add_argument("widget_id", help="widget id, lowercase kebab-case")
    widget.add_argument("--dir", default="modules", help="modules root (default: modules)")
    widget.add_argument("--title", help="card title (default: from the id)")
    widget.add_argument("--output", help="output whose route it reads (default: the first)")
    widget.set_defaults(func=_widget)

    test = sub.add_parser("test", help="run a module's tests with this Python (extra args: pytest)")
    test.add_argument("id", help="a module folder, or a module id under --dir")
    test.add_argument("--dir", default="modules", help="modules root (default: modules)")
    test.set_defaults(func=_test)

    run = sub.add_parser(
        "run", help="call one route of a module on a log file (no platform needed)"
    )
    run.add_argument("folder", help="the module folder")
    run.add_argument("route", nargs="?", help="/path, path or METHOD:/path; omit to list routes")
    run.add_argument("params", nargs="*", help="route parameters as key=value")
    run.add_argument("--log", help="a .csv, .xes or .xes.gz file (default: the bundled sample)")
    run.add_argument("--case", help="the case id column of a CSV or XES")
    run.add_argument("--activity", help="the activity column")
    run.add_argument("--timestamp", help="the timestamp column")
    run.add_argument(
        "--config", action="append", default=[], metavar="key=value", help="a module setting"
    )
    run.set_defaults(func=run_command)

    # Unknown options after `test <id>` go to pytest (e.g. `-q`, `-k name`).
    args, extra = parser.parse_known_args(argv)
    if extra and args.command != "test":
        parser.error(f"unrecognized arguments: {' '.join(extra)}")
    args.pytest_args = extra
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
