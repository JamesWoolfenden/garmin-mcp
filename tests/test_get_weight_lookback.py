"""Ask-tab get_weight must return the most recent weigh-in, not only today's.

_execute_garmin_tool used to call g.get_weigh_ins(today, today), so any day
without a weigh-in reported "No weight data" even though the tool description
promises the most recent measurement.
"""

from datetime import date, timedelta
from unittest.mock import MagicMock, patch

import backend.main as m

TODAY = date(2026, 6, 15)


def _summary(day: date, grams: int) -> dict:
    return {
        "summaryDate": day.isoformat(),
        "latestWeight": {"weight": grams, "bodyFat": 15.0},
    }


class _FakeGarmin:
    """get_weigh_ins(start, end) returns only entries inside the range."""

    def __init__(self, entries):
        self.entries = entries
        self.calls = []

    def get_weigh_ins(self, start, end):
        self.calls.append((start, end))
        return {
            "dailyWeightSummaries": [
                s for s in self.entries if start <= s["summaryDate"] <= end
            ]
        }


def _run(fake):
    with patch.object(m, "user_today", return_value=TODAY):
        return m._execute_garmin_tool("get_weight", {}, "uid123", fake)


def test_get_weight_returns_latest_when_today_has_no_weigh_in():
    fake = _FakeGarmin(
        [
            _summary(TODAY - timedelta(days=9), 71000),
            _summary(TODAY - timedelta(days=3), 70500),
        ]
    )

    result = _run(fake)

    summaries = result["dailyWeightSummaries"]
    assert len(summaries) == 1
    assert summaries[0]["summaryDate"] == (TODAY - timedelta(days=3)).isoformat()
    assert summaries[0]["latestWeight"]["weight"] == 70500


def test_get_weight_no_data_in_window_is_error():
    fake = _FakeGarmin([_summary(TODAY - timedelta(days=200), 70000)])

    assert _run(fake) == {"error": "No weight data"}


def test_get_weight_prefers_todays_weigh_in():
    fake = _FakeGarmin(
        [
            _summary(TODAY - timedelta(days=2), 71000),
            _summary(TODAY, 69900),
        ]
    )

    result = _run(fake)

    summaries = result["dailyWeightSummaries"]
    assert len(summaries) == 1
    assert summaries[0]["summaryDate"] == TODAY.isoformat()
    assert summaries[0]["latestWeight"]["weight"] == 69900


def test_get_weight_handles_none_summaries():
    g = MagicMock()
    g.get_weigh_ins.return_value = {"dailyWeightSummaries": None}
    with patch.object(m, "user_today", return_value=TODAY):
        assert m._execute_garmin_tool("get_weight", {}, "uid123", g) == {
            "error": "No weight data"
        }
