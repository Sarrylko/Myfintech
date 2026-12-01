"""add agent platform: agent_keys, agent_proposals, agent_actions

Revision ID: at0tu1vw2xy3
Revises: as9st0uv1wx2
Create Date: 2026-12-01

"""
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision = "at0tu1vw2xy3"
down_revision = "as9st0uv1wx2"
branch_labels = None
depends_on = None

UUID = postgresql.UUID(as_uuid=True)
NOW = sa.text("now()")


def upgrade() -> None:
    op.create_table(
        "agent_keys",
        sa.Column("id", UUID, primary_key=True),
        sa.Column("household_id", UUID, sa.ForeignKey("households.id", ondelete="CASCADE"), nullable=False),
        sa.Column("user_id", UUID, sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=False),
        sa.Column("name", sa.String(100), nullable=False),
        sa.Column("key_prefix", sa.String(16), nullable=False),
        sa.Column("key_hash", sa.String(64), nullable=False, unique=True),
        sa.Column("scopes", postgresql.ARRAY(sa.String(20)), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=NOW, nullable=False),
        sa.Column("last_used_at", sa.DateTime(timezone=True)),
        sa.Column("expires_at", sa.DateTime(timezone=True)),
        sa.Column("revoked_at", sa.DateTime(timezone=True)),
    )
    op.create_index("ix_agent_keys_household_id", "agent_keys", ["household_id"])

    op.create_table(
        "agent_proposals",
        sa.Column("id", UUID, primary_key=True),
        sa.Column("household_id", UUID, sa.ForeignKey("households.id", ondelete="CASCADE"), nullable=False),
        sa.Column("agent_key_id", UUID, sa.ForeignKey("agent_keys.id", ondelete="SET NULL")),
        sa.Column("action_type", sa.String(50), nullable=False),
        sa.Column("title", sa.String(200), nullable=False),
        sa.Column("rationale", sa.Text()),
        sa.Column("payload", postgresql.JSONB(), nullable=False),
        sa.Column("preview", postgresql.JSONB()),
        sa.Column("status", sa.String(20), server_default="pending", nullable=False),
        sa.Column("before", postgresql.JSONB()),
        sa.Column("after", postgresql.JSONB()),
        sa.Column("error", sa.Text()),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=NOW, nullable=False),
        sa.Column("decided_at", sa.DateTime(timezone=True)),
        sa.Column("decided_by", UUID, sa.ForeignKey("users.id", ondelete="SET NULL")),
        sa.Column("reverted_at", sa.DateTime(timezone=True)),
    )
    op.create_index("ix_agent_proposals_household_id", "agent_proposals", ["household_id"])
    op.create_index("ix_agent_proposals_status", "agent_proposals", ["status"])

    op.create_table(
        "agent_actions",
        sa.Column("id", UUID, primary_key=True),
        sa.Column("household_id", UUID, sa.ForeignKey("households.id", ondelete="CASCADE"), nullable=False),
        sa.Column("agent_key_id", UUID, sa.ForeignKey("agent_keys.id", ondelete="SET NULL")),
        sa.Column("user_id", UUID, sa.ForeignKey("users.id", ondelete="SET NULL")),
        sa.Column("kind", sa.String(20), nullable=False),
        sa.Column("method", sa.String(10)),
        sa.Column("path", sa.String(500)),
        sa.Column("query", sa.Text()),
        sa.Column("status_code", sa.Integer()),
        sa.Column("duration_ms", sa.Integer()),
        sa.Column("proposal_id", UUID, sa.ForeignKey("agent_proposals.id", ondelete="SET NULL")),
        sa.Column("detail", sa.Text()),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=NOW, nullable=False),
    )
    op.create_index("ix_agent_actions_household_id", "agent_actions", ["household_id"])
    op.create_index("ix_agent_actions_agent_key_id", "agent_actions", ["agent_key_id"])
    op.create_index("ix_agent_actions_proposal_id", "agent_actions", ["proposal_id"])
    op.create_index("ix_agent_actions_created_at", "agent_actions", ["created_at"])


def downgrade() -> None:
    op.drop_table("agent_actions")
    op.drop_table("agent_proposals")
    op.drop_table("agent_keys")
