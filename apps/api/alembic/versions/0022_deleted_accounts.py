"""deleted_accounts: which accounts were deleted, so that an old sign-in does not bring
one back and unfinished file deletion is retried

Revision ID: 0022_deleted_accounts
Revises: 0021_module_feedback
Create Date: 2026-12-27

Idempotent in the style of the squashed baseline (guarded on the live schema).
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision: str = "0022_deleted_accounts"
down_revision: str | None = "0021_module_feedback"
branch_labels = None
depends_on = None


def upgrade() -> None:
    if "deleted_accounts" in set(sa.inspect(op.get_bind()).get_table_names()):
        return
    op.create_table(
        "deleted_accounts",
        sa.Column("user_id", sa.String(36), primary_key=True),
        sa.Column("deleted_at", sa.DateTime(), nullable=False),
        sa.Column("files_removed", sa.Boolean(), nullable=False),
    )


def downgrade() -> None:
    if "deleted_accounts" in set(sa.inspect(op.get_bind()).get_table_names()):
        op.drop_table("deleted_accounts")
    # The older version records usage with what people typed again. Without this mark the
    # next upgrade cleans those rows too (services/usage_retention.sanitize_stored_usage).
    op.execute("DELETE FROM system_settings WHERE key = 'usage.sanitized'")
