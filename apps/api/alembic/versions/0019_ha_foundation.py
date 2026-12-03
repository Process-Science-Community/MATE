"""HA foundation - claim-queue columns, coordination, bus, sessions, storage tables

One additive revision with every table, column and index the HA tracks need
(01-foundation §3.6 is authoritative; 00-overview §4.1):

  - ``jobs``: claim/lease/fencing/settle columns, four partial indexes,
    ``log_id``/``settled_at`` backfills, fillfactor 80 (PG);
  - ``log_module_runs.row_version``; ``watched_folders.scan_claimed_*``;
  - new tables ``job_workers``, ``job_queue_pauses``, ``job_offload_leases``,
    ``job_log_lines``, ``pod_heartbeats``, ``bus_events``, ``bus_meta`` (seeded
    ``(1, 0)``), ``web_sessions`` (timestamptz; GRANT to ``mate_web`` if that
    role exists), ``rate_limit_buckets``, ``rate_limit_leases``,
    ``storage_generations``, ``scheduler_ticks``, ``coord_leaders``.

Expand-only: old (0018-era) code keeps working on this schema. Every step is
guarded on the live schema, so a re-run after a failover mid-migration is a
no-op for what already exists. Never downgrade this in production: the
downgrade refuses while ``web_sessions`` has rows unless
``MATE_ALLOW_DESTRUCTIVE_DOWNGRADE=1``.
"""

from __future__ import annotations

import os

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision: str = "0019_ha_foundation"
down_revision: str | None = "0018_hub_datasets"
branch_labels = None
depends_on = None

JSONX = sa.JSON().with_variant(JSONB(), "postgresql")
BIGID = sa.BigInteger().with_variant(sa.Integer(), "sqlite")
_NOW = sa.text("CURRENT_TIMESTAMP")
_TERMINAL = "('completed', 'failed', 'cancelled')"


def _job_columns() -> list[sa.Column[object]]:
    # Fresh Column objects per call: a Column binds to the first table it is added to.
    return [
        sa.Column("log_id", sa.String(36)),
        sa.Column("worker_id", sa.String(64)),
        sa.Column("attempt", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("max_attempts", sa.Integer(), nullable=False, server_default="1"),
        sa.Column("resumable", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("run_after", sa.DateTime()),
        sa.Column("lease_expires_at", sa.DateTime()),
        sa.Column("heartbeat_at", sa.DateTime()),
        sa.Column("deadline_at", sa.DateTime()),
        sa.Column("cancel_requested_at", sa.DateTime()),
        sa.Column("cancel_mode", sa.String(8)),
        sa.Column("settle_claimed_at", sa.DateTime()),
        sa.Column("settled_at", sa.DateTime()),
        sa.Column("log_lines_dropped", sa.Integer(), nullable=False, server_default="0"),
    ]


# (name, columns, where) - partial on both dialects.
_JOB_INDEXES: list[tuple[str, list[sa.ColumnElement[object] | str], str]] = [
    (
        "ix_jobs_claimable",
        [sa.text("priority DESC"), "created_at", "id"],
        "status = 'queued'",
    ),
    ("ix_jobs_worker", ["worker_id"], "status = 'running'"),
    ("ix_jobs_log_active", ["log_id"], "status IN ('queued', 'running')"),
    (
        "ix_jobs_unsettled",
        ["finished_at"],
        f"settled_at IS NULL AND status IN {_TERMINAL}",
    ),
]

# PG storage parameters (metadata only, no rewrite).
_STORAGE_PARAMS: dict[str, str] = {
    "jobs": "fillfactor = 80",
    "job_workers": "fillfactor = 50",
    "bus_events": (
        "autovacuum_vacuum_scale_factor = 0.02, autovacuum_vacuum_threshold = 1000, "
        "autovacuum_analyze_scale_factor = 0.05"
    ),
    "web_sessions": "fillfactor = 70",
    "rate_limit_buckets": "fillfactor = 70",
    "storage_generations": "fillfactor = 80",
}

# Reverse FK order for the downgrade.
_NEW_TABLES = [
    "coord_leaders",
    "scheduler_ticks",
    "storage_generations",
    "rate_limit_leases",
    "rate_limit_buckets",
    "web_sessions",
    "bus_meta",
    "bus_events",
    "pod_heartbeats",
    "job_log_lines",
    "job_offload_leases",
    "job_queue_pauses",
    "job_workers",
]


def _is_pg() -> bool:
    return op.get_bind().dialect.name == "postgresql"


def _columns(table: str) -> set[str]:
    return {c["name"] for c in sa.inspect(op.get_bind()).get_columns(table)}


def _indexes(table: str) -> set[str]:
    return {ix["name"] for ix in sa.inspect(op.get_bind()).get_indexes(table) if ix["name"]}


def _create_tables(existing: set[str]) -> None:
    def create(name: str, *items: sa.SchemaItem) -> bool:
        if name in existing:
            return False
        op.create_table(name, *items)
        return True

    if create(
        "job_workers",
        sa.Column("id", sa.String(64), primary_key=True),
        sa.Column("pod", sa.String(255), nullable=False),
        sa.Column("role", sa.String(16), nullable=False),
        sa.Column("version", sa.String(64)),
        sa.Column("started_at", sa.DateTime(), nullable=False),
        sa.Column("heartbeat_at", sa.DateTime(), nullable=False),
        sa.Column("concurrency", sa.Integer(), nullable=False),
        sa.Column("offload_slots", sa.Integer(), nullable=False),
        sa.Column("draining", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("job_types", JSONX, nullable=False),
        sa.Column("running_json", JSONX, nullable=False),
    ):
        op.create_index("ix_job_workers_heartbeat_at", "job_workers", ["heartbeat_at"])

    create(
        "job_queue_pauses",
        sa.Column(
            "user_id",
            sa.String(36),
            sa.ForeignKey("users.id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column("paused_at", sa.DateTime(), nullable=False),
        sa.Column("paused_by", sa.String(36)),
    )

    if create(
        "job_offload_leases",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column(
            "job_id", sa.String(36), sa.ForeignKey("jobs.id", ondelete="CASCADE"), nullable=False
        ),
        sa.Column("user_id", sa.String(36), nullable=False),
        sa.Column("worker_id", sa.String(64), nullable=False),
        sa.Column("acquired_at", sa.DateTime(), nullable=False),
        sa.Column("lease_expires_at", sa.DateTime(), nullable=False),
    ):
        op.create_index(
            "ix_offload_leases_user", "job_offload_leases", ["user_id", "lease_expires_at"]
        )
        op.create_index("ix_offload_leases_worker", "job_offload_leases", ["worker_id"])

    create(
        "job_log_lines",
        sa.Column(
            "job_id",
            sa.String(36),
            sa.ForeignKey("jobs.id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column("seq", sa.Integer(), primary_key=True, autoincrement=False),
        sa.Column("ts", sa.DateTime(), nullable=False),
        sa.Column("level", sa.String(16), nullable=False),
        sa.Column("event", sa.Text(), nullable=False),
        sa.Column("fields", JSONX),
    )

    if create(
        "pod_heartbeats",
        sa.Column("pod_id", sa.String(64), primary_key=True),
        sa.Column("role", sa.String(16), nullable=False),
        sa.Column("version", sa.String(64), nullable=False),
        sa.Column("started_at", sa.DateTime(), nullable=False),
        sa.Column("last_seen_at", sa.DateTime(), nullable=False),
        sa.Column("stats", JSONX, nullable=False),
    ):
        op.create_index("ix_pod_heartbeats_last_seen", "pod_heartbeats", ["last_seen_at"])

    if create(
        "bus_events",
        sa.Column("id", BIGID, primary_key=True, autoincrement=True),
        sa.Column("uid", sa.Uuid(), nullable=False),
        sa.Column("topic", sa.String(255), nullable=False),
        sa.Column("user_id", sa.String(36)),
        sa.Column("payload", JSONX, nullable=False),
        sa.Column("origin", sa.String(64), nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=False),
    ):
        op.create_index("ix_bus_events_user_id_id", "bus_events", ["user_id", "id"])
        op.create_index("ix_bus_events_created_at", "bus_events", ["created_at"])

    create(
        "bus_meta",
        sa.Column("id", sa.SmallInteger(), primary_key=True, autoincrement=False),
        sa.Column("low_watermark", sa.BigInteger(), nullable=False, server_default="0"),
        sa.CheckConstraint("id = 1", name="ck_bus_meta_single_row"),
    )

    if create(
        "web_sessions",
        sa.Column("sid_hash", sa.LargeBinary(32), primary_key=True),
        sa.Column("user_sub", sa.String(255)),
        sa.Column("key_id", sa.SmallInteger(), nullable=False),
        sa.Column("token_ct", sa.LargeBinary(), nullable=False),
        sa.Column("version", sa.BigInteger(), nullable=False, server_default="1"),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=_NOW),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=_NOW),
    ):
        op.create_index("ix_web_sessions_expires_at", "web_sessions", ["expires_at"])
        op.create_index("ix_web_sessions_user_sub", "web_sessions", ["user_sub"])

    if create(
        "rate_limit_buckets",
        sa.Column("scope", sa.String(32), primary_key=True),
        sa.Column("subject", sa.String(64), primary_key=True),
        sa.Column("tokens", sa.Float(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
    ):
        op.create_index("ix_rate_limit_buckets_updated", "rate_limit_buckets", ["updated_at"])

    if create(
        "rate_limit_leases",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("scope", sa.String(32), nullable=False),
        sa.Column("subject", sa.String(64), nullable=False),
        sa.Column("pod_id", sa.String(64), nullable=False),
        sa.Column("acquired_at", sa.DateTime(), nullable=False),
        sa.Column("expires_at", sa.DateTime(), nullable=False),
    ):
        op.create_index(
            "ix_rate_limit_leases_subject",
            "rate_limit_leases",
            ["scope", "subject", "expires_at"],
        )
        op.create_index("ix_rate_limit_leases_expires", "rate_limit_leases", ["expires_at"])

    if create(
        "storage_generations",
        sa.Column("key", sa.String(1024), primary_key=True),
        sa.Column("gen", sa.BigInteger(), nullable=False),
        sa.Column("manifest", JSONX, nullable=False),
        sa.Column("user_id", sa.String(36)),
        sa.Column("log_id", sa.String(36)),
        sa.Column("deleted_at", sa.DateTime()),
        sa.Column("gc_after", sa.DateTime()),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
        sa.Column("updated_by", sa.String(64), nullable=False),
    ):
        op.create_index("ix_storage_generations_user", "storage_generations", ["user_id"])
        op.create_index("ix_storage_generations_log", "storage_generations", ["log_id"])
        op.create_index(
            "ix_storage_generations_gc",
            "storage_generations",
            ["gc_after"],
            postgresql_where=sa.text("gc_after IS NOT NULL"),
            sqlite_where=sa.text("gc_after IS NOT NULL"),
        )

    create(
        "scheduler_ticks",
        sa.Column("name", sa.String(64), primary_key=True),
        sa.Column("interval_s", sa.Integer(), nullable=False),
        sa.Column("next_due_at", sa.DateTime(), nullable=False),
        sa.Column("last_owner", sa.String(64)),
        sa.Column("last_started_at", sa.DateTime()),
        sa.Column("last_finished_at", sa.DateTime()),
        sa.Column("last_error", sa.String(500)),
        sa.Column("run_count", sa.BigInteger(), nullable=False, server_default="0"),
    )

    create(
        "coord_leaders",
        sa.Column("name", sa.String(64), primary_key=True),
        sa.Column("epoch", sa.BigInteger(), nullable=False, server_default="0"),
        sa.Column("holder", sa.String(64)),
        sa.Column("acquired_at", sa.DateTime()),
        sa.Column("heartbeat_at", sa.DateTime()),
    )


def upgrade() -> None:
    bind = op.get_bind()
    pg = _is_pg()

    # a) jobs columns + indexes + backfills.
    missing = [c for c in _job_columns() if c.name not in _columns("jobs")]
    if missing:
        with op.batch_alter_table("jobs") as b:
            for col in missing:
                b.add_column(col)
    have = _indexes("jobs")
    for name, cols, where in _JOB_INDEXES:
        if name not in have:
            op.create_index(
                name,
                "jobs",
                cols,
                postgresql_where=sa.text(where),
                sqlite_where=sa.text(where),
            )
    if pg:
        bind.execute(
            sa.text(
                "UPDATE jobs SET log_id = payload_json->>'log_id' "
                "WHERE log_id IS NULL AND length(payload_json->>'log_id') = 36"
            )
        )
    else:
        bind.execute(
            sa.text(
                "UPDATE jobs SET log_id = json_extract(payload_json, '$.log_id') "
                "WHERE log_id IS NULL AND length(json_extract(payload_json, '$.log_id')) = 36"
            )
        )
    # Existing terminal rows count as settled, so the outbox never replays pre-0019 hooks.
    bind.execute(
        sa.text(
            "UPDATE jobs SET settled_at = COALESCE(finished_at, created_at) "
            f"WHERE settled_at IS NULL AND status IN {_TERMINAL}"
        )
    )

    if "row_version" not in _columns("log_module_runs"):
        with op.batch_alter_table("log_module_runs") as b:
            b.add_column(sa.Column("row_version", sa.Integer(), nullable=False, server_default="0"))

    # c) watched_folders scan claim.
    wf = _columns("watched_folders")
    if "scan_claimed_by" not in wf or "scan_claimed_until" not in wf:
        with op.batch_alter_table("watched_folders") as b:
            if "scan_claimed_by" not in wf:
                b.add_column(sa.Column("scan_claimed_by", sa.String(64)))
            if "scan_claimed_until" not in wf:
                b.add_column(sa.Column("scan_claimed_until", sa.DateTime()))

    # b) new tables.
    _create_tables(set(sa.inspect(bind).get_table_names()))

    # d) seed.
    if bind.execute(sa.text("SELECT count(*) FROM bus_meta WHERE id = 1")).scalar_one() == 0:
        bind.execute(sa.text("INSERT INTO bus_meta (id, low_watermark) VALUES (1, 0)"))

    if pg:
        for table, params in _STORAGE_PARAMS.items():
            op.execute(f"ALTER TABLE {table} SET ({params})")
        # Least privilege for the web role (05): sessions only. Infra re-runs the
        # GRANT when the role is created after this migration (07).
        op.execute(
            "DO $$ BEGIN IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'mate_web') THEN "
            "GRANT SELECT, INSERT, UPDATE, DELETE ON web_sessions TO mate_web; "
            "END IF; END $$"
        )


def downgrade() -> None:
    bind = op.get_bind()
    pg = _is_pg()
    tables = set(sa.inspect(bind).get_table_names())
    if (
        pg
        and "web_sessions" in tables
        and os.environ.get("MATE_ALLOW_DESTRUCTIVE_DOWNGRADE") != "1"
        and bind.execute(sa.text("SELECT EXISTS (SELECT 1 FROM web_sessions)")).scalar_one()
    ):
        raise RuntimeError(
            "refusing to downgrade 0019: web_sessions has rows (this logs out every user). "
            "Set MATE_ALLOW_DESTRUCTIVE_DOWNGRADE=1 to proceed."
        )

    for table in _NEW_TABLES:
        if table in tables:
            op.drop_table(table)

    wf = _columns("watched_folders")
    drop_wf = [c for c in ("scan_claimed_by", "scan_claimed_until") if c in wf]
    if drop_wf:
        with op.batch_alter_table("watched_folders") as b:
            for c in drop_wf:
                b.drop_column(c)

    if "row_version" in _columns("log_module_runs"):
        with op.batch_alter_table("log_module_runs") as b:
            b.drop_column("row_version")

    have = _indexes("jobs")
    for name, _cols, _where in _JOB_INDEXES:
        if name in have:
            op.drop_index(name, table_name="jobs")
    jobs_cols = _columns("jobs")
    drop_jobs = [c.name for c in _job_columns() if c.name in jobs_cols]
    if drop_jobs:
        with op.batch_alter_table("jobs") as b:
            for name in drop_jobs:
                b.drop_column(name)
    if pg:
        op.execute("ALTER TABLE jobs RESET (fillfactor)")
