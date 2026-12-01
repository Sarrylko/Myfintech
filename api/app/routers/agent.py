"""AI agents: keys, the proposal approval queue, and the audit log.

  GET    /agent/action-types              what agents can propose, with JSON schemas
  POST   /agent/proposals                 create a proposal (agents with "propose", or people)
  GET    /agent/proposals                 list (?status=pending)
  GET    /agent/proposals/{id}
  POST   /agent/proposals/{id}/approve    person only: apply the change
  POST   /agent/proposals/{id}/reject     person only
  POST   /agent/proposals/{id}/revert     person only: undo an applied change
  GET    /agent/keys                      person only
  POST   /agent/keys                      person only: returns the key once
  DELETE /agent/keys/{id}                 person only: revoke
  GET    /agent/actions                   person only: audit log
  GET    /agent/events                    what happened and which agents it started (event bus)
"""

import uuid
from datetime import datetime, timedelta, timezone

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import BaseModel, Field, ValidationError
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.agent_auth import SCOPES, agent_key_id, generate_key
from app.core.database import get_db
from app.core.deps import get_current_user, get_human_user
from app.models.agent import AgentAction, AgentKey, AgentProposal
from app.models.user import User
from app.models.user import Household
from app.services.agent_control import BUILTIN_DAILY_CAP, KEY_DAILY_CAP, DailyCapReached, ensure_under_cap
from app.services import events
from app.services.proposals import ACTION_TYPES, ProposalError, parse_payload

router = APIRouter(prefix="/agent", tags=["agent"])

MAX_PENDING = 500


def _ts(v: datetime | None) -> str | None:
    return v.isoformat() if v else None


def _proposal_out(p: AgentProposal, key_names: dict[uuid.UUID, str]) -> dict:
    return {
        "id": str(p.id),
        "action_type": p.action_type,
        "title": p.title,
        "rationale": p.rationale,
        "payload": p.payload,
        "preview": p.preview,
        "status": p.status,
        "before": p.before,
        "after": p.after,
        "error": p.error,
        "agent_key_id": str(p.agent_key_id) if p.agent_key_id else None,
        "agent_name": key_names.get(p.agent_key_id) if p.agent_key_id else p.source,
        "created_at": _ts(p.created_at),
        "decided_at": _ts(p.decided_at),
        "decided_by": str(p.decided_by) if p.decided_by else None,
        "reverted_at": _ts(p.reverted_at),
    }


async def _key_names(db: AsyncSession, household_id: uuid.UUID) -> dict[uuid.UUID, str]:
    rows = (await db.execute(select(AgentKey.id, AgentKey.name).where(AgentKey.household_id == household_id))).all()
    return {r.id: r.name for r in rows}


async def _get_proposal(db: AsyncSession, user: User, proposal_id: uuid.UUID, lock: bool = False) -> AgentProposal:
    q = select(AgentProposal).where(AgentProposal.id == proposal_id, AgentProposal.household_id == user.household_id)
    if lock:
        q = q.with_for_update()
    p = (await db.execute(q)).scalar_one_or_none()
    if p is None:
        raise HTTPException(404, "Proposal not found")
    return p


def _log(db: AsyncSession, user: User, kind: str, proposal: AgentProposal, detail: str | None = None) -> None:
    db.add(AgentAction(household_id=user.household_id, user_id=user.id, kind=kind,
                       proposal_id=proposal.id, agent_key_id=proposal.agent_key_id, detail=detail))


# ─── Action types ────────────────────────────────────────────────────────────

@router.get("/action-types")
async def list_action_types(user: User = Depends(get_current_user)):
    return [
        {"action_type": name, "description": spec.description, "payload_schema": spec.payload.model_json_schema()}
        for name, spec in ACTION_TYPES.items()
    ]


# ─── Proposals ───────────────────────────────────────────────────────────────

class ProposalCreate(BaseModel):
    action_type: str
    title: str = Field(min_length=1, max_length=200)
    rationale: str | None = Field(default=None, max_length=4000)
    payload: dict


@router.post("/proposals", status_code=201)
async def create_proposal(
    body: ProposalCreate,
    request: Request,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    pending = (await db.execute(
        select(func.count()).select_from(AgentProposal)
        .where(AgentProposal.household_id == user.household_id, AgentProposal.status == "pending")
    )).scalar_one()
    if pending >= MAX_PENDING:
        raise HTTPException(429, f"{pending} proposals are already waiting for review")
    key_id = agent_key_id(request)
    if key_id:
        try:
            await ensure_under_cap(db, user.household_id, key_id=key_id)
        except DailyCapReached as e:
            raise HTTPException(429, str(e))
    try:
        payload = parse_payload(body.action_type, body.payload)
        preview = await ACTION_TYPES[body.action_type].preview(db, user.household_id, payload)
    except ValidationError as e:
        raise HTTPException(422, f"Invalid payload for {body.action_type}: {e.errors(include_url=False)}")
    except ProposalError as e:
        raise HTTPException(422, str(e))
    p = AgentProposal(
        household_id=user.household_id, agent_key_id=agent_key_id(request), action_type=body.action_type,
        title=body.title, rationale=body.rationale, payload=payload.model_dump(mode="json"), preview=preview,
    )
    db.add(p)
    await db.commit()
    await db.refresh(p)
    return _proposal_out(p, await _key_names(db, user.household_id))


@router.get("/proposals")
async def list_proposals(
    status: str | None = Query(default=None, pattern="^(pending|applied|rejected|failed|reverted)$"),
    limit: int = Query(default=100, ge=1, le=500),
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    q = select(AgentProposal).where(AgentProposal.household_id == user.household_id)
    if status:
        q = q.where(AgentProposal.status == status)
    rows = (await db.execute(q.order_by(AgentProposal.created_at.desc()).limit(limit))).scalars().all()
    names = await _key_names(db, user.household_id)
    return [_proposal_out(p, names) for p in rows]


@router.get("/proposals/{proposal_id}")
async def get_proposal(proposal_id: uuid.UUID, user: User = Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    return _proposal_out(await _get_proposal(db, user, proposal_id), await _key_names(db, user.household_id))


@router.post("/proposals/{proposal_id}/approve")
async def approve_proposal(proposal_id: uuid.UUID, user: User = Depends(get_human_user), db: AsyncSession = Depends(get_db)):
    p = await _get_proposal(db, user, proposal_id, lock=True)
    if p.status != "pending":
        raise HTTPException(409, f"Proposal is {p.status}, not pending")
    spec = ACTION_TYPES.get(p.action_type)
    now = datetime.now(timezone.utc)
    try:
        if spec is None:
            raise ProposalError(f"Unknown action_type '{p.action_type}'")
        before, after = await spec.apply(db, user.household_id, spec.payload.model_validate(p.payload))
    except (ProposalError, ValidationError) as e:
        await db.rollback()
        p = await _get_proposal(db, user, proposal_id, lock=True)
        p.status, p.error, p.decided_at, p.decided_by = "failed", str(e), now, user.id
        _log(db, user, "apply_failed", p, str(e))
        await db.commit()
        raise HTTPException(422, f"Couldn't apply: {e}")
    p.status, p.before, p.after, p.decided_at, p.decided_by = "applied", before, after, now, user.id
    _log(db, user, "approve", p)
    follow = events.approved_payload(p)
    if events.approval_matters(follow):
        await events.emit(db, user.household_id, "proposal.approved", follow, source="You")
    await db.commit()
    return _proposal_out(p, await _key_names(db, user.household_id))


class RejectBody(BaseModel):
    reason: str | None = Field(default=None, max_length=1000)


@router.post("/proposals/{proposal_id}/reject")
async def reject_proposal(
    proposal_id: uuid.UUID,
    body: RejectBody | None = None,
    user: User = Depends(get_human_user),
    db: AsyncSession = Depends(get_db),
):
    p = await _get_proposal(db, user, proposal_id, lock=True)
    if p.status != "pending":
        raise HTTPException(409, f"Proposal is {p.status}, not pending")
    reason = body.reason if body else None
    p.status, p.error, p.decided_at, p.decided_by = "rejected", reason, datetime.now(timezone.utc), user.id
    _log(db, user, "reject", p, reason)
    await db.commit()
    return _proposal_out(p, await _key_names(db, user.household_id))


@router.post("/proposals/{proposal_id}/revert")
async def revert_proposal(proposal_id: uuid.UUID, user: User = Depends(get_human_user), db: AsyncSession = Depends(get_db)):
    p = await _get_proposal(db, user, proposal_id, lock=True)
    if p.status != "applied":
        raise HTTPException(409, f"Only applied proposals can be reverted (this one is {p.status})")
    try:
        result = await ACTION_TYPES[p.action_type].revert(db, user.household_id, p.before, p.after or {})
    except ProposalError as e:
        await db.rollback()
        raise HTTPException(409, str(e))
    p.status, p.reverted_at = "reverted", datetime.now(timezone.utc)
    _log(db, user, "revert", p, str(result))
    await db.commit()
    return {**_proposal_out(p, await _key_names(db, user.household_id)), "revert_result": result}


# ─── Keys ────────────────────────────────────────────────────────────────────

def _key_out(k: AgentKey) -> dict:
    return {
        "id": str(k.id), "name": k.name, "key_prefix": k.key_prefix, "scopes": list(k.scopes or []),
        "created_at": _ts(k.created_at), "last_used_at": _ts(k.last_used_at),
        "expires_at": _ts(k.expires_at), "revoked_at": _ts(k.revoked_at),
    }


class KeyCreate(BaseModel):
    name: str = Field(min_length=1, max_length=100)
    scopes: list[str] = Field(default_factory=lambda: ["read"], min_length=1)
    expires_in_days: int | None = Field(default=None, ge=1, le=3650)


@router.get("/keys")
async def list_keys(user: User = Depends(get_human_user), db: AsyncSession = Depends(get_db)):
    rows = (await db.execute(
        select(AgentKey).where(AgentKey.household_id == user.household_id).order_by(AgentKey.created_at.desc())
    )).scalars().all()
    return [_key_out(k) for k in rows]


@router.post("/keys", status_code=201)
async def create_key(body: KeyCreate, user: User = Depends(get_human_user), db: AsyncSession = Depends(get_db)):
    bad = sorted(set(body.scopes) - set(SCOPES))
    if bad:
        raise HTTPException(422, f"Unknown scopes {bad}; allowed: {list(SCOPES)}")
    key, prefix, key_hash = generate_key()
    k = AgentKey(
        household_id=user.household_id, user_id=user.id, name=body.name, key_prefix=prefix, key_hash=key_hash,
        scopes=sorted(set(body.scopes)),
        expires_at=datetime.now(timezone.utc) + timedelta(days=body.expires_in_days) if body.expires_in_days else None,
    )
    db.add(k)
    await db.commit()
    await db.refresh(k)
    return {**_key_out(k), "key": key}


@router.delete("/keys/{key_id}", status_code=204)
async def revoke_key(key_id: uuid.UUID, user: User = Depends(get_human_user), db: AsyncSession = Depends(get_db)):
    k = (await db.execute(
        select(AgentKey).where(AgentKey.id == key_id, AgentKey.household_id == user.household_id)
    )).scalar_one_or_none()
    if k is None:
        raise HTTPException(404, "Key not found")
    if k.revoked_at is None:
        k.revoked_at = datetime.now(timezone.utc)
        await db.commit()


# ─── Audit log ───────────────────────────────────────────────────────────────

# ─── Kill switch ─────────────────────────────────────────────────────────────

class PauseBody(BaseModel):
    paused: bool


@router.get("/pause")
async def get_pause(user: User = Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    paused = (await db.execute(select(Household.agents_paused).where(Household.id == user.household_id))).scalar()
    return {"paused": bool(paused), "key_daily_cap": KEY_DAILY_CAP, "builtin_daily_cap": BUILTIN_DAILY_CAP}


@router.put("/pause")
async def set_pause(body: PauseBody, user: User = Depends(get_human_user), db: AsyncSession = Depends(get_db)):
    hh = (await db.execute(select(Household).where(Household.id == user.household_id))).scalar_one()
    hh.agents_paused = body.paused
    db.add(AgentAction(household_id=user.household_id, user_id=user.id, kind="pause" if body.paused else "resume",
                       detail="All agents paused" if body.paused else "Agents resumed"))
    await db.commit()
    return {"paused": hh.agents_paused}


@router.get("/actions")
async def list_actions(
    agent_key: uuid.UUID | None = Query(default=None),
    limit: int = Query(default=200, ge=1, le=1000),
    user: User = Depends(get_human_user),
    db: AsyncSession = Depends(get_db),
):
    q = select(AgentAction).where(AgentAction.household_id == user.household_id)
    if agent_key:
        q = q.where(AgentAction.agent_key_id == agent_key)
    rows = (await db.execute(q.order_by(AgentAction.created_at.desc()).limit(limit))).scalars().all()
    names = await _key_names(db, user.household_id)
    return [
        {"id": str(a.id), "kind": a.kind, "agent_name": names.get(a.agent_key_id) if a.agent_key_id else None,
         "user_id": str(a.user_id) if a.user_id else None, "method": a.method, "path": a.path, "query": a.query,
         "status_code": a.status_code, "duration_ms": a.duration_ms,
         "proposal_id": str(a.proposal_id) if a.proposal_id else None, "detail": a.detail,
         "created_at": _ts(a.created_at)}
        for a in rows
    ]


# ─── Events (Phase 4 event bus) ──────────────────────────────────────────────

@router.get("/events")
async def list_events(
    status: str | None = Query(default=None, pattern="^(pending|done|skipped|failed)$"),
    limit: int = Query(default=100, ge=1, le=500),
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    from app.models.agent import AgentEvent

    q = select(AgentEvent).where(AgentEvent.household_id == user.household_id)
    if status:
        q = q.where(AgentEvent.status == status)
    rows = (await db.execute(q.order_by(AgentEvent.created_at.desc()).limit(limit))).scalars().all()
    return [events.event_out(e) for e in rows]
