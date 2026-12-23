"""The assumptions. Raw normalized data in, derived health signals out.

Everything the dashboard shows is computed here so the logic lives in one tested
place; every tunable number comes from config.json.
"""

import math
import statistics
from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfo

SERIES_DAYS = 120


def _d(s: str) -> date:
    return date.fromisoformat(s)


def _mean(xs):
    xs = [x for x in xs if x is not None]
    return sum(xs) / len(xs) if xs else None


def _clamp(x, lo=0.0, hi=100.0):
    return max(lo, min(hi, x))


def _r(x, n=1):
    return None if x is None else round(x, n)


def _daterange(start: date, end: date):
    for i in range((end - start).days + 1):
        yield start + timedelta(days=i)


# ---------------------------------------------------------------------------
# Recovery / readiness
# ---------------------------------------------------------------------------


def _baseline(values: list[float], min_n: int, log: bool):
    vals = [math.log(v) if log else v for v in values if v]
    if len(vals) < min_n:
        return None
    return statistics.fmean(vals), statistics.stdev(vals) or 1e-6


def _merged_wear(days: dict, dates: list[date], max_gap_ms: int = 10 * 60 * 1000):
    """Wear segments across several days, merging pieces split at midnight. None if any day is missing."""
    segs = []
    for d in dates:
        w = days.get(d.isoformat(), {}).get("wear")
        if w is None:
            return None
        segs.extend(w)
    merged: list[list[int]] = []
    for a, b in sorted(segs):
        if merged and a - merged[-1][1] <= max_gap_ms:
            merged[-1][1] = max(merged[-1][1], b)
        else:
            merged.append([a, b])
    return merged


def sleep_proxy(days: dict, wake_date: date, cfg: dict) -> dict | None:
    """Sleep estimated from when the watch comes off at night and goes back on in the morning.

    The night is the longest no-wear gap that starts and ends inside the night window
    (default 18:00 the evening before -> 14:00 on the wake date). Asleep = watch off +
    `asleep_after_off_min`; awake = first reading back on - `awake_before_on_min`.
    """
    sp = cfg["recovery"]["sleep_proxy"]
    tz = ZoneInfo(cfg["timezone"])
    segs = _merged_wear(days, [wake_date - timedelta(days=1), wake_date])
    if not segs:
        return None
    to_ms = lambda dt: int(dt.timestamp() * 1000)
    w0 = to_ms(datetime.combine(wake_date - timedelta(days=1), time.fromisoformat(sp["night_window"][0]), tz))
    w1 = to_ms(datetime.combine(wake_date, time.fromisoformat(sp["night_window"][1]), tz))
    gaps = [(a[1], b[0]) for a, b in zip(segs, segs[1:]) if w0 <= a[1] and b[0] <= w1]
    gaps = [g for g in gaps if g[1] - g[0] >= sp["min_gap_hours"] * 3600 * 1000]
    if not gaps:
        return None
    off, on = max(gaps, key=lambda g: g[1] - g[0])
    asleep = off + sp["asleep_after_off_min"] * 60 * 1000
    wake = on - sp["awake_before_on_min"] * 60 * 1000
    hhmm = lambda ms: datetime.fromtimestamp(ms / 1000, tz).strftime("%H:%M")
    return {"sleep_s": max(0, (wake - asleep) // 1000), "off": hhmm(off), "on": hhmm(on),
            "asleep": hhmm(asleep), "wake": hhmm(wake)}


def _ms(ts) -> int:
    """Garmin timestamps arrive in milliseconds; accept seconds too."""
    return int(ts if ts > 1e11 else ts * 1000)


def worn_overnight(days: dict, wake_date: date, cfg: dict) -> bool | None:
    """Was the watch on the wrist during Garmin's recorded sleep? True when heart-rate samples cover at
    least 75% of the sleep window; None when there's no Garmin sleep window or wear data to judge by."""
    rec = days.get(wake_date.isoformat(), {})
    if not rec.get("sleep_start_ts") or not rec.get("sleep_end_ts"):
        return None
    start, end = _ms(rec["sleep_start_ts"]), _ms(rec["sleep_end_ts"])
    segs = _merged_wear(days, [wake_date - timedelta(days=1), wake_date])
    if segs is None or end <= start:
        return None
    covered = sum(max(0, min(b, end) - max(a, start)) for a, b in segs)
    return covered / (end - start) >= 0.75


def garmin_sleep_detail(rec: dict, cfg: dict) -> dict:
    tz = ZoneInfo(cfg["timezone"])
    hhmm = lambda ts: datetime.fromtimestamp(_ms(ts) / 1000, tz).strftime("%H:%M") if ts else None
    mins = lambda k: round(rec[k] / 60) if rec.get(k) is not None else None
    return {"asleep": hhmm(rec.get("sleep_start_ts")), "wake": hhmm(rec.get("sleep_end_ts")),
            "deep_min": mins("sleep_deep_s"), "light_min": mins("sleep_light_s"), "rem_min": mins("sleep_rem_s"),
            "awake_min": mins("sleep_awake_s"), "awakenings": rec.get("sleep_awakenings"),
            "stress": _r(rec.get("sleep_stress"), 0), "resp": _r(rec.get("sleep_resp"), 1)}


def _component_score(z_good: float) -> float:
    """Baseline day (z=0) scores 70; each SD in the good direction moves 25 points."""
    return _clamp(70 + 25 * _clamp(z_good, -2.8, 1.2))


def recovery(days: dict, cfg: dict, today: date) -> dict:
    rc = cfg["recovery"]
    target_h = rc["sleep_target_hours"]
    n_base, min_n, k = rc["baseline_days"], rc["min_baseline_days"], rc["normal_range_sd"]

    def window(key, end: date, n: int, include_end: bool):
        start = end - timedelta(days=n - (1 if include_end else 0))
        stop = end if include_end else end - timedelta(days=1)
        return [days.get(x.isoformat(), {}).get(key) for x in _daterange(start, stop)]

    series = []
    for dt in _daterange(today - timedelta(days=SERIES_DAYS - 1), today):
        rec = days.get(dt.isoformat(), {})
        hrv, rhr = rec.get("hrv"), rec.get("rhr")
        proxy = sleep_proxy(days, dt, cfg)
        garmin_h = rec["sleep_s"] / 3600 if rec.get("sleep_s") else None
        proxy_h = proxy["sleep_s"] / 3600 if proxy else None
        worn = worn_overnight(days, dt, cfg)
        src = rc.get("sleep_source", "auto")
        # Garmin can log "sleep" for a watch lying still on the nightstand, so in auto mode its record
        # is used only when heart-rate data shows the watch was actually on the wrist that night.
        use_garmin = garmin_h and (src == "garmin" or (src == "auto" and (worn is not False or not proxy_h)))
        if use_garmin:
            sleep_h, sleep_src = garmin_h, "garmin"
        else:
            sleep_h, sleep_src = proxy_h, "proxy" if proxy_h else None

        hb = _baseline(window("hrv", dt, n_base, False), min_n, log=True)
        rb = _baseline(window("rhr", dt, n_base, False), min_n, log=False)
        hrv7 = _mean(window("hrv", dt, 7, True))
        rhr3 = _mean(window("rhr", dt, 3, True))

        comps = {}
        if hb and hrv:
            z = (math.log(hrv) - hb[0]) / hb[1]
            comps["hrv"] = {"value": hrv, "z": round(z, 2), "score": _component_score(z)}
        if rb and rhr:
            z = (rhr - rb[0]) / rb[1]
            comps["rhr"] = {"value": rhr, "z": round(z, 2), "score": _component_score(-z)}
        if sleep_h:
            dur_score = _clamp(100 - 25 * max(0.0, target_h - sleep_h))
            use_score = sleep_src == "garmin" and rec.get("sleep_score") is not None
            s = (dur_score + rec["sleep_score"]) / 2 if use_score else dur_score
            comps["sleep"] = {"value": round(sleep_h, 2), "score": s}

        wsum = sum(rc["weights"][c] for c in comps)
        score = sum(comps[c]["score"] * rc["weights"][c] for c in comps) / wsum if wsum else None
        # Without both physiological baselines the score is just a sleep score; don't present it as readiness.
        if "hrv" not in comps and "rhr" not in comps:
            score = None

        series.append(
            {
                "date": dt.isoformat(),
                "hrv": hrv,
                "hrv7": _r(hrv7),
                "hrv_lo": _r(math.exp(hb[0] - k * hb[1])) if hb else None,
                "hrv_hi": _r(math.exp(hb[0] + k * hb[1])) if hb else None,
                "rhr": rhr,
                "rhr3": _r(rhr3),
                "rhr_base": _r(rb[0]) if rb else None,
                "sleep_h": _r(sleep_h, 2),
                "sleep_src": sleep_src,
                "sleep_garmin_h": _r(garmin_h, 2),
                "sleep_proxy_h": _r(proxy_h, 2),
                "proxy": proxy,
                "worn_overnight": worn,
                "garmin_sleep": garmin_sleep_detail(rec, cfg) if sleep_src == "garmin" else None,
                "sleep_score": rec.get("sleep_score"),
                "steps": rec.get("steps"),
                "steps7": _r(_mean(window("steps", dt, 7, True)), 0),
                "score": _r(score, 0),
                "components": {c: {kk: _r(vv, 2) for kk, vv in v.items()} for c, v in comps.items()},
            }
        )

    # Every day gets its own flags and status, so past days can be reviewed the way today is.
    for i, day in enumerate(series):
        day_flags, day["sleep_debt_h"] = _recovery_flags(series, i, rc)
        day["status"] = _status(day["score"], day_flags)
        day["flags"] = day_flags

    # "Today" is the latest day with any wellness data (watch may not have synced yet).
    li = next((i for i in range(len(series) - 1, -1, -1)
               if series[i]["hrv"] or series[i]["rhr"] or series[i]["sleep_h"]), len(series) - 1)
    latest = series[li]
    flags = list(latest["flags"])
    debt = latest["sleep_debt_h"]

    ac = cfg.get("activity", {})
    goal = ac.get("steps_goal")
    # Today's count is partial, so judge movement on the 7 complete days before today.
    full7 = [s["steps"] for s in series[-8:-1] if s["steps"] is not None]
    steps_avg = _mean(full7)
    if goal and steps_avg is not None and len(full7) >= 5 and steps_avg < goal * ac.get("low_steps_pct", 60) / 100:
        flags.append(_flag("info", "Low daily movement",
                           f"Averaging {steps_avg:,.0f} steps over the last 7 days, under {ac.get('low_steps_pct', 60)}% "
                           f"of your {goal:,} goal. Easy walking helps recovery without adding training load."))

    score = latest["score"]
    status = latest["status"]

    return {
        "series": series,
        "today": {
            "date": latest["date"],
            "score": score,
            "status": status,
            "components": latest["components"],
            "sleep_debt_h": round(debt, 1),
            "steps_7d_avg": _r(steps_avg, 0),
            "calibrating": score is None,
        },
        "flags": flags,
    }


def _recovery_flags(series: list[dict], i: int, rc: dict) -> tuple[list[dict], float]:
    """Recovery warnings as they stood on day i, plus that day's 7-night sleep debt."""
    day, target_h = series[i], rc["sleep_target_hours"]
    flags = []
    if day["hrv7"] and day["hrv_lo"] and day["hrv7"] < day["hrv_lo"]:
        flags.append(_flag("warning", "HRV below normal range",
                           f"7-day HRV average {day['hrv7']:.0f} ms is under your normal range "
                           f"({day['hrv_lo']:.0f}–{day['hrv_hi']:.0f} ms). Typical causes: accumulated training "
                           "stress, illness, alcohol, poor sleep."))
    elif day["hrv7"] and day["hrv_hi"] and day["hrv7"] > day["hrv_hi"]:
        flags.append(_flag("info", "HRV above normal range",
                           "Usually positive adaptation; if paired with fatigue or heavy training it can also "
                           "signal parasympathetic overreaching."))
    if day["rhr3"] and day["rhr_base"] and day["rhr3"] - day["rhr_base"] >= rc["rhr_elevated_bpm"]:
        flags.append(_flag("warning", "Resting HR elevated",
                           f"3-day resting HR {day['rhr3']:.0f} bpm is {day['rhr3'] - day['rhr_base']:.0f} bpm "
                           "above baseline — an early sign of illness, heat, dehydration or overreaching."))
    nights = [s["sleep_h"] for s in series[max(0, i - 6): i + 1] if s["sleep_h"]]
    debt = round(sum(max(0.0, target_h - h) for h in nights), 1)
    if debt >= rc["sleep_debt_flag_hours"]:
        flags.append(_flag("warning", "Sleep debt",
                           f"{debt:.1f} h short of your {target_h:g} h target over the last 7 nights."))
    return flags, debt


def _status(score, flags) -> str | None:
    if score is None:
        return None
    status = "good" if score >= 65 else "moderate" if score >= 45 else "low"
    if sum(f["level"] == "warning" for f in flags) >= 2:
        status = "low"
    return status


def _zone(acwr, tc: dict) -> str | None:
    if acwr is None:
        return None
    if acwr > tc["acwr_danger"]:
        return "danger"
    if acwr > tc["acwr_high"]:
        return "high"
    if acwr < tc["acwr_low"]:
        return "low"
    return "optimal"


def _flag(level: str, title: str, detail: str) -> dict:
    return {"level": level, "title": title, "detail": detail}


# ---------------------------------------------------------------------------
# Training load
# ---------------------------------------------------------------------------


def _family(a: dict) -> str:
    c = category(a)
    return "run" if c == "long_run" else c


def _from_garmin(a: dict) -> bool:
    return str(a.get("external_id") or "").lower().startswith("garmin")


def _strava_copy_of(a: dict, garmin: list[tuple]):
    """Is this Strava activity a copy of one of the Garmin activities?

    Durations are no good for matching: Garmin and Strava compute moving time differently
    (pool-swim rests, stops on hikes), so they can differ by a third or more. Start time decides:
    within 2 minutes it's the same activity; within 15 minutes it's the same if Strava says it came
    from Garmin or it's the same kind of sport.
    """
    t = datetime.fromisoformat(a["start_utc"])
    for gt, gfam, g in garmin:
        gap = abs((t - gt).total_seconds())
        if gap <= 120 or (gap <= 900 and (_from_garmin(a) or gfam == _family(a))):
            return g
    return None


def dedupe_activities(acts: list[dict]) -> list[dict]:
    """Garmin auto-uploads to Strava; keep the Garmin copy and drop Strava's."""
    acts = [dict(a) for a in acts]
    garmin = [a for a in acts if a["source"] == "garmin"]
    starts = [(datetime.fromisoformat(a["start_utc"]), _family(a), a) for a in garmin]
    out = list(garmin)
    for a in acts:
        if a["source"] == "garmin":
            continue
        g = _strava_copy_of(a, starts)
        if g is None:
            out.append(a)
        elif a.get("rpe") and not g.get("rpe"):
            g["rpe"] = a["rpe"]  # your Strava effort rating carries over to the Garmin copy we keep
    return sorted(out, key=lambda a: a["start_utc"])


def dedupe_report(acts: list[dict]) -> str:
    """Counts only, for the run log: copies removed, what Strava adds, and any near-misses."""
    kept = [a for a in dedupe_activities(acts) if a["source"] != "garmin"]
    strava = [a for a in acts if a["source"] != "garmin"]
    garmin_starts = [datetime.fromisoformat(a["start_utc"]) for a in acts if a["source"] == "garmin"]
    by: dict[str, int] = {}
    for a in kept:
        by[_family(a)] = by.get(_family(a), 0) + 1
    near = sum(1 for a in kept if any(abs((datetime.fromisoformat(a["start_utc"]) - g).total_seconds()) <= 3600
                                      for g in garmin_starts))
    tagged = sum(1 for a in kept if _from_garmin(a))
    only = ", ".join(f"{k} {n}" for k, n in sorted(by.items()))
    return (f"dedupe: {len(strava) - len(kept)} Strava copies of Garmin activities removed; "
            f"{len(kept)} Strava-only kept ({only or 'none'}); "
            f"{near} kept within an hour of a Garmin activity; {tagged} kept despite a Garmin tag")


def category(a: dict, long_run_minutes: float = 75) -> str:
    """swim / run / long_run / lift / cycle / other, from the provider's sport name."""
    s = (a.get("sport") or "").lower()
    if "swim" in s:
        return "swim"
    if "run" in s and "rowing" not in s:
        return "long_run" if (a.get("duration_s") or 0) / 60 >= long_run_minutes else "run"
    if any(k in s for k in ("strength", "weight", "lift", "hiit", "functional")):
        return "lift"
    if any(k in s for k in ("cycl", "ride", "bik", "spin")):
        return "cycle"
    return "other"


def max_hr(profile: dict) -> float:
    return profile.get("max_hr") or round(208 - 0.7 * profile.get("age", 40))


def activity_load(a: dict, hr_max: float, rest_hr: float, cfg_or_sex, cat: str = "other") -> tuple[float, str]:
    """Training load for one session, on the TRIMP scale.

    Wrist HR is unreliable in water and barely moves when lifting, so swims and lifts use
    Garmin's own load (or duration) first; everything else uses Banister TRIMP from average HR.
    """
    tc = cfg_or_sex.get("training", {}) if isinstance(cfg_or_sex, dict) else {}
    sex = cfg_or_sex.get("profile", {}).get("sex", "male") if isinstance(cfg_or_sex, dict) else cfg_or_sex
    mins = (a.get("duration_s") or 0) / 60
    per_min = tc.get("duration_load_per_min", {})
    by_duration = mins * per_min.get(cat if cat != "long_run" else "run", per_min.get("default", 1.3))
    if cat in tc.get("device_load_first_for", ["swim", "lift"]):
        # Your own effort rating beats any sensor here: session RPE (Foster), rating x minutes, scaled to TRIMP.
        if a.get("rpe"):
            return mins * float(a["rpe"]) * tc.get("session_rpe_factor", 0.36), "rpe"
        if a.get("device_load"):
            return float(a["device_load"]), "garmin"
        sw = tc.get("swim")
        if cat == "swim" and sw:
            # Garmin's Training Effect comes from wrist HR, which reads low in water, so it gets a floor;
            # anaerobic Training Effect adds credit for sprint and breath-control sets.
            te = _clamp(max(float(a.get("aerobic_te") or 0), sw.get("min_te", 3.0)), 1.0, 5.0)
            ana = _clamp(float(a.get("anaerobic_te") or 0), 0.0, 5.0)
            rate = (sw.get("base_per_min", 1.0) + sw.get("per_te_per_min", 0.4) * (te - 1)
                    + sw.get("per_anaerobic_te_per_min", 0.25) * ana)
            return mins * rate, "swim-te" if a.get("aerobic_te") else "swim"
        return by_duration, "duration"
    if not a.get("avg_hr"):
        # No heart rate (e.g. a Peloton ride via Strava): your Strava rating, else the work done.
        if a.get("rpe"):
            return mins * float(a["rpe"]) * tc.get("session_rpe_factor", 0.36), "rpe"
        if cat == "cycle" and a.get("kj"):
            return float(a["kj"]) * tc.get("ride_load_per_kj", 0.2), "work"
    if a.get("avg_hr") and hr_max > rest_hr:
        hrr = _clamp((a["avg_hr"] - rest_hr) / (hr_max - rest_hr), 0, 1)
        kexp = 1.92 if sex == "male" else 1.67
        return mins * hrr * 0.64 * math.exp(kexp * hrr), "trimp"
    if a.get("device_load"):
        return float(a["device_load"]), "garmin"
    return by_duration, "duration"


def day_types(acts: list[dict]) -> dict[str, list[str]]:
    """{date: sorted categories trained that day}; days with no activity are absent (= rest)."""
    out: dict[str, set] = {}
    for a in acts:
        if a["cat"] != "other":
            out.setdefault(a["date"], set()).add(a["cat"])
    return {d: sorted(v) for d, v in out.items()}


def training(activities: list[dict], days: dict, cfg: dict, today: date) -> dict:
    tc, prof = cfg["training"], cfg["profile"]
    acts = dedupe_activities(activities)
    rhrs = [days.get((today - timedelta(days=i)).isoformat(), {}).get("rhr") for i in range(30)]
    rhrs = [x for x in rhrs if x]
    rest_hr = statistics.median(rhrs) if rhrs else 60

    load_by_day: dict[str, float] = {}
    hr_max = max_hr(prof)
    for a in acts:
        a["cat"] = category(a, tc.get("long_run_minutes", 75))
        a["moving_s"] = a.get("duration_s") or 0
        # Lift timers get left running (seen: a 4h44m Caliber session of 23 sets). When the sets are known,
        # cap the session at a generous 4 minutes per set.
        if a["cat"] == "lift" and a.get("sets") and a["moving_s"] > a["sets"] * 240:
            a["duration_s"] = a["moving_s"] = a["sets"] * 240
            a["capped"] = True
        # A swim session is the whole time in the pool: rests between sets and drills count too.
        if a["cat"] == "swim" and tc.get("swim", {}).get("use_total_time", True) and a.get("elapsed_s"):
            a["duration_s"] = max(a["elapsed_s"], a["moving_s"])
        a["load"], a["load_method"] = activity_load(a, hr_max, rest_hr, cfg, a["cat"])
        a["load"] = round(a["load"], 1)
        load_by_day[a["date"]] = load_by_day.get(a["date"], 0) + a["load"]

    first = _d(acts[0]["date"]) if acts else today
    span_start = min(first, today - timedelta(days=SERIES_DAYS - 1))
    all_days = list(_daterange(span_start, today))
    loads = [load_by_day.get(d.isoformat(), 0.0) for d in all_days]
    na, nc = tc["acute_days"], tc["chronic_days"]

    daily = []
    for i, d in enumerate(all_days):
        acute = sum(loads[max(0, i - na + 1): i + 1]) / na
        chronic = sum(loads[max(0, i - nc + 1): i + 1]) / nc
        enough = (d - first).days + 1 >= nc
        acwr = acute / chronic if enough and chronic > 0 else None
        if d >= today - timedelta(days=SERIES_DAYS - 1):
            daily.append({"date": d.isoformat(), "load": round(loads[i], 1), "acute": round(acute, 1),
                          "chronic": round(chronic, 1), "acwr": _r(acwr, 2)})

    last7 = loads[-7:]
    sd7 = statistics.pstdev(last7) if len(last7) > 1 else 0
    monotony = (statistics.fmean(last7) / sd7) if sd7 > 0 else None
    strain = sum(last7) * monotony if monotony else None

    # Weekly totals, Monday-start, last 12 weeks.
    monday = today - timedelta(days=today.weekday())
    weeks = []
    for w in range(11, -1, -1):
        ws = monday - timedelta(weeks=w)
        we = ws + timedelta(days=6)
        wk = [a for a in acts if ws <= _d(a["date"]) <= we]
        by_sport: dict[str, float] = {}
        sessions: dict[str, int] = {}
        for a in wk:
            by_sport[a["sport"]] = by_sport.get(a["sport"], 0) + a["duration_s"] / 60
            c = "run" if a["cat"] == "long_run" else a["cat"]
            sessions[c] = sessions.get(c, 0) + 1
        weeks.append({
            "week_start": ws.isoformat(),
            "minutes": round(sum(a["duration_s"] for a in wk) / 60),
            "distance_km": round(sum(a["distance_m"] for a in wk) / 1000, 1),
            "load": round(sum(a["load"] for a in wk)),
            "count": len(wk),
            "by_sport": {k: round(v) for k, v in by_sport.items()},
            "sessions": sessions,
        })

    t = daily[-1]
    acwr = t["acwr"]
    zone = _zone(acwr, tc)
    flags = []
    if acwr is not None:
        if zone == "danger":
            flags.append(_flag("critical", "Load spike",
                               f"Acute:chronic ratio {acwr:.2f} — this week's load is well above what you're "
                               "adapted to. Injury and illness risk rise sharply here."))
        elif zone == "high":
            flags.append(_flag("warning", "Ramping fast",
                               f"Acute:chronic ratio {acwr:.2f}. Fine for a planned build week; don't stack another."))
        elif zone == "low":
            flags.append(_flag("info", "Under-loading",
                               f"Acute:chronic ratio {acwr:.2f}. Expected during a taper or rest week; "
                               "if prolonged, fitness will drift down."))
    if monotony and monotony > 2:
        flags.append(_flag("warning", "Monotonous week",
                           f"Training monotony {monotony:.1f} (>2). Too little variation between hard and easy days."))

    targets = tc.get("weekly_targets", {})
    this_week = weeks[-1]["sessions"]
    weekly_progress = [{"cat": c, "target": n, "done": this_week.get(c, 0)} for c, n in targets.items() if n]

    recent = [
        {k: a.get(k) for k in ("date", "source", "sport", "cat", "name", "duration_s", "moving_s", "distance_m",
                                "avg_hr", "aerobic_te", "anaerobic_te", "rpe", "capped", "load", "load_method", "kcal")}
        for a in reversed(acts[-12:])
    ]
    return {
        "daily": daily,
        "weeks": weeks,
        "today": {"acute": t["acute"], "chronic": t["chronic"], "acwr": acwr, "zone": zone,
                  "monotony": _r(monotony, 2), "strain": _r(strain, 0), "rest_hr_used": rest_hr,
                  "max_hr_used": hr_max},
        "weekly_progress": weekly_progress,
        "day_types": day_types(acts),
        "flags": flags,
        "recent": recent,
    }


# ---------------------------------------------------------------------------
# Body composition
# ---------------------------------------------------------------------------


def _slope_per_day(points: list[tuple[int, float]]):
    if len(points) < 4:
        return None
    xs, ys = zip(*points)
    mx, my = statistics.fmean(xs), statistics.fmean(ys)
    den = sum((x - mx) ** 2 for x in xs)
    return sum((x - mx) * (y - my) for x, y in zip(xs, ys)) / den if den else None


def body_outliers(measures: list[dict], today: date, days: int = 45, tol: float = 0.03) -> list[dict]:
    """Weigh-ins in the last `days` that sit more than `tol` (3%) off the median of the other
    weigh-ins within a week either side. Returns the readings (for logs, use dates only)."""
    w = [m for m in measures if "weight_kg" in m]
    lo = (today - timedelta(days=days)).isoformat()
    out = []
    for m in w:
        if m["date"] < lo:
            continue
        near = sorted(o["weight_kg"] for o in w
                      if o is not m and abs((_d(o["date"]) - _d(m["date"])).days) <= 7)
        if len(near) >= 3:
            med = near[len(near) // 2] if len(near) % 2 else (near[len(near) // 2 - 1] + near[len(near) // 2]) / 2
            if abs(m["weight_kg"] - med) / med > tol:
                out.append(m)
    return out


def body_outlier_report(measures: list[dict], today: date) -> str:
    off = body_outliers(measures, today)
    if not off:
        return "no weigh-ins in the last 45 days look out of line (all within 3% of their neighbours)"
    by_day = {}
    for m in off:
        by_day[m["date"]] = by_day.get(m["date"], 0) + 1
    total = {d: sum(1 for m in measures if m.get("date") == d and "weight_kg" in m) for d in by_day}
    return "weigh-ins more than 3% off their neighbours: " + ", ".join(
        f"{d} ({n} of {total[d]} that day)" for d, n in sorted(by_day.items()))


def body(measures: list[dict], cfg: dict, today: date) -> dict:
    bc = cfg["body"]
    alpha = bc["trend_alpha"]
    # One reading per day: the earliest (most consistent: morning, pre-food).
    per_day: dict[str, dict] = {}
    for m in sorted(measures, key=lambda m: m["ts"]):
        if "weight_kg" in m:
            per_day.setdefault(m["date"], dict(m))
        elif m["date"] in per_day:
            per_day[m["date"]].update({k: v for k, v in m.items() if k not in per_day[m["date"]]})

    # The most recent weigh-in exactly as the scale read it, with its time (epoch seconds).
    weighed = [m for m in measures if "weight_kg" in m]
    latest = None
    if weighed:
        lm = max(weighed, key=lambda m: m["ts"])
        latest = {"ts": lm["ts"], "date": lm["date"], "weight": lm["weight_kg"], "fat_pct": lm.get("fat_pct")}

    series, trend, fat_trend, lean_trend, pct_trend = [], None, None, None, None
    ma_days = bc.get("moving_avg_days", 7)
    for ds in sorted(per_day):
        m = per_day[ds]
        w = m["weight_kg"]
        fat_kg = m.get("fat_kg") or (w * m["fat_pct"] / 100 if m.get("fat_pct") else None)
        lean = w - fat_kg if fat_kg else None
        trend = w if trend is None else trend + alpha * (w - trend)
        if fat_kg:
            fat_trend = fat_kg if fat_trend is None else fat_trend + alpha * (fat_kg - fat_trend)
            lean_trend = lean if lean_trend is None else lean_trend + alpha * (lean - lean_trend)
            pct_trend = fat_trend / trend * 100
        lo = (_d(ds) - timedelta(days=ma_days - 1)).isoformat()
        ma = _mean([per_day[x]["weight_kg"] for x in per_day if lo <= x <= ds])
        series.append({
            "date": ds, "weight": w, "trend": round(trend, 2), "ma7": _r(ma, 2), "fat_pct_trend": _r(pct_trend, 2),
            "fat_pct": m.get("fat_pct"), "fat_kg": _r(fat_kg, 2), "lean_kg": _r(lean, 2),
            "fat_trend": _r(fat_trend, 2), "lean_trend": _r(lean_trend, 2),
            "muscle_kg": m.get("muscle_kg"),
        })

    if not series:
        return {"series": [], "today": None, "flags": []}

    cutoff = today - timedelta(days=bc["slope_days"])
    window = [s for s in series if _d(s["date"]) >= cutoff]
    slope = _slope_per_day([((_d(s["date"]) - cutoff).days, s["trend"]) for s in window])
    last = series[-1]
    rate_kg_wk = slope * 7 if slope is not None else None
    rate_pct_wk = rate_kg_wk / last["trend"] * 100 if rate_kg_wk is not None else None

    def change(key):
        pts = [s for s in window if s.get(key) is not None]
        return round(pts[-1][key] - pts[0][key], 2) if len(pts) >= 2 else None

    fat_change, lean_change = change("fat_trend"), change("lean_trend")
    flags = []
    if rate_pct_wk is not None and -rate_pct_wk > bc["max_loss_pct_per_week"]:
        flags.append(_flag("warning", "Losing fast",
                           f"Trend weight falling {abs(rate_pct_wk):.1f}%/week. Above ~{bc['max_loss_pct_per_week']:g}%/week "
                           "the share of loss coming from muscle tends to rise."))
    if rate_pct_wk is not None and rate_pct_wk > bc["max_gain_pct_per_week"]:
        flags.append(_flag("info", "Gaining fast",
                           f"Trend weight rising {rate_pct_wk:.1f}%/week — more than lean gain alone typically explains."))
    if lean_change is not None and lean_change < -0.5 and (rate_kg_wk or 0) < 0:
        flags.append(_flag("warning", "Lean mass slipping",
                           f"Smoothed lean mass down {abs(lean_change):.1f} kg over {bc['slope_days']} days while losing "
                           "weight. Consider protein intake and strength work."))

    goal = None
    goal_w = bc.get("goal_weight_kg")
    goal_pct = bc.get("goal_fat_pct")
    if goal_pct and last.get("lean_trend"):
        # Weight at the goal body-fat % if lean mass holds steady.
        goal_w = last["lean_trend"] / (1 - goal_pct / 100)
    if goal_w:
        to_go = last["trend"] - goal_w
        eta = None
        if rate_kg_wk and to_go * rate_kg_wk < 0:
            eta = (today + timedelta(weeks=abs(to_go / rate_kg_wk))).isoformat()
        goal = {"weight_kg": round(goal_w, 1), "to_go_kg": round(to_go, 1), "eta": eta,
                "fat_pct": goal_pct, "fat_pct_now": last.get("fat_pct_trend")}

    recent_cut = today - timedelta(days=SERIES_DAYS - 1)
    return {
        "series": [s for s in series if _d(s["date"]) >= recent_cut],
        "today": {
            "date": last["date"], "weight": last["weight"], "trend": last["trend"], "ma7": last["ma7"],
            "latest": latest,
            "fat_pct_trend": last["fat_pct_trend"],
            "fat_pct": last["fat_pct"], "rate_kg_wk": _r(rate_kg_wk, 2), "rate_pct_wk": _r(rate_pct_wk, 2),
            "fat_change_kg": fat_change, "lean_change_kg": lean_change, "goal": goal,
        },
        "flags": flags,
    }


# ---------------------------------------------------------------------------
# Nutrition
# ---------------------------------------------------------------------------


def targets_for(types: list[str], cfg: dict) -> dict:
    """Daily targets: protein fixed; calories and carbs flex with the day's biggest demand."""
    nc = cfg["nutrition"]
    base = dict(nc["base_targets"])
    adj_table = nc.get("day_type_adjust", {})
    adjs = [adj_table.get(t, {}) for t in (types or ["rest"])]
    adj = max(adjs, key=lambda a: a.get("kcal", 0)) if adjs else {}
    base["kcal"] += adj.get("kcal", 0)
    base["carbs_g"] += adj.get("carbs_g", 0)
    return base


def unrecorded_burn(acts: list[dict], days: dict) -> dict[str, float]:
    """kcal from Strava-only rides done with the watch off the wrist, so Garmin's daily burn missed them.

    A ride's kJ of work is close to its kcal burned (cycling's ~22% efficiency cancels the kJ->kcal
    conversion). When heart-rate samples cover half the ride or more, Garmin already counted it.
    """
    out: dict[str, float] = {}
    for a in dedupe_activities(acts):
        if a["source"] == "garmin" or not a.get("kj") or category(a) != "cycle":
            continue
        d = date.fromisoformat(a["date"])
        segs = _merged_wear(days, [d - timedelta(days=1), d, d + timedelta(days=1)]) or \
            _merged_wear(days, [d - timedelta(days=1), d])
        if segs is None:
            continue  # no wear data for that day: can't tell, so don't guess
        start = int(datetime.fromisoformat(a["start_utc"]).timestamp() * 1000)
        end = start + int((a.get("elapsed_s") or a.get("duration_s") or 0) * 1000)
        if end <= start:
            continue
        covered = sum(max(0, min(b, end) - max(s, start)) for s, b in segs)
        if covered / (end - start) < 0.5:
            out[a["date"]] = out.get(a["date"], 0) + float(a["kj"])
    return out


def nutrition(food: dict, days: dict, types_by_day: dict, cfg: dict, today: date,
              extra_burn: dict | None = None) -> dict:
    nc = cfg["nutrition"]
    series = []
    for dt in _daterange(today - timedelta(days=SERIES_DAYS - 1), today):
        ds = dt.isoformat()
        f = food.get(ds, {})
        types = types_by_day.get(ds, [])
        tgt = targets_for(types, cfg)
        extra = (extra_burn or {}).get(ds, 0)
        kcal_out = days.get(ds, {}).get("kcal_total")
        if kcal_out is not None and extra:
            kcal_out = round(kcal_out + extra)
        complete = dt < today
        logged = f.get("kcal") is not None
        series.append({
            "date": ds, "types": types or (["rest"] if complete else []),
            "kcal": f.get("kcal"), "protein_g": f.get("protein_g"), "carbs_g": f.get("carbs_g"), "fat_g": f.get("fat_g"),
            "t_kcal": tgt["kcal"], "t_protein_g": tgt["protein_g"], "t_carbs_g": tgt["carbs_g"], "t_fat_g": tgt["fat_g"],
            "kcal_out": kcal_out,
            "kcal_out_added": round(extra) if extra else None,
            # Intake minus Garmin's total burn (BMR + active). An estimate: both sides carry error.
            "balance": round(f["kcal"] - kcal_out) if logged and kcal_out and complete else None,
            "complete": complete,
        })

    done = [x for x in series if x["complete"]]
    last7 = done[-7:]
    logged7 = [x for x in last7 if x["kcal"] is not None]
    avg = lambda k: _r(_mean([x[k] for x in logged7]), 0)
    bal7 = [x["balance"] for x in last7 if x["balance"] is not None]
    avg_balance = _mean(bal7)
    implied_lb_wk = avg_balance * 7 / nc.get("kcal_per_lb", 3500) if avg_balance is not None and len(bal7) >= 4 else None
    protein_pct = (
        _mean([x["protein_g"] / x["t_protein_g"] * 100 for x in logged7 if x["protein_g"] is not None]) if logged7 else None
    )

    flags = []
    if food and len(logged7) < nc.get("min_logged_days_of_7", 5):
        flags.append(_flag("info", "Food log has gaps",
                           f"{len(logged7)} of the last 7 days logged. Averages and the calorie balance need most days."))
    if protein_pct is not None and protein_pct < nc.get("protein_flag_pct", 90):
        flags.append(_flag("warning", "Protein under target",
                           f"7-day average {avg('protein_g'):.0f} g/day, {protein_pct:.0f}% of your "
                           f"{nc['base_targets']['protein_g']} g target. That matters most when losing fat and lifting."))
    if avg_balance is not None and len(bal7) >= 4 and avg_balance < -nc.get("deficit_flag_kcal", 750):
        flags.append(_flag("warning", "Deep calorie deficit",
                           f"Estimated {abs(avg_balance):,.0f} kcal/day below Garmin's burn over the last week. "
                           "Large deficits make it harder to hold lean mass and recover from training."))

    return {
        "series": series,
        "today": {
            "date": today.isoformat(), "so_far": series[-1],
            "yesterday": done[-1] if done else None,
            "avg7": {"kcal": avg("kcal"), "protein_g": avg("protein_g"), "carbs_g": avg("carbs_g"), "fat_g": avg("fat_g"),
                     "logged_days": len(logged7)},
            "protein_pct7": _r(protein_pct, 0),
            "balance7": _r(avg_balance, 0),
            "implied_lb_wk": _r(implied_lb_wk, 2),
        },
        "flags": flags,
    }


# ---------------------------------------------------------------------------
# Today's call
# ---------------------------------------------------------------------------


def guidance(status: str | None, zone: str | None) -> dict:
    if status is None:
        return {"status": "calibrating", "headline": "Building your baseline",
                "detail": "Readiness needs about two weeks of HRV and resting-HR data before it means anything."}
    if status == "low" or zone == "danger":
        return {"status": "low", "headline": "Prioritise recovery",
                "detail": "Rest, or keep it easy — Zone 1–2, under 45 minutes. Sleep is the highest-leverage thing today."}
    if status == "moderate" or zone == "high":
        return {"status": "moderate", "headline": "Keep it moderate",
                "detail": "Aerobic work is fine; hold the intervals and heavy lifts for a fresher day."}
    if zone == "low":
        return {"status": "good", "headline": "Fresh and under-loaded",
                "detail": "Good day for a key session, or to start building volume back up."}
    return {"status": "good", "headline": "Green light",
            "detail": "Recovered and load is in balance — a good day for a quality session."}


def compute(raw: dict, cfg: dict, today: date) -> dict:
    days = raw.get("days", {})
    rec = recovery(days, cfg, today)
    tr = training(list(raw.get("activities", {}).values()), days, cfg, today)
    bd = body(list(raw.get("body", {}).values()), cfg, today)
    nu = nutrition(raw.get("nutrition", {}), days, tr["day_types"], cfg, today,
                   extra_burn=unrecorded_burn(list(raw.get("activities", {}).values()), days))

    # Reality check: does the logged calorie balance match what the scale trend says?
    implied = nu["today"]["implied_lb_wk"]
    measured = bd["today"]["rate_kg_wk"] * 2.20462 if bd["today"] and bd["today"]["rate_kg_wk"] is not None else None
    nu["today"]["measured_lb_wk"] = _r(measured, 2)
    if implied is not None and measured is not None and abs(implied - measured) > 0.5:
        nu["flags"].append(_flag("info", "Calorie balance and scale disagree",
                                 f"Logged intake vs Garmin's burn implies {implied:+.1f} lb/week; your weight trend shows "
                                 f"{measured:+.1f} lb/week. Usually unlogged food or an over-estimated burn. Trust the scale trend."))
    # The morning call for every day in the window, so the dashboard can step back through them.
    acwr_by_day = {d["date"]: d["acwr"] for d in tr["daily"]}
    calls = []
    for day in rec["series"]:
        zone = _zone(acwr_by_day.get(day["date"]), cfg["training"])
        calls.append({"date": day["date"], "score": day["score"], "acwr": acwr_by_day.get(day["date"]), "zone": zone,
                      **guidance(day["status"], zone),
                      "flags": [{"level": f["level"], "title": f["title"]} for f in day["flags"]]})
    # Per-day flag details live in `calls`; keep the series lean.
    for day in rec["series"]:
        day.pop("flags", None)
    return {"recovery": rec, "training": tr, "body": bd, "nutrition": nu,
            "guidance": guidance(rec["today"]["status"], tr["today"]["zone"]), "calls": calls}
