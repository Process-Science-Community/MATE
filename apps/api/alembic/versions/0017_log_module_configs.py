"""log_module_configs - per-(log, module) analysis settings

Revision ID: 0017_log_module_configs
Revises: 0016_lazy_module_processing
Create Date: 2026-12-02

A module's ``config_schema`` keys marked ``ui.scope: dataset`` (thresholds and
other analysis parameters) are now stored per event log instead of per user, so
two logs can be analysed with different values. Keys absent for a log fall back
to the log owner's per-user ``module_configs`` value, so no data is migrated.

Idempotent in the style of the squashed baseline (guarded on the live schema).
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision: str = "0017_log_module_configs"
down_revision: str | None = "0016_lazy_module_processing"
branch_labels = None
depends_on = None


def upgrade() -> None:
    inspector = sa.inspect(op.get_bind())
    if "log_module_configs" in set(inspector.get_table_names()):
        return
    op.create_table(
        "log_module_configs",
        sa.Column(
            "log_id",
            sa.String(36),
            sa.ForeignKey("process_logs.id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column("module_id", sa.String(64), primary_key=True),
        sa.Column("config_json", sa.JSON(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
    )


def downgrade() -> None:
    inspector = sa.inspect(op.get_bind())
    if "log_module_configs" in set(inspector.get_table_names()):
        op.drop_table("log_module_configs")
