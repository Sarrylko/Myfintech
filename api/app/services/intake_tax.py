"""Document intake for tax forms (step 2).

W-2  → the person's salary figures for that year (a W-2 replaces any paystub estimate).
1099 → a cross-check against what the app already computed from transactions. Nothing is
       changed; differences become a finding a person reviews.

The local model reads the form (Hybrid AI). W-2 readings are checked with the payroll-tax
formulas, so a misread form is refused instead of proposed.
"""

import asyncio
import uuid
from datetime import datetime, timezone
from decimal import Decimal

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.account import Account, PlaidItem, Transaction
from app.models.investment import InvestmentTransaction
from app.models.salary_withholdings import SalaryWithholding
from app.services import document_qa
from app.services.dividends import _income as dividend_cash
from app.services.pdf_extractor import extract_pdf_text
from app.services.document_intake import (
    BUILDERS, CENT, EXTRACTORS, SUPPORTED, IntakeError, _check, _extract, _household_user, _m, _num, _words,
)
from app.services.report_types import category_starts_with
from app.services.tax import _is_cash_sweep, build_tax_summary
from app.services.tax_tables import table_for

ZERO = Decimal(0)

# ─── W-2 ─────────────────────────────────────────────────────────────────────

W2_PROMPT = """You read one US Form W-2 and return its boxes as JSON. Return only this object:
{
  "employee_name": string, "employer_name": string, "tax_year": number,
  "box1_wages": number|null, "box2_federal_tax": number|null,
  "box3_ss_wages": number|null, "box4_ss_tax": number|null,
  "box5_medicare_wages": number|null, "box6_medicare_tax": number|null,
  "box12": [{"code": string, "amount": number}],
  "box14": [{"label": string, "amount": number}],
  "states": [{"state": string, "wages": number|null, "tax": number|null}]
}
Rules:
- A W-2 PDF often repeats the same form several times (Copy B, Copy C, Copy 2). Read ONE copy;
  never add copies together.
- box12 codes are letters such as D, AA, W, DD, C, V, E, G. List each code once.
- states: one entry per state line (box 15 state, box 16 state wages, box 17 state tax).
- Positive numbers without $ or commas. null when a box is blank. Don't calculate."""

BOX12 = {"D": "traditional_401k", "AA": "roth_401k", "W": "hsa", "DD": "health_insurance",
         "C": "group_term_life", "V": "esop_income"}
FSA_WORDS = ("125", "fsa", "cafe", "sec125", "section 125", "flex")


def _w2_values(data: dict) -> dict[str, Decimal | None]:
    return {k: _num(data.get(k)) for k in ("box1_wages", "box2_federal_tax", "box3_ss_wages", "box4_ss_tax",
                                           "box5_medicare_wages", "box6_medicare_tax")}


def _w2_problems(data: dict, year: int | None) -> list[str]:
    """Payroll taxes follow fixed formulas; a reading that breaks them is a misread."""
    v = _w2_values(data)
    problems = [f"{k.split('_', 1)[0].replace('box', 'box ')} is missing"
                for k in ("box1_wages", "box2_federal_tax", "box5_medicare_wages") if v[k] is None]
    if v["box3_ss_wages"] is not None and v["box4_ss_tax"] is not None:
        expect = (v["box3_ss_wages"] * Decimal("0.062")).quantize(CENT)
        if abs(expect - v["box4_ss_tax"]) > Decimal("2.00"):
            problems.append(f"box 4 Social Security tax {_m(v['box4_ss_tax'])} isn't 6.2% of box 3 wages "
                            f"{_m(v['box3_ss_wages'])} (expected {_m(expect)})")
        if year:
            base = Decimal(str(table_for(year).ss_wage_base))
            if v["box3_ss_wages"] > base + 1:
                problems.append(f"box 3 {_m(v['box3_ss_wages'])} is above the {year} wage base {_m(base)}")
    if v["box5_medicare_wages"] is not None and v["box6_medicare_tax"] is not None:
        w = v["box5_medicare_wages"]
        expect = (w * Decimal("0.0145") + max(ZERO, w - 200_000) * Decimal("0.009")).quantize(CENT)
        if abs(expect - v["box6_medicare_tax"]) > Decimal("3.00"):
            problems.append(f"box 6 Medicare tax {_m(v['box6_medicare_tax'])} doesn't match box 5 wages "
                            f"{_m(w)} (expected {_m(expect)})")
    return problems


async def _extract_w2(text: str | None, images: list[str] | None, doc=None) -> dict:
    """W-2s are grid forms: plain text reads them best, layout text sometimes scrambles the boxes,
    and the page image is the fallback. Keep the first reading whose payroll taxes check out."""
    candidates: list[tuple[str | None, list[str] | None]] = []
    plain = getattr(doc.row, "extracted_text", None) if doc else None
    if not plain and doc is not None and doc.row.content_type == "application/pdf":
        plain = await asyncio.to_thread(extract_pdf_text, str(doc.path))
    if plain:
        candidates.append((plain[: document_qa.MAX_TEXT_CHARS], None))
    if text and text != plain:
        candidates.append((text, None))
    if doc is not None and doc.row.content_type == "application/pdf":
        candidates.append((None, None))          # page images, rendered only if needed
    elif images:
        candidates.append((None, images))
    best, best_n = None, 99
    for cand_text, cand_images in candidates:
        if cand_text is None and cand_images is None:
            cand_images = (await asyncio.to_thread(document_qa._page_images, doc.path))[0][:2]
        data = await _extract(W2_PROMPT, cand_text, cand_images)
        n = len(_w2_problems(data, data.get("tax_year")))
        if n == 0:
            return data
        if n < best_n:
            best, best_n = data, n
    return best


async def _w2(db: AsyncSession, hh: uuid.UUID, doc: "document_qa._Doc", data: dict) -> dict:
    year = int(data.get("tax_year") or 0) or getattr(doc.row, "reference_year", None)
    if not year:
        raise IntakeError("Couldn't read the tax year")
    problems = _w2_problems(data, year)
    if problems:
        raise IntakeError("The W-2 as read doesn't add up (" + "; ".join(problems) +
                          "). Nothing was proposed; enter the figures by hand or re-run intake.")
    v = _w2_values(data)
    checks: list[dict] = [_check("payroll_taxes", True, "Social Security and Medicare tax match the wages (so the "
                                                        "form was read correctly).")]
    if getattr(doc.row, "reference_year", None) and doc.row.reference_year != year:
        checks.append(_check("year", False, f"Filed under {doc.row.reference_year} but the form is for {year}; "
                                            f"using {year}."))

    values: dict[str, Decimal] = {
        "federal_wages": v["box1_wages"], "federal_income_tax": v["box2_federal_tax"],
        "medicare_wages": v["box5_medicare_wages"], "medicare_tax": v["box6_medicare_tax"],
        "social_security_tax": v["box4_ss_tax"] or ZERO,
        "state_income_tax": sum((_num(s.get("tax")) or ZERO) for s in data.get("states") or []),
    }
    # Box 12: only codes actually read are written; a code the reading missed leaves the app's value alone
    deferrals = ZERO
    seen, other_codes = [], []
    for row in data.get("box12") or []:
        code, amount = str(row.get("code") or "").strip().upper(), _num(row.get("amount"))
        if amount is None:
            continue
        seen.append(code)
        if code in BOX12:
            values[BOX12[code]] = values.get(BOX12[code], ZERO) + amount
        else:
            other_codes.append(f"{code} {_m(amount)}")
        if code in ("D", "E", "F", "G", "H", "S"):
            deferrals += amount
    missing = [c for c in BOX12 if c not in seen]
    checks.append(_check("box12", True, "Box 12 codes read: " + (", ".join(seen) or "none") +
                         (f". Not on the form (left as they are in the app): {', '.join(missing)}" if missing else "") +
                         (f". Not tracked in the app: {', '.join(other_codes)}" if other_codes else "")))
    # Box 1 can't be checked against a tax formula, but box 5 − box 1 should be the 401(k)-type deferrals
    gap = v["box5_medicare_wages"] - v["box1_wages"]
    ok = abs(gap - deferrals) <= max(Decimal("100"), v["box5_medicare_wages"] * Decimal("0.01"))
    checks.append(_check("box1", ok, f"Box 5 minus box 1 ({_m(gap)}) {'matches' if ok else 'does not match'} the "
                                     f"401(k)-type deferrals in box 12 ({_m(deferrals)})" +
                                     ("" if ok else "; check box 1 before approving")))
    fsa = sum((_num(r.get("amount")) or ZERO) for r in data.get("box14") or []
              if any(w in str(r.get("label") or "").lower() for w in FSA_WORDS))
    if fsa:
        values["fsa_section125"] = fsa

    user = await _household_user(db, hh, getattr(doc.row, "owner_user_id", None), data.get("employee_name"))
    existing = (await db.execute(select(SalaryWithholding).where(
        SalaryWithholding.household_id == hh, SalaryWithholding.user_id == user.id,
        SalaryWithholding.year == year))).scalar_one_or_none()
    employer = data.get("employer_name") or None
    if existing is None or not existing.gross_wages:
        # A W-2 has no gross-pay box; Medicare wages plus section 125 deductions is the closest
        values["gross_wages"] = v["box5_medicare_wages"] + values.get("fsa_section125", ZERO)
        checks.append(_check("gross", True, "Gross pay isn't on a W-2; set to Medicare wages plus section 125 "
                                            "deductions. The tax projection uses the W-2 boxes, not gross."))
    if existing is not None and existing.employer_name and employer and \
            not (_words(existing.employer_name) & _words(employer)):
        checks.append(_check("employer", False, f"The app has {year} figures from {existing.employer_name}; this "
                                                f"W-2 is from {employer}. If {user.full_name} had both jobs, the "
                                                f"two W-2s need adding together by hand."))

    item = {
        "action_type": "salary.withholding.upsert",
        "label": f"{user.full_name}'s {year} W-2 figures",
        "payload": {"user_id": str(user.id), "year": year, "employer_name": employer,
                    "values": {k: str(x) for k, x in values.items()}},
    }
    return {
        "items": [item], "skipped": [], "checks": checks,
        "document_extra": {"date": f"{year}-12-31", "form": "w2"},
        "title": f"W-2 {year}: {user.full_name}'s salary figures ({employer or 'employer'})"[:200],
        "rationale": (f"Read from {doc.row.filename} by the local model. These are the final {year} figures and "
                      f"replace any paystub estimate for the year."),
        "summary": f"W-2 {year} for {user.full_name}" + (f" from {employer}" if employer else ""),
    }


# ─── 1099 cross-check ────────────────────────────────────────────────────────

FORM_1099_PROMPT = """You read one US Form 1099 (it may be a consolidated brokerage 1099 with several
sections) and return its summary totals as JSON. Return only this object:
{
  "payer_name": string, "recipient_name": string, "tax_year": number, "account_last4": string|null,
  "int": {"interest": number|null, "us_treasury_interest": number|null, "federal_withheld": number|null,
          "tax_exempt_interest": number|null} | null,
  "div": {"ordinary_dividends": number|null, "qualified_dividends": number|null,
          "capital_gain_distributions": number|null, "federal_withheld": number|null,
          "foreign_tax_paid": number|null, "exempt_interest_dividends": number|null} | null,
  "b": {"proceeds": number|null, "cost_basis": number|null, "wash_sale_disallowed": number|null,
        "short_term_gain": number|null, "long_term_gain": number|null, "net_gain": number|null} | null,
  "r": {"gross_distribution": number|null, "taxable_amount": number|null, "federal_withheld": number|null,
        "state_withheld": number|null, "distribution_code": string|null, "ira_sep_simple": boolean|null} | null
}
Rules:
- Fill each section that appears on the form (1099-INT → "int", 1099-DIV → "div", 1099-B → "b",
  1099-R → "r"); use null for sections that aren't there.
- Use the form's summary totals, not individual transactions. Gains and losses: negative for a loss.
- Other amounts positive, without $ or commas. null when blank. Don't calculate."""

GENERIC = {"bank", "na", "n", "a", "inc", "llc", "corp", "corporation", "company", "co", "financial", "services",
           "investments", "investment", "securities", "brokerage", "group", "the", "of", "and", "trust", "fsb",
           "national", "association", "federal", "credit", "union", "llp", "holdings"}

# 1099s are often issued under the parent or clearing firm's name, not the brand on the account
PAYER_ALIASES = {
    "morgan stanley": {"etrade", "trade"},            # E*Trade is part of Morgan Stanley
    "national financial services": {"fidelity"},       # Fidelity's clearing firm
    "fidelity": {"fidelity"},
    "pershing": {"pershing"},
    "apex clearing": {"robinhood", "webull", "sofi"},
    "discover": {"discover"},
}


def _payer_words(payer: str | None) -> set[str]:
    words = _words(payer) - GENERIC
    low = (payer or "").lower()
    for name, aliases in PAYER_ALIASES.items():
        if name in low:
            words |= aliases
    return words


async def _payer_accounts(db: AsyncSession, hh: uuid.UUID, payer: str | None, last4: str | None) -> list[Account]:
    rows = (await db.execute(select(Account, PlaidItem.institution_name).outerjoin(
        PlaidItem, PlaidItem.id == Account.plaid_item_id).where(Account.household_id == hh))).all()
    want = _payer_words(payer)
    out = []
    for acct, inst in rows:
        names = _words(" ".join(filter(None, [acct.institution_name, inst, acct.name, acct.official_name]))) - GENERIC
        if (last4 and acct.mask and str(last4)[-4:] == acct.mask) or (want and want & names):
            out.append(acct)
    if last4:
        exact = [a for a in out if a.mask and a.mask == str(last4)[-4:]]
        if exact:
            return exact
    return out


def _span(year: int) -> tuple[datetime, datetime]:
    return datetime(year, 1, 1, tzinfo=timezone.utc), datetime(year + 1, 1, 1, tzinfo=timezone.utc)


async def _app_income(db: AsyncSession, hh: uuid.UUID, accounts: list[Account], year: int) -> dict[str, Decimal]:
    """Interest and dividends the app has for these accounts in the year, counted like the tax projection."""
    ids = [a.id for a in accounts] or [uuid.uuid4()]
    start, end = _span(year)
    interest = dividends = ZERO
    for t in (await db.execute(select(InvestmentTransaction).where(
            InvestmentTransaction.household_id == hh, InvestmentTransaction.account_id.in_(ids),
            InvestmentTransaction.type.in_(("dividend", "interest")),
            InvestmentTransaction.date >= start, InvestmentTransaction.date < end))).scalars().all():
        cash = dividend_cash(t)
        if t.type == "interest" or _is_cash_sweep((t.ticker_symbol or "").upper(), t.name):
            interest += cash
        else:
            dividends += cash
    bank = (await db.execute(select(func.coalesce(func.sum(Transaction.amount), 0)).where(
        Transaction.household_id == hh, Transaction.account_id.in_(ids), Transaction.amount < 0,
        Transaction.is_ignored == False, Transaction.pending == False,  # noqa: E712
        Transaction.date >= start, Transaction.date < end,
        category_starts_with(("income > interest",))))).scalar() or 0
    return {"interest": interest - Decimal(str(bank)), "dividends": dividends}


def _diff(label: str, doc_v: Decimal | None, app_v: Decimal, findings: list, matched: list, note: str) -> None:
    if doc_v is None:
        return
    if abs(doc_v - app_v) <= max(Decimal("1.00"), abs(doc_v) * Decimal("0.005")):
        matched.append(f"{label} {_m(doc_v)}")
        return
    findings.append({"label": label, "document_value": _m(doc_v), "app_value": _m(app_v),
                     "difference": _m(doc_v - app_v), "note": note})


async def _1099(db: AsyncSession, hh: uuid.UUID, doc: "document_qa._Doc", data: dict) -> dict:
    year = int(data.get("tax_year") or 0) or getattr(doc.row, "reference_year", None)
    if not year:
        raise IntakeError("Couldn't read the tax year")
    payer = (data.get("payer_name") or "").strip() or "the payer"
    def has_numbers(section) -> bool:
        return isinstance(section, dict) and any(_num(v) for v in section.values() if not isinstance(v, bool))

    sec = {k: (data.get(k) if has_numbers(data.get(k)) else None) for k in ("int", "div", "b", "r")}
    if not any(sec.values()):
        raise IntakeError("Couldn't find 1099-INT, -DIV, -B or -R figures on this form")
    accounts = await _payer_accounts(db, hh, payer, data.get("account_last4"))
    findings: list[dict] = []
    matched: list[str] = []
    forms = [f"1099-{k.upper()}" for k, v in sec.items() if v]
    filed = getattr(doc.row, "reference_year", None)
    if filed and filed != year:
        findings.append({"label": f"Filed under {filed}, but the form is for {year}", "document_value": str(year),
                         "app_value": str(filed), "difference": None,
                         "note": f"Compared with the app's {year} figures. If this is last year's form, the {filed} "
                                 f"form from {payer} may still be missing; otherwise change the document's year."})

    if not accounts and (sec["int"] or sec["div"] or sec["b"]):
        reported = [(label, _num((sec[k] or {}).get(f))) for k, f, label in (
            ("int", "interest", "interest"), ("div", "ordinary_dividends", "dividends"),
            ("b", "net_gain", "net gain/loss"))]
        reported = [(label, v) for label, v in reported if v]
        total = sum((v for _, v in reported), ZERO)
        findings.append({"label": f"No account in the app matches {payer}", "document_value": _m(total),
                         "app_value": "0.00", "difference": _m(total),
                         "note": "The form reports " + ", ".join(f"{label} {_m(v)}" for label, v in reported) +
                                 ", none of which is in the tax projection. Link or add the account, or check that "
                                 "its institution name matches the form."})
    elif accounts:
        app = await _app_income(db, hh, accounts, year)
        names = ", ".join(a.name for a in accounts[:3])
        if sec["int"]:
            _diff("Interest (1099-INT box 1)", _num(sec["int"].get("interest")), app["interest"], findings, matched,
                  f"App interest for {names} in {year}: brokerage interest plus bank transactions categorized "
                  "'Income > Interest'. A missing or miscategorized transaction explains a gap.")
        if sec["div"]:
            ordinary = _num(sec["div"].get("ordinary_dividends"))
            _diff("Dividends (1099-DIV box 1a)", ordinary, app["dividends"], findings, matched,
                  f"App dividends for {names} in {year}. Missing dividend transactions (or a broker that "
                  "reports reinvestments differently) explain a gap.")
            qualified = _num(sec["div"].get("qualified_dividends"))
            if ordinary and qualified is not None and ordinary - qualified > Decimal("1.00"):
                findings.append({"label": "Non-qualified dividends", "document_value": _m(ordinary - qualified),
                                 "app_value": "0.00", "difference": _m(ordinary - qualified),
                                 "note": f"The tax projection treats all dividends as qualified; {_m(ordinary - qualified)}"
                                         f" of {_m(ordinary)} is taxed at ordinary rates."})
        if sec["b"]:
            inv_ids = [a.id for a in accounts if a.type == "investment"]
            if inv_ids:
                summ = await build_tax_summary(db, hh, inv_ids, year)
                _diff("Sale proceeds (1099-B)", _num(sec["b"].get("proceeds")), Decimal(summ["realized"]["proceeds"]),
                      findings, matched, "Proceeds of sales the app recorded for these accounts.")
                _diff("Net gain or loss (1099-B)", _num(sec["b"].get("net_gain")), Decimal(summ["realized"]["net"]),
                      findings, matched, "Differences usually come from cost basis the app is missing or estimating, "
                                         "or wash sales.")
            else:
                findings.append({"label": "1099-B with no investment account matched", "document_value":
                                 _m(_num(sec["b"].get("net_gain"))), "app_value": None, "difference": None,
                                 "note": "The tax projection has no sales for this payer."})

    # Items the tax projection doesn't model at all
    for key, label in (("int", "1099-INT"), ("div", "1099-DIV"), ("b", "1099-B")):
        withheld = _num((sec[key] or {}).get("federal_withheld")) if sec[key] else None
        if withheld and withheld >= 1:
            findings.append({"label": f"Federal tax withheld ({label})", "document_value": _m(withheld),
                             "app_value": "0.00", "difference": _m(withheld),
                             "note": "The projection counts withholding from W-2s only; this lowers the tax still owed."})
    foreign = _num((sec["div"] or {}).get("foreign_tax_paid")) if sec["div"] else None
    if foreign and foreign >= 1:
        findings.append({"label": "Foreign tax paid", "document_value": _m(foreign), "app_value": "0.00",
                         "difference": _m(foreign), "note": "A credit the tax projection doesn't include."})
    if sec["r"]:
        r = sec["r"]
        code = str(r.get("distribution_code") or "").upper()
        taxable = _num(r.get("taxable_amount"))
        gross = _num(r.get("gross_distribution"))
        if "G" in code or (taxable is not None and taxable == 0):
            matched.append(f"Retirement distribution {_m(gross)} (code {code or '?'}): not taxable")
        else:
            findings.append({"label": f"Retirement distribution (1099-R, code {code or '?'})",
                             "document_value": _m(taxable if taxable is not None else gross), "app_value": "0.00",
                             "difference": _m(taxable if taxable is not None else gross),
                             "note": "The tax projection doesn't include retirement distributions. Add the taxable "
                                     "amount to Other ordinary income on Taxes → Inputs." +
                                     (" Taxable amount wasn't shown; the gross is used." if taxable is None else "")})
        withheld = _num(r.get("federal_withheld"))
        if withheld and withheld >= 1:
            findings.append({"label": "Federal tax withheld (1099-R)", "document_value": _m(withheld),
                             "app_value": "0.00", "difference": _m(withheld),
                             "note": "Not in the projection, which counts W-2 withholding only; add it to estimated "
                                     "payments on Taxes → Inputs so the refund estimate is right."})

    what = " / ".join(forms)
    summary = (f"{what} {year} from {payer}: " +
               (f"{len(findings)} difference(s) to review" if findings else "matches the app") +
               (f" ({'; '.join(matched[:3])})" if matched and not findings else ""))
    return {
        "action_type": "document.crosscheck", "findings": findings, "matched": matched,
        "title": f"{what} {year} from {payer}: {len(findings)} difference(s) with the app"[:200],
        "rationale": f"Read from {doc.row.filename} by the local model and compared with the app's own figures. "
                     "Nothing changes when you mark it reviewed.",
        "summary": summary,
    }


# ─── Registration ────────────────────────────────────────────────────────────

SUPPORTED[("financial", "w2")] = "w2"
for _cat in ("1099_int", "1099_div", "1099_b", "1099_r"):
    SUPPORTED[("financial", _cat)] = "1099"
EXTRACTORS["w2"] = _extract_w2
EXTRACTORS["1099"] = lambda text, images, doc=None: _extract(FORM_1099_PROMPT, text, images)
BUILDERS["w2"] = _w2
BUILDERS["1099"] = _1099
