"""Generic (case-centric) JSON ingestion.

A plain ``.json`` upload that is *not* OCEL is treated as an ordinary event log:
a list of event records, each a flat bag of scalar fields. Two common shapes:

1. A top-level array::

       [{"case_id": "c-1", "activity": "register", "timestamp": "..."}, ...]

2. An object wrapping the array under a key (``events`` / ``cases`` / ``log`` /
   ``data`` / ``records``)::

       {"events": [{"case_id": "c-1", ...}, ...]}

This module probes the file (`probe_json`) and parses it (`parse_json`), mirroring
the generic-XML pipeline so the result slots into the shared normalise →
role-resolve path in ``dispatch``. OCEL-shaped JSON is detected upstream in
``detect`` and never reaches here; `probe_json` still reports it (``format_hint:
"ocel"``) so the frontend can skip the mapping wizard.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pandas as pd

from mate.api.ingest.detect import looks_like_ocel_json
from mate.api.ingest.text_format import detect_encoding
from mate.api.schemas.event_logs import JsonColumnMapping
from mate.sdk.ingest.frame import RowFrame
from mate.sdk.ingest.mapping import resolve_roles

# Object keys that, when present, are the most likely home of the event array.
_ARRAY_KEY_PREFERENCE = ("events", "event_log", "cases", "log", "records", "data", "items")

# bool is a subclass of int, so it's covered by this tuple.
_SCALAR = (str, int, float, bool)


_NO_RECORDS = (
    "The JSON file holds no list of events. Expected is a list of records such as "
    '[{"case": "1", "activity": "Order", "time": "2026-01-01T08:00:00"}, …], at the top or '
    'under a key such as "events".'
)


def _load(path: Path) -> Any:
    raw = path.read_bytes()
    try:
        return json.loads(raw)  # UTF-8, UTF-16 and UTF-32, with or without a mark
    except UnicodeDecodeError:
        encoding = detect_encoding(path)
        return json.loads(raw.decode(encoding.codec, "replace"))
    except json.JSONDecodeError as exc:
        if exc.msg == "Extra data":
            raise ValueError(
                f"The file holds several JSON documents, the second one starts in line {exc.lineno}. "
                "Export the events as one JSON list, or as CSV."
            ) from exc
        raise ValueError(
            f"The file is not valid JSON: {exc.msg} in line {exc.lineno}, column {exc.colno}. "
            "It may be cut off; export or download it again."
        ) from exc


def _locate_events(doc: Any, event_path: str | None) -> tuple[list[dict[str, Any]], str | None]:
    """Find the array of event records in a parsed JSON document.

    Returns ``(records, resolved_path)`` where ``resolved_path`` is the dict key
    the array was found under (``None`` for a top-level array). When
    ``event_path`` is given it's honoured outright.
    """
    if isinstance(doc, list):
        return [r for r in doc if isinstance(r, dict)], None
    if not isinstance(doc, dict):
        return [], None

    if event_path:
        value = doc.get(event_path)
        if isinstance(value, list):
            return [r for r in value if isinstance(r, dict)], event_path
        return [], event_path

    # Prefer conventionally-named keys, then fall back to the largest
    # list-of-dicts anywhere at the top level.
    candidates: list[tuple[str, list[dict[str, Any]]]] = []
    for key, value in doc.items():
        if isinstance(value, list):
            records = [r for r in value if isinstance(r, dict)]
            if records:
                candidates.append((key, records))
    if not candidates:
        return [], None
    for preferred in _ARRAY_KEY_PREFERENCE:
        for key, records in candidates:
            if key.lower() == preferred:
                return records, key
    best = max(candidates, key=lambda kv: len(kv[1]))
    return best[1], best[0]


def _record_fields(record: dict[str, Any]) -> dict[str, str]:
    """Flatten one event record into ``{field: value}``, keeping scalar fields
    only (nested objects / arrays are dropped, mirroring the XML leaf rule)."""
    out: dict[str, str] = {}
    for key, value in record.items():
        if value is None:
            continue
        if isinstance(value, _SCALAR):
            out[str(key)] = str(value)
    return out


def sample_json_events(
    path: Path, *, max_events: int = 200
) -> tuple[list[dict[str, str]], str | None]:
    """Flatten the first ``max_events`` records into ``(records, event_path)``.

    Shared by :func:`probe_json` and the import wizard's probe, which needs the
    raw sample (not just per-field coverage) for the column-role heuristics.
    """
    doc = _load(path)
    records, resolved = _locate_events(doc, None)
    return [_record_fields(r) for r in records[:max_events]], resolved


def probe_json(path: Path, *, max_events: int = 200) -> dict[str, Any]:
    """Describe a JSON file for the mapping wizard.

    Shape mirrors `xml_parser.probe_xml`: ``format_hint`` is ``"ocel"`` (skip the
    wizard) or ``"generic"``; for generic logs ``event_path`` / ``fields`` drive
    the field picker.
    """
    if looks_like_ocel_json(path):
        return {"format_hint": "ocel", "event_path": None, "events_sampled": 0, "fields": []}

    records, resolved = sample_json_events(path, max_events=max_events)
    if not records:
        return {
            "format_hint": "generic",
            "event_path": resolved,
            "events_sampled": 0,
            "fields": [],
        }

    samples: dict[str, list[str]] = {}
    presence: dict[str, int] = {}
    for fields in records:
        for name, value in fields.items():
            presence[name] = presence.get(name, 0) + 1
            bucket = samples.setdefault(name, [])
            if len(bucket) < 3 and value not in bucket:
                bucket.append(value)
    seen = len(records)

    fields_summary = [
        {"name": name, "coverage": round(count / max(1, seen), 3), "samples": samples.get(name, [])}
        for name, count in sorted(presence.items(), key=lambda kv: kv[1], reverse=True)
    ]
    return {
        "format_hint": "generic",
        "event_path": resolved,
        "events_sampled": seen,
        "fields": fields_summary,
    }


def autodetect_mapping(probe: dict[str, Any]) -> JsonColumnMapping | None:
    """The mapping the field names suggest, if they name all three required roles."""
    fields = [f["name"] for f in probe.get("fields") or []]
    roles = resolve_roles(fields).roles
    if not {"case_id", "activity", "timestamp"} <= roles.keys():
        return None
    return JsonColumnMapping(
        event_path=probe.get("event_path"),
        case_id=roles["case_id"],
        activity=roles["activity"],
        timestamp=roles["timestamp"],
        end_timestamp=roles.get("end_timestamp"),
        resource=roles.get("resource"),
        cost=roles.get("cost"),
    )


def parse_json(
    path: Path,
    mapping: JsonColumnMapping | None,
) -> tuple[pd.DataFrame, dict[str, Any], JsonColumnMapping]:
    """Parse ``path`` into a frame with one row per event.

    Returns ``(frame, detected_schema, parser settings)``. Fields keep their names: what
    they mean is decided in ``normalise_events``.
    """
    records, resolved = _locate_events(_load(path), mapping.event_path if mapping else None)
    if not records:
        raise ValueError(_NO_RECORDS)
    effective = mapping or JsonColumnMapping(
        event_path=resolved, case_id="", activity="", timestamp=""
    )

    rows = RowFrame()
    seen_fields: set[str] = set()
    records.reverse()
    while records:  # each record is freed once its row is stored
        fields = _record_fields(records.pop())
        seen_fields.update(fields)
        row: dict[str, Any] = {}
        for src, value in fields.items():
            row[effective.extra.get(src, src)] = value
        rows.add(row)

    detected = {
        "json_event_path": resolved,
        "json_fields": sorted(seen_fields),
    }
    return rows.to_frame(), detected, effective


__all__ = ["autodetect_mapping", "parse_json", "probe_json", "sample_json_events"]
