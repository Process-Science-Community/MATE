"""module_feedback table and module_reviews.pending_json

Revision ID: 0021_module_feedback
Revises: 0020_module_reviews
Create Date: 2026-12-27

``pending_json`` holds the new version of an approved module while it waits for review.

Idempotent in the style of the squashed baseline (guarded on the live schema).
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision: str = "0021_module_feedback"
down_revision: str | None = "0020_module_reviews"
branch_labels = None
depends_on = None


def upgrade() -> None:
    inspector = sa.inspect(op.get_bind())
    if "pending_json" not in {c["name"] for c in inspector.get_columns("module_reviews")}:
        op.add_column("module_reviews", sa.Column("pending_json", sa.JSON()))
    if "module_feedback" in set(inspector.get_table_names()):
        return
    op.create_table(
        "module_feedback",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("module_id", sa.String(64), nullable=False),
        sa.Column("module_version", sa.String(64), nullable=False),
        sa.Column(
            "sender_id",
            sa.String(36),
            sa.ForeignKey("users.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("text", sa.Text(), nullable=False),
        sa.Column("data_revision", sa.Integer()),
        sa.Column("filter_active", sa.Boolean(), nullable=False),
        sa.Column("computed_at", sa.DateTime()),
        sa.Column("created_at", sa.DateTime(), nullable=False),
    )
    op.create_index(
        "ix_module_feedback_module_sender", "module_feedback", ["module_id", "sender_id"]
    )


def downgrade() -> None:
    inspector = sa.inspect(op.get_bind())
    if "module_feedback" in set(inspector.get_table_names()):
        op.drop_table("module_feedback")
    if "pending_json" in {c["name"] for c in inspector.get_columns("module_reviews")}:
        with op.batch_alter_table("module_reviews") as batch:
            batch.drop_column("pending_json")
