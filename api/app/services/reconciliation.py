"""Reconciliation agent (Phase 3, agent 2).

Checks the property manager's owner statements against the bank and the leases, and puts one
report in the approval queue:

  payouts  every payout on a statement (as read by the document intake agent) should arrive as a
           bank deposit in a linked account; one deposit can combine several payout lines.
           Payouts that never arrived and manager deposits with no statement line are flagged.
  rent     for each lease active this year, rent owed so far vs. payments recorded.
  fees     more management fees than rent payments in a month, or a fee far from the usual
           percentage of rent collected.

Matched payout deposits that are still uncategorized become a separate proposal to categorize
them as Rental Income. No AI is involved: this runs on the server whether or not the GPU PC is on.
A finding someone has reviewed isn't raised again (findings carry a stable key).
"""

import asyncio
import calendar
import itertools
import logging
import statistics
import uuid
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.models.account import Account, Category, Transaction
from app.models.agent import AgentProposal, DocumentIntake
from app.models.property import Property, PropertyDocument
from app.models.property_details import MaintenanceExpense
from app.models.rental import Lease, Payment, Tenant, Unit
from app.services.document_intake import _date, _m, _match_property, _num, _words
from app.services.proposals import parse_payload, ACTION_TYPES
from app.worker import celery_app
from app.services.agent_control import AgentsPaused, ensure_running, ensure_under_cap

log = logging.getLogger(__name__)

SOURCE = "Reconciliation agent"
CENT = Decimal("0.01")
DEPOSIT_AFTER_DAYS = 7     # a payout lands in the bank up to this many days after the statement date
DEPOSIT_BEFORE_DAYS = 2    # …or slightly before it
NOT_PAYOUT_CATEGORIES = ("transfer", "credit card", "salary", "payroll", "refund", "interest", "reimburse")
NAME_WORDS_GENERIC = {"orig", "co", "name", "id", "ppd", "ach", "deposit", "credit", "transfer", "payment",
                      "online", "from", "to", "the", "inc", "llc", "des", "indn", "trn", "web", "ccd", "entry"}


@dataclass
class Payout:
    on: date
    amount: Decimal
    property_id: uuid.UUID | None
    address: str
    source: str
    key: str = ""
    matched: bool = False


@dataclass
class Deposit:
    txn: Transaction
    account: str
    on: date = field(init=False)
    amount: Decimal = field(init=False)

    def __post_init__(self) -> None:
        self.on = self.txn.date.date() if isinstance(self.txn.date, datetime) else self.txn.date
        self.amount = (-Decimal(self.txn.amount)).quantize(CENT)


def _name_key(name: str | None) -> str:
    """The stable part of a bank description (drops ids, dates and numbers)."""
    words = [w for w in (name or "").lower().replace(":", " ").split() if w.isalpha() and w not in NAME_WORDS_GENERIC]
    return " ".join(words[:4])


def _month_end(d: date) -> date:
    return d.replace(day=calendar.monthrange(d.year, d.month)[1])


# ─── Statement payouts vs bank deposits ──────────────────────────────────────

async def _statement_payouts(db: AsyncSession, hh: uuid.UUID) -> tuple[list[Payout], date | None, date | None, set[str]]:
    """Payout lines from the latest reading of each owner statement, the period they cover, and the
    manager names on them."""
    props = (await db.execute(select(Property).where(Property.household_id == hh))).scalars().all()
    rows = (await db.execute(
        select(DocumentIntake, PropertyDocument).join(PropertyDocument, PropertyDocument.id == DocumentIntake.doc_id)
        .where(DocumentIntake.household_id == hh, DocumentIntake.detected_type == "owner_statement",
               DocumentIntake.extracted.isnot(None))
        .order_by(DocumentIntake.created_at.desc()))).all()
    seen_docs, payouts, managers = set(), {}, set()
    start = end = None
    for intake, doc in rows:
        if doc.id in seen_docs:
            continue
        seen_docs.add(doc.id)
        data = intake.extracted or {}
        if data.get("manager_name"):
            managers.add(data["manager_name"])
        s, e = _date(data.get("period_start")), _date(data.get("period_end"))
        start = min(filter(None, [start, s]), default=None)
        end = max(filter(None, [end, e]), default=None)
        sections = data.get("properties") or []
        for sec in sections:
            prop = _match_property(sec.get("address"), props) or (
                next((p for p in props if p.id == doc.property_id), None) if len(sections) == 1 else None)
            for x in sec.get("lines") or []:
                if x.get("kind") != "owner_payout":
                    continue
                on, amount = _date(x.get("date")), _num(x.get("amount"))
                if not on or not amount or amount <= 0:
                    continue
                key = f"{prop.id if prop else sec.get('address')}:{on}:{amount}"
                payouts.setdefault(key, Payout(on, amount, prop.id if prop else None,
                                               prop.address if prop else (sec.get("address") or "?"),
                                               doc.filename, key))
    return sorted(payouts.values(), key=lambda p: p.on), start, end, managers


def _best_subset(dep: Deposit, candidates: list[Payout], max_size: int = 4) -> list[Payout] | None:
    """Smallest set of payouts summing exactly to the deposit, preferring the closest dates."""
    for size in range(1, min(max_size, len(candidates)) + 1):
        hits = [c for c in itertools.combinations(candidates, size) if sum(p.amount for p in c) == dep.amount]
        if hits:
            return list(min(hits, key=lambda c: sum(abs((dep.on - p.on).days) for p in c)))
    return None


async def _check_payouts(db: AsyncSession, hh: uuid.UUID, findings: list, matched: list) -> list[Transaction]:
    payouts, start, end, managers = await _statement_payouts(db, hh)
    if not payouts or not start or not end:
        return []
    window = (start - timedelta(days=DEPOSIT_BEFORE_DAYS), end + timedelta(days=DEPOSIT_AFTER_DAYS + 3))
    rows = (await db.execute(
        select(Transaction, Account.name, Category.name).join(Account, Account.id == Transaction.account_id)
        .outerjoin(Category, Category.id == Transaction.custom_category_id)
        .where(Transaction.household_id == hh, Transaction.amount < 0,
               Transaction.is_ignored == False, Transaction.pending == False,  # noqa: E712
               Transaction.date >= datetime.combine(window[0], datetime.min.time(), timezone.utc),
               Transaction.date < datetime.combine(window[1] + timedelta(days=1), datetime.min.time(), timezone.utc))
    )).all()
    # Money that can't be a manager payout: card payments, transfers between own accounts, pay, refunds
    def could_be_payout(t: Transaction, cat: str | None) -> bool:
        text = f"{cat or ''} {t.plaid_category or ''}".lower()
        return not any(w in text for w in NOT_PAYOUT_CATEGORIES)

    deposits = [Deposit(t, acct) for t, acct, cat in rows if could_be_payout(t, cat)]
    manager_words = set().union(*(_words(m) for m in managers)) - NAME_WORDS_GENERIC if managers else set()

    def candidates_for(d: Deposit) -> list[Payout]:
        return [p for p in payouts if not p.matched and
                -DEPOSIT_BEFORE_DAYS <= (d.on - p.on).days <= DEPOSIT_AFTER_DAYS]

    matched_deposits: list[Deposit] = []
    name_hits: dict[str, int] = {}

    def trusted(d: Deposit) -> bool:
        """Named like the manager: on the statement's manager name, or a description that has
        matched a payout exactly at least twice."""
        return name_hits.get(_name_key(d.txn.name), 0) >= 2 or len(_words(d.txn.name) & manager_words) >= 2

    def take(d: Deposit, hit: list[Payout]) -> None:
        for p in hit:
            p.matched = True
        matched_deposits.append(d)
        k = _name_key(d.txn.name)
        name_hits[k] = name_hits.get(k, 0) + 1

    # Single exact matches teach the manager's deposit name; deposits with that name may then
    # combine several payouts (one deposit for two statement lines or two properties).
    for _ in range(4):
        before = len(matched_deposits)
        for d in sorted(deposits, key=lambda d: d.on):
            if d not in matched_deposits and (hit := _best_subset(d, candidates_for(d), max_size=1)):
                take(d, hit)
        for d in sorted(deposits, key=lambda d: d.on):
            if d not in matched_deposits and trusted(d) and (hit := _best_subset(d, candidates_for(d))):
                take(d, hit)
        if len(matched_deposits) == before:
            break
    # Deposits named like the manager's that explain no payout
    stray = [d for d in deposits if d not in matched_deposits and trusted(d)
             and start <= d.on <= end + timedelta(days=DEPOSIT_AFTER_DAYS)]

    for d in stray:
        near = [p for p in payouts if not p.matched and abs((d.on - p.on).days) <= DEPOSIT_AFTER_DAYS]
        if near:
            total = sum(p.amount for p in near)
            for p in near:
                p.matched = True   # reported together with this deposit
            findings.append({
                "key": f"payout_mismatch:{d.txn.id}", "section": "payouts",
                "label": f"Deposit on {d.on} doesn't match the statement payout(s) "
                         f"({', '.join(f'{p.address} {_m(p.amount)} on {p.on}' for p in near)})",
                "expected": _m(total), "actual": _m(d.amount), "difference": _m(d.amount - total),
                "note": f"Deposited to {d.account}. A fee, reserve or another property's payout in the same "
                        "deposit can explain the gap; check the statement."})
        else:
            findings.append({
                "key": f"deposit_unexplained:{d.txn.id}", "section": "payouts",
                "label": f"Manager deposit on {d.on} with no payout on the statements",
                "expected": "—", "actual": _m(d.amount), "difference": _m(d.amount),
                "note": f"Deposited to {d.account} ({d.txn.name[:60]}). A statement may be missing, or the "
                        "payout is on a statement that hasn't been uploaded."})
    for p in payouts:
        if not p.matched:
            findings.append({
                "key": f"payout_missing:{p.key}", "section": "payouts",
                "label": f"Payout for {p.address} on {p.on} not found in any linked account",
                "expected": _m(p.amount), "actual": "0.00", "difference": _m(-p.amount),
                "note": f"From {p.source}. Searched all linked accounts {p.on - timedelta(days=DEPOSIT_BEFORE_DAYS)} "
                        f"to {p.on + timedelta(days=DEPOSIT_AFTER_DAYS)}. Paid by check, held back, or deposited to "
                        "an account that isn't linked?"})
    n_pay = sum(1 for p in payouts if p.matched) - sum(1 for f in findings if f["key"].startswith("payout_mismatch"))
    if matched_deposits:
        matched.append(f"{len(matched_deposits)} deposit(s) match {n_pay} statement payout(s) exactly")
    return [d.txn for d in matched_deposits]


# ─── Rent vs leases ──────────────────────────────────────────────────────────

def _expected_rent(rent: Decimal, start: date, end: date) -> tuple[Decimal, list[date]]:
    """Rent owed from start to end (inclusive), prorating partial months; and the months covered."""
    total, months, cur = Decimal(0), [], start.replace(day=1)
    while cur <= end:
        last = _month_end(cur)
        a, b = max(start, cur), min(end, last)
        days = (b - a).days + 1
        total += rent if days == last.day else rent * days / last.day
        months.append(cur)
        cur = last + timedelta(days=1)
    return total.quantize(CENT), months


async def _check_rent(db: AsyncSession, hh: uuid.UUID, today: date, findings: list, matched: list) -> None:
    window_end = today.replace(day=1) - timedelta(days=1)          # last complete month
    window_start = date(window_end.year, 1, 1)
    rows = (await db.execute(
        select(Lease, Property.address, Tenant.name).join(Unit, Unit.id == Lease.unit_id)
        .join(Property, Property.id == Unit.property_id).outerjoin(Tenant, Tenant.id == Lease.tenant_id)
        .where(Property.household_id == hh, Lease.lease_start <= window_end,
               (Lease.lease_end.is_(None)) | (Lease.lease_end >= window_start)))).all()
    ok = 0
    for lz, address, tenant in rows:
        a = max(lz.lease_start, window_start)
        b = min(lz.lease_end or window_end, window_end)
        if lz.move_out_date:
            b = min(b, lz.move_out_date)
        if b < a:
            continue
        expected, months = _expected_rent(Decimal(lz.monthly_rent), a, b)
        pays = (await db.execute(select(Payment).where(
            Payment.lease_id == lz.id, Payment.payment_date >= a - timedelta(days=10),
            Payment.payment_date <= b))).scalars().all()
        paid = sum((Decimal(p.amount) for p in pays), Decimal(0))
        balance = (paid - expected).quantize(CENT)
        if abs(balance) <= max(Decimal(5), expected * Decimal("0.02")):
            ok += 1
            continue
        paid_months = {p.payment_date.replace(day=1) for p in pays}
        unpaid = [m.strftime("%b") for m in months if m not in paid_months]
        who = tenant or "tenant"
        findings.append({
            "key": f"rent:{lz.id}:{balance}", "section": "rent",
            "label": f"{who} at {address}: rent {'short' if balance < 0 else 'over'} for {a:%b %-d} to {b:%b %-d}",
            "expected": _m(expected), "actual": _m(paid), "difference": _m(balance),
            "note": (f"No payment recorded in {', '.join(unpaid)}. " if unpaid and balance < 0 else "") +
                    f"{_m(lz.monthly_rent)}/mo, partial months prorated. A payment that is late, recorded on "
                    "another lease, or still waiting for approval from a statement explains a gap."})
    if ok:
        matched.append(f"Rent up to date on {ok} lease(s) through {window_end}")


# ─── Manager fees ────────────────────────────────────────────────────────────

async def _check_fees(db: AsyncSession, hh: uuid.UUID, today: date, findings: list, matched: list) -> None:
    window_end = today.replace(day=1) - timedelta(days=1)
    window_start = date(window_end.year, 1, 1)
    fees = (await db.execute(
        select(MaintenanceExpense, Property.address).join(Property, Property.id == MaintenanceExpense.property_id)
        .where(Property.household_id == hh, MaintenanceExpense.category == "management_fee",
               MaintenanceExpense.expense_date.between(window_start, window_end)))).all()
    if not fees:
        return
    pays = (await db.execute(
        select(Payment, Unit.property_id).join(Lease, Lease.id == Payment.lease_id).join(Unit, Unit.id == Lease.unit_id)
        .join(Property, Property.id == Unit.property_id)
        .where(Property.household_id == hh, Payment.payment_date.between(window_start, window_end)))).all()
    by_month: dict[tuple[uuid.UUID, date], dict] = {}
    for f, address in fees:
        k = (f.property_id, f.expense_date.replace(day=1))
        by_month.setdefault(k, {"address": address, "fees": [], "rent": Decimal(0), "n_rent": 0})["fees"].append(f)
    for p, prop_id in pays:
        k = (prop_id, p.payment_date.replace(day=1))
        if k in by_month:
            by_month[k]["rent"] += Decimal(p.amount)
            by_month[k]["n_rent"] += 1

    rates_by_prop: dict[uuid.UUID, list[Decimal]] = {}
    for (prop_id, _), v in by_month.items():
        fee_sum = sum(Decimal(f.amount) for f in v["fees"])
        if v["rent"] > 0:
            rates_by_prop.setdefault(prop_id, []).append(fee_sum / v["rent"])
    usual = {k: statistics.median(v) for k, v in rates_by_prop.items() if len(v) >= 3}

    flagged = 0
    for (prop_id, month), v in sorted(by_month.items(), key=lambda kv: kv[0][1]):
        fee_sum = sum(Decimal(f.amount) for f in v["fees"])
        detail = ", ".join(f"{_m(f.amount)} on {f.expense_date}" for f in v["fees"])
        label_month = month.strftime("%B %Y")
        if len(v["fees"]) > max(1, v["n_rent"]):
            flagged += 1
            findings.append({
                "key": f"fees_count:{prop_id}:{month}:{fee_sum}", "section": "fees",
                "label": f"{v['address']}: {len(v['fees'])} management fees in {label_month} but "
                         f"{v['n_rent']} rent payment(s)",
                "expected": str(max(1, v["n_rent"])), "actual": str(len(v["fees"])), "difference": _m(fee_sum),
                "note": f"Fees: {detail}. A fee charged twice, or rent that was collected but isn't recorded."})
        elif prop_id in usual and v["rent"] > 0:
            rate = fee_sum / v["rent"]
            if abs(rate - usual[prop_id]) > Decimal("0.03"):
                flagged += 1
                exp_fee = (v["rent"] * usual[prop_id]).quantize(CENT)
                findings.append({
                    "key": f"fees_rate:{prop_id}:{month}:{fee_sum}", "section": "fees",
                    "label": f"{v['address']}: {label_month} fee is {rate:.1%} of rent collected "
                             f"(usually {usual[prop_id]:.1%})",
                    "expected": _m(exp_fee), "actual": _m(fee_sum), "difference": _m(fee_sum - exp_fee),
                    "note": f"Fees: {detail}; rent recorded that month {_m(v['rent'])}. Leasing or renewal fees "
                            "booked as management fees also show up here."})
        elif v["rent"] == 0:
            flagged += 1
            findings.append({
                "key": f"fees_norent:{prop_id}:{month}:{fee_sum}", "section": "fees",
                "label": f"{v['address']}: management fee in {label_month} but no rent recorded",
                "expected": "0.00", "actual": _m(fee_sum), "difference": _m(fee_sum),
                "note": f"Fees: {detail}. Rent missing from the app, or a fee charged during a vacancy."})
    if len(by_month) > flagged:
        matched.append(f"Management fees look normal in {len(by_month) - flagged} property-month(s)")


# ─── Running ─────────────────────────────────────────────────────────────────

SUPERSEDED = "Replaced by a newer reconciliation"


async def _reviewed_keys(db: AsyncSession, hh: uuid.UUID) -> set[str]:
    """Findings a person has dealt with: in a report marked reviewed, or one they rejected
    (a report replaced by a newer run doesn't count)."""
    rows = (await db.execute(select(AgentProposal.payload, AgentProposal.status, AgentProposal.error).where(
        AgentProposal.household_id == hh, AgentProposal.action_type == "reconciliation.report",
        AgentProposal.status.in_(("applied", "rejected"))))).all()
    return {f["key"] for payload, status, error in rows
            if status == "applied" or error != SUPERSEDED for f in (payload or {}).get("findings", [])}


async def _categorize_deposits(db: AsyncSession, hh: uuid.UUID, txns: list[Transaction]) -> AgentProposal | None:
    todo = [t for t in txns if t.custom_category_id is None]
    if not todo:
        return None
    cat = (await db.execute(select(Category).where(Category.household_id == hh,
                                                   Category.name.ilike("rental income")))).scalars().first()
    if cat is None:
        return None
    pending = (await db.execute(select(AgentProposal.payload).where(
        AgentProposal.household_id == hh, AgentProposal.source == SOURCE,
        AgentProposal.action_type == "transaction.categorize",
        AgentProposal.status.in_(("pending", "applied", "rejected"))))).scalars().all()
    already = {i for p in pending for i in (p or {}).get("transaction_ids", [])}
    todo = [t for t in todo if str(t.id) not in already]
    if not todo:
        return None
    payload = parse_payload("transaction.categorize", {"transaction_ids": [str(t.id) for t in todo],
                                                       "category_id": str(cat.id)})
    preview = await ACTION_TYPES["transaction.categorize"].preview(db, hh, payload)
    prop = AgentProposal(household_id=hh, source=SOURCE, action_type="transaction.categorize",
                         title=f"Categorize {len(todo)} manager payout deposit(s) as Rental Income",
                         rationale="These bank deposits match payouts on the property manager's owner statements "
                                   "exactly, and are uncategorized.",
                         payload=payload.model_dump(mode="json"), preview=preview)
    db.add(prop)
    return prop


async def reconcile(db: AsyncSession, hh: uuid.UUID, today: date | None = None) -> dict:
    """Run every check, file the report (new findings only) and the categorize proposal. Commits."""
    await ensure_running(db, hh)
    today = today or date.today()
    findings: list[dict] = []
    matched: list[str] = []
    deposit_txns = await _check_payouts(db, hh, findings, matched)
    await _check_rent(db, hh, today, findings, matched)
    await _check_fees(db, hh, today, findings, matched)

    reviewed = await _reviewed_keys(db, hh)
    new = [f for f in findings if f["key"] not in reviewed]
    period_end = today.replace(day=1) - timedelta(days=1)
    period = {"start": date(period_end.year, 1, 1).isoformat(), "end": period_end.isoformat()}

    # A newer report replaces one nobody has looked at yet
    for old in (await db.execute(select(AgentProposal).where(
            AgentProposal.household_id == hh, AgentProposal.action_type == "reconciliation.report",
            AgentProposal.status == "pending"))).scalars().all():
        old.status, old.error, old.decided_at = "rejected", SUPERSEDED, datetime.now(timezone.utc)

    report = None
    if new:
        await ensure_under_cap(db, hh, source=SOURCE)
        payload = parse_payload("reconciliation.report", {"period": period, "findings": new, "matched": matched})
        preview = await ACTION_TYPES["reconciliation.report"].preview(db, hh, payload)
        report = AgentProposal(household_id=hh, source=SOURCE, action_type="reconciliation.report",
                               title=f"Reconciliation through {period['end']}: {len(new)} item(s) to look at",
                               rationale="Owner statement payouts vs bank deposits, rent owed vs recorded on each "
                                         "lease, and management fees. Marking it reviewed changes nothing; "
                                         "reviewed items aren't raised again.",
                               payload=payload.model_dump(mode="json"), preview=preview)
        db.add(report)
    categorize = await _categorize_deposits(db, hh, deposit_txns)
    await db.commit()
    return {"period": period, "new_findings": len(new), "already_reviewed": len(findings) - len(new),
            "matched": matched, "report_id": str(report.id) if report else None,
            "categorize_id": str(categorize.id) if categorize else None}


@celery_app.task(name="app.services.reconciliation.reconcile_household")
def reconcile_household(household_id: str) -> dict:
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

    async def _go():
        engine = create_async_engine(settings.database_url, pool_pre_ping=True)
        try:
            async with async_sessionmaker(engine, expire_on_commit=False)() as db:
                return await reconcile(db, uuid.UUID(household_id))
        finally:
            await engine.dispose()

    try:
        result = asyncio.run(_go())
    except AgentsPaused:
        log.info("Reconciliation for %s skipped: agents are paused", household_id)
        return {"paused": True}
    log.info("Reconciliation for %s: %s", household_id, result)
    return result


@celery_app.task(name="app.services.reconciliation.reconcile_all")
def reconcile_all() -> None:
    """Monthly: every household that has leases or owner statements."""
    from sqlalchemy import create_engine, text

    engine = create_engine(settings.database_url_sync)
    with engine.connect() as conn:
        ids = [r[0] for r in conn.execute(text(
            "select distinct p.household_id from properties p join units u on u.property_id = p.id "
            "join leases l on l.unit_id = u.id"))]
    engine.dispose()
    for hh in ids:
        reconcile_household.delay(str(hh))
