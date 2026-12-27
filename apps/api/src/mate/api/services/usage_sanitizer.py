"""What the usage log may store: how the app is used, never what it is used on.

Everything recorded passes through here before it reaches the database, whatever sent
it. The rule is an allowlist: a property is stored only if it is listed below *and* its
value has the listed shape (a flag, a number, an id, or a word from a closed list). What
is left out is dropped, so a new or outdated browser cannot smuggle content in:

- text a user typed, pasted, or selected, and its length;
- labels, texts, titles and dom ids of clicked elements (activity, case and file names);
- free path segments, query strings, referrers and error messages.

Clicks are still recorded for every element, as the kind of element and its position in
the page structure (``button``, ``main>div:nth-of-type(2)>button``).

Names that carry meaning (event names, ``data-track-name``, ``data-tour``, page folders)
come from ``usage_vocabulary.json``. Every function here is idempotent: sanitising a
stored row again changes nothing, which is what lets ``usage_retention`` clean old rows.
"""

from __future__ import annotations

import json
import math
import re
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

_VOCABULARY: dict[str, list[str]] = json.loads(
    Path(__file__).with_name("usage_vocabulary.json").read_text(encoding="utf-8")
)
EVENT_NAMES = frozenset(_VOCABULARY["event_names"])
ELEMENT_NAMES = frozenset(_VOCABULARY["element_names"])
PATH_SEGMENTS = frozenset(_VOCABULARY["path_segments"])

UUID_RE = re.compile(
    r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$"
)
_NUMBER_RE = re.compile(r"^\d{1,12}$")
_MODULE_ID_RE = re.compile(r"^[a-z][a-z0-9_.-]{0,63}$")
_TAG_RE = re.compile(r"^[a-z][a-z0-9-]{0,24}$")
_SELECTOR_RE = re.compile(
    r"^[a-z][a-z0-9-]{0,24}(:nth-of-type\(\d{1,5}\))?"
    r"(>[a-z][a-z0-9-]{0,24}(:nth-of-type\(\d{1,5}\))?){0,11}$"
)
_ERROR_CLASS_RE = re.compile(r"^(?:[A-Z][A-Za-z]{0,40})?(?:Error|Exception)$")
_SCRIPT_RE = re.compile(r"^(?:.*/)?(?P<name>[A-Za-z0-9_.-]{1,80}\.(?:m?js|tsx?))(?:[?#].*)?$")
_VITAL_ID_RE = re.compile(r"^v\d-\d{5,20}-\d{5,20}$")
_LOCALE_RE = re.compile(r"^[A-Za-z]{2,3}(?:[-_][A-Za-z0-9]{2,8}){0,2}$")
_TZ_RE = re.compile(r"^[A-Za-z_]{2,20}(?:/[A-Za-z0-9_+-]{1,24}){0,2}$")
_MODIFIERS_RE = re.compile(r"^s?c?m?a?$")

_KINDS = frozenset(
    [
        "click",
        "auxclick",
        "contextmenu",
        "dblclick",
        "input",
        "key",
        "pointer_trace",
        "scroll",
        "copy",
        "cut",
        "paste",
        "dragstart",
        "drop",
        "resize",
        "visibility",
        "error",
        "unhandledrejection",
    ]
)
_ROLES = frozenset(
    [
        "alert",
        "alertdialog",
        "application",
        "article",
        "banner",
        "button",
        "cell",
        "checkbox",
        "columnheader",
        "combobox",
        "complementary",
        "contentinfo",
        "dialog",
        "document",
        "feed",
        "figure",
        "form",
        "grid",
        "gridcell",
        "group",
        "heading",
        "img",
        "link",
        "list",
        "listbox",
        "listitem",
        "log",
        "main",
        "menu",
        "menubar",
        "menuitem",
        "menuitemcheckbox",
        "menuitemradio",
        "meter",
        "navigation",
        "none",
        "option",
        "presentation",
        "progressbar",
        "radio",
        "radiogroup",
        "region",
        "row",
        "rowgroup",
        "rowheader",
        "scrollbar",
        "search",
        "searchbox",
        "separator",
        "slider",
        "spinbutton",
        "status",
        "switch",
        "tab",
        "table",
        "tablist",
        "tabpanel",
        "textbox",
        "timer",
        "toolbar",
        "tooltip",
        "tree",
        "treegrid",
        "treeitem",
    ]
)
_GROUP_KINDS = _ROLES | frozenset(["aside", "footer", "header", "nav", "section"])
_INPUT_TYPES = frozenset(
    [
        "button",
        "checkbox",
        "color",
        "date",
        "datetime-local",
        "email",
        "file",
        "hidden",
        "image",
        "month",
        "number",
        "password",
        "radio",
        "range",
        "reset",
        "search",
        "submit",
        "tel",
        "text",
        "time",
        "url",
        "week",
    ]
)
# Keys that write no character. A lone letter, digit or sign is never recorded, and neither
# is one with Alt (AltGr writes "@", "€" or "ł"), so a combo cannot spell out typed text.
_NAMED_KEYS = frozenset(
    [
        "Escape",
        "Enter",
        "Tab",
        "Delete",
        "Home",
        "End",
        "PageUp",
        "PageDown",
        "ArrowUp",
        "ArrowDown",
        "ArrowLeft",
        "ArrowRight",
        "Insert",
        "ContextMenu",
        "F1",
        "F2",
        "F3",
        "F4",
        "F5",
        "F6",
        "F7",
        "F8",
        "F9",
        "F10",
        "F11",
        "F12",
    ]
)
_FORMATS = frozenset(
    ["xes", "xes.gz", "csv", "xml", "json", "ocel", "zip", "tar", "tar.gz", "tar.bz2", "tar.xz"]
)
_VISIBILITY = frozenset(("visible", "hidden"))


# --------------------------------------------------------------------------
# Shapes. Each returns the value to store, or None to drop the property.
# --------------------------------------------------------------------------

Shape = Callable[[Any], Any]


def _flag(value: Any) -> bool | None:
    return value if isinstance(value, bool) else None


def _number(value: Any) -> int | float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    if isinstance(value, float):
        return round(value, 4) if math.isfinite(value) and abs(value) < 1e12 else None
    return value if abs(value) < 10**12 else None


def _one_of(words: frozenset[str]) -> Shape:
    return lambda value: value if isinstance(value, str) and value in words else None


def _matching(pattern: re.Pattern[str]) -> Shape:
    return lambda value: value if isinstance(value, str) and pattern.match(value) else None


def _uuid(value: Any) -> str | None:
    return value if isinstance(value, str) and UUID_RE.match(value) else None


def _module_id(value: Any) -> str | None:
    return value if isinstance(value, str) and _MODULE_ID_RE.match(value) else None


def _words(words: frozenset[str]) -> Shape:
    def shape(value: Any) -> list[str] | None:
        if not isinstance(value, list):
            return None
        return [v for v in value[:20] if isinstance(v, str) and v in words] or None

    return shape


def _points(value: Any) -> list[list[int]] | None:
    """A pointer trace: ``[x, y, ms]`` triples of whole numbers."""
    if not isinstance(value, list):
        return None
    out = [
        [int(n) for n in point]
        for point in value[:60]
        if isinstance(point, list)
        and len(point) == 3
        and all(isinstance(_number(n), (int, float)) for n in point)
    ]
    return out or None


def _script(value: Any) -> str | None:
    match = _SCRIPT_RE.match(value) if isinstance(value, str) else None
    return match["name"] if match else None


def _combo(value: Any) -> str | None:
    """``Ctrl+K``, ``Escape``, ``Shift+Tab``; never a key that writes text."""
    if not isinstance(value, str) or len(value) > 40:
        return None
    *modifiers, key = (
        value.split("+") if not value.endswith("++") else [*value.split("+")[:-2], "+"]
    )
    if any(m not in ("Ctrl", "Meta", "Alt", "Shift") for m in modifiers):
        return None
    if key in _NAMED_KEYS:
        return value
    writes_nothing = ("Ctrl" in modifiers or "Meta" in modifiers) and "Alt" not in modifiers
    return value if len(key) == 1 and writes_nothing else None


def _apply(shapes: Mapping[str, Shape], value: Any) -> dict[str, Any] | None:
    """Keep the listed keys whose value has its shape. None if nothing is left."""
    if not isinstance(value, Mapping):
        return None
    out: dict[str, Any] = {}
    for key, shape in shapes.items():
        cleaned = shape(value.get(key))
        if cleaned is not None:
            out[key] = cleaned
    return out or None


_TARGET: dict[str, Shape] = {
    "tag": _matching(_TAG_RE),
    "role": _one_of(_ROLES),
    "type": _one_of(_INPUT_TYPES),
    "name": _one_of(ELEMENT_NAMES),
}
_STATE: dict[str, Shape] = dict.fromkeys(
    ("checked", "disabled", "readonly", "expanded", "selected"), _flag
)


def _state(value: Any) -> dict[str, Any] | str | None:
    if isinstance(value, str):  # the visibility event's state is the word itself
        return value if value in _VISIBILITY else None
    return _apply(_STATE, value)


_GROUP: dict[str, Shape] = {"kind": _one_of(_GROUP_KINDS), "name": _one_of(ELEMENT_NAMES)}


def _groups(value: Any) -> list[dict[str, Any]] | None:
    if not isinstance(value, list):
        return None
    cleaned = [_apply(_GROUP, group) for group in value[:6]]
    return [group for group in cleaned if group and "kind" in group] or None


def _page(value: Any) -> str | None:
    return safe_page_path(value) if isinstance(value, str) and value else None


# What a browser event may carry beside its name, type and page.
_CLIENT: dict[str, Shape] = {
    # the element and what was done to it
    "kind": _one_of(_KINDS | {"module", "page"}),
    "selector": _matching(_SELECTOR_RE),
    "target": lambda v: _apply(_TARGET, v),
    "state": _state,
    "ui_groups": _groups,
    "target_tag": _matching(_TAG_RE),
    "action_tag": _matching(_TAG_RE),
    "href_path": _page,
    "href_kind": _one_of(frozenset(("internal", "external"))),
    "button": _number,
    "modifiers": lambda v: v if isinstance(v, str) and v and _MODIFIERS_RE.match(v) else None,
    "combo": _combo,
    # geometry
    "x": _number,
    "y": _number,
    "w": _number,
    "h": _number,
    "depth_pct": _number,
    "duration_ms": _number,
    "points": _points,
    # page views
    "from_path": _page,
    "has_query": _flag,
    # errors and web vitals
    "error_class": _matching(_ERROR_CLASS_RE),
    "source": lambda v: v if v in ("file", "archive") else _script(v),
    "lineno": _number,
    "metric": _one_of(frozenset(("CLS", "LCP", "INP", "FCP", "TTFB"))),
    "value": _number,
    "rating": _one_of(frozenset(("good", "needs-improvement", "poor"))),
    "id": _matching(_VITAL_ID_RE),
    # the app's own events (lib/analytics/events.ts)
    "ok": _flag,
    "format": _one_of(_FORMATS),
    "size": _number,
    "logs": _number,
    "picked": _number,
    "changed_roles": _number,
    "had_low_confidence": _flag,
    "pinned_after": _flag,
    "provider": _one_of(frozenset(("anthropic", "openai", "unigpt", "custom"))),
    "turn": _number,
    "has_context": _flag,
    "intent": _one_of(frozenset(("chat", "navigate", "both"))),
    "confidence": _number,
    "count": _number,
    "setting": lambda v: v if v in _setting_names() else None,
    "settings": lambda v: _words(_setting_names())(v),
}

_IDS: dict[str, Shape] = {
    "log_id": _uuid,
    "other_log_id": _uuid,
    "logId": _uuid,
    "job_id": _uuid,
    "dashboard_id": _uuid,
    "dashboardId": _uuid,
    "folder_id": _uuid,
    "watch_id": _uuid,
    "watched_folder_id": _uuid,
    "team_id": _uuid,
    "token_id": _uuid,
    "share_id": _uuid,
    "user_id": _uuid,
    "module_id": _module_id,
}
_STATUS = _matching(re.compile(r"^[a-z_]{1,32}$"))
# What an event recorded by the server itself may carry. The method, route and names are
# written by our own code; the ids are the only values taken from a request.
_SERVER: dict[str, Shape] = {
    "method": _one_of(frozenset(("GET", "POST", "PUT", "PATCH", "DELETE"))),
    "status": lambda v: _number(v) if isinstance(v, int) else _STATUS(v),
    "route": lambda v: v if isinstance(v, str) and v.startswith("/") and len(v) <= 300 else None,
    "path_params": lambda v: safe_ids(v),
    "job_id": _uuid,
    "module_id": _module_id,
    "token_id": _uuid,
    "auth_type": _one_of(frozenset(("pat", "oauth"))),
    "mutation": _flag,
    "args": lambda v: safe_ids(v),
}


def _setting_names() -> frozenset[str]:
    from mate.api.ai_nav import SETTING_WHITELIST

    return frozenset(SETTING_WHITELIST)


# --------------------------------------------------------------------------
# Public API
# --------------------------------------------------------------------------


def safe_ids(values: Mapping[str, Any] | None) -> dict[str, Any] | None:
    """The resource ids in ``values`` (route or tool arguments), plus its flags."""
    if not isinstance(values, Mapping):
        return None
    out = _apply(_IDS, values) or {}
    out.update({str(k)[:40]: v for k, v in values.items() if isinstance(v, bool)})
    return out or None


def safe_page_path(path: str | None) -> str | None:
    """A page address with only known folders, ids and module names; ``*`` for the rest."""
    if not path:
        return None
    segments = [s for s in path.split("?", 1)[0].split("#", 1)[0].split("/") if s][:10]
    out: list[str] = []
    for segment in segments:
        after_modules = bool(out) and out[-1] in ("modules", "studio")
        known = (
            segment in PATH_SEGMENTS
            or UUID_RE.match(segment)
            or _NUMBER_RE.match(segment)
            or (after_modules and _module_id(segment))
        )
        out.append(segment if known else "*")
    return "/" + "/".join(out)


def safe_route_path(template: str, params: Mapping[str, Any] | None) -> str:
    """The address of an API request: its route with the ids filled in, ``*`` for the rest."""
    ids = _apply(_IDS, params or {}) or {}
    return re.sub(r"\{(\w+)(?::\w+)?\}", lambda m: str(ids.get(m[1], "*")), template)[:512]


def _activity(event_type: str, props: Mapping[str, Any]) -> str | None:
    """The activity name of the UI log: what was done, on which kind of element."""
    kind = props.get("kind")
    if event_type == "key":
        return f"press {props['combo']}" if "combo" in props else "press key"
    if event_type == "view":
        word = props.get("state") if isinstance(props.get("state"), str) else ""
        return {"scroll": "scroll page", "resize": "resize viewport"}.get(
            str(kind), f"tab {word}".strip()
        )
    if event_type == "pointer":
        return "move pointer"
    if event_type not in ("click", "input", "clipboard", "drag"):
        return None
    verb = "change field" if event_type == "input" else str(kind or event_type)
    target = props.get("target") or {}
    what = target.get("role") or target.get("tag")
    name = target.get("name")
    return " ".join(part for part in (verb, what, f'"{name}"' if name else None) if part)


def safe_client_event(
    event_type: str, event_name: str, properties: Any
) -> tuple[str, dict[str, Any] | None]:
    """Name and properties of a browser event, reduced to what may be stored."""
    props = _apply(_CLIENT, properties) or {}
    activity = _activity(event_type, props)
    if activity:
        props["activity"] = activity
    known = event_name in EVENT_NAMES or event_name in ELEMENT_NAMES
    return (event_name if known else event_type), props or None


def safe_server_properties(properties: Any) -> dict[str, Any] | None:
    return _apply(_SERVER, properties)


def safe_locale(value: str | None) -> str | None:
    return value if value and len(value) <= 16 and _LOCALE_RE.match(value) else None


def safe_tz(value: str | None) -> str | None:
    return value if value and len(value) <= 64 and _TZ_RE.match(value) else None


def safe_ua_class(value: str | None) -> str | None:
    return value if value in ("desktop", "tablet", "mobile") else None


def safe_viewport(value: int | None) -> int | None:
    return value if value is not None and 0 <= value <= 100_000 else None
