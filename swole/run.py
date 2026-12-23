"""Daily job: refresh tokens, pull new data, recompute signals, write encrypted files.

    SWOLE_PASSPHRASE=... python -m swole.run
"""

import hashlib
import json
import os
import sys
import traceback
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from . import crypto, garmin, metrics, strava, withings

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
TOKENS_PATH = os.path.join(ROOT, "state", "tokens.enc.json")
DATA_PATH = os.path.join(ROOT, "site", "data.enc.json")
CONFIG_PATH = os.path.join(ROOT, "config.json")
STATUS_PATH = os.path.join(ROOT, "site", "status.json")
ALERT_AFTER = timedelta(hours=12)
GARMIN_KEY_ENV = "GARMIN_PERSONAL_API_KEY"


def load_config() -> dict:
    with open(CONFIG_PATH, encoding="utf-8") as f:
        return json.load(f)


def passphrase() -> str:
    p = os.environ.get("SWOLE_PASSPHRASE")
    if not p:
        sys.exit("SWOLE_PASSPHRASE is not set")
    return p


def _window(raw_key: str, store: dict, cfg: dict, today, source: str | None = None):
    """Backfill on a source's first run, otherwise re-pull a short lookback so late syncs land."""
    have = store.get(raw_key)
    if source and have:
        # A source whose records all sit inside the lookback window has never had its history pulled.
        oldest = min((r.get("date", "9999") for r in have.values() if r.get("source") == source), default=None)
        have = oldest is not None and oldest < (today - timedelta(days=cfg["fetch"]["lookback_days"])).isoformat()
    days = cfg["fetch"]["lookback_days"] if have else cfg["fetch"]["backfill_days"]
    return today - timedelta(days=days)


def _mostly_missing(days: dict, keys, cfg: dict, today) -> bool:
    span = [(today - timedelta(days=i)).isoformat() for i in range(1, cfg["fetch"]["backfill_days"] + 1)]
    return any(sum(k in days.get(d, {}) for d in span) < len(span) / 2 for k in keys)


def per_day_window(raw: dict, cfg: dict, today, marker: str, backfill: int) -> list:
    """Days to fetch for a one-request-per-day endpoint: the recent lookback window (late syncs),
    plus any day in the backfill window not fetched yet, so an interrupted backfill resumes."""
    recent = cfg["fetch"]["lookback_days"]
    days = raw.get("days", {})
    out = []
    for i in range(backfill, -1, -1):
        d = today - timedelta(days=i)
        if i <= recent or marker not in days.get(d.isoformat(), {}):
            out.append(d)
    return out


def wear_days(raw: dict, cfg: dict, today) -> list:
    return per_day_window(raw, cfg, today, "wear", cfg["fetch"]["wear_backfill_days"])


def coverage(raw: dict) -> str:
    """How many days have each field: lets a log reader check parsing without seeing any values."""
    counts: dict[str, int] = {}
    for rec in raw.get("days", {}).values():
        for k in rec:
            counts[k] = counts.get(k, 0) + 1
    fields = ", ".join(f"{k} {n}" for k, n in sorted(counts.items()))
    from .metrics import category

    by: dict[str, int] = {}
    for a in raw.get("activities", {}).values():
        k = f"{a['source']} {category(a)}"
        by[k] = by.get(k, 0) + 1
    acts = ", ".join(f"{k} {n}" for k, n in sorted(by.items()))
    other: dict[str, int] = {}
    for a in raw.get("activities", {}).values():
        if category(a) == "other":
            other[a["sport"]] = other.get(a["sport"], 0) + 1
    swims = [a for a in raw.get("activities", {}).values() if a["source"] == "garmin" and category(a) == "swim"]
    if swims:
        acts += (f"; Garmin swims with Training Effect {sum(1 for a in swims if a.get('aerobic_te'))}/{len(swims)}, "
                 f"with total time {sum(1 for a in swims if a.get('elapsed_s'))}/{len(swims)}")
    if other:
        acts += "; other = " + ", ".join(f"{k} {n}" for k, n in sorted(other.items(), key=lambda x: -x[1]))
    return (f"days with: {fields or 'nothing'}; activities {len(raw.get('activities', {}))} ({acts}); "
            f"body readings {len(raw.get('body', {}))}; food days {len(raw.get('nutrition', {}))} "
            f"({sum('protein_g' in v for v in raw.get('nutrition', {}).values())} with protein)")


def pull(tokens: dict, store: dict, cfg: dict, today, tz) -> dict:
    """Fetch every configured source; one failing source never blocks the others."""
    status = {}
    raw = store.setdefault("raw", {})
    for k in ("days", "activities", "body", "nutrition"):
        raw.setdefault(k, {})
    now = datetime.now(timezone.utc).isoformat()

    def run(name, fn):
        prev = store.get("meta", {}).get("sources", {}).get(name, {})
        if name not in tokens and not (name == "garmin" and os.environ.get(GARMIN_KEY_ENV)):
            status[name] = {"ok": False, "error": "not set up", "last_success": prev.get("last_success")}
            return
        try:
            fn()
            status[name] = {"ok": True, "error": None, "last_success": now}
        except Exception as e:  # noqa: BLE001 - surface any provider failure on the dashboard
            traceback.print_exc()
            status[name] = {"ok": False, "error": f"{type(e).__name__}: {e}"[:300],
                            "last_success": prev.get("last_success")}

    garmin_food = [False]

    def do_garmin():
        with garmin.connect(os.environ[GARMIN_KEY_ENV]) as g:
            start = _window("days", raw, cfg, today)
            # A field that's mostly missing (new, or first parsed wrong) gets the full backfill again.
            if _mostly_missing(raw["days"], ("rhr", "steps", "kcal_total"), cfg, today):
                start = today - timedelta(days=cfg["fetch"]["backfill_days"])
            for d, rec in garmin.fetch_daily(g, start, today).items():
                raw["days"].setdefault(d, {}).update(rec)
            act_start = _window("activities", raw, cfg, today, "garmin")
            # Records saved before total time and Training Effect were kept need one full re-pull.
            if any(a.get("source") == "garmin" and "anaerobic_te" not in a for a in raw["activities"].values()):
                act_start = today - timedelta(days=cfg["fetch"]["backfill_days"])
            for a in garmin.fetch_activities(g, act_start, today):
                raw["activities"][a["id"]] = a
            # Food totals that MyFitnessPal syncs into Garmin. A CSV import or the MFP API, which
            # carry macros, take precedence over these calorie-only rows.
            skipped: list[str] = []
            recent = (today - timedelta(days=cfg["fetch"]["lookback_days"])).isoformat()
            for d, food in garmin.fetch_food(g, per_day_window(raw, cfg, today, "food_checked", 30), skipped):
                if food is garmin.SKIPPED:
                    # Recent days get retried next run anyway; stop retrying older ones that keep failing.
                    if d < recent:
                        raw["days"].setdefault(d, {})["food_checked"] = True
                    continue
                raw["days"].setdefault(d, {})["food_checked"] = True
                current = raw["nutrition"].get(d, {})
                if food and current.get("source", "garmin-mfp") == "garmin-mfp":
                    raw["nutrition"][d] = food
                    garmin_food[0] = True
            # Watch-wear needs one request per day. Fetch the recent days again (late syncs) plus any
            # day in the backfill window not fetched yet, so an interrupted backfill resumes next run.
            for d, segs in garmin.fetch_wear(g, per_day_window(raw, cfg, today, "wear", cfg["fetch"]["wear_backfill_days"]), skipped):
                if segs is garmin.SKIPPED:
                    if d < recent and "wear" not in raw["days"].get(d, {}):
                        raw["days"].setdefault(d, {})["wear"] = []
                    continue
                raw["days"].setdefault(d, {})["wear"] = segs
            if skipped:
                print("garmin   skipped days Garmin's server errored on: " + ", ".join(skipped))
        
    def do_strava():
        strava.ensure_fresh(tokens["strava"])
        first_seen = tokens["strava"].get("new_api_since")
        base = strava.pick_api(tokens["strava"])
        print(f"strava   API base {base}" + ("" if base == strava.OLD_API else f" (new host, live since {tokens['strava']['new_api_since']})"))
        if base != strava.OLD_API and not first_seen:
            _notice("Strava's new API host is live",
                    f"This sync reached Strava at {base} and switched to it automatically. "
                    f"The old host ({strava.OLD_API}) is no longer used. Nothing to do unless Strava syncs start failing.")
        start = _window("activities", raw, cfg, today, "strava")
        # Records saved before Strava's origin tag was kept need one full re-pull to get it.
        if any(a.get("source") == "strava" and "kj" not in a for a in raw["activities"].values()):
            start = today - timedelta(days=cfg["fetch"]["backfill_days"])
        since = datetime.combine(start, datetime.min.time(), tz)
        for a in strava.fetch_activities(tokens["strava"], since):
            old = raw["activities"].get(a["id"], {})
            raw["activities"][a["id"]] = {**{k: old[k] for k in ("rpe", "rpe_checked") if k in old}, **a}
        # Perceived exertion only comes with each activity's full record. Look it up for recent swims and
        # lifts (where wrist HR fails), re-checking the last 3 days in case a rating was added later.
        recent, fresh = (today - timedelta(days=30)).isoformat(), (today - timedelta(days=3)).isoformat()
        for a in raw["activities"].values():
            if a.get("source") != "strava" or metrics.category(a) not in ("swim", "lift", "cycle") or a["date"] < recent:
                continue
            if a.get("rpe_checked") and a["date"] < fresh:
                continue
            a["rpe"] = strava.fetch_rpe(tokens["strava"], a["id"].split(":", 1)[1])
            a["rpe_checked"] = True

    def do_withings():
        withings.ensure_fresh(tokens["withings"])
        start = _window("body", raw, cfg, today)
        if "withings" in os.environ.get("SWOLE_REFETCH", ""):
            start = today - timedelta(days=cfg["fetch"]["backfill_days"])
            print(f"withings full re-pull from {start}")
        since = datetime.combine(start, datetime.min.time(), tz)
        fetched = withings.fetch_measures(tokens["withings"], since, tz)
        # Withings is the record: inside the window pulled, keep exactly what it returns, so a reading
        # deleted or corrected in the Withings app is dropped or replaced here too.
        ids = {m["id"] for m in fetched}
        raw_body_dates = {k: m.get("date") for k, m in raw["body"].items()}
        gone = [k for k, m in raw["body"].items() if m["ts"] >= since.timestamp() and k not in ids]
        for k in gone:
            del raw["body"][k]
        if gone:
            print(f"withings dropped {len(gone)} readings no longer in Withings: "
                  + ", ".join(sorted({m_date for m_date in (raw_body_dates.get(k) for k in gone) if m_date})))
        for m in fetched:
            raw["body"][m["id"]] = m
        print("withings " + metrics.body_outlier_report(list(raw["body"].values()), today))
        weighed = [m for m in raw["body"].values() if "weight_kg" in m]
        if weighed:
            last = datetime.fromtimestamp(max(m["ts"] for m in weighed), tz)
            print(f"withings latest weigh-in {last:%a %b %d %H:%M} ({len(fetched)} readings in this pull)")

    run("garmin", do_garmin)
    run("strava", do_strava)
    run("withings", do_withings)
    print("coverage " + coverage(raw))
    print(metrics.dedupe_report(list(raw["activities"].values())))
    acts = list(raw["activities"].values())
    rides = [a for a in metrics.dedupe_activities(acts) if a["source"] == "strava" and metrics.category(a) == "cycle"]
    print(f"rides    Strava-only rides {len(rides)}, scored by output {sum(1 for a in rides if a.get('kj') and not a.get('avg_hr'))}, "
          f"days with ride calories added (watch off) {len(metrics.unrecorded_burn(acts, raw['days']))}")
    # Nutrition arrives by import (python -m swole.nutrition), not in this job; keep its last status.
    prev = store.get("meta", {}).get("sources", {})
    status["nutrition"] = prev.get("nutrition") or {"ok": False, "error": "not set up", "last_success": None}
    if garmin_food[0]:
        status["nutrition"] = {"ok": True, "error": None, "last_success": now, "via": "garmin"}
    return status


def _notice(title: str, body: str) -> None:
    """Hand a one-time note to the workflow, which files it as a GitHub issue (GitHub emails the owner)."""
    print(f"NOTICE   {title}")
    path = os.environ.get("SWOLE_NOTICE_FILE")
    if path:
        with open(path, "a") as f:
            f.write(json.dumps({"title": title, "body": body}) + "\n")


def build(store: dict, cfg: dict, status: dict, today) -> dict:
    store["derived"] = metrics.compute(store["raw"], cfg, today)
    store["meta"] = {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "today": today.isoformat(),
        "sources": status,
        "config": cfg,
    }
    return store


def main() -> int:
    cfg = load_config()
    if "--probe" in sys.argv:
        with garmin.connect(os.environ[GARMIN_KEY_ENV]) as g:
            garmin.probe(g, datetime.now(ZoneInfo(cfg["timezone"])).date())
        return 0
    pw = passphrase()
    tz = ZoneInfo(cfg["timezone"])
    today = datetime.now(tz).date()

    tokens = crypto.read_file(TOKENS_PATH, pw, default={})
    tokens_before = json.dumps(tokens, sort_keys=True)
    store = crypto.read_file(DATA_PATH, pw, default={})
    prev_fp = store.get("meta", {}).get("fingerprint")
    try:
        status = pull(tokens, store, cfg, today, tz)
    finally:
        # Strava and Withings rotate refresh tokens; losing a fresh one means re-running setup.
        # Unchanged tokens aren't rewritten, so a quiet run doesn't create a commit.
        if json.dumps(tokens, sort_keys=True) != tokens_before:
            crypto.write_file(TOKENS_PATH, tokens, pw)

    # Only re-encrypt the data when something the dashboard shows has changed. Encryption uses a fresh
    # salt each time, so rewriting identical data would still add ~70 KB to the repo on every run.
    # The calculation code is part of the fingerprint, so a dashboard change shows up without new data.
    code = hashlib.sha256(open(metrics.__file__, "rb").read()).hexdigest()
    fp = hashlib.sha256(json.dumps({"raw": store.get("raw"), "today": today.isoformat(), "config": cfg, "code": code,
                                    "ok": {k: v["ok"] for k, v in status.items()}},
                                   sort_keys=True, default=str).encode()).hexdigest()
    build(store, cfg, status, today)
    store["meta"]["fingerprint"] = fp
    for night in store["derived"]["recovery"]["series"][-3:]:
        print(f"sleep    {night['date']}: {night['sleep_src'] or 'none'}"
              f" (watch worn overnight: {night.get('worn_overnight')})")
    if fp != prev_fp or not os.path.exists(DATA_PATH):
        crypto.write_file(DATA_PATH, store, pw, extra={"refresh_check": crypto.refresh_check(pw)})
        print("data     updated")
    else:
        print("data     no new data since the last sync")
    # Tiny plaintext heartbeat (times and ok flags only) so the page knows a sync ran even when nothing changed.
    with open(STATUS_PATH, "w", encoding="utf-8") as f:
        json.dump({"checked_at": datetime.now(timezone.utc).isoformat(),
                   "sources": {k: v["ok"] for k, v in status.items()}}, f)
    for name, s in status.items():
        print(f"{name:9s} {'ok' if s['ok'] else 'not connected' if s['error'] == 'not set up' else 'FAILED: ' + s['error']}")
    g = store["derived"]["guidance"]
    print(f"Today: {g['headline']} — {g['detail']}")
    # Garmin's servers have brief outages (HTTP 500/504 for a minute or two). Only fail the run, which
    # makes GitHub email you, once a source has gone ALERT_AFTER without a successful sync.
    failed = []
    for n, s in status.items():
        if n == "nutrition" or s["ok"] or s["error"] == "not set up":
            continue
        last = s.get("last_success")
        age = datetime.now(timezone.utc) - datetime.fromisoformat(last) if last else None
        if age is None or age > ALERT_AFTER:
            failed.append(n)
        else:
            print(f"{n:9s} failed this run but last synced {age.total_seconds() / 3600:.1f} h ago; not alerting yet")
    return 2 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
