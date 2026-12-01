"""Household facts (Phase 4): rules and decisions every agent follows.

  GET    /facts              list (?status=active|archived|all); agent keys with "read" can list
  GET    /facts/options      topics and agent names for the form
  POST   /facts              person only: add
  PUT    /facts/{id}         person only: edit, archive or restore
  DELETE /facts/{id}         person only: delete (for mistakes; archive keeps the history)

Agents can't write facts here; they propose fact.create / fact.update for a person to approve.
"""

import uuid
from datetime import datetime, timezone
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import get_db
from app.core.deps import get_current_user, get_human_user
from app.models.fact import HouseholdFact
from app.models.property import Property
from app.models.user import User
from app.services import facts

router = APIRouter(prefix="/facts", tags=["facts"])

Topic = Literal[facts.TOPICS]  # type: ignore[valid-type]
AgentName = Literal[facts.AGENTS]  # type: ignore[valid-type]
CheckKind = Literal[tuple(facts.CHECKS)] if facts.CHECKS else str  # type: ignore[valid-type]


class FactIn(BaseModel):
    text: str = Field(min_length=3, max_length=facts.MAX_TEXT)
    topic: Topic = "general"
    property_id: uuid.UUID | None = None
    agents: list[AgentName] = Field(default_factory=list)
    check_kind: CheckKind | None = None


class FactUpdate(BaseModel):
    text: str | None = Field(default=None, min_length=3, max_length=facts.MAX_TEXT)
    topic: Topic | None = None
    property_id: uuid.UUID | None = None
    clear_property: bool = False
    agents: list[AgentName] | None = None
    status: Literal["active", "archived"] | None = None
    check_kind: CheckKind | None = None
    clear_check: bool = False


async def _check_property(db: AsyncSession, hh: uuid.UUID, property_id: uuid.UUID | None) -> None:
    if property_id and not (await db.execute(select(Property.id).where(
            Property.id == property_id, Property.household_id == hh))).scalar_one_or_none():
        raise HTTPException(404, "Property not found")


async def _get(db: AsyncSession, hh: uuid.UUID, fact_id: uuid.UUID) -> HouseholdFact:
    f = (await db.execute(select(HouseholdFact).where(HouseholdFact.id == fact_id,
                                                      HouseholdFact.household_id == hh))).scalar_one_or_none()
    if f is None:
        raise HTTPException(404, "Fact not found")
    return f


@router.get("")
async def list_facts(status: Literal["active", "archived", "all"] = Query(default="all"),
                     user: User = Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    q = select(HouseholdFact).where(HouseholdFact.household_id == user.household_id)
    if status != "all":
        q = q.where(HouseholdFact.status == status)
    rows = (await db.execute(q.order_by(HouseholdFact.status, HouseholdFact.topic, HouseholdFact.created_at))).scalars().all()
    where = await facts.addresses(db, user.household_id)
    return [facts.fact_out(f, where) for f in rows]


@router.get("/options")
async def fact_options(user: User = Depends(get_current_user)):
    return {"topics": list(facts.TOPICS), "agents": list(facts.AGENTS), "checks": facts.CHECKS}


@router.post("", status_code=201)
async def create_fact(body: FactIn, user: User = Depends(get_human_user), db: AsyncSession = Depends(get_db)):
    hh = user.household_id
    await _check_property(db, hh, body.property_id)
    n = (await db.execute(select(func.count()).select_from(HouseholdFact)
                          .where(HouseholdFact.household_id == hh))).scalar_one()
    if n >= facts.MAX_FACTS:
        raise HTTPException(409, f"{n} facts already (limit {facts.MAX_FACTS}); delete some first")
    f = HouseholdFact(household_id=hh, text=body.text.strip(), topic=body.topic, property_id=body.property_id,
                      agents=list(body.agents) or None, check_kind=body.check_kind, status="active", source="You",
                      created_by=user.id)
    db.add(f)
    await db.commit()
    await db.refresh(f)
    return facts.fact_out(f, await facts.addresses(db, hh))


@router.put("/{fact_id}")
async def update_fact(fact_id: uuid.UUID, body: FactUpdate, user: User = Depends(get_human_user),
                      db: AsyncSession = Depends(get_db)):
    hh = user.household_id
    f = await _get(db, hh, fact_id)
    if body.text is not None:
        f.text = body.text.strip()
    if body.topic is not None:
        f.topic = body.topic
    if body.clear_property:
        f.property_id = None
    elif body.property_id is not None:
        await _check_property(db, hh, body.property_id)
        f.property_id = body.property_id
    if body.agents is not None:
        f.agents = list(body.agents) or None
    if body.status is not None:
        f.status = body.status
    if body.clear_check:
        f.check_kind = None
    elif body.check_kind is not None:
        f.check_kind = body.check_kind
    f.updated_at = datetime.now(timezone.utc)
    await db.commit()
    await db.refresh(f)
    return facts.fact_out(f, await facts.addresses(db, hh))


@router.delete("/{fact_id}", status_code=204)
async def delete_fact(fact_id: uuid.UUID, user: User = Depends(get_human_user), db: AsyncSession = Depends(get_db)):
    await db.delete(await _get(db, user.household_id, fact_id))
    await db.commit()
