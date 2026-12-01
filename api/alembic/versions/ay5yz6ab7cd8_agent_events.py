"""event bus: agent_events

Revision ID: ay5yz6ab7cd8
Revises: ax4xy5za6bc7
Create Date: 2026-12-01

"""
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB, UUID

revision = "ay5yz6ab7cd8"
down_revision = "ax4xy5za6bc7"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "agent_events",
        sa.Column("id", UUID(as_uuid=True), primary_key=True),
        sa.Column("household_id", UUID(as_uuid=True), sa.ForeignKey("households.id", ondelete="CASCADE"),
                  nullable=False),
        sa.Column("type", sa.String(50), nullable=False),
        sa.Column("source", sa.String(60)),
        sa.Column("payload", JSONB, nullable=False, server_default=sa.text("'{}'::jsonb")),
        sa.Column("dedupe_key", sa.String(200)),
        sa.Column("merged", sa.Integer, nullable=False, server_default="0"),
        sa.Column("status", sa.String(20), nullable=False, server_default="pending"),
        sa.Column("result", JSONB),
        sa.Column("error", sa.Text),
        sa.Column("due_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.text("now()")),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.text("now()")),
        sa.Column("handled_at", sa.DateTime(timezone=True)),
    )
    op.create_index("ix_agent_events_household_id", "agent_events", ["household_id"])
    op.create_index("ix_agent_events_status", "agent_events", ["status"])
    op.create_index("ix_agent_events_created_at", "agent_events", ["created_at"])
    # At most one pending event per household and dedupe key: later ones merge into it
    op.create_index("uq_agent_events_pending_key", "agent_events", ["household_id", "type", "dedupe_key"],
                    unique=True, postgresql_where=sa.text("status = 'pending' AND dedupe_key IS NOT NULL"))


def downgrade() -> None:
    op.drop_table("agent_events")
