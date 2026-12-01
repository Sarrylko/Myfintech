"""AI agent access: API keys, an audit log of everything agents do, and an
approval queue for the changes they propose.

Agents authenticate with an `mft_…` bearer key (only its SHA-256 is stored).
A key acts as the user who created it, limited by its scopes:
  read     GET requests to the API (and the MCP read tools)
  propose  create proposals; a person approves them before anything changes
Agents never write financial data directly.
"""

import uuid
from datetime import datetime

from sqlalchemy import DateTime, ForeignKey, Integer, String, Text, text
from sqlalchemy.dialects.postgresql import ARRAY, JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.core.database import Base


class AgentKey(Base):
    __tablename__ = "agent_keys"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    household_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("households.id", ondelete="CASCADE"), index=True
    )
    user_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"))
    name: Mapped[str] = mapped_column(String(100))
    key_prefix: Mapped[str] = mapped_column(String(16))           # shown in the UI, e.g. "mft_3f9a…"
    key_hash: Mapped[str] = mapped_column(String(64), unique=True)  # sha256 hex of the full key
    scopes: Mapped[list[str]] = mapped_column(ARRAY(String(20)))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=text("now()"))
    last_used_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class AgentAction(Base):
    """One row per agent request, and per human decision on a proposal."""
    __tablename__ = "agent_actions"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    household_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("households.id", ondelete="CASCADE"), index=True
    )
    agent_key_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("agent_keys.id", ondelete="SET NULL"), index=True
    )
    user_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"))
    kind: Mapped[str] = mapped_column(String(20))   # request | approve | reject | apply_failed | revert
    method: Mapped[str | None] = mapped_column(String(10))
    path: Mapped[str | None] = mapped_column(String(500))
    query: Mapped[str | None] = mapped_column(Text)
    status_code: Mapped[int | None] = mapped_column(Integer)
    duration_ms: Mapped[int | None] = mapped_column(Integer)
    proposal_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("agent_proposals.id", ondelete="SET NULL"), index=True
    )
    detail: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=text("now()"), index=True)


class AgentProposal(Base):
    """A change an agent wants to make. Nothing happens until a person approves it."""
    __tablename__ = "agent_proposals"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    household_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("households.id", ondelete="CASCADE"), index=True
    )
    agent_key_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("agent_keys.id", ondelete="SET NULL")
    )
    action_type: Mapped[str] = mapped_column(String(50))
    title: Mapped[str] = mapped_column(String(200))
    rationale: Mapped[str | None] = mapped_column(Text)
    payload: Mapped[dict] = mapped_column(JSONB)
    preview: Mapped[dict | None] = mapped_column(JSONB)   # what it will change, computed when proposed
    status: Mapped[str] = mapped_column(String(20), server_default="pending", index=True)
    # pending | applied | rejected | failed | reverted
    before: Mapped[dict | None] = mapped_column(JSONB)    # captured at apply, used to revert
    after: Mapped[dict | None] = mapped_column(JSONB)
    error: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=text("now()"))
    decided_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    decided_by: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"))
    reverted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # Set when a built-in agent (not a key holder) proposed it, e.g. "Document intake agent"
    source: Mapped[str | None] = mapped_column(String(60))


class DocumentIntake(Base):
    """One run of the document intake agent over one stored document.

    The local model reads the document; the result becomes one proposal (or a note that
    nothing needs changing). The latest row per document is its current status.
    """
    __tablename__ = "document_intakes"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    household_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("households.id", ondelete="CASCADE"), index=True
    )
    doc_kind: Mapped[str] = mapped_column(String(20))          # financial | property | business | lease
    doc_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), index=True)
    status: Mapped[str] = mapped_column(String(20), server_default="queued")
    # queued | running | waiting_ai | proposed | no_changes | unsupported | failed
    detected_type: Mapped[str | None] = mapped_column(String(30))   # paystub | owner_statement | …
    extracted: Mapped[dict | None] = mapped_column(JSONB)            # the local model's structured reading
    summary: Mapped[str | None] = mapped_column(Text)               # one line for the document list
    proposal_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("agent_proposals.id", ondelete="SET NULL")
    )
    error: Mapped[str | None] = mapped_column(Text)
    attempts: Mapped[int] = mapped_column(Integer, server_default="0")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=text("now()"))
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=text("now()"))


class AgentEvent(Base):
    """Something that happened in the app that agents react to (Phase 4 event bus).

    `emit` saves the event with the caller's transaction; after the commit the worker hands it to the
    agents registered for its type (`app.services.events.HANDLERS`). Events with a `dedupe_key` are
    merged while one is still pending, so a burst (eight accounts syncing) starts each agent once.
    """
    __tablename__ = "agent_events"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    household_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("households.id", ondelete="CASCADE"), index=True
    )
    type: Mapped[str] = mapped_column(String(50))          # sync.completed | statement.received | …
    source: Mapped[str | None] = mapped_column(String(60))  # who raised it, e.g. "Bank sync", "You"
    payload: Mapped[dict] = mapped_column(JSONB, server_default=text("'{}'::jsonb"))
    dedupe_key: Mapped[str | None] = mapped_column(String(200))
    merged: Mapped[int] = mapped_column(Integer, server_default="0")   # later events folded into this one
    status: Mapped[str] = mapped_column(String(20), server_default="pending", index=True)
    # pending | done | skipped | failed
    result: Mapped[list | None] = mapped_column(JSONB)      # what each agent was asked to do
    error: Mapped[str | None] = mapped_column(Text)
    due_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=text("now()"))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=text("now()"), index=True)
    handled_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
