"""log_module_runs.superseded_job_id - the old job a parked re-run still waits for

A re-run of a stale (log, module) cancels the run's old job and, when that job
does not stop within a short budget (another live worker applies the cancel on
its next heartbeat), parks the run with no job. The parked row keeps the old
job's id here so the release - on any process - waits for exactly that job
before it clears the module's result cache, and never touches other jobs of the
module on the log (a user-started route job, say). NULL otherwise.

Expand-only: one nullable column; code before it never reads or writes it.
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision: str = "0020_run_superseded_job"
down_revision: str | None = "0019_ha_foundation"
branch_labels = None
depends_on = None


def _columns(table: str) -> set[str]:
    return {c["name"] for c in sa.inspect(op.get_bind()).get_columns(table)}


def upgrade() -> None:
    if "superseded_job_id" not in _columns("log_module_runs"):
        with op.batch_alter_table("log_module_runs") as b:
            b.add_column(sa.Column("superseded_job_id", sa.String(36)))


def downgrade() -> None:
    if "superseded_job_id" in _columns("log_module_runs"):
        with op.batch_alter_table("log_module_runs") as b:
            b.drop_column("superseded_job_id")
