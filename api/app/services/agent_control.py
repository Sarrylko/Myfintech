"""Controls over all agents: the kill switch and daily write caps.

Kill switch: Household.agents_paused. While it's on, agent keys are refused (agent_auth) and every
built-in agent stops before doing anything (`ensure_running`).

Write caps: at most KEY_DAILY_CAP proposals per agent key and BUILTIN_DAILY_CAP per built-in agent
in any 24 hours, so a runaway agent can't flood the approval queue.
"""

import uuid
from datetime import datetime, timedelta, timezone

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.agent import AgentProposal
from app.models.user import Household

KEY_DAILY_CAP = 50
BUILTIN_DAILY_CAP = 100
PAUSED_MESSAGE = "All agents are paused (AI Agents page → Resume agents)."


class AgentsPaused(RuntimeError):
    pass


class DailyCapReached(RuntimeError):
    pass


async def agents_paused(db: AsyncSession, hh: uuid.UUID) -> bool:
    return bool((await db.execute(select(Household.agents_paused).where(Household.id == hh))).scalar())


async def ensure_running(db: AsyncSession, hh: uuid.UUID) -> None:
    if await agents_paused(db, hh):
        raise AgentsPaused(PAUSED_MESSAGE)


async def proposals_today(db: AsyncSession, hh: uuid.UUID, *, source: str | None = None,
                          key_id: uuid.UUID | None = None) -> int:
    since = datetime.now(timezone.utc) - timedelta(hours=24)
    q = select(func.count()).select_from(AgentProposal).where(AgentProposal.household_id == hh,
                                                              AgentProposal.created_at >= since)
    q = q.where(AgentProposal.agent_key_id == key_id) if key_id else q.where(AgentProposal.source == source)
    return (await db.execute(q)).scalar_one()


async def ensure_under_cap(db: AsyncSession, hh: uuid.UUID, *, source: str | None = None,
                           key_id: uuid.UUID | None = None) -> None:
    cap = KEY_DAILY_CAP if key_id else BUILTIN_DAILY_CAP
    n = await proposals_today(db, hh, source=source, key_id=key_id)
    if n >= cap:
        who = "This agent key" if key_id else source
        raise DailyCapReached(f"{who} has made {n} proposals in the last 24 hours (limit {cap}); "
                              "try again later or review the queue first.")
