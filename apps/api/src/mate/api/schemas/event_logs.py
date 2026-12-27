"""Pydantic v2 schemas for the /event-logs API surface.

Mirrors INSTRUCTIONS.md §6 and §3.2 - `id` is a UUID v7 string, status is one
of {importing, processing, ready, failed}.
"""

from __future__ import annotations

from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from mate.api.schemas.common import UtcDateTime

# `importing` = parsing the source; `processing` = parsed, modules precomputing
# (the log is disabled until they finish); `ready` = openable; `failed` = error.
EventLogStatus = Literal["importing", "processing", "ready", "failed"]
SourceFormat = Literal["xes", "xes.gz", "csv", "xml", "json", "ocel"]
# The single case-centric vs object-centric isolation switch. A log is exactly
# one model; the two code paths never mix.
LogModel = Literal["case_centric", "object_centric"]


class CsvColumnMapping(BaseModel):
    """Mapping from CSV columns to canonical event log fields. The frontend
    column-mapping wizard (phase 7) submits this alongside the upload; for now
    it is also accepted directly via the API.
    """

    case_id: str
    activity: str
    timestamp: str
    end_timestamp: str | None = None
    resource: str | None = None
    cost: str | None = None
    delimiter: str | None = ","
    timestamp_format: str | None = None
    # For dates like 03/04/2026: whether the day comes first. None: found from the values.
    day_first: bool | None = None
    extra: dict[str, str] = Field(default_factory=dict)


class XmlColumnMapping(BaseModel):
    """Mapping from XML element / attribute names to canonical event log fields.

    Generic XML logs flatten a repeating *event element* into a row; each
    event's attributes and direct child elements form the field bag. The
    frontend probes the file to surface candidate fields, then submits this
    mapping alongside the upload.
    """

    event_element: str
    case_id: str
    activity: str
    timestamp: str
    end_timestamp: str | None = None
    resource: str | None = None
    cost: str | None = None
    timestamp_format: str | None = None
    # For dates like 03/04/2026: whether the day comes first. None: found from the values.
    day_first: bool | None = None
    extra: dict[str, str] = Field(default_factory=dict)


class JsonColumnMapping(BaseModel):
    """Mapping from JSON record fields to canonical event log fields.

    Generic (case-centric) JSON logs are a list of event records, each a flat
    bag of scalar fields. ``event_path`` names the object key the array lives
    under (``None`` for a top-level array). The frontend probes the file to
    surface candidate fields, then submits this mapping alongside the upload.
    """

    event_path: str | None = None
    case_id: str
    activity: str
    timestamp: str
    end_timestamp: str | None = None
    resource: str | None = None
    cost: str | None = None
    timestamp_format: str | None = None
    # For dates like 03/04/2026: whether the day comes first. None: found from the values.
    day_first: bool | None = None
    extra: dict[str, str] = Field(default_factory=dict)


class XmlProbeField(BaseModel):
    """A field discovered in a probed XML / JSON file."""

    name: str
    coverage: float
    samples: list[str] = Field(default_factory=list)


class XmlProbeResponse(BaseModel):
    # "ocel": the file is object-centric and auto-routes server-side - the
    # frontend skips the mapping wizard, same as for "xes".
    format_hint: Literal["generic", "xes", "ocel"] = "generic"
    event_element: str | None = None
    events_sampled: int = 0
    fields: list[XmlProbeField] = Field(default_factory=list)
    auto_mapping: XmlColumnMapping | None = None


class JsonProbeResponse(BaseModel):
    format_hint: Literal["generic", "ocel"] = "generic"
    event_path: str | None = None
    events_sampled: int = 0
    fields: list[XmlProbeField] = Field(default_factory=list)
    auto_mapping: JsonColumnMapping | None = None


class ProbeColumn(BaseModel):
    """One source column of a staged upload, as the mapping wizard sees it."""

    name: str
    # Fraction of sampled rows where the column carries a non-empty value.
    coverage: float
    samples: list[str] = Field(default_factory=list)
    # Set if the column holds dates: the first sample as the import will read it.
    first_date: str | None = None
    # The values do not tell whether 03/04 is in March or in April.
    date_order_ambiguous: bool = False
    # False if every date is at midnight: steps of one day keep the order of the file.
    has_time: bool = True


class LogProbeResponse(BaseModel):
    """Result of `POST /event-logs/stage` - drives the import wizard.

    The upload is already on the server at this point (referenced by
    ``staging_token``); the client shows ``columns`` + ``roles`` + ``quality``
    for confirmation and then posts the token back to `POST /event-logs`.
    """

    # Tells this apart from an `ArchiveProbeResponse` from the same endpoint.
    kind: Literal["log"] = "log"
    staging_token: str
    # The *sniffed* format, not the extension: a .json that turned out to be
    # OCEL arrives here as "ocel".
    source_format: str
    log_model: LogModel = "case_centric"
    # False for object-centric logs, whose schema the OCEL parser owns.
    needs_mapping: bool = True
    columns: list[ProbeColumn] = Field(default_factory=list)
    # role → source column, from the same resolver the import job uses.
    roles: dict[str, str] = Field(default_factory=dict)
    # role → "user" | "exact" | "fuzzy" | "fallback"; the UI's confidence chip.
    quality: dict[str, str] = Field(default_factory=dict)
    events_sampled: int = 0
    size_bytes: int = 0
    filename: str | None = None
    delimiter: str | None = None
    event_element: str | None = None
    event_path: str | None = None
    # Text encoding of a CSV file, and whether that had to be guessed.
    encoding: str | None = None
    encoding_guessed: bool = False
    # Lines above the header that are left out: a report title, "sep=;".
    lines_above_header: int = 0


class ArchiveMember(BaseModel):
    """One file inside an uploaded archive, as the import wizard lists it."""

    # Name inside the archive - what `POST .../extract` takes back.
    path: str
    name: str
    # Unpacked size, as the archive declares it (enforced on extraction).
    size_bytes: int
    # Packed size; zip only (a tar is compressed as a whole).
    compressed_bytes: int | None = None
    # Coarse format from the file name; None when it isn't an event log.
    format: str | None = None
    importable: bool
    # Why it can't be imported, for the greyed-out row.
    reason: str | None = None
    # Refused by a zip-bomb guard (too large, implausible ratio), not for
    # being the wrong kind of file.
    unsafe: bool = False


class ArchiveProbeResponse(BaseModel):
    """`POST /event-logs/stage` for an archive that holds several event logs.

    Nothing is unpacked yet. The client picks members and stages each one with
    `POST /event-logs/stage/{staging_token}/extract`, which answers with the
    usual `LogProbeResponse` for that member.
    """

    kind: Literal["archive"] = "archive"
    staging_token: str
    filename: str
    size_bytes: int
    # "zip", "tar", "tar.gz", "tar.bz2" or "tar.xz".
    archive_format: str
    # Archive order; folders and OS junk (__MACOSX, dotfiles) left out.
    members: list[ArchiveMember]
    # What the members may unpack to, all of them together.
    limit_bytes: int


StageResponse = Annotated[LogProbeResponse | ArchiveProbeResponse, Field(discriminator="kind")]


class ExtractMemberRequest(BaseModel):
    member: str = Field(min_length=1, max_length=4096)


class ImportPayload(BaseModel):
    """Optional metadata sent alongside a multipart upload (form-encoded JSON)."""

    name: str | None = None
    csv_mapping: CsvColumnMapping | None = None
    xml_mapping: XmlColumnMapping | None = None
    json_mapping: JsonColumnMapping | None = None


class EventLogCreateResponse(BaseModel):
    log_id: str
    job_id: str


class SourceDataset(BaseModel):
    """The dataset a log was copied from ("Use this dataset"); live values when
    the dataset is readable, the use-time snapshot otherwise."""

    dataset_id: str
    slug: str
    title: str
    revision: int
    license_id: str
    license_name: str | None = None
    license_url: str | None = None
    citation: str | None = None
    publisher_name: str | None = None
    publisher_url: str | None = None
    status: Literal["active", "disabled", "purged"]
    disabled_reason: str | None = None
    allow_external_ai: bool = True


class PublishedDatasetRef(BaseModel):
    """A dataset published from this log (shown to curators in its settings)."""

    slug: str
    title: str


class EventLogSummary(BaseModel):
    """Row shape for `GET /event-logs`."""

    model_config = ConfigDict(from_attributes=True)

    id: str
    name: str
    status: EventLogStatus | str
    source_format: str | None = None
    source_filename: str | None = None
    # Case-centric vs object-centric (OCEL). Drives the entire detail-page tab
    # set, header counts, and which API endpoints / modules apply.
    log_model: LogModel = "case_centric"
    events_count: int | None = None
    # Case-centric counts - NULL for object-centric logs.
    cases_count: int | None = None
    variants_count: int | None = None
    # Object-centric counts - NULL for case-centric logs.
    objects_count: int | None = None
    object_types_count: int | None = None
    relations_count: int | None = None
    date_min: UtcDateTime | None = None
    date_max: UtcDateTime | None = None
    error: str | None = None
    folder_id: str | None = None
    position: int = 0
    created_at: UtcDateTime
    imported_at: UtcDateTime | None = None
    last_edited_at: UtcDateTime | None = None
    # True when the importer had to guess a mandatory column - drives the
    # "review column mapping" warning in the process overview.
    mapping_needs_review: bool = False
    # Set when the log was copied from a published dataset (lineage + license).
    source_dataset: SourceDataset | None = None


class EventLogDetail(EventLogSummary):
    detected_schema: dict[str, Any] | None = None
    description: str | None = None
    column_overrides: dict[str, Any] | None = None
    active_filter: list[dict[str, Any]] | None = None
    # Resolved role → source-column mapping (case_id / activity / timestamp / …).
    column_roles: dict[str, Any] | None = None
    # Datasets published from this log - filled for curators only.
    published_datasets: list[PublishedDatasetRef] = Field(default_factory=list)


class RemapColumnRoles(BaseModel):
    """Manual column-role mapping submitted from a log's settings. Re-imports
    the log from its retained original with these roles forced. The three
    mandatory roles are required; the rest are optional."""

    case_id: str = Field(min_length=1)
    activity: str = Field(min_length=1)
    timestamp: str = Field(min_length=1)
    end_timestamp: str | None = None
    resource: str | None = None
    cost: str | None = None
    role: str | None = None
    lifecycle: str | None = None

    def as_roles(self) -> dict[str, str]:
        """role → source column. An empty string says that the log has no such column;
        a role that was not sent is guessed."""
        return {k: v for k, v in self.model_dump().items() if v is not None}


class EventLogUpdate(BaseModel):
    """Mutable fields on an existing log: display name, free-text notes,
    per-column display overrides (label / order / hidden, see Settings tab).
    """

    name: str | None = None
    description: str | None = None
    column_overrides: dict[str, Any] | None = None
    folder_id: str | None = Field(default=None, description="Pass null to move to root")
    position: int | None = None


# ── Folders ───────────────────────────────────────────────────────────────────


class FolderSummary(BaseModel):
    """Row shape for `GET /folders`."""

    model_config = ConfigDict(from_attributes=True)

    id: str
    name: str
    parent_id: str | None = None
    position: int = 0
    created_at: UtcDateTime


class FolderCreate(BaseModel):
    name: str = Field(min_length=1, max_length=255)
    parent_id: str | None = None


class FolderUpdate(BaseModel):
    name: str | None = None
    parent_id: str | None = Field(default=None, description="Pass null to move to root")
    position: int | None = None


class ReorderItem(BaseModel):
    """One entry in a bulk-reorder payload."""

    kind: Literal["folder", "log"]
    id: str
    parent_id: str | None = None  # parent folder for both folders and logs
    position: int


class ReorderRequest(BaseModel):
    items: list[ReorderItem]
