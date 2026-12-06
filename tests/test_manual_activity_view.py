"""The balance view of a manual activity must carry logged_at (the UI formats it)."""

import backend.main as m


def test_manual_activity_view_includes_logged_at():
    row = {"id": "a1", "name": "Walk", "kcal": 120, "logged_at": "2026-12-06T09:30:00+00:00"}
    view = m._manual_activity_view(row)
    assert view["logged_at"] == "2026-12-06T09:30:00+00:00"
    assert view["possible_duplicate"] is False
