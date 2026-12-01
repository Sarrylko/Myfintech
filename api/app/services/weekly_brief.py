"""Weekly brief (Phase 3, agent 7).

One summary a week across the other agents, as a review-only "weekly.brief" item at the top of the
approval queue: what's waiting, what the agents did, where taxes stand, what's coming up, data
health and the local AI's status. The local model writes a short summary paragraph from those
facts when the GPU PC is on; everything else is assembled from the database.
"""

import asyncio
import logging
import uuid
from collections import Counter
from datetime import date, datetime, timedelta, timezone

from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.models.agent import AgentProposal, DocumentIntake
from app.models.insurance import InsurancePolicy
from app.models.tax_profile import TaxSnapshot
from app.services import data_health, local_llm, property_watchdog, tax_watcher
from app.services import facts as household_facts
from app.services.proposals import ACTION_TYPES, parse_payload
from app.worker import celery_app
from app.services.agent_control import AgentsPaused, ensure_running, ensure_under_cap

log = logging.getLogger(__name__)

SOURCE = "Weekly brief"
SUPERSEDED = "Replaced by a newer weekly brief"
LABEL = {
    "document.intake": "from documents", "document.crosscheck": "tax form checks",
    "reconciliation.report": "reconciliation report", "merchant.categorize": "merchants to categorize",
    "transaction.categorize": "categorize transactions", "tax.watch": "tax watch", "property.watch": "property watch",
    "property.land_value.set": "land values", "lease.update": "lease updates", "lease.create": "new leases",
    "insurance.policy.update": "insurance updates", "salary.withholding.upsert": "salary figures",
    "property.expense.add": "property expenses", "lease.payment.add": "rent payments", "rule.create": "rules",
}

SUMMARY_PROMPT = """You write a 2-3 sentence weekly summary of a household's finances for its owners,
from the facts given. Lead with what needs their attention. Plain words, no greeting, no
headings, no invented numbers. Return only the summary text."""


def _money(v: float) -> str:
    return f"${abs(v):,.0f}"


async def _waiting(db: AsyncSession, hh: uuid.UUID, now: datetime) -> list[str]:
    rows = (await db.execute(select(AgentProposal.action_type, AgentProposal.created_at).where(
        AgentProposal.household_id == hh, AgentProposal.status == "pending",
        AgentProposal.action_type != "weekly.brief"))).all()
    if not rows:
        return ["Nothing waiting for approval."]
    counts = Counter(a for a, _ in rows)
    oldest = min(c for _, c in rows)
    days = (now - oldest).days
    return ([f"{len(rows)} item(s) waiting on the Approvals tab" + (f"; the oldest is {days} days old" if days >= 3 else "")]
            + [f"{n} {LABEL.get(a, a)}" for a, n in counts.most_common()])


async def _done(db: AsyncSession, hh: uuid.UUID, since: datetime) -> list[str]:
    lines = []
    decided = (await db.execute(select(AgentProposal.status, func.count()).where(
        AgentProposal.household_id == hh, AgentProposal.decided_at >= since,
        AgentProposal.decided_by.isnot(None)).group_by(AgentProposal.status))).all()
    d = dict(decided)
    if d:
        lines.append(f"You approved or reviewed {d.get('applied', 0)} and rejected {d.get('rejected', 0)} item(s).")
    # Items replaced by a newer run of the same agent aren't news; count what's left
    filed = (await db.execute(select(AgentProposal.source, func.count()).where(
        AgentProposal.household_id == hh, AgentProposal.created_at >= since,
        AgentProposal.source.isnot(None), AgentProposal.source != SOURCE,
        or_(AgentProposal.error.is_(None), ~AgentProposal.error.ilike("replaced by%")))
        .group_by(AgentProposal.source))).all()
    for source, n in filed:
        lines.append(f"{source}: {n} new item(s).")
    # Each document once, at its latest reading
    runs = (await db.execute(select(DocumentIntake.doc_id, DocumentIntake.status).where(
        DocumentIntake.household_id == hh, DocumentIntake.created_at >= since)
        .order_by(DocumentIntake.created_at))).all()
    latest = {doc_id: status for doc_id, status in runs}
    if latest:
        counts = Counter(latest.values())
        lines.append(f"{len(latest)} document(s) read: " +
                     ", ".join(f"{n} {s.replace('_', ' ')}" for s, n in counts.most_common()) + ".")
    return lines or ["No agent activity this week."]


async def _taxes(db: AsyncSession, hh: uuid.UUID, today: date) -> list[str]:
    snaps = (await db.execute(select(TaxSnapshot).where(
        TaxSnapshot.household_id == hh, TaxSnapshot.year == today.year).order_by(TaxSnapshot.taken_on))).scalars().all()
    if not snaps:
        return ["No tax snapshot yet (the tax watcher saves one on the 5th)."]
    last = snaps[-1].figures
    bal = last["balance"]["total"]
    line = (f"{today.year}: refund of about {_money(bal)}" if bal < 0 else f"{today.year}: about {_money(bal)} owed")
    line += f" as of {snaps[-1].taken_on} (federal {_money(last['balance']['federal'])}, state {_money(last['balance']['state'])})."
    lines = [line, "Safe harbor met." if last["safe_harbor"].get("met") else
             f"Safe harbor short by {_money(last['safe_harbor'].get('shortfall', 0))}."]
    if len(snaps) > 1:
        prev = snaps[-2]
        delta = bal - prev.figures["balance"]["total"]
        if abs(delta) >= 1:
            lines.append(f"Change since {prev.taken_on}: {'+' if delta > 0 else '−'}{_money(delta)} "
                         f"({'more owed' if delta > 0 else 'better for you'}).")
    return lines


async def _coming_up(db: AsyncSession, hh: uuid.UUID, today: date) -> list[str]:
    lines = []
    for tax_year in (today.year - 1, today.year):
        for due in tax_watcher._due_dates(tax_year):
            if 0 <= (due - today).days <= 30:
                lines.append(f"{due:%b %-d}: estimated tax due ({tax_year} tax year).")
    by_unit = await property_watchdog._leases(db, hh)
    for r in property_watchdog._renewals(by_unit, today):
        lines.append(f"{r['when']}: {r['label'].split(' (')[0]} at {r['property']}.")
    pols = (await db.execute(select(InsurancePolicy).where(
        InsurancePolicy.household_id == hh, InsurancePolicy.is_active == True,  # noqa: E712
        InsurancePolicy.renewal_date.between(today, today + timedelta(days=45))))).scalars().all()
    for p in pols:
        lines.append(f"{p.renewal_date}: {p.provider} {p.policy_type.replace('_', ' ')} policy renews.")
    return sorted(lines) or ["Nothing due in the next 30 days (leases: 90 days)."]


async def build(db: AsyncSession, hh: uuid.UUID, today: date | None = None) -> dict:
    today = today or date.today()
    now = datetime.now(timezone.utc)
    since = now - timedelta(days=7)
    issues = await data_health.issues(db, hh, today)
    sev = Counter(i["severity"] for i in issues)
    health = ([f"{len(issues)} data problem(s) on the Data health tab: " +
               ", ".join(f"{sev[s]} {s}" for s in ("high", "medium", "low") if sev[s]) + "."] +
              [f"High: {i['title']}" for i in issues if i["severity"] == "high"][:5]) if issues else ["No data problems."]
    ai = await local_llm.status()
    ai_lines = [f"Local AI ({ai['local_model']}): {'online' if ai['local_llm'].get('online') else 'offline'}; "
                f"document search: {'online' if ai['rag'].get('online') else 'offline'}."]
    sections = [
        {"title": "Waiting for you", "lines": await _waiting(db, hh, now)},
        {"title": "This week", "lines": await _done(db, hh, since)},
        {"title": "Taxes", "lines": await _taxes(db, hh, today)},
        {"title": "Coming up", "lines": await _coming_up(db, hh, today)},
        {"title": "Data health", "lines": health},
        {"title": "Systems", "lines": ai_lines},
    ]
    summary = None
    if ai["local_llm"].get("online"):
        facts = "\n".join(f"{s['title']}: " + " ".join(s["lines"]) for s in sections)
        rules = household_facts.for_prompt(await household_facts.relevant(db, hh, agent=SOURCE),
                                           await household_facts.addresses(db, hh))
        try:
            summary = (await local_llm.chat([{"role": "system", "content": SUMMARY_PROMPT +
                                              (f"\n\n{rules}" if rules else "")},
                                             {"role": "user", "content": facts}], temperature=0.3, num_ctx=4096)).strip()[:2000]
        except Exception as e:  # noqa: BLE001 — the brief is still useful without it
            log.warning("Weekly brief summary failed: %s", e)
    return {"week_of": (today - timedelta(days=today.weekday())).isoformat(), "summary": summary, "sections": sections}


async def publish(db: AsyncSession, hh: uuid.UUID, today: date | None = None) -> dict:
    await ensure_running(db, hh)
    brief = await build(db, hh, today)
    for old in (await db.execute(select(AgentProposal).where(
            AgentProposal.household_id == hh, AgentProposal.action_type == "weekly.brief",
            AgentProposal.status == "pending"))).scalars().all():
        old.status, old.error, old.decided_at = "rejected", SUPERSEDED, datetime.now(timezone.utc)
    payload = parse_payload("weekly.brief", brief)
    preview = await ACTION_TYPES["weekly.brief"].preview(db, hh, payload)
    p = AgentProposal(household_id=hh, source=SOURCE, action_type="weekly.brief",
                      title=f"Weekly brief: week of {brief['week_of']}",
                      rationale="A summary across the agents. Marking it reviewed changes nothing.",
                      payload=payload.model_dump(mode="json"), preview=preview)
    db.add(p)
    await db.commit()
    return {"report_id": str(p.id), **brief}


@celery_app.task(name="app.services.weekly_brief.publish_all")
def publish_all() -> None:
    from sqlalchemy import create_engine, text
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

    engine = create_engine(settings.database_url_sync)
    with engine.connect() as conn:
        ids = [r[0] for r in conn.execute(text("select distinct household_id from accounts"))]
    engine.dispose()

    async def _go(hh):
        eng = create_async_engine(settings.database_url, pool_pre_ping=True)
        try:
            async with async_sessionmaker(eng, expire_on_commit=False)() as db:
                return await publish(db, hh)
        finally:
            await eng.dispose()

    for hh in ids:
        try:
            asyncio.run(_go(hh))
        except AgentsPaused:
            log.info("Weekly brief for %s skipped: agents are paused", hh)
        except Exception as e:  # noqa: BLE001 — one household's failure shouldn't stop the rest
            log.warning("Weekly brief failed for %s: %s", hh, e)
