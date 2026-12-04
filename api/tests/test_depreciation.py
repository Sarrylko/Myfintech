"""Depreciation schedules used by Schedule E."""

from datetime import date

import pytest

from app.services.schedule_e import depreciation_for_year, five_year_macrs_for_year


def test_appliance_five_year_macrs_schedule():
    # $576.07 washer placed in service Nov 30, 2026
    basis, placed = 576.07, date(2026, 11, 30)
    by_year = {y: five_year_macrs_for_year(basis, placed, y) for y in range(2025, 2033)}
    assert by_year[2025] == 0.0
    assert by_year[2026] == pytest.approx(115.21, abs=0.01)
    assert by_year[2027] == pytest.approx(184.34, abs=0.01)
    assert by_year[2031] == pytest.approx(33.18, abs=0.01)
    assert by_year[2032] == 0.0
    assert sum(by_year.values()) == pytest.approx(basis, abs=0.01)


def test_building_still_27_5_years_mid_month():
    # First year of a $275k building placed in service in January: 11.5 months
    assert depreciation_for_year(275_000, date(2026, 1, 15), 2026, 27.5) == pytest.approx(10_000 * 11.5 / 12)
