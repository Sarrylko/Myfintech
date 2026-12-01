"""Household facts (Phase 4): the rules and decisions every agent follows.

`relevant()` picks the active facts for one agent (and, optionally, some properties and topics);
`for_prompt()` turns them into a block for the local model's instructions. People edit facts on the
AI Agents page; agents propose them through the approval queue (fact.create / fact.update).
"""

import uuid
from typing import Iterable

from sqlalchemy import false, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.fact import HouseholdFact
from app.models.property import Property

TOPICS = ("general", "rentals", "tax", "income", "categories", "insurance")
AGENTS = ("Document intake agent", "Reconciliation agent", "Categorizer agent", "Tax watcher",
          "Property watchdog", "Data quality agent", "Weekly brief")
# Facts that are also enforced in code, besides going into the model's instructions
CHECKS: dict[str, str] = {
    "manager_spend_approval": "Property watchdog flags every manager expense (not just $250 or more)",
}
MAX_FACTS = 200
MAX_TEXT = 1000


def snapshot(f: HouseholdFact) -> dict:
    return {"text": f.text, "topic": f.topic, "property_id": str(f.property_id) if f.property_id else None,
            "agents": sorted(f.agents or []), "check_kind": f.check_kind, "status": f.status}


async def addresses(db: AsyncSession, hh: uuid.UUID) -> dict[uuid.UUID, str]:
    rows = (await db.execute(select(Property.id, Property.address).where(Property.household_id == hh))).all()
    return {r.id: r.address for r in rows}


async def relevant(db: AsyncSession, hh: uuid.UUID, *, agent: str | None = None,
                   property_ids: Iterable[uuid.UUID] | None = None,
                   topics: Iterable[str] | None = None) -> list[HouseholdFact]:
    """Active facts for this agent. With `property_ids`, only household-wide facts and those
    properties' facts; with `topics`, only those topics plus general ones."""
    q = select(HouseholdFact).where(HouseholdFact.household_id == hh, HouseholdFact.status == "active")
    if agent:
        q = q.where(or_(HouseholdFact.agents.is_(None), HouseholdFact.agents == [],
                        HouseholdFact.agents.any(agent)))
    if property_ids is not None:
        ids = list(property_ids)
        q = q.where(or_(HouseholdFact.property_id.is_(None), HouseholdFact.property_id.in_(ids) if ids else false()))
    if topics is not None:
        q = q.where(HouseholdFact.topic.in_(list(topics) + ["general"]))
    return list((await db.execute(q.order_by(HouseholdFact.topic, HouseholdFact.created_at))).scalars().all())


async def checked(db: AsyncSession, hh: uuid.UUID, kind: str) -> tuple[bool, dict[uuid.UUID, HouseholdFact]]:
    """Active facts with this check: (applies to every property?, {property_id: fact})."""
    rows = (await db.execute(select(HouseholdFact).where(
        HouseholdFact.household_id == hh, HouseholdFact.status == "active",
        HouseholdFact.check_kind == kind))).scalars().all()
    return any(f.property_id is None for f in rows), {f.property_id: f for f in rows if f.property_id}


def for_prompt(facts: list[HouseholdFact], where: dict[uuid.UUID, str] | None = None) -> str:
    """A block for the local model's instructions; empty when there are no facts."""
    if not facts:
        return ""
    lines = []
    for f in facts:
        scope = (where or {}).get(f.property_id) if f.property_id else None
        lines.append(f"- {f'[{scope}] ' if scope else ''}{f.text.strip()}")
    return ("Household facts (decided by the household; follow them, and say so if something you read "
            "contradicts one):\n" + "\n".join(lines))


def fact_out(f: HouseholdFact, where: dict[uuid.UUID, str]) -> dict:
    return {
        "id": str(f.id), "text": f.text, "topic": f.topic,
        "property_id": str(f.property_id) if f.property_id else None,
        "property": where.get(f.property_id) if f.property_id else None,
        "agents": list(f.agents or []), "check_kind": f.check_kind, "status": f.status, "source": f.source,
        "created_at": f.created_at.isoformat() if f.created_at else None,
        "updated_at": f.updated_at.isoformat() if f.updated_at else None,
    }
