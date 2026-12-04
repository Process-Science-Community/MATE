"""process_logs - settle logs an import left ``importing`` for good

Until ``jobs.queue.fail_import_logs`` no code wrote ``failed`` on a log: an import
job that raised, was cancelled, or lost its worker (a restart mid-import: the
dead-owner / boot sweep) left its log ``importing`` forever, and re-import/remap
refuse an ``importing`` log (409). New failures settle the log in the job's
terminal transaction; this one-time data step settles the ones from before.

A log is settled when it is ``importing``, has no ``queued``/``running`` import
job, and its newest import job ended ``failed`` or ``cancelled``: it becomes
``failed`` with that job's error ("Import cancelled." for a cancel without one).
A log whose newest import is in flight, completed, or missing is left alone, so
an import submitted around the migration is never touched.

Expand-only: a data update of rows no running code would change back (old code
never reads ``failed`` as anything but a failed log); no schema change.
Downgrade is a no-op (the stuck state is not worth restoring).
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision: str = "0022_fail_stuck_imports"
down_revision: str | None = "0021_job_deferrals"
branch_labels = None
depends_on = None

_NEWEST_IMPORT = (
    "SELECT {col} FROM jobs j WHERE j.log_id = process_logs.id"
    " AND j.type = 'event_log.import' ORDER BY j.created_at DESC, j.id DESC LIMIT 1"
)


def upgrade() -> None:
    op.get_bind().execute(
        sa.text(
            "UPDATE process_logs SET status = 'failed', error = COALESCE(("
            + _NEWEST_IMPORT.format(col="j.error")
            + "), 'Import cancelled.')"
            " WHERE status = 'importing'"
            " AND NOT EXISTS (SELECT 1 FROM jobs a WHERE a.log_id = process_logs.id"
            " AND a.type = 'event_log.import' AND a.status IN ('queued', 'running'))"
            " AND (" + _NEWEST_IMPORT.format(col="j.status") + ") IN ('failed', 'cancelled')"
        )
    )


def downgrade() -> None:
    pass
