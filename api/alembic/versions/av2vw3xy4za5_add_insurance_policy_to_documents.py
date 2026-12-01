"""link financial documents to an insurance policy

Revision ID: av2vw3xy4za5
Revises: au1uv2wx3yz4
Create Date: 2026-12-01

"""
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision = "av2vw3xy4za5"
down_revision = "au1uv2wx3yz4"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "financial_documents",
        sa.Column("insurance_policy_id", postgresql.UUID(as_uuid=True),
                  sa.ForeignKey("insurance_policies.id", ondelete="SET NULL"), nullable=True),
    )
    op.create_index("ix_financial_documents_insurance_policy_id", "financial_documents", ["insurance_policy_id"])


def downgrade() -> None:
    op.drop_index("ix_financial_documents_insurance_policy_id", table_name="financial_documents")
    op.drop_column("financial_documents", "insurance_policy_id")
