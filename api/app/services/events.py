"""Event bus (Phase 4): agents react to what happens in the app.

Code that does something agents care about calls `emit()` inside its own transaction. After that
transaction commits, the worker runs `dispatch_event`, which hands the event to every agent
registered for its type in HANDLERS. The events table is the log (AI Agents page → Events).

  document.uploaded    → document intake agent
  sync.completed       → categorizer (only the transactions that sync added)
  statement.received   → reconciliation agent, property watchdog
  proposal.approved    → an approved rule: categorizer proposes fixing older matching transactions
                         a lease change: property watchdog

Events with a `dedupe_key` wait `delay` seconds and merge while pending, so eight accounts syncing
in the morning start the categorizer once. Agents still check the kill switch and their daily caps
themselves; while agents are paused only intake is started (it marks the document "Agents paused").
A sweeper re-sends events that were missed (worker or Redis down when the commit happened).
"""

import asyncio
import logging
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Callable

from sqlalchemy import delete, event as sa_event, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.models.agent import AgentEvent, AgentProposal
from app.services.agent_control import PAUSED_MESSAGE, agents_paused
from app.worker import celery_app

log = logging.getLogger(__name__)

MAX_WAIT = timedelta(minutes=30)   # a merged burst is handled at most this long after its first event
STUCK_AFTER = timedelta(minutes=5)  # pending this long past due → the sweeper re-sends it
KEEP_FOR = timedelta(days=180)

EVENT_LABELS = {
    "document.uploaded": "Document uploaded",
    "sync.completed": "Accounts synced",
    "statement.received": "Owner statement read",
    "proposal.approved": "Change approved",
}


def _now() -> datetime:
    return datetime.now(timezone.utc)


# ─── Handlers ─────────────────────────────────────────────────────────────────
# Each takes (household_id, payload) and queues the agent's own task. It returns a short note of
# what it asked for, or None when the event doesn't concern it.

@dataclass(frozen=True)
class Handler:
    agent: str
    run: Callable[[str, dict], str | None]
    when_paused: bool = False


def _intake(hh: str, p: dict) -> str | None:
    from app.services.document_intake import run_intake_task
    run_intake_task.delay(p["intake_id"])
    return f"Reading {p.get('filename') or 'the document'}"


def _categorize(hh: str, p: dict) -> str | None:
    from app.services.categorizer import run_categorizer
    n = p.get("transactions_added") or 0
    if not n:
        return None
    run_categorizer.delay(hh, None, p.get("added_since"))
    return f"Categorizing the {n} new transaction(s)"


def _reconcile(hh: str, p: dict) -> str | None:
    from app.services.reconciliation import reconcile_household
    reconcile_household.delay(hh)
    return "Matching statements against the bank and leases"


def _property_watch(hh: str, p: dict) -> str | None:
    from app.services.property_watchdog import watch_household
    watch_household.delay(hh)
    return "Checking spending, renewals and vacancies"


def _rule_backfill(hh: str, p: dict) -> str | None:
    ids = p.get("rule_ids") or []
    if not ids:
        return None
    from app.services.categorizer import backfill_rules
    backfill_rules.delay(hh, ids)
    return "Looking for older uncategorized transactions the new rule matches"


def _lease_changed(hh: str, p: dict) -> str | None:
    if not set(p.get("item_types") or []) & LEASE_TYPES:
        return None
    return _property_watch(hh, p)


LEASE_TYPES = {"lease.update", "lease.create"}

HANDLERS: dict[str, list[Handler]] = {
    "document.uploaded": [Handler("Document intake agent", _intake, when_paused=True)],
    "sync.completed": [Handler("Categorizer agent", _categorize)],
    "statement.received": [Handler("Reconciliation agent", _reconcile), Handler("Property watchdog", _property_watch)],
    "proposal.approved": [Handler("Categorizer agent", _rule_backfill), Handler("Property watchdog", _lease_changed)],
}


# ─── Merging a burst ─────────────────────────────────────────────────────────

def _merge_sync(old: dict, new: dict) -> dict:
    since = [s for s in (old.get("added_since"), new.get("added_since")) if s]
    return {"accounts": sorted(set(old.get("accounts") or []) | set(new.get("accounts") or [])),
            "transactions_added": (old.get("transactions_added") or 0) + (new.get("transactions_added") or 0),
            "added_since": min(since) if since else None}


def _merge_statements(old: dict, new: dict) -> dict:
    docs = list(old.get("documents") or [])
    docs += [d for d in new.get("documents") or [] if d not in docs]
    return {"documents": docs}


MERGERS: dict[str, Callable[[dict, dict], dict]] = {
    "sync.completed": _merge_sync,
    "statement.received": _merge_statements,
}


# ─── Emitting ────────────────────────────────────────────────────────────────

def _send(event_id: str, countdown: float = 0) -> None:
    """Hand an event to the worker. Tests replace this. A failure is fine: the sweeper re-sends."""
    try:
        dispatch_event.apply_async((event_id,), countdown=max(0.0, countdown))
    except Exception as e:  # noqa: BLE001
        log.warning("Couldn't queue event %s (the sweeper will retry): %s", event_id, e)


def _on_commit(session) -> None:
    for event_id, countdown in session.info.pop("agent_events", []):
        _send(event_id, countdown)


def _send_after_commit(db: AsyncSession, event_id: uuid.UUID, countdown: float) -> None:
    sync = db.sync_session
    sync.info.setdefault("agent_events", []).append((str(event_id), countdown))
    if not sync.info.get("agent_events_hooked"):
        sa_event.listen(sync, "after_commit", _on_commit)
        sync.info["agent_events_hooked"] = True


async def _pending(db: AsyncSession, hh: uuid.UUID, type_: str, key: str) -> AgentEvent | None:
    return (await db.execute(select(AgentEvent).where(
        AgentEvent.household_id == hh, AgentEvent.type == type_, AgentEvent.dedupe_key == key,
        AgentEvent.status == "pending").with_for_update())).scalar_one_or_none()


def _fold(ev: AgentEvent, payload: dict, delay: float) -> None:
    merge = MERGERS.get(ev.type)
    ev.payload = merge(ev.payload or {}, payload) if merge else (ev.payload or {})
    ev.merged = (ev.merged or 0) + 1
    created = ev.created_at or _now()
    ev.due_at = min(created + MAX_WAIT, _now() + timedelta(seconds=delay))


async def emit(db: AsyncSession, household_id: uuid.UUID, type_: str, payload: dict | None = None, *,
               source: str | None = None, dedupe_key: str | None = None, delay: float = 0) -> AgentEvent | None:
    """Record an event in the caller's transaction; it's dispatched once the caller commits.
    Never raises: a failed emit must not undo the work that raised it."""
    payload = payload or {}
    try:
        async with db.begin_nested():
            if dedupe_key:
                ev = await _pending(db, household_id, type_, dedupe_key)
                if ev is not None:
                    _fold(ev, payload, delay)
                    await db.flush()
                    return ev   # already queued; the dispatcher re-checks due_at
            ev = AgentEvent(household_id=household_id, type=type_, source=source, payload=payload,
                            dedupe_key=dedupe_key, due_at=_now() + timedelta(seconds=delay))
            db.add(ev)
            await db.flush()
        _send_after_commit(db, ev.id, delay)
        return ev
    except IntegrityError:
        # Another transaction created the pending event for this key first: merge into it
        try:
            async with db.begin_nested():
                ev = await _pending(db, household_id, type_, dedupe_key or "")
                if ev is not None:
                    _fold(ev, payload, delay)
                    await db.flush()
                return ev
        except Exception as e:  # noqa: BLE001
            log.warning("Couldn't merge event %s for %s: %s", type_, household_id, e)
    except Exception as e:  # noqa: BLE001
        log.warning("Couldn't record event %s for %s: %s", type_, household_id, e)
    return None


def approved_payload(p: AgentProposal) -> dict:
    """What a follow-up needs to know about an approved proposal: the kinds of change and new rules."""
    items = (p.after or {}).get("items")
    if items is None:
        items = [{"action_type": p.action_type, "after": p.after or {}}]
    types = [i.get("action_type") for i in items]
    rules = [i["after"]["rule_id"] for i in items
             if i.get("action_type") == "rule.create" and (i.get("after") or {}).get("rule_id")]
    return {"proposal_id": str(p.id), "action_type": p.action_type, "title": p.title,
            "item_types": types, "rule_ids": rules}


def approval_matters(payload: dict) -> bool:
    return bool(payload.get("rule_ids")) or bool(set(payload.get("item_types") or []) & LEASE_TYPES)


# ─── Dispatching ─────────────────────────────────────────────────────────────

async def handle(db: AsyncSession, event_id: uuid.UUID) -> AgentEvent | None:
    """Run the handlers for one pending event. Returns None if it's gone, handled, or not due yet."""
    ev = (await db.execute(select(AgentEvent).where(AgentEvent.id == event_id, AgentEvent.status == "pending")
                           .with_for_update(skip_locked=True))).scalar_one_or_none()
    if ev is None:
        return None
    wait = (ev.due_at - _now()).total_seconds()
    if wait > 1:   # merged into after it was queued: wait for the rest of the burst
        await db.commit()
        _send(str(ev.id), wait)
        return None

    paused = await agents_paused(db, ev.household_id)
    results: list[dict[str, Any]] = []
    for h in HANDLERS.get(ev.type, []):
        if paused and not h.when_paused:
            continue
        try:
            note = h.run(str(ev.household_id), ev.payload or {})
        except Exception as e:  # noqa: BLE001
            log.exception("Event %s: %s failed", ev.id, h.agent)
            results.append({"agent": h.agent, "ok": False, "note": str(e)[:300]})
            continue
        if note:
            results.append({"agent": h.agent, "ok": True, "note": note})

    ev.result, ev.handled_at = results, _now()
    if results and not any(r["ok"] for r in results):
        ev.status, ev.error = "failed", "; ".join(r["note"] for r in results)
    elif results:
        ev.status = "done"
    else:
        ev.status, ev.error = "skipped", PAUSED_MESSAGE if paused else "Nothing for the agents to do"
    await db.commit()
    return ev


async def sweep(db: AsyncSession) -> dict:
    """Re-send events stuck in pending, and drop old handled ones."""
    stuck = (await db.execute(select(AgentEvent.id).where(
        AgentEvent.status == "pending", AgentEvent.due_at < _now() - STUCK_AFTER))).scalars().all()
    for eid in stuck:
        _send(str(eid))
    gone = await db.execute(delete(AgentEvent).where(AgentEvent.status != "pending",
                                                     AgentEvent.created_at < _now() - KEEP_FOR))
    await db.commit()
    return {"resent": len(stuck), "deleted": gone.rowcount or 0}


def _run(coro_fn):
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

    async def _go():
        engine = create_async_engine(settings.database_url, pool_pre_ping=True)
        try:
            async with async_sessionmaker(engine, expire_on_commit=False)() as db:
                return await coro_fn(db)
        finally:
            await engine.dispose()

    return asyncio.run(_go())


@celery_app.task(name="app.services.events.dispatch_event")
def dispatch_event(event_id: str) -> dict | None:
    ev = _run(lambda db: handle(db, uuid.UUID(event_id)))
    if ev is None:
        return None
    log.info("Event %s (%s): %s %s", ev.id, ev.type, ev.status, ev.result)
    return {"status": ev.status, "result": ev.result}


@celery_app.task(name="app.services.events.sweep_events")
def sweep_events() -> dict:
    return _run(sweep)


def event_out(ev: AgentEvent) -> dict:
    return {
        "id": str(ev.id), "type": ev.type, "label": EVENT_LABELS.get(ev.type, ev.type), "source": ev.source,
        "payload": ev.payload, "merged": ev.merged, "status": ev.status, "result": ev.result, "error": ev.error,
        "created_at": ev.created_at.isoformat() if ev.created_at else None,
        "handled_at": ev.handled_at.isoformat() if ev.handled_at else None,
    }
