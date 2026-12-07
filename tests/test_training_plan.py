"""Periodised plan generator (pure) and plan versus actual. Fixed dates, no network."""

import json
from datetime import date, timedelta

import pytest

import garmin_core as gc

TODAY = date(2026, 12, 7)  # a Monday
TOUR = {"name": "London to Barcelona", "date": "2027-05-02", "priority": "A"}
BASE5 = {
    "source": "actual",
    "weeks_used": 4,
    "active_weeks": 4,
    "hours_per_week": 5.0,
    "load_per_week": 225,
    "load_per_hour": 45.0,
    "notes": [],
}


def plan(events=None, baseline=BASE5, today=TODAY, adjust=None):
    return gc.build_training_plan(
        today, [TOUR] if events is None else events, baseline, adjust
    )


def by_k(p):
    return {w["weeks_to_event"]: w for w in p["weeks"]}


# -- blocks -------------------------------------------------------------------


def test_blocks_are_laid_out_backwards_from_the_event_week():
    p = plan()
    assert p["status"] == "ok" and len(p["weeks"]) == 21
    assert p["weeks"][0]["week_start"] == "2026-12-07"
    assert p["weeks"][-1]["week_start"] == "2027-04-26"  # Monday of the 2 May week
    phases = [w["phase"] for w in p["weeks"]]
    assert phases == ["base"] * 5 + ["build"] * 10 + ["peak"] * 4 + ["taper"] * 2
    assert p["summary"]["phase_weeks"] == {"base": 5, "build": 10, "peak": 4, "taper": 2}
    assert [w["weeks_to_event"] for w in p["weeks"]] == list(range(20, -1, -1))


def test_phase_function_boundaries_use_the_named_constants():
    t, pk, b = gc.PLAN_TAPER_WEEKS, gc.PLAN_PEAK_WEEKS, gc.PLAN_BUILD_WEEKS
    assert gc.plan_phase(0) == "taper" and gc.plan_phase(t - 1) == "taper"
    assert gc.plan_phase(t) == "peak" and gc.plan_phase(t + pk - 1) == "peak"
    assert gc.plan_phase(t + pk) == "build"
    assert gc.plan_phase(t + pk + b - 1) == "build"
    assert gc.plan_phase(t + pk + b) == "base"


def test_recovery_week_every_fourth_week_about_30_percent_lower():
    p = plan()
    rec = [w for w in p["weeks"] if w["recovery"]]
    assert [w["weeks_to_event"] for w in rec] == [19, 15, 11, 7, 3]
    ks = by_k(p)
    for w in rec:
        prev = ks[w["weeks_to_event"] + 1] if w["weeks_to_event"] + 1 in ks else None
        nxt = ks[w["weeks_to_event"] - 1]
        # lighter than both neighbours by roughly 30% of the level they sit around
        assert w["target_load"] <= nxt["target_load"] * 0.75
        if prev and not prev["recovery"]:
            assert w["target_load"] <= prev["target_load"] * 0.8
    assert not any(w["recovery"] for w in p["weeks"] if w["phase"] == "taper")


def test_ramp_cap_between_consecutive_non_recovery_weeks():
    p = plan()
    weeks = [w for w in p["weeks"] if not w["recovery"] and w["phase"] != "taper"]
    for a, b in zip(weeks, weeks[1:]):
        gap = a["weeks_to_event"] - b["weeks_to_event"]  # 2 when a recovery week sits between
        assert b["target_load"] <= a["target_load"] * (1 + gc.PLAN_RAMP_PCT) ** gap + 1
    plain = [w for w in p["weeks"][:-2]]
    for a, b in zip(plain, plain[1:]):
        if not a["recovery"] and not b["recovery"]:
            assert b["target_load"] <= a["target_load"] * (1 + gc.PLAN_RAMP_PCT) + 1


def test_never_above_the_absolute_and_relative_caps():
    p = plan()
    assert max(w["target_hours"] for w in p["weeks"]) <= 5.0 * gc.PLAN_PEAK_MULTIPLE
    big = dict(BASE5, hours_per_week=14.0, load_per_week=630)
    pb = plan(baseline=big)
    assert max(w["target_hours"] for w in pb["weeks"]) <= gc.PLAN_ABS_MAX_HOURS
    # never asks a 14 h rider for less than they already do in non-recovery weeks
    assert max(w["target_hours"] for w in pb["weeks"]) >= 14.0


def test_a_five_hour_rider_is_not_sent_to_twenty_hours():
    p = plan()
    assert p["summary"]["peak_week_hours"] <= 10.0
    assert p["summary"]["peak_vs_baseline"] <= gc.PLAN_PEAK_MULTIPLE


def test_taper_shape_minus_40_then_minus_50_and_intensity_is_kept_in_the_note():
    p = plan()
    ks = by_k(p)
    peak = max(w["target_hours"] for w in p["weeks"] if w["phase"] != "taper")
    assert ks[1]["target_hours"] == pytest.approx(peak * 0.6, abs=0.15)
    assert ks[0]["target_hours"] == pytest.approx(peak * 0.5, abs=0.15)
    assert "keep a few short sharp efforts" in ks[0]["note"]
    assert ks[1]["target_hours"] > ks[0]["target_hours"]
    assert ks[0]["back_to_back"] is None and ks[1]["back_to_back"] is None


def test_long_ride_targets_present_bounded_and_grow_with_the_plan():
    p = plan()
    for w in p["weeks"]:
        assert 0 < w["long_ride_hours"] <= gc.PLAN_LONG_RIDE_MAX_H
        assert w["long_ride_hours"] <= w["target_hours"] * 0.5 + 0.05
    ks = by_k(p)
    assert ks[10]["long_ride_hours"] > ks[20]["long_ride_hours"]


def test_back_to_back_only_in_final_build_and_peak_weeks():
    p = plan()
    b2b = p["back_to_back_weeks"]
    assert b2b, "no back-to-back weeks"
    ks = by_k(p)
    for entry in b2b:
        w = next(x for x in p["weeks"] if x["week_start"] == entry["week_start"])
        assert w["phase"] in ("build", "peak") and not w["recovery"]
        assert w["weeks_to_event"] < (
            gc.PLAN_TAPER_WEEKS + gc.PLAN_PEAK_WEEKS + gc.PLAN_B2B_BUILD_WEEKS
        )
        assert entry["days"] in (2, 3)
        assert w["back_to_back"] == {"days": entry["days"], "hours_per_day": entry["hours_per_day"]}
    assert all(
        by_k(p)[k]["back_to_back"]["days"] == 3
        for k in (5, 4, 2)  # non-recovery peak weeks
    )
    for k, w in ks.items():
        if w["phase"] in ("base", "taper") or w["recovery"]:
            assert w["back_to_back"] is None


# -- horizons / events -------------------------------------------------------


def test_no_event_gives_no_plan_and_a_clear_message():
    p = plan(events=[])
    assert p["status"] == "no_event" and p["weeks"] == []
    assert "No A" in p["message"]
    only_b = plan(events=[{"name": "x", "date": "2027-03-01", "priority": "B"}])
    assert only_b["status"] == "no_event"
    assert p["assumptions"]


def test_event_in_the_past_gives_no_plan_and_says_so():
    p = plan(events=[{"name": "Old", "date": "2026-11-01", "priority": "A"}])
    assert p["status"] == "event_passed" and p["weeks"] == []
    assert "passed" in p["message"] and "2026-11-01" in p["message"]


def test_event_today_is_a_single_taper_week():
    p = plan(events=[{"name": "Now", "date": TODAY.isoformat(), "priority": "A"}])
    assert p["status"] == "ok" and len(p["weeks"]) == 1
    assert p["weeks"][0]["phase"] == "taper"


def test_short_horizon_skips_base_and_scales_down():
    ev = [{"name": "Soon", "date": "2027-01-10", "priority": "A"}]  # 5 weeks
    p = plan(events=ev)
    assert len(p["weeks"]) == 6 or len(p["weeks"]) == 5
    assert all(w["phase"] in ("peak", "taper") for w in p["weeks"])
    assert not any(w["recovery"] for w in p["weeks"])
    assert any("Short horizon" in n for n in p["notes"])
    assert max(w["target_hours"] for w in p["weeks"]) < 6.0
    for a, b in zip(p["weeks"], p["weeks"][1:]):
        if b["phase"] != "taper":
            assert b["target_load"] <= a["target_load"] * 1.051 + 1


def test_far_horizon_is_capped_at_52_weeks_with_a_note():
    ev = [{"name": "Far", "date": "2028-06-04", "priority": "A"}]
    p = plan(events=ev)
    assert len(p["weeks"]) == gc.PLAN_MAX_WEEKS
    assert p["weeks"][0]["week_start"] > TODAY.isoformat()
    assert any("plan starts" in n for n in p["notes"])


def test_only_the_a_event_is_planned_toward_the_soonest_upcoming_one():
    ev = [
        {"name": "A-old", "date": "2026-10-01", "priority": "A"},
        {"name": "A-new", "date": "2027-03-14", "priority": "A"},
    ]
    p = plan(events=ev)
    assert p["event"]["name"] == "A-new"


def test_b_event_gets_a_mini_taper_and_c_event_a_light_cut_and_both_are_listed():
    plain = by_k(plan())
    ev = [
        TOUR,
        {"name": "Hill race", "date": "2027-03-14", "priority": "B"},  # k=7
        {"name": "Club ride", "date": "2027-02-14", "priority": "C"},  # k=11
        {"name": "Too late", "date": "2027-05-20", "priority": "B"},
        {"name": "Gone", "date": "2026-11-01", "priority": "B"},
    ]
    p = plan(events=ev)
    listed = {e["name"]: e for e in p["events_in_plan"]}
    assert set(listed) == {"Hill race", "Club ride"}
    assert listed["Hill race"]["weeks_to_event"] == 7
    ks = by_k(p)
    # k=8 is the week before the B event, k=7 its race week
    assert ks[8]["target_load"] < plain[8]["target_load"]
    assert "Hill race" in ks[8]["note"] and ks[8]["events"] == ["before B: Hill race"]
    assert ks[7]["events"] == ["B: Hill race"]
    # the race weeks do not push later weeks off the plain trajectory
    assert ks[6]["target_load"] == plain[6]["target_load"]
    assert any("Too late" in n for n in p["notes"])
    assert ks[7]["back_to_back"] is None


def test_c_event_in_a_normal_week_is_cut_lightly():
    plain = by_k(plan())
    ev = [TOUR, {"name": "Club", "date": "2027-03-28", "priority": "C"}]  # k=5 peak
    ks = by_k(plan(events=ev))
    assert ks[5]["target_load"] == pytest.approx(plain[5]["target_load"] * 0.85, abs=2)
    assert ks[6]["target_load"] == plain[6]["target_load"]


# -- baseline ---------------------------------------------------------------


def _wk(hours, load=None, active=True, hr_only=0):
    return {
        "hours": hours,
        "load": hours * 45 if load is None else load,
        "active": active,
        "hr_only_indoor_rides": hr_only,
    }


def test_baseline_from_real_weeks_uses_the_last_four():
    b = gc.plan_baseline([_wk(20)] + [_wk(4), _wk(5), _wk(6), _wk(5)])
    assert b["source"] == "actual" and b["hours_per_week"] == 5.0
    assert b["load_per_hour"] == 45.0 and b["weeks_used"] == 4


def test_baseline_defaults_when_there_is_little_data_and_says_so():
    b = gc.plan_baseline([_wk(0, active=False)] * 3 + [_wk(2)])
    assert b["source"] == "default"
    assert b["hours_per_week"] == gc.PLAN_DEFAULT_BASELINE_HOURS
    assert any("conservative default" in n for n in b["notes"])
    assert gc.plan_baseline([])["source"] == "default"


def test_baseline_floor_clamps_and_hr_only_note():
    b = gc.plan_baseline([_wk(1.0)] * 4)
    assert b["hours_per_week"] == gc.PLAN_MIN_BASELINE_HOURS
    b2 = gc.plan_baseline([_wk(5, load=5 * 300, hr_only=2)] * 4)
    assert b2["load_per_hour"] == gc.PLAN_LOAD_PER_HOUR_RANGE[1]
    assert any("HR-based" in n for n in b2["notes"])


def test_plan_with_default_baseline_when_none_is_given():
    p = plan(baseline=None)
    assert p["baseline"]["source"] == "default"
    assert p["weeks"][0]["target_hours"] == gc.PLAN_DEFAULT_BASELINE_HOURS


# -- invariants -------------------------------------------------------------


@pytest.mark.parametrize("hours", [0.0, 0.5, 2, 5, 9, 14, 30])
@pytest.mark.parametrize("event", ["2026-12-07", "2026-12-20", "2027-02-01", "2027-05-02", "2028-09-01"])
def test_load_and_hours_never_negative_and_week_dates_contiguous(hours, event):
    base = gc.plan_baseline([_wk(hours, active=hours > 0)] * 4)
    p = plan(events=[{"name": "e", "date": event, "priority": "A"}], baseline=base)
    prev = None
    for w in p["weeks"]:
        assert w["target_load"] >= 0 and w["target_hours"] >= 0
        assert w["long_ride_hours"] >= 0
        ws = date.fromisoformat(w["week_start"])
        assert ws.weekday() == 0
        if prev:
            assert ws - prev == timedelta(days=7)
        prev = ws


def test_deterministic_same_input_same_output():
    a = json.dumps(plan(), sort_keys=True)
    b = json.dumps(plan(), sort_keys=True)
    assert a == b


def test_assumptions_state_it_is_generic_advice_and_the_hr_caveat():
    text = " ".join(plan()["assumptions"]).lower()
    assert "not coaching" in text and "hr-based" in text
    assert "not medical advice" in text and "virtual" in text


# -- plan versus actual ------------------------------------------------------


def _act(days_ago, hours=1.0, power=None, type_key="road_biking", elev=0, today=TODAY):
    d = today - timedelta(days=days_ago)
    return {
        "activityType": {"typeKey": type_key},
        "startTimeLocal": f"{d.isoformat()} 08:00:00",
        "duration": hours * 3600,
        "avgPower": power,
        "averageHR": None,
        "elevationGain": elev,
    }


def _weeks_of_rides(per_week_hours, n_weeks, today=TODAY, **kw):
    """n_weeks of one ride a week on Wednesdays, going back from the week before today's."""
    monday = today - timedelta(days=today.weekday())
    acts = []
    for i in range(1, n_weeks + 1):
        when = monday - timedelta(weeks=i) + timedelta(days=2)
        for _ in range(1):
            acts.append(_act((today - when).days, per_week_hours[i - 1], **kw))
    return acts


FTP = 200


def test_current_week_summary_so_far_versus_target_and_days_left():
    today = date(2026, 12, 10)  # Thursday, 3 full days gone
    acts = _weeks_of_rides([5, 5, 5, 5, 5, 5, 5], 7, today=today, power=150)
    acts.append(_act(2, 2.0, power=150, today=today))  # Tuesday
    rep = gc.training_plan_report(today, [TOUR], acts, FTP, 50)
    cw = rep["progress"]["current_week"]
    assert cw["week_start"] == "2026-12-07" and cw["days_left"] == 3
    assert cw["actual_hours_so_far"] == 2.0
    assert cw["actual_load_so_far"] > 0
    assert cw["target_load"] == rep["weeks"][0]["target_load"]
    assert cw["load_remaining"] == max(0, round(cw["target_load"] - cw["actual_load_so_far"]))
    assert cw["status"] in ("on_track", "behind", "ahead")


def test_current_week_status_behind_when_nothing_ridden_late_in_the_week():
    today = date(2026, 12, 12)  # Saturday
    acts = _weeks_of_rides([5] * 7, 7, today=today, power=150)
    assert gc.training_plan_report(today, [TOUR], acts, FTP, 50)["progress"]["current_week"]["status"] == "behind"


def test_current_week_status_too_early_to_call_on_monday():
    acts = _weeks_of_rides([5] * 7, 7, power=150)
    rep = gc.training_plan_report(TODAY, [TOUR], acts, FTP, 50)
    assert rep["progress"]["current_week"]["status"] == "on_track"
    assert rep["progress"]["current_week"]["days_left"] == 6


def test_week_status_bands():
    assert gc.plan_week_status(100, 100) == ("on_track", 1.0)
    assert gc.plan_week_status(85, 100)[0] == "on_track"
    assert gc.plan_week_status(84, 100)[0] == "behind"
    assert gc.plan_week_status(115, 100)[0] == "on_track"
    assert gc.plan_week_status(116, 100)[0] == "ahead"
    assert gc.plan_week_status(50, 0) == ("on_track", None)


def test_finished_weeks_are_compared_with_the_plan_that_week_started_with():
    # 7 steady weeks of ~5 h, then a big week and a skipped week
    hours = [0.5, 5, 5, 5, 5, 5, 5, 5]  # index i-1 = i weeks back
    acts = _weeks_of_rides(hours, 8, power=150)
    rep = gc.training_plan_report(TODAY, [TOUR], acts, FTP, 50)
    rw = rep["progress"]["recent_weeks"]
    assert [r["week_start"] for r in rw] == ["2026-11-16", "2026-11-23", "2026-11-30"]
    assert rw[-1]["status"] == "behind" and rw[-1]["actual_hours"] == 0.5
    assert rw[1]["status"] == "on_track" and rw[1]["ratio"] == 1.0
    # 16 Nov was a recovery week in the plan (23 weeks out): riding 5 h is "ahead"
    assert rw[0]["target_hours"] < rw[1]["target_hours"] and rw[0]["status"] == "ahead"
    assert rw[0]["baseline_source"] == "actual"
    assert set(rw[0]) >= {"target_load", "actual_load", "ratio", "outdoor_climbing_m"}


def test_two_missed_weeks_flag_adjust_and_rebase_on_actual_riding():
    hours = [0.5, 0.5, 5, 5, 5, 5, 5]  # last two weeks nearly skipped
    acts = _weeks_of_rides(hours, 7, power=150)
    rep = gc.training_plan_report(TODAY, [TOUR], acts, FTP, 50)
    pr = rep["progress"]
    assert pr["adjust"] is True
    assert any("under 60%" in r for r in pr["adjust_reasons"])
    assert any("Re-based" in a for a in pr["adjust_actions"])
    normal = gc.training_plan_report(TODAY, [TOUR], _weeks_of_rides([5] * 7, 7, power=150), FTP, 50)
    assert rep["baseline"]["hours_per_week"] < normal["baseline"]["hours_per_week"]
    assert rep["weeks"][0]["target_load"] < normal["weeks"][0]["target_load"]
    assert "Adjusted" in rep["message"]


def test_one_missed_week_does_not_flag_adjust():
    acts = _weeks_of_rides([0.5, 5, 5, 5, 5, 5, 5], 7, power=150)
    assert gc.training_plan_report(TODAY, [TOUR], acts, FTP, 50)["progress"]["adjust"] is False


def test_low_form_flags_adjust_and_makes_this_week_a_recovery_week():
    # heavy last week -> ATL far above CTL -> TSB well under -25
    acts = _weeks_of_rides([5] * 7, 7, power=150)
    for i in range(1, 7):
        acts.append(_act(i, 4.0, power=260, today=TODAY))
    rep = gc.training_plan_report(TODAY, [TOUR], acts, FTP, 50)
    pr = rep["progress"]
    assert pr["form_tsb"] < gc.PLAN_TSB_BACK_OFF
    assert pr["adjust"] and any("Form (TSB)" in r for r in pr["adjust_reasons"])
    first = rep["weeks"][0]
    assert first["recovery"] and "form is low" in first["note"]
    calm = gc.training_plan_report(TODAY, [TOUR], _weeks_of_rides([5] * 7, 7, power=150), FTP, 50)
    assert calm["progress"]["adjust"] is False


def test_outdoor_climbing_is_reported_and_virtual_never_counts():
    acts = _weeks_of_rides([5] * 7, 7, power=150, elev=300)
    acts += [_act(10, 1.0, power=150, type_key="virtual_ride", elev=900)]
    rep = gc.training_plan_report(TODAY, [TOUR], acts, FTP, 50)
    # 7 outdoor rides x 300 m, the 900 m Zwift ride is not in the total
    assert rep["progress"]["outdoor_climbing_m_last_weeks"] == 2100
    assert "never counts" in rep["progress"]["climbing_note"]


def test_no_event_report_still_has_progress_and_no_garmin_data_is_needed():
    rep = gc.training_plan_report(TODAY, [], [], None, None)
    assert rep["status"] == "no_event" and rep["progress"]["current_week"] is None
    assert rep["progress"]["adjust"] is False


def test_hr_only_indoor_rides_in_baseline_are_noted():
    acts = []
    for i in range(1, 5):
        a = _act(i * 7 - 4, 1.5, power=None, type_key="virtual_ride")
        a["averageHR"] = 140
        acts.append(a)
    rep = gc.training_plan_report(TODAY, [TOUR], acts, FTP, 50)
    assert any("HR-based" in n for n in rep["notes"])


def test_report_is_deterministic():
    acts = _weeks_of_rides([5, 4, 6, 5, 5, 5, 5], 7, power=150)
    a = json.dumps(gc.training_plan_report(TODAY, [TOUR], acts, FTP, 50), sort_keys=True)
    b = json.dumps(gc.training_plan_report(TODAY, [TOUR], acts, FTP, 50), sort_keys=True)
    assert a == b


def test_compact_plan_is_small_and_keeps_the_essentials():
    acts = _weeks_of_rides([5] * 7, 7, power=150)
    rep = gc.training_plan_report(TODAY, [TOUR], acts, FTP, 50)
    full = len(json.dumps(rep))
    c = gc.compact_training_plan(rep)
    assert len(c["weeks"]) == 21
    assert len(json.dumps(c)) < 7000 and len(json.dumps(c)) < full
    assert c["assumptions"] and c["progress"]["current_week"]
    assert {"w", "k", "phase", "h", "load", "long_h"} <= set(c["weeks"][0])
    long_ev = [{"name": "Far", "date": "2028-06-04", "priority": "A"}]
    big = gc.compact_training_plan(gc.training_plan_report(TODAY, long_ev, acts, FTP, 50))
    assert len(big["weeks"]) == 30 and big["weeks_truncated"] == 22
    assert len(json.dumps(big)) < 8000


# -- HR fallback calibration (shared load series) ---------------------------------


def test_hr_only_ride_load_is_on_the_same_scale_as_a_power_ride():
    hr_only = _act(1, 1.0, power=None)
    hr_only["averageHR"] = 131  # a real easy indoor hour at resting HR 51
    series = gc._training_load_series([hr_only], TODAY, 14, 290, 51)
    hr_load = max(d["load"] for d in series)
    power = gc._training_load_series([_act(1, 1.0, power=170)], TODAY, 14, 290, 51)
    pw_load = max(d["load"] for d in power)
    assert 25 <= hr_load <= 70, hr_load  # it was ~1,400 before the calibration fix
    assert 0.5 < hr_load / pw_load < 2.0
    hard = _act(1, 1.0, power=None)
    hard["averageHR"] = 250  # nonsense HR cannot explode the load
    assert max(d["load"] for d in gc._training_load_series([hard], TODAY, 14, 290, 51)) <= 145
