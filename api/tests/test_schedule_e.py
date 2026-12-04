"""Schedule E: capex depreciation classes and management fees (actual vs. estimated)."""

from datetime import date

import pytest

from app.services import tax_tables as tt
from app.services.schedule_e import capex_depreciation_for_year, depreciation_for_year

IN_SERVICE = date(2024, 11, 1)


@pytest.mark.parametrize("recovery_class", sorted(tt.MACRS_HALF_YEAR))
def test_macrs_tables_recover_full_basis(recovery_class):
    assert sum(tt.MACRS_HALF_YEAR[recovery_class]) == pytest.approx(1.0, abs=1e-4)


def test_appliance_is_five_year_property():
    years = [capex_depreciation_for_year(710.61, "appliance", IN_SERVICE, y, 27.5) for y in range(2023, 2031)]
    assert years[0] == 0.0                                  # before it was placed in service
    assert years[1] == pytest.approx(142.12, abs=0.01)      # 2024: 20%
    assert years[2] == pytest.approx(227.40, abs=0.01)      # 2025: 32%
    assert years[-1] == 0.0                                 # fully recovered after 2029
    assert sum(years) == pytest.approx(710.61, abs=0.05)


def test_landscaping_is_fifteen_year_property():
    assert capex_depreciation_for_year(10_000, "Landscaping", IN_SERVICE, 2024, 27.5) == pytest.approx(500.0)


@pytest.mark.parametrize("category", ["roofing", "hvac", "other", None])
def test_building_components_follow_building_life(category):
    expected = depreciation_for_year(10_000, IN_SERVICE, 2025, 27.5)
    assert capex_depreciation_for_year(10_000, category, IN_SERVICE, 2025, 27.5) == pytest.approx(expected)


# ─── Management fees: actual from statements vs. percentage estimate ─────────

async def _managed_rental(make, db, rent_charged: float):
    from app.models.rental import RentCharge
    hh = await make.household()
    prop = await make.property(hh, managed=True)
    lease = await make.lease(await make.unit(prop), await make.tenant(hh), date(2026, 4, 20))
    db.add(RentCharge(lease_id=lease.id, charge_date=date(2026, 5, 1), amount=rent_charged, charge_type="rent"))
    await db.flush()
    return hh, prop


async def _expense(db, prop, amount, category, on=date(2026, 11, 12)):
    from app.models.property_details import MaintenanceExpense
    db.add(MaintenanceExpense(property_id=prop.id, expense_date=on, amount=amount, category=category,
                              description=category))
    await db.flush()


async def test_actual_management_fees_replace_the_estimate(db, make):
    from app.services.schedule_e import build_schedule_e
    hh, prop = await _managed_rental(make, db, 5_000)
    await _expense(db, prop, 844, "management_fee")
    await _expense(db, prop, 100, "repair")
    row = next(r for r in await build_schedule_e(db, hh.id, 2026) if r["property_id"] == str(prop.id))
    assert row["mgmt_fees"] == pytest.approx(844)        # not 8% of 5,000 on top
    assert row["mgmt_fees_source"] == "actual"
    assert row["repairs"] == pytest.approx(100)          # fee isn't also counted as a repair


async def test_estimate_when_no_statement_fees(db, make):
    from app.services.schedule_e import build_schedule_e
    hh, prop = await _managed_rental(make, db, 5_000)
    row = next(r for r in await build_schedule_e(db, hh.id, 2026) if r["property_id"] == str(prop.id))
    assert row["mgmt_fees"] == pytest.approx(400)
    assert row["mgmt_fees_source"] == "estimated"
