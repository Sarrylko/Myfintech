"""kill switch: households.agents_paused

Revision ID: ax4xy5za6bc7
Revises: aw3wx4yz5ab6
Create Date: 2026-12-01

"""
from alembic import op
import sqlalchemy as sa

revision = "ax4xy5za6bc7"
down_revision = "aw3wx4yz5ab6"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("households", sa.Column("agents_paused", sa.Boolean, nullable=False, server_default=sa.text("false")))


def downgrade() -> None:
    op.drop_column("households", "agents_paused")
