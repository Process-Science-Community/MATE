"""module_reviews - scan report and approval state of uploaded modules

Revision ID: 0020_module_reviews
Revises: 0019_log_module_configs
Create Date: 2026-12-26

One row per uploaded module, for the version currently installed. A missing row means
the module was uploaded before reviews existed and counts as private.

Idempotent in the style of the squashed baseline (guarded on the live schema).
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision: str = "0020_module_reviews"
down_revision: str | None = "0019_log_module_configs"
branch_labels = None
depends_on = None


def upgrade() -> None:
    inspector = sa.inspect(op.get_bind())
    if "module_reviews" in set(inspector.get_table_names()):
        return
    op.create_table(
        "module_reviews",
        sa.Column("module_id", sa.String(64), primary_key=True),
        sa.Column("version", sa.String(32), nullable=False),
        sa.Column("content_hash", sa.String(64), nullable=False),
        sa.Column("uploader_id", sa.String(36), sa.ForeignKey("users.id", ondelete="SET NULL")),
        sa.Column("status", sa.String(16), nullable=False),
        sa.Column("report_json", sa.JSON(), nullable=False),
        sa.Column("request_note", sa.Text()),
        sa.Column("review_note", sa.Text()),
        sa.Column("reviewer_id", sa.String(36), sa.ForeignKey("users.id", ondelete="SET NULL")),
        sa.Column("uploaded_at", sa.DateTime(), nullable=False),
        sa.Column("reviewed_at", sa.DateTime()),
    )


def downgrade() -> None:
    inspector = sa.inspect(op.get_bind())
    if "module_reviews" in set(inspector.get_table_names()):
        op.drop_table("module_reviews")
