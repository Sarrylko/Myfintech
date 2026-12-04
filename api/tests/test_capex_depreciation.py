"""Capex depreciation: appliances and landscaping follow MACRS classes, building work the building's life."""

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
