"""Add flushed_batches table for exactly-once click-batch application.

Revision ID: 002
Revises: 001
Create Date: 2026-12-02
"""

from alembic import op
import sqlalchemy as sa


revision = "002"
down_revision = "001"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # Idempotency ledger: batch ids already applied to the links table.
    # ON CONFLICT DO NOTHING against this table is what makes click flushing
    # exactly-once across crashes and concurrent flushers.
    op.create_table(
        "flushed_batches",
        sa.Column("batch_id", sa.Text(), nullable=False, collation="C"),
        sa.Column("created_at", sa.TIMESTAMP(timezone=True), nullable=False, server_default=sa.text("NOW()")),
        sa.PrimaryKeyConstraint("batch_id", name="pk_flushed_batches"),
    )


def downgrade() -> None:
    op.drop_table("flushed_batches")
