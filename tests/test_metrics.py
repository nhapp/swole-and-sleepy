import json
import os
from datetime import date, timedelta

from swole import crypto, metrics
from swole.demo import synth

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CFG = json.load(open(os.path.join(ROOT, "config.json")))
TODAY = date(2026, 10, 22)


def test_crypto_roundtrip():
    obj = {"a": [1, 2, 3], "b": "ü"}
    assert crypto.decrypt(crypto.encrypt(obj, "pw"), "pw") == obj


def test_crypto_wrong_passphrase_fails():
    env = crypto.encrypt({"x": 1}, "right")
    try:
        crypto.decrypt(env, "wrong")
    except Exception:
        return
    raise AssertionError("decrypt with wrong passphrase should fail")


def test_dedupe_prefers_garmin():
    g = {"id": "garmin:1", "source": "garmin", "start_utc": "2026-10-20T11:00:00+00:00", "duration_s": 3600}
    s_dup = dict(g, id="strava:9", source="strava", start_utc="2026-10-20T11:00:30+00:00")
    s_own = dict(g, id="strava:10", source="strava", start_utc="2026-10-20T18:00:00+00:00")
    ids = [a["id"] for a in metrics.dedupe_activities([s_dup, g, s_own])]
    assert ids == ["garmin:1", "strava:10"]


def test_trimp_increases_with_intensity():
    easy, _ = metrics.activity_load({"duration_s": 3600, "avg_hr": 130}, 185, 50, "male")
    hard, m = metrics.activity_load({"duration_s": 3600, "avg_hr": 165}, 185, 50, "male")
    assert m == "trimp" and hard > easy * 1.5


def test_calibrating_without_history():
    days = {(TODAY - timedelta(days=i)).isoformat(): {"hrv": 60, "rhr": 50, "sleep_s": 27000} for i in range(5)}
    rec = metrics.recovery(days, CFG, TODAY)
    assert rec["today"]["calibrating"] and rec["today"]["score"] is None


def test_stress_block_is_detected():
    raw = synth(TODAY, tz=CFG['timezone'])
    for i in range(7):  # a hard week: HRV down, resting HR up, every night
        raw["days"][(TODAY - timedelta(days=i)).isoformat()].update({"hrv": 42, "rhr": 59})
    out = metrics.compute(raw, CFG, TODAY)
    rec, tr = out["recovery"], out["training"]
    assert rec["today"]["status"] in ("moderate", "low")
    assert tr["today"]["acwr"] > 1.0
    titles = {f["title"] for f in rec["flags"]}
    assert "HRV below normal range" in titles or "Resting HR elevated" in titles
    # Mirrored Strava copies of Garmin runs must not double the load.
    assert all(a["source"] == "garmin" or a["sport"] == "Cycling" for a in tr["recent"])


def test_body_trend_and_rate():
    out = metrics.compute(synth(TODAY, tz=CFG['timezone']), CFG, TODAY)
    t = out["body"]["today"]
    assert -0.6 < t["rate_kg_wk"] < 0  # synthetic loss is ~0.25 kg/wk
    assert t["trend"] is not None and t["fat_change_kg"] < 0


def test_baseline_steady_state_scores_near_70():
    days = {(TODAY - timedelta(days=i)).isoformat(): {"hrv": 60 + (i % 3) - 1, "rhr": 50 + (i % 2), "sleep_s": 27000}
            for i in range(70)}
    rec = metrics.recovery(days, CFG, TODAY)
    assert 55 <= rec["today"]["score"] <= 85 and rec["today"]["status"] in ("good", "moderate")


def _ms(d: date, hhmm: str, tz=CFG["timezone"]):
    from datetime import datetime, time
    from zoneinfo import ZoneInfo
    return int(datetime.combine(d, time.fromisoformat(hhmm), ZoneInfo(tz)).timestamp() * 1000)


def test_sleep_proxy_uses_watch_off_and_on():
    wake = TODAY
    prev = wake - timedelta(days=1)
    days = {
        # Evening: short shower gap at 19:00 must be ignored; watch off at 22:30.
        prev.isoformat(): {"wear": [[_ms(prev, "06:40"), _ms(prev, "19:00")], [_ms(prev, "19:20"), _ms(prev, "22:30")]]},
        # Morning: first reading at 06:50.
        wake.isoformat(): {"wear": [[_ms(wake, "06:50"), _ms(wake, "12:00")]]},
    }
    p = metrics.sleep_proxy(days, wake, CFG)
    assert (p["off"], p["on"], p["asleep"], p["wake"]) == ("22:30", "06:50", "23:15", "06:45")
    assert p["sleep_s"] == (7 * 60 + 30) * 60


def test_sleep_proxy_handles_bedtime_after_midnight():
    wake = TODAY
    prev = wake - timedelta(days=1)
    days = {
        prev.isoformat(): {"wear": [[_ms(prev, "07:00"), _ms(prev, "23:59")]]},
        wake.isoformat(): {"wear": [[_ms(wake, "00:00"), _ms(wake, "00:40")], [_ms(wake, "07:30"), _ms(wake, "09:00")]]},
    }
    p = metrics.sleep_proxy(days, wake, CFG)
    assert (p["asleep"], p["wake"]) == ("01:25", "07:25")


def test_sleep_proxy_none_when_worn_overnight():
    wake = TODAY
    prev = wake - timedelta(days=1)
    days = {prev.isoformat(): {"wear": [[_ms(prev, "07:00"), _ms(prev, "23:59")]]},
            wake.isoformat(): {"wear": [[_ms(wake, "00:00"), _ms(wake, "09:00")]]}}
    assert metrics.sleep_proxy(days, wake, CFG) is None


def test_auto_sleep_source_prefers_garmin_then_proxy():
    wake = TODAY
    prev = wake - timedelta(days=1)
    days = {
        prev.isoformat(): {"wear": [[_ms(prev, "06:40"), _ms(prev, "22:30")]]},
        wake.isoformat(): {"wear": [[_ms(wake, "06:50"), _ms(wake, "12:00")]]},
    }
    s = metrics.recovery(days, CFG, TODAY)["series"][-1]
    assert s["sleep_src"] == "proxy" and s["sleep_h"] == 7.5
    days[wake.isoformat()]["sleep_s"] = 6 * 3600
    s = metrics.recovery(days, CFG, TODAY)["series"][-1]
    assert s["sleep_src"] == "garmin" and s["sleep_h"] == 6.0


def test_swims_and_lifts_use_garmin_load_not_wrist_hr():
    swim = {"sport": "Lap Swimming", "duration_s": 2700, "avg_hr": 95, "device_load": 70}
    lift = {"sport": "Strength Training", "duration_s": 2400, "avg_hr": 100}
    assert metrics.category(swim) == "swim" and metrics.category(lift) == "lift"
    assert metrics.activity_load(swim, 169, 52, CFG, "swim") == (70.0, "garmin")
    load, how = metrics.activity_load(lift, 169, 52, CFG, "lift")
    assert how == "duration" and load == 40 * 1.2


def test_long_run_and_max_hr_estimate():
    assert metrics.category({"sport": "Running", "duration_s": 95 * 60}) == "long_run"
    assert metrics.category({"sport": "Running", "duration_s": 45 * 60}) == "run"
    assert metrics.max_hr({"age": 56}) == 169 and metrics.max_hr({"age": 56, "max_hr": 175}) == 175


def test_targets_flex_by_day_type_protein_fixed():
    rest = metrics.targets_for([], CFG)
    long_day = metrics.targets_for(["lift", "long_run"], CFG)
    assert rest["kcal"] == 2100 and rest["carbs_g"] == 210
    assert long_day["kcal"] == 2750 and long_day["carbs_g"] == 370
    assert rest["protein_g"] == long_day["protein_g"] == 150


def test_nutrition_balance_and_protein_flag():
    days, food = {}, {}
    for i in range(1, 8):
        ds = (TODAY - timedelta(days=i)).isoformat()
        days[ds] = {"kcal_total": 2600}
        food[ds] = {"kcal": 2100, "protein_g": 110, "carbs_g": 250, "fat_g": 70}
    nu = metrics.nutrition(food, days, {}, CFG, TODAY)
    assert nu["today"]["balance7"] == -500 and nu["today"]["implied_lb_wk"] == -1.0
    assert "Protein under target" in {f["title"] for f in nu["flags"]}
    assert nu["today"]["so_far"]["balance"] is None  # today is incomplete


def test_body_fat_goal_implies_target_weight():
    out = metrics.compute(synth(TODAY, tz=CFG['timezone']), CFG, TODAY)
    t = out["body"]["today"]
    g = t["goal"]
    lean = out["body"]["series"][-1]["lean_trend"]
    assert g["fat_pct"] == 17.5 and abs(g["weight_kg"] - lean / 0.825) < 0.1
    assert t["ma7"] is not None


def test_mfp_csv_sums_meals_per_day(tmp_path):
    from swole.nutrition import parse_mfp_csv
    p = tmp_path / "mfp.csv"
    p.write_text("Date,Meal,Calories,Fat (g),Carbohydrates (g),Protein (g)\n"
                 "2026-11-12,Breakfast,500,15,60,30\n2026-11-12,Dinner,\"1,200\",40,110,70\n"
                 "11/13/2026,Lunch,700,20,80,45\n")
    days = parse_mfp_csv(str(p))
    assert days["2026-11-12"]["kcal"] == 1700 and days["2026-11-12"]["protein_g"] == 100
    assert days["2026-11-13"]["fat_g"] == 20


def test_garmin_row_finder_tolerates_nesting():
    from swole.garmin import _find, _rows, wear_segments
    resp = {"data": [{"calendarDate": "2026-11-12", "values": {"restingHeartRate": 52}},
                     {"calendarDate": "2026-11-13", "restingHeartRate": 51}]}
    rows = _rows(resp)
    assert sorted(r["calendarDate"] for r in rows) == ["2026-11-12", "2026-11-13"]
    assert {_find(r, "restingHeartRate") for r in rows} == {51, 52}
    hr = {"heartRateValues": [[0, 60], [120_000, 61], [240_000, None], [3_000_000, 58]]}
    assert wear_segments(hr) == [[0, 120_000], [3_000_000, 3_000_000]]


def test_paced_client_spaces_calls_and_waits_out_429():
    from garmin_personal_api import HttpError
    from swole.garmin import MIN_INTERVAL_S, PacedClient

    now = [0.0]
    slept = []

    def sleep(s):
        slept.append(round(s, 2))
        now[0] += s

    class Fake:
        calls = 0

        def get_daily_heart_rate(self, d):
            Fake.calls += 1
            if Fake.calls == 2:
                raise HttpError(status_code=429, method="GET", url="u",
                                response_text='{"count":101,"limit":100,"retryInSeconds":50}')
            return {"ok": d}

    c = PacedClient(Fake(), sleep=sleep, clock=lambda: now[0])
    assert c.get_daily_heart_rate(1) == {"ok": 1}
    assert c.get_daily_heart_rate(2) == {"ok": 2}  # 429 on first try, then succeeds
    assert slept == [MIN_INTERVAL_S, 52.0]


def test_wear_backfill_resumes_after_interruption():
    from swole.run import wear_days
    cfg = dict(CFG, fetch={"lookback_days": 10, "wear_backfill_days": 90})
    # 60 old days already fetched (days 90..31 ago); the rest never were.
    raw = {"days": {(TODAY - timedelta(days=i)).isoformat(): {"wear": []} for i in range(31, 91)}}
    days = wear_days(raw, cfg, TODAY)
    assert days[0] == TODAY - timedelta(days=30) and days[-1] == TODAY and len(days) == 31
    # Fully fetched history: only the recent lookback window is re-pulled.
    raw = {"days": {(TODAY - timedelta(days=i)).isoformat(): {"wear": []} for i in range(0, 91)}}
    assert len(wear_days(raw, cfg, TODAY)) == 11


def test_garmin_daily_summary_v2_shape():
    from swole.garmin import SUMMARY_FIELDS, _find, _rows
    resp = {"data": [{"calendarDate": "2026-11-14", "movement": {"steps": 9000},
                      "calories": {"burnedResting": 1600, "burnedActive": 700, "burnedTotal": 2300},
                      "heartRate": {"minValue": 48, "maxValue": 150, "restingValue": 52}}]}
    row = _rows(resp)[0]
    got = {k: _find(row, *names) for k, names in SUMMARY_FIELDS.items()}
    assert got["rhr"] == 52 and got["kcal_total"] == 2300 and got["kcal_active"] == 700 and got["kcal_bmr"] == 1600
    assert got["steps"] == 9000


def test_backfill_reruns_for_mostly_missing_field():
    from swole.run import _mostly_missing
    cfg = dict(CFG, fetch={"backfill_days": 180, "lookback_days": 10, "wear_backfill_days": 90})
    days = {(TODAY - timedelta(days=i)).isoformat(): {"steps": 1} for i in range(1, 181)}
    assert _mostly_missing(days, ("rhr", "steps"), cfg, TODAY)
    for v in days.values():
        v["rhr"] = 50
    assert not _mostly_missing(days, ("rhr", "steps"), cfg, TODAY)


def test_garmin_food_log_calories_only():
    from swole.garmin import food_day
    resp = {"dailyNutritionGoals": {"calories": 2350}, "dailyNutritionContent": {"calories": 1840, "caloriesPercentage": 78.3},
            "mealDetails": [], "loggedFoodsWithServingSizes": []}
    assert food_day(resp) == {"kcal": 1840, "source": "garmin-mfp"}
    assert food_day({"dailyNutritionContent": {"calories": 0}}) is None
    with_macros = {"dailyNutritionContent": {"calories": 2000, "protein": 140.4, "carbohydrates": 230, "fat": 70}}
    assert food_day(with_macros) == {"kcal": 2000, "protein_g": 140, "carbs_g": 230, "fat_g": 70, "source": "garmin-mfp"}


def test_nutrition_without_protein_skips_protein_flag():
    days, food = {}, {}
    for i in range(1, 8):
        ds = (TODAY - timedelta(days=i)).isoformat()
        days[ds] = {"kcal_total": 2500}
        food[ds] = {"kcal": 2200, "source": "garmin-mfp"}
    nu = metrics.nutrition(food, days, {}, CFG, TODAY)
    assert nu["today"]["balance7"] == -300 and nu["today"]["protein_pct7"] is None
    assert "Protein under target" not in {f["title"] for f in nu["flags"]}


def test_new_source_gets_its_own_backfill():
    from swole.run import _window
    cfg = dict(CFG, fetch={"backfill_days": 180, "lookback_days": 10, "wear_backfill_days": 90})
    raw = {"activities": {"garmin:1": {"source": "garmin", "date": (TODAY - timedelta(days=90)).isoformat()}}}
    assert _window("activities", raw, cfg, TODAY, "garmin") == TODAY - timedelta(days=10)
    assert _window("activities", raw, cfg, TODAY, "strava") == TODAY - timedelta(days=180)


def test_source_with_only_recent_records_is_backfilled():
    from swole.run import _window
    cfg = dict(CFG, fetch={"backfill_days": 180, "lookback_days": 10, "wear_backfill_days": 90})
    recent = (TODAY - timedelta(days=3)).isoformat()
    old = (TODAY - timedelta(days=120)).isoformat()
    raw = {"activities": {"strava:1": {"source": "strava", "date": recent}, "garmin:1": {"source": "garmin", "date": old}}}
    assert _window("activities", raw, cfg, TODAY, "strava") == TODAY - timedelta(days=180)
    assert _window("activities", raw, cfg, TODAY, "garmin") == TODAY - timedelta(days=10)


def test_every_day_has_a_call_and_today_matches_guidance():
    raw = synth(TODAY, tz=CFG["timezone"])
    out = metrics.compute(raw, CFG, TODAY)
    calls = out["calls"]
    assert len(calls) == metrics.SERIES_DAYS and calls[-1]["date"] == TODAY.isoformat()
    assert all({"status", "headline", "detail", "score", "flags"} <= set(c) for c in calls)
    assert calls[-1]["headline"] == out["guidance"]["headline"]
    assert "flags" not in out["recovery"]["series"][-1]  # details live in calls only


def _act(src, start, mins, sport, ext=""):
    return {"id": f"{src}:{start}", "source": src, "start_utc": f"2026-11-14T{start}:00+00:00", "date": "2026-11-14",
            "duration_s": mins * 60, "sport": sport, "external_id": ext, "distance_m": 0}


def test_dedupe_ignores_duration_mismatch_for_same_start():
    # Pool swim: Garmin moving time 45 min, Strava counts rests and says 62 min.
    acts = [_act("garmin", "11:00", 45, "Lap Swimming"), _act("strava", "11:00", 62, "Swim")]
    assert [a["source"] for a in metrics.dedupe_activities(acts)] == ["garmin"]


def test_dedupe_uses_garmin_tag_or_same_sport_within_15_minutes():
    g = _act("garmin", "11:00", 60, "Hiking")
    tagged = _act("strava", "11:09", 40, "Walk", ext="garmin_ping_123")
    same_sport = _act("strava", "11:10", 45, "Hike")
    assert [a["source"] for a in metrics.dedupe_activities([g, tagged])] == ["garmin"]
    assert [a["source"] for a in metrics.dedupe_activities([g, same_sport])] == ["garmin"]


def test_dedupe_keeps_strava_only_sessions():
    run = _act("garmin", "11:00", 50, "Running")
    lift_later = _act("strava", "11:08", 45, "WeightTraining", ext="caliber-xyz")  # different sport, not from Garmin
    lift_other_day = _act("strava", "18:30", 45, "WeightTraining")
    kept = metrics.dedupe_activities([run, lift_later, lift_other_day])
    assert sorted(a["id"] for a in kept) == sorted([run["id"], lift_later["id"], lift_other_day["id"]])
    assert "2 Strava-only kept" in metrics.dedupe_report([run, lift_later, lift_other_day])


def test_one_bad_garmin_day_does_not_fail_the_run():
    from garmin_personal_api import HttpError
    from swole import garmin

    class Fake:
        def get_daily_food_logs(self, d):
            if d.day == 13:
                raise HttpError(status_code=500, method="GET", url="u", response_text="{}")
            return {"dailyNutritionContent": {"calories": 2000}}

    skipped = []
    days = [date(2026, 11, 12), date(2026, 11, 13), date(2026, 11, 14)]
    out = list(garmin.fetch_food(Fake(), days, skipped))
    assert out[1] == ("2026-11-13", garmin.SKIPPED) and out[2][1]["kcal"] == 2000
    assert skipped == ["2026-11-13 HTTP 500"]


def test_auth_errors_still_fail():
    from garmin_personal_api import HttpError
    from swole import garmin

    class Fake:
        def get_daily_heart_rate(self, d):
            raise HttpError(status_code=401, method="GET", url="u", response_text="")

    try:
        list(garmin.fetch_wear(Fake(), [date(2026, 11, 13)], []))
    except HttpError:
        return
    raise AssertionError("401 should not be swallowed")


def test_swim_counts_total_time_and_scores_by_training_effect():
    swim = {"id": "garmin:1", "source": "garmin", "date": TODAY.isoformat(), "start_utc": f"{TODAY.isoformat()}T15:00:00+00:00",
            "sport": "Lap Swimming", "duration_s": 50 * 60, "elapsed_s": 70 * 60, "distance_m": 2500,
            "avg_hr": 110, "device_load": None, "aerobic_te": 3.0}
    tr = metrics.training([swim], {}, CFG, TODAY)
    s = tr["recent"][0]
    assert s["duration_s"] == 70 * 60 and s["moving_s"] == 50 * 60
    assert s["load_method"] == "swim-te" and s["load"] == 126.0   # 70 min x (1.0 + 0.4 x 2)
    run = dict(swim, id="garmin:2", sport="Running", duration_s=50 * 60, elapsed_s=52 * 60, avg_hr=150, aerobic_te=None)
    run_load = metrics.training([run], {}, CFG, TODAY)["recent"][0]["load"]
    assert 0.7 < s["load"] / run_load < 1.6  # a solid swim now weighs like a comparable run


def test_swim_without_training_effect_uses_default():
    swim = {"duration_s": 3000, "elapsed_s": 4200, "sport": "Swim", "aerobic_te": None}
    load, how = metrics.activity_load(dict(swim, duration_s=4200), 169, 52, CFG, "swim")
    assert how == "swim" and round(load) == 126


def test_body_latest_is_most_recent_reading_with_time():
    ms = [{"id": "a", "ts": 1765200000, "date": "2026-12-08", "weight_kg": 76.0, "fat_pct": 20.4},
          {"id": "b", "ts": 1765203600, "date": "2026-12-08", "weight_kg": 75.8, "fat_pct": 20.2}]
    b = metrics.body(ms, CFG, date(2026, 12, 8))
    assert b["today"]["latest"] == {"ts": 1765203600, "date": "2026-12-08", "weight": 75.8, "fat_pct": 20.2}
    assert b["today"]["weight"] == 76.0  # the trend still uses the first (morning) reading of the day


def _night(worn: bool):
    """A night Garmin logged as 23:00-06:30, with the watch either on the wrist or on the nightstand."""
    wake, prev = TODAY, TODAY - timedelta(days=1)
    start, end = _ms(prev, "23:00"), _ms(wake, "06:30")
    if worn:
        wear = {prev.isoformat(): [[_ms(prev, "07:00"), _ms(prev, "23:59")]],
                wake.isoformat(): [[_ms(wake, "00:00"), _ms(wake, "12:00")]]}
    else:
        wear = {prev.isoformat(): [[_ms(prev, "07:00"), _ms(prev, "22:15")]],
                wake.isoformat(): [[_ms(wake, "06:50"), _ms(wake, "12:00")]]}
    days = {d: {"wear": w} for d, w in wear.items()}
    days[wake.isoformat()].update({"sleep_s": 7 * 3600, "sleep_start_ts": start, "sleep_end_ts": end,
                                   "sleep_deep_s": 4500, "sleep_light_s": 14400, "sleep_rem_s": 6300,
                                   "sleep_awake_s": 1800, "sleep_score": 81})
    return days


def test_worn_night_uses_garmin_sleep_with_stages():
    s = metrics.recovery(_night(worn=True), CFG, TODAY)["series"][-1]
    assert s["worn_overnight"] is True and s["sleep_src"] == "garmin" and s["sleep_h"] == 7.0
    g = s["garmin_sleep"]
    assert (g["asleep"], g["wake"], g["deep_min"], g["rem_min"]) == ("23:00", "06:30", 75, 105)


def test_nightstand_night_ignores_garmin_sleep():
    s = metrics.recovery(_night(worn=False), CFG, TODAY)["series"][-1]
    assert s["worn_overnight"] is False and s["sleep_src"] == "proxy"
    assert s["proxy"]["asleep"] == "23:00" and s["garmin_sleep"] is None


def test_garmin_sign_in_retries_server_errors():
    from garmin_personal_api import HttpError
    from swole import garmin
    calls, waits = [], []

    class Auth:
        def __init__(self, **kw): pass
        def __enter__(self): return self
        def __exit__(self, *a): pass
        def obtain_token(self, key):
            calls.append(key)
            if len(calls) < 3:
                raise HttpError(status_code=504, method="POST", url="u", response_text="<html>")
            return type("T", (), {"access_token": "x.y.z"})()

    real = garmin.PersonalApiAuthenticator
    garmin.PersonalApiAuthenticator = Auth
    try:
        garmin.connect("k", sleep=waits.append)
    finally:
        garmin.PersonalApiAuthenticator = real
    assert len(calls) == 3 and waits == [15, 30]


def test_rating_from_strava_copy_scores_the_garmin_swim():
    g = {"id": "garmin:1", "source": "garmin", "date": TODAY.isoformat(), "start_utc": f"{TODAY.isoformat()}T13:24:00+00:00",
         "sport": "Lap Swimming", "duration_s": 4107, "elapsed_s": 4127, "distance_m": 4250, "avg_hr": 123,
         "device_load": None, "aerobic_te": 2.4, "anaerobic_te": 1.8}
    s = dict(g, id="strava:9", source="strava", sport="Swim", start_utc=f"{TODAY.isoformat()}T13:24:20+00:00", rpe=8)
    rec = metrics.training([g, s], {}, CFG, TODAY)["recent"]
    assert len(rec) == 1 and rec[0]["source"] == "garmin" and rec[0]["rpe"] == 8
    assert rec[0]["load_method"] == "rpe" and round(rec[0]["load"]) == round(4127 / 60 * 8 * 0.36)


def test_unrated_swim_gets_floor_and_anaerobic_credit():
    swim = {"duration_s": 70 * 60, "sport": "Swim", "aerobic_te": 2.2, "anaerobic_te": 2.0}
    load, how = metrics.activity_load(swim, 169, 52, CFG, "swim")
    # TE floored to 3.0 -> 1.8/min, plus 0.25 x 2.0 anaerobic -> 2.3/min
    assert how == "swim-te" and round(load) == 161


def test_runaway_lift_timer_is_capped_by_sets():
    from swole.strava import count_sets
    desc = ("• Dumbbell Split Squat (2 sets)\n• Dumbbell Bench Press (3 sets)\n• Dumbbell Row (3 sets)\n"
            "• Dumbbell Shoulder Press (3 sets)\n• Dumbbell Kickback (3 sets)\n• Dumbbell Hip Thrust (1 set)\n"
            "• Dumbbell Lateral Raise (2 sets)\n• Dumbbell Seated Curl (3 sets)\n• Wood Chopper (Standing) (3 sets)")
    assert count_sets(desc) == 23
    lift = {"id": "strava:5", "source": "strava", "date": TODAY.isoformat(), "start_utc": f"{TODAY.isoformat()}T18:19:00+00:00",
            "sport": "WeightTraining", "duration_s": 17042, "distance_m": 0, "sets": 23}
    r = metrics.training([lift], {}, CFG, TODAY)["recent"][0]
    assert r["capped"] and r["duration_s"] == 23 * 240 and r["load"] == round(92 * 1.2, 1)


def test_brief_source_outage_does_not_fail_the_run(monkeypatch=None):
    import os, sys, tempfile, shutil
    from datetime import datetime, timezone
    from swole import run, crypto
    os.environ["SWOLE_PASSPHRASE"] = "pw"
    os.environ["GARMIN_PERSONAL_API_KEY"] = "k"
    tmp = tempfile.mkdtemp()
    paths = (run.TOKENS_PATH, run.DATA_PATH, run.STATUS_PATH, run.garmin.connect, sys.argv)
    run.TOKENS_PATH, run.DATA_PATH, run.STATUS_PATH = tmp + "/t", tmp + "/d", tmp + "/s"

    def down(key):
        raise RuntimeError("HTTP 500 from Garmin")
    run.garmin.connect = down
    sys.argv = ["run"]
    try:
        recent = datetime.now(timezone.utc).isoformat()
        crypto.write_file(run.DATA_PATH, {"meta": {"sources": {"garmin": {"ok": True, "last_success": recent}}}}, "pw")
        assert run.main() == 0          # synced 0 h ago: no alert
        crypto.write_file(run.DATA_PATH, {"meta": {"sources": {"garmin": {"ok": True, "last_success": "2026-01-01T00:00:00+00:00"}}}}, "pw")
        assert run.main() == 2          # long outage: alert
    finally:
        run.TOKENS_PATH, run.DATA_PATH, run.STATUS_PATH, run.garmin.connect, sys.argv = paths
        shutil.rmtree(tmp)


def _peloton(day=TODAY, start="15:04", kj=493.3):
    return {"id": "strava:21421584938", "source": "strava", "date": day.isoformat(),
            "start_utc": f"{day.isoformat()}T{start}:00+00:00", "sport": "Ride", "name": "60 min Power Zone Ride",
            "duration_s": 3600, "elapsed_s": 3600, "distance_m": 29648, "avg_hr": None, "kj": kj, "trainer": True,
            "external_id": ""}


def test_peloton_ride_scored_by_work_or_rating():
    r = metrics.training([_peloton()], {}, CFG, TODAY)["recent"][0]
    assert r["cat"] == "cycle" and r["load_method"] == "work" and r["load"] == round(493.3 * 0.2, 1)
    rated = metrics.training([dict(_peloton(), rpe=7)], {}, CFG, TODAY)["recent"][0]
    assert rated["load_method"] == "rpe" and round(rated["load"]) == round(60 * 7 * 0.36)


def test_ride_calories_added_only_when_watch_was_off():
    from datetime import datetime, timezone
    ride = _peloton()
    t0 = int(datetime.fromisoformat(ride["start_utc"]).timestamp() * 1000)
    day, prev = TODAY.isoformat(), (TODAY - timedelta(days=1)).isoformat()
    off = {prev: {"wear": []}, day: {"wear": [[t0 - 7_200_000, t0 - 600_000]], "kcal_total": 2400}}
    on = {prev: {"wear": []}, day: {"wear": [[t0 - 7_200_000, t0 + 3_600_000]], "kcal_total": 2400}}
    assert metrics.unrecorded_burn([ride], off) == {day: 493.3}
    assert metrics.unrecorded_burn([ride], on) == {}
    assert metrics.unrecorded_burn([ride], {}) == {}  # no wear data: don't guess


# --- Strava API host move -------------------------------------------------------------------

class _Resp:
    def __init__(self, code, body):
        self.status_code, self._body = code, body

    def json(self):
        return self._body


def test_strava_stays_on_old_host_until_new_one_answers():
    from swole import strava
    import requests

    def down(url, **kw):
        raise requests.ConnectionError("no such host")

    tok = {"access_token": "x"}
    assert strava.pick_api(tok, get=down) == strava.OLD_API
    assert strava.API == strava.OLD_API and "new_api_since" not in tok
    # Host up but not serving the API yet (e.g. a placeholder page) also stays put.
    assert strava.pick_api(tok, get=lambda u, **kw: _Resp(404, {"message": "Not Found"})) == strava.OLD_API


def test_strava_switches_to_new_host_and_remembers_when():
    from swole import strava

    seen = []

    def live_with_path(url, **kw):
        seen.append(url)
        return _Resp(200, {"id": 1}) if url == f"{strava.NEW_HOST}/api/v3/athlete" else _Resp(404, {})

    tok = {"access_token": "x"}
    assert strava.pick_api(tok, get=live_with_path) == f"{strava.NEW_HOST}/api/v3"
    assert strava.API == f"{strava.NEW_HOST}/api/v3"
    since = tok["new_api_since"]
    strava.pick_api(tok, get=live_with_path)
    assert tok["new_api_since"] == since  # first-seen time is kept
    # If the new host later stops answering, fall back to the old one.
    assert strava.pick_api(tok, get=lambda u, **kw: _Resp(503, {})) == strava.OLD_API
    strava.API = strava.OLD_API


def test_body_outliers_flags_a_bad_weigh_in():
    from datetime import date
    from swole import metrics
    today = date(2026, 12, 23)
    ms = [{"date": f"2026-12-{d:02d}", "ts": d, "weight_kg": 75.0 + 0.1 * (d % 3)} for d in range(5, 23)]
    ms.append({"date": "2026-12-17", "ts": 99, "weight_kg": 82.0})
    off = metrics.body_outliers(ms, today)
    assert [m["ts"] for m in off] == [99]
    assert "2026-12-17 (1 of 2 that day)" in metrics.body_outlier_report(ms, today)
