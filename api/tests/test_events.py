"""Event bus (Phase 4): recording, merging bursts, dispatching to agents, follow-ups to approvals."""

import uuid
from datetime import date, datetime, timedelta, timezone

import pytest
from sqlalchemy import select

from app.models.agent import AgentEvent, AgentProposal
from app.models.rule import CategorizationRule
from app.services import categorizer, events


@pytest.fixture
def calls(monkeypatch):
    """Replace the real handlers (which queue Celery tasks) with recorders."""
    seen = []

    def rec(name, answer="ok"):
        def run(hh, payload):
            seen.append((name, payload))
            return answer
        return run

    def boom(hh, payload):
        raise RuntimeError("worker unreachable")

    monkeypatch.setattr(events, "HANDLERS", {
        "sync.completed": [events.Handler("Categorizer agent", rec("categorize"))],
        "document.uploaded": [events.Handler("Document intake agent", rec("intake"), when_paused=True)],
        "statement.received": [events.Handler("Reconciliation agent", rec("reconcile")),
                               events.Handler("Property watchdog", rec("watch"))],
        "nothing.here": [events.Handler("Quiet agent", rec("quiet", None))],
        "broken": [events.Handler("Broken agent", boom)],
    })
    return seen


async def _due(db, ev):
    ev.due_at = datetime.now(timezone.utc) - timedelta(seconds=5)
    await db.flush()


# ─── Recording ───────────────────────────────────────────────────────────────

async def test_event_is_sent_only_after_commit(db, make, sent_events):
    hh = await make.household()
    ev = await events.emit(db, hh.id, "statement.received", {"documents": ["a.pdf"]}, source="test")
    assert ev.status == "pending" and sent_events == []
    await db.commit()
    assert sent_events == [(str(ev.id), 0)]


async def test_a_burst_of_syncs_becomes_one_event(db, make, sent_events):
    hh = await make.household()
    early = "2026-03-01T12:00:00+00:00"
    first = await events.emit(db, hh.id, "sync.completed", {"accounts": ["Bank A"], "transactions_added": 3,
                                                             "added_since": "2026-03-01T12:05:00+00:00"},
                              dedupe_key="bank", delay=300)
    second = await events.emit(db, hh.id, "sync.completed", {"accounts": ["Bank B"], "transactions_added": 2,
                                                              "added_since": early}, dedupe_key="bank", delay=300)
    await db.commit()
    assert second.id == first.id and first.merged == 1
    assert first.payload == {"accounts": ["Bank A", "Bank B"], "transactions_added": 5, "added_since": early}
    assert len(sent_events) == 1 and sent_events[0][1] == 300
    rows = (await db.execute(select(AgentEvent).where(AgentEvent.household_id == hh.id))).scalars().all()
    assert len(rows) == 1


async def test_merging_never_waits_past_the_limit(db, make):
    hh = await make.household()
    ev = await events.emit(db, hh.id, "sync.completed", {"transactions_added": 1}, dedupe_key="bank", delay=300)
    ev.created_at = datetime.now(timezone.utc) - timedelta(hours=1)
    await events.emit(db, hh.id, "sync.completed", {"transactions_added": 1}, dedupe_key="bank", delay=300)
    assert ev.due_at <= ev.created_at + events.MAX_WAIT


async def test_handled_events_are_not_merged_into(db, make, calls):
    hh = await make.household()
    ev = await events.emit(db, hh.id, "sync.completed", {"transactions_added": 1}, dedupe_key="bank")
    await _due(db, ev)
    await events.handle(db, ev.id)
    later = await events.emit(db, hh.id, "sync.completed", {"transactions_added": 4}, dedupe_key="bank")
    assert later.id != ev.id and later.payload["transactions_added"] == 4


# ─── Dispatching ─────────────────────────────────────────────────────────────

async def test_event_starts_each_registered_agent(db, make, calls):
    hh = await make.household()
    ev = await events.emit(db, hh.id, "statement.received", {"documents": ["s.pdf"]})
    await _due(db, ev)
    done = await events.handle(db, ev.id)
    assert done.status == "done" and [c[0] for c in calls] == ["reconcile", "watch"]
    assert [r["agent"] for r in done.result] == ["Reconciliation agent", "Property watchdog"]
    assert await events.handle(db, ev.id) is None   # handled once only


async def test_not_due_yet_is_requeued_for_the_rest(db, make, calls, sent_events):
    hh = await make.household()
    ev = await events.emit(db, hh.id, "sync.completed", {"transactions_added": 1}, dedupe_key="bank", delay=300)
    assert await events.handle(db, ev.id) is None
    assert calls == [] and ev.status == "pending"
    assert sent_events and 200 < sent_events[-1][1] <= 300


async def test_paused_household_only_starts_intake(db, make, calls):
    hh = await make.household()
    hh.agents_paused = True
    sync = await events.emit(db, hh.id, "sync.completed", {"transactions_added": 2})
    upload = await events.emit(db, hh.id, "document.uploaded", {"intake_id": str(uuid.uuid4())})
    for ev in (sync, upload):
        await _due(db, ev)
    assert (await events.handle(db, sync.id)).status == "skipped"
    assert "paused" in sync.error.lower()
    assert (await events.handle(db, upload.id)).status == "done"
    assert [c[0] for c in calls] == ["intake"]


async def test_nothing_to_do_and_failures_are_recorded(db, make, calls):
    hh = await make.household()
    quiet = await events.emit(db, hh.id, "nothing.here", {})
    broken = await events.emit(db, hh.id, "broken", {})
    for ev in (quiet, broken):
        await _due(db, ev)
    assert (await events.handle(db, quiet.id)).status == "skipped"
    failed = await events.handle(db, broken.id)
    assert failed.status == "failed" and "unreachable" in failed.error


async def test_sweeper_resends_stuck_events(db, make, sent_events):
    hh = await make.household()
    ev = await events.emit(db, hh.id, "statement.received", {})
    ev.due_at = datetime.now(timezone.utc) - timedelta(hours=1)
    await db.flush()
    sent_events.clear()
    out = await events.sweep(db)
    assert out["resent"] >= 1 and (str(ev.id), 0) in sent_events


async def test_real_handlers_skip_what_isnt_theirs():
    assert events._categorize("hh", {"transactions_added": 0}) is None
    assert events._rule_backfill("hh", {"rule_ids": []}) is None
    assert events._lease_changed("hh", {"item_types": ["transaction.categorize"]}) is None


# ─── Approvals ───────────────────────────────────────────────────────────────

def test_approved_bundle_with_a_rule_needs_a_follow_up():
    rule_id = str(uuid.uuid4())
    p = AgentProposal(id=uuid.uuid4(), action_type="merchant.categorize", title="Acme",
                      after={"items": [{"action_type": "transaction.categorize", "after": {}},
                                       {"action_type": "rule.create", "after": {"rule_id": rule_id}}]})
    out = events.approved_payload(p)
    assert out["rule_ids"] == [rule_id] and events.approval_matters(out)


def test_approved_lease_change_needs_a_follow_up_but_a_payment_doesnt():
    lease = AgentProposal(id=uuid.uuid4(), action_type="lease.update", title="Lease", after={"lease_id": "x"})
    pay = AgentProposal(id=uuid.uuid4(), action_type="lease.payment.add", title="Rent", after={"payment_id": "x"})
    assert events.approval_matters(events.approved_payload(lease))
    assert not events.approval_matters(events.approved_payload(pay))


async def test_rule_backfill_proposes_only_older_uncategorized_matches(db, make):
    hh = await make.household()
    acct = await make.account(hh)
    old = await make.transaction(hh, acct, "ACME BILLING 0042", 80, date(2025, 6, 1))
    await make.transaction(hh, acct, "ACME BILLING 0043", 80, date(2025, 7, 1), "Utilities > Internet")
    await make.transaction(hh, acct, "OTHER PAYEE", 20, date(2025, 7, 2))
    rule = CategorizationRule(household_id=hh.id, name="Acme", category_string="Utilities > Internet",
                              match_field="name", match_type="contains", match_value="acme billing",
                              action="categorize", priority=0, is_active=True)
    db.add(rule)
    await db.flush()
    stats = await categorizer.backfill(db, hh.id, [rule.id])
    assert stats == {"rules": 1, "proposed": 1, "transactions": 1}
    prop = (await db.execute(select(AgentProposal).where(AgentProposal.household_id == hh.id))).scalar_one()
    assert prop.action_type == "transaction.categorize"
    assert prop.payload["transaction_ids"] == [str(old.id)]
    # Running it again proposes nothing new (the transaction is already in a proposal)
    assert (await categorizer.backfill(db, hh.id, [rule.id]))["proposed"] == 0


async def test_categorizer_after_a_sync_sees_only_what_it_added(db, make):
    hh = await make.household()
    acct = await make.account(hh)
    await make.transaction(hh, acct, "EARLIER PAYEE", 10, date.today())
    cutoff = datetime.now(timezone.utc) + timedelta(days=1)   # nothing was created after this
    assert await categorizer._candidates(db, hh.id, date.today() - timedelta(days=5), cutoff) == []
    assert len(await categorizer._candidates(db, hh.id, date.today() - timedelta(days=5))) == 1
