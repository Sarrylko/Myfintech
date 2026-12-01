"""Household facts (Phase 4): which facts each agent sees, and proposing, applying and undoing them."""

import uuid

import pytest
from sqlalchemy import select

from app.models.fact import HouseholdFact
from app.services import facts
from app.services.proposals import ACTION_TYPES, ProposalError, parse_payload


async def _fact(db, hh, text, **kw):
    f = HouseholdFact(household_id=hh.id, text=text, status=kw.pop("status", "active"), **kw)
    db.add(f)
    await db.flush()
    return f


async def test_each_agent_sees_its_own_and_household_wide_facts(db, make):
    hh = await make.household()
    p1, p2 = await make.property(hh, "1 First St"), await make.property(hh, "2 Second St")
    await _fact(db, hh, "Everyone follows this", topic="general")
    await _fact(db, hh, "Only the categorizer", topic="categories", agents=["Categorizer agent"])
    await _fact(db, hh, "Only for the first property", topic="rentals", property_id=p1.id)
    await _fact(db, hh, "Retired rule", topic="general", status="archived")
    other = await make.household()
    await _fact(db, other, "Another household's fact", topic="general")

    texts = lambda rows: sorted(f.text for f in rows)  # noqa: E731
    assert texts(await facts.relevant(db, hh.id, agent="Property watchdog")) == [
        "Everyone follows this", "Only for the first property"]
    assert "Only the categorizer" in texts(await facts.relevant(db, hh.id, agent="Categorizer agent"))
    assert texts(await facts.relevant(db, hh.id, property_ids=[p2.id])) == ["Everyone follows this",
                                                                           "Only the categorizer"]
    assert texts(await facts.relevant(db, hh.id, property_ids=[])) == ["Everyone follows this",
                                                                      "Only the categorizer"]
    assert texts(await facts.relevant(db, hh.id, topics=["rentals"])) == ["Everyone follows this",
                                                                         "Only for the first property"]


async def test_prompt_block_names_the_property(db, make):
    hh = await make.household()
    prop = await make.property(hh, "9 Elm St")
    rows = [await _fact(db, hh, "Rent is recorded gross.", topic="rentals", property_id=prop.id),
            await _fact(db, hh, "Bonus income counts as salary.", topic="income")]
    block = facts.for_prompt(rows, await facts.addresses(db, hh.id))
    assert "- [9 Elm St] Rent is recorded gross." in block and "- Bonus income counts as salary." in block
    assert facts.for_prompt([]) == ""


async def test_propose_a_fact_then_undo(db, make):
    hh = await make.household()
    prop = await make.property(hh)
    spec = ACTION_TYPES["fact.create"]
    p = parse_payload("fact.create", {"text": "  The manager needs approval before any repair. ", "topic": "rentals",
                                      "property_id": str(prop.id), "agents": ["Property watchdog"]})
    pv = await spec.preview(db, hh.id, p)
    assert "12 Test St" in pv["summary"] and pv["warnings"] == []
    before, after = await spec.apply(db, hh.id, p)
    f = (await db.execute(select(HouseholdFact).where(HouseholdFact.household_id == hh.id))).scalar_one()
    assert f.text == "The manager needs approval before any repair." and f.agents == ["Property watchdog"]
    # Proposing the same fact again is flagged
    assert (await spec.preview(db, hh.id, p))["warnings"]
    await spec.revert(db, hh.id, before, after)
    assert (await db.execute(select(HouseholdFact).where(HouseholdFact.household_id == hh.id))).first() is None


async def test_undoing_a_new_fact_refuses_after_it_was_edited(db, make):
    hh = await make.household()
    spec = ACTION_TYPES["fact.create"]
    before, after = await spec.apply(db, hh.id, parse_payload("fact.create", {"text": "Original wording"}))
    f = (await db.execute(select(HouseholdFact).where(HouseholdFact.household_id == hh.id))).scalar_one()
    f.text = "Edited by hand"
    await db.flush()
    with pytest.raises(ProposalError):
        await spec.revert(db, hh.id, before, after)


async def test_change_and_archive_a_fact_then_undo(db, make):
    hh = await make.household()
    prop = await make.property(hh)
    f = await _fact(db, hh, "Old wording", topic="general", property_id=prop.id)
    spec = ACTION_TYPES["fact.update"]
    p = parse_payload("fact.update", {"fact_id": str(f.id), "text": "New wording", "status": "archived",
                                      "clear_property": True})
    pv = await spec.preview(db, hh.id, p)
    assert pv["summary"].startswith("Archive") and {c["field"] for c in pv["changes"]} == {"text", "status",
                                                                                            "property_id"}
    before, after = await spec.apply(db, hh.id, p)
    assert (f.text, f.status, f.property_id) == ("New wording", "archived", None)
    await spec.revert(db, hh.id, before, after)
    assert (f.text, f.status, f.property_id) == ("Old wording", "active", prop.id)


async def test_change_undo_refuses_after_a_later_edit(db, make):
    hh = await make.household()
    f = await _fact(db, hh, "Wording", topic="general")
    spec = ACTION_TYPES["fact.update"]
    before, after = await spec.apply(db, hh.id, parse_payload("fact.update", {"fact_id": str(f.id),
                                                                              "topic": "tax"}))
    f.topic = "income"
    await db.flush()
    with pytest.raises(ProposalError):
        await spec.revert(db, hh.id, before, after)


async def test_facts_stay_inside_the_household(db, make):
    hh, other = await make.household(), await make.household()
    theirs = await _fact(db, other, "Not yours")
    their_prop = await make.property(other)
    with pytest.raises(ProposalError):
        await ACTION_TYPES["fact.update"].preview(db, hh.id, parse_payload("fact.update", {
            "fact_id": str(theirs.id), "status": "archived"}))
    with pytest.raises(ProposalError):
        await ACTION_TYPES["fact.create"].preview(db, hh.id, parse_payload("fact.create", {
            "text": "Points at someone else's property", "property_id": str(their_prop.id)}))


def test_unknown_topic_or_agent_is_refused():
    with pytest.raises(Exception):
        parse_payload("fact.create", {"text": "Valid text", "topic": "gossip"})
    with pytest.raises(Exception):
        parse_payload("fact.create", {"text": "Valid text", "agents": ["Rogue agent"]})
    assert parse_payload("fact.update", {"fact_id": str(uuid.uuid4())})
