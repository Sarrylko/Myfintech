"""household facts

Revision ID: az6za7bc8de9
Revises: ay5yz6ab7cd8
Create Date: 2026-12-01

"""
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import ARRAY, UUID

revision = "az6za7bc8de9"
down_revision = "ay5yz6ab7cd8"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "household_facts",
        sa.Column("id", UUID(as_uuid=True), primary_key=True),
        sa.Column("household_id", UUID(as_uuid=True), sa.ForeignKey("households.id", ondelete="CASCADE"),
                  nullable=False),
        sa.Column("text", sa.Text, nullable=False),
        sa.Column("topic", sa.String(20), nullable=False, server_default="general"),
        sa.Column("property_id", UUID(as_uuid=True), sa.ForeignKey("properties.id", ondelete="SET NULL")),
        sa.Column("agents", ARRAY(sa.String(60))),
        sa.Column("check_kind", sa.String(40)),
        sa.Column("status", sa.String(20), nullable=False, server_default="active"),
        sa.Column("source", sa.String(60)),
        sa.Column("created_by", UUID(as_uuid=True), sa.ForeignKey("users.id", ondelete="SET NULL")),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.text("now()")),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.text("now()")),
    )
    op.create_index("ix_household_facts_household_id", "household_facts", ["household_id"])
    op.create_index("ix_household_facts_property_id", "household_facts", ["property_id"])


def downgrade() -> None:
    op.drop_table("household_facts")
