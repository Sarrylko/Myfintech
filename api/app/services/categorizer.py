"""Categorizer agent (Phase 3, agent 3).

Finds uncategorized transactions, groups them by merchant, and asks the household's LOCAL model
to pick a category from the app's labels. Each merchant becomes one `merchant.categorize`
proposal: set those transactions' category, plus a rule so future bank syncs categorize the
merchant automatically. Nothing changes until a person approves; transactions categorized by hand
are never touched. Transaction descriptions go only to the local model (Hybrid AI).
"""

import asyncio
import json
import logging
import re
import uuid
from collections import defaultdict
from datetime import date, datetime, timedelta, timezone

from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.models.account import Account, Category, Transaction
from app.models.agent import AgentProposal
from app.models.rule import CategorizationRule
from app.services import facts, local_llm
from app.services.proposals import ACTION_TYPES, ProposalError, parse_payload
from app.services.taxonomy import UNCATEGORIZED, all_labels, label_for
from app.worker import celery_app
from app.services.agent_control import AgentsPaused, ensure_running, DailyCapReached, ensure_under_cap

log = logging.getLogger(__name__)

SOURCE = "Categorizer agent"
FACT_TOPICS = ("categories", "income")   # plus general ones
MAX_MERCHANTS = 40
MIN_CONFIDENCE = 0.6
NOISE = {"ppd", "id", "web", "pos", "ach", "des", "indn", "co", "orig", "name", "trn", "conf", "ref", "debit",
         "purchase", "card", "checkcard", "recurring", "sq", "tst", "pp", "www", "com", "inc", "llc"}
WEAK_RULE_TEXT = {"payment", "online", "transfer", "deposit", "purchase", "debit", "credit", "pos", "ach",
                  "withdrawal", "check", "fee", "interest", "zelle", "venmo", "paypal"}

PROMPT = """You categorize a household's bank and card transactions. Pick exactly one category from
this list (copy it exactly):
{labels}

Return only this JSON object:
{{"category": "<a label from the list>" or null, "confidence": <0 to 1>, "reason": "<a few words>",
  "rule_text": "<distinctive text from the description that future transactions from this payee will
                also contain>"}}
Rules:
- "out" is money spent or sent; "in" is money received. Money in is usually Income or Transfers.
- A card payment ("Payment Thank You", "Autopay") seen on a credit card account is Transfers > Credit Card Payment.
- Moving money between the household's own accounts is Transfers.
- Follow how this household already categorized similar payees (examples below) when they fit.
- rule_text: no dates, amounts, reference or confirmation numbers; null if there isn't any.
- Use null for category when you can't tell; a wrong guess is worse than none."""


def merchant_key(t: Transaction) -> str:
    base = (t.merchant_name or t.name or "").lower()
    words = [w for w in re.findall(r"[a-z][a-z&'.-]*", base) if w not in NOISE and len(w) > 1]
    return " ".join(words[:4]) or base[:30]


def _has_reference_number(s: str) -> bool:
    return bool(re.search(r"\d{4,}", s))


def _rule_text(suggested: str | None, names: list[str], merchant: str = "") -> str | None:
    """A rule match that every transaction in the group contains, that isn't too generic, and that
    names the payee (bank codes such as 'WEBPAYMENTSEC:CCD' appear on unrelated payments)."""
    lowered = [n.lower() for n in names]
    payee = {w for w in re.findall(r"[a-z]{3,}", merchant.lower()) if w not in NOISE and w not in WEAK_RULE_TEXT}

    def ok(text: str) -> bool:
        t = text.strip().lower()
        return (len(t) >= 4 and not _has_reference_number(t) and all(t in n for n in lowered)
                and not set(re.findall(r"[a-z]+", t)) <= WEAK_RULE_TEXT
                and (not payee or bool(payee & set(re.findall(r"[a-z]{3,}", t)))))

    if suggested and ok(suggested):
        return suggested.strip()
    # Fall back to the longest common prefix, cut at a word boundary
    prefix = lowered[0]
    for n in lowered[1:]:
        while not n.startswith(prefix):
            prefix = prefix[:-1]
    prefix = re.sub(r"\s+\S*$", "", prefix).strip() if " " in prefix else prefix.strip()
    prefix = re.split(r"\d{4,}", prefix)[0].strip()
    return prefix if len(prefix) >= 6 and ok(prefix) else None


IN_GROUPS = ("Income", "Transfers", "Financial")   # money received can only be one of these
THINK = True   # the model's thinking mode: slower, but noticeably better at picking categories


def _direction_ok(label: str, group: list) -> bool:
    flows = {t.amount > 0 for t, _ in group}           # True = money out
    top = label.split(" > ", 1)[0]
    if flows == {False}:
        return top in IN_GROUPS
    if flows == {True}:
        return top != "Income"
    return True


async def _examples_index(db: AsyncSession, hh: uuid.UUID) -> list[tuple[set[str], str, str]]:
    """Distinct (words, description, label) for transactions that already have a real category."""
    rows = (await db.execute(
        select(Transaction.name, Transaction.plaid_category).where(
            Transaction.household_id == hh, Transaction.plaid_category.isnot(None),
            func.lower(func.trim(Transaction.plaid_category)).notin_(list(UNCATEGORIZED)))
        .distinct().limit(5000))).all()
    out = []
    for name, label in rows:
        words = {w for w in re.findall(r"[a-z]{3,}", (name or "").lower()) if w not in NOISE}
        if words:
            out.append((words, name, label))
    return out


def _examples(index: list, merchant: str, limit: int = 6) -> list[str]:
    want = {w for w in re.findall(r"[a-z]{3,}", merchant.lower()) if w not in NOISE}
    scored = sorted(((len(want & words), name, label) for words, name, label in index if want & words),
                    key=lambda x: -x[0])
    seen, out = set(), []
    for _, name, label in scored:
        if (name, label) not in seen:
            seen.add((name, label))
            out.append(f'- "{name}" → {label}')
        if len(out) >= limit:
            break
    return out


def _fix_label(raw: str | None, labels: list[str]) -> str | None:
    if not raw:
        return None
    by_lower = {x.lower(): x for x in labels}
    if raw.strip().lower() in by_lower:
        return by_lower[raw.strip().lower()]
    tail = [x for x in labels if x.lower().endswith(" > " + raw.strip().lower())]
    return tail[0] if len(tail) == 1 else None


async def _candidates(db: AsyncSession, hh: uuid.UUID, since: date,
                      added_since: datetime | None = None) -> list[tuple[Transaction, Account | None]]:
    seen = set()
    for payload in (await db.execute(select(AgentProposal.payload).where(
            AgentProposal.household_id == hh, AgentProposal.source == SOURCE,
            AgentProposal.status.in_(("pending", "applied", "rejected", "reverted"))))).scalars().all():
        seen.update((payload or {}).get("transaction_ids", []))   # a single transaction.categorize
        for item in (payload or {}).get("items", []):              # a merchant.categorize bundle
            seen.update(item.get("payload", {}).get("transaction_ids", []))
    rows = (await db.execute(
        select(Transaction, Account).outerjoin(Account, Account.id == Transaction.account_id)
        .where(Transaction.household_id == hh, Transaction.is_ignored == False,  # noqa: E712
               Transaction.pending == False, Transaction.is_manual_category == False,  # noqa: E712
               Transaction.has_splits == False, Transaction.custom_category_id.is_(None),  # noqa: E712
               Transaction.date >= datetime.combine(since, datetime.min.time(), timezone.utc),
               or_(Transaction.plaid_category.is_(None),
                   func.lower(func.trim(Transaction.plaid_category)).in_(list(UNCATEGORIZED))),
               *([Transaction.created_at >= added_since] if added_since else []))
        .order_by(Transaction.date))).all()
    return [(t, a) for t, a in rows if str(t.id) not in seen]


async def _ask(merchant: str, group: list[tuple[Transaction, Account | None]], labels: list[str],
               examples: list[str] | None = None, facts_block: str = "") -> dict:
    accounts = {f"{a.name} ({a.type})" if a else "unknown account" for _, a in group}
    lines = [f"- {t.date.date()} \"{t.name}\" {abs(t.amount):.2f} {'out' if t.amount > 0 else 'in'}"
             for t, _ in group[:6]]
    user = (f"Payee: {merchant}\nAccount(s): {', '.join(sorted(accounts))}\n"
            f"{len(group)} transaction(s), for example:\n" + "\n".join(lines))
    if examples:
        user += "\n\nHow this household categorized similar transactions:\n" + "\n".join(examples)
    system = PROMPT.format(labels="\n".join(labels)) + (f"\n\n{facts_block}" if facts_block else "")
    raw = await local_llm.chat([{"role": "system", "content": system},
                                {"role": "user", "content": user}], json_format=True, temperature=0, num_ctx=8192,
                               think=THINK, timeout=600)
    try:
        data = json.loads(raw)
        return data if isinstance(data, dict) else {}
    except json.JSONDecodeError:
        return {}


async def categorize(db: AsyncSession, hh: uuid.UUID, since: date, added_since: datetime | None = None) -> dict:
    """Propose categories for uncategorized transactions since `since` (and, after a sync, only the
    ones it added: created at or after `added_since`). Commits each proposal.
    Raises local_llm.LocalLLMUnavailable if the local model isn't answering."""
    await ensure_running(db, hh)
    custom = (await db.execute(select(Category).where(Category.household_id == hh))).scalars().all()
    names = {c.id: c.name for c in custom}
    labels = all_labels([label_for(c.name, names.get(c.parent_id)) for c in custom])
    groups: dict[str, list] = defaultdict(list)
    for t, a in await _candidates(db, hh, since, added_since):
        groups[merchant_key(t)].append((t, a))
    ordered = sorted(groups.items(), key=lambda kv: (-len(kv[1]), -float(sum(abs(t.amount) for t, _ in kv[1]))))
    index = await _examples_index(db, hh)
    facts_block = facts.for_prompt(await facts.relevant(db, hh, agent=SOURCE, topics=FACT_TOPICS),
                                   await facts.addresses(db, hh))
    rules = (await db.execute(select(CategorizationRule).where(
        CategorizationRule.household_id == hh, CategorizationRule.is_active == True))).scalars().all()  # noqa: E712

    stats = {"merchants": len(groups), "transactions": sum(len(g) for g in groups.values()),
             "proposed": 0, "unsure": 0, "over_limit": max(0, len(groups) - MAX_MERCHANTS)}
    for merchant, group in ordered[:MAX_MERCHANTS]:
        try:
            await ensure_under_cap(db, hh, source=SOURCE)
        except DailyCapReached:
            stats["capped"] = True
            break
        answer = await _ask(merchant, group, labels, _examples(index, merchant), facts_block)
        label = _fix_label(answer.get("category"), labels)
        if label and not _direction_ok(label, group):
            label = None   # e.g. money received put in a spending or savings category
        try:
            confidence = float(answer.get("confidence") or 0)
        except (TypeError, ValueError):
            confidence = 0.0
        if not label or confidence < MIN_CONFIDENCE:
            stats["unsure"] += 1
            continue
        txns = [t for t, _ in group]
        reason = str(answer.get("reason") or "")[:200]
        checks = [{"check": "model", "ok": True,
                   "message": f"Local model: {reason or 'no reason given'} (confidence {confidence:.0%})"}]
        items = [{"action_type": "transaction.categorize",
                  "label": f"{len(txns)} transaction(s) → {label}",
                  "payload": {"transaction_ids": [str(t.id) for t in txns], "category_label": label}}]

        text = _rule_text(answer.get("rule_text"), [t.name or "" for t in txns], merchant)
        covered = [r for r in rules if r.match_field == "name" and text and
                   all((r.match_value or "").lower() in (t.name or "").lower() for t in txns)]
        types = {a.type for _, a in group if a}
        if text and not covered:
            items.append({"action_type": "rule.create",
                          "label": f"Rule: description contains '{text}' → {label}",
                          "payload": {"name": f"{merchant.title()} → {label}"[:255], "match_field": "name",
                                      "match_type": "contains", "match_value": text, "category_string": label,
                                      "account_type_filter": next(iter(types)) if len(types) == 1 else None}})
        elif covered:
            checks.append({"check": "rule", "ok": True, "message": f"A rule already matches ('{covered[0].name}')."})
        else:
            checks.append({"check": "rule", "ok": False, "message": "No stable text to match future transactions "
                                                                     "on, so no rule is proposed."})

        try:
            payload = parse_payload("merchant.categorize", {"merchant": merchant.title()[:255], "items": items,
                                                            "checks": checks})
            preview = await ACTION_TYPES["merchant.categorize"].preview(db, hh, payload)
        except ProposalError as e:
            log.warning("Categorizer skipped %s: %s", merchant, e)
            continue
        # A rule that would also re-label lots of differently categorized transactions is too broad
        rule_preview = next((i for i in preview["items"] if i["action_type"] == "rule.create"), None)
        if rule_preview and any("Also matches" in w for w in rule_preview.get("warnings", [])):
            preview["warnings"].append("Check the rule: it also matches transactions in other categories.")
        total = sum(abs(t.amount) for t in txns)
        db.add(AgentProposal(household_id=hh, source=SOURCE, action_type="merchant.categorize",
                             title=f"{merchant.title()}: {len(txns)} transaction(s), {total:,.2f} → {label}"[:200],
                             rationale="Uncategorized transactions from one payee. The local model picked the "
                                       "category; the rule keeps future ones categorized.",
                             payload=payload.model_dump(mode="json"), preview=preview))
        await db.commit()
        stats["proposed"] += 1
    return stats


@celery_app.task(bind=True, name="app.services.categorizer.run_categorizer", max_retries=48, default_retry_delay=900)
def run_categorizer(self, household_id: str, since: str | None = None, added_since: str | None = None) -> dict:
    """Worker entry point; retries every 15 minutes for up to 12 hours while the local model is off.
    After a sync (`added_since` set) it looks back a year, but only at what that sync added."""
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

    added = datetime.fromisoformat(added_since) if added_since else None
    start = date.fromisoformat(since) if since else date.today() - timedelta(days=365 if added else 45)

    async def _go():
        engine = create_async_engine(settings.database_url, pool_pre_ping=True)
        try:
            async with async_sessionmaker(engine, expire_on_commit=False)() as db:
                return await categorize(db, uuid.UUID(household_id), start, added)
        finally:
            await engine.dispose()

    try:
        result = asyncio.run(_go())
    except local_llm.LocalLLMUnavailable as e:
        raise self.retry(exc=e)
    except AgentsPaused:
        log.info("Categorizer for %s skipped: agents are paused", household_id)
        return {"paused": True}
    log.info("Categorizer for %s since %s: %s", household_id, start, result)
    return result


@celery_app.task(name="app.services.categorizer.categorize_all")
def categorize_all() -> None:
    """Daily, after the bank sync: new uncategorized transactions from the last 45 days."""
    from sqlalchemy import create_engine, text

    engine = create_engine(settings.database_url_sync)
    with engine.connect() as conn:
        ids = [r[0] for r in conn.execute(text("select distinct household_id from accounts"))]
    engine.dispose()
    for hh in ids:
        run_categorizer.delay(str(hh))


# ─── Follow-up to an approved rule (event bus) ───────────────────────────────

async def backfill(db: AsyncSession, hh: uuid.UUID, rule_ids: list[uuid.UUID]) -> dict:
    """A rule only categorizes transactions that arrive after it. When a person approves one, propose
    applying it to older uncategorized transactions it matches (one proposal per rule)."""
    from app.routers.rules import _match_rule

    await ensure_running(db, hh)
    rules = (await db.execute(select(CategorizationRule).where(
        CategorizationRule.household_id == hh, CategorizationRule.id.in_(rule_ids),
        CategorizationRule.is_active == True))).scalars().all()  # noqa: E712
    candidates = await _candidates(db, hh, date(1900, 1, 1))
    stats = {"rules": len(rules), "proposed": 0, "transactions": 0}
    taken: set[uuid.UUID] = set()
    for rule in rules:
        if getattr(rule, "action", "categorize") != "categorize" or not rule.category_string:
            continue
        txns = [t for t, a in candidates if t.id not in taken and _match_rule(rule, t, a.type if a else "")]
        if not txns:
            continue
        await ensure_under_cap(db, hh, source=SOURCE)
        try:
            payload = parse_payload("transaction.categorize", {"transaction_ids": [str(t.id) for t in txns],
                                                               "category_label": rule.category_string})
            preview = await ACTION_TYPES["transaction.categorize"].preview(db, hh, payload)
        except ProposalError as e:
            log.warning("Rule backfill skipped %s: %s", rule.name, e)
            continue
        taken.update(t.id for t in txns)
        total = sum(abs(t.amount) for t in txns)
        db.add(AgentProposal(household_id=hh, source=SOURCE, action_type="transaction.categorize",
                             title=f"Rule '{rule.name}': {len(txns)} older transaction(s), {total:,.2f}"[:200],
                             rationale="You approved this rule. Rules only categorize new transactions, so these "
                                       "older uncategorized ones that match it are still uncategorized.",
                             payload=payload.model_dump(mode="json"), preview=preview))
        await db.commit()
        stats["proposed"] += 1
        stats["transactions"] += len(txns)
    return stats


@celery_app.task(name="app.services.categorizer.backfill_rules")
def backfill_rules(household_id: str, rule_ids: list[str]) -> dict:
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

    async def _go():
        engine = create_async_engine(settings.database_url, pool_pre_ping=True)
        try:
            async with async_sessionmaker(engine, expire_on_commit=False)() as db:
                return await backfill(db, uuid.UUID(household_id), [uuid.UUID(r) for r in rule_ids])
        finally:
            await engine.dispose()

    try:
        result = asyncio.run(_go())
    except (AgentsPaused, DailyCapReached) as e:
        log.info("Rule backfill for %s skipped: %s", household_id, e)
        return {"skipped": str(e)}
    log.info("Rule backfill for %s: %s", household_id, result)
    return result
