"""Changes AI agents can propose, and how each is previewed, applied and reverted.

Every action type has:
  payload  a Pydantic model the agent's JSON must match
  preview  checks every id belongs to the household and shows what will
           change (with warnings such as likely duplicates); stored on the
           proposal so the person approving sees it
  apply    makes the change, returning (before, after) snapshots
  revert   undoes it from those snapshots, refusing to overwrite anything a
           person has changed since

Handlers only flush; the caller commits or rolls back.
"""

import uuid
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from typing import Any, Awaitable, Callable, Literal

from pydantic import BaseModel, Field, field_validator
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.account import Category, Transaction
from app.models.property import Property
from app.models.property_details import MaintenanceExpense
from app.models.rental import Lease, Payment, Tenant, Unit
from app.models.salary_withholdings import SalaryWithholding
from app.models.user import User


class ProposalError(ValueError):
    """The proposal can't be made or applied; the message is shown to the agent or person."""


def _money(v: Decimal | None) -> str | None:
    return None if v is None else f"{v:.2f}"


EXPENSE_CATEGORIES = (
    "repair", "appliance", "landscaping", "cleaning", "inspection", "plumbing", "electrical",
    "roofing", "hvac", "management_fee", "administrative", "leasing_fee", "loan_principal", "other",
)
SALARY_FIELDS = (
    "gross_wages", "federal_wages", "medicare_wages", "federal_income_tax", "state_income_tax",
    "social_security_tax", "medicare_tax", "traditional_401k", "roth_401k", "esop_income", "hsa",
    "health_insurance", "group_term_life", "fsa_section125",
)


# ─── Payloads ────────────────────────────────────────────────────────────────

class CategorizeTransactions(BaseModel):
    transaction_ids: list[uuid.UUID] = Field(min_length=1, max_length=500)
    category_id: uuid.UUID


class AddPropertyExpense(BaseModel):
    property_id: uuid.UUID
    expense_date: date
    amount: Decimal = Field(gt=0, max_digits=14, decimal_places=2)
    category: Literal[EXPENSE_CATEGORIES]  # type: ignore[valid-type]
    description: str = Field(min_length=1, max_length=500)
    vendor: str | None = Field(default=None, max_length=255)
    is_capex: bool = False
    notes: str | None = None
    transaction_id: uuid.UUID | None = None


class AddLeasePayment(BaseModel):
    lease_id: uuid.UUID
    payment_date: date
    amount: Decimal = Field(gt=0, max_digits=14, decimal_places=2)
    method: Literal["cash", "check", "ach", "zelle", "other"] | None = None
    notes: str | None = None
    transaction_id: uuid.UUID | None = None


class UpsertSalaryWithholding(BaseModel):
    user_id: uuid.UUID
    year: int = Field(ge=2000, le=2100)
    employer_name: str | None = Field(default=None, max_length=255)
    values: dict[str, Decimal] = Field(description="Full-year W-2 figures, any of: " + ", ".join(SALARY_FIELDS))

    @field_validator("values")
    @classmethod
    def _known_fields(cls, v: dict[str, Decimal]) -> dict[str, Decimal]:
        unknown = sorted(set(v) - set(SALARY_FIELDS))
        if unknown:
            raise ValueError(f"unknown fields {unknown}; allowed: {', '.join(SALARY_FIELDS)}")
        if not v:
            raise ValueError("no values given")
        if any(x < 0 for x in v.values()):
            raise ValueError("values can't be negative")
        return v


# ─── Household checks ────────────────────────────────────────────────────────

async def _property(db: AsyncSession, hh: uuid.UUID, property_id: uuid.UUID) -> Property:
    prop = (await db.execute(
        select(Property).where(Property.id == property_id, Property.household_id == hh)
    )).scalar_one_or_none()
    if prop is None:
        raise ProposalError(f"Property {property_id} not found in this household")
    return prop


async def _lease(db: AsyncSession, hh: uuid.UUID, lease_id: uuid.UUID) -> tuple[Lease, Property, Tenant | None]:
    row = (await db.execute(
        select(Lease, Property, Tenant)
        .join(Unit, Unit.id == Lease.unit_id)
        .join(Property, Property.id == Unit.property_id)
        .outerjoin(Tenant, Tenant.id == Lease.tenant_id)
        .where(Lease.id == lease_id, Property.household_id == hh)
    )).first()
    if row is None:
        raise ProposalError(f"Lease {lease_id} not found in this household")
    return row[0], row[1], row[2]


async def _transaction_ok(db: AsyncSession, hh: uuid.UUID, txn_id: uuid.UUID | None) -> None:
    if txn_id is None:
        return
    found = (await db.execute(
        select(Transaction.id).where(Transaction.id == txn_id, Transaction.household_id == hh)
    )).scalar_one_or_none()
    if found is None:
        raise ProposalError(f"Transaction {txn_id} not found in this household")


# ─── transaction.categorize ──────────────────────────────────────────────────

async def _categorize_rows(db: AsyncSession, hh: uuid.UUID, p: CategorizeTransactions):
    rows = (await db.execute(
        select(Transaction).where(Transaction.id.in_(p.transaction_ids), Transaction.household_id == hh)
    )).scalars().all()
    missing = set(p.transaction_ids) - {t.id for t in rows}
    if missing:
        raise ProposalError(f"{len(missing)} transaction(s) not found in this household: {sorted(map(str, missing))[:5]}")
    return rows


async def _categorize_preview(db: AsyncSession, hh: uuid.UUID, p: CategorizeTransactions) -> dict:
    cat = (await db.execute(
        select(Category).where(Category.id == p.category_id, Category.household_id == hh)
    )).scalar_one_or_none()
    if cat is None:
        raise ProposalError(f"Category {p.category_id} not found in this household")
    rows = await _categorize_rows(db, hh, p)
    names = {c.id: c.name for c in (await db.execute(
        select(Category).where(Category.id.in_({t.custom_category_id for t in rows if t.custom_category_id}))
    )).scalars().all()}
    warnings = []
    if any(t.has_splits for t in rows):
        warnings.append("Some transactions are split; their split lines keep their own categories.")
    return {
        "summary": f"Set {len(rows)} transaction(s) to '{cat.name}'",
        "new_category": cat.name,
        "transactions": [
            {"id": str(t.id), "date": t.date.date().isoformat(), "name": t.name, "amount": _money(t.amount),
             "current_category": names.get(t.custom_category_id) or t.plaid_category}
            for t in sorted(rows, key=lambda t: t.date)
        ],
        "warnings": warnings,
    }


async def _categorize_apply(db: AsyncSession, hh: uuid.UUID, p: CategorizeTransactions) -> tuple[dict, dict]:
    rows = await _categorize_rows(db, hh, p)
    before = {str(t.id): {"custom_category_id": str(t.custom_category_id) if t.custom_category_id else None,
                          "is_manual_category": t.is_manual_category} for t in rows}
    for t in rows:
        t.custom_category_id = p.category_id
        t.is_manual_category = True
    await db.flush()
    return before, {"category_id": str(p.category_id)}


async def _categorize_revert(db: AsyncSession, hh: uuid.UUID, before: dict, after: dict) -> dict:
    rows = (await db.execute(
        select(Transaction).where(Transaction.id.in_([uuid.UUID(k) for k in before]), Transaction.household_id == hh)
    )).scalars().all()
    restored, skipped = 0, 0
    for t in rows:
        if str(t.custom_category_id) != after["category_id"]:
            skipped += 1   # changed again since; leave the newer choice
            continue
        old = before[str(t.id)]
        t.custom_category_id = uuid.UUID(old["custom_category_id"]) if old["custom_category_id"] else None
        t.is_manual_category = old["is_manual_category"]
        restored += 1
    await db.flush()
    return {"restored": restored, "skipped_changed_since": skipped}


# ─── property.expense.add ────────────────────────────────────────────────────

async def _expense_preview(db: AsyncSession, hh: uuid.UUID, p: AddPropertyExpense) -> dict:
    prop = await _property(db, hh, p.property_id)
    await _transaction_ok(db, hh, p.transaction_id)
    dupes = (await db.execute(
        select(MaintenanceExpense).where(
            MaintenanceExpense.property_id == p.property_id,
            MaintenanceExpense.expense_date == p.expense_date,
            MaintenanceExpense.amount == p.amount,
        )
    )).scalars().all()
    warnings = [f"Possible duplicate: '{d.description}' on {d.expense_date} for {_money(d.amount)}" for d in dupes]
    return {
        "summary": f"Add {p.category} expense {_money(p.amount)} on {p.expense_date} to {prop.address}",
        "property": prop.address,
        "warnings": warnings,
    }


async def _expense_apply(db: AsyncSession, hh: uuid.UUID, p: AddPropertyExpense) -> tuple[dict | None, dict]:
    await _property(db, hh, p.property_id)
    await _transaction_ok(db, hh, p.transaction_id)
    exp = MaintenanceExpense(**p.model_dump())
    db.add(exp)
    await db.flush()
    return None, {"expense_id": str(exp.id)}


async def _expense_revert(db: AsyncSession, hh: uuid.UUID, before: dict | None, after: dict) -> dict:
    exp = (await db.execute(
        select(MaintenanceExpense).join(Property, Property.id == MaintenanceExpense.property_id)
        .where(MaintenanceExpense.id == uuid.UUID(after["expense_id"]), Property.household_id == hh)
    )).scalar_one_or_none()
    if exp is None:
        return {"deleted": 0, "note": "expense was already removed"}
    await db.delete(exp)
    await db.flush()
    return {"deleted": 1}


# ─── lease.payment.add ───────────────────────────────────────────────────────

async def _payment_preview(db: AsyncSession, hh: uuid.UUID, p: AddLeasePayment) -> dict:
    lease, prop, tenant = await _lease(db, hh, p.lease_id)
    await _transaction_ok(db, hh, p.transaction_id)
    dupes = (await db.execute(
        select(Payment).where(Payment.lease_id == p.lease_id, Payment.payment_date == p.payment_date,
                              Payment.amount == p.amount)
    )).scalars().all()
    warnings = [f"Possible duplicate: payment of {_money(d.amount)} already recorded on {d.payment_date}" for d in dupes]
    if lease.lease_end and p.payment_date > lease.lease_end:
        warnings.append(f"Payment date is after the lease ended ({lease.lease_end}).")
    return {
        "summary": f"Record {_money(p.amount)} rent paid {p.payment_date} by {tenant.name if tenant else 'tenant'} at {prop.address}",
        "property": prop.address,
        "tenant": tenant.name if tenant else None,
        "monthly_rent": _money(lease.monthly_rent),
        "warnings": warnings,
    }


async def _payment_apply(db: AsyncSession, hh: uuid.UUID, p: AddLeasePayment) -> tuple[dict | None, dict]:
    await _lease(db, hh, p.lease_id)
    await _transaction_ok(db, hh, p.transaction_id)
    pay = Payment(**p.model_dump())
    db.add(pay)
    await db.flush()
    return None, {"payment_id": str(pay.id)}


async def _payment_revert(db: AsyncSession, hh: uuid.UUID, before: dict | None, after: dict) -> dict:
    pay = (await db.execute(
        select(Payment).join(Lease, Lease.id == Payment.lease_id).join(Unit, Unit.id == Lease.unit_id)
        .join(Property, Property.id == Unit.property_id)
        .where(Payment.id == uuid.UUID(after["payment_id"]), Property.household_id == hh)
    )).scalar_one_or_none()
    if pay is None:
        return {"deleted": 0, "note": "payment was already removed"}
    await db.delete(pay)
    await db.flush()
    return {"deleted": 1}


# ─── salary.withholding.upsert ───────────────────────────────────────────────

async def _salary_row(db: AsyncSession, hh: uuid.UUID, user_id: uuid.UUID, year: int) -> SalaryWithholding | None:
    return (await db.execute(
        select(SalaryWithholding).where(SalaryWithholding.household_id == hh, SalaryWithholding.user_id == user_id,
                                        SalaryWithholding.year == year)
    )).scalar_one_or_none()


def _salary_snapshot(row: SalaryWithholding) -> dict:
    return {"employer_name": row.employer_name, **{f: _money(getattr(row, f)) for f in SALARY_FIELDS}}


async def _salary_user(db: AsyncSession, hh: uuid.UUID, user_id: uuid.UUID) -> User:
    user = (await db.execute(select(User).where(User.id == user_id, User.household_id == hh))).scalar_one_or_none()
    if user is None:
        raise ProposalError(f"User {user_id} not found in this household")
    return user


async def _salary_preview(db: AsyncSession, hh: uuid.UUID, p: UpsertSalaryWithholding) -> dict:
    user = await _salary_user(db, hh, p.user_id)
    row = await _salary_row(db, hh, p.user_id, p.year)
    current = _salary_snapshot(row) if row else {}
    changes = [{"field": f, "from": current.get(f), "to": _money(v)} for f, v in p.values.items()
               if current.get(f) != _money(v)]
    if p.employer_name is not None and current.get("employer_name") != p.employer_name:
        changes.append({"field": "employer_name", "from": current.get("employer_name"), "to": p.employer_name})
    return {
        "summary": f"{'Update' if row else 'Create'} {user.full_name}'s {p.year} W-2 figures ({len(changes)} change(s))",
        "changes": changes,
        "warnings": [] if changes else ["No values differ from what's recorded."],
    }


async def _salary_apply(db: AsyncSession, hh: uuid.UUID, p: UpsertSalaryWithholding) -> tuple[dict | None, dict]:
    await _salary_user(db, hh, p.user_id)
    row = await _salary_row(db, hh, p.user_id, p.year)
    before = _salary_snapshot(row) if row else None
    if row is None:
        row = SalaryWithholding(household_id=hh, user_id=p.user_id, year=p.year)
        db.add(row)
    if p.employer_name is not None:
        row.employer_name = p.employer_name
    for f, v in p.values.items():
        setattr(row, f, v)
    await db.flush()
    return before, {"record_id": str(row.id), **_salary_snapshot(row)}


async def _salary_revert(db: AsyncSession, hh: uuid.UUID, before: dict | None, after: dict) -> dict:
    row = (await db.execute(
        select(SalaryWithholding).where(SalaryWithholding.id == uuid.UUID(after["record_id"]),
                                        SalaryWithholding.household_id == hh)
    )).scalar_one_or_none()
    if row is None:
        return {"note": "record was already removed"}
    current = _salary_snapshot(row)
    if any(current[k] != after[k] for k in current):
        raise ProposalError("These W-2 figures were edited after the proposal was applied; revert them by hand.")
    if before is None:
        await db.delete(row)
        await db.flush()
        return {"deleted": 1}
    row.employer_name = before["employer_name"]
    for f in SALARY_FIELDS:
        setattr(row, f, Decimal(before[f]) if before[f] is not None else Decimal("0"))
    await db.flush()
    return {"restored": 1}


# ─── document.intake (several changes read from one document) ────────────────

BUNDLEABLE = ("salary.withholding.upsert", "lease.payment.add", "property.expense.add")


class IntakeItem(BaseModel):
    action_type: Literal[BUNDLEABLE]  # type: ignore[valid-type]
    label: str = Field(min_length=1, max_length=300)
    payload: dict


class DocumentIntakeBundle(BaseModel):
    document: dict = Field(description="{kind, id, filename} of the source document")
    items: list[IntakeItem] = Field(min_length=1, max_length=100)
    skipped: list[dict] = Field(default_factory=list, description="Lines read but not proposed, with the reason")
    checks: list[dict] = Field(default_factory=list, description="Arithmetic checks on the extraction")


async def _bundle_preview(db: AsyncSession, hh: uuid.UUID, p: DocumentIntakeBundle) -> dict:
    items, warnings = [], []
    for it in p.items:
        spec = ACTION_TYPES[it.action_type]
        sub = await spec.preview(db, hh, spec.payload.model_validate(it.payload))
        items.append({"label": it.label, "action_type": it.action_type, "summary": sub.get("summary"),
                      "changes": sub.get("changes"), "warnings": sub.get("warnings", [])})
        warnings += [f"{it.label}: {w}" for w in sub.get("warnings", [])]
    warnings += [c["message"] for c in p.checks if not c.get("ok")]
    name = p.document.get("filename") or "document"
    return {
        "summary": f"{len(items)} change(s) read from {name}",
        "items": items,
        "skipped": p.skipped,
        "checks": p.checks,
        "warnings": warnings,
    }


async def _bundle_apply(db: AsyncSession, hh: uuid.UUID, p: DocumentIntakeBundle) -> tuple[dict, dict]:
    befores, afters = [], []
    for it in p.items:
        spec = ACTION_TYPES[it.action_type]
        b, a = await spec.apply(db, hh, spec.payload.model_validate(it.payload))
        befores.append(b)
        afters.append({"action_type": it.action_type, "after": a})
    return {"items": befores}, {"items": afters}


async def _bundle_revert(db: AsyncSession, hh: uuid.UUID, before: dict | None, after: dict) -> dict:
    results = []
    # Undo in reverse order; any refusal aborts the whole undo (the caller rolls back)
    for b, a in reversed(list(zip((before or {}).get("items", []), after.get("items", [])))):
        results.append(await ACTION_TYPES[a["action_type"]].revert(db, hh, b, a["after"]))
    return {"items": list(reversed(results))}


# ─── document.crosscheck (a finding to review; changes nothing) ──────────────

class CrossCheckFinding(BaseModel):
    label: str = Field(min_length=1, max_length=300)
    document_value: str | None = None
    app_value: str | None = None
    difference: str | None = None
    note: str | None = Field(default=None, max_length=1000)


class DocumentCrossCheck(BaseModel):
    document: dict = Field(description="{kind, id, filename} of the source document")
    findings: list[CrossCheckFinding] = Field(min_length=1, max_length=50)
    matched: list[str] = Field(default_factory=list, description="Figures that agree with the app")


async def _crosscheck_preview(db: AsyncSession, hh: uuid.UUID, p: DocumentCrossCheck) -> dict:
    name = p.document.get("filename") or "document"
    return {"summary": f"{len(p.findings)} difference(s) between {name} and the app",
            "findings": [f.model_dump() for f in p.findings], "matched": p.matched, "warnings": []}


async def _crosscheck_apply(db: AsyncSession, hh: uuid.UUID, p: DocumentCrossCheck) -> tuple[None, dict]:
    return None, {"reviewed": True}


async def _crosscheck_revert(db: AsyncSession, hh: uuid.UUID, before: dict | None, after: dict) -> dict:
    return {"reviewed": False}


# ─── Registry ────────────────────────────────────────────────────────────────

@dataclass(frozen=True)
class ActionType:
    payload: type[BaseModel]
    description: str
    preview: Callable[[AsyncSession, uuid.UUID, Any], Awaitable[dict]]
    apply: Callable[[AsyncSession, uuid.UUID, Any], Awaitable[tuple[dict | None, dict]]]
    revert: Callable[[AsyncSession, uuid.UUID, dict | None, dict], Awaitable[dict]]


ACTION_TYPES: dict[str, ActionType] = {
    "transaction.categorize": ActionType(
        CategorizeTransactions, "Set the category on one or more transactions",
        _categorize_preview, _categorize_apply, _categorize_revert),
    "property.expense.add": ActionType(
        AddPropertyExpense, "Add an expense to a property (repairs, fees, capex…)",
        _expense_preview, _expense_apply, _expense_revert),
    "lease.payment.add": ActionType(
        AddLeasePayment, "Record a rent payment against a lease",
        _payment_preview, _payment_apply, _payment_revert),
    "salary.withholding.upsert": ActionType(
        UpsertSalaryWithholding, "Create or update a person's full-year W-2 figures",
        _salary_preview, _salary_apply, _salary_revert),
    "document.intake": ActionType(
        DocumentIntakeBundle, "Several changes read from one document, approved and undone together",
        _bundle_preview, _bundle_apply, _bundle_revert),
    "document.crosscheck": ActionType(
        DocumentCrossCheck, "Differences between a tax form and the app, for a person to review (changes nothing)",
        _crosscheck_preview, _crosscheck_apply, _crosscheck_revert),
}


def parse_payload(action_type: str, payload: dict) -> BaseModel:
    spec = ACTION_TYPES.get(action_type)
    if spec is None:
        raise ProposalError(f"Unknown action_type '{action_type}'. Known: {', '.join(ACTION_TYPES)}")
    return spec.payload.model_validate(payload)
