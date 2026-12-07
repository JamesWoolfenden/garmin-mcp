"""Power curve: mean-max best efforts per ride, cached per (user, ride), then
aggregated over a date range. Synthetic data only; Garmin and FIT decoding are
mocked at the boundary (plus one tiny real FIT built with the SDK's encoder).
"""

import datetime as dt
import io
import zipfile
from datetime import date, timedelta

import pytest
from fastapi.testclient import TestClient

import backend.main as m
import db
import garmin_core as gm

TODAY = date(2026, 12, 6)


# ── helpers ──────────────────────────────────────────────────────────────────


def _act(aid, days_ago, type_key="road_biking", avg_power=150, **extra):
    d = TODAY - timedelta(days=days_ago)
    return {
        "activityId": aid,
        "activityName": f"Ride {aid}",
        "startTimeLocal": f"{d.isoformat()} 08:00:00",
        "duration": 4000,
        "activityType": {"typeKey": type_key},
        "avgPower": avg_power,
        "maxPower": (avg_power or 0) * 2 or None,
        **extra,
    }


class Env:
    """Fake Garmin boundary: a download that records calls, a decoder that maps the
    downloaded bytes to a prepared per-second power series, and a dict cache."""

    def __init__(self, series_by_id, monkeypatch):
        self.series = series_by_id
        self.downloads = []
        self.fail = set()
        self.cache = {}
        monkeypatch.setattr(gm, "_fit_zip_to_series", self._decode)

    def download(self, aid):
        self.downloads.append(str(aid))
        if str(aid) in self.fail:
            raise RuntimeError("garmin 500")
        return f"ride-{aid}".encode()

    def _decode(self, blob):
        return self.series[int(blob.split(b"-")[1])]

    def cache_get(self, ids):
        return {i: self.cache[i] for i in ids if i in self.cache}

    def cache_put(self, aid, result):
        self.cache[aid] = result

    def report(self, acts, **kw):
        kw.setdefault("today", TODAY)
        kw.setdefault("days", 90)
        kw.setdefault("indoor", "all")
        return gm.power_curve_report(
            acts,
            download=self.download,
            cache_get=self.cache_get,
            cache_put=self.cache_put,
            **kw,
        )


def const(w, n):
    return [float(w)] * n


# ── per-ride mean-max ────────────────────────────────────────────────────────


def test_constant_power_ride_has_exact_best_efforts():
    r = gm.ride_best_efforts(const(200, 1300))
    assert r["has_power"] is True
    assert {k: v["w"] for k, v in r["best"].items()} == {
        "5": 200.0,
        "60": 200.0,
        "300": 200.0,
        "1200": 200.0,
    }  # 3600 s needs a 3600 s ride


def test_ramp_best_efforts_are_the_final_windows():
    n = 4000
    r = gm.ride_best_efforts([float(i) for i in range(n)])
    for d in (5, 60, 300, 1200, 3600):
        assert r["best"][str(d)]["w"] == pytest.approx((n - 1) - (d - 1) / 2, abs=0.05)
        assert r["best"][str(d)]["at_s"] == n - d


def test_window_containing_a_dropout_is_not_a_valid_effort():
    # 600 s at 300 W, a 10 s recording gap (pause), 700 s at 200 W. Every 1200 s
    # window spans the gap, so there is no 20 min effort at all (averaging only
    # the valid seconds would report ~245 W, counting the gap as 0 W ~240 W).
    series = const(300, 600) + [None] * 10 + const(200, 700)
    r = gm.ride_best_efforts(series)
    assert "1200" not in r["best"]
    assert r["best"]["300"]["w"] == 300.0  # clean windows either side still count


def test_dropout_inside_the_best_window_falls_back_to_the_best_clean_window():
    series = const(300, 150) + [None] + const(300, 100) + [None] + const(200, 400)
    r = gm.ride_best_efforts(series)
    # the 300 W stretches are each broken by a missing second: best clean 5 min is 200 W
    assert r["best"]["300"]["w"] == 200.0


def test_real_zero_watt_coasting_is_a_valid_zero():
    r = gm.ride_best_efforts(const(0, 600) + const(300, 600))
    assert r["best"]["1200"]["w"] == 150.0  # zeros are averaged in
    assert r["best"]["300"]["w"] == 300.0


def test_ride_shorter_than_duration_has_no_entry_for_it():
    r = gm.ride_best_efforts(const(250, 1000))
    assert set(r["best"]) == {"5", "60", "300"}


def test_ride_without_power_is_flagged_not_zero():
    assert gm.ride_best_efforts([None] * 3000)["has_power"] is False
    assert gm.ride_best_efforts(const(0, 3000))["has_power"] is False  # all zero: no meter
    assert gm.ride_best_efforts([])["has_power"] is False
    assert gm.ride_best_efforts([None] * 100)["best"] == {}


def _rec(t0, sec, power):
    r = {"timestamp": t0 + dt.timedelta(seconds=sec)}
    if power is not None:
        r["power"] = power
    return r


def test_power_series_leaves_gaps_and_missing_power_as_none():
    t0 = dt.datetime(2026, 12, 1, 10, 0, tzinfo=dt.timezone.utc)
    recs = [
        _rec(t0, 0, 100),
        _rec(t0, 1, 110),
        _rec(t0, 2, None),  # sensor dropout: record exists, no power
        _rec(t0, 3, 130),
        _rec(t0, 13, 140),  # 10 s pause: nothing recorded in between
        _rec(t0, 14, 0),  # genuine coasting
    ]
    s = gm._power_series(recs)
    assert s == [100, 110, None, 130] + [None] * 9 + [140, 0]


def test_power_series_bridges_a_single_skipped_sample_only():
    t0 = dt.datetime(2026, 12, 1, 10, 0, tzinfo=dt.timezone.utc)
    s = gm._power_series([_rec(t0, 0, 100), _rec(t0, 2, 120), _rec(t0, 5, 150)])
    assert s == [100, 100, 120, None, None, 150]


def test_power_series_rejects_impossible_spikes_and_negatives():
    t0 = dt.datetime(2026, 12, 1, 10, 0, tzinfo=dt.timezone.utc)
    s = gm._power_series([_rec(t0, 0, 99999), _rec(t0, 1, -5), _rec(t0, 2, 250)])
    assert s == [None, None, 250]


def test_power_series_accepts_numeric_timestamps_and_unordered_records():
    s = gm._power_series(
        [{"timestamp": 1002, "power": 3}, {"timestamp": 1000, "power": 1}, {"timestamp": 1001, "power": 2}]
    )
    assert s == [1, 2, 3]


# ── report: selection, windows, comparison ───────────────────────────────────


def test_constant_ride_report_has_ride_reference(monkeypatch):
    env = Env({1: const(200, 1300)}, monkeypatch)
    out = env.report([_act(1, 3)])
    best = out["current"]["20min"]
    assert best["watts"] == 200
    assert best["activity_id"] == "1"
    assert best["date"] == (TODAY - timedelta(days=3)).isoformat()
    assert best["name"] == "Ride 1"
    assert best["indoor"] is False
    assert "60min" not in out["current"]  # ride too short


def test_zwift_virtual_ride_is_included_by_default_and_flagged_indoor(monkeypatch):
    env = Env({1: const(200, 1300), 2: const(180, 1300)}, monkeypatch)
    acts = [_act(1, 3, "virtual_ride"), _act(2, 10, "road_biking")]
    out = env.report(acts)
    assert out["current"]["20min"]["activity_id"] == "1"
    assert out["current"]["20min"]["indoor"] is True
    assert out["rides"]["analysed"] == 2


def test_indoor_filter_outdoor_excludes_virtual_and_indoor_cycling(monkeypatch):
    env = Env({1: const(300, 1300), 2: const(180, 1300), 3: const(250, 1300)}, monkeypatch)
    acts = [_act(1, 3, "virtual_ride"), _act(2, 10, "road_biking"), _act(3, 5, "indoor_cycling")]
    out = env.report(acts, indoor="outdoor")
    assert out["current"]["20min"]["activity_id"] == "2"
    assert out["rides"]["considered"] == 1
    assert env.downloads == ["2"]  # excluded rides are never downloaded
    out = env.report(acts, indoor="indoor")
    assert out["current"]["20min"]["activity_id"] == "1"
    assert out["rides"]["considered"] == 2
    assert out["indoor_filter"] == "indoor"


def test_unknown_indoor_value_is_rejected(monkeypatch):
    env = Env({}, monkeypatch)
    with pytest.raises(ValueError):
        env.report([], indoor="sideways")


def test_non_cycling_activities_are_ignored(monkeypatch):
    env = Env({1: const(200, 1300)}, monkeypatch)
    out = env.report([_act(1, 3), _act(2, 3, "running", avg_power=250)])
    assert out["rides"]["considered"] == 1
    assert env.downloads == ["1"]


def test_best_per_duration_comes_from_different_rides(monkeypatch):
    sprint = const(100, 600)
    sprint[100:105] = [900.0] * 5
    env = Env({1: sprint, 2: const(220, 1300)}, monkeypatch)
    out = env.report([_act(1, 2), _act(2, 4)])
    assert out["current"]["5s"]["activity_id"] == "1"
    assert out["current"]["5s"]["watts"] == 900
    assert out["current"]["20min"]["activity_id"] == "2"


def test_current_vs_previous_window_change_and_boundary(monkeypatch):
    env = Env(
        {1: const(220, 1300), 2: const(200, 1300), 3: const(300, 1300)}, monkeypatch
    )
    acts = [
        _act(1, 89),  # oldest day of the current 90 days
        _act(2, 90),  # newest day of the previous 90 days
        _act(3, 180),  # outside both windows
    ]
    out = env.report(acts)
    assert out["current"]["20min"]["watts"] == 220
    assert out["previous"]["20min"]["watts"] == 200
    assert out["change"]["20min"] == {"watts": 20, "pct": 10.0}
    assert out["rides"]["considered"] == 2
    assert out["window"]["current"] == {
        "start": (TODAY - timedelta(days=89)).isoformat(),
        "end": TODAY.isoformat(),
    }


def test_change_is_null_when_a_window_has_no_effort(monkeypatch):
    env = Env({1: const(220, 1300)}, monkeypatch)
    out = env.report([_act(1, 5)])
    assert out["previous"] == {}
    assert out["change"]["20min"] is None


def test_w_per_kg_with_and_without_weight(monkeypatch):
    env = Env({1: const(240, 1300)}, monkeypatch)
    out = env.report([_act(1, 5)], weight_kg=80.0)
    assert out["weight_kg"] == 80.0
    assert out["current"]["20min"]["w_per_kg"] == 3.0
    env2 = Env({1: const(240, 1300)}, monkeypatch)
    out = env2.report([_act(1, 5)], weight_kg=None)
    assert out["weight_kg"] is None
    assert out["current"]["20min"]["w_per_kg"] is None
    assert out["current"]["20min"]["watts"] == 240


# ── FTP ──────────────────────────────────────────────────────────────────────


def _ftp(monkeypatch, best20, garmin_ftp):
    env = Env({1: const(best20, 1300)}, monkeypatch)
    return env.report([_act(1, 5)], garmin_ftp=garmin_ftp, weight_kg=80.0)["ftp"]


def test_ftp_estimate_is_95_percent_of_best_20_min(monkeypatch):
    ftp = _ftp(monkeypatch, 200, 190)
    assert ftp["estimate_w"] == 190
    assert ftp["garmin_ftp_w"] == 190
    assert ftp["difference_pct"] == 0.0
    assert ftp["note"] is None
    assert ftp["estimate_w_per_kg"] == pytest.approx(2.38, abs=0.01)


def test_ftp_note_not_shown_at_exactly_five_percent(monkeypatch):
    ftp = _ftp(monkeypatch, 200, 200)  # estimate 190 vs 200 = exactly -5%
    assert ftp["difference_pct"] == -5.0
    assert ftp["note"] is None


def test_ftp_note_shown_beyond_five_percent_when_estimate_is_lower(monkeypatch):
    ftp = _ftp(monkeypatch, 200, 201)  # 190 vs 201 = -5.5%
    assert "below" in ftp["note"]
    assert "Garmin" in ftp["note"]


def test_ftp_note_shown_beyond_five_percent_when_estimate_is_higher(monkeypatch):
    ftp = _ftp(monkeypatch, 200, 180)  # 190 vs 180 = +5.6%
    assert "above" in ftp["note"]


def test_ftp_without_garmin_value_or_without_20_min_effort(monkeypatch):
    ftp = _ftp(monkeypatch, 200, None)
    assert ftp["estimate_w"] == 190
    assert ftp["garmin_ftp_w"] is None and ftp["note"] is None
    env = Env({1: const(200, 900)}, monkeypatch)
    ftp = env.report([_act(1, 5)], garmin_ftp=200)["ftp"]
    assert ftp["estimate_w"] is None
    assert ftp["garmin_ftp_w"] == 200
    assert ftp["note"] is None


def test_ftp_estimate_uses_current_window_only(monkeypatch):
    env = Env({1: const(300, 1300), 2: const(200, 1300)}, monkeypatch)
    out = env.report([_act(1, 120), _act(2, 5)])  # the 300 W ride is in the previous window
    assert out["ftp"]["estimate_w"] == 190


# ── rides without power, duplicates, exclusions ──────────────────────────────


def test_rides_without_power_are_skipped_and_counted_not_zeroed(monkeypatch):
    env = Env({1: const(200, 1300), 3: [None] * 2000}, monkeypatch)
    acts = [
        _act(1, 2),
        _act(2, 3, "indoor_cycling", avg_power=None),  # Garmin summary: no power
        _act(3, 4),  # summary claims power but the FIT has none
    ]
    out = env.report(acts)
    assert out["rides"]["without_power"] == 2
    assert out["rides"]["analysed"] == 1
    assert env.downloads == ["1", "3"]  # ride 2 never downloaded
    assert out["current"]["20min"]["watts"] == 200


def test_longer_duplicate_without_power_does_not_hide_the_powered_ride(monkeypatch):
    env = Env({1: const(210, 1300)}, monkeypatch)
    watch = _act(2, 3, "cycling", avg_power=None)
    watch["duration"] = 9000  # watch recording is longer
    out = env.report([watch, _act(1, 3)])
    assert out["current"]["20min"]["activity_id"] == "1"
    assert out["rides"]["without_power"] == 0


def test_rides_excluded_from_garmin_power_curve_are_skipped(monkeypatch):
    env = Env({1: const(200, 1300), 2: const(400, 1300)}, monkeypatch)
    out = env.report([_act(1, 2), _act(2, 3, excludeFromPowerCurveReports=True)])
    assert out["current"]["20min"]["activity_id"] == "1"
    assert out["rides"]["excluded"] == 1
    assert env.downloads == ["1"]


# ── cache ────────────────────────────────────────────────────────────────────


def test_second_call_does_not_download_again(monkeypatch):
    env = Env({1: const(200, 1300), 2: [None] * 500}, monkeypatch)
    acts = [_act(1, 2), _act(2, 3)]
    first = env.report(acts)
    assert env.downloads == ["1", "2"]
    second = env.report(acts)
    assert env.downloads == ["1", "2"]  # nothing re-downloaded, not even the no-power ride
    assert second["current"] == first["current"]
    assert second["rides"]["without_power"] == 1


def test_failed_download_is_retried_once_the_negative_cache_expires(monkeypatch):
    # Changed from "failures are never cached": a failure is now a marker row that
    # suppresses retries until retry_after (see the negative-cache tests below).
    env = Env({1: const(200, 1300)}, monkeypatch)
    env.fail.add("1")
    out = env.report([_act(1, 2)], wall=lambda: 0.0)
    assert out["rides"]["failed"] == 1
    assert out["current"] == {}
    assert env.cache["1"]["failed"] is True
    env.fail.clear()
    out = env.report([_act(1, 2)], wall=lambda: gm.POWER_CURVE_FAIL_RETRY_MAX_S + 1.0)
    assert out["rides"]["failed"] == 0
    assert out["current"]["20min"]["watts"] == 200
    assert env.downloads == ["1", "1"]


def test_undecodable_fit_counts_as_failed_not_as_no_power(monkeypatch):
    env = Env({}, monkeypatch)  # decoder raises KeyError for unknown ids
    out = env.report([_act(1, 2)])
    assert out["rides"]["failed"] == 1
    assert out["rides"]["without_power"] == 0
    assert env.cache["1"]["failed"] is True  # negative-cached, not cached as a result


def test_stale_cache_version_is_recomputed(monkeypatch):
    env = Env({1: const(200, 1300)}, monkeypatch)
    env.cache["1"] = {"v": gm.POWER_CURVE_CACHE_VERSION - 1, "has_power": True, "best": {}}
    cached = env.cache

    def get_current_version_only(ids):
        return {
            i: cached[i]
            for i in ids
            if i in cached and cached[i].get("v") == gm.POWER_CURVE_CACHE_VERSION
        }

    out = gm.power_curve_report(
        [_act(1, 2)],
        today=TODAY,
        days=90,
        indoor="all",
        download=env.download,
        cache_get=get_current_version_only,
        cache_put=env.cache_put,
    )
    assert out["current"]["20min"]["watts"] == 200
    assert env.downloads == ["1"]


def test_db_cache_is_per_user_and_versioned():
    result = {"v": 1, "has_power": True, "seconds": 10, "best": {"5": {"w": 100.0, "at_s": 0}}}
    db.put_power_curve_cache("pc-user-a", "555", 1, result)
    assert db.get_power_curve_cache("pc-user-a", ["555"], 1) == {"555": result}
    assert db.get_power_curve_cache("pc-user-b", ["555"], 1) == {}
    assert db.get_power_curve_cache("pc-user-a", ["555"], 2) == {}  # other algorithm version
    db.put_power_curve_cache("pc-user-a", "555", 1, {**result, "seconds": 11})  # replace, not duplicate
    assert db.get_power_curve_cache("pc-user-a", ["555"], 1)["555"]["seconds"] == 11
    db.delete_power_curve_cache("pc-user-a")
    assert db.get_power_curve_cache("pc-user-a", ["555"], 1) == {}


# ── budget ───────────────────────────────────────────────────────────────────


def test_ride_count_budget_returns_pending_and_resumes(monkeypatch):
    series = {i: const(100 + i, 1300) for i in range(1, 6)}
    env = Env(series, monkeypatch)
    acts = [_act(i, i) for i in range(1, 6)]  # ride 1 is the newest
    out = env.report(acts, max_new_rides=2)
    assert env.downloads == ["1", "2"]  # newest first
    assert out["pending_rides"] == 3
    assert out["complete"] is False
    assert out["rides"]["analysed"] == 2
    assert "again" in " ".join(out["notes"]).lower()
    out = env.report(acts, max_new_rides=2)
    assert env.downloads == ["1", "2", "3", "4"]
    assert out["pending_rides"] == 1
    out = env.report(acts, max_new_rides=2)
    assert out["pending_rides"] == 0 and out["complete"] is True
    assert out["rides"]["analysed"] == 5
    assert out["current"]["20min"]["activity_id"] == "5"  # highest power


def test_time_budget_stops_before_starting_another_ride(monkeypatch):
    env = Env({i: const(200, 1300) for i in range(1, 6)}, monkeypatch)
    ticks = iter(range(0, 1000, 10))  # every clock() call advances 10 s
    out = env.report(
        [_act(i, i) for i in range(1, 6)],
        time_budget_s=25,
        max_new_rides=50,
        clock=lambda: float(next(ticks)),
    )
    assert 1 <= len(env.downloads) < 5
    assert out["pending_rides"] == 5 - len(env.downloads)
    assert out["complete"] is False


def test_exhausted_budget_still_returns_cached_rides(monkeypatch):
    env = Env({1: const(200, 1300), 2: const(250, 1300)}, monkeypatch)
    env.report([_act(1, 2)])
    out = env.report([_act(1, 2), _act(2, 3)], time_budget_s=0)
    assert out["current"]["20min"]["activity_id"] == "1"  # cached ride used
    assert out["pending_rides"] == 1
    assert env.downloads == ["1"]


def test_ride_count_is_bounded(monkeypatch):
    env = Env({}, monkeypatch)
    acts = []
    for i in range(500):  # five short non-overlapping rides a day
        a = _act(i + 1, 1 + i // 5, avg_power=None)  # all skipped as no power: cheap
        a["startTimeLocal"] = a["startTimeLocal"][:11] + f"{6 + (i % 5) * 2:02d}:00:00"
        a["duration"] = 60
        acts.append(a)
    out = env.report(acts, max_rides=50)
    assert out["rides"]["considered"] == 50
    assert out["rides"]["truncated"] is True


def test_days_is_clamped(monkeypatch):
    env = Env({}, monkeypatch)
    assert env.report([], days=1)["window"]["days"] == 7
    assert env.report([], days=10000)["window"]["days"] == 365


# ── real FIT decoding (skipped without the SDK) ──────────────────────────────


def test_fit_zip_decodes_to_a_power_series_with_gaps():
    sdk = pytest.importorskip("garmin_fit_sdk")
    if not hasattr(sdk, "Encoder"):
        pytest.skip("this garmin_fit_sdk has no Encoder")
    t0 = dt.datetime(2026, 12, 1, 10, 0, tzinfo=dt.timezone.utc)
    enc = sdk.Encoder()
    enc.on_mesg(
        sdk.Profile["mesg_num"]["FILE_ID"],
        {"type": "activity", "manufacturer": "development", "product": 0, "time_created": t0, "serial_number": 1},
    )
    plan = {0: 100, 1: 110, 2: None, 3: 130, 4: 0, 12: 150}
    for sec, p in plan.items():
        rec = {"timestamp": t0 + dt.timedelta(seconds=sec)}
        if p is not None:
            rec["power"] = p
        enc.on_mesg(sdk.Profile["mesg_num"]["RECORD"], rec)
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("123_ACTIVITY.fit", enc.close())
    series = gm._fit_zip_to_series(buf.getvalue())
    assert series == [100, 110, None, 130, 0] + [None] * 7 + [150]


def test_fit_zip_without_a_fit_file_raises():
    pytest.importorskip("garmin_fit_sdk")  # not installed in the CI test job
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("readme.txt", "x")
    with pytest.raises(ValueError):
        gm._fit_zip_to_series(buf.getvalue())


# ── route and chat tool ──────────────────────────────────────────────────────


class FakeGarmin:
    def __init__(self, acts, ftp=200, weight_g=80000):
        self._acts = acts
        self.ftp = ftp
        self.weight_g = weight_g
        self.downloads = []
        self.list_ranges = []

    def get_activities_by_date(self, start, end):
        self.list_ranges.append((start, end))
        return self._acts

    def get_cycling_ftp(self):
        return {"functionalThresholdPower": self.ftp} if self.ftp else {}

    def get_weigh_ins(self, start, end):
        if not self.weight_g:
            return {"dailyWeightSummaries": []}
        return {
            "dailyWeightSummaries": [
                {"summaryDate": "2026-12-01", "latestWeight": {"weight": self.weight_g}}
            ]
        }

    def download_activity(self, aid, dl_fmt=None):
        self.downloads.append(str(aid))
        return f"ride-{aid}".encode()


@pytest.fixture
def route(monkeypatch):
    m._power_curve_downloads.clear()
    m.app.dependency_overrides[m.current_user] = lambda: "pc-route-user"
    monkeypatch.setattr(m, "user_today", lambda uid: TODAY)
    holder = {}

    class FakeSession:
        def __init__(self, uid):
            self.uid = uid

        def __enter__(self):
            return holder["g"]

        def __exit__(self, *a):
            return False

    monkeypatch.setattr(m, "GarminSession", FakeSession)
    db.delete_power_curve_cache("pc-route-user")
    yield TestClient(m.app, raise_server_exceptions=False), holder, monkeypatch
    m.app.dependency_overrides.clear()
    db.delete_power_curve_cache("pc-route-user")


def _wire(holder, monkeypatch, series, acts, **kw):
    holder["g"] = FakeGarmin(acts, **kw)
    monkeypatch.setattr(gm, "_fit_zip_to_series", lambda b: series[int(b.split(b"-")[1])])


def test_route_returns_curve_with_zwift_ride_by_default(route):
    client, holder, mp = route
    _wire(holder, mp, {7101: const(210, 1300), 7102: const(190, 1300)},
          [_act(7101, 3, "virtual_ride"), _act(7102, 100)])
    resp = client.get("/power-curve")
    assert resp.status_code == 200
    body = resp.json()
    assert body["current"]["20min"]["activity_id"] == "7101"
    assert body["current"]["20min"]["indoor"] is True
    assert body["current"]["20min"]["w_per_kg"] == 2.62
    assert body["previous"]["20min"]["watts"] == 190
    assert body["change"]["20min"] == {"watts": 20, "pct": 10.5}
    assert body["ftp"]["estimate_w"] == 200
    assert body["ftp"]["garmin_ftp_w"] == 200
    assert body["weight_kg"] == 80.0
    assert body["complete"] is True and body["pending_rides"] == 0
    assert holder["g"].list_ranges == [("2026-06-10", "2026-12-06")]  # 2 x 90 days


def test_route_uses_the_short_budget_so_first_results_arrive_quickly(route):
    """The web route answers in ~15 s batches (not 30 s) so the UI shows partial
    results early; the hosted MCP tool keeps the longer budget."""
    client, holder, mp = route
    _wire(holder, mp, {7501: const(210, 1300)}, [_act(7501, 3)])
    seen = {}
    real = m._compute_power_curve

    def spy(*args, **kwargs):
        seen["budget"] = kwargs.get("time_budget_s")
        return real(*args, **kwargs)

    mp.setattr(m, "_compute_power_curve", spy)
    assert client.get("/power-curve").status_code == 200
    assert seen["budget"] == m._POWER_CURVE_ROUTE_TIME_BUDGET_S
    assert m._POWER_CURVE_ROUTE_TIME_BUDGET_S < m._POWER_CURVE_TIME_BUDGET_S
    assert m._POWER_CURVE_DOWNLOADS_PER_HOUR >= 150  # a cold 90-day load is ~64 rides


def test_route_works_under_the_api_prefix(route):
    client, holder, mp = route
    _wire(holder, mp, {7201: const(210, 1300)}, [_act(7201, 3)])
    assert client.get("/api/power-curve?days=30&indoor=outdoor").status_code == 200


def test_route_second_request_is_served_from_the_db_cache(route):
    client, holder, mp = route
    _wire(holder, mp, {7301: const(210, 1300)}, [_act(7301, 3)])
    client.get("/power-curve")
    client.get("/power-curve")
    assert holder["g"].downloads == ["7301"]


def test_route_indoor_filter_and_validation(route):
    client, holder, mp = route
    _wire(holder, mp, {7401: const(210, 1300), 7402: const(150, 1300)},
          [_act(7401, 3, "virtual_ride"), _act(7402, 4)])
    body = client.get("/power-curve?indoor=outdoor").json()
    assert body["current"]["20min"]["activity_id"] == "7402"
    assert client.get("/power-curve?indoor=banana").status_code == 422
    assert client.get("/power-curve?days=3").status_code == 422
    assert client.get("/power-curve?days=9999").status_code == 422


def test_route_without_weight_gives_watts_only(route):
    client, holder, mp = route
    _wire(holder, mp, {7501: const(210, 1300)}, [_act(7501, 3)], weight_g=None)
    body = client.get("/power-curve").json()
    assert body["weight_kg"] is None
    assert body["current"]["20min"]["w_per_kg"] is None
    assert body["current"]["20min"]["watts"] == 210


def test_route_returns_pending_rides_instead_of_timing_out(route):
    client, holder, mp = route
    mp.setattr(m, "_POWER_CURVE_MAX_NEW_RIDES", 2)
    series = {7600 + i: const(100 + i, 1300) for i in range(1, 6)}
    _wire(holder, mp, series, [_act(7600 + i, i) for i in range(1, 6)])
    body = client.get("/power-curve").json()
    assert body["pending_rides"] == 3 and body["complete"] is False
    assert len(holder["g"].downloads) == 2


def test_route_garmin_failure_is_a_502_not_a_500(route):
    client, holder, mp = route

    class Boom:
        def __enter__(self):
            raise RuntimeError("No Garmin tokens found")

        def __exit__(self, *a):
            return False

    mp.setattr(m, "GarminSession", lambda uid: Boom())
    assert client.get("/power-curve").status_code == 502


def test_route_never_shares_cache_between_users(route):
    client, holder, mp = route
    _wire(holder, mp, {7701: const(210, 1300)}, [_act(7701, 3)])
    client.get("/power-curve")
    m.app.dependency_overrides[m.current_user] = lambda: "pc-other-user"
    client.get("/power-curve")
    assert holder["g"].downloads == ["7701", "7701"]  # the other user re-downloads
    db.delete_power_curve_cache("pc-other-user")


def test_chat_tool_get_power_curve(route):
    _client, holder, mp = route
    _wire(holder, mp, {7801: const(210, 1300)}, [_act(7801, 3)])
    out = m._execute_garmin_tool(
        "get_power_curve", {"days": 30, "indoor": "all"}, "pc-route-user", holder["g"]
    )
    assert out["current"]["20min"]["watts"] == 210
    bad = m._execute_garmin_tool(
        "get_power_curve", {"indoor": "x"}, "pc-route-user", holder["g"]
    )
    assert "error" in bad
    names = [t["name"] for t in m._GARMIN_TOOLS]
    assert "get_power_curve" in names


def test_chat_tool_budget_is_smaller_than_the_route_budget():
    assert m._POWER_CURVE_CHAT_TIME_BUDGET_S < m._POWER_CURVE_TIME_BUDGET_S
    assert m._POWER_CURVE_TIME_BUDGET_S <= 40  # Hosting cuts proxied requests at 60 s


def test_local_mcp_tool_caches_in_process_and_validates_indoor(monkeypatch):
    import garmin_mcp

    g = FakeGarmin([_act(8101, 3, "virtual_ride")])
    monkeypatch.setattr(garmin_mcp, "client", lambda: g)
    monkeypatch.setattr(gm, "_fit_zip_to_series", lambda b: const(210, 1300))
    garmin_mcp._power_curve_cache.clear()
    out = garmin_mcp.get_power_curve(days=30)
    assert out["current"]["20min"]["watts"] == 210
    assert out["current"]["20min"]["indoor"] is True
    assert out["ftp"]["garmin_ftp_w"] == 200 and out["weight_kg"] == 80.0
    garmin_mcp.get_power_curve(days=30)
    assert g.downloads == ["8101"]
    assert garmin_mcp.get_power_curve(days=30, indoor="outdoor")["current"] == {}
    with pytest.raises(Exception, match="indoor must be one of"):
        garmin_mcp.get_power_curve(indoor="nope")
    garmin_mcp._power_curve_cache.clear()


# ── indoor flag on ride data ─────────────────────────────────────────────────


@pytest.mark.parametrize(
    "type_key,expected",
    [
        ("virtual_ride", True),
        ("indoor_cycling", True),
        ("road_biking", False),
        ("cycling", False),
        ("gravel_cycling", False),
    ],
)
def test_activity_indoor_flag(type_key, expected):
    assert gm._activity_indoor({"activityType": {"typeKey": type_key}}) is expected
    assert gm._activity_indoor({"activityType": None}) is False
    assert gm._activity_indoor({}) is False


def test_recent_rides_carry_the_indoor_flag():
    g = type(
        "G",
        (),
        {
            "get_activities": staticmethod(
                lambda s, n: [
                    _act(1, 1, "virtual_ride"),
                    _act(2, 2, "road_biking"),
                ]
            )
        },
    )()
    rides = m._recent_rides_from_session(g, 5)
    assert {r["activity_id"]: r["indoor"] for r in rides} == {1: True, 2: False}


# ── hardening: dedup default, memory bound, negative cache, rate limits ───────


def _pair(watch_minutes=150, ride_minutes=60):
    """A longer watch-recorded `cycling` ride with no power and a shorter Zwift ride
    with power, overlapping in time."""
    watch = {
        "activityId": 1, "startTimeLocal": "2026-12-01 08:00:00",
        "duration": watch_minutes * 60, "activityType": {"typeKey": "cycling"},
        "distance": 50000, "calories": 1500, "avgPower": None,
    }
    zwift = {
        "activityId": 2, "startTimeLocal": "2026-12-01 08:10:00",
        "duration": ride_minutes * 60, "activityType": {"typeKey": "virtual_ride"},
        "distance": 30000, "calories": 800, "avgPower": 180, "maxPower": 400,
    }
    return watch, zwift


def test_dedup_prefers_the_powered_ride_by_default():
    watch, zwift = _pair()
    assert [a["activityId"] for a in gm._dedup([watch, zwift])] == [2]
    assert [a["activityId"] for a in gm._dedup([zwift, watch])] == [2]


def test_dedup_longest_wins_when_neither_or_both_report_power_and_when_asked():
    watch, zwift = _pair()
    assert gm._dedup([watch, {**zwift, "avgPower": None, "maxPower": None}])[0]["activityId"] == 1
    assert gm._dedup([{**watch, "avgPower": 120}, zwift])[0]["activityId"] == 1
    assert gm._dedup([watch, zwift], prefer_power=False)[0]["activityId"] == 1


def test_dedup_survives_bad_duration_and_start_time():
    watch, zwift = _pair()
    junk = [
        {**watch, "activityId": 3, "duration": "abc"},
        {**watch, "activityId": 4, "duration": None, "startTimeLocal": None},
        {**watch, "activityId": 5, "duration": float("nan")},
        {"activityId": 6},
        zwift,
    ]
    out = gm._dedup(junk)
    assert 2 in [a["activityId"] for a in out]


def test_recent_rides_lists_the_powered_ride_not_the_longer_unpowered_duplicate():
    watch, zwift = _pair()
    g = type("G", (), {"get_activities": staticmethod(lambda s, n: [watch, zwift])})()
    rides = m._recent_rides_from_session(g, 5)
    assert [(r["activity_id"], r["avg_power_w"]) for r in rides] == [(2, 180)]


# B1: bounded memory regardless of timestamps


def test_power_series_rejects_an_implausible_span_without_allocating_it():
    import tracemalloc

    t0 = dt.datetime(2026, 12, 1, 10, 0, tzinfo=dt.timezone.utc)
    recs = [
        {"timestamp": t0, "power": 100},
        {"timestamp": t0 + dt.timedelta(days=30), "power": 100},  # stray bad timestamp
    ]
    tracemalloc.start()
    try:
        with pytest.raises(ValueError, match="implausible"):
            gm._power_series(recs)
        peak = tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()
    assert peak < 1_000_000
    far = [{"timestamp": 0, "power": 1}, {"timestamp": 10**12, "power": 1}]
    with pytest.raises(ValueError, match="implausible"):
        gm._power_series(far)


def test_power_series_still_accepts_a_long_but_plausible_ride():
    recs = [{"timestamp": 0, "power": 100}, {"timestamp": 20 * 3600, "power": 100}]
    assert len(gm._power_series(recs)) == 20 * 3600 + 1


def test_fit_size_cap_is_realistic():
    assert gm._FIT_MAX_BYTES <= 10 * 1024 * 1024


def test_stray_timestamp_in_a_real_fit_is_rejected_and_negative_cached():
    sdk = pytest.importorskip("garmin_fit_sdk")
    if not hasattr(sdk, "Encoder"):
        pytest.skip("this garmin_fit_sdk has no Encoder")
    t0 = dt.datetime(2026, 12, 1, 10, 0, tzinfo=dt.timezone.utc)
    enc = sdk.Encoder()
    enc.on_mesg(
        sdk.Profile["mesg_num"]["FILE_ID"],
        {"type": "activity", "manufacturer": "development", "product": 0, "time_created": t0, "serial_number": 1},
    )
    for sec in (0, 1, 2, 60 * 86400):
        enc.on_mesg(sdk.Profile["mesg_num"]["RECORD"], {"timestamp": t0 + dt.timedelta(seconds=sec), "power": 200})
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("1.fit", enc.close())
    cache, calls = {}, []

    def download(aid):
        calls.append(aid)
        return buf.getvalue()

    kw = dict(today=TODAY, days=90, indoor="all", download=download,
              cache_get=lambda ids: {i: cache[i] for i in ids if i in cache},
              cache_put=cache.__setitem__)
    out = gm.power_curve_report([_act(1, 2)], **kw)
    assert out["rides"]["failed"] == 1 and cache["1"]["failed"] is True
    gm.power_curve_report([_act(1, 2)], **kw)
    assert calls == ["1"]  # not retried


# B2: negative cache


def test_failed_ride_is_negative_cached_until_retry_after(monkeypatch):
    env = Env({1: const(200, 1300)}, monkeypatch)
    env.fail.add("1")
    clock = [1_000_000.0]
    wall = lambda: clock[0]
    out = env.report([_act(1, 2)], wall=wall)
    assert out["rides"]["failed"] == 1 and out["current"] == {}
    assert env.cache["1"]["failed"] is True and env.cache["1"]["failures"] == 1
    env.report([_act(1, 2)], wall=wall)
    assert env.downloads == ["1"]  # skipped while the marker is fresh
    env.fail.clear()
    clock[0] += gm.POWER_CURVE_FAIL_RETRY_S + 1
    out = env.report([_act(1, 2)], wall=wall)
    assert env.downloads == ["1", "1"]
    assert out["current"]["20min"]["watts"] == 200 and out["rides"]["failed"] == 0
    assert "failed" not in env.cache["1"]


def test_repeated_failures_back_off_longer(monkeypatch):
    env = Env({}, monkeypatch)
    env.fail.add("1")
    clock = [0.0]
    wall = lambda: clock[0]
    env.report([_act(1, 2)], wall=wall)
    first = env.cache["1"]["retry_after"] - clock[0]
    clock[0] = env.cache["1"]["retry_after"] + 1
    env.report([_act(1, 2)], wall=wall)
    assert env.cache["1"]["failures"] == 2
    second = env.cache["1"]["retry_after"] - clock[0]
    assert second > first
    assert second <= gm.POWER_CURVE_FAIL_RETRY_MAX_S


def test_known_bad_rides_do_not_use_up_the_new_ride_allowance(monkeypatch):
    env = Env({i: const(100 + i, 1300) for i in (2, 3)}, monkeypatch)
    env.fail.add("1")
    acts = [_act(1, 1), _act(2, 2), _act(3, 3)]
    wall = lambda: 5.0
    env.report(acts, wall=wall, max_new_rides=1)  # ride 1 fails and burns the one slot
    out = env.report(acts, wall=wall, max_new_rides=1)
    assert env.downloads == ["1", "2"]  # 1 skipped (marker), 2 fetched
    assert out["rides"]["failed"] == 1 and out["pending_rides"] == 1
    out = env.report(acts, wall=wall, max_new_rides=1)
    assert env.downloads == ["1", "2", "3"] and out["pending_rides"] == 0


# B3: Garmin rate limiting


class GarminConnectTooManyRequestsError(Exception):
    pass


@pytest.mark.parametrize(
    "exc",
    [GarminConnectTooManyRequestsError("slow down"), RuntimeError("HTTP 429: Too Many Requests")],
)
def test_rate_limit_stops_the_ride_loop_and_is_not_negative_cached(monkeypatch, exc):
    env = Env({i: const(100 + i, 1300) for i in (1, 2, 3, 4)}, monkeypatch)
    real = env.download

    def download(aid):
        if aid == "2":
            env.downloads.append(aid)
            raise exc
        return real(aid)

    out = gm.power_curve_report(
        [_act(i, i) for i in (1, 2, 3, 4)], today=TODAY, days=90, indoor="all",
        download=download, cache_get=env.cache_get, cache_put=env.cache_put,
    )
    assert env.downloads == ["1", "2"]  # 3 and 4 never attempted
    assert out["rate_limited"] is True and out["complete"] is False
    assert out["pending_rides"] == 3 and out["rides"]["failed"] == 0
    assert "2" not in env.cache and "3" not in env.cache
    assert any("rate" in n.lower() for n in out["notes"])


def test_route_caps_uncached_downloads_per_user_per_hour(route):
    client, holder, mp = route
    m._power_curve_downloads.clear()
    mp.setattr(m, "_POWER_CURVE_DOWNLOADS_PER_HOUR", 2)
    series = {7900 + i: const(100 + i, 1300) for i in range(1, 6)}
    _wire(holder, mp, series, [_act(7900 + i, i) for i in range(1, 6)])
    body = client.get("/power-curve").json()
    assert len(holder["g"].downloads) == 2 and body["pending_rides"] == 3
    assert body["throttled"] is True
    body = client.get("/power-curve").json()
    assert len(holder["g"].downloads) == 2  # allowance used up, nothing hammered
    assert body["pending_rides"] == 3 and body["throttled"] is True
    m._power_curve_downloads.clear()


# B4: cache rows are validated


_GOOD = {"v": 1, "has_power": True, "seconds": 9, "best": {"5": {"w": 100.0, "at_s": 0}}}


@pytest.mark.parametrize(
    "raw",
    [
        "[1, 2]", '"x"', "null", '{"v": 1, "has_power": true}',
        '{"v": 1, "has_power": true, "best": []}',
        '{"v": 1, "has_power": true, "best": {"5": {"w": "abc", "at_s": 0}}}',
        '{"v": 1, "has_power": true, "best": {"5": {"w": 1e999, "at_s": 0}}}',
        '{"v": 1, "has_power": true, "best": {"7": {"w": 100, "at_s": 0}}}',
        '{"v": 1, "has_power": true, "best": {"5": {"w": 100}}}',
        '{"v": 1, "failed": true}',
    ],
)
def test_malformed_cache_rows_are_misses_not_errors(raw):
    db.get_db().execute(
        "INSERT OR REPLACE INTO power_curve_cache VALUES (?,?,?,?,?)",
        ("pc-bad", "9", 1, raw, "x"),
    )
    assert db.get_power_curve_cache("pc-bad", ["9"], 1) == {}
    db.put_power_curve_cache("pc-bad", "10", 1, _GOOD)
    assert db.get_power_curve_cache("pc-bad", ["10"], 1) == {"10": _GOOD}
    db.delete_power_curve_cache("pc-bad")


def test_route_recomputes_over_a_corrupt_cache_row(route):
    client, holder, mp = route
    m._power_curve_downloads.clear()
    db.get_db().execute(
        "INSERT OR REPLACE INTO power_curve_cache VALUES (?,?,?,?,?)",
        ("pc-route-user", "8201", gm.POWER_CURVE_CACHE_VERSION, "[1]", "x"),
    )
    _wire(holder, mp, {8201: const(210, 1300)}, [_act(8201, 3)])
    r = client.get("/power-curve")
    assert r.status_code == 200 and r.json()["current"]["20min"]["watts"] == 210
    assert db.get_power_curve_cache("pc-route-user", ["8201"], gm.POWER_CURVE_CACHE_VERSION)["8201"]["has_power"]


def test_validator_accepts_real_results_and_markers():
    assert gm.valid_ride_result(gm.ride_best_efforts(const(200, 1300)))
    assert gm.valid_ride_result(gm.ride_best_efforts([None] * 10))
    assert gm.valid_ride_result({"v": 1, "failed": True, "failures": 2, "retry_after": 5.0})


# B5: small inputs


class _G:
    def __init__(self, ftp=None, weigh=None):
        self._ftp, self._weigh = ftp, weigh

    def get_cycling_ftp(self):
        return self._ftp

    def get_weigh_ins(self, a, b):
        return self._weigh


@pytest.mark.parametrize("ftp", ["abc", -250, 0, "0", float("nan"), float("inf"), [], {}, None])
def test_garmin_ftp_from_rejects_junk(ftp):
    assert gm.garmin_ftp_from(_G({"functionalThresholdPower": ftp})) is None


def test_garmin_ftp_from_accepts_numbers_and_numeric_strings():
    assert gm.garmin_ftp_from(_G({"functionalThresholdPower": 250.4})) == 250
    assert gm.garmin_ftp_from(_G([{"functionalThresholdPower": "240"}])) == 240


@pytest.mark.parametrize("grams", [-5000, 0, "x", float("nan"), None])
def test_weight_from_rejects_junk(grams):
    g = _G(weigh={"dailyWeightSummaries": [{"summaryDate": "2026-12-01", "latestWeight": {"weight": grams}}]})
    assert gm.latest_weight_kg_from(g, TODAY) is None


def test_report_survives_a_bad_activity_in_the_list(monkeypatch):
    env = Env({1: const(200, 1300)}, monkeypatch)
    bad = _act(2, 3)
    bad["duration"] = "oops"
    bad["startTimeLocal"] = None
    out = env.report([_act(1, 2), bad, {"activityId": 9}])
    assert out["current"]["20min"]["watts"] == 200


# A1: the hosted MCP tool


def test_hosted_mcp_power_curve_tool(route):
    client, holder, mp = route
    m._power_curve_downloads.clear()
    mp.setattr(m, "_mcp_user", lambda ctx: "pc-route-user")
    _wire(holder, mp, {8301: const(210, 1300)}, [_act(8301, 3, "virtual_ride")])
    out = m.get_power_curve(object(), days=30)
    assert out["current"]["20min"]["watts"] == 210 and out["current"]["20min"]["indoor"] is True
    assert m.get_power_curve(object(), days=30, indoor="outdoor")["current"] == {}
    assert "error" in m.get_power_curve(object(), indoor="nope")
    assert m.get_power_curve(object(), days=1)["window"]["days"] == gm.POWER_CURVE_MIN_DAYS
    assert m.get_power_curve(object(), days=9999)["window"]["days"] == gm.POWER_CURVE_MAX_DAYS


@pytest.mark.parametrize(
    "msg,expected",
    [("HTTP 429", True), ("Too Many Requests", True), ("activity 14290 not found", False), ("500 error", False)],
)
def test_rate_limit_detection_matches_429_as_a_whole_word(msg, expected):
    assert gm.is_rate_limit_error(RuntimeError(msg)) is expected
    wrapped = RuntimeError("download failed")
    wrapped.__cause__ = RuntimeError(msg)
    assert gm.is_rate_limit_error(wrapped) is expected
