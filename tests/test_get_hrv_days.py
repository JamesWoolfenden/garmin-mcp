"""Ask-tab get_hrv must honour its `days` argument.

The tool schema offers `days` (default 7) but _execute_garmin_tool used to call
g.get_hrv_data(today) once and never read tool_input.
"""

from datetime import date, timedelta
from unittest.mock import patch

import pytest

import backend.main as m

TODAY = date(2026, 6, 15)


def _payload(day: str, avg: int) -> dict:
    return {
        "hrvSummary": {
            "lastNightAvg": avg,
            "lastNight5MinHigh": avg + 20,
            "weeklyAvg": avg - 1,
            "status": "BALANCED",
            "baseline": {"balancedLow": 40, "balancedUpper": 60},
        },
        "hrvReadings": [],
        "calendarDate": day,
    }


class _FakeGarmin:
    def __init__(self, missing=(), failing=()):
        self.calls = []
        self.missing = set(missing)
        self.failing = set(failing)

    def get_hrv_data(self, d):
        self.calls.append(d)
        if d in self.failing:
            raise RuntimeError("garmin boom")
        if d in self.missing:
            return None
        return _payload(d, 50 + (date.fromisoformat(d) - date(2026, 1, 1)).days % 7)


def _run(tool_input, fake):
    with patch.object(m, "user_today", return_value=TODAY):
        return m._execute_garmin_tool("get_hrv", tool_input, "uid123", fake)


def _dates(n):
    return [(TODAY - timedelta(days=i)).isoformat() for i in range(n - 1, -1, -1)]


def test_days_7_returns_seven_dated_entries_oldest_first():
    fake = _FakeGarmin()

    result = _run({"days": 7}, fake)

    assert [r["date"] for r in result] == _dates(7)
    assert sorted(fake.calls) == _dates(7)
    assert all(r["last_night_avg"] is not None for r in result)
    assert result[-1]["status"] == "BALANCED"


def test_default_is_seven_days():
    assert [r["date"] for r in _run({}, _FakeGarmin())] == _dates(7)


def test_days_1_returns_only_today():
    result = _run({"days": 1}, _FakeGarmin())

    assert [r["date"] for r in result] == [TODAY.isoformat()]


@pytest.mark.parametrize("days", [10**6, 31, 365])
def test_huge_days_is_capped(days):
    fake = _FakeGarmin()

    result = _run({"days": days}, fake)

    assert len(fake.calls) == 30
    assert len(result) == 30


@pytest.mark.parametrize("days", [0, -5, "abc", None, 2.5, True])
def test_invalid_days_falls_back_safely(days):
    fake = _FakeGarmin()

    result = _run({"days": days}, fake)

    assert 1 <= len(fake.calls) <= 30
    assert isinstance(result, list) and result


def test_string_number_is_accepted():
    assert len(_run({"days": "3"}, _FakeGarmin())) == 3


def test_failing_and_empty_days_are_skipped():
    dates = _dates(5)
    fake = _FakeGarmin(missing=[dates[1]], failing=[dates[3]])

    result = _run({"days": 5}, fake)

    assert [r["date"] for r in result] == [dates[0], dates[2], dates[4]]


def test_all_empty_returns_error():
    fake = _FakeGarmin(missing=_dates(7))

    assert _run({"days": 7}, fake) == {"error": "No HRV data"}


def test_all_failing_returns_error():
    fake = _FakeGarmin(failing=_dates(3))

    assert _run({"days": 3}, fake) == {"error": "No HRV data"}
