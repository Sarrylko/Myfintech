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
from datetime import date, datetime, timezone
from decimal import Decimal
from typing import Any, Awaitable, Callable, Literal

from pydantic import BaseModel, Field, field_validator, model_validator
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.account import Category, Transaction
from app.models.fact import HouseholdFact
from app.services.facts import AGENTS as FACT_AGENTS, MAX_FACTS as FACT_LIMIT, TOPICS as FACT_TOPICS
from app.services.facts import snapshot as fact_snapshot
from app.models.insurance import InsurancePolicy
from app.models.rule import CategorizationRule
from app.services.taxonomy import is_uncategorized, label_for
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
    category_id: uuid.UUID | None = Field(default=None, description="A custom category; or give category_label")
    category_label: str | None = Field(default=None, max_length=255,
                                       description="A category label such as 'Housing > Property Tax'")

    @model_validator(mode="after")
    def _one_category(self):
        if (self.category_id is None) == (self.category_label is None):
            raise ValueError("give exactly one of category_id or category_label")
        return self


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
# Reports, budgets and the tax projection read the category *label* (Transaction.plaid_category,
# e.g. "Housing > Property Tax"), so that is what this sets. A custom category (category_id) is
# recorded too and its label written. The transactions are marked manual so rules and bank
# syncs don't overwrite the choice.

async def _categorize_rows(db: AsyncSession, hh: uuid.UUID, p: CategorizeTransactions):
    rows = (await db.execute(
        select(Transaction).where(Transaction.id.in_(p.transaction_ids), Transaction.household_id == hh)
    )).scalars().all()
    missing = set(p.transaction_ids) - {t.id for t in rows}
    if missing:
        raise ProposalError(f"{len(missing)} transaction(s) not found in this household: {sorted(map(str, missing))[:5]}")
    return rows


async def _categorize_label(db: AsyncSession, hh: uuid.UUID, p: CategorizeTransactions) -> str:
    if p.category_label:
        return p.category_label
    cat = (await db.execute(
        select(Category).where(Category.id == p.category_id, Category.household_id == hh)
    )).scalar_one_or_none()
    if cat is None:
        raise ProposalError(f"Category {p.category_id} not found in this household")
    parent = None
    if cat.parent_id:
        parent = (await db.execute(select(Category.name).where(Category.id == cat.parent_id))).scalar_one_or_none()
    return label_for(cat.name, parent)


async def _categorize_preview(db: AsyncSession, hh: uuid.UUID, p: CategorizeTransactions) -> dict:
    label = await _categorize_label(db, hh, p)
    rows = await _categorize_rows(db, hh, p)
    warnings = []
    if any(t.has_splits for t in rows):
        warnings.append("Some transactions are split; their split lines keep their own categories.")
    if any(t.is_manual_category for t in rows):
        warnings.append("Some of these were categorized by hand; approving replaces that choice.")
    return {
        "summary": f"Set {len(rows)} transaction(s) to '{label}'",
        "new_category": label,
        "transactions": [
            {"id": str(t.id), "date": t.date.date().isoformat(), "name": t.name, "amount": _money(t.amount),
             "current_category": t.plaid_category}
            for t in sorted(rows, key=lambda t: t.date)
        ],
        "warnings": warnings,
    }


async def _categorize_apply(db: AsyncSession, hh: uuid.UUID, p: CategorizeTransactions) -> tuple[dict, dict]:
    label = await _categorize_label(db, hh, p)
    rows = await _categorize_rows(db, hh, p)
    before = {str(t.id): {"custom_category_id": str(t.custom_category_id) if t.custom_category_id else None,
                          "plaid_category": t.plaid_category,
                          "is_manual_category": t.is_manual_category} for t in rows}
    for t in rows:
        t.plaid_category = label
        if p.category_id:
            t.custom_category_id = p.category_id
        t.is_manual_category = True
    await db.flush()
    return before, {"category_id": str(p.category_id) if p.category_id else None, "label": label}


async def _categorize_revert(db: AsyncSession, hh: uuid.UUID, before: dict, after: dict) -> dict:
    rows = (await db.execute(
        select(Transaction).where(Transaction.id.in_([uuid.UUID(k) for k in before]), Transaction.household_id == hh)
    )).scalars().all()
    restored, skipped = 0, 0
    for t in rows:
        changed = (t.plaid_category != after["label"]) if "label" in after else (str(t.custom_category_id) != after["category_id"])
        if changed:
            skipped += 1   # changed again since; leave the newer choice
            continue
        old = before[str(t.id)]
        t.custom_category_id = uuid.UUID(old["custom_category_id"]) if old["custom_category_id"] else None
        if "plaid_category" in old:
            t.plaid_category = old["plaid_category"]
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


# ─── lease.update ────────────────────────────────────────────────────────────

LEASE_FIELDS = ("monthly_rent", "deposit", "lease_start", "lease_end", "move_in_date", "status")


class UpdateLease(BaseModel):
    lease_id: uuid.UUID
    monthly_rent: Decimal | None = Field(default=None, gt=0, max_digits=14, decimal_places=2)
    deposit: Decimal | None = Field(default=None, ge=0, max_digits=14, decimal_places=2)
    lease_start: date | None = None
    lease_end: date | None = None
    move_in_date: date | None = None
    status: Literal["active", "ended"] | None = None


def _snap(v: Any) -> str | None:
    """A stable text form for comparing values over time: money always with two decimals, so a
    value read back from the database (2150.00) equals the one that was set (2150)."""
    if v is None:
        return None
    return _money(v) if isinstance(v, Decimal) else str(v)


def _same(a: str | None, b: str | None) -> bool:
    """Equal as numbers when both are numbers (older proposals saved '2150', newer '2150.00')."""
    if a == b:
        return True
    try:
        return a is not None and b is not None and Decimal(a) == Decimal(b)
    except ArithmeticError:
        return False


def _lease_snapshot(lz: Lease) -> dict:
    return {f: _snap(getattr(lz, f)) for f in LEASE_FIELDS}


def _lease_changes(lz: Lease, p: UpdateLease) -> dict[str, Any]:
    now = _lease_snapshot(lz)
    return {f: v for f in LEASE_FIELDS if (v := getattr(p, f)) is not None and now[f] != _snap(v)}


async def _lease_update_preview(db: AsyncSession, hh: uuid.UUID, p: UpdateLease) -> dict:
    lz, prop, tenant = await _lease(db, hh, p.lease_id)
    now = _lease_snapshot(lz)
    changes = [{"field": f, "from": now[f], "to": _snap(v)} for f, v in _lease_changes(lz, p).items()]
    return {
        "summary": f"Update {tenant.name if tenant else 'the'} lease at {prop.address} ({len(changes)} change(s))",
        "changes": changes,
        "warnings": [] if changes else ["Nothing differs from the lease in the app."],
    }


async def _lease_update_apply(db: AsyncSession, hh: uuid.UUID, p: UpdateLease) -> tuple[dict, dict]:
    lz, _, _ = await _lease(db, hh, p.lease_id)
    before = _lease_snapshot(lz)
    for f, v in _lease_changes(lz, p).items():
        setattr(lz, f, v)
    await db.flush()
    return before, {"lease_id": str(lz.id), **_lease_snapshot(lz)}


async def _lease_update_revert(db: AsyncSession, hh: uuid.UUID, before: dict | None, after: dict) -> dict:
    lz, _, _ = await _lease(db, hh, uuid.UUID(after["lease_id"]))
    now = _lease_snapshot(lz)
    if any(not _same(now[f], after.get(f)) for f in LEASE_FIELDS):
        raise ProposalError("This lease was edited after the proposal was applied; revert it by hand.")
    for f in LEASE_FIELDS:
        raw = (before or {}).get(f)
        if f in ("monthly_rent", "deposit"):
            val = Decimal(raw) if raw is not None else None
        elif f == "status":
            val = raw or "active"
        else:
            val = date.fromisoformat(raw) if raw else None
        if f == "monthly_rent" and val is None:
            continue
        setattr(lz, f, val)
    await db.flush()
    return {"restored": 1}


# ─── lease.create ────────────────────────────────────────────────────────────

class CreateLease(BaseModel):
    unit_id: uuid.UUID
    tenant_id: uuid.UUID | None = Field(default=None, description="An existing tenant; or give tenant_name")
    tenant_name: str | None = Field(default=None, max_length=255)
    tenant_email: str | None = Field(default=None, max_length=320)
    tenant_phone: str | None = Field(default=None, max_length=50)
    lease_start: date
    lease_end: date | None = None
    move_in_date: date | None = None
    monthly_rent: Decimal = Field(gt=0, max_digits=14, decimal_places=2)
    deposit: Decimal | None = Field(default=None, ge=0, max_digits=14, decimal_places=2)
    status: Literal["active", "ended"] = "active"
    notes: str | None = None

    @field_validator("tenant_name")
    @classmethod
    def _strip(cls, v: str | None) -> str | None:
        return v.strip() if v and v.strip() else None


async def _unit(db: AsyncSession, hh: uuid.UUID, unit_id: uuid.UUID) -> tuple[Unit, Property]:
    row = (await db.execute(select(Unit, Property).join(Property, Property.id == Unit.property_id)
                            .where(Unit.id == unit_id, Property.household_id == hh))).first()
    if row is None:
        raise ProposalError(f"Unit {unit_id} not found in this household")
    return row[0], row[1]


async def _lease_tenant(db: AsyncSession, hh: uuid.UUID, p: CreateLease) -> Tenant | None:
    if p.tenant_id is None:
        if not p.tenant_name:
            raise ProposalError("Give tenant_id or tenant_name")
        return None
    t = (await db.execute(select(Tenant).where(Tenant.id == p.tenant_id, Tenant.household_id == hh))).scalar_one_or_none()
    if t is None:
        raise ProposalError(f"Tenant {p.tenant_id} not found in this household")
    return t


async def _lease_create_preview(db: AsyncSession, hh: uuid.UUID, p: CreateLease) -> dict:
    unit, prop = await _unit(db, hh, p.unit_id)
    tenant = await _lease_tenant(db, hh, p)
    name = tenant.name if tenant else f"{p.tenant_name} (new tenant)"
    overlap = (await db.execute(select(Lease).where(
        Lease.unit_id == unit.id, Lease.lease_start <= (p.lease_end or date.max),
        (Lease.lease_end.is_(None)) | (Lease.lease_end >= p.lease_start)))).scalars().all()
    warnings = [f"Overlaps an existing lease ({o.lease_start} to {o.lease_end or 'open'}, {_money(o.monthly_rent)}/mo)"
                for o in overlap]
    if p.lease_end and p.lease_end <= p.lease_start:
        warnings.append("The end date is before the start date.")
    return {
        "summary": f"New lease at {prop.address} ({unit.unit_label}) for {name}: {_money(p.monthly_rent)}/mo, "
                   f"{p.lease_start} to {p.lease_end or 'open-ended'}",
        "changes": [{"field": f, "from": None, "to": str(v)} for f, v in (
            ("tenant", name), ("monthly_rent", p.monthly_rent), ("deposit", p.deposit),
            ("lease_start", p.lease_start), ("lease_end", p.lease_end), ("move_in_date", p.move_in_date)) if v is not None],
        "warnings": warnings,
    }


async def _lease_create_apply(db: AsyncSession, hh: uuid.UUID, p: CreateLease) -> tuple[None, dict]:
    unit, _ = await _unit(db, hh, p.unit_id)
    tenant = await _lease_tenant(db, hh, p)
    created_tenant = tenant is None
    if tenant is None:
        tenant = Tenant(household_id=hh, name=p.tenant_name, email=p.tenant_email, phone=p.tenant_phone)
        db.add(tenant)
        await db.flush()
    lz = Lease(unit_id=unit.id, tenant_id=tenant.id, lease_start=p.lease_start, lease_end=p.lease_end,
               move_in_date=p.move_in_date, monthly_rent=p.monthly_rent, deposit=p.deposit, status=p.status,
               notes=p.notes)
    db.add(lz)
    await db.flush()
    return None, {"lease_id": str(lz.id), "tenant_id": str(tenant.id), "created_tenant": created_tenant}


async def _lease_create_revert(db: AsyncSession, hh: uuid.UUID, before: dict | None, after: dict) -> dict:
    lz, _, _ = await _lease(db, hh, uuid.UUID(after["lease_id"]))
    paid = (await db.execute(select(Payment.id).where(Payment.lease_id == lz.id).limit(1))).scalar_one_or_none()
    if paid:
        raise ProposalError("Payments are already recorded on this lease; remove them first or end the lease instead.")
    await db.delete(lz)
    await db.flush()
    removed_tenant = 0
    if after.get("created_tenant"):
        others = (await db.execute(select(Lease.id).where(Lease.tenant_id == uuid.UUID(after["tenant_id"])).limit(1))
                  ).scalar_one_or_none()
        if others is None:
            t = (await db.execute(select(Tenant).where(Tenant.id == uuid.UUID(after["tenant_id"]),
                                                       Tenant.household_id == hh))).scalar_one_or_none()
            if t:
                await db.delete(t)
                removed_tenant = 1
        await db.flush()
    return {"deleted_lease": 1, "deleted_tenant": removed_tenant}


# ─── insurance.policy.update ─────────────────────────────────────────────────

POLICY_FIELDS = ("premium_amount", "premium_frequency", "coverage_amount", "deductible", "start_date",
                 "renewal_date", "policy_number")


class UpdatePolicy(BaseModel):
    policy_id: uuid.UUID
    premium_amount: Decimal | None = Field(default=None, ge=0, max_digits=14, decimal_places=2)
    premium_frequency: Literal["monthly", "quarterly", "semi_annual", "annual", "one_time"] | None = None
    coverage_amount: Decimal | None = Field(default=None, ge=0, max_digits=14, decimal_places=2)
    deductible: Decimal | None = Field(default=None, ge=0, max_digits=14, decimal_places=2)
    start_date: date | None = None
    renewal_date: date | None = None
    policy_number: str | None = Field(default=None, max_length=100)


async def _policy(db: AsyncSession, hh: uuid.UUID, policy_id: uuid.UUID) -> InsurancePolicy:
    pol = (await db.execute(select(InsurancePolicy).where(InsurancePolicy.id == policy_id,
                                                          InsurancePolicy.household_id == hh))).scalar_one_or_none()
    if pol is None:
        raise ProposalError(f"Insurance policy {policy_id} not found in this household")
    return pol


def _policy_snapshot(pol: InsurancePolicy) -> dict:
    return {f: _snap(getattr(pol, f)) for f in POLICY_FIELDS}


def _policy_changes(pol: InsurancePolicy, p: UpdatePolicy) -> dict[str, Any]:
    now = _policy_snapshot(pol)
    return {f: v for f in POLICY_FIELDS if (v := getattr(p, f)) is not None and now[f] != _snap(v)}


async def _policy_preview(db: AsyncSession, hh: uuid.UUID, p: UpdatePolicy) -> dict:
    pol = await _policy(db, hh, p.policy_id)
    now = _policy_snapshot(pol)
    changes = [{"field": f, "from": now[f], "to": _snap(v)} for f, v in _policy_changes(pol, p).items()]
    return {"summary": f"Update the {pol.provider} {pol.policy_type.replace('_', ' ')} policy ({len(changes)} change(s))",
            "changes": changes, "warnings": [] if changes else ["Nothing differs from the policy in the app."]}


async def _policy_apply(db: AsyncSession, hh: uuid.UUID, p: UpdatePolicy) -> tuple[dict, dict]:
    pol = await _policy(db, hh, p.policy_id)
    before = _policy_snapshot(pol)
    for f, v in _policy_changes(pol, p).items():
        setattr(pol, f, v)
    await db.flush()
    return before, {"policy_id": str(pol.id), **_policy_snapshot(pol)}


async def _policy_revert(db: AsyncSession, hh: uuid.UUID, before: dict | None, after: dict) -> dict:
    pol = await _policy(db, hh, uuid.UUID(after["policy_id"]))
    now = _policy_snapshot(pol)
    if any(not _same(now[f], after.get(f)) for f in POLICY_FIELDS):
        raise ProposalError("This policy was edited after the proposal was applied; revert it by hand.")
    for f in POLICY_FIELDS:
        raw = (before or {}).get(f)
        if f in ("premium_amount", "coverage_amount", "deductible"):
            val = Decimal(raw) if raw is not None else None
        elif f in ("start_date", "renewal_date"):
            val = date.fromisoformat(raw) if raw else None
        elif f == "premium_frequency":
            val = raw or "monthly"
        else:
            val = raw
        setattr(pol, f, val)
    await db.flush()
    return {"restored": 1}


# ─── property.land_value.set ─────────────────────────────────────────────────

class SetLandValue(BaseModel):
    property_id: uuid.UUID
    land_value: Decimal = Field(ge=0, max_digits=14, decimal_places=2)


async def _land_preview(db: AsyncSession, hh: uuid.UUID, p: SetLandValue) -> dict:
    prop = await _property(db, hh, p.property_id)
    warnings = []
    if prop.purchase_price and p.land_value > prop.purchase_price:
        warnings.append("The land value is more than the purchase price.")
    return {"summary": f"Set the land value of {prop.address} to {_money(p.land_value)}",
            "changes": [{"field": "land_value", "from": _money(prop.land_value), "to": _money(p.land_value)}],
            "warnings": warnings}


async def _land_apply(db: AsyncSession, hh: uuid.UUID, p: SetLandValue) -> tuple[dict, dict]:
    prop = await _property(db, hh, p.property_id)
    before = {"land_value": _money(prop.land_value)}
    prop.land_value = p.land_value
    await db.flush()
    return before, {"property_id": str(prop.id), "land_value": _money(prop.land_value)}


async def _land_revert(db: AsyncSession, hh: uuid.UUID, before: dict | None, after: dict) -> dict:
    prop = await _property(db, hh, uuid.UUID(after["property_id"]))
    if _money(prop.land_value) != after["land_value"]:
        raise ProposalError("The land value was changed after the proposal was applied; revert it by hand.")
    old = (before or {}).get("land_value")
    prop.land_value = Decimal(old) if old is not None else None
    await db.flush()
    return {"restored": 1}


# ─── document.intake (several changes read from one document) ────────────────

BUNDLEABLE = ("salary.withholding.upsert", "lease.payment.add", "property.expense.add", "lease.update",
              "lease.create", "insurance.policy.update")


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


# ─── reconciliation.report (findings to review; changes nothing) ─────────────

class ReconciliationFinding(BaseModel):
    key: str = Field(min_length=1, max_length=200, description="Stable id, so a reviewed finding isn't raised again")
    section: Literal["payouts", "rent", "fees"]
    label: str = Field(min_length=1, max_length=300)
    expected: str | None = None
    actual: str | None = None
    difference: str | None = None
    note: str | None = Field(default=None, max_length=1000)


class ReconciliationReport(BaseModel):
    period: dict = Field(description="{start, end} covered by this run")
    findings: list[ReconciliationFinding] = Field(min_length=1, max_length=200)
    matched: list[str] = Field(default_factory=list)


class TaxWatchItem(BaseModel):
    key: str = Field(min_length=1, max_length=200)
    kind: Literal["moved", "estimate", "driver"]
    label: str = Field(min_length=1, max_length=300)
    before: str | None = None
    after: str | None = None
    difference: str | None = None
    note: str | None = Field(default=None, max_length=1000)


class TaxWatchReport(BaseModel):
    year: int
    items: list[TaxWatchItem] = Field(min_length=1, max_length=50)


class BriefSection(BaseModel):
    title: str = Field(max_length=100)
    lines: list[str] = Field(default_factory=list, max_length=40)


class WeeklyBrief(BaseModel):
    week_of: str
    summary: str | None = Field(default=None, max_length=2000)
    sections: list[BriefSection] = Field(min_length=1, max_length=12)


async def _brief_preview(db: AsyncSession, hh: uuid.UUID, p: WeeklyBrief) -> dict:
    return {"summary": f"Week of {p.week_of}", "brief": p.summary,
            "sections": [s.model_dump() for s in p.sections], "warnings": []}


class PropertyWatchItem(BaseModel):
    key: str = Field(min_length=1, max_length=200)
    kind: Literal["spend", "renewal", "vacancy"]
    property: str = Field(max_length=500)
    label: str = Field(min_length=1, max_length=300)
    amount: str | None = None
    when: str | None = None
    note: str | None = Field(default=None, max_length=1000)


class EmailDraft(BaseModel):
    property: str = Field(max_length=500)
    topic: str = Field(max_length=100)
    subject: str = Field(max_length=300)
    body: str = Field(max_length=5000)


class PropertyWatchReport(BaseModel):
    items: list[PropertyWatchItem] = Field(min_length=1, max_length=100)
    emails: list[EmailDraft] = Field(default_factory=list)


async def _propwatch_preview(db: AsyncSession, hh: uuid.UUID, p: PropertyWatchReport) -> dict:
    return {"summary": f"{len(p.items)} property item(s), {len(p.emails)} email draft(s)",
            "items": [i.model_dump() for i in p.items], "emails": [e.model_dump() for e in p.emails],
            "warnings": []}


async def _taxwatch_preview(db: AsyncSession, hh: uuid.UUID, p: TaxWatchReport) -> dict:
    return {"summary": f"{p.year} tax: {sum(1 for i in p.items if i.kind != 'driver')} item(s) to look at",
            "items": [i.model_dump() for i in p.items], "warnings": []}


async def _recon_preview(db: AsyncSession, hh: uuid.UUID, p: ReconciliationReport) -> dict:
    return {"summary": f"{len(p.findings)} item(s) to look at, {p.period.get('start')} to {p.period.get('end')}",
            "findings": [f.model_dump() for f in p.findings], "matched": p.matched, "warnings": []}


# ─── rule.create ─────────────────────────────────────────────────────────────

class CreateRule(BaseModel):
    name: str = Field(min_length=1, max_length=255)
    match_field: Literal["name", "merchant_name"] = "name"
    match_type: Literal["contains", "exact"] = "contains"
    match_value: str = Field(min_length=3, max_length=500)
    category_string: str = Field(min_length=1, max_length=255)
    account_type_filter: str | None = Field(default=None, max_length=50)
    priority: int = 0


def _rule_matches(field_value: str | None, p: CreateRule) -> bool:
    v, m = (field_value or "").lower(), p.match_value.lower()
    return v == m if p.match_type == "exact" else m in v


async def _rule_preview(db: AsyncSession, hh: uuid.UUID, p: CreateRule) -> dict:
    txns = (await db.execute(select(Transaction.name, Transaction.merchant_name, Transaction.plaid_category)
                             .where(Transaction.household_id == hh))).all()
    hits = [t for t in txns if _rule_matches(t.name if p.match_field == "name" else t.merchant_name, p)]
    other = {}
    for t in hits:
        if t.plaid_category and t.plaid_category != p.category_string and not is_uncategorized(t.plaid_category):
            other[t.plaid_category] = other.get(t.plaid_category, 0) + 1
    warnings = [f"Also matches {n} transaction(s) now under '{c}' (a rule only categorizes new transactions "
                "and ones not set by hand)" for c, n in sorted(other.items(), key=lambda x: -x[1])[:3]]
    existing = (await db.execute(select(CategorizationRule).where(
        CategorizationRule.household_id == hh, CategorizationRule.is_active == True,  # noqa: E712
        CategorizationRule.match_field == p.match_field,
        func.lower(CategorizationRule.match_value) == p.match_value.lower()))).scalars().first()
    if existing:
        warnings.append(f"A rule '{existing.name}' already matches '{existing.match_value}'.")
    return {"summary": f"New rule: {p.match_field.replace('_', ' ')} {p.match_type} '{p.match_value}' → "
                       f"{p.category_string} ({len(hits)} existing transaction(s) match)",
            "warnings": warnings}


async def _rule_apply(db: AsyncSession, hh: uuid.UUID, p: CreateRule) -> tuple[None, dict]:
    rule = CategorizationRule(household_id=hh, name=p.name, category_string=p.category_string,
                              match_field=p.match_field, match_type=p.match_type, match_value=p.match_value,
                              account_type_filter=p.account_type_filter, action="categorize", priority=p.priority,
                              is_active=True)
    db.add(rule)
    await db.flush()
    return None, {"rule_id": str(rule.id)}


async def _rule_revert(db: AsyncSession, hh: uuid.UUID, before: dict | None, after: dict) -> dict:
    rule = (await db.execute(select(CategorizationRule).where(
        CategorizationRule.id == uuid.UUID(after["rule_id"]), CategorizationRule.household_id == hh))).scalar_one_or_none()
    if rule is None:
        return {"deleted": 0, "note": "rule was already removed"}
    await db.delete(rule)
    await db.flush()
    return {"deleted": 1}


# ─── merchant.categorize (one merchant's transactions + a rule, together) ─────

class MerchantItem(BaseModel):
    action_type: Literal["transaction.categorize", "rule.create"]
    label: str = Field(min_length=1, max_length=300)
    payload: dict


class MerchantFix(BaseModel):
    merchant: str = Field(min_length=1, max_length=255)
    items: list[MerchantItem] = Field(min_length=1, max_length=2)
    skipped: list[dict] = Field(default_factory=list)
    checks: list[dict] = Field(default_factory=list)
    document: dict = Field(default_factory=dict)


async def _merchant_preview(db: AsyncSession, hh: uuid.UUID, p: MerchantFix) -> dict:
    pv = await _bundle_preview(db, hh, p)
    pv["summary"] = f"{p.merchant}: " + "; ".join(i["summary"] for i in pv["items"] if i.get("summary"))
    return pv


# ─── Registry ────────────────────────────────────────────────────────────────

# ─── fact.create / fact.update (household facts every agent follows) ─────────

class CreateFact(BaseModel):
    text: str = Field(min_length=3, max_length=1000, description="The rule or decision, in one or two sentences")
    topic: Literal[FACT_TOPICS] = "general"  # type: ignore[valid-type]
    property_id: uuid.UUID | None = Field(default=None, description="Only for this property")
    agents: list[Literal[FACT_AGENTS]] = Field(default_factory=list,  # type: ignore[valid-type]
                                               description="Only these built-in agents; empty = all")


class UpdateFact(BaseModel):
    fact_id: uuid.UUID
    text: str | None = Field(default=None, min_length=3, max_length=1000)
    topic: Literal[FACT_TOPICS] | None = None  # type: ignore[valid-type]
    property_id: uuid.UUID | None = None
    clear_property: bool = Field(default=False, description="Make the fact household-wide")
    agents: list[Literal[FACT_AGENTS]] | None = None  # type: ignore[valid-type]
    status: Literal["active", "archived"] | None = None


async def _fact(db: AsyncSession, hh: uuid.UUID, fact_id: uuid.UUID) -> HouseholdFact:
    f = (await db.execute(select(HouseholdFact).where(HouseholdFact.id == fact_id,
                                                      HouseholdFact.household_id == hh))).scalar_one_or_none()
    if f is None:
        raise ProposalError("Fact not found")
    return f


async def _fact_where(db: AsyncSession, hh: uuid.UUID, property_id: uuid.UUID | None) -> str:
    return f" (for {(await _property(db, hh, property_id)).address})" if property_id else ""


async def _fact_create_preview(db: AsyncSession, hh: uuid.UUID, p: CreateFact) -> dict:
    where = await _fact_where(db, hh, p.property_id)
    same = (await db.execute(select(HouseholdFact).where(
        HouseholdFact.household_id == hh, HouseholdFact.status == "active",
        func.lower(func.trim(HouseholdFact.text)) == p.text.strip().lower()))).scalars().first()
    count = (await db.execute(select(func.count()).select_from(HouseholdFact).where(
        HouseholdFact.household_id == hh))).scalar_one()
    if count >= FACT_LIMIT:
        raise ProposalError(f"The household already has {count} facts (limit {FACT_LIMIT}); archive some first")
    who = ", ".join(p.agents) if p.agents else "all agents"
    return {"summary": f"New household fact{where} [{p.topic}, {who}]: {p.text.strip()}",
            "warnings": ["The same fact already exists."] if same else []}


async def _fact_create_apply(db: AsyncSession, hh: uuid.UUID, p: CreateFact) -> tuple[None, dict]:
    if p.property_id:
        await _property(db, hh, p.property_id)
    f = HouseholdFact(household_id=hh, text=p.text.strip(), topic=p.topic, property_id=p.property_id,
                      agents=list(p.agents) or None, status="active", source="Approved proposal")
    db.add(f)
    await db.flush()
    return None, {"fact_id": str(f.id), **fact_snapshot(f)}


async def _fact_create_revert(db: AsyncSession, hh: uuid.UUID, before: dict | None, after: dict) -> dict:
    f = (await db.execute(select(HouseholdFact).where(HouseholdFact.id == uuid.UUID(after["fact_id"]),
                                                      HouseholdFact.household_id == hh))).scalar_one_or_none()
    if f is None:
        return {"deleted": 0, "note": "the fact was already removed"}
    if fact_snapshot(f) != {k: v for k, v in after.items() if k != "fact_id"}:
        raise ProposalError("The fact was edited after it was added; archive it on the Facts tab instead.")
    await db.delete(f)
    await db.flush()
    return {"deleted": 1}


def _fact_changes(f: HouseholdFact, p: UpdateFact) -> dict:
    out: dict = {}
    if p.text is not None and p.text.strip() != f.text:
        out["text"] = p.text.strip()
    if p.topic is not None and p.topic != f.topic:
        out["topic"] = p.topic
    if p.clear_property and f.property_id is not None:
        out["property_id"] = None
    elif p.property_id is not None and p.property_id != f.property_id:
        out["property_id"] = p.property_id
    if p.agents is not None and sorted(p.agents) != sorted(f.agents or []):
        out["agents"] = sorted(p.agents) or None
    if p.status is not None and p.status != f.status:
        out["status"] = p.status
    return out


async def _fact_update_preview(db: AsyncSession, hh: uuid.UUID, p: UpdateFact) -> dict:
    f = await _fact(db, hh, p.fact_id)
    changes = _fact_changes(f, p)
    if "property_id" in changes and changes["property_id"]:
        await _property(db, hh, changes["property_id"])
    rows = [{"field": k, "from": str(getattr(f, k)) if getattr(f, k) is not None else None,
             "to": str(v) if v is not None else None} for k, v in changes.items()]
    verb = "Archive" if changes.get("status") == "archived" else "Change"
    return {"summary": f"{verb} the household fact: {f.text[:120]}", "changes": rows,
            "warnings": [] if changes else ["Nothing would change."]}


async def _fact_update_apply(db: AsyncSession, hh: uuid.UUID, p: UpdateFact) -> tuple[dict, dict]:
    f = await _fact(db, hh, p.fact_id)
    before = fact_snapshot(f)
    for k, v in _fact_changes(f, p).items():
        setattr(f, k, v)
    f.updated_at = datetime.now(timezone.utc)
    await db.flush()
    return before, {"fact_id": str(f.id), **fact_snapshot(f)}


async def _fact_update_revert(db: AsyncSession, hh: uuid.UUID, before: dict | None, after: dict) -> dict:
    f = await _fact(db, hh, uuid.UUID(after["fact_id"]))
    if fact_snapshot(f) != {k: v for k, v in after.items() if k != "fact_id"}:
        raise ProposalError("The fact was edited again after this change; change it on the Facts tab instead.")
    b = before or {}
    f.text, f.topic, f.status = b["text"], b["topic"], b["status"]
    f.property_id = uuid.UUID(b["property_id"]) if b.get("property_id") else None
    f.agents = b.get("agents") or None
    f.updated_at = datetime.now(timezone.utc)
    await db.flush()
    return {"restored": 1}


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
    "lease.update": ActionType(
        UpdateLease, "Change a lease's rent, deposit, dates or status",
        _lease_update_preview, _lease_update_apply, _lease_update_revert),
    "lease.create": ActionType(
        CreateLease, "Add a lease on a unit (and the tenant, if new)",
        _lease_create_preview, _lease_create_apply, _lease_create_revert),
    "insurance.policy.update": ActionType(
        UpdatePolicy, "Change an insurance policy's premium, coverage, deductible, dates or number",
        _policy_preview, _policy_apply, _policy_revert),
    "document.intake": ActionType(
        DocumentIntakeBundle, "Several changes read from one document, approved and undone together",
        _bundle_preview, _bundle_apply, _bundle_revert),
    "document.crosscheck": ActionType(
        DocumentCrossCheck, "Differences between a tax form and the app, for a person to review (changes nothing)",
        _crosscheck_preview, _crosscheck_apply, _crosscheck_revert),
    "property.land_value.set": ActionType(
        SetLandValue, "Set a property's land value (it isn't depreciated)",
        _land_preview, _land_apply, _land_revert),
    "weekly.brief": ActionType(
        WeeklyBrief, "A weekly summary across the agents (changes nothing)",
        _brief_preview, _crosscheck_apply, _crosscheck_revert),
    "property.watch": ActionType(
        PropertyWatchReport, "Manager spending over the limit, leases ending, vacancies; with email drafts "
                             "(changes nothing)",
        _propwatch_preview, _crosscheck_apply, _crosscheck_revert),
    "tax.watch": ActionType(
        TaxWatchReport, "The tax projection moved, or an estimated payment is due (changes nothing)",
        _taxwatch_preview, _crosscheck_apply, _crosscheck_revert),
    "rule.create": ActionType(
        CreateRule, "Add a categorization rule for future transactions",
        _rule_preview, _rule_apply, _rule_revert),
    "merchant.categorize": ActionType(
        MerchantFix, "Categorize one merchant's transactions and add a rule, together",
        _merchant_preview, _bundle_apply, _bundle_revert),
    "fact.create": ActionType(
        CreateFact, "Add a household fact: a rule or decision every agent follows (optionally for one "
                    "property or some agents)",
        _fact_create_preview, _fact_create_apply, _fact_create_revert),
    "fact.update": ActionType(
        UpdateFact, "Change or archive a household fact",
        _fact_update_preview, _fact_update_apply, _fact_update_revert),
    "reconciliation.report": ActionType(
        ReconciliationReport, "Statement payouts, rent and fees that don't reconcile, for a person to review "
                              "(changes nothing)",
        _recon_preview, _crosscheck_apply, _crosscheck_revert),
}


def parse_payload(action_type: str, payload: dict) -> BaseModel:
    spec = ACTION_TYPES.get(action_type)
    if spec is None:
        raise ProposalError(f"Unknown action_type '{action_type}'. Known: {', '.join(ACTION_TYPES)}")
    return spec.payload.model_validate(payload)
