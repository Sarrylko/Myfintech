"""add tax_snapshots (tax watcher)

Revision ID: aw3wx4yz5ab6
Revises: av2vw3xy4za5
Create Date: 2026-12-01

"""
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision = "aw3wx4yz5ab6"
down_revision = "av2vw3xy4za5"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "tax_snapshots",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column("household_id", postgresql.UUID(as_uuid=True),
                  sa.ForeignKey("households.id", ondelete="CASCADE"), nullable=False),
        sa.Column("year", sa.Integer, nullable=False),
        sa.Column("taken_on", sa.Date, nullable=False),
        sa.Column("figures", postgresql.JSONB, nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.text("now()")),
    )
    op.create_index("ix_tax_snapshots_household_year", "tax_snapshots", ["household_id", "year", "taken_on"])


def downgrade() -> None:
    op.drop_index("ix_tax_snapshots_household_year", table_name="tax_snapshots")
    op.drop_table("tax_snapshots")
