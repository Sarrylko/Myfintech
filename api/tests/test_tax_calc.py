"""Tax math that was fixed by hand in Nov 2026: Illinois tax, Additional Medicare, and the
federal withholding credit for it."""

import pytest

from app.services import tax_tables as tt
from app.services.tax_calc import Earner, TaxInputs, compute


def _inputs(wages: float, *, medicare_withheld: float | None = None, property_tax: float = 0.0,
            dependents: int = 0) -> TaxInputs:
    return TaxInputs(
        year=2026, filing_status="mfj", state="IL", dependents_under_17=dependents, property_tax=property_tax,
        earners=[Earner(user_id="a", name="A", wages=wages, medicare_wages=wages, ss_wages=min(wages, 184_500),
                        federal_withheld=0.0,
                        medicare_withheld=wages * 0.0145 if medicare_withheld is None else medicare_withheld)],
    )


def test_illinois_exemptions_per_person():
    r = compute(_inputs(200_000))
    agi = r["agi"]
    expected = tt.STATE_TAX_RATES["IL"] * (agi - 2 * tt.IL_EXEMPTION[2026])
    assert r["tax"]["state"] == pytest.approx(expected, abs=0.01)


def test_illinois_dependents_add_exemptions():
    with_kids = compute(_inputs(200_000, dependents=2))["tax"]["state"]
    without = compute(_inputs(200_000))["tax"]["state"]
    assert without - with_kids == pytest.approx(2 * tt.IL_EXEMPTION[2026] * tt.STATE_TAX_RATES["IL"], abs=0.01)


def test_illinois_property_tax_credit():
    base = compute(_inputs(200_000))["tax"]["state"]
    credited = compute(_inputs(200_000, property_tax=10_000))["tax"]["state"]
    assert base - credited == pytest.approx(10_000 * tt.IL_PROPERTY_TAX_CREDIT_RATE, abs=0.01)


def test_illinois_exemptions_and_credit_lost_above_limit():
    r = compute(_inputs(600_000, property_tax=10_000))
    assert r["agi"] > tt.IL_EXEMPTION_AGI_LIMIT["mfj"]
    assert r["tax"]["state"] == pytest.approx(tt.STATE_TAX_RATES["IL"] * r["agi"], abs=0.01)


def test_additional_medicare_tax_over_threshold():
    r = compute(_inputs(300_000))
    over = 300_000 - tt.ADDL_MEDICARE_THRESHOLD["mfj"]
    assert r["tax"]["additional_medicare"] == pytest.approx(tt.ADDL_MEDICARE_RATE * over, abs=0.01)


def test_additional_medicare_withheld_counts_as_federal_payment():
    # Box 6 includes 0.9% on wages over $200k; that part is credited like income tax withholding
    wages = 300_000
    box6 = wages * 0.0145 + 0.009 * (wages - 200_000)
    r = compute(_inputs(wages, medicare_withheld=box6))
    assert r["payments"]["additional_medicare_withheld"] == pytest.approx(900, abs=0.01)
    assert r["payments"]["federal_withheld"] == pytest.approx(900, abs=0.01)


def test_no_additional_medicare_withheld_under_200k():
    r = compute(_inputs(150_000))
    assert r["payments"]["additional_medicare_withheld"] == pytest.approx(0, abs=0.01)
    assert r["tax"]["additional_medicare"] == pytest.approx(0, abs=0.01)
