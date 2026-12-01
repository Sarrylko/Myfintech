"""Kill switch and daily write caps."""

import pytest
from fastapi import HTTPException
from starlette.requests import Request

from app.core.agent_auth import authenticate_agent, generate_key
from app.models.agent import AgentKey, AgentProposal
from app.services import agent_control as ac
from app.services import reconciliation, tax_watcher, weekly_brief


async def _key(db, hh, user, scopes=("read", "propose")):
    key, prefix, digest = generate_key()
    k = AgentKey(household_id=hh.id, user_id=user.id, name="test", key_prefix=prefix, key_hash=digest,
                 scopes=list(scopes))
    db.add(k)
    await db.flush()
    return key, k


def _request(key: str, method="GET", path="/api/v1/accounts") -> Request:
    return Request({"type": "http", "method": method, "path": path, "query_string": b"",
                    "headers": [(b"authorization", f"Bearer {key}".encode())], "client": ("127.0.0.1", 1)})


async def test_key_works_until_paused(db, make):
    hh = await make.household()
    user = await make.user(hh)
    key, _ = await _key(db, hh, user)
    assert (await authenticate_agent(_request(key), db)).id == user.id
    hh.agents_paused = True
    await db.flush()
    with pytest.raises(HTTPException) as e:
        await authenticate_agent(_request(key), db)
    assert e.value.status_code == 403 and "paused" in e.value.detail.lower()


async def test_pause_is_per_household(db, make):
    mine, other = await make.household(), await make.household()
    other.agents_paused = True
    user = await make.user(mine)
    key, _ = await _key(db, mine, user)
    await db.flush()
    assert (await authenticate_agent(_request(key), db)).id == user.id


@pytest.mark.parametrize("agent", [reconciliation.reconcile, tax_watcher.watch, weekly_brief.publish])
async def test_built_in_agents_stop_when_paused(db, make, agent):
    hh = await make.household()
    hh.agents_paused = True
    await db.flush()
    with pytest.raises(ac.AgentsPaused):
        await agent(db, hh.id)


async def test_key_daily_cap(db, make):
    hh = await make.household()
    _, k = await _key(db, hh, await make.user(hh))
    for i in range(ac.KEY_DAILY_CAP - 1):
        db.add(AgentProposal(household_id=hh.id, agent_key_id=k.id, action_type="tax.watch", title=f"t{i}", payload={}))
    await db.flush()
    await ac.ensure_under_cap(db, hh.id, key_id=k.id)          # one left
    db.add(AgentProposal(household_id=hh.id, agent_key_id=k.id, action_type="tax.watch", title="last", payload={}))
    await db.flush()
    with pytest.raises(ac.DailyCapReached):
        await ac.ensure_under_cap(db, hh.id, key_id=k.id)


async def test_built_in_daily_cap_is_per_agent(db, make):
    hh = await make.household()
    for i in range(ac.BUILTIN_DAILY_CAP):
        db.add(AgentProposal(household_id=hh.id, source="Categorizer agent", action_type="tax.watch",
                             title=f"t{i}", payload={}))
    await db.flush()
    with pytest.raises(ac.DailyCapReached):
        await ac.ensure_under_cap(db, hh.id, source="Categorizer agent")
    await ac.ensure_under_cap(db, hh.id, source="Tax watcher")   # other agents unaffected
