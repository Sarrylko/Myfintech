"""Every change an agent can propose: preview, apply, and undo back to exactly where it started."""

import uuid
from datetime import date
from decimal import Decimal

import pytest
from sqlalchemy import func, select

from app.models.insurance import InsurancePolicy
from app.models.property_details import MaintenanceExpense
from app.models.rental import Lease, Payment, Tenant
from app.models.rule import CategorizationRule
from app.models.salary_withholdings import SalaryWithholding
from app.services.proposals import ACTION_TYPES, ProposalError, parse_payload


async def roundtrip(db, hh, action, payload):
    """Preview, apply and revert; returns (preview, before, after)."""
    spec = ACTION_TYPES[action]
    parsed = parse_payload(action, payload)
    preview = await spec.preview(db, hh.id, parsed)
    before, after = await spec.apply(db, hh.id, parsed)
    return preview, before, after, spec


async def test_lease_payment_add_and_undo(db, make):
    hh = await make.household()
    unit = await make.unit(await make.property(hh))
    lz = await make.lease(unit, await make.tenant(hh), date(2026, 1, 1), date(2026, 12, 31))
    pv, b, a, spec = await roundtrip(db, hh, "lease.payment.add",
                                     {"lease_id": str(lz.id), "payment_date": "2026-03-01", "amount": "1500"})
    assert "1,500.00" in pv["summary"] or "1500.00" in pv["summary"]
    assert (await db.execute(select(func.count()).select_from(Payment).where(Payment.lease_id == lz.id))).scalar() == 1
    await spec.revert(db, hh.id, b, a)
    assert (await db.execute(select(func.count()).select_from(Payment).where(Payment.lease_id == lz.id))).scalar() == 0


async def test_duplicate_payment_is_warned(db, make):
    hh = await make.household()
    unit = await make.unit(await make.property(hh))
    lz = await make.lease(unit, await make.tenant(hh), date(2026, 1, 1))
    payload = {"lease_id": str(lz.id), "payment_date": "2026-03-01", "amount": "1500"}
    await roundtrip(db, hh, "lease.payment.add", payload)
    pv = await ACTION_TYPES["lease.payment.add"].preview(db, hh.id, parse_payload("lease.payment.add", payload))
    assert any("duplicate" in w.lower() for w in pv["warnings"])


async def test_property_expense_add_and_undo(db, make):
    hh = await make.household()
    prop = await make.property(hh)
    _, b, a, spec = await roundtrip(db, hh, "property.expense.add", {
        "property_id": str(prop.id), "expense_date": "2026-05-01", "amount": "300", "category": "repair",
        "description": "Fix sink"})
    q = select(func.count()).select_from(MaintenanceExpense).where(MaintenanceExpense.property_id == prop.id)
    assert (await db.execute(q)).scalar() == 1
    await spec.revert(db, hh.id, b, a)
    assert (await db.execute(q)).scalar() == 0


async def test_other_households_are_off_limits(db, make):
    mine, theirs = await make.household(), await make.household()
    their_prop = await make.property(theirs)
    with pytest.raises(ProposalError):
        await ACTION_TYPES["property.expense.add"].preview(db, mine.id, parse_payload("property.expense.add", {
            "property_id": str(their_prop.id), "expense_date": "2026-05-01", "amount": "1", "category": "repair",
            "description": "x"}))


async def test_salary_upsert_and_undo(db, make):
    hh = await make.household()
    user = await make.user(hh)
    db.add(SalaryWithholding(household_id=hh.id, user_id=user.id, year=2026, gross_wages=Decimal("100000"),
                             federal_wages=Decimal("90000")))
    await db.flush()
    _, b, a, spec = await roundtrip(db, hh, "salary.withholding.upsert", {
        "user_id": str(user.id), "year": 2026, "values": {"gross_wages": "120000"}})
    row = (await db.execute(select(SalaryWithholding).where(SalaryWithholding.user_id == user.id))).scalar_one()
    assert row.gross_wages == Decimal("120000")
    await spec.revert(db, hh.id, b, a)
    await db.refresh(row)
    assert row.gross_wages == Decimal("100000") and row.federal_wages == Decimal("90000")


async def test_salary_undo_refuses_after_a_later_edit(db, make):
    hh = await make.household()
    user = await make.user(hh)
    _, b, a, spec = await roundtrip(db, hh, "salary.withholding.upsert", {
        "user_id": str(user.id), "year": 2026, "values": {"gross_wages": "120000"}})
    row = (await db.execute(select(SalaryWithholding).where(SalaryWithholding.user_id == user.id))).scalar_one()
    row.gross_wages = Decimal("125000")
    await db.flush()
    with pytest.raises(ProposalError):
        await spec.revert(db, hh.id, b, a)


async def test_categorize_sets_the_label_reports_read(db, make):
    hh = await make.household()
    acct = await make.account(hh)
    t = await make.transaction(hh, acct, "COUNTY TREASURER", 1234.56, date(2026, 10, 1), "Food & Dining > Restaurants")
    _, b, a, spec = await roundtrip(db, hh, "transaction.categorize", {
        "transaction_ids": [str(t.id)], "category_label": "Housing > Property Tax"})
    await db.refresh(t)
    assert t.plaid_category == "Housing > Property Tax" and t.is_manual_category
    await spec.revert(db, hh.id, b, a)
    await db.refresh(t)
    assert t.plaid_category == "Food & Dining > Restaurants" and not t.is_manual_category


async def test_rule_create_and_undo(db, make):
    hh = await make.household()
    q = select(func.count()).select_from(CategorizationRule).where(CategorizationRule.household_id == hh.id)
    _, b, a, spec = await roundtrip(db, hh, "rule.create", {
        "name": "Interest", "match_value": "INTEREST PAYMENT", "category_string": "Income > Interest Income"})
    assert (await db.execute(q)).scalar() == 1
    await spec.revert(db, hh.id, b, a)
    assert (await db.execute(q)).scalar() == 0


async def test_merchant_bundle_applies_and_undoes_together(db, make):
    hh = await make.household()
    acct = await make.account(hh)
    t = await make.transaction(hh, acct, "INTEREST PAYMENT", -0.07, date(2026, 11, 25), "Uncategorized")
    _, b, a, spec = await roundtrip(db, hh, "merchant.categorize", {"merchant": "Interest", "items": [
        {"action_type": "transaction.categorize", "label": "x",
         "payload": {"transaction_ids": [str(t.id)], "category_label": "Income > Interest Income"}},
        {"action_type": "rule.create", "label": "y",
         "payload": {"name": "Interest", "match_value": "INTEREST PAYMENT",
                     "category_string": "Income > Interest Income"}}]})
    await db.refresh(t)
    assert t.plaid_category == "Income > Interest Income"
    await spec.revert(db, hh.id, b, a)
    await db.refresh(t)
    rules = (await db.execute(select(func.count()).select_from(CategorizationRule)
                              .where(CategorizationRule.household_id == hh.id))).scalar()
    assert t.plaid_category == "Uncategorized" and rules == 0


async def test_lease_update_and_undo(db, make):
    hh = await make.household()
    unit = await make.unit(await make.property(hh))
    lz = await make.lease(unit, await make.tenant(hh), date(2026, 7, 15), date(2027, 7, 31), rent=1750)
    _, b, a, spec = await roundtrip(db, hh, "lease.update", {"lease_id": str(lz.id), "deposit": "2150",
                                                             "move_in_date": "2026-07-15"})
    await db.refresh(lz)
    assert lz.deposit == Decimal("2150") and lz.move_in_date == date(2026, 7, 15)
    await spec.revert(db, hh.id, b, a)
    await db.refresh(lz)
    assert lz.deposit is None and lz.move_in_date is None and lz.monthly_rent == Decimal("1750")


async def test_lease_create_with_new_tenant_and_undo(db, make):
    hh = await make.household()
    unit = await make.unit(await make.property(hh))
    _, b, a, spec = await roundtrip(db, hh, "lease.create", {
        "unit_id": str(unit.id), "tenant_name": "Zed New", "lease_start": "2027-01-01", "lease_end": "2027-12-31",
        "monthly_rent": "2000"})
    assert a["created_tenant"]
    await spec.revert(db, hh.id, b, a)
    assert (await db.execute(select(func.count()).select_from(Tenant).where(Tenant.household_id == hh.id))).scalar() == 0
    assert (await db.execute(select(func.count()).select_from(Lease).where(Lease.unit_id == unit.id))).scalar() == 0


async def test_lease_create_undo_refuses_once_rent_is_recorded(db, make):
    hh = await make.household()
    unit = await make.unit(await make.property(hh))
    t = await make.tenant(hh)
    _, b, a, spec = await roundtrip(db, hh, "lease.create", {
        "unit_id": str(unit.id), "tenant_id": str(t.id), "lease_start": "2027-01-01", "monthly_rent": "2000"})
    db.add(Payment(lease_id=uuid.UUID(a["lease_id"]), payment_date=date(2027, 1, 1), amount=Decimal("2000")))
    await db.flush()
    with pytest.raises(ProposalError):
        await spec.revert(db, hh.id, b, a)


async def test_insurance_update_and_undo(db, make):
    hh = await make.household()
    pol = InsurancePolicy(household_id=hh.id, policy_type="home", provider="Allstate", premium_frequency="annual",
                          premium_amount=Decimal("1500"))
    db.add(pol)
    await db.flush()
    _, b, a, spec = await roundtrip(db, hh, "insurance.policy.update", {
        "policy_id": str(pol.id), "premium_amount": "1842", "renewal_date": "2027-04-01"})
    await db.refresh(pol)
    assert pol.premium_amount == Decimal("1842") and pol.renewal_date == date(2027, 4, 1)
    await spec.revert(db, hh.id, b, a)
    await db.refresh(pol)
    assert pol.premium_amount == Decimal("1500") and pol.renewal_date is None


async def test_land_value_set_and_undo(db, make):
    hh = await make.household()
    prop = await make.property(hh, price=160000)
    _, b, a, spec = await roundtrip(db, hh, "property.land_value.set", {"property_id": str(prop.id),
                                                                        "land_value": "25231"})
    await db.refresh(prop)
    assert prop.land_value == Decimal("25231")
    await spec.revert(db, hh.id, b, a)
    await db.refresh(prop)
    assert prop.land_value is None


async def test_document_bundle_undoes_every_item(db, make):
    hh = await make.household()
    prop = await make.property(hh, managed=True)
    unit = await make.unit(prop)
    lz = await make.lease(unit, await make.tenant(hh), date(2026, 1, 1))
    _, b, a, spec = await roundtrip(db, hh, "document.intake", {
        "document": {"kind": "property", "id": "x", "filename": "statement.pdf"},
        "items": [
            {"action_type": "lease.payment.add", "label": "rent",
             "payload": {"lease_id": str(lz.id), "payment_date": "2026-02-01", "amount": "1500"}},
            {"action_type": "property.expense.add", "label": "fee",
             "payload": {"property_id": str(prop.id), "expense_date": "2026-02-05", "amount": "120",
                         "category": "management_fee", "description": "Management fee"}}]})
    await spec.revert(db, hh.id, b, a)
    assert (await db.execute(select(func.count()).select_from(Payment).where(Payment.lease_id == lz.id))).scalar() == 0
    assert (await db.execute(select(func.count()).select_from(MaintenanceExpense)
                             .where(MaintenanceExpense.property_id == prop.id))).scalar() == 0


@pytest.mark.parametrize("action", ["document.crosscheck", "reconciliation.report", "tax.watch", "property.watch",
                                    "weekly.brief"])
def test_review_only_items_change_nothing(action):
    spec = ACTION_TYPES[action]
    # Review-only reports share the no-op apply/undo
    assert spec.apply.__name__ == "_crosscheck_apply" and spec.revert.__name__ == "_crosscheck_revert"
