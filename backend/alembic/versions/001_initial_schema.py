"""Initial schema for URL shortener.

Revision ID: 001
Revises:
Create Date: 2026-11-30
"""

from alembic import op
import sqlalchemy as sa


revision = "001"
down_revision = None
branch_labels = None
depends_on = None


def upgrade() -> None:
    # Links table with case-sensitive code column
    op.create_table(
        "links",
        sa.Column("code", sa.Text(), nullable=False, collation="C"),
        sa.Column("url", sa.Text(), nullable=False),
        sa.Column("clicks", sa.BigInteger(), nullable=False, server_default="0"),
        sa.Column("created_at", sa.TIMESTAMP(timezone=True), nullable=False, server_default=sa.text("NOW()")),
        sa.PrimaryKeyConstraint("code", name="pk_links"),
    )
    op.create_index("idx_links_created_at", "links", ["created_at"], postgresql_using="btree", postgresql_ops={"created_at": "DESC"})

    # Sequence for sequential IDs (starts after legacy 6-char codes: 62^6 = 56,800,235,584)
    op.execute("CREATE SEQUENCE link_id_seq START WITH 56800235584")


def downgrade() -> None:
    op.drop_index("idx_links_created_at", table_name="links")
    op.drop_table("links")
    op.execute("DROP SEQUENCE IF EXISTS link_id_seq")