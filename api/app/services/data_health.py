"""Data quality agent (Phase 3, agent 6).

`issues()` lists what's missing or inconsistent right now, worked out on each request so an issue
disappears as soon as it's fixed (the "Data health" list on the AI Agents page):

  properties  rentals without a land value (Schedule E then assumes 20%), purchase price or date;
              valuations older than a year; a seller's closing statement but no sale recorded
  leases      impossible dates, terms over but still active, overlapping active leases on a unit
  tax         the tax projection's own gaps (cost basis, prior-year AGI, birthdates…)

`suggest_fixes()` turns the issues that the household's own data can answer into approvable
proposals: the land value from a county property-tax bill's land/building split (read by the
LOCAL model), and ending leases whose term is over.
"""

import asyncio
import json
import logging
import uuid
from datetime import date, timedelta
from decimal import ROUND_HALF_UP, Decimal

from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.models.agent import AgentProposal
from app.models.capital_event import CapitalEvent
from app.models.property import Property, PropertyDocument
from app.models.rental import Lease, Tenant, Unit
from app.services import document_qa, local_llm
from app.services.proposals import ACTION_TYPES, parse_payload
from app.services.tax_projection import gather_inputs
from app.worker import celery_app
from app.services.agent_control import AgentsPaused, ensure_running, ensure_under_cap

log = logging.getLogger(__name__)

SOURCE = "Data quality agent"
VALUATION_MAX_AGE_DAYS = 365
TAX_GAP_SEVERITY = {"basis": "high", "w2": "high", "prior_year": "medium", "unassigned_business": "medium"}

LAND_PROMPT = """You read one county property tax bill or assessment notice and return the assessor's
land and building (improvement) values as JSON. Return only this object:
{"land": number|null, "building": number|null, "total": number|null, "tax_year": number|null}
Use the assessed (or market) values for land and for building/improvements from the same column.
Positive numbers without $ or commas. null if the document doesn't show them. Don't calculate."""


def _issue(key: str, area: str, severity: str, title: str, detail: str, link: str) -> dict:
    return {"key": key, "area": area, "severity": severity, "title": title, "detail": detail, "link": link}


async def _properties(db: AsyncSession, hh: uuid.UUID, today: date) -> list[dict]:
    props = (await db.execute(select(Property).where(Property.household_id == hh))).scalars().all()
    leased = set((await db.execute(select(Unit.property_id).join(Lease, Lease.unit_id == Unit.id))).scalars().all())
    sales = set((await db.execute(select(CapitalEvent.property_id).where(CapitalEvent.event_type == "sale")))
                .scalars().all())
    seller_docs = set((await db.execute(select(PropertyDocument.property_id).where(
        PropertyDocument.household_id == hh, PropertyDocument.filename.ilike("%closing%"),
        PropertyDocument.filename.ilike("%seller%")))).scalars().all())
    active = set((await db.execute(select(Unit.property_id).join(Lease, Lease.unit_id == Unit.id)
                                   .where(Lease.status == "active"))).scalars().all())
    out = []
    for p in props:
        rental = p.id in leased and not p.is_primary_residence
        if rental and (p.country or "US") == "US" and p.land_value is None:
            out.append(_issue(f"land:{p.id}", "properties", "medium", f"{p.address}: no land value",
                              "Land isn't depreciated, so Schedule E assumes 20% of the price is land. The county "
                              "assessor's land/building split is the usual way to set it.", "/properties"))
        if rental and (not p.purchase_price or not p.purchase_date):
            missing = " and ".join(x for x, ok in (("purchase price", p.purchase_price), ("purchase date", p.purchase_date))
                                   if not ok)
            out.append(_issue(f"purchase:{p.id}", "properties", "high", f"{p.address}: no {missing}",
                              "Depreciation and the gain on a sale are worked out from these.", "/properties"))
        if p.current_value is None or (p.last_valuation_date and
                                       (today - p.last_valuation_date.date()).days > VALUATION_MAX_AGE_DAYS):
            when = p.last_valuation_date.date().isoformat() if p.last_valuation_date else "never"
            out.append(_issue(f"valuation:{p.id}", "properties", "low", f"{p.address}: valuation out of date",
                              f"Last valued {when}; net worth uses this value.", "/properties"))
        if p.id in seller_docs and p.id not in sales:
            out.append(_issue(f"sold:{p.id}", "properties", "high", f"{p.address}: sold? A seller's closing statement "
                              "is on file but no sale is recorded",
                              ("It still has an active lease. " if p.id in active else "") +
                              "If it was sold, record the sale (and end the lease) so rent, net worth and taxes are "
                              "right; if the statement is from buying it, ignore this.", "/properties"))
        elif p.id in sales and p.id in active:
            out.append(_issue(f"sold_leased:{p.id}", "properties", "high", f"{p.address}: sold but has an active lease",
                              "End the lease after the sale date.", "/rentals"))
    return out


async def _leases(db: AsyncSession, hh: uuid.UUID, today: date) -> list[dict]:
    rows = (await db.execute(
        select(Lease, Unit, Property.address, Tenant.name).join(Unit, Unit.id == Lease.unit_id)
        .join(Property, Property.id == Unit.property_id).outerjoin(Tenant, Tenant.id == Lease.tenant_id)
        .where(Property.household_id == hh))).all()
    out, by_unit = [], {}
    for lz, unit, address, tenant in rows:
        who = f"{tenant or 'Tenant'} at {address}"
        by_unit.setdefault(unit.id, []).append((lz, who))
        if lz.move_out_date and lz.move_out_date < lz.lease_start:
            out.append(_issue(f"moveout:{lz.id}", "leases", "high", f"{who}: move-out before the lease starts",
                              f"Move-out {lz.move_out_date}, lease starts {lz.lease_start}. Probably left over from "
                              "an earlier lease; clear or correct it.", "/rentals"))
        if lz.lease_end and lz.lease_start and lz.lease_end < lz.lease_start:
            out.append(_issue(f"dates:{lz.id}", "leases", "high", f"{who}: lease ends before it starts",
                              f"{lz.lease_start} to {lz.lease_end}.", "/rentals"))
        if lz.status == "active" and lz.lease_end and lz.lease_end < today - timedelta(days=7):
            out.append(_issue(f"ended:{lz.id}", "leases", "medium", f"{who}: term ended {lz.lease_end} but still active",
                              "Mark it ended (or add the renewal) so vacancy, rent and renewal checks are right.",
                              "/rentals"))
    for leases in by_unit.values():
        act = sorted([x for x in leases if x[0].status == "active"], key=lambda x: x[0].lease_start)
        for (a, who_a), (b, _) in zip(act, act[1:]):
            if a.lease_end is None or a.lease_end >= b.lease_start:
                out.append(_issue(f"overlap:{a.id}:{b.id}", "leases", "medium",
                                  f"{who_a}: two active leases overlap",
                                  f"{a.lease_start}–{a.lease_end or 'open'} and {b.lease_start}–{b.lease_end or 'open'}. "
                                  "End the earlier one the day before the later one starts.", "/rentals"))
    return out


async def _tax(db: AsyncSession, hh: uuid.UUID, today: date) -> list[dict]:
    try:
        _, ctx = await gather_inputs(db, hh, today.year)
    except Exception as e:  # noqa: BLE001 — the rest of the list still helps
        log.warning("Data health: tax projection failed: %s", e)
        return []
    return [_issue(f"tax:{g['id']}", "tax", TAX_GAP_SEVERITY.get(g["id"], "low"), g["message"],
                   f"Makes the {today.year} tax estimate less accurate.", "/taxes")
            for g in ctx.get("gaps", [])
            if not g["id"].startswith("land:")]   # already listed under Properties


async def issues(db: AsyncSession, hh: uuid.UUID, today: date | None = None) -> list[dict]:
    today = today or date.today()
    found = await _properties(db, hh, today) + await _leases(db, hh, today) + await _tax(db, hh, today)
    order = {"high": 0, "medium": 1, "low": 2}
    return sorted(found, key=lambda i: (order[i["severity"]], i["area"], i["title"]))


# ─── Fixes ───────────────────────────────────────────────────────────────────

async def _already(db: AsyncSession, hh: uuid.UUID, action: str, field: str, value: str) -> bool:
    """A proposal for the same target from this agent is pending, applied or was rejected."""
    rows = (await db.execute(select(AgentProposal.payload).where(
        AgentProposal.household_id == hh, AgentProposal.source == SOURCE, AgentProposal.action_type == action,
        AgentProposal.status.in_(("pending", "applied", "rejected"))))).scalars().all()
    return any((p or {}).get(field) == value for p in rows)


async def _land_fix(db: AsyncSession, hh: uuid.UUID, prop: Property) -> dict | None:
    docs = (await db.execute(select(PropertyDocument).where(
        PropertyDocument.property_id == prop.id, PropertyDocument.category == "property_tax",
        PropertyDocument.extracted_text.isnot(None)).order_by(PropertyDocument.uploaded_at.desc()))).scalars().all()
    for doc in docs:
        if "receipt" in doc.filename.lower() or "confirmation" in doc.filename.lower():
            continue   # payment receipts don't carry assessed values
        raw = await local_llm.chat([{"role": "system", "content": LAND_PROMPT},
                                    {"role": "user", "content": doc.extracted_text[: document_qa.MAX_TEXT_CHARS]}],
                                   json_format=True, temperature=0, num_ctx=16384)
        try:
            data = json.loads(raw)
            land, building = Decimal(str(data.get("land") or 0)), Decimal(str(data.get("building") or 0))
        except (json.JSONDecodeError, ArithmeticError, ValueError, TypeError):
            continue
        if land <= 0 or building <= 0:
            continue
        share = land / (land + building)
        if not (Decimal("0.02") <= share <= Decimal("0.8")):
            continue
        value = (Decimal(prop.purchase_price) * share).quantize(Decimal("1"), rounding=ROUND_HALF_UP)
        return {"land_value": str(value),
                "why": f"{doc.filename}: assessor's land {land:,.0f} and building {building:,.0f}, so land is "
                       f"{share:.1%} of the total; {share:.1%} × purchase price {Decimal(prop.purchase_price):,.0f} = "
                       f"{value:,.0f}. This is the usual way to split the basis between land and building."}
    return None


async def suggest_fixes(db: AsyncSession, hh: uuid.UUID, today: date | None = None) -> dict:
    """File approvable proposals for issues the household's own data can answer. Commits."""
    await ensure_running(db, hh)
    today = today or date.today()
    made, skipped = [], []
    for issue in await issues(db, hh, today):
        kind, _, ident = issue["key"].partition(":")
        if kind == "land":
            prop = (await db.execute(select(Property).where(Property.id == uuid.UUID(ident)))).scalar_one()
            if not prop.purchase_price or await _already(db, hh, "property.land_value.set", "property_id", ident):
                continue
            try:
                fix = await _land_fix(db, hh, prop)
            except local_llm.LocalLLMUnavailable:
                skipped.append(f"{prop.address}: the local AI isn't available")
                continue
            if not fix:
                skipped.append(f"{prop.address}: no property tax bill with a land/building split on file")
                continue
            action, payload = "property.land_value.set", {"property_id": ident, "land_value": fix["land_value"]}
            title, rationale = f"Land value for {prop.address}: {Decimal(fix['land_value']):,.0f}", fix["why"]
        elif kind == "ended":
            if await _already(db, hh, "lease.update", "lease_id", ident):
                continue
            action, payload = "lease.update", {"lease_id": ident, "status": "ended"}
            title, rationale = issue["title"].replace("but still active", "→ mark ended"), issue["detail"]
        else:
            continue
        await ensure_under_cap(db, hh, source=SOURCE)
        parsed = parse_payload(action, payload)
        preview = await ACTION_TYPES[action].preview(db, hh, parsed)
        db.add(AgentProposal(household_id=hh, source=SOURCE, action_type=action, title=title[:200],
                             rationale=rationale, payload=parsed.model_dump(mode="json"), preview=preview))
        made.append(title)
    await db.commit()
    return {"proposed": made, "skipped": skipped}


@celery_app.task(name="app.services.data_health.suggest_all")
def suggest_all() -> None:
    """Weekly: file fix proposals for every household with properties."""
    from sqlalchemy import create_engine, text
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

    engine = create_engine(settings.database_url_sync)
    with engine.connect() as conn:
        ids = [r[0] for r in conn.execute(text("select distinct household_id from properties"))]
    engine.dispose()

    async def _go(hh):
        eng = create_async_engine(settings.database_url, pool_pre_ping=True)
        try:
            async with async_sessionmaker(eng, expire_on_commit=False)() as db:
                return await suggest_fixes(db, hh)
        finally:
            await eng.dispose()

    for hh in ids:
        try:
            log.info("Data quality fixes for %s: %s", hh, asyncio.run(_go(hh)))
        except AgentsPaused:
            log.info("Data quality fixes for %s skipped: agents are paused", hh)
