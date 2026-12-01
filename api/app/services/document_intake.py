"""Document intake agent.

When a supported document is uploaded (or someone presses "Run intake"), the
household's LOCAL model reads it, the numbers are checked, matched against what the
app already has, and turned into one `document.intake` proposal for a person to
approve. Nothing is written to the household's data until then, and the document
never leaves the home network (Hybrid AI).

Supported so far:
  financial / pay_stub          → the person's full-year salary figures
  property  / owner_statement   → rent received and manager fees/repairs
"""

import asyncio
import json
import logging
import re
import uuid
from datetime import date, datetime, timedelta, timezone
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from contextvars import ContextVar
from typing import Any

from pydantic import ValidationError
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.models.agent import AgentProposal, DocumentIntake
from app.models.property import Property
from app.models.property_details import MaintenanceExpense
from app.models.rental import Lease, Payment, Tenant, Unit
from app.models.user import User
from app.services import document_qa, facts, local_llm
from app.services.pdf_extractor import extract_pdf_text
from app.services.agent_control import PAUSED_MESSAGE, DailyCapReached, agents_paused, ensure_under_cap
from app.services.proposals import ACTION_TYPES, ProposalError, parse_payload
from app.services.tax_tables import table_for
from app.worker import celery_app

log = logging.getLogger(__name__)

SOURCE = "Document intake agent"
SUPPORTED = {("financial", "pay_stub"): "paystub", ("property", "owner_statement"): "owner_statement"}
MATCH_DAYS = 10          # a recorded payment/expense within this many days with the same amount is "already recorded"
CENT = Decimal("0.01")


class IntakeError(ValueError):
    """The document can't be turned into a proposal; the message is shown on the document."""


def intake_type(kind: str, category: str | None, row: Any = None) -> str | None:
    """Which intake handler reads this document, or None. A financial document uploaded on an
    insurance policy is that policy's document whatever its category."""
    if kind == "financial" and getattr(row, "insurance_policy_id", None):
        return "insurance"
    return SUPPORTED.get((kind, category or ""))


# ─── Small helpers ───────────────────────────────────────────────────────────

def _num(v: Any) -> Decimal | None:
    if v is None or v == "":
        return None
    if isinstance(v, (int, float, Decimal)):
        d = Decimal(str(v))
    else:
        s = str(v).strip().replace("$", "").replace(",", "")
        neg = s.startswith("(") and s.endswith(")")
        s = s.strip("()")
        try:
            d = Decimal(s)
        except InvalidOperation:
            return None
        d = -d if neg else d
    return d.quantize(CENT, rounding=ROUND_HALF_UP)


def _date(v: Any) -> date | None:
    if not v:
        return None
    for fmt in ("%Y-%m-%d", "%m/%d/%Y", "%m/%d/%y"):
        try:
            return datetime.strptime(str(v).strip()[:10], fmt).date()
        except ValueError:
            continue
    return None


def _m(d: Decimal | None) -> str | None:
    return None if d is None else f"{d:,.2f}"


def _words(s: str | None) -> set[str]:
    return {w for w in re.findall(r"[a-z0-9]+", (s or "").lower()) if len(w) > 1}


def _check(name: str, ok: bool, message: str) -> dict:
    return {"check": name, "ok": ok, "message": message}


def _layout_text(path: str) -> str | None:
    """PDF text with the page layout kept, so table columns (current vs YTD) stay apart."""
    import pdfplumber

    try:
        with pdfplumber.open(path) as pdf:
            pages = [(pg.extract_text(layout=True) or "").rstrip() for pg in pdf.pages]
    except Exception:  # noqa: BLE001 — fall back to the plain text
        return None
    text = "\n\n".join(pg for pg in pages if pg.strip())
    return re.sub(r"[ \t]+\n", "\n", text) or None


async def _read(doc: "document_qa._Doc") -> tuple[str | None, list[str] | None]:
    """The document's text, or page images for the vision model when it has no text layer."""
    text = None
    if doc.row.content_type == "application/pdf":
        text = await asyncio.to_thread(_layout_text, str(doc.path))
    text = text or getattr(doc.row, "extracted_text", None)
    if not text and doc.row.content_type == "application/pdf":
        text = await asyncio.to_thread(extract_pdf_text, str(doc.path))
    if text:
        return text[: document_qa.MAX_TEXT_CHARS], None
    if doc.row.content_type == "application/pdf":
        images, _ = await asyncio.to_thread(document_qa._page_images, doc.path)
        return None, images
    if doc.row.content_type in document_qa.IMAGE_TYPES:
        import base64
        return None, [base64.standard_b64encode(await asyncio.to_thread(doc.path.read_bytes)).decode()]
    raise IntakeError(f"Can't read {doc.row.content_type} files")


# Household facts for the document being read, set for the length of one intake run (`use_facts`)
PROMPT_FACTS: ContextVar[str] = ContextVar("intake_prompt_facts", default="")
# Tax forms and paystubs get no facts: they must be read exactly as printed, and the golden set showed
# facts in the prompt made the model add a box-12 code that isn't on a W-2. The facts still apply
# afterwards, when deciding what to do with the figures.
FACT_TOPICS = {"owner_statement": ("rentals",), "lease": ("rentals",), "new_lease": ("rentals",),
               "insurance": ("insurance",)}


async def use_facts(db: AsyncSession, hh: uuid.UUID, dtype: str):
    """Put the household facts for this document type into the extraction prompts. Returns a token
    for PROMPT_FACTS.reset()."""
    if dtype not in FACT_TOPICS:
        return PROMPT_FACTS.set("")
    rows = await facts.relevant(db, hh, agent=SOURCE, topics=FACT_TOPICS[dtype])
    return PROMPT_FACTS.set(facts.for_prompt(rows, await facts.addresses(db, hh)))


async def _extract(system: str, text: str | None, images: list[str] | None) -> dict:
    """Ask the local model for JSON; one retry if it isn't valid."""
    if PROMPT_FACTS.get():
        system = (f"{system}\n\n{PROMPT_FACTS.get()}\nThe facts explain how the household records "
                  "things; they never change what the document says. Read every figure exactly as printed.")
    user: dict[str, Any] = {"role": "user", "content": f"Document:\n\n{text}" if text else "The document is attached as images."}
    if images:
        user["images"] = images
    model = None if text else settings.local_vision_model
    messages = [{"role": "system", "content": system}, user]
    for attempt in range(2):
        raw = await local_llm.chat(messages, model=model, num_ctx=16384, json_format=True, temperature=0)
        try:
            data = json.loads(raw)
            if isinstance(data, dict):
                return data
        except json.JSONDecodeError:
            pass
        messages = messages + [{"role": "assistant", "content": raw},
                               {"role": "user", "content": "That wasn't valid JSON. Reply with the JSON object only."}]
    raise IntakeError("The local model didn't return readable data for this document")


# ─── Paystubs ────────────────────────────────────────────────────────────────

PAYSTUB_LINES = (
    "gross_pay", "federal_taxable_wages", "medicare_wages", "federal_income_tax", "state_income_tax",
    "social_security_tax", "medicare_tax", "traditional_401k", "roth_401k", "hsa", "health_insurance",
    "fsa", "group_term_life", "net_pay",
)
# Deductions the stub itemizes and we read. Anything else (ESPP, after-tax items, dues…) is the
# remainder gross − these − net, worked out here rather than read: models tend to read subtotal
# lines ("total pre-tax deductions") into an "other" bucket and count items twice.
DEDUCTIONS = ("federal_income_tax", "state_income_tax", "social_security_tax", "medicare_tax",
              "traditional_401k", "roth_401k", "hsa", "health_insurance", "fsa")
PRETAX_CAFETERIA = ("hsa", "health_insurance", "fsa")      # reduce federal and Medicare wages
# paystub line -> salary_withholdings field. Health insurance isn't written: W-2 box 12DD includes the
# employer's share, which a paystub doesn't show.
TO_SALARY = {
    "gross_pay": "gross_wages", "federal_taxable_wages": "federal_wages", "medicare_wages": "medicare_wages",
    "federal_income_tax": "federal_income_tax", "state_income_tax": "state_income_tax",
    "social_security_tax": "social_security_tax", "medicare_tax": "medicare_tax",
    "traditional_401k": "traditional_401k", "roth_401k": "roth_401k", "hsa": "hsa",
    "fsa": "fsa_section125", "group_term_life": "group_term_life",
}
WAGE_LINES = ("federal_taxable_wages", "medicare_wages")

PAYSTUB_PROMPT = """You read one US paystub and return its figures as JSON. Return only this object:
{
  "employee_name": string, "employer_name": string,
  "pay_date": "YYYY-MM-DD", "period_start": "YYYY-MM-DD", "period_end": "YYYY-MM-DD",
  "pay_frequency": "weekly" | "biweekly" | "semimonthly" | "monthly" | null,
  "lines": {
""" + ",\n".join(f'    "{k}": {{"current": number|null, "ytd": number|null}}' for k in PAYSTUB_LINES) + """
  }
}
Meaning of the lines:
- gross_pay: total gross earnings. federal_taxable_wages / medicare_wages: only if the stub shows them.
- federal_income_tax, state_income_tax, social_security_tax (OASDI), medicare_tax (include additional Medicare).
- traditional_401k: pre-tax 401(k); roth_401k: Roth 401(k); hsa: HSA payroll deductions.
- health_insurance: pre-tax medical + dental + vision premiums combined. fsa: health or dependent-care FSA.
- group_term_life: imputed income for group-term life (an earning, not a deduction).
- net_pay: take-home pay.
Rules:
- Use the individual line for each item, never a subtotal such as "total deductions" or "total pre-tax".
- "current" is this pay period, "ytd" is year to date. A pay-period amount is small next to its
  year-to-date total; keep the two columns apart.
- Positive numbers without $ or commas. Use null when the stub doesn't show a value. Don't calculate."""


def _remaining_paydays(pay_date: date, freq: str) -> int:
    year_end = date(pay_date.year, 12, 31)
    if freq in ("weekly", "biweekly"):
        step, n, d = (7 if freq == "weekly" else 14), 0, pay_date
        while (d := d + timedelta(days=step)) <= year_end:
            n += 1
        return n
    if freq == "semimonthly":
        return 2 * (12 - pay_date.month) + (1 if pay_date.day <= 15 else 0)
    return 12 - pay_date.month   # monthly


def _frequency(data: dict, checks: list[dict]) -> str:
    f = (data.get("pay_frequency") or "").lower().replace("-", "")
    if f in ("weekly", "biweekly", "semimonthly", "monthly"):
        return f
    start, end = _date(data.get("period_start")), _date(data.get("period_end"))
    if start and end:
        days = (end - start).days + 1
        for lo, hi, name in ((6, 8, "weekly"), (13, 15, "biweekly"), (15, 17, "semimonthly"), (27, 32, "monthly")):
            if lo <= days <= hi:
                return name
    checks.append(_check("frequency", False, "Couldn't tell how often this person is paid; assumed every two weeks."))
    return "biweekly"


def _stub_values(data: dict) -> tuple[dict, dict]:
    lines = data.get("lines") or {}
    return ({k: _num((lines.get(k) or {}).get("current")) for k in PAYSTUB_LINES},
            {k: _num((lines.get(k) or {}).get("ytd")) for k in PAYSTUB_LINES})


def _unitemized(vals: dict) -> Decimal | None:
    """Deductions the stub has beyond the ones we read: gross − itemized deductions − net."""
    if vals["gross_pay"] is None or vals["net_pay"] is None:
        return None
    return vals["gross_pay"] - sum((vals[k] or Decimal(0)) for k in DEDUCTIONS) - vals["net_pay"]


def _stub_problems(data: dict) -> list[str]:
    """Signs the stub was misread (columns mixed up, items counted twice). Empty when it looks right."""
    cur, ytd = _stub_values(data)
    problems = []
    if not ytd["gross_pay"]:
        return ["year-to-date gross pay is missing"]
    if ytd["net_pay"] is None:
        problems.append("year-to-date net pay is missing")
    if cur["gross_pay"] is None:
        problems.append("this period's gross pay is missing")
    elif cur["gross_pay"] > ytd["gross_pay"]:
        problems.append(f"this period's gross ({_m(cur['gross_pay'])}) is more than year to date "
                        f"({_m(ytd['gross_pay'])})")
    elif cur["gross_pay"] == ytd["gross_pay"] and (_date(data.get("pay_date")) or date.min).month > 1:
        problems.append("this period's gross equals the year-to-date gross")
    rest_y, rest_c = _unitemized(ytd), _unitemized(cur)
    if rest_y is not None:
        share_y = rest_y / ytd["gross_pay"]
        if share_y < Decimal("-0.005"):
            problems.append(f"year-to-date deductions add up to more than gross minus net "
                            f"(by {_m(-rest_y)}); something was counted twice")
        elif share_y > Decimal("0.30"):
            problems.append(f"{share_y:.0%} of year-to-date gross is unaccounted for between deductions and net")
        if rest_c is not None and cur["gross_pay"]:
            share_c = rest_c / cur["gross_pay"]
            if abs(share_c - share_y) > Decimal("0.10"):
                problems.append(f"this period's and year-to-date deductions don't match in proportion "
                                f"({share_c:.0%} vs {share_y:.0%} of gross left over)")
    return problems


async def _extract_paystub(text: str | None, images: list[str] | None, doc=None) -> dict:
    """Read the stub; if it looks misread, re-read once with what was wrong."""
    first = await _extract(PAYSTUB_PROMPT, text, images)
    problems = _stub_problems(first)
    if not problems:
        return first
    retry_prompt = (PAYSTUB_PROMPT + "\n\nA previous reading of this stub was inconsistent: " + "; ".join(problems) +
                    ". Re-read every line, keep the current and year-to-date columns apart, and use individual "
                    "lines rather than subtotals.")
    second = await _extract(retry_prompt, text, images)
    return second if len(_stub_problems(second)) < len(problems) else first


async def _household_user(db: AsyncSession, hh: uuid.UUID, owner_id: uuid.UUID | None, name: str | None) -> User:
    users = (await db.execute(select(User).where(User.household_id == hh, User.is_active.is_(True)))).scalars().all()
    if owner_id:
        for u in users:
            if u.id == owner_id:
                return u
    want = _words(name)
    scored = sorted(((len(want & _words(u.full_name)), u) for u in users), key=lambda x: -x[0])
    if scored and scored[0][0] >= 1 and (len(scored) == 1 or scored[0][0] > scored[1][0]):
        return scored[0][1]
    raise IntakeError("Couldn't tell whose paystub this is. Set the document's owner and run intake again.")


async def _paystub(db: AsyncSession, hh: uuid.UUID, doc: "document_qa._Doc", data: dict) -> dict:
    problems = _stub_problems(data)
    if problems:
        raise IntakeError("The figures read from this stub don't add up (" + "; ".join(problems) +
                          "). Nothing was proposed; enter them by hand or re-run intake.")
    cur, ytd = _stub_values(data)
    pay_date = _date(data.get("pay_date")) or _date(data.get("period_end"))
    if not pay_date:
        raise IntakeError("Couldn't read the pay date")
    checks: list[dict] = []

    rest_c, rest_y = _unitemized(cur), _unitemized(ytd)
    if rest_y is not None and rest_y > Decimal("1.00"):
        checks.append(_check("unitemized", True,
                             f"Other deductions not read line by line (ESPP, after-tax items, dues…): "
                             f"{_m(rest_c)} this period, {_m(rest_y)} year to date. Gross minus these and the "
                             f"listed deductions equals net pay."))

    freq = _frequency(data, checks)
    remaining = _remaining_paydays(pay_date, freq)

    # Full-year figures: year to date plus this paycheck repeated for each payday left in the year
    def year(k: str) -> Decimal:
        return (ytd[k] or Decimal(0)) + (cur[k] or Decimal(0)) * remaining

    full = {k: year(k) for k in TO_SALARY if ytd[k] is not None and k not in WAGE_LINES}
    scale = full["gross_pay"] / ytd["gross_pay"]
    cafeteria = sum(year(k) for k in PRETAX_CAFETERIA)

    # Taxable wages grow with gross pay; scaling the year-to-date figure keeps one misread
    # this-period number from skewing the year.
    fed_ceiling = ytd["gross_pay"] - (ytd["traditional_401k"] or Decimal(0)) + Decimal("1.00")
    if ytd["federal_taxable_wages"] and ytd["federal_taxable_wages"] <= fed_ceiling:
        full["federal_taxable_wages"] = (ytd["federal_taxable_wages"] * scale).quantize(CENT)
    else:
        full["federal_taxable_wages"] = full["gross_pay"] - cafeteria - full.get("traditional_401k", Decimal(0))
        checks.append(_check("federal_wages", True,
                             "Federal taxable wages " + ("looked wrong on the reading (not lower than gross minus "
                                                         "401(k))" if ytd["federal_taxable_wages"] else
                                                         "weren't on the stub") +
                             "; worked out as gross minus pre-tax 401(k), health, HSA and FSA. Other pre-tax "
                             "deductions on the stub would lower it further."))
    medicare_floor = full["federal_taxable_wages"] + full.get("traditional_401k", Decimal(0)) - Decimal("1.00")
    if ytd["medicare_wages"] and ytd["medicare_wages"] * scale >= medicare_floor:
        full["medicare_wages"] = (ytd["medicare_wages"] * scale).quantize(CENT)
    else:
        full["medicare_wages"] = full["gross_pay"] - cafeteria
        checks.append(_check("medicare_wages", True,
                             "Medicare wages " + ("looked wrong on the reading (lower than federal wages plus 401(k))"
                                                  if ytd["medicare_wages"] else "weren't on the stub") +
                             "; worked out as gross minus pre-tax health, HSA and FSA."))

    ss_max = (Decimal(str(table_for(pay_date.year).ss_wage_base)) * Decimal("0.062")).quantize(CENT)
    if full.get("social_security_tax", Decimal(0)) > ss_max:
        full["social_security_tax"] = ss_max
        checks.append(_check("ss_cap", True, f"Social Security tax capped at {_m(ss_max)}, the {pay_date.year} "
                                             "maximum for one employer."))

    user = await _household_user(db, hh, getattr(doc.row, "owner_user_id", None), data.get("employee_name"))
    values = {TO_SALARY[k]: str(v) for k, v in full.items()}
    if getattr(doc.row, "reference_year", None) and doc.row.reference_year != pay_date.year:
        checks.append(_check("year", False, f"The document is filed under {doc.row.reference_year} but was paid "
                                            f"{pay_date}; using {pay_date.year}."))
    item = {
        "action_type": "salary.withholding.upsert",
        "label": f"{user.full_name}'s {pay_date.year} salary figures",
        "payload": {"user_id": str(user.id), "year": pay_date.year,
                    "employer_name": data.get("employer_name") or None, "values": values},
    }
    how = ("Full-year figures = year to date on this stub" +
           (f" plus this paycheck × {remaining} more {freq} payday(s) left in {pay_date.year}." if remaining
            else f" (this is the last payday of {pay_date.year}).") +
           " Health insurance (W-2 box 12DD) is left as it is: the W-2 figure includes the employer's share,"
           " which a paystub doesn't show.")
    return {
        "items": [item], "skipped": [], "checks": checks,
        "document_extra": {"date": pay_date.isoformat(), "form": "paystub"},
        "title": f"Paystub {pay_date}: {user.full_name}'s {pay_date.year} salary figures",
        "rationale": f"Read from {doc.row.filename} by the local model. {how}",
        "summary": f"Paystub {pay_date} for {user.full_name} ({freq}, {remaining} payday(s) left)",
    }


# ─── Owner statements ────────────────────────────────────────────────────────

LINE_KINDS = ("rent", "management_fee", "leasing_fee", "repair", "maintenance", "utility", "hoa", "insurance",
              "property_tax", "other_expense", "owner_payout", "security_deposit", "other_income")
INCOME_KINDS = ("rent", "other_income", "security_deposit")
EXPENSE_TO_CATEGORY = {"management_fee": "management_fee", "leasing_fee": "leasing_fee", "repair": "repair",
                       "maintenance": "repair", "utility": "other", "other_expense": "other"}
SKIP_REASON = {
    "owner_payout": "Payout to you (the bank deposit), not income or an expense",
    "security_deposit": "Security deposit held, not rent",
    "other_income": "Other income isn't recorded automatically; add it by hand if needed",
    "hoa": "HOA dues are tracked as property costs; check them there",
    "insurance": "Insurance is tracked as a property cost; check it there",
    "property_tax": "Property tax is tracked as a property cost; check it there",
}

STATEMENT_PROMPT = """You read one property manager's owner statement and return its lines as JSON.
Return only this object:
{
  "manager_name": string, "period_start": "YYYY-MM-DD", "period_end": "YYYY-MM-DD",
  "properties": [
    {
      "address": string,
      "lines": [
        {"date": "YYYY-MM-DD", "kind": one of [""" + ", ".join(f'"{k}"' for k in LINE_KINDS) + """],
         "description": string, "tenant": string|null, "vendor": string|null, "amount": positive number}
      ],
      "total_income": number|null, "total_expenses": number|null, "owner_payout": number|null
    }
  ]
}
Rules:
- One entry per property on the statement; one line per transaction row. Don't include balance
  rows (beginning/ending balance) as lines.
- "rent" is rent collected from a tenant. "owner_payout" is money paid out to the owner.
- Fees the manager charges: "management_fee" (monthly percentage fee) or "leasing_fee" (new lease,
  renewal or placement fee). Repairs and service calls: "repair" or "maintenance".
- Amounts are positive numbers without $ or commas, whatever column they're in.
- Use null when a total isn't shown. Don't guess and don't calculate."""


def _addr_key(addr: str | None) -> tuple[str, set[str]]:
    w = re.findall(r"[a-z0-9]+", (addr or "").lower())
    num = next((x for x in w if x.isdigit()), "")
    stop = {"dr", "drive", "rd", "road", "st", "street", "ave", "avenue", "ct", "court", "way", "ln", "lane",
            "unit", "apt", "il", "s", "n", "e", "w"}
    return num, {x for x in w if not x.isdigit() and x not in stop and len(x) > 2}


def _match_property(addr: str | None, props: list[Property]) -> Property | None:
    num, words = _addr_key(addr)
    best, best_score = None, 0
    for p in props:
        pnum, pwords = _addr_key(p.address)
        score = (2 if num and num == pnum else 0) + len(words & pwords)
        if score > best_score:
            best, best_score = p, score
    return best if best_score >= 2 else None


async def _leases_on(db: AsyncSession, property_id: uuid.UUID) -> list[tuple[Lease, Tenant | None]]:
    rows = (await db.execute(
        select(Lease, Tenant).join(Unit, Unit.id == Lease.unit_id).outerjoin(Tenant, Tenant.id == Lease.tenant_id)
        .where(Unit.property_id == property_id)
    )).all()
    return [(r[0], r[1]) for r in rows]


def _pick_lease(leases: list[tuple[Lease, Tenant | None]], on: date, tenant: str | None) -> Lease | None:
    live = [(lz, t) for lz, t in leases
            if lz.lease_start <= on + timedelta(days=MATCH_DAYS)
            and (lz.lease_end is None or lz.lease_end >= on - timedelta(days=31))]
    if tenant:
        want = _words(tenant)
        named = [lz for lz, t in live if t and want & _words(t.name)]
        if len(named) == 1:
            return named[0]
    return live[0][0] if len(live) == 1 else None


async def _owner_statement(db: AsyncSession, hh: uuid.UUID, doc: "document_qa._Doc", data: dict) -> dict:
    props = (await db.execute(select(Property).where(Property.household_id == hh))).scalars().all()
    upload_prop = next((p for p in props if p.id == getattr(doc.row, "property_id", None)), None)
    sections = data.get("properties") or []
    if not sections:
        raise IntakeError("No property lines found on the statement")

    items, skipped, checks, touched = [], [], [], []
    used_payments: set[uuid.UUID] = set()
    used_expenses: set[uuid.UUID] = set()
    for sec in sections:
        prop = _match_property(sec.get("address"), props)
        if prop is None and len(sections) == 1:
            prop = upload_prop
        if prop is None:
            skipped.append({"line": sec.get("address") or "unknown property",
                            "reason": "Couldn't match this address to a property in the app"})
            continue
        if upload_prop and prop.id != upload_prop.id and len(sections) == 1:
            checks.append(_check("property", False, f"Uploaded under {upload_prop.address} but the statement is "
                                                    f"for {prop.address}; used {prop.address}."))
        touched.append(prop.address)
        lines = sec.get("lines") or []

        # Do the lines add up to the statement's own totals?
        def total(kinds) -> Decimal:
            return sum((_num(x.get("amount")) or Decimal(0)) for x in lines if kinds(x.get("kind")))

        inc = total(lambda k: k in INCOME_KINDS)
        exp = total(lambda k: k not in INCOME_KINDS and k != "owner_payout")
        paid_out = total(lambda k: k == "owner_payout")
        want_inc, want_exp = _num(sec.get("total_income")), _num(sec.get("total_expenses"))
        if want_inc is not None:
            ok = abs(inc - want_inc) <= Decimal("1.00")
            checks.append(_check(f"income_{prop.address}", ok,
                                 f"{prop.address}: income lines {'add up to' if ok else 'do not add up to'} the "
                                 f"statement total ({_m(inc)} vs {_m(want_inc)})"))
        if want_exp is not None:
            # Some statements count payouts to the owner as disbursements, some don't
            ok = min(abs(exp - want_exp), abs(exp + paid_out - want_exp)) <= Decimal("1.00")
            checks.append(_check(f"expenses_{prop.address}", ok,
                                 f"{prop.address}: expense lines {'add up to' if ok else 'do not add up to'} the "
                                 f"statement total ({_m(exp)}" + (f", {_m(exp + paid_out)} with payouts" if paid_out else "")
                                 + f" vs {_m(want_exp)})"))

        leases = await _leases_on(db, prop.id)
        for x in lines:
            kind, amount, when = x.get("kind"), _num(x.get("amount")), _date(x.get("date"))
            desc = (x.get("description") or kind or "line").strip()[:200]
            label = f"{prop.address}: {desc} {_m(amount)} on {when}"
            if kind in SKIP_REASON:
                skipped.append({"line": label, "reason": SKIP_REASON[kind]})
                continue
            if not amount or amount <= 0 or when is None:
                skipped.append({"line": label, "reason": "Couldn't read the amount or date"})
                continue
            lo, hi = when - timedelta(days=MATCH_DAYS), when + timedelta(days=MATCH_DAYS)
            if kind == "rent":
                dup = (await db.execute(select(Payment).where(
                    Payment.lease_id.in_([lz.id for lz, _ in leases] or [uuid.uuid4()]), Payment.amount == amount,
                    Payment.payment_date.between(lo, hi), Payment.id.notin_(used_payments or [uuid.uuid4()])))
                ).scalars().first()
                if dup:
                    used_payments.add(dup.id)   # one recorded payment can only match one statement line
                    skipped.append({"line": label, "reason": f"Already recorded (payment on {dup.payment_date})"})
                    continue
                lease = _pick_lease(leases, when, x.get("tenant"))
                if lease is None:
                    skipped.append({"line": label, "reason": "Couldn't tell which lease this rent belongs to"})
                    continue
                items.append({"action_type": "lease.payment.add", "label": f"Rent {_m(amount)} on {when} — {prop.address}",
                              "payload": {"lease_id": str(lease.id), "payment_date": when.isoformat(),
                                          "amount": str(amount), "method": "other",
                                          "notes": f"From owner statement {doc.row.filename}"}})
            elif kind in EXPENSE_TO_CATEGORY:
                dup = (await db.execute(select(MaintenanceExpense).where(
                    MaintenanceExpense.property_id == prop.id, MaintenanceExpense.amount == amount,
                    MaintenanceExpense.expense_date.between(lo, hi),
                    MaintenanceExpense.id.notin_(used_expenses or [uuid.uuid4()])))).scalars().first()
                if dup:
                    used_expenses.add(dup.id)
                    skipped.append({"line": label, "reason": f"Already recorded ('{dup.description}' on {dup.expense_date})"})
                    continue
                items.append({"action_type": "property.expense.add",
                              "label": f"{desc} {_m(amount)} on {when} — {prop.address}",
                              "payload": {"property_id": str(prop.id), "expense_date": when.isoformat(),
                                          "amount": str(amount), "category": EXPENSE_TO_CATEGORY[kind],
                                          "description": desc, "vendor": (x.get("vendor") or data.get("manager_name") or None),
                                          "notes": f"From owner statement {doc.row.filename}"}})
            else:
                skipped.append({"line": label, "reason": f"Line type '{kind}' isn't handled"})

    period = " to ".join(filter(None, [data.get("period_start"), data.get("period_end")])) or "statement"
    places = ", ".join(dict.fromkeys(touched)) or "no matched property"
    return {
        "items": items, "skipped": skipped, "checks": checks,
        "title": f"Owner statement {period}: {len(items)} change(s) for {places}"[:200],
        "rationale": (f"Read from {doc.row.filename} by the local model. Rent becomes lease payments and manager "
                      f"fees/repairs become property expenses. Lines already in the app (same amount within "
                      f"{MATCH_DAYS} days) and payouts are skipped; see the skipped list."),
        "summary": f"Owner statement {period}: " + _skip_breakdown(len(items), skipped),
    }


def _skip_breakdown(new: int, skipped: list[dict]) -> str:
    """e.g. "2 new · 44 already recorded · 9 payouts · 2 need a look (Rent 1,650.00 on 2026-06-01: …)"."""
    recorded = sum(1 for x in skipped if x["reason"].startswith("Already recorded"))
    payouts = sum(1 for x in skipped if x["reason"].startswith("Payout"))
    other = [x for x in skipped if not x["reason"].startswith(("Already recorded", "Payout"))]
    parts = [f"{new} new"] + ([f"{recorded} already recorded"] if recorded else []) + \
            ([f"{payouts} payouts"] if payouts else [])
    if other:
        first = "; ".join(f"{x['line'].split(': ', 1)[-1]}: {x['reason']}" for x in other[:3])
        parts.append(f"{len(other)} need a look ({first}{'; …' if len(other) > 3 else ''})")
    return " · ".join(parts)


# ─── Running an intake ───────────────────────────────────────────────────────

async def _extract_statement(text: str | None, images: list[str] | None, doc=None) -> dict:
    return await _extract(STATEMENT_PROMPT, text, images)


EXTRACTORS = {"paystub": _extract_paystub, "owner_statement": _extract_statement}
BUILDERS = {"paystub": _paystub, "owner_statement": _owner_statement}
SALARY_TYPES = ("paystub", "w2")
UPDATE_TYPES = ("salary.withholding.upsert", "lease.update", "insurance.policy.update")


async def queue(db: AsyncSession, household_id: uuid.UUID, kind: str, doc_id: uuid.UUID,
                filename: str | None = None, source: str = "Upload") -> DocumentIntake:
    """Create an intake row and raise `document.uploaded`; the event bus starts the intake.
    The caller has checked the document is supported."""
    from app.services import events

    row = DocumentIntake(household_id=household_id, doc_kind=kind, doc_id=doc_id, status="queued")
    db.add(row)
    await db.flush()
    ev = await events.emit(db, household_id, "document.uploaded",
                           {"intake_id": str(row.id), "doc_kind": kind, "doc_id": str(doc_id), "filename": filename},
                           source=source)
    await db.commit()
    await db.refresh(row)
    if ev is None:   # the event couldn't be recorded; start the intake directly
        run_intake_task.delay(str(row.id))
    return row


async def _set(db: AsyncSession, row: DocumentIntake, **fields) -> None:
    for k, v in fields.items():
        setattr(row, k, v)
    row.updated_at = datetime.now(timezone.utc)
    await db.commit()


def _salary_rank(document: dict) -> tuple[bool, str]:
    return (document.get("form") == "w2", document.get("date") or "")


async def _supersede_salary(db: AsyncSession, hh: uuid.UUID, built: dict) -> str | None:
    """Reject pending salary proposals (paystub or W-2) for the same person and year that this one
    outranks. If a pending one outranks this, return a description of it (then don't propose this)."""
    target = built["items"][0]["payload"]
    mine = built["document_extra"]
    pending = (await db.execute(select(AgentProposal).where(
        AgentProposal.household_id == hh, AgentProposal.status == "pending", AgentProposal.source == SOURCE,
        AgentProposal.action_type == "document.intake"))).scalars().all()
    for prop in pending:
        items = (prop.payload or {}).get("items") or []
        theirs = (prop.payload or {}).get("document") or {}
        if not (items and items[0].get("action_type") == "salary.withholding.upsert" and theirs.get("date")
                and items[0]["payload"].get("user_id") == target["user_id"]
                and items[0]["payload"].get("year") == target["year"]):
            continue
        if _salary_rank(theirs) > _salary_rank(mine):
            return "a W-2" if theirs.get("form") == "w2" else f"a newer paystub ({theirs['date']})"
        prop.status, prop.decided_at = "rejected", datetime.now(timezone.utc)
        prop.error = ("Replaced by the W-2" if mine.get("form") == "w2" else f"Replaced by the paystub dated {mine['date']}")
    return None


async def _after_statement(db: AsyncSession, dtype: str, hh: uuid.UUID, filename: str | None) -> None:
    """A newly read owner statement can change the reconciliation and the property checks: raise
    `statement.received` (statements uploaded together are handled once, two minutes later)."""
    if dtype != "owner_statement":
        return
    from app.services import events
    await events.emit(db, hh, "statement.received", {"documents": [filename] if filename else []},
                      source=SOURCE, dedupe_key="statements", delay=120)
    await db.commit()


async def _reset(db: AsyncSession, row: DocumentIntake) -> None:
    """Roll back a failed attempt and reload the intake row (async sessions can't lazy-load)."""
    await db.rollback()
    await db.refresh(row)


async def run(db: AsyncSession, intake_id: uuid.UUID) -> DocumentIntake:
    """Read the document and create the proposal. Raises LocalLLMUnavailable so the task can retry."""
    row = (await db.execute(select(DocumentIntake).where(DocumentIntake.id == intake_id))).scalar_one()
    hh = row.household_id
    if await agents_paused(db, hh):
        await _set(db, row, status="paused", summary=PAUSED_MESSAGE)
        return row
    await _set(db, row, status="running", attempts=row.attempts + 1, error=None)
    try:
        doc = await document_qa._load(db, hh, row.doc_kind, row.doc_id)
        dtype = intake_type(row.doc_kind, getattr(doc.row, "category", None), doc.row)
        if dtype is None:
            await _set(db, row, status="unsupported", summary="This document type isn't handled by intake yet")
            return row
        if not doc.path.exists():
            raise IntakeError("File not found on disk")

        text, images = await _read(doc)
        token = await use_facts(db, hh, dtype)
        try:
            data = await EXTRACTORS[dtype](text, images, doc)
        finally:
            PROMPT_FACTS.reset(token)
        built = await BUILDERS[dtype](db, hh, doc, data)
        await _set(db, row, detected_type=dtype, extracted=data)

        action = built.get("action_type", "document.intake")
        document = {"kind": row.doc_kind, "id": str(row.doc_id), "filename": doc.row.filename,
                    **built.get("document_extra", {})}
        if action == "document.crosscheck":
            if not built["findings"]:
                await _set(db, row, status="no_changes", summary=built["summary"])
                return row
            payload = {"document": document, "findings": built["findings"], "matched": built.get("matched", [])}
        else:
            if not built["items"]:
                await _set(db, row, status="no_changes", summary=built["summary"])
                await _after_statement(db, dtype, hh, doc.row.filename)
                return row
            if dtype in SALARY_TYPES:
                ahead = await _supersede_salary(db, hh, built)
                if ahead:
                    await _set(db, row, status="no_changes",
                               summary=built["summary"] + f" — {ahead} for the same year is already waiting for approval")
                    return row
            payload = {"document": document, "items": built["items"], "skipped": built["skipped"],
                       "checks": built["checks"]}
        parsed = parse_payload(action, payload)
        preview = await ACTION_TYPES[action].preview(db, hh, parsed)

        # Updates whose values already match need no proposal
        if action == "document.intake" and all(
                it["action_type"] in UPDATE_TYPES and not it.get("changes") for it in preview["items"]):
            await _set(db, row, status="no_changes", summary=built["summary"] + " — already up to date in the app")
            return row

        # A re-run replaces the earlier run's still-pending proposal for the same document
        await db.execute(
            update(AgentProposal)
            .where(AgentProposal.id.in_(select(DocumentIntake.proposal_id).where(
                DocumentIntake.doc_kind == row.doc_kind, DocumentIntake.doc_id == row.doc_id,
                DocumentIntake.id != row.id, DocumentIntake.proposal_id.isnot(None))),
                AgentProposal.status == "pending")
            .values(status="rejected", error="Replaced by a newer intake run", decided_at=datetime.now(timezone.utc))
        )
        await ensure_under_cap(db, hh, source=SOURCE)
        proposal = AgentProposal(household_id=hh, agent_key_id=None, source=SOURCE, action_type=action,
                                 title=built["title"], rationale=built["rationale"],
                                 payload=parsed.model_dump(mode="json"), preview=preview)
        db.add(proposal)
        await db.flush()
        await _set(db, row, status="proposed", proposal_id=proposal.id, summary=built["summary"])
        await _after_statement(db, dtype, hh, doc.row.filename)
        return row
    except local_llm.LocalLLMUnavailable:
        await _reset(db, row)
        await _set(db, row, status="waiting_ai", summary="Waiting for the local AI (is the GPU PC on?)")
        raise
    except (IntakeError, ProposalError, ValidationError, LookupError, document_qa.DocumentQAError,
            DailyCapReached) as e:
        await _reset(db, row)
        await _set(db, row, status="failed", error=str(e)[:2000])
        return row
    except Exception as e:  # noqa: BLE001 — record any failure on the document, then re-raise for the log
        await _reset(db, row)
        await _set(db, row, status="failed", error=f"Unexpected error: {e}"[:2000])
        raise


@celery_app.task(bind=True, name="app.services.document_intake.run_intake_task",
                 max_retries=96, default_retry_delay=900)
def run_intake_task(self, intake_id: str) -> None:
    """Worker entry point. Retries every 15 minutes for up to a day while the local model is off."""
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

    async def _go():
        engine = create_async_engine(settings.database_url, pool_pre_ping=True)
        try:
            async with async_sessionmaker(engine, expire_on_commit=False)() as db:
                await run(db, uuid.UUID(intake_id))
        finally:
            await engine.dispose()

    try:
        asyncio.run(_go())
    except local_llm.LocalLLMUnavailable as e:
        log.info("Intake %s waiting for the local model: %s", intake_id, e)
        raise self.retry(exc=e)


# W-2 and 1099 handlers register into SUPPORTED / EXTRACTORS / BUILDERS
from app.services import intake_tax  # noqa: E402,F401
from app.services import intake_leases  # noqa: E402,F401
