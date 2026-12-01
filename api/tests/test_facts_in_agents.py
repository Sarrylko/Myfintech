"""Phase 4 step 3: agents follow the household facts (in the model's instructions, and one real check)."""

import json
from datetime import date, timedelta
from decimal import Decimal

import pytest

from app.models.fact import HouseholdFact
from app.models.property_details import MaintenanceExpense
from app.services import categorizer, local_llm, property_watchdog as pw
from app.services import document_intake as di


async def _fact(db, hh, text, **kw):
    f = HouseholdFact(household_id=hh.id, text=text, status="active", **kw)
    db.add(f)
    await db.flush()
    return f


async def _expense(db, prop, amount, on=date(2026, 9, 1), category="repairs"):
    e = MaintenanceExpense(property_id=prop.id, expense_date=on, amount=Decimal(amount), category=category,
                           description=f"Work {amount}")
    db.add(e)
    await db.flush()
    return e


@pytest.fixture
def prompts(monkeypatch):
    """Capture what the agents send to the local model; answer with `reply`."""
    seen = {"messages": [], "reply": "{}"}

    async def fake_chat(messages, **kw):
        seen["messages"].append(messages)
        return seen["reply"]

    monkeypatch.setattr(local_llm, "chat", fake_chat)
    return seen


# ─── The real check: approval before any spending ────────────────────────────

async def test_approval_fact_flags_every_expense_at_its_property_only(db, make):
    hh = await make.household()
    strict = await make.property(hh, "1 Strict St", managed=True)
    normal = await make.property(hh, "2 Normal St", managed=True)
    await _fact(db, hh, "Manager must ask before spending anything", property_id=strict.id,
                check_kind="manager_spend_approval")
    small_strict = await _expense(db, strict, 80)
    await _expense(db, strict, 40, category="management_fee")   # fees are never flagged
    await _expense(db, normal, 80)                               # under the usual limit
    big_normal = await _expense(db, normal, 300)

    items = await pw._spend(db, hh.id, date(2026, 10, 1))
    keys = {i["key"]: i for i in items}
    assert set(keys) == {f"spend:{small_strict.id}", f"spend:{big_normal.id}"}
    assert "approval" in keys[f"spend:{small_strict.id}"]["note"].lower()
    assert keys[f"spend:{big_normal.id}"]["note"] is None


async def test_without_the_fact_the_usual_limit_applies(db, make):
    hh = await make.household()
    prop = await make.property(hh, managed=True)
    f = await _fact(db, hh, "Archived approval rule", property_id=prop.id, check_kind="manager_spend_approval")
    f.status = "archived"
    await db.flush()
    await _expense(db, prop, 80)
    assert await pw._spend(db, hh.id, date(2026, 10, 1)) == []


async def test_email_says_approval_was_required_only_where_a_fact_says_so(db, make, prompts):
    prompts["reply"] = json.dumps({"subject": "s", "body": "b"})
    items = [{"kind": "spend", "property": "1 Strict St", "label": "Repairs: x", "amount": "80.00", "when": "2026-09-01"},
             {"kind": "spend", "property": "2 Normal St", "label": "Repairs: y", "amount": "300.00", "when": "2026-09-02"}]
    rules = {"1 Strict St": "Household facts (...):\n- Manager must ask before spending anything"}
    drafts, problem = await pw._drafts(items, {"1 Strict St", "2 Normal St"}, rules, {"1 Strict St"})
    assert problem is None and len(drafts) == 2
    by_prop = {m[1]["content"].split("\n")[0]: m[1]["content"] for m in prompts["messages"]}
    strict, normal = by_prop["Property: 1 Strict St"], by_prop["Property: 2 Normal St"]
    assert "get approval before spending" in strict and "Manager must ask" in strict
    assert "approval" not in normal and "Household facts" not in normal


# ─── Facts in the model's instructions ───────────────────────────────────────

async def test_categorizer_instructions_include_its_facts(db, make, prompts):
    hh = await make.household()
    acct = await make.account(hh)
    await make.transaction(hh, acct, "WAREHOUSE CLUB PAYROLL", -1500, date.today())
    await _fact(db, hh, "Warehouse club deposits are salary.", topic="income")
    await _fact(db, hh, "Rent is recorded gross.", topic="rentals")          # not a categorizer topic
    await _fact(db, hh, "Only for intake.", topic="income", agents=["Document intake agent"])
    await categorizer.categorize(db, hh.id, date.today() - timedelta(days=5))
    system = prompts["messages"][0][0]["content"]
    assert "Warehouse club deposits are salary." in system
    assert "Rent is recorded gross." not in system and "Only for intake." not in system


async def test_intake_extraction_gets_the_facts_for_its_document_type(db, make, prompts):
    hh = await make.household()
    prop = await make.property(hh, "5 Statement Ave")
    await _fact(db, hh, "Rent is recorded gross.", topic="rentals", property_id=prop.id)
    await _fact(db, hh, "Trusts are not separate businesses.", topic="tax")
    token = await di.use_facts(db, hh.id, "owner_statement")
    try:
        await di._extract("Read the statement.", "Rent 1,000.00", None)
    finally:
        di.PROMPT_FACTS.reset(token)
    system = prompts["messages"][-1][0]["content"]
    assert system.startswith("Read the statement.")
    assert "[5 Statement Ave] Rent is recorded gross." in system and "Trusts" not in system
    assert "exactly as printed" in system
    # Outside an intake run nothing is added
    await di._extract("Read the statement.", "Rent 1,000.00", None)
    assert prompts["messages"][-1][0]["content"] == "Read the statement."


async def test_tax_forms_are_read_without_facts(db, make, prompts):
    """Facts in the prompt made the model invent a W-2 box-12 code (golden set, 2026-12-01)."""
    hh = await make.household()
    await _fact(db, hh, "Warehouse club deposits are salary.", topic="income")
    await _fact(db, hh, "General rule.", topic="general")
    for dtype in ("w2", "1099", "paystub"):
        token = await di.use_facts(db, hh.id, dtype)
        try:
            await di._extract("Read the form.", "Box 1 100.00", None)
        finally:
            di.PROMPT_FACTS.reset(token)
        assert prompts["messages"][-1][0]["content"] == "Read the form."
