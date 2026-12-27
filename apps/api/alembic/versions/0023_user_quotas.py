"""user_quotas: storage limits an admin set for one user

Revision ID: 0023_user_quotas
Revises: 0022_deleted_accounts
Create Date: 2026-12-27

``NULL`` in ``max_bytes`` / ``max_logs`` means the configured default, 0 means unlimited.

Idempotent in the style of the squashed baseline (guarded on the live schema).
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision: str = "0023_user_quotas"
down_revision: str | None = "0022_deleted_accounts"
branch_labels = None
depends_on = None


def upgrade() -> None:
    if "user_quotas" in set(sa.inspect(op.get_bind()).get_table_names()):
        return
    op.create_table(
        "user_quotas",
        sa.Column(
            "user_id",
            sa.String(36),
            sa.ForeignKey("users.id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column("max_bytes", sa.BigInteger()),
        sa.Column("max_logs", sa.Integer()),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
        sa.Column("updated_by", sa.String(36)),
    )


def downgrade() -> None:
    if "user_quotas" in set(sa.inspect(op.get_bind()).get_table_names()):
        op.drop_table("user_quotas")
