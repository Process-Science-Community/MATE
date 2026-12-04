"""jobs.deferrals - claims a job gave back because its run scope was busy

In S3 mode the calls of one module on one log run one at a time per pod. A job
that finds its (module, log) scope busy right after the claim is put back in the
queue instead of waiting in a worker slot (``jobs.queue.requeue_scope_busy``).
Every claim bumps ``attempt`` (the fencing token, never decremented), so such a
deferral would eat the crash-requeue budget the dead-owner sweep compares
``attempt`` against. ``deferrals`` counts them, and the sweep compares
``attempt - deferrals`` instead.

Expand-only: one integer column with a server default of 0; code before it never
reads or writes it, and ``attempt - 0`` is the old rule.
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision: str = "0021_job_deferrals"
down_revision: str | None = "0020_run_superseded_job"
branch_labels = None
depends_on = None


def _columns(table: str) -> set[str]:
    return {c["name"] for c in sa.inspect(op.get_bind()).get_columns(table)}


def upgrade() -> None:
    if "deferrals" not in _columns("jobs"):
        with op.batch_alter_table("jobs") as b:
            b.add_column(sa.Column("deferrals", sa.Integer(), server_default="0", nullable=False))


def downgrade() -> None:
    if "deferrals" in _columns("jobs"):
        with op.batch_alter_table("jobs") as b:
            b.drop_column("deferrals")
