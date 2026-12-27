"""The part of an import that needs time and memory: a source file becomes Parquet.

``build_log`` runs in a process of its own for all but small files (``dispatch.py``), so it
touches neither the database nor the event bus. It writes into a staging directory, which the
import job moves into place in one go: a cancelled or crashed import leaves the log as it was.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol

import pandas as pd

from mate.api.ingest.aggregation import compute_cases
from mate.api.ingest.compression import decompressed
from mate.api.ingest.csv_parser import parse_csv
from mate.api.ingest.json_parser import parse_json
from mate.api.ingest.ocel import parse_ocel
from mate.api.ingest.xml_parser import parse_xml
from mate.api.schemas.event_logs import (
    CsvColumnMapping,
    JsonColumnMapping,
    XmlColumnMapping,
)
from mate.sdk.ingest import MissingRolesError, normalise_events
from mate.sdk.ingest.mapping import ALL_ROLES
from mate.sdk.ingest.parquet_coerce import coerce_object_columns, normalize_timestamps
from mate.sdk.ingest.xes import parse_xes


class ProgressFn(Protocol):
    def __call__(self, count: int, stage: str = "parsing") -> None: ...


@dataclass(frozen=True)
class Source:
    """What to read and how; the fields of the job's payload."""

    path: Path
    source_format: str
    csv_mapping: dict[str, Any] | None = None
    xml_mapping: dict[str, Any] | None = None
    json_mapping: dict[str, Any] | None = None
    column_roles: dict[str, str] | None = None
    ocel_flavor: str = "json"


@dataclass(frozen=True)
class BuiltLog:
    """What the import job needs to know about the files that were written."""

    # File name relative to the log's directory, for each file in the staging directory.
    files: list[str]
    # Events in the source, before rows without a readable timestamp were dropped.
    source_events: int
    date_min: pd.Timestamp | None
    date_max: pd.Timestamp | None
    detected_schema: dict[str, Any]
    events_count: int
    cases_count: int | None = None
    variants_count: int | None = None
    mapping: dict[str, Any] | None = None
    column_roles: dict[str, str] | None = None
    needs_review: bool = False
    rows_dropped_invalid_timestamp: int = 0
    fixed_columns: list[str] = field(default_factory=list)
    # The counts of an object-centric log.
    stats: dict[str, Any] | None = None


def build_log(source: Source, staging: Path, on_progress: ProgressFn) -> BuiltLog:
    # Object-centric (OCEL) logs take a fully separate path: no case_id, no root
    # events.parquet/cases.parquet, no variants - they persist under ocel/ only.
    if source.source_format == "ocel":
        return _build_object_centric(source, staging, on_progress)
    return _build_case_centric(source, staging, on_progress)


def parse_case_centric(
    source_format: str,
    original_path: Path,
    csv_mapping_data: dict[str, Any] | None,
    xml_mapping_data: dict[str, Any] | None,
    json_mapping_data: dict[str, Any] | None,
    on_progress: Callable[[int], None] | None = None,
) -> tuple[pd.DataFrame, dict[str, Any], dict[str, Any] | None]:
    """Parse the staged upload into a frame with one row per event.

    The staged original may be compressed (gz / bz2 / xz / zip, possibly
    nested) - `decompressed` magic-sniffs the bytes and hands the parser a
    plain temp copy that lives only for the duration of the parse.

    ``on_progress`` is called with the running row count by the streaming
    parsers. CSV/JSON parse in one shot, so they stay
    silent and the "parsing" stage remains indeterminate for them.
    """
    with decompressed(original_path) as src:
        if source_format in {"xes", "xes.gz"}:
            df, detected = parse_xes(src, on_progress=on_progress)
            return df, detected, None
        if source_format == "csv":
            mapping = (
                CsvColumnMapping.model_validate(csv_mapping_data) if csv_mapping_data else None
            )
            df, detected, used = parse_csv(src, mapping)
            return df, detected, used.model_dump()
        if source_format == "xml":
            xml_mapping = (
                XmlColumnMapping.model_validate(xml_mapping_data) if xml_mapping_data else None
            )
            df, detected, used_xml = parse_xml(src, xml_mapping, on_progress=on_progress)
            return df, detected, used_xml.model_dump()
        if source_format == "json":
            json_mapping = (
                JsonColumnMapping.model_validate(json_mapping_data) if json_mapping_data else None
            )
            df, detected, used_json = parse_json(src, json_mapping)
            return df, detected, used_json.model_dump()
    raise ValueError(f"Source format {source_format!r} is not supported in v1.")


def _roles(
    columns: list[str], mapping: dict[str, Any] | None, column_roles: dict[str, str] | None
) -> dict[str, str]:
    """What the user chose. ``column_roles`` counts more than the format's mapping, but only
    for columns the file has: the settings of older logs name them after their roles."""
    chosen = {r: c for r, c in (mapping or {}).items() if r in ALL_ROLES and c in columns}
    for role, column in (column_roles or {}).items():
        if column in columns or column == "":
            chosen[role] = column
    return chosen


def _build_case_centric(source: Source, staging: Path, on_progress: ProgressFn) -> BuiltLog:
    df, detected, mapping = parse_case_centric(
        source.source_format,
        source.path,
        source.csv_mapping,
        source.xml_mapping,
        source.json_mapping,
        on_progress,
    )
    total = len(df)
    on_progress(total, "normalizing")
    if df.empty:
        raise ValueError("Source file contained zero events.")

    # Column roles, timestamps, ordering and dtypes are normalised by the SDK importer,
    # the same code `mate-module run` uses. Role resolution is best-effort: an imperfect
    # match is still applied but flags `needs_review`, and an explicit `column_roles`
    # override (from the settings re-map) wins outright.
    try:
        df, norm = normalise_events(
            df,
            _roles(list(df.columns), mapping, source.column_roles),
            timestamp_format=(mapping or {}).get("timestamp_format") or None,
            day_first=(mapping or {}).get("day_first"),
        )
    except MissingRolesError as exc:
        raise ValueError(
            f"{exc} Import the file again and choose them in the mapping step."
        ) from exc

    if df.empty:
        raise ValueError(
            "No event has both a case and a readable timestamp. "
            "Open the log's settings → Column roles to check the columns."
        )

    on_progress(total, "writing")
    df.to_parquet(staging / "events.parquet", index=False, engine="pyarrow", compression="zstd")
    cases_df = compute_cases(df)
    cases_df.to_parquet(
        staging / "cases.parquet", index=False, engine="pyarrow", compression="zstd"
    )

    return BuiltLog(
        files=["events.parquet", "cases.parquet"],
        source_events=total,
        events_count=len(df),
        cases_count=int(cases_df.shape[0]),
        variants_count=len(cases_df["variant_id"].unique()),
        date_min=_timestamp(df["timestamp"].min()),
        date_max=_timestamp(df["timestamp"].max()),
        mapping=mapping
        if mapping is None or detected.get("format_hint") == "xes"
        else mapping | _saved_roles(norm.column_roles),
        column_roles=norm.column_roles,
        needs_review=norm.needs_review,
        rows_dropped_invalid_timestamp=norm.rows_dropped_invalid_timestamp,
        fixed_columns=norm.fixed_columns,
        detected_schema={
            **detected,
            "columns": list(df.columns),
            "source_columns": norm.source_columns,
            "row_count": len(df),
            # Rows whose timestamp failed to parse are dropped, never silently.
            "rows_dropped_invalid_timestamp": norm.rows_dropped_invalid_timestamp,
            "rows_dropped_missing_case": norm.rows_dropped_missing_case,
            "events_without_activity": norm.events_without_activity,
            # How 03.04.2026 was read, and whether the values left it open.
            "day_first": norm.date_order.day_first if norm.date_order else None,
            "date_order_ambiguous": bool(norm.date_order and norm.date_order.ambiguous),
            "canonical_columns": sorted(norm.column_roles),
            "column_roles": norm.column_roles,
            # How each role was matched (user / exact / fuzzy / fallback) - the same
            # signal the import wizard shows as its confidence chip, kept so the
            # log's settings can render it after the fact.
            "column_role_quality": norm.column_role_quality,
            "mapping_needs_review": norm.needs_review,
        },
    )


def _saved_roles(roles: dict[str, str]) -> dict[str, str | None]:
    """The roles as the format's mapping stores them, so that a re-import reads the file alike."""
    fields = CsvColumnMapping.model_fields.keys() & set(ALL_ROLES)
    return {role: roles.get(role) for role in fields}


def _build_object_centric(source: Source, staging: Path, on_progress: ProgressFn) -> BuiltLog:
    """The four canonical tables of an object-centric log, under ``ocel/`` - deliberately NOT
    the case-centric events.parquet/cases.parquet (their absence is the isolation guard).

    ``ocel_flavor`` (``json`` / ``xml`` / ``sqlite``) selects the pm4py reader; it's
    content-detected at upload and recovered from meta.json on re-import.
    """
    with decompressed(source.path) as src:
        result = parse_ocel(src, flavor=source.ocel_flavor)
    total = result.stats["events_count"]
    on_progress(total, "normalizing")

    events = result.events
    objects = result.objects
    relations = result.relations
    o2o = result.o2o
    cols = result.columns

    # Parquet-safe dtype coercion for every frame. Identifier / type / activity /
    # qualifier columns are forced to string so all-digit oids aren't re-typed.
    coerce_object_columns(events, string_only={cols["event_id"], cols["event_activity"]})
    coerce_object_columns(objects, string_only={cols["object_id"], cols["object_type"]})
    coerce_object_columns(
        relations,
        string_only={
            cols["event_id"],
            cols["event_activity"],
            cols["object_id"],
            cols["object_type"],
            cols["qualifier"],
        },
    )
    coerce_object_columns(o2o, string_only=set(o2o.columns))

    # Timestamps → tz-naive UTC (mirrors the case-centric path).
    events = normalize_timestamps(events, cols["event_timestamp"])
    if cols["event_timestamp"] in relations.columns and not relations.empty:
        relations = normalize_timestamps(relations, cols["event_timestamp"])

    on_progress(total, "writing")
    (staging / "ocel").mkdir()
    tables = {"events": events, "objects": objects, "relations": relations, "o2o": o2o}
    for name, table in tables.items():
        table.to_parquet(
            staging / "ocel" / f"{name}.parquet",
            index=False,
            engine="pyarrow",
            compression="zstd",
        )

    times = events[cols["event_timestamp"]]
    return BuiltLog(
        files=[f"ocel/{name}.parquet" for name in tables],
        source_events=total,
        events_count=total,
        date_min=_timestamp(times.min()) if not events.empty else None,
        date_max=_timestamp(times.max()) if not events.empty else None,
        detected_schema=result.detected_schema,
        stats=result.stats,
    )


def _timestamp(value: Any) -> pd.Timestamp | None:
    return value if pd.notna(value) else None


__all__ = ["BuiltLog", "ProgressFn", "Source", "build_log", "parse_case_centric"]
