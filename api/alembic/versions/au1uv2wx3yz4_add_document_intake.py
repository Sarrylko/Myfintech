"""add document intake: document_intakes table, agent_proposals.source

Revision ID: au1uv2wx3yz4
Revises: at0tu1vw2xy3
Create Date: 2026-12-01

"""
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision = "au1uv2wx3yz4"
down_revision = "at0tu1vw2xy3"
branch_labels = None
depends_on = None

UUID = postgresql.UUID(as_uuid=True)
NOW = sa.text("now()")


def upgrade() -> None:
    op.add_column("agent_proposals", sa.Column("source", sa.String(60), nullable=True))
    op.create_table(
        "document_intakes",
        sa.Column("id", UUID, primary_key=True),
        sa.Column("household_id", UUID, sa.ForeignKey("households.id", ondelete="CASCADE"), nullable=False),
        sa.Column("doc_kind", sa.String(20), nullable=False),
        sa.Column("doc_id", UUID, nullable=False),
        sa.Column("status", sa.String(20), nullable=False, server_default="queued"),
        sa.Column("detected_type", sa.String(30), nullable=True),
        sa.Column("extracted", postgresql.JSONB, nullable=True),
        sa.Column("summary", sa.Text, nullable=True),
        sa.Column("proposal_id", UUID, sa.ForeignKey("agent_proposals.id", ondelete="SET NULL"), nullable=True),
        sa.Column("error", sa.Text, nullable=True),
        sa.Column("attempts", sa.Integer, nullable=False, server_default="0"),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=NOW),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=NOW),
    )
    op.create_index("ix_document_intakes_household_id", "document_intakes", ["household_id"])
    op.create_index("ix_document_intakes_doc", "document_intakes", ["doc_kind", "doc_id", "created_at"])


def downgrade() -> None:
    op.drop_index("ix_document_intakes_doc", table_name="document_intakes")
    op.drop_index("ix_document_intakes_household_id", table_name="document_intakes")
    op.drop_table("document_intakes")
    op.drop_column("agent_proposals", "source")
