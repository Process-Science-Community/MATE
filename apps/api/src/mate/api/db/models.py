"""SQLAlchemy ORM models for the metadata SQLite database.

Schema follows INSTRUCTIONS.md §7.9.5 (Job model fields) and §3.3 (process logs
metadata). Module-related tables are scaffolded here even though they are
populated by phase 5 - the column shape is fixed in v1.
"""

from __future__ import annotations

import uuid
from datetime import UTC, date, datetime
from typing import Any, ClassVar

from sqlalchemy import (
    JSON,
    BigInteger,
    Boolean,
    CheckConstraint,
    Date,
    DateTime,
    Float,
    ForeignKey,
    Index,
    Integer,
    LargeBinary,
    SmallInteger,
    String,
    Text,
    UniqueConstraint,
    Uuid,
    false,
    text,
    true,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column


def _utcnow() -> datetime:
    return datetime.now(UTC).replace(tzinfo=None)


# HA schema type shorthands (01-foundation §3.6). JSONX is JSONB on Postgres;
# BIGID is a bigserial on Postgres and the rowid alias on SQLite (a SQLite
# BIGINT primary key is not a rowid and would not autoincrement).
JSONX = JSON().with_variant(JSONB(), "postgresql")
BIGID = BigInteger().with_variant(Integer(), "sqlite")


class Base(DeclarativeBase):
    type_annotation_map: ClassVar[dict[Any, Any]] = {dict[str, Any]: JSON}


class User(Base):
    """Local mirror of Keycloak users.

    Populated JIT on the first authenticated request from a new `sub`. The
    `id` column is the Keycloak `sub` claim (UUID) and the FK target for
    every per-user table below.
    """

    __tablename__ = "users"

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    email: Mapped[str | None] = mapped_column(String(320))
    preferred_username: Mapped[str | None] = mapped_column(String(255))
    name: Mapped[str | None] = mapped_column(String(255))
    created_at: Mapped[datetime] = mapped_column(DateTime, default=_utcnow, nullable=False)
    last_seen_at: Mapped[datetime] = mapped_column(
        DateTime, default=_utcnow, onupdate=_utcnow, nullable=False
    )


class Folder(Base):
    """Hierarchical folder for organising event logs on /processes.

    Folders can nest arbitrarily; `parent_id` is null for top-level folders.
    `position` orders siblings within the same parent (lower = first).
    """

    __tablename__ = "process_folders"

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    user_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    parent_id: Mapped[str | None] = mapped_column(
        String(36),
        ForeignKey("process_folders.id", ondelete="CASCADE"),
    )
    position: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=_utcnow, nullable=False)
    deleted_at: Mapped[datetime | None] = mapped_column(DateTime)

    __table_args__ = (Index("ix_process_folders_user_parent", "user_id", "parent_id"),)


class EventLog(Base):
    """A user-facing process log. The `id` is also the directory name in
    `data/users/{user_id}/event_logs/{id}/` and the URL identifier in
    `/processes/{logId}`.

    A log created from a published dataset ("Use this dataset") carries
    ``dataset_revision_id`` (lineage) and a ``license_snapshot`` of the dataset
    card at use time; see ``mate.api.hub``.
    """

    __tablename__ = "process_logs"

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    user_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    name: Mapped[str] = mapped_column(String(255), nullable=False)

    source_format: Mapped[str | None] = mapped_column(String(32))
    source_filename: Mapped[str | None] = mapped_column(String(512))

    # The log's data model - the single isolation switch between case-centric
    # (XES/CSV/XML → events.parquet keyed by case_id) and object-centric (OCEL →
    # ocel/*.parquet). A log is exactly one model; the two never mix. Defaults to
    # "case_centric" so every pre-OCEL row stays case-centric.
    log_model: Mapped[str] = mapped_column(
        String(16), default="case_centric", server_default="case_centric", nullable=False
    )

    status: Mapped[str] = mapped_column(String(16), default="importing", nullable=False)
    error: Mapped[str | None] = mapped_column(Text)

    # Legacy readiness gate (migration 0005). Module processing is lazy now: a log
    # is `ready` as soon as it is parsed and per-module state lives in
    # `log_module_runs`. Both columns are no longer written; they stay so old
    # rows and downgrades keep their shape.
    processing_import_job_id: Mapped[str | None] = mapped_column(String(36))
    expected_modules: Mapped[list[str] | None] = mapped_column(JSON)

    # Monotonic counter bumped every time the log's data changes (import, reimport,
    # remap, committed filter, cell edit). A `log_module_runs` row records the
    # revision it computed against, so "stale" is just `row.data_revision !=
    # log.data_revision`. See `mate.api.modules.processing`.
    data_revision: Mapped[int] = mapped_column(
        Integer, default=0, server_default="0", nullable=False
    )

    events_count: Mapped[int | None] = mapped_column(Integer)
    # Case-centric counts - left NULL for object-centric logs (their NULLness is
    # itself a tell that the case-centric path never ran).
    cases_count: Mapped[int | None] = mapped_column(Integer)
    variants_count: Mapped[int | None] = mapped_column(Integer)
    # Object-centric counts - left NULL for case-centric logs.
    objects_count: Mapped[int | None] = mapped_column(Integer)
    object_types_count: Mapped[int | None] = mapped_column(Integer)
    relations_count: Mapped[int | None] = mapped_column(Integer)
    date_min: Mapped[datetime | None] = mapped_column(DateTime)
    date_max: Mapped[datetime | None] = mapped_column(DateTime)

    detected_schema: Mapped[dict[str, Any] | None] = mapped_column(JSON)

    # Resolved canonical column mapping: role ("case_id"/"activity"/"timestamp"/
    # optional) → the source column it was taken from. Set by the importer and
    # editable from the log's settings ("Column roles"), which re-imports.
    column_roles: Mapped[dict[str, Any] | None] = mapped_column(JSON)
    # True when the importer had to *guess* one of the mandatory roles (a fuzzy
    # or type-based match, not an exact header). Surfaces a "review mapping"
    # warning in the process overview until the user confirms it in settings.
    mapping_needs_review: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)

    description: Mapped[str | None] = mapped_column(Text)
    column_overrides: Mapped[dict[str, Any] | None] = mapped_column(JSON)
    # Applied Events-tab filter: a JSON array of {field, op, value?} entries.
    # NULL/[] means the full dataset. Every non-editor consumer (Variants /
    # Activities / Data-quality and all modules) reads through this overlay.
    active_filter: Mapped[list[dict[str, Any]] | None] = mapped_column(JSON)

    folder_id: Mapped[str | None] = mapped_column(
        String(36),
        ForeignKey("process_folders.id", ondelete="SET NULL"),
    )
    position: Mapped[int] = mapped_column(Integer, default=0, nullable=False)

    created_at: Mapped[datetime] = mapped_column(DateTime, default=_utcnow, nullable=False)
    imported_at: Mapped[datetime | None] = mapped_column(DateTime)
    last_edited_at: Mapped[datetime | None] = mapped_column(DateTime)
    deleted_at: Mapped[datetime | None] = mapped_column(DateTime)

    # Dataset lineage (mate.api.hub). Set only on a log created by "Use this
    # dataset"; revisions are never deleted (purge only stamps purged_at), so the
    # SET NULL is a safety net, not a code path.
    dataset_revision_id: Mapped[str | None] = mapped_column(
        String(36),
        ForeignKey(
            "hub_dataset_revisions.id",
            name="fk_process_logs_dataset_revision",
            ondelete="SET NULL",
        ),
    )
    # The dataset card (license, citation, publisher, allow_external_ai) as it
    # was when the copy was made. Shown when the dataset row is unreadable; the
    # live values win otherwise.
    license_snapshot: Mapped[dict[str, Any] | None] = mapped_column(JSON)

    __table_args__ = (
        Index("ix_process_logs_user_status", "user_id", "status"),
        Index("ix_process_logs_user_created_at", "user_id", "created_at"),
        Index("ix_process_logs_user_folder_id", "user_id", "folder_id"),
        Index("ix_process_logs_user_dataset_revision", "user_id", "dataset_revision_id"),
    )


class WatchedFolder(Base):
    """A persistent import *source* - a storage location scanned over time.

    Unlike the one-shot upload paths, a watched folder points at a location in
    the active storage backend (an S3 key prefix in S3 mode, a filesystem path in
    local mode) that an external pipeline fills. Mate lists it on a cadence and
    imports any new/changed file through the normal `event_log.import` job,
    landing the result in `dest_folder_id`. Source files are never moved or
    deleted; the `watched_folder_files` ledger records what has been imported so
    a file isn't re-imported unless its fingerprint changes.
    """

    __tablename__ = "watched_folders"

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    user_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    name: Mapped[str] = mapped_column(String(255), nullable=False)

    # `/processes` folder imported logs land in (created at watch creation).
    dest_folder_id: Mapped[str | None] = mapped_column(
        String(36), ForeignKey("process_folders.id", ondelete="SET NULL")
    )

    # Location to scan, interpreted against the active backend. Empty/managed
    # defaults to `users/{user_id}/watched/{id}`; an S3 prefix or filesystem path
    # otherwise. Used literally (no admin-prefix prepended) so a watch can point
    # at an existing location an upstream pipeline already writes to.
    source_path: Mapped[str] = mapped_column(String(1024), default="", nullable=False)

    # Scan cadence: "manual" (only via /scan), "interval" (every
    # interval_seconds), "continuous" (a fixed fast cadence). Only the latter two
    # are picked up by the background poller.
    mode: Mapped[str] = mapped_column(
        String(16), default="manual", server_default="manual", nullable=False
    )
    interval_seconds: Mapped[int | None] = mapped_column(Integer)

    # "active" | "paused" | "error". Paused watches are skipped by the poller but
    # can still be scanned manually.
    status: Mapped[str] = mapped_column(
        String(16), default="active", server_default="active", nullable=False
    )
    last_scanned_at: Mapped[datetime | None] = mapped_column(DateTime)
    last_error: Mapped[str | None] = mapped_column(Text)

    # Optional column mapping forced on every imported file (unattended imports
    # can't show the wizard). NULL ⇒ rely on the importer's autodetect.
    default_mapping: Mapped[dict[str, Any] | None] = mapped_column(JSON)

    created_at: Mapped[datetime] = mapped_column(DateTime, default=_utcnow, nullable=False)
    deleted_at: Mapped[datetime | None] = mapped_column(DateTime)

    # Per-watch scan claim across pods (04 §3.10): the instance that owns the
    # current scan and until when (DB clock). An expired claim can be re-taken.
    scan_claimed_by: Mapped[str | None] = mapped_column(String(64))
    scan_claimed_until: Mapped[datetime | None] = mapped_column(DateTime)

    __table_args__ = (Index("ix_watched_folders_user_status", "user_id", "status"),)


class WatchedFolderFile(Base):
    """Dedup ledger: one row per source file a watched folder has seen.

    The fingerprint (size + etag for S3 / mtime for local) lets a scan skip files
    already imported and re-import only when a file changes. Never deleted.
    """

    __tablename__ = "watched_folder_files"

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    watch_id: Mapped[str] = mapped_column(
        String(36),
        ForeignKey("watched_folders.id", ondelete="CASCADE"),
        nullable=False,
    )
    source_name: Mapped[str] = mapped_column(String(1024), nullable=False)
    size: Mapped[int | None] = mapped_column(Integer)
    etag: Mapped[str | None] = mapped_column(String(255))
    mtime: Mapped[float | None] = mapped_column(Float)

    log_id: Mapped[str | None] = mapped_column(
        String(36), ForeignKey("process_logs.id", ondelete="SET NULL")
    )
    status: Mapped[str] = mapped_column(String(16), default="imported", nullable=False)
    error: Mapped[str | None] = mapped_column(Text)
    imported_at: Mapped[datetime] = mapped_column(DateTime, default=_utcnow, nullable=False)

    __table_args__ = (
        Index("ix_watched_folder_files_watch_name", "watch_id", "source_name", unique=True),
    )


class Job(Base):
    """Persisted job - see §7.9.5 / §8.

    The drawer / dock / toasts in the frontend (phase 4 and beyond) read from
    this table; for phase 3 only `import` jobs are produced.
    """

    __tablename__ = "jobs"

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    user_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    type: Mapped[str] = mapped_column(String(64), nullable=False)

    title: Mapped[str] = mapped_column(String(255), nullable=False)
    subtitle: Mapped[str | None] = mapped_column(String(255))
    module_id: Mapped[str | None] = mapped_column(String(64))

    payload_json: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict, nullable=False)

    status: Mapped[str] = mapped_column(String(16), default="queued", nullable=False)
    progress_current: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    progress_total: Mapped[int | None] = mapped_column(Integer)
    stage: Mapped[str | None] = mapped_column(String(64))
    message: Mapped[str | None] = mapped_column(Text)
    error: Mapped[str | None] = mapped_column(Text)

    rate: Mapped[float | None] = mapped_column()
    eta_seconds: Mapped[float | None] = mapped_column()
    priority: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    parent_job_id: Mapped[str | None] = mapped_column(
        String(36), ForeignKey("jobs.id", ondelete="SET NULL")
    )

    created_at: Mapped[datetime] = mapped_column(DateTime, default=_utcnow, nullable=False)
    started_at: Mapped[datetime | None] = mapped_column(DateTime)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime)

    # --- HA claim queue (02 §3.2, schema 01 §3.6 a). Every timestamp below is
    # written from the DB clock (`db_utcnow`), never a pod clock.
    # The log this job works on (no FK: a job outlives its log).
    log_id: Mapped[str | None] = mapped_column(String(36))
    # instance_id() of the current/last claimer (= job_workers.id).
    worker_id: Mapped[str | None] = mapped_column(String(64))
    # Fencing token: +1 on every claim, never decremented. Every owner write
    # carries `WHERE worker_id = :me AND attempt = :attempt`.
    attempt: Mapped[int] = mapped_column(Integer, server_default="0", nullable=False)
    max_attempts: Mapped[int] = mapped_column(Integer, server_default="1", nullable=False)
    # Claims given back because the job's run scope was busy on the claiming pod
    # (`queue.requeue_scope_busy`). Not executions: crash budgets compare
    # `attempt - deferrals`.
    deferrals: Mapped[int] = mapped_column(Integer, server_default="0", nullable=False)
    resumable: Mapped[bool] = mapped_column(Boolean, server_default=false(), nullable=False)
    run_after: Mapped[datetime | None] = mapped_column(DateTime)
    lease_expires_at: Mapped[datetime | None] = mapped_column(DateTime)
    heartbeat_at: Mapped[datetime | None] = mapped_column(DateTime)
    deadline_at: Mapped[datetime | None] = mapped_column(DateTime)
    cancel_requested_at: Mapped[datetime | None] = mapped_column(DateTime)
    # 'cancel' | 'kill' (kill wins)
    cancel_mode: Mapped[str | None] = mapped_column(String(8))
    settle_claimed_at: Mapped[datetime | None] = mapped_column(DateTime)
    settled_at: Mapped[datetime | None] = mapped_column(DateTime)
    log_lines_dropped: Mapped[int] = mapped_column(Integer, server_default="0", nullable=False)

    __table_args__ = (
        Index("ix_jobs_user_status", "user_id", "status"),
        Index("ix_jobs_user_type", "user_id", "type"),
        Index("ix_jobs_user_module", "user_id", "module_id"),
        Index("ix_jobs_user_created_at", "user_id", "created_at"),
    )


# Partial indexes of the claim queue (01 §3.6 a). `lease_expires_at` and
# `heartbeat_at` are deliberately in no index, so the 10 s heartbeat UPDATE stays HOT.
_JOB_TERMINAL = ("completed", "failed", "cancelled")
Index(
    "ix_jobs_claimable",
    Job.priority.desc(),
    Job.created_at,
    Job.id,
    postgresql_where=Job.status == "queued",
    sqlite_where=Job.status == "queued",
)
Index(
    "ix_jobs_worker",
    Job.worker_id,
    postgresql_where=Job.status == "running",
    sqlite_where=Job.status == "running",
)
Index(
    "ix_jobs_log_active",
    Job.log_id,
    postgresql_where=Job.status.in_(("queued", "running")),
    sqlite_where=Job.status.in_(("queued", "running")),
)
Index(
    "ix_jobs_unsettled",
    Job.finished_at,
    postgresql_where=(Job.settled_at.is_(None)) & Job.status.in_(_JOB_TERMINAL),
    sqlite_where=(Job.settled_at.is_(None)) & Job.status.in_(_JOB_TERMINAL),
)


class ModuleConfig(Base):
    """Per-module per-user configuration - populated by Settings → Modules."""

    __tablename__ = "module_configs"

    user_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("users.id", ondelete="CASCADE"), primary_key=True
    )
    module_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    config_json: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict, nullable=False)
    enabled: Mapped[bool] = mapped_column(default=True, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, default=_utcnow, onupdate=_utcnow, nullable=False
    )


class ModuleInstall(Base):
    """Per-user record of which modules a user has installed / made available.

    Module *code* lives once on shared disk (``modules/<id>/``) and is loaded
    once into the process - true per-user code isolation is out of scope. This
    table reference-counts *ownership* so listing, availability, and deletion
    are per-user: a user only sees and can manage modules they installed, and
    the on-disk artifact is removed only when its last owner uninstalls it.
    """

    __tablename__ = "module_installs"

    user_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("users.id", ondelete="CASCADE"), primary_key=True
    )
    module_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    source: Mapped[str | None] = mapped_column(String(16))
    installed_at: Mapped[datetime] = mapped_column(DateTime, default=_utcnow, nullable=False)

    __table_args__ = (Index("ix_module_installs_module_id", "module_id"),)


class ModuleLayout(Base):
    """Per-user, per-(log, module) widget layout."""

    __tablename__ = "module_layouts"

    user_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("users.id", ondelete="CASCADE"), primary_key=True
    )
    log_id: Mapped[str] = mapped_column(
        String(36),
        ForeignKey("process_logs.id", ondelete="CASCADE"),
        primary_key=True,
    )
    module_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    layout_json: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, default=_utcnow, onupdate=_utcnow, nullable=False
    )


class LogModuleRun(Base):
    """Per-(log, module) precompute state - the lazy-processing ledger.

    One row per module that has ever been asked to compute for a log. ``status``
    is the state *for the data revision recorded on the row*; ``stale`` and
    ``idle`` are derived at read time (``mate.api.modules.processing``) by
    comparing ``data_revision`` / ``module_version`` against the log and module,
    or by the row's absence. ``job_id`` is the latest precompute ``Job`` for the
    row (``None`` while a chained module waits on its upstream); terminal-job
    events are matched back to the row through it.
    """

    __tablename__ = "log_module_runs"

    log_id: Mapped[str] = mapped_column(
        String(36),
        ForeignKey("process_logs.id", ondelete="CASCADE"),
        primary_key=True,
    )
    module_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    user_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    # queued | running | ready | failed | cancelled
    status: Mapped[str] = mapped_column(String(16), default="queued", nullable=False)
    job_id: Mapped[str | None] = mapped_column(String(36))
    data_revision: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    # NULL = unknown (a backfilled row), treated as matching the loaded version.
    module_version: Mapped[str | None] = mapped_column(String(64))
    error: Mapped[str | None] = mapped_column(Text)
    requested_at: Mapped[datetime] = mapped_column(DateTime, default=_utcnow, nullable=False)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime)
    # CAS token: +1 on every write (02 §3.7).
    row_version: Mapped[int] = mapped_column(Integer, server_default="0", nullable=False)
    # While parked (``job_id`` NULL): an earlier job of this run that was cancelled
    # but may still be running; the release waits for it before clearing the cache.
    superseded_job_id: Mapped[str | None] = mapped_column(String(36))

    __table_args__ = (
        Index("ix_log_module_runs_job_id", "job_id"),
        Index("ix_log_module_runs_user_module", "user_id", "module_id"),
    )


class UserSetting(Base):
    """Free-form per-user key/value settings (Settings → General, AI, Privacy)."""

    __tablename__ = "user_settings"

    user_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("users.id", ondelete="CASCADE"), primary_key=True
    )
    key: Mapped[str] = mapped_column(String(128), primary_key=True)
    value_json: Mapped[dict[str, Any] | list[Any] | str | int | float | bool | None] = (
        mapped_column(JSON)
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, default=_utcnow, onupdate=_utcnow, nullable=False
    )


class SystemSetting(Base):
    """Free-form *system-wide* key/value settings - the singleton analogue of
    :class:`UserSetting`.

    Unlike per-user settings these apply platform-wide and are admin-controlled
    (e.g. job-runtime worker concurrency, surfaced at Settings → General → Jobs
    and persisted so a live change survives a restart). Keyed by a plain string;
    the value is whatever JSON the setting needs.
    """

    __tablename__ = "system_settings"

    key: Mapped[str] = mapped_column(String(128), primary_key=True)
    value_json: Mapped[dict[str, Any] | list[Any] | str | int | float | bool | None] = (
        mapped_column(JSON)
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, default=_utcnow, onupdate=_utcnow, nullable=False
    )


class ControlPolicy(Base):
    """Admin-vs-user control policy for a single server-side setting or module.

    The generic backbone of the admin control framework: every controllable
    thing (a server-side setting like ``ai.config``, or an installed module's
    config) has one row keyed by ``(scope, key)``. ``control_mode="user"`` (the
    default) means each user owns their own value as before; ``"admin"`` means
    the single ``admin_value_json`` here is the shared value used for *all*
    users, who then see a read-only "controlled by your administrator" state.

    A ``None`` ``admin_value_json`` under ``control_mode="admin"`` means
    "controlled, but the admin hasn't entered a value yet". Resolved at the
    existing per-user read chokepoints via ``mate.api.policy.resolve``. Secrets
    (e.g. AI API keys) live inside ``admin_value_json`` and are never serialized
    back out - the routes mask them, exactly like the per-user path.
    """

    __tablename__ = "control_policies"

    scope: Mapped[str] = mapped_column(String(16), primary_key=True)
    key: Mapped[str] = mapped_column(String(160), primary_key=True)
    control_mode: Mapped[str] = mapped_column(
        String(8), default="user", server_default="user", nullable=False
    )
    admin_value_json: Mapped[dict[str, Any] | list[Any] | str | int | float | bool | None] = (
        mapped_column(JSON)
    )
    updated_by: Mapped[str | None] = mapped_column(
        String(36), ForeignKey("users.id", ondelete="SET NULL")
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, default=_utcnow, onupdate=_utcnow, nullable=False
    )

    __table_args__ = (Index("ix_control_policies_scope", "scope"),)


class EventEdit(Base):
    """Audit trail for manual cell edits made via the Events tab.

    Each row records one field change. We never delete rows from this table -
    Settings → Edit history surfaces the most recent N for a given log.
    """

    __tablename__ = "event_edits"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    user_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    log_id: Mapped[str] = mapped_column(
        String(36),
        ForeignKey("process_logs.id", ondelete="CASCADE"),
        nullable=False,
    )
    row_index: Mapped[int] = mapped_column(Integer, nullable=False)
    field: Mapped[str] = mapped_column(String(128), nullable=False)
    old_value_json: Mapped[Any | None] = mapped_column(JSON)
    new_value_json: Mapped[Any | None] = mapped_column(JSON)
    edited_at: Mapped[datetime] = mapped_column(DateTime, default=_utcnow, nullable=False)

    __table_args__ = (Index("ix_event_edits_user_log_edited_at", "user_id", "log_id", "edited_at"),)


class AnalyticsSession(Base):
    """Aggregate row per browser session - one per visit/idle-timeout window.

    Updated via UPSERT on each ingested batch so `GET /analytics/summary` can
    answer "sessions in the last 30 days" without scanning the events table.
    """

    __tablename__ = "analytics_sessions"

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    user_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    anon_user_id: Mapped[str] = mapped_column(String(36), nullable=False)
    started_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    last_seen_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    entry_path: Mapped[str | None] = mapped_column(String(512))
    event_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False)

    __table_args__ = (
        Index("ix_analytics_sessions_user_anon", "user_id", "anon_user_id"),
        Index("ix_analytics_sessions_user_last_seen", "user_id", "last_seen_at"),
    )


class AnalyticsEvent(Base):
    """Append-only behaviour-tracking event row.

    Capture is gated by the ``analytics.config`` UserSetting on both client
    and server. No PII is stored - see ``routes/analytics.py`` for the
    server-side enabled-gate and the explicit "never capture" list in the
    Privacy settings copy.
    """

    __tablename__ = "analytics_events"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    user_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    session_id: Mapped[str] = mapped_column(String(36), nullable=False)
    anon_user_id: Mapped[str] = mapped_column(String(36), nullable=False)
    # "client" for browser-emitted events (clicks, page views, web-vitals);
    # "server" for backend-emitted ones (business-op timings, job outcomes).
    source: Mapped[str] = mapped_column(
        String(16), default="client", server_default="client", nullable=False
    )
    event_type: Mapped[str] = mapped_column(String(32), nullable=False)
    event_name: Mapped[str] = mapped_column(String(128), nullable=False)
    # Wall-clock duration in ms for timed server events (request handling, job
    # runtime). Null for instantaneous client events.
    duration_ms: Mapped[int | None] = mapped_column(Integer)
    path: Mapped[str | None] = mapped_column(String(512))
    referrer: Mapped[str | None] = mapped_column(String(512))
    properties: Mapped[dict[str, Any] | None] = mapped_column(JSON)
    viewport_w: Mapped[int | None] = mapped_column(Integer)
    viewport_h: Mapped[int | None] = mapped_column(Integer)
    ua_class: Mapped[str | None] = mapped_column(String(32))
    locale: Mapped[str | None] = mapped_column(String(16))
    tz: Mapped[str | None] = mapped_column(String(64))
    occurred_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    server_received_at: Mapped[datetime] = mapped_column(DateTime, default=_utcnow, nullable=False)

    __table_args__ = (
        Index("ix_analytics_events_user_session", "user_id", "session_id", "occurred_at"),
        Index("ix_analytics_events_user_type_name", "user_id", "event_type", "event_name"),
        Index("ix_analytics_events_user_occurred", "user_id", "occurred_at"),
        # Cross-user (no leading user_id) - serve the admin behaviour-export
        # filters in routes/admin.py (Alembic 0004).
        Index("ix_analytics_events_occurred", "occurred_at"),
        Index("ix_analytics_events_type_occurred", "event_type", "occurred_at"),
    )


class AnalyticsObject(Base):
    """Registry row for one OCEL object observed in a user's UI log.

    Implements the object side of the Abb & Rehse reference data model for
    process-related UI logs (Information Systems 124 (2024) 102386): UI
    elements, UI groups, applications, systems, users, tasks - plus platform
    resources (logs, dashboards, modules, jobs) for server-side events. The
    ``object_id`` embeds its type as a prefix (``elem:``/``group:``/``app:``/
    ``system:``/``user:``/``task:``/``job:``/...) and is a stable digest so the
    same on-screen element upserts into the same row across sessions. ``attrs``
    carries the OCEL object attributes (tag, role, label, selector, ...).
    """

    __tablename__ = "analytics_objects"

    user_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("users.id", ondelete="CASCADE"), primary_key=True
    )
    object_id: Mapped[str] = mapped_column(String(128), primary_key=True)
    object_type: Mapped[str] = mapped_column(String(32), nullable=False)
    attrs: Mapped[dict[str, Any] | None] = mapped_column(JSON)
    first_seen_at: Mapped[datetime] = mapped_column(DateTime, default=_utcnow, nullable=False)
    last_seen_at: Mapped[datetime] = mapped_column(DateTime, default=_utcnow, nullable=False)

    __table_args__ = (Index("ix_analytics_objects_user_type", "user_id", "object_type"),)


class AnalyticsObjectRelation(Base):
    """Static object-to-object relation (OCEL O2O), e.g. ``part_of`` chains.

    Mirrors the paper's UI hierarchy: element part_of group, group part_of
    group/application, application part_of system. Rows are naturally
    idempotent - the full tuple is the primary key and ingest upserts with
    ON CONFLICT DO NOTHING.
    """

    __tablename__ = "analytics_object_relations"

    user_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("users.id", ondelete="CASCADE"), primary_key=True
    )
    src_object_id: Mapped[str] = mapped_column(String(128), primary_key=True)
    tgt_object_id: Mapped[str] = mapped_column(String(128), primary_key=True)
    qualifier: Mapped[str] = mapped_column(String(64), primary_key=True)

    __table_args__ = (Index("ix_analytics_object_relations_user_src", "user_id", "src_object_id"),)


class AnalyticsEventObject(Base):
    """Event-to-object relation (OCEL E2O) with a qualifier.

    Written at ingest alongside the event rows; cascades away with its event.
    ``user_id`` is denormalised (no FK - the event FK already cascades on user
    deletion) so admin exports can filter without joining through events.
    """

    __tablename__ = "analytics_event_objects"

    event_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("analytics_events.id", ondelete="CASCADE"), primary_key=True
    )
    object_id: Mapped[str] = mapped_column(String(128), primary_key=True)
    qualifier: Mapped[str] = mapped_column(String(64), primary_key=True)
    user_id: Mapped[str] = mapped_column(String(36), nullable=False)

    __table_args__ = (Index("ix_analytics_event_objects_user_object", "user_id", "object_id"),)


class Dashboard(Base):
    """A user-built dashboard: a grid of cards drawn from any installed module.

    A dashboard binds to a single event log (`event_log_id`); every card on it
    renders against that log. `layout_json` holds the full board state - the
    placed cards and their react-grid-layout geometry - as::

        {"items": [{"i": "<uuid>", "module_id": "...", "widget_id": "...",
                    "title": "...", "x": 0, "y": 0, "w": 6, "h": 8,
                    "config": {}}]}

    Storing cards + geometry in one blob keeps a save atomic and makes the
    export/import payload a straight passthrough. The bound log is nulled (not
    cascade-deleted) when the log goes away so the board survives as a shell.
    """

    __tablename__ = "dashboards"

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    user_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    description: Mapped[str | None] = mapped_column(Text)
    event_log_id: Mapped[str | None] = mapped_column(
        String(36), ForeignKey("process_logs.id", ondelete="SET NULL")
    )
    # The board's data model, fixed at creation. Mirrors `process_logs.log_model`
    # ("case_centric" | "object_centric"): the palette only offers cards whose
    # widgets declare this model, and the log picker only lists matching logs.
    log_model: Mapped[str] = mapped_column(
        String(16), default="case_centric", server_default="case_centric", nullable=False
    )
    layout_json: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict, nullable=False)
    position: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=_utcnow, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, default=_utcnow, onupdate=_utcnow, nullable=False
    )

    __table_args__ = (Index("ix_dashboards_user_created_at", "user_id", "created_at"),)


class Team(Base):
    """A named group of users (a "workspace") used as a dashboard-share target.

    Teams are admin-managed: an operator creates a team and assigns members via
    the admin panel. A team is the coarse share target - sharing a dashboard
    with a team grants every current member read access. Soft-deleted
    (``deleted_at``) so historical shares keep a stable name to display.
    """

    __tablename__ = "teams"

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=_utcnow, nullable=False)
    deleted_at: Mapped[datetime | None] = mapped_column(DateTime)


class TeamMember(Base):
    """Membership edge: which users belong to which team.

    Composite PK ``(team_id, user_id)`` makes membership a set (no duplicates).
    ``role`` distinguishes a team ``owner`` (reserved for future self-service
    management) from a plain ``member``; today both are assigned by an admin.
    """

    __tablename__ = "team_members"

    team_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("teams.id", ondelete="CASCADE"), primary_key=True
    )
    user_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("users.id", ondelete="CASCADE"), primary_key=True
    )
    role: Mapped[str] = mapped_column(
        String(16), default="member", server_default="member", nullable=False
    )
    created_at: Mapped[datetime] = mapped_column(DateTime, default=_utcnow, nullable=False)

    __table_args__ = (Index("ix_team_members_user", "user_id"),)


class DashboardShare(Base):
    """A grant of read access to one dashboard for one target.

    Exactly one of ``target_user_id`` (share with a single member) or
    ``target_team_id`` (share with a whole team) is set - the route layer
    enforces the xor. ``created_by`` is the sharer (the dashboard owner) for
    audit. A share is the *only* sanctioned way a dashboard - and, transitively,
    the data of its bound event log - crosses an account boundary; see
    ``mate.api.sharing``. Read-only: recipients never mutate the dashboard or
    the log.
    """

    __tablename__ = "dashboard_shares"

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    dashboard_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("dashboards.id", ondelete="CASCADE"), nullable=False
    )
    target_user_id: Mapped[str | None] = mapped_column(
        String(36), ForeignKey("users.id", ondelete="CASCADE")
    )
    target_team_id: Mapped[str | None] = mapped_column(
        String(36), ForeignKey("teams.id", ondelete="CASCADE")
    )
    created_by: Mapped[str] = mapped_column(
        String(36), ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    created_at: Mapped[datetime] = mapped_column(DateTime, default=_utcnow, nullable=False)

    __table_args__ = (
        Index("ix_dashboard_shares_dashboard", "dashboard_id"),
        Index("ix_dashboard_shares_target_user", "target_user_id"),
        Index("ix_dashboard_shares_target_team", "target_team_id"),
    )


class ApiToken(Base):
    """Per-user personal access token (PAT) for non-browser API access.

    The only machine-to-machine credential the platform issues: Keycloak only
    mints short-lived, browser-bound access tokens, so an external MCP client
    (Claude Desktop, claude.ai, a customer agent) authenticates with one of
    these instead. The plaintext secret (``mate_pat_<random>``) is shown to the
    user exactly once at creation and never stored - only its ``token_hash``
    (blake2b) is persisted, so a DB leak can't reconstruct a usable token.
    ``token_prefix`` keeps a non-secret fragment for display in the UI. A token
    is non-admin by construction (it resolves to its owner with no roles).
    """

    __tablename__ = "api_tokens"

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    user_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    token_hash: Mapped[str] = mapped_column(String(128), nullable=False, unique=True)
    token_prefix: Mapped[str] = mapped_column(String(32), nullable=False)
    # Granted OAuth-style scopes (e.g. ["processes:read", "modules:read"]). An
    # empty list means "all read scopes" (back-compat for tokens minted before
    # scoping). Enforced per MCP tool.
    scopes: Mapped[list[str]] = mapped_column(JSON, default=list, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=_utcnow, nullable=False)
    last_used_at: Mapped[datetime | None] = mapped_column(DateTime)
    expires_at: Mapped[datetime | None] = mapped_column(DateTime)
    revoked: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)

    __table_args__ = (Index("ix_api_tokens_user", "user_id"),)


class HubDataset(Base):
    """A published event log ("dataset") - the card plus its access settings.

    The data itself lives in immutable revisions (``HubDatasetRevision``) under
    ``data/datasets/{id}/r{n}/``; "Use this dataset" copies a revision into an
    ordinary ``EventLog`` owned by the user (copy-on-use, see ``mate.api.hub``).
    """

    __tablename__ = "hub_datasets"

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    namespace: Mapped[str] = mapped_column(String(64), nullable=False)
    name: Mapped[str] = mapped_column(String(64), nullable=False)
    title: Mapped[str] = mapped_column(String(200), nullable=False)
    summary: Mapped[str] = mapped_column(String(300), default="", nullable=False)
    description_md: Mapped[str | None] = mapped_column(Text)
    license_id: Mapped[str] = mapped_column(String(32), default="unknown", nullable=False)
    license_name: Mapped[str | None] = mapped_column(String(200))
    license_url: Mapped[str | None] = mapped_column(String(500))
    citation: Mapped[str | None] = mapped_column(Text)
    source_url: Mapped[str | None] = mapped_column(String(500))
    source_doi: Mapped[str | None] = mapped_column(String(200))
    publisher_name: Mapped[str | None] = mapped_column(String(200))
    publisher_url: Mapped[str | None] = mapped_column(String(500))
    tags: Mapped[list[str]] = mapped_column(JSON, default=list, nullable=False)
    # Lowercased title + summary + namespace/name + tags, rewritten by the
    # service on every write: portable LIKE search (LIKE over JSON is not).
    search_text: Mapped[str] = mapped_column(Text, default="", nullable=False)
    allow_external_ai: Mapped[bool] = mapped_column(
        Boolean, default=True, server_default=true(), nullable=False
    )
    retention_until: Mapped[date | None] = mapped_column(Date)
    # private | restricted | public
    visibility: Mapped[str] = mapped_column(String(16), default="private", nullable=False)
    audience_team_id: Mapped[str | None] = mapped_column(
        String(36), ForeignKey("teams.id", ondelete="SET NULL")
    )
    # active | disabled
    status: Mapped[str] = mapped_column(String(16), default="active", nullable=False)
    disabled_at: Mapped[datetime | None] = mapped_column(DateTime)
    disabled_reason: Mapped[str | None] = mapped_column(Text)
    disabled_by: Mapped[str | None] = mapped_column(
        String(36), ForeignKey("users.id", ondelete="SET NULL")
    )
    # No FK (would form a cycle with hub_dataset_revisions); set by the service.
    current_revision_id: Mapped[str | None] = mapped_column(String(36))
    created_by: Mapped[str | None] = mapped_column(
        String(36), ForeignKey("users.id", ondelete="SET NULL")
    )
    created_at: Mapped[datetime] = mapped_column(DateTime, default=_utcnow, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=_utcnow, nullable=False)
    published_at: Mapped[datetime | None] = mapped_column(DateTime)

    __table_args__ = (
        UniqueConstraint("namespace", "name", name="uq_hub_datasets_slug"),
        Index("ix_hub_datasets_visibility_status", "visibility", "status"),
        Index("ix_hub_datasets_updated_at", "updated_at"),
    )


class HubDatasetRevision(Base):
    """One immutable snapshot of a dataset's data (``r{number}`` on disk).

    The on-disk path is always derived (``mate.api.hub.storage.revision_dir``),
    never stored. ``source_log_id`` has no FK: the curator's log may be deleted
    and the dataset survives.
    """

    __tablename__ = "hub_dataset_revisions"

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    dataset_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("hub_datasets.id", ondelete="CASCADE"), nullable=False
    )
    number: Mapped[int] = mapped_column(Integer, nullable=False)
    source_log_id: Mapped[str | None] = mapped_column(String(36))
    source_format: Mapped[str | None] = mapped_column(String(32))
    log_model: Mapped[str | None] = mapped_column(String(16))
    detected_schema: Mapped[dict[str, Any] | None] = mapped_column(JSON)
    column_roles: Mapped[dict[str, Any] | None] = mapped_column(JSON)
    column_overrides: Mapped[dict[str, Any] | None] = mapped_column(JSON)
    events_count: Mapped[int | None] = mapped_column(Integer)
    cases_count: Mapped[int | None] = mapped_column(Integer)
    variants_count: Mapped[int | None] = mapped_column(Integer)
    activities_count: Mapped[int | None] = mapped_column(Integer)
    date_min: Mapped[datetime | None] = mapped_column(DateTime)
    date_max: Mapped[datetime | None] = mapped_column(DateTime)
    bytes_parquet: Mapped[int] = mapped_column(BigInteger, default=0, nullable=False)
    events_sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    stats: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict, nullable=False)
    preview: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict, nullable=False)
    # {module_id: {"module_version": str | None, "config_hash": str, "keys": [str]}}
    canonical_results: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict, nullable=False)
    created_by: Mapped[str | None] = mapped_column(
        String(36), ForeignKey("users.id", ondelete="SET NULL")
    )
    created_at: Mapped[datetime] = mapped_column(DateTime, default=_utcnow, nullable=False)
    purged_at: Mapped[datetime | None] = mapped_column(DateTime)
    purged_by: Mapped[str | None] = mapped_column(String(36))

    __table_args__ = (
        UniqueConstraint("dataset_id", "number", name="uq_hub_dataset_revisions_number"),
    )


# --------------------------------------------------------------------------- #
# HA foundation tables (migration 0019, 01-foundation §3.6 b). One class per
# table; feature tracks never add their own model for these. Storage parameters
# (fillfactor, autovacuum) and the mate_web GRANT live in the migration only.
# --------------------------------------------------------------------------- #


class JobWorker(Base):
    """Worker registry + heartbeat (02 §3.2). api-only pods do not register."""

    __tablename__ = "job_workers"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)  # instance_id()
    pod: Mapped[str] = mapped_column(String(255), nullable=False)
    role: Mapped[str] = mapped_column(String(16), nullable=False)  # worker | all
    version: Mapped[str | None] = mapped_column(String(64))
    started_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    heartbeat_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    concurrency: Mapped[int] = mapped_column(Integer, nullable=False)
    offload_slots: Mapped[int] = mapped_column(Integer, nullable=False)
    draining: Mapped[bool] = mapped_column(Boolean, server_default=false(), nullable=False)
    job_types: Mapped[Any] = mapped_column(JSONX, nullable=False)
    running_json: Mapped[Any] = mapped_column(JSONX, nullable=False)

    __table_args__ = (Index("ix_job_workers_heartbeat_at", "heartbeat_at"),)


class JobQueuePause(Base):
    """Per-user queue pause (02)."""

    __tablename__ = "job_queue_pauses"

    user_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("users.id", ondelete="CASCADE"), primary_key=True
    )
    paused_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    paused_by: Mapped[str | None] = mapped_column(String(36))  # admin id, NULL = self


class JobOffloadLease(Base):
    """Cluster-wide per-user offload slot (02 §3.8)."""

    __tablename__ = "job_offload_leases"

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    job_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("jobs.id", ondelete="CASCADE"), nullable=False
    )
    user_id: Mapped[str] = mapped_column(String(36), nullable=False)
    worker_id: Mapped[str] = mapped_column(String(64), nullable=False)
    acquired_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    lease_expires_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)

    __table_args__ = (
        Index("ix_offload_leases_user", "user_id", "lease_expires_at"),
        Index("ix_offload_leases_worker", "worker_id"),
    )


class JobLogLine(Base):
    """Cross-pod admin job log (02 §3.13); ``seq`` is assigned by the owning writer."""

    __tablename__ = "job_log_lines"

    job_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("jobs.id", ondelete="CASCADE"), primary_key=True
    )
    seq: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=False)
    ts: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    level: Mapped[str] = mapped_column(String(16), nullable=False)
    event: Mapped[str] = mapped_column(Text, nullable=False)
    fields: Mapped[Any | None] = mapped_column(JSONX)


class PodHeartbeat(Base):
    """Every pod, api included (04 §3.12)."""

    __tablename__ = "pod_heartbeats"

    pod_id: Mapped[str] = mapped_column(String(64), primary_key=True)  # instance_id()
    role: Mapped[str] = mapped_column(String(16), nullable=False)  # api | worker | all
    version: Mapped[str] = mapped_column(String(64), nullable=False)
    started_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    last_seen_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    stats: Mapped[Any] = mapped_column(JSONX, nullable=False)

    __table_args__ = (Index("ix_pod_heartbeats_last_seen", "last_seen_at"),)


class BusEvent(Base):
    """Durable bus topic, SSE replay (03 §3.2).

    ``id`` is assigned under ``LockNs.BUS_COMMIT`` so id order is commit order.
    ``user_id`` is the tenant key (no FK: retention deletes rows).
    """

    __tablename__ = "bus_events"

    id: Mapped[int] = mapped_column(BIGID, primary_key=True, autoincrement=True)
    uid: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False)
    topic: Mapped[str] = mapped_column(String(255), nullable=False)
    user_id: Mapped[str | None] = mapped_column(String(36))
    payload: Mapped[Any] = mapped_column(JSONX, nullable=False)
    origin: Mapped[str] = mapped_column(String(64), nullable=False)  # instance_id()
    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)

    __table_args__ = (
        Index("ix_bus_events_user_id_id", "user_id", "id"),
        Index("ix_bus_events_created_at", "created_at"),
    )


class BusMeta(Base):
    """Single row: the retention low watermark (max id ever deleted)."""

    __tablename__ = "bus_meta"

    id: Mapped[int] = mapped_column(SmallInteger, primary_key=True, autoincrement=False)
    low_watermark: Mapped[int] = mapped_column(BigInteger, server_default="0", nullable=False)

    __table_args__ = (CheckConstraint("id = 1", name="ck_bus_meta_single_row"),)


class WebSession(Base):
    """Auth.js session store (05 §3.2), written by node; the only timestamptz table."""

    __tablename__ = "web_sessions"

    sid_hash: Mapped[bytes] = mapped_column(LargeBinary(32), primary_key=True)  # sha256(sid)
    user_sub: Mapped[str | None] = mapped_column(String(255))  # NULL for demo sessions
    key_id: Mapped[int] = mapped_column(SmallInteger, nullable=False)
    token_ct: Mapped[bytes] = mapped_column(LargeBinary, nullable=False)
    version: Mapped[int] = mapped_column(BigInteger, server_default="1", nullable=False)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=text("CURRENT_TIMESTAMP"), nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=text("CURRENT_TIMESTAMP"), nullable=False
    )

    __table_args__ = (
        Index("ix_web_sessions_expires_at", "expires_at"),
        Index("ix_web_sessions_user_sub", "user_sub"),
    )


class RateLimitBucket(Base):
    """Token bucket per (scope, subject) (04 §3.7.2)."""

    __tablename__ = "rate_limit_buckets"

    scope: Mapped[str] = mapped_column(String(32), primary_key=True)
    subject: Mapped[str] = mapped_column(String(64), primary_key=True)
    tokens: Mapped[float] = mapped_column(Float, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)

    __table_args__ = (Index("ix_rate_limit_buckets_updated", "updated_at"),)


class RateLimitLease(Base):
    """Concurrency-cap lease (04 §3.7.3)."""

    __tablename__ = "rate_limit_leases"

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    scope: Mapped[str] = mapped_column(String(32), nullable=False)
    subject: Mapped[str] = mapped_column(String(64), nullable=False)  # user id or '*'
    pod_id: Mapped[str] = mapped_column(String(64), nullable=False)
    acquired_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    expires_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)

    __table_args__ = (
        Index("ix_rate_limit_leases_subject", "scope", "subject", "expires_at"),
        Index("ix_rate_limit_leases_expires", "expires_at"),
    )


class StorageGeneration(Base):
    """S3 cache coherence: one generation + manifest per storage dir (04 §3.4)."""

    __tablename__ = "storage_generations"

    key: Mapped[str] = mapped_column(String(1024), primary_key=True)
    gen: Mapped[int] = mapped_column(BigInteger, nullable=False)
    manifest: Mapped[Any] = mapped_column(JSONX, nullable=False)
    user_id: Mapped[str | None] = mapped_column(String(36))
    log_id: Mapped[str | None] = mapped_column(String(36))
    deleted_at: Mapped[datetime | None] = mapped_column(DateTime)  # tombstone
    gc_after: Mapped[datetime | None] = mapped_column(DateTime)
    updated_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    updated_by: Mapped[str] = mapped_column(String(64), nullable=False)  # instance_id()

    __table_args__ = (
        Index("ix_storage_generations_user", "user_id"),
        Index("ix_storage_generations_log", "log_id"),
        Index(
            "ix_storage_generations_gc",
            "gc_after",
            postgresql_where=text("gc_after IS NOT NULL"),
            sqlite_where=text("gc_after IS NOT NULL"),
        ),
    )


class SchedulerTick(Base):
    """Exactly-once periodic work claim (04 §3.2.4); rows are created lazily."""

    __tablename__ = "scheduler_ticks"

    name: Mapped[str] = mapped_column(String(64), primary_key=True)
    interval_s: Mapped[int] = mapped_column(Integer, nullable=False)
    next_due_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    last_owner: Mapped[str | None] = mapped_column(String(64))
    last_started_at: Mapped[datetime | None] = mapped_column(DateTime)
    last_finished_at: Mapped[datetime | None] = mapped_column(DateTime)
    last_error: Mapped[str | None] = mapped_column(String(500))
    run_count: Mapped[int] = mapped_column(BigInteger, server_default="0", nullable=False)


class CoordLeader(Base):
    """Leader epoch = fencing token (04 §3.2.5)."""

    __tablename__ = "coord_leaders"

    name: Mapped[str] = mapped_column(String(64), primary_key=True)
    epoch: Mapped[int] = mapped_column(BigInteger, server_default="0", nullable=False)
    holder: Mapped[str | None] = mapped_column(String(64))
    acquired_at: Mapped[datetime | None] = mapped_column(DateTime)
    heartbeat_at: Mapped[datetime | None] = mapped_column(DateTime)
