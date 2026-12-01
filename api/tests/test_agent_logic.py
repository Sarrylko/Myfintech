"""The agents' own checks and matching rules, the ones that caught real misreadings in Nov 2026."""

from datetime import date
from decimal import Decimal
from types import SimpleNamespace

from app.services import categorizer, document_intake as di, intake_tax, reconciliation as rc


def _stub(cur: dict, ytd: dict, pay_date="2026-10-21") -> dict:
    lines = {k: {"current": cur.get(k), "ytd": ytd.get(k)} for k in di.PAYSTUB_LINES}
    return {"pay_date": pay_date, "lines": lines}


# Made-up figures. Both columns leave the same ~2% of gross for deductions the stub doesn't itemize.
GOOD_CUR = {"gross_pay": 5000.00, "federal_income_tax": 800.00, "state_income_tax": 247.50,
            "social_security_tax": 310.00, "medicare_tax": 72.50, "traditional_401k": 300.00, "roth_401k": 0,
            "hsa": 100.00, "health_insurance": 50.00, "fsa": 0, "net_pay": 3020.00}
GOOD_YTD = {"gross_pay": 100000.00, "federal_income_tax": 16000.00, "state_income_tax": 4950.00,
            "social_security_tax": 6200.00, "medicare_tax": 1450.00, "traditional_401k": 6000.00,
            "roth_401k": 0, "hsa": 2000.00, "health_insurance": 1000.00, "fsa": 0, "net_pay": 60400.00}


# ─── Paystubs ────────────────────────────────────────────────────────────────

def test_consistent_paystub_passes():
    assert di._stub_problems(_stub(GOOD_CUR, GOOD_YTD)) == []


def test_ytd_read_as_current_is_refused():
    # A misreading that puts year-to-date gross in the this-period column
    bad = {**GOOD_CUR, "gross_pay": 100000.00}
    assert di._stub_problems(_stub(bad, GOOD_YTD))


def test_subtotals_counted_twice_are_refused():
    # Reading "total pre-tax deductions" as another deduction makes deductions exceed gross - net
    ytd = {**GOOD_YTD, "traditional_401k": 6000.00 + 9000.00}
    problems = di._stub_problems(_stub(GOOD_CUR, ytd))
    assert any("counted twice" in p for p in problems)


def test_remaining_paydays():
    assert di._remaining_paydays(date(2026, 10, 21), "semimonthly") == 4
    assert di._remaining_paydays(date(2026, 10, 6), "semimonthly") == 5
    assert di._remaining_paydays(date(2026, 12, 18), "biweekly") == 0
    assert di._remaining_paydays(date(2026, 11, 6), "biweekly") == 3
    assert di._remaining_paydays(date(2026, 6, 30), "monthly") == 6


def test_number_parsing():
    assert di._num("$1,234.50") == Decimal("1234.50")
    assert di._num("(250.00)") == Decimal("-250.00")
    assert di._num("") is None and di._num("n/a") is None


# ─── W-2 ─────────────────────────────────────────────────────────────────────

def test_w2_payroll_tax_check():
    ok = {"box1_wages": 90000.00, "box2_federal_tax": 9000, "box3_ss_wages": 100000.00,
          "box4_ss_tax": 6200.00, "box5_medicare_wages": 100000.00, "box6_medicare_tax": 1450.00}
    assert intake_tax._w2_problems(ok, 2025) == []
    misread = {**ok, "box4_ss_tax": 21000.00, "box3_ss_wages": 190000.00}
    problems = intake_tax._w2_problems(misread, 2025)
    assert any("box 4" in p for p in problems) and any("wage base" in p for p in problems)


# ─── Owner statements and reconciliation ─────────────────────────────────────

def test_property_address_matching():
    props = [SimpleNamespace(address="100 Maple Grove Dr", id=1), SimpleNamespace(address="25 S Oak Rd", id=2)]
    assert di._match_property("100 Maple Grove Drive Unit 3 Springfield, IL", props).id == 1
    assert di._match_property("25 S. Oak Road- 25 S. Oak Road, Springfield, IL 62701", props).id == 2
    assert di._match_property("17 Elsewhere Ln", props) is None


def _payout(amount, day):
    return rc.Payout(on=date(2026, 7, day), amount=Decimal(amount), property_id=None, address="x", source="s")


def _deposit(amount, day):
    d = SimpleNamespace(on=date(2026, 7, day), amount=Decimal(amount))
    return d


def test_one_deposit_can_combine_payouts():
    payouts = [_payout("2735.00", 14), _payout("250.00", 14), _payout("999.00", 1)]
    hit = rc._best_subset(_deposit("2985.00", 15), payouts)
    assert sorted(p.amount for p in hit) == [Decimal("250.00"), Decimal("2735.00")]


def test_no_match_when_amounts_differ():
    assert rc._best_subset(_deposit("3910.00", 15), [_payout("3496.00", 14)]) is None


def test_deposit_name_key_drops_ids():
    a = rc._name_key("ORIG CO NAME:Acme Property Mg ORIG ID:5550001 DESC DATE:260913")
    b = rc._name_key("ORIG CO NAME:Acme Property Mg ORIG ID:5550001 DESC DATE:261113")
    assert a == b and "acme" in a


def test_expected_rent_prorates_partial_months():
    total, months = rc._expected_rent(Decimal("1750"), date(2026, 7, 15), date(2026, 9, 30))
    # July 15–31 is 17/31 of a month, then August and September in full
    assert total == (Decimal("1750") * 17 / 31 + 2 * Decimal("1750")).quantize(Decimal("0.01"))
    assert len(months) == 3


# ─── Categorizer ─────────────────────────────────────────────────────────────

def test_rule_must_name_the_payee():
    names = ["ORIG CO NAME:Acme Billing ORIG ID:5550002 DESC DATE:260301 WEBPAYMENTSEC:CCD"]
    rule = categorizer._rule_text("WEBPAYMENTSEC:CCD", names, "acme billing desc date")
    assert rule and "acme billing" in rule.lower()


def test_rule_rejects_reference_numbers_and_generic_words():
    assert categorizer._rule_text("ONLINE PAYMENT", ["ONLINE PAYMENT 123"], "online payment") is None
    assert categorizer._rule_text("ID:5550003", ["ACME ID:5550003"], "acme") != "ID:5550003"


def test_money_direction_guard():
    money_in = [(SimpleNamespace(amount=Decimal("-0.44")), None)]
    money_out = [(SimpleNamespace(amount=Decimal("12.00")), None)]
    assert categorizer._direction_ok("Income > Interest Income", money_in)
    assert not categorizer._direction_ok("Savings & Investments > Emergency Fund", money_in)
    assert not categorizer._direction_ok("Income > Salary", money_out)
    assert categorizer._direction_ok("Food & Dining > Restaurants", money_out)


def test_label_fix_maps_bare_subcategory():
    labels = ["Housing > Property Tax", "Income > Interest Income"]
    assert categorizer._fix_label("Property Tax", labels) == "Housing > Property Tax"
    assert categorizer._fix_label("housing > property tax", labels) == "Housing > Property Tax"
    assert categorizer._fix_label("Something Else", labels) is None


# ─── Golden set ──────────────────────────────────────────────────────────────

def test_golden_key_figures_ignore_formatting():
    from app.services.golden import key_figures
    a = key_figures("owner_statement", {"properties": [{"lines": [
        {"kind": "owner_payout", "date": "2026-07-14", "amount": "2735"},
        {"kind": "rent", "date": "2026-07-01", "amount": 1750}]}]})
    b = key_figures("owner_statement", {"properties": [{"lines": [
        {"kind": "rent", "date": "2026-07-01", "amount": "$1,750.00"},
        {"kind": "owner_payout", "date": "2026-07-14", "amount": 2735.0}]}]})
    assert a == b == {"payouts": ["2026-07-14=2735.00"], "rent_lines": 1, "rent_total": "1750.00"}


def test_1099_payer_aliases():
    # The E*Trade 1099 is issued by Morgan Stanley; Fidelity's by National Financial Services
    assert "etrade" in intake_tax._payer_words("Morgan Stanley Capital Management, LLC")
    assert "fidelity" in intake_tax._payer_words("NATIONAL FINANCIAL SERVICES LLC")
    assert intake_tax._payer_words("AMERICAN EXPRESS NATIONAL BANK") == {"american", "express"}
