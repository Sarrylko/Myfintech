"""Tax watcher (Phase 3, agent 4).

Keeps a snapshot of the tax projection's key figures and speaks up only when there is news:

  moved     the refund / amount owed (federal + state) moved $500+ since the last reported
            snapshot (or the year's first one). The report lists what drove it.
  estimate  two weeks before an estimated-tax due date (Apr 15, Jun 15, Sep 15, Jan 15), if the
            federal safe harbor isn't met: how much to pay. The January date is for the prior year.

Output is one review-only "tax.watch" item in the approval queue. No AI: it reuses the same
projection as the Taxes page, so it runs whether or not the GPU PC is on.
"""

import asyncio
import logging
import uuid
from datetime import date, datetime, timezone

from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.models.agent import AgentProposal
from app.models.tax_profile import TaxSnapshot
from app.services.proposals import ACTION_TYPES, parse_payload
from app.services.tax_calc import compute
from app.services.tax_projection import gather_inputs
from app.worker import celery_app
from app.services.agent_control import AgentsPaused, ensure_running, ensure_under_cap

log = logging.getLogger(__name__)

SOURCE = "Tax watcher"
MOVE_THRESHOLD = 500.0
REMIND_DAYS = 14
SUPERSEDED = "Replaced by a newer tax watch"
STATE_ESTIMATE_THRESHOLD = 1000.0

DRIVERS = (  # (path in figures, label, sign: +1 if an increase raises what's owed)
    ("income.wages", "Wages", 1), ("income.other_ordinary", "Other ordinary income", 1),
    ("income.interest", "Interest", 1), ("income.ordinary_dividends", "Dividends", 1),
    ("income.short_term_gains", "Short-term gains", 1), ("income.long_term_gains", "Long-term gains", 1),
    ("income.business", "Business income", 1), ("income.rental", "Rental income (after limits)", 1),
    ("adjustments", "Adjustments (401k-type, HSA…)", -1), ("deductions", "Deductions", -1),
    ("credits", "Credits", -1), ("payments.federal_withheld", "Federal withholding", -1),
    ("payments.federal_estimated", "Federal estimated payments", -1),
    ("payments.state_withheld", "State withholding", -1), ("payments.state_estimated", "State estimated payments", -1),
)


def _money(v: float) -> str:
    return f"{v:,.2f}"


def _signed(v: float) -> str:
    return ("+" if v >= 0 else "−") + f"{abs(v):,.0f}"


def _get(fig: dict, path: str) -> float:
    cur = fig
    for part in path.split("."):
        cur = (cur or {}).get(part) if isinstance(cur, dict) else None
    return float(cur or 0)


def _figures(r: dict) -> dict:
    f = lambda v: round(float(v or 0), 2)  # noqa: E731
    inc, tax, pay, bal = r["income"], r["tax"], r["payments"], r["balance"]
    return {
        "income": {k: f(inc.get(k)) for k in ("wages", "other_ordinary", "interest", "ordinary_dividends",
                                             "short_term_gains", "long_term_gains", "business", "rental", "total")},
        "agi": f(r["agi"]), "adjustments": f(r["adjustments"]["total"]), "deductions": f(r["deductions"]["total"]),
        "taxable_income": f(r["taxable_income"]), "credits": f(tax.get("credits")),
        "tax": {"federal": f(tax["federal_total"]), "state": f(tax["state"]), "total": f(tax["total"])},
        "payments": {k: f(pay.get(k)) for k in ("federal_withheld", "federal_estimated", "federal_total",
                                               "state_withheld", "state_estimated", "state_total")},
        "balance": {"federal": f(bal["federal"]), "state": f(bal["state"]),
                    "total": f(bal["federal"]) + f(bal["state"])},
        "safe_harbor": {k: (bool(v) if k == "met" else f(v)) for k, v in r["safe_harbor"].items()
                        if k in ("required", "paid", "shortfall", "met")},
    }


def _due_dates(tax_year: int) -> list[date]:
    return [date(tax_year, 4, 15), date(tax_year, 6, 15), date(tax_year, 9, 15), date(tax_year + 1, 1, 15)]


def _balance_text(v: float) -> str:
    return f"get a refund of ${-v:,.0f}" if v < 0 else f"owe ${v:,.0f}"


async def _projection(db: AsyncSession, hh: uuid.UUID, year: int) -> dict:
    inputs, _ = await gather_inputs(db, hh, year)
    return _figures(compute(inputs))


async def _reviewed_keys(db: AsyncSession, hh: uuid.UUID) -> set[str]:
    rows = (await db.execute(select(AgentProposal.payload, AgentProposal.status, AgentProposal.error).where(
        AgentProposal.household_id == hh, AgentProposal.action_type == "tax.watch",
        AgentProposal.status.in_(("applied", "rejected"))))).all()
    return {i["key"] for payload, status, error in rows if status == "applied" or error != SUPERSEDED
            for i in (payload or {}).get("items", [])}


def _move_items(year: int, ref: TaxSnapshot, fig: dict, today: date) -> list[dict]:
    before, after = ref.figures["balance"]["total"], fig["balance"]["total"]
    delta = after - before
    items = [{
        "key": f"moved:{year}:{today}", "kind": "moved",
        "label": f"{year}: you'd now {_balance_text(after)} (on {ref.taken_on}: {_balance_text(before)})",
        "before": _money(before), "after": _money(after), "difference": _signed(delta),
        "note": ("Positive means more owed. " if delta > 0 else "Negative means a bigger refund or less owed. ") +
                f"Total tax {_signed(fig['tax']['total'] - ref.figures['tax']['total'])}, payments "
                f"{_signed(fig['payments']['federal_total'] + fig['payments']['state_total'] - ref.figures['payments']['federal_total'] - ref.figures['payments']['state_total'])}. "
                "Biggest changes below; the Taxes page has the full projection."}]
    drivers = []
    for path, label, _sign in DRIVERS:
        b, a = _get(ref.figures, path), _get(fig, path)
        if abs(a - b) >= 100:
            drivers.append((abs(a - b), {"key": f"driver:{year}:{today}:{path}", "kind": "driver", "label": label,
                                         "before": _money(b), "after": _money(a), "difference": _signed(a - b),
                                         "note": None}))
    items += [d for _, d in sorted(drivers, key=lambda x: -x[0])[:6]]
    return items


def _estimate_items(tax_year: int, due: date, fig: dict, today: date) -> list[dict]:
    sh = fig["safe_harbor"]
    items = []
    remaining = [d for d in _due_dates(tax_year) if d >= due]
    if not sh.get("met") and sh.get("shortfall", 0) > 0:
        per = sh["shortfall"] / len(remaining)
        items.append({
            "key": f"estimate:{tax_year}:{due}", "kind": "estimate",
            "label": f"Federal estimated tax due {due:%b %-d}: pay about {_money(per)} for {tax_year}",
            "before": _money(sh.get("paid", 0)), "after": _money(sh.get("required", 0)),
            "difference": _money(sh["shortfall"]),
            "note": f"Withholding and payments so far ({_money(sh.get('paid', 0))}) are short of the "
                    f"{_money(sh.get('required', 0))} safe harbor by {_money(sh['shortfall'])}; split over "
                    f"{len(remaining)} remaining due date(s). Raising W-4 withholding also counts. Record "
                    "payments under Taxes → Inputs so they're counted next time."})
    state_owed = fig["balance"]["state"]
    if state_owed > STATE_ESTIMATE_THRESHOLD:
        items.append({
            "key": f"estimate_state:{tax_year}:{due}", "kind": "estimate",
            "label": f"Illinois: about {_money(state_owed)} still owed for {tax_year}",
            "before": None, "after": None, "difference": _money(state_owed),
            "note": f"Consider an IL-1040-ES payment of about {_money(state_owed / len(remaining))} by "
                    f"{due:%b %-d} to avoid an Illinois underpayment penalty."})
    return items


async def watch(db: AsyncSession, hh: uuid.UUID, today: date | None = None) -> dict:
    """Snapshot this year's projection, file a report if there's news. Commits."""
    await ensure_running(db, hh)
    today = today or date.today()
    year = today.year
    fig = await _projection(db, hh, year)

    snaps = (await db.execute(select(TaxSnapshot).where(
        TaxSnapshot.household_id == hh, TaxSnapshot.year == year, TaxSnapshot.taken_on < today)
        .order_by(TaxSnapshot.taken_on))).scalars().all()
    reported = [s for s in snaps if (s.figures or {}).get("reported")]
    ref = reported[-1] if reported else (snaps[0] if snaps else None)

    items: list[dict] = []
    moved = bool(ref) and abs(fig["balance"]["total"] - ref.figures["balance"]["total"]) >= MOVE_THRESHOLD
    if moved:
        items += _move_items(year, ref, fig, today)

    for tax_year in (year - 1, year):
        for due in _due_dates(tax_year):
            if 0 <= (due - today).days <= REMIND_DAYS:
                fig_y = fig if tax_year == year else await _projection(db, hh, tax_year)
                items += _estimate_items(tax_year, due, fig_y, today)

    # One snapshot per day; a move that is reported becomes the next reference
    await db.execute(delete(TaxSnapshot).where(TaxSnapshot.household_id == hh, TaxSnapshot.year == year,
                                               TaxSnapshot.taken_on == today))
    db.add(TaxSnapshot(household_id=hh, year=year, taken_on=today, figures={**fig, "reported": moved}))

    reviewed = await _reviewed_keys(db, hh)
    new = [i for i in items if i["key"] not in reviewed]
    for old in (await db.execute(select(AgentProposal).where(
            AgentProposal.household_id == hh, AgentProposal.action_type == "tax.watch",
            AgentProposal.status == "pending"))).scalars().all():
        old.status, old.error, old.decided_at = "rejected", SUPERSEDED, datetime.now(timezone.utc)

    report = None
    if any(i["kind"] != "driver" for i in new):
        payload = parse_payload("tax.watch", {"year": year, "items": new})
        preview = await ACTION_TYPES["tax.watch"].preview(db, hh, payload)
        head = next(i for i in new if i["kind"] != "driver")
        report = AgentProposal(household_id=hh, source=SOURCE, action_type="tax.watch",
                               title=head["label"][:200],
                               rationale="From the tax projection on the Taxes page. Marking it reviewed changes "
                                         "nothing.",
                               payload=payload.model_dump(mode="json"), preview=preview)
        db.add(report)
    await db.commit()
    return {"year": year, "balance": fig["balance"], "safe_harbor": fig["safe_harbor"],
            "reference": str(ref.taken_on) if ref else None, "moved": moved,
            "new_items": len(new), "report_id": str(report.id) if report else None}


@celery_app.task(name="app.services.tax_watcher.watch_household")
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
        log.info("Tax watch for %s skipped: agents are paused", household_id)
        return {"paused": True}
    log.info("Tax watch for %s: %s", household_id, result)
    return result


@celery_app.task(name="app.services.tax_watcher.watch_all")
def watch_all() -> None:
    """Every household that has salary figures or a tax profile."""
    from sqlalchemy import create_engine, text

    engine = create_engine(settings.database_url_sync)
    with engine.connect() as conn:
        ids = [r[0] for r in conn.execute(text(
            "select household_id from salary_withholdings union select household_id from tax_profiles"))]
    engine.dispose()
    for hh in ids:
        watch_household.delay(str(hh))
