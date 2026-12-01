"""Property watchdog (Phase 3, agent 5).

Watches the rentals and puts one review-only "property.watch" report in the approval queue:

  spend     any expense of SPEND_LIMIT or more on a managed property that isn't a management or
            leasing fee; at a property with a "manager_spend_approval" household fact (the manager must
            get approval before spending anything), every such expense, whatever the amount
  renewal   a lease ending within RENEWAL_DAYS with no later lease on the unit
  vacancy   a rental unit with no lease covering today: days vacant and rent lost so far

For items that need the manager, the household's LOCAL model drafts a short email to copy and
send (Hybrid AI). The checks need no AI; if the GPU PC is off, the report goes out without drafts.
A finding someone has reviewed isn't raised again.
"""

import asyncio
import json
import logging
import uuid
from collections import defaultdict
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal

from sqlalchemy import and_, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.models.agent import AgentProposal
from app.models.property import Property
from app.models.property_details import MaintenanceExpense
from app.models.rental import Lease, Tenant, Unit
from app.services import facts, local_llm
from app.services.proposals import ACTION_TYPES, parse_payload
from app.worker import celery_app
from app.services.agent_control import AgentsPaused, ensure_running, ensure_under_cap

log = logging.getLogger(__name__)

SOURCE = "Property watchdog"
SUPERSEDED = "Replaced by a newer property watch"
SPEND_LIMIT = Decimal("250")
SPEND_SINCE = date(2026, 6, 1)        # earlier spending was reviewed by hand
SPEND_LOOKBACK_DAYS = 180
RENEWAL_DAYS = 90
FEE_CATEGORIES = ("management_fee", "leasing_fee")
APPROVAL_CHECK = "manager_spend_approval"

EMAIL_PROMPT = """You write short, polite, firm emails from a rental property owner to their property
manager. Use only the facts given; don't invent amounts, dates, names or reasons. No greeting name
(write "Hi,"), and sign off "Thanks," followed by "[Your name]". Keep it under 150 words.
Return only this JSON object: {"subject": string, "body": string}"""


def _m(v) -> str:
    return f"{Decimal(v):,.2f}"


def _lease_covers(lz: Lease, day: date) -> bool:
    end = lz.lease_end
    # A move-out date before the lease even starts is a data error; ignore it
    if lz.move_out_date and lz.move_out_date >= lz.lease_start:
        end = min(end, lz.move_out_date) if end else lz.move_out_date
    return lz.lease_start <= day and (end is None or end >= day)


async def _spend(db: AsyncSession, hh: uuid.UUID, today: date) -> list[dict]:
    since = max(SPEND_SINCE, today - timedelta(days=SPEND_LOOKBACK_DAYS))
    everywhere, by_prop = await facts.checked(db, hh, APPROVAL_CHECK)
    over = MaintenanceExpense.amount >= SPEND_LIMIT
    if everywhere:
        over = MaintenanceExpense.amount > 0
    elif by_prop:
        over = or_(over, and_(MaintenanceExpense.property_id.in_(list(by_prop)), MaintenanceExpense.amount > 0))
    rows = (await db.execute(
        select(MaintenanceExpense, Property.address).join(Property, Property.id == MaintenanceExpense.property_id)
        .where(Property.household_id == hh, Property.is_property_managed == True,  # noqa: E712
               MaintenanceExpense.category.notin_(FEE_CATEGORIES), over,
               MaintenanceExpense.expense_date >= since)
        .order_by(MaintenanceExpense.expense_date))).all()
    out = []
    for e, address in rows:
        rule = by_prop.get(e.property_id) if not everywhere else None
        why = ("Needs approval first (household fact)" if (everywhere or rule) else None)
        out.append({"key": f"spend:{e.id}", "kind": "spend", "property": address,
                    "label": f"{e.category.replace('_', ' ').title()}: {e.description}"[:300],
                    "amount": _m(e.amount), "when": e.expense_date.isoformat(),
                    "note": " · ".join(filter(None, [why, f"Vendor: {e.vendor}" if e.vendor else None,
                                                     e.notes]))[:1000] or None})
    return out


async def _leases(db: AsyncSession, hh: uuid.UUID):
    rows = (await db.execute(
        select(Lease, Unit, Property, Tenant).join(Unit, Unit.id == Lease.unit_id)
        .join(Property, Property.id == Unit.property_id).outerjoin(Tenant, Tenant.id == Lease.tenant_id)
        .where(Property.household_id == hh))).all()
    by_unit = defaultdict(list)
    for lz, unit, prop, tenant in rows:
        by_unit[unit.id].append((lz, unit, prop, tenant))
    return by_unit


def _renewals(by_unit, today: date) -> list[dict]:
    items = []
    for leases in by_unit.values():
        for lz, unit, prop, tenant in leases:
            if lz.status != "active" or not lz.lease_end or not (today <= lz.lease_end <= today + timedelta(days=RENEWAL_DAYS)):
                continue
            if any(o.lease_start > lz.lease_end - timedelta(days=31) for o, *_ in leases if o.id != lz.id):
                continue   # a renewal or next tenant is already in the app
            days = (lz.lease_end - today).days
            items.append({"key": f"renewal:{lz.id}:{lz.lease_end}", "kind": "renewal", "property": prop.address,
                          "label": f"{tenant.name if tenant else 'Tenant'}'s lease ends {lz.lease_end} ({days} days)",
                          "amount": _m(lz.monthly_rent), "when": lz.lease_end.isoformat(),
                          "note": "No renewal or next lease is in the app yet. Ask the manager whether the tenant is "
                                  "renewing and on what terms; add the new lease when it's signed."})
    return items


def _vacancies(by_unit, today: date) -> list[dict]:
    items = []
    for leases in by_unit.values():
        lz0, unit, prop, _ = leases[0]
        if prop.is_primary_residence or not unit.is_rentable:
            continue
        if any(_lease_covers(lz, today) for lz, *_ in leases):
            continue
        future = [lz for lz, *_ in leases if lz.lease_start > today]
        past = [lz for lz, *_ in leases if lz.lease_start <= today]
        if not past:
            continue
        last = max(past, key=lambda x: x.lease_start)
        ended = min(filter(None, [last.lease_end, last.move_out_date if last.move_out_date and
                                  last.move_out_date >= last.lease_start else None]), default=None)
        if ended is None:
            continue
        days = (today - ended).days
        lost = Decimal(last.monthly_rent) * 12 / 365 * days
        nxt = min(future, key=lambda x: x.lease_start) if future else None
        items.append({"key": f"vacancy:{unit.id}:{ended}", "kind": "vacancy", "property": prop.address,
                      "label": f"{'Unit ' if unit.unit_label[:1].isdigit() else ''}{unit.unit_label} vacant since {ended} "
                               f"({days} days)",
                      "amount": _m(lost), "when": ended.isoformat(),
                      "note": (f"About {_m(lost)} of rent lost so far at the last rent of {_m(last.monthly_rent)}/mo. " +
                               (f"Next lease starts {nxt.lease_start}." if nxt else
                                "No next lease in the app; ask the manager about showings and pricing."))})
    return items


async def _draft(prop: str, topic: str, facts: str, asks: str, rules: str = "") -> dict | None:
    user = (f"Property: {prop}\nTopic: {topic}\n\nFacts (from the owner's records):\n{facts}\n\n"
            + (f"{rules}\n\n" if rules else "") +
            f"What the owner wants to ask or say (write it in your own words, as the owner, addressed to the "
            f"manager; don't copy these instructions):\n{asks}")
    raw = await local_llm.chat([{"role": "system", "content": EMAIL_PROMPT}, {"role": "user", "content": user}],
                               json_format=True, temperature=0.3, num_ctx=4096)
    try:
        d = json.loads(raw)
        if d.get("subject") and d.get("body"):
            return {"property": prop, "topic": topic, "subject": str(d["subject"])[:300], "body": str(d["body"])[:5000]}
    except (json.JSONDecodeError, AttributeError):
        pass
    return None


async def _drafts(items: list[dict], managed: set[str], rules: dict[str, str] | None = None,
                  approval: set[str] | None = None) -> tuple[list[dict], str | None]:
    """One draft per property and topic, for managed properties. `rules`: each property's household
    facts for the prompt; `approval`: properties whose manager must ask before spending.
    Returns (drafts, problem)."""
    rules, approval = rules or {}, approval or set()
    groups = defaultdict(list)
    for i in items:
        if i["property"] in managed:
            groups[(i["property"], i["kind"])].append(i)
    out = []
    try:
        for (prop, kind), group in groups.items():
            if kind == "spend" and prop in approval:
                facts = ("Charges on the manager's owner statements for this property; the owner had asked the "
                         "manager to get approval before spending anything:\n" +
                         "\n".join(f"- {g['when']}: {g['label']} ${g['amount']}" for g in group))
                asks = ("Ask for the invoice (and photos where relevant) for each charge, and why it was needed. "
                        "Note that we weren't asked before these were done. Ask that, from now on, any "
                        "non-emergency work be approved by us before it's scheduled.")
                topic = "Spending without approval"
            elif kind == "spend":
                facts = (f"Charges of ${SPEND_LIMIT:,.0f} or more on the manager's owner statements for this property:\n" +
                         "\n".join(f"- {g['when']}: {g['label']} ${g['amount']}" for g in group))
                asks = "Ask for the invoice (and photos where relevant) for each charge, and why it was needed."
                topic = "Recent charges"
            elif kind == "renewal":
                facts = "\n".join(f"- {g['label']}; current rent ${g['amount']}/mo" for g in group)
                asks = "Ask whether the tenant plans to renew, the proposed rent and term, and the timeline."
                topic = "Lease renewal"
            else:
                facts = "\n".join(f"- {g['label']}" for g in group)
                asks = "Ask for the leasing status: showings, applications, asking rent and any recommended changes."
                topic = "Vacancy update"
            d = await _draft(prop, topic, facts, asks, rules.get(prop, ""))
            if d:
                out.append(d)
    except local_llm.LocalLLMUnavailable:
        return out, "The local AI wasn't available, so some email drafts are missing; run the watchdog again later."
    return out, None


async def _reviewed_keys(db: AsyncSession, hh: uuid.UUID) -> set[str]:
    rows = (await db.execute(select(AgentProposal.payload, AgentProposal.status, AgentProposal.error).where(
        AgentProposal.household_id == hh, AgentProposal.action_type == "property.watch",
        AgentProposal.status.in_(("applied", "rejected"))))).all()
    return {i["key"] for payload, status, error in rows if status == "applied" or error != SUPERSEDED
            for i in (payload or {}).get("items", [])}


async def watch(db: AsyncSession, hh: uuid.UUID, today: date | None = None, drafts: bool = True) -> dict:
    """Run the checks and file a report if anything new turned up. Commits."""
    await ensure_running(db, hh)
    today = today or date.today()
    by_unit = await _leases(db, hh)
    items = await _spend(db, hh, today) + _renewals(by_unit, today) + _vacancies(by_unit, today)
    reviewed = await _reviewed_keys(db, hh)
    new = [i for i in items if i["key"] not in reviewed]

    for old in (await db.execute(select(AgentProposal).where(
            AgentProposal.household_id == hh, AgentProposal.action_type == "property.watch",
            AgentProposal.status == "pending"))).scalars().all():
        old.status, old.error, old.decided_at = "rejected", SUPERSEDED, datetime.now(timezone.utc)

    report, problem, emails = None, None, []
    if new:
        if drafts:
            props = (await db.execute(select(Property).where(
                Property.household_id == hh, Property.is_property_managed == True))).scalars().all()  # noqa: E712
            managed = {p.address for p in props}
            where = await facts.addresses(db, hh)
            rules = {p.address: facts.for_prompt(await facts.relevant(db, hh, agent=SOURCE, property_ids=[p.id],
                                                                      topics=("rentals",)), where)
                     for p in props}
            everywhere, by_prop = await facts.checked(db, hh, APPROVAL_CHECK)
            approval = managed if everywhere else {p.address for p in props if p.id in by_prop}
            emails, problem = await _drafts(new, managed, rules, approval)
        payload = parse_payload("property.watch", {"items": new, "emails": emails})
        preview = await ACTION_TYPES["property.watch"].preview(db, hh, payload)
        if problem:
            preview["warnings"].append(problem)
        counts = {k: sum(1 for i in new if i["kind"] == k) for k in ("spend", "renewal", "vacancy")}
        nouns = {"spend": ("spending item", "spending items"), "renewal": ("lease ending", "leases ending"),
                 "vacancy": ("vacancy", "vacancies")}
        title = "Property watch: " + ", ".join(f"{n} {nouns[k][n != 1]}" for k, n in counts.items() if n)
        report = AgentProposal(household_id=hh, source=SOURCE, action_type="property.watch", title=title[:200],
                               rationale=f"Managed-property spending of ${SPEND_LIMIT:,.0f} or more (any amount where a "
                                         "household fact requires approval first), leases ending "
                                         f"within {RENEWAL_DAYS} days, and vacant units. Marking it reviewed changes "
                                         "nothing; reviewed items aren't raised again.",
                               payload=payload.model_dump(mode="json"), preview=preview)
        db.add(report)
    await db.commit()
    return {"new_items": len(new), "already_reviewed": len(items) - len(new), "emails": len(emails),
            "report_id": str(report.id) if report else None, "problem": problem}


@celery_app.task(name="app.services.property_watchdog.watch_household")
def watch_household(household_id: str) -> dict:
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

    async def _go():
        engine = create_async_engine(settings.database_url, pool_pre_ping=True)
        try:
            async with async_sessionmaker(engine, expire_on_commit=False)() as db:
                return await watch(db, uuid.UUID(household_id))
        finally:
            await engine.dispose()

    try:
        result = asyncio.run(_go())
    except AgentsPaused:
        log.info("Property watch for %s skipped: agents are paused", household_id)
        return {"paused": True}
    log.info("Property watch for %s: %s", household_id, result)
    return result


@celery_app.task(name="app.services.property_watchdog.watch_all")
def watch_all() -> None:
    from sqlalchemy import create_engine, text

    engine = create_engine(settings.database_url_sync)
    with engine.connect() as conn:
        ids = [r[0] for r in conn.execute(text(
            "select distinct p.household_id from properties p join units u on u.property_id = p.id"))]
    engine.dispose()
    for hh in ids:
        watch_household.delay(str(hh))
