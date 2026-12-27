"""Module versions: what a version number promises, and which bump a change needs.

``manifest.yaml`` ``version`` is SemVer (``MAJOR.MINOR.PATCH``). The *contract* is what
dashboards, other modules, MCP clients and saved settings hold on to: the module id,
outputs, widgets, settings keys, routes, bus topics and the logs the module accepts.

- something in the contract removed, retyped or made stricter -> major
- something added -> minor
- anything else that ships -> patch
- before 1.0.0 the first number is fixed at 0, so a breaking change needs a minor bump
  and everything else a patch bump

``scripts/ci/module_checks.py`` applies this to every module a change touches.

``sdk_problem`` is the other check: whether the installed SDK fits the manifest's ``sdk:``
range. ``mate-module validate``, the upload and the module loader call it.
"""

from __future__ import annotations

import ast
import re
import warnings
from collections.abc import Iterable
from typing import Any, NamedTuple

from mate.sdk import __version__ as _sdk_version
from mate.sdk.manifest import Manifest

_SEMVER = re.compile(r"(0|[1-9]\d*)\.(0|[1-9]\d*)\.(0|[1-9]\d*)")
_ROUTE_METHODS = {"get", "post", "put", "patch", "delete"}


class Version(NamedTuple):
    major: int
    minor: int
    patch: int

    def __str__(self) -> str:
        return f"{self.major}.{self.minor}.{self.patch}"


def parse_version(text: str) -> Version:
    """``MAJOR.MINOR.PATCH`` or ``ValueError``. No pre-release or build suffix: a merged
    module version is always a released one."""
    match = _SEMVER.fullmatch(text)
    if match is None:
        raise ValueError(f"version {text!r} is not MAJOR.MINOR.PATCH (for example 1.2.0)")
    return Version(*(int(g) for g in match.groups()))


def routes_in(sources: Iterable[str]) -> set[str]:
    """``METHOD /path`` for every literal ``@route.<method>("/path")`` in *sources*."""
    found: set[str] = set()
    for source in sources:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            tree = ast.parse(source)
        for node in ast.walk(tree):
            if not isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
                continue
            for deco in node.decorator_list:
                if (
                    isinstance(deco, ast.Call)
                    and isinstance(deco.func, ast.Attribute)
                    and deco.func.attr in _ROUTE_METHODS
                    and isinstance(deco.func.value, ast.Name)
                    and deco.func.value.id == "route"
                    and deco.args
                    and isinstance(deco.args[0], ast.Constant)
                    and isinstance(deco.args[0].value, str)
                ):
                    found.add(f"{deco.func.attr.upper()} {deco.args[0].value}")
    return found


def contract(manifest: Manifest, routes: Iterable[str] = ()) -> dict[str, str]:
    """The module's public contract as ``name -> type``. A key that disappears or whose
    type changes is breaking; a new key is an addition."""
    items: dict[str, str] = {}
    for output in manifest.outputs:
        items[f"output {output.id}"] = output.shape
        for model in output.log_models:
            items[f"output {output.id} for {model} logs"] = ""
        for key, spec in _properties(output.params_schema).items():
            items[f"output {output.id} parameter {key}"] = _type(spec)
    for widget in manifest.frontend.widgets:
        items[f"widget {widget.id}"] = ""
        for model in widget.log_models:
            items[f"widget {widget.id} for {model} logs"] = ""
        for view in widget.views:
            items[f"widget {widget.id} view {view.id}"] = ""
        for kpi in widget.kpis:
            items[f"widget {widget.id} kpi {kpi.id}"] = ""
        for key, spec in _properties(widget.config_schema).items():
            items[f"widget {widget.id} setting {key}"] = _type(spec)
    for key, spec in _properties(manifest.config_schema).items():
        items[f"setting {key}"] = _type(spec)
    for topic in manifest.provides:
        items[f"provides {topic}"] = ""
    for entry in routes:
        items[f"route {entry}"] = ""
    return items


def _demands(manifest: Manifest) -> dict[str, str]:
    """What the module asks of a log or an install. Here an *added* key is breaking."""
    log = manifest.requirements.event_log
    items = {f"required column {c}": "" for c in log.required_columns}
    items |= {f"required module {m}": "" for m in manifest.requirements.modules}
    return items


def _properties(schema: dict[str, Any] | None) -> dict[str, Any]:
    props = (schema or {}).get("properties")
    return props if isinstance(props, dict) else {}


def _type(spec: Any) -> str:
    return str(spec.get("type", "")) if isinstance(spec, dict) else ""


class ContractDiff(NamedTuple):
    breaking: list[str]
    added: list[str]

    @property
    def level(self) -> str:
        return "major" if self.breaking else "minor" if self.added else "patch"


def diff_contract(
    old: Manifest, new: Manifest, old_routes: Iterable[str] = (), new_routes: Iterable[str] = ()
) -> ContractDiff:
    before, after = contract(old, old_routes), contract(new, new_routes)
    breaking = [f"{k} removed" for k in before if k not in after]
    breaking += [
        f"{k} changed from {before[k] or 'untyped'} to {after[k] or 'untyped'}"
        for k in before
        if k in after and before[k] != after[k]
    ]
    breaking += [f"{k} added" for k in _demands(new) if k not in _demands(old)]
    if old.id != new.id:
        breaking.append(f"id changed from {old.id} to {new.id}")
    old_log, new_log = old.requirements.event_log, new.requirements.event_log
    if old_log.log_model != new_log.log_model:
        breaking.append(f"log model changed from {old_log.log_model} to {new_log.log_model}")
    for key, was, now in (
        ("min_events", old_log.min_events or 0, new_log.min_events or 0),
        ("min_cases", old_log.min_cases or 0, new_log.min_cases or 0),
    ):
        if now > was:
            breaking.append(f"{key} raised from {was} to {now}")
    return ContractDiff(sorted(breaking), sorted(f"{k} added" for k in after if k not in before))


def minimum_version(old: Version, level: str) -> Version:
    """The lowest version that may follow *old* for a change of *level*."""
    if old.major == 0:
        level = "minor" if level == "major" else "patch"
    if level == "major":
        return Version(old.major + 1, 0, 0)
    if level == "minor":
        return Version(old.major, old.minor + 1, 0)
    return Version(old.major, old.minor, old.patch + 1)


def changelog_has(text: str, version: str) -> bool:
    """Whether *text* has a ``## <version>`` heading with something written under it."""
    match = re.search(rf"^## {re.escape(version)}\b[^\n]*\n(.*?)(?=^## |\Z)", text, re.M | re.S)
    return bool(match and match.group(1).strip())


def sdk_problem(manifest: Manifest) -> str | None:
    """Why the installed SDK does not fit *manifest* (``sdk:`` range), or None. A manifest
    without the key fits any SDK."""
    if manifest.sdk is None:
        return None
    from packaging.specifiers import SpecifierSet
    from packaging.version import Version as PackagingVersion

    if SpecifierSet(manifest.sdk).contains(PackagingVersion(_sdk_version), prereleases=True):
        return None
    return (
        f"Module {manifest.id!r} {manifest.version} needs mate-sdk {manifest.sdk}, but the "
        f"installed SDK is {_sdk_version}. Install an SDK in that range, or, after testing the "
        f"module with {_sdk_version}, change `sdk:` in manifest.yaml to include it."
    )
