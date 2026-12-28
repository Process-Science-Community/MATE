"""Ocelescope plugin runner - executed in the bridge's own Python 3.13 venv.

The bridge module (``module.py``) never imports ``ocelescope`` or plugin code
into the MATE API process: plugins are third-party code with their own (often
conflicting) dependency pins. Instead it starts this script in
``runner/.venv`` for each request::

    .venv/bin/python run.py <command> <request.json> <response.json>

Commands (request -> response, both JSON):

``describe``  {plugin_dir}
    -> {plugins: [...], errors: [{id, error}]}
``computed``  {plugin_dir, plugin_id, method, providers, input, ocel_dir}
    -> {values: {provider: [str, ...]}}
``run``       {plugin_dir, plugin_id, method, config, ocel_dir, resources, out_dir}
    -> {outputs: [...]}

The OCEL arrives as four parquet tables in pm4py's column layout
(``events/objects/relations/o2o.parquet``) - the same tables MATE stores.
Every result is translated into a small set of view kinds the bridge panel
renders: ``graph``, ``table``, ``plotly``, ``svg``, ``dot`` and ``json``.

Plugin layout follows Ocelescope's own: a plugin is a Python package (a folder
with ``__init__.py``, optionally a ``wheels/`` folder with bundled deps),
either unpacked in ``plugin_dir`` or as a ``.zip`` that contains such folders.
"""

from __future__ import annotations

import contextlib
import fcntl
import hashlib
import importlib.util
import inspect
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import threading
import time
import traceback
import zipfile
from pathlib import Path
from typing import Any

# --------------------------------------------------------------------------
# Errors in plain words
# --------------------------------------------------------------------------


class InvalidSettingsError(Exception):
    """The settings of a run do not fit the plugin's input model."""


def reason(exc: Exception) -> str:
    """What the page shows for *exc*; the traceback goes along with a failed run."""
    if isinstance(exc, InvalidSettingsError):
        return str(exc)
    from pydantic import ValidationError

    if isinstance(exc, ValidationError):  # raised by the plugin's own code
        return f"The plugin built an invalid {exc.title}: {invalid_fields(exc, {})}."
    return f"{type(exc).__name__}: {exc}"


def _settings(model: Any, config: dict[str, Any]) -> Any:
    from pydantic import ValidationError

    try:
        return model(**config)
    except ValidationError as exc:
        fields = invalid_fields(exc, model.model_json_schema())
        raise InvalidSettingsError(f"Check these settings: {fields}.") from exc


def invalid_fields(exc: Any, schema: dict[str, Any]) -> str:
    """pydantic's errors as "Top: should be less than or equal to 50; Attribute: needs a value",
    with the names the form shows: the titles in the model's JSON *schema*."""
    defs = schema.get("$defs", {})

    def resolved(node: dict[str, Any]) -> dict[str, Any]:
        while "$ref" in node:
            node = defs.get(node["$ref"].rsplit("/", 1)[-1], {})
        choices = [c for c in node.get("anyOf") or [] if c.get("type") != "null"]
        return resolved(choices[0]) if len(choices) == 1 else node

    found: list[tuple[str, dict[tuple[Any, ...], str]]] = []
    for err in exc.errors(include_url=False):
        node, names = schema, []
        # Which alternative of a union the error is about: pydantic reports all of them.
        chosen: dict[tuple[Any, ...], str] = {}
        for i, part in enumerate(err["loc"]):
            node = resolved(node)
            if isinstance(part, int):
                names.append(f"entry {part + 1}")
                node = node.get("items") or {}
            elif part in node.get("properties", {}):
                node = node["properties"][part]
                names.append(node.get("title") or resolved(node).get("title") or part)
            elif "anyOf" in node or "oneOf" in node:
                chosen[err["loc"][:i]] = part
                node = defs.get(part, {})
            else:
                names.append(str(part))
                node = {}
        if err["type"] == "missing":
            text = "needs a value"
        else:
            text = re.sub(r"^(Input |Value error, |Assertion failed, )", "", err["msg"])
        found.append((": ".join(filter(None, (" > ".join(names), text))), chosen))
    # Only the alternative that fits best counts: the one with the fewest errors.
    votes: dict[tuple[Any, ...], dict[str, int]] = {}
    for _, chosen in found:
        for union, name in chosen.items():
            of = votes.setdefault(union, {})
            of[name] = of.get(name, 0) + 1
    best = {union: min(of, key=of.__getitem__) for union, of in votes.items()}
    return "; ".join(
        text for text, chosen in found if all(best[u] == name for u, name in chosen.items())
    )


# --------------------------------------------------------------------------
# Plugin discovery and import
# --------------------------------------------------------------------------

_EXTRACT_DIR = ".extracted"


def _safe_id(name: str) -> str:
    return re.sub(r"[^A-Za-z0-9_]", "_", name)


def _safe_extract(zip_path: Path, target: Path) -> None:
    """Unpack *zip_path* into *target* once, atomically, refusing paths that escape it."""
    if target.exists():
        return
    tmp = target.with_name(f"{target.name}.tmp{os.getpid()}")
    shutil.rmtree(tmp, ignore_errors=True)
    tmp.mkdir(parents=True)
    try:
        with zipfile.ZipFile(zip_path) as zf:
            for member in zf.infolist():
                # Zip-slip guard: every member must stay inside the target.
                dest = (tmp / member.filename).resolve()
                if not dest.is_relative_to(tmp.resolve()):
                    raise ValueError(f"unsafe path in {zip_path.name}: {member.filename}")
            zf.extractall(tmp)
        tmp.rename(target)
    except OSError:
        if not target.exists():  # a concurrent runner may have won the rename
            raise
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def _extract_zip(zip_path: Path, plugin_dir: Path) -> list[Path]:
    """Unpack a plugin zip once (keyed by content hash); returns its package dirs."""
    digest = hashlib.sha256(zip_path.read_bytes()).hexdigest()[:12]
    target = plugin_dir / _EXTRACT_DIR / f"{zip_path.stem}-{digest}"
    _safe_extract(zip_path, target)
    return sorted(p for p in target.iterdir() if (p / "__init__.py").is_file())


def find_plugins(
    plugin_dir: Path, *, prune: bool = False
) -> tuple[dict[str, Path], list[dict[str, str]]]:
    """``{plugin_id: package_dir}`` for every plugin in *plugin_dir*.

    ``prune`` deletes unpacked copies of zips that were replaced or removed
    (only from ``describe``, and none a running plugin may still import from).
    """
    found: dict[str, Path] = {}
    errors: list[dict[str, str]] = []
    if not plugin_dir.is_dir():
        return found, errors
    for entry in sorted(plugin_dir.iterdir()):
        if entry.name.startswith("."):
            continue
        if entry.is_dir() and (entry / "__init__.py").is_file():
            found[_safe_id(entry.name)] = entry
        elif entry.suffix == ".zip":
            try:
                for pkg in _extract_zip(entry, plugin_dir):
                    found[_safe_id(f"{entry.stem}__{pkg.name}")] = pkg
            except Exception as exc:  # a broken zip must not hide the others
                errors.append({"id": entry.name, "error": reason(exc)})
    if prune:
        in_use = {p.parent for p in found.values()}
        extracted = plugin_dir / _EXTRACT_DIR
        for old in extracted.iterdir() if extracted.is_dir() else ():
            if old in in_use or re.search(r"\.tmp\d+$", old.name):
                continue
            fd = os.open(old, os.O_RDONLY)
            with contextlib.suppress(BlockingIOError):  # `_plugin` holds it: a run uses it
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                shutil.rmtree(old, ignore_errors=True)
            os.close(fd)
    return found, errors


def _load_wheels(pkg_dir: Path) -> None:
    """Make the plugin's bundled wheels importable (compatible ones only)."""
    wheels = pkg_dir / "wheels"
    if not wheels.is_dir():
        return
    from packaging import tags
    from packaging.utils import parse_wheel_filename

    supported = set(tags.sys_tags())
    for whl in sorted(wheels.glob("*.whl")):
        if not set(parse_wheel_filename(whl.name)[3]) & supported:
            continue
        target = pkg_dir.parent / f".wheel-{whl.stem}"
        _safe_extract(whl, target)
        # Appended, so the runtime's own packages win, as in Ocelescope: a bundled
        # copy of e.g. pandas must not replace the one the bridge runs on.
        if str(target) not in sys.path:
            sys.path.append(str(target))


def load_plugin_class(plugin_id: str, pkg_dir: Path) -> type:
    from ocelescope import Plugin

    _load_wheels(pkg_dir)
    mod_name = f"ocelescope_plugin_{plugin_id}"
    module = sys.modules.get(mod_name)
    if module is None:
        spec = importlib.util.spec_from_file_location(
            mod_name, pkg_dir / "__init__.py", submodule_search_locations=[str(pkg_dir)]
        )
        if spec is None or spec.loader is None:
            raise ImportError(f"cannot import plugin {plugin_id!r}")
        module = importlib.util.module_from_spec(spec)
        sys.modules[mod_name] = module
        try:
            spec.loader.exec_module(module)
        except Exception:
            sys.modules.pop(mod_name, None)
            raise
    classes = [
        v
        for v in vars(module).values()
        if isinstance(v, type) and issubclass(v, Plugin) and v is not Plugin
    ]
    if not classes:
        raise ImportError(f"plugin {plugin_id!r} exposes no ocelescope.Plugin subclass")
    return classes[0]


def _plugin(req: dict[str, Any]) -> tuple[Any, Any]:
    plugins, _ = find_plugins(Path(req["plugin_dir"]))
    pkg = plugins.get(req["plugin_id"])
    if pkg is None:
        raise LookupError(f"plugin {req['plugin_id']!r} is not installed")
    # Held until this process ends, so an update of the plugin leaves these files alone.
    fcntl.flock(os.open(pkg.parent, os.O_RDONLY), fcntl.LOCK_SH)
    cls = load_plugin_class(req["plugin_id"], pkg)
    method = cls.method_map().get(req["method"])
    if method is None:
        raise LookupError(f"plugin {req['plugin_id']!r} has no method {req['method']!r}")
    return cls, method


# --------------------------------------------------------------------------
# describe
# --------------------------------------------------------------------------


def _io(io: Any) -> dict[str, Any]:
    out = {
        "name": io.name,
        "label": io.label,
        "description": io.description,
        "is_optional": io.is_optional,
        "is_list": io.is_list,
        "type": io.io_type,
    }
    if io.io_type == "resource":
        out["schema_hashes"] = [t.get_schema_hash() for t in io.resource_types]
        out["resource_label"] = io.type.get_label()
    return out


def describe(req: dict[str, Any]) -> dict[str, Any]:
    plugins, errors = find_plugins(Path(req["plugin_dir"]), prune=True)
    out: list[dict[str, Any]] = []
    for plugin_id, pkg in plugins.items():
        try:
            cls = load_plugin_class(plugin_id, pkg)
            methods = []
            for m in cls.method_map().values():
                schema = (
                    m.configuration_input.model_json_schema() if m.configuration_input else None
                )
                methods.append(
                    {
                        "name": m.name,
                        "label": m.label,
                        "description": m.description,
                        "inputs": [_io(i) for i in m.inputs],
                        "outputs": [_io(o) for o in m.outputs],
                        "configuration_schema": schema,
                        "providers": _providers(m.configuration_input),
                    }
                )
            out.append(
                {
                    "id": plugin_id,
                    "name": cls.get_name(),
                    "version": str(cls.version),
                    "label": cls.label,
                    "description": cls.description,
                    "methods": methods,
                }
            )
        except Exception as exc:
            errors.append({"id": plugin_id, "error": reason(exc)})
    return {"plugins": out, "errors": errors}


def _providers(input_cls: Any) -> list[str]:
    """Names of the COMPUTED_SELECTION providers the input class defines."""
    if input_cls is None:
        return []
    text = json.dumps(input_cls.model_json_schema())
    names = set(re.findall(r'"provider":\s*"([^"]+)"', text))
    return sorted(n for n in names if callable(getattr(input_cls, n, None)))


# --------------------------------------------------------------------------
# OCEL + resource loading
# --------------------------------------------------------------------------


def load_ocel(ocel_dir: Path) -> Any:
    import pandas as pd
    from ocelescope import OCEL
    from pm4py.objects.ocel.obj import OCEL as PM4PYOCEL

    def table(name: str) -> Any:
        path = ocel_dir / f"{name}.parquet"
        return pd.read_parquet(path) if path.is_file() else None

    events, objects, relations, o2o = (table(n) for n in ("events", "objects", "relations", "o2o"))
    changes = object_changes_from_columns(objects, events["ocel:timestamp"].dtype)
    pm = PM4PYOCEL(
        events=events, objects=objects, relations=relations, o2o=o2o, object_changes=changes
    )
    return OCEL.from_pm4py(pm)


def object_changes_from_columns(objects: Any, ts_dtype: Any) -> Any:
    """MATE's object attribute columns as Ocelescope attribute values.

    MATE stores an object's attributes as columns of the objects table (its
    initial values; it keeps no attribute history). Ocelescope reads object
    attributes only from ``object_changes`` and drops those columns, so each
    non-null value becomes one change row at the OCEL 2.0 "initial value"
    timestamp (1970-01-01). The frame is always typed: pm4py's default empty
    one has an untyped timestamp that DuckDB reads as DOUBLE and then refuses
    to COALESCE with real timestamps.
    """
    import pandas as pd

    base = {"ocel:oid", "ocel:type"}
    attrs = [c for c in objects.columns if c not in base and not str(c).startswith("ocel:")]
    epoch = pd.Timestamp(0, tz="UTC")
    frames = []
    for attr in attrs:
        sub = objects.loc[objects[attr].notna(), ["ocel:oid", "ocel:type", attr]]
        if len(sub):
            frames.append(sub.assign(**{"ocel:field": attr}))
    if frames:
        changes = pd.concat(frames, ignore_index=True)
    else:
        changes = pd.DataFrame(
            {"ocel:oid": pd.Series(dtype="string"), "ocel:type": pd.Series(dtype="string")}
        )
        changes["ocel:field"] = pd.Series(dtype="string")
    changes["ocel:timestamp"] = pd.Series([epoch] * len(changes), dtype="datetime64[ns, UTC]")
    with contextlib.suppress(TypeError, ValueError):  # keep UTC/ns if the log's unit differs
        changes["ocel:timestamp"] = changes["ocel:timestamp"].astype(ts_dtype)
    return changes


def _call(fn: Any, **kwargs: Any) -> Any:
    allowed = inspect.signature(fn).parameters
    return fn(**{k: v for k, v in kwargs.items() if k in allowed})


def computed(req: dict[str, Any]) -> dict[str, Any]:
    _, method = _plugin(req)
    input_cls = method.configuration_input
    ocel = load_ocel(Path(req["ocel_dir"]))
    kwargs = {io.name: ocel for io in method.inputs if io.io_type == "ocel"}
    values: dict[str, Any] = {}
    errors: dict[str, str] = {}
    for name in req.get("providers", []):
        fn = getattr(input_cls, name, None)
        if fn is None:
            errors[name] = "unknown provider"
            continue
        try:
            values[name] = [str(v) for v in _call(fn, input=req.get("input") or {}, **kwargs)]
        except Exception as exc:  # Ocelescope also degrades a failing provider to []
            values[name] = []
            errors[name] = reason(exc)
    return {"values": values, "errors": errors}


# --------------------------------------------------------------------------
# run
# --------------------------------------------------------------------------


def run(req: dict[str, Any]) -> dict[str, Any]:
    from ocelescope import OCEL

    cls, method = _plugin(req)
    plugin = cls()
    resource_types = {t.get_schema_hash(): t for t in cls.get_resources()}
    ocel = None
    kwargs: dict[str, Any] = {}
    for io in method.inputs:
        if io.io_type == "ocel":
            ocel = ocel or load_ocel(Path(req["ocel_dir"]))
            kwargs[io.name] = ocel
            continue
        given = (req.get("resources") or {}).get(io.name) or []
        loaded = []
        for item in given:
            rtype = next(
                (t for t in io.resource_types if t.get_schema_hash() == item["schema_hash"]), None
            )
            if rtype is None:
                raise TypeError(f"input {io.name!r} does not accept that resource type")
            loaded.append(rtype.load(item["path"], resolve=resource_types.__getitem__))
        if io.is_list:
            kwargs[io.name] = loaded
        elif loaded:
            kwargs[io.name] = loaded[0]
        elif io.is_optional:
            kwargs[io.name] = None
        else:
            raise ValueError(f"input {io.label!r} is required")
    if method.configuration_input is not None:
        kwargs["input"] = _settings(method.configuration_input, req.get("config") or {})

    result = _call(method.bind(plugin), **kwargs)

    items: list[Any] = []
    for item in result if isinstance(result, tuple) else (result,):
        if isinstance(item, list):
            items.extend(item)
        elif item is not None:
            items.append(item)

    out_dir = Path(req["out_dir"])
    out_dir.mkdir(parents=True, exist_ok=True)
    outputs = []
    for n, item in enumerate(items):
        if isinstance(item, OCEL):
            path = out_dir / f"output_{n}.sqlite"
            write_ocel(item, path)
            outputs.append(
                {
                    "kind": "ocel",
                    "label": "Event log",
                    "file": str(path),
                    "summary": {
                        "events": int(item.events.count),
                        "objects": int(item.objects.count),
                    },
                    "views": [],
                }
            )
            continue
        path = Path(item.write(out_dir / f"output_{n}"))
        outputs.append(
            {
                "kind": "resource",
                "label": item.get_label(),
                "schema_hash": item.get_schema_hash(),
                "file": str(path),
                "views": views_for(item),
            }
        )
    return {"outputs": outputs}


def write_ocel(ocel: Any, path: Path) -> None:
    """OCEL 2.0 SQLite via pm4py.

    Not ``OCEL.write``: in ocelescope 0.13.0 it calls an r4pm binding
    (``read_consolidated_ocel_from_duckdb``) that r4pm-full 0.7.1 - the
    version ocelescope pins - does not have.
    """
    import pm4py

    pm4py.write_ocel2_sqlite(ocel.ocel, str(path))


# --------------------------------------------------------------------------
# Visualization -> bridge views
# --------------------------------------------------------------------------

_JSON_CAP = 200_000


def views_for(resource: Any) -> list[dict[str, Any]]:
    try:
        vis = resource.visualize()
    except Exception as exc:
        return [{"type": "error", "message": f"visualize() failed: {reason(exc)}"}]
    if vis is None:
        return [_json_view(resource)]
    return [to_view(vis)]


def _json_view(resource: Any) -> dict[str, Any]:
    try:
        text = resource.model_dump_json(indent=2) if hasattr(resource, "model_dump_json") else ""
    except Exception:
        text = ""
    if not text:
        return {"type": "json", "text": f"{resource.get_label()} (no visualization)"}
    return {"type": "json", "text": text[:_JSON_CAP], "truncated": len(text) > _JSON_CAP}


def to_view(vis: Any) -> dict[str, Any]:
    kind = getattr(vis, "type", None)
    if kind == "graph":
        return {
            "type": "graph",
            "nodes": [
                {
                    "id": n.id,
                    "label": n.label,
                    "shape": n.shape,
                    "color": n.color,
                    "border_color": n.border_color,
                    "width": n.width,
                    "height": n.height,
                    "label_pos": n.label_pos,
                    "double_border": n.style.double_border,
                    "tokens": n.style.initial_tokens,
                }
                for n in vis.nodes
            ],
            "edges": [
                {
                    "id": e.id,
                    "source": e.source,
                    "target": e.target,
                    "label": e.label,
                    "color": e.color,
                    "dashed": e.style.dashed,
                    "bold": e.style.bold,
                    "start_arrow": e.start_arrow,
                    "end_arrow": e.end_arrow,
                }
                for e in vis.edges
            ],
        }
    if kind == "table":
        return {
            "type": "table",
            "columns": [c.model_dump() for c in vis.columns],
            "rows": json.loads(json.dumps(vis.rows, default=str)),
        }
    if kind == "plotly":
        # plotly >= 6 stores arrays as base64 typed arrays ({dtype, bdata}),
        # which only plotly.js reads; the panel needs plain lists.
        fig = vis.figure.to_dict()
        text = json.dumps(fig, default=lambda o: o.tolist() if hasattr(o, "tolist") else str(o))
        return {"type": "plotly", "figure": _plain_arrays(json.loads(text))}
    if kind == "svg":
        return {"type": "svg", "svg": vis.svg}
    if kind == "dot":
        return {
            "type": "dot",
            "dot": vis.dot_str,
            "svg": _render_dot(vis.dot_str, vis.layout_engine),
        }
    if kind == "r4pm_petri_net":
        return _petri_net(vis, {})
    if kind == "r4pm_oc_petri_net":
        from ocelescope import generate_color_map

        colors = generate_color_map(sorted({p.object_type for p in vis.places}))
        return _petri_net(vis, {p.id: colors.get(p.object_type) for p in vis.places})
    if kind == "r4pm_dfg":
        return _dfg({"": vis}, {})
    if kind == "r4pm_ocdfg":
        from ocelescope import generate_color_map

        types = sorted(vis.object_type_to_dfg)
        return _dfg(vis.object_type_to_dfg, generate_color_map(types))
    return {"type": "json", "text": vis.model_dump_json(indent=2)[:_JSON_CAP]}


def _plain_arrays(value: Any) -> Any:
    """Decode plotly's ``{"dtype", "bdata"[, "shape"]}`` typed arrays into lists."""
    if isinstance(value, list):
        return [_plain_arrays(v) for v in value]
    if not isinstance(value, dict):
        return value
    if set(value) >= {"dtype", "bdata"} and set(value) <= {"dtype", "bdata", "shape"}:
        import base64

        import numpy as np

        arr = np.frombuffer(base64.b64decode(value["bdata"]), dtype=np.dtype(value["dtype"]))
        shape = value.get("shape")
        if shape:
            dims = (
                [int(s) for s in str(shape).split(",")] if isinstance(shape, str) else list(shape)
            )
            arr = arr.reshape(dims)
        return arr.tolist()
    return {k: _plain_arrays(v) for k, v in value.items()}


def _render_dot(dot: str, engine: str) -> str | None:
    """SVG via the Graphviz binary when the host has one; the panel shows the source otherwise."""
    exe = shutil.which(engine) or shutil.which("dot")
    if exe is None:
        return None
    try:
        res = subprocess.run(
            [exe, f"-K{engine}", "-Tsvg"], input=dot.encode(), capture_output=True, timeout=60
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    return res.stdout.decode() if res.returncode == 0 else None


def _petri_net(vis: Any, place_colors: dict[str, str | None]) -> dict[str, Any]:
    nodes: list[dict[str, Any]] = []
    for p in vis.places:
        nodes.append(
            {
                "id": f"p:{p.id}",
                "label": getattr(p, "object_type", None) if p.id in vis.initial_marking else None,
                "shape": "circle",
                "color": place_colors.get(p.id) or "#ffffff",
                "width": 28,
                "height": 28,
                "label_pos": "bottom",
                "double_border": p.id in vis.final_marking,
                "tokens": vis.initial_marking.get(p.id),
            }
        )
    for t in vis.transitions:
        silent = not t.label
        nodes.append(
            {
                "id": f"t:{t.id}",
                "label": t.label,
                "shape": "rectangle",
                "color": "#222222" if silent else "#f4f4f5",
                "width": 12 if silent else max(80, len(t.label or "") * 7 + 20),
                "height": 36,
                "label_pos": "center",
            }
        )
    place_ids = {p.id for p in vis.places}
    edges = []
    for n, a in enumerate(vis.arcs):
        src = f"p:{a.source}" if a.source in place_ids else f"t:{a.source}"
        tgt = f"p:{a.target}" if a.target in place_ids else f"t:{a.target}"
        place = a.source if a.source in place_ids else a.target
        edges.append(
            {
                "id": f"a{n}",
                "source": src,
                "target": tgt,
                "label": str(int(a.weight)) if a.weight and a.weight != 1 else None,
                "color": place_colors.get(place),
                "bold": bool(getattr(a, "variable", False)),
                "end_arrow": "triangle",
            }
        )
    return {"type": "graph", "nodes": nodes, "edges": edges}


def _dfg(dfgs: dict[str, Any], colors: dict[str, str]) -> dict[str, Any]:
    nodes: dict[str, dict[str, Any]] = {}
    edges: list[dict[str, Any]] = []
    for ot, dfg in dfgs.items():
        color = colors.get(ot)
        for act, count in dfg.activities.items():
            node = nodes.setdefault(
                f"a:{act}",
                {
                    "id": f"a:{act}",
                    "label": act,
                    "shape": "rectangle",
                    "color": "#f4f4f5",
                    "width": max(90, len(act) * 7 + 30),
                    "height": 40,
                    "count": 0,
                },
            )
            node["count"] += count
        for terminal, acts in (("start", dfg.start_activities), ("end", dfg.end_activities)):
            if not acts:
                continue
            tid = f"{terminal}:{ot}"
            nodes[tid] = {
                "id": tid,
                "label": ot or terminal,
                "shape": "circle",
                "color": color or ("#22c55e" if terminal == "start" else "#ef4444"),
                "width": 26,
                "height": 26,
                "label_pos": "bottom",
            }
            for act, count in acts.items():
                src, tgt = (tid, f"a:{act}") if terminal == "start" else (f"a:{act}", tid)
                edges.append(
                    {
                        "id": f"{tid}>{act}",
                        "source": src,
                        "target": tgt,
                        "label": str(count),
                        "color": color,
                        "dashed": True,
                        "end_arrow": "triangle",
                    }
                )
        for (src, tgt), count in dfg.directly_follows_relations:
            edges.append(
                {
                    "id": f"{ot}:{src}>{tgt}",
                    "source": f"a:{src}",
                    "target": f"a:{tgt}",
                    "label": str(count),
                    "color": color,
                    "end_arrow": "triangle",
                }
            )
    for node in nodes.values():
        if "count" in node:
            node["label"] = f"{node['label']} ({node.pop('count')})"
    return {"type": "graph", "nodes": list(nodes.values()), "edges": edges}


# --------------------------------------------------------------------------

COMMANDS = {"describe": describe, "computed": computed, "run": run}


def _end_with_the_api() -> None:
    """End this process group when the API dies, and before the API when memory runs out."""
    if sys.platform == "linux":  # as in mate.api.jobs.proc_guard, which this venv cannot import
        with contextlib.suppress(OSError), open("/proc/self/oom_score_adj", "w") as fh:
            fh.write("1000")
    parent = os.getppid()

    def _watch() -> None:
        while os.getppid() == parent:
            time.sleep(1)
        os.killpg(0, signal.SIGKILL)

    if os.getpgrp() == os.getpid():  # started by the bridge, in a group of its own
        threading.Thread(target=_watch, daemon=True).start()


def main(argv: list[str]) -> int:
    if len(argv) != 4 or argv[1] not in COMMANDS:
        print(
            f"usage: run.py {{{'|'.join(COMMANDS)}}} <request.json> <response.json>",
            file=sys.stderr,
        )
        return 2
    _end_with_the_api()
    req = json.loads(Path(argv[2]).read_text())
    try:
        res = {"ok": True, **COMMANDS[argv[1]](req)}
    except Exception as exc:
        res = {
            "ok": False,
            "error": reason(exc),
            "trace": traceback.format_exc(),
        }
    Path(argv[3]).write_text(json.dumps(res, default=str))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
