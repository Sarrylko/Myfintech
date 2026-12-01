"""Household facts (Phase 4): rules and decisions every agent follows.

Like a memory file inside the app: "rent is recorded gross from the manager statements", "the
manager must get approval before spending at this property". People add and edit them on the AI
Agents page (Facts tab); agents can only propose new ones or changes (fact.create / fact.update),
which a person approves. A fact can be limited to one property and to some agents; `check_kind`
marks the few facts that are also enforced in code.
"""

import uuid
from datetime import datetime

from sqlalchemy import DateTime, ForeignKey, String, Text
from sqlalchemy import text as sql_text   # a column below is called "text"
from sqlalchemy.dialects.postgresql import ARRAY, UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.core.database import Base


class HouseholdFact(Base):
    __tablename__ = "household_facts"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    household_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("households.id", ondelete="CASCADE"), index=True
    )
    text: Mapped[str] = mapped_column(Text)
    topic: Mapped[str] = mapped_column(String(20), server_default="general")
    property_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("properties.id", ondelete="SET NULL"), index=True
    )
    agents: Mapped[list[str] | None] = mapped_column(ARRAY(String(60)))   # empty/None = every agent
    check_kind: Mapped[str | None] = mapped_column(String(40))            # enforced in code (Step 3)
    status: Mapped[str] = mapped_column(String(20), server_default="active")   # active | archived
    source: Mapped[str | None] = mapped_column(String(60))                # "You" or the proposing agent
    created_by: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL")
    )
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=sql_text("now()"))
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=sql_text("now()"))
