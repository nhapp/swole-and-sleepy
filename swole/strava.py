"""Strava: OAuth2 refresh + activity list (https://developers.strava.com/docs/reference/)."""

import re
import time
from datetime import datetime, timezone

import requests

AUTHORIZE_URL = "https://www.strava.com/oauth/authorize"
TOKEN_URL = "https://www.strava.com/oauth/token"
# Strava is moving its API to a new host "in early 2027" (date not yet confirmed; announced Dec 2026).
# Each sync tries the new host first and uses it once it answers; until then, and if it ever stops
# answering, the current host. Sign-in (OAuth) stays on www.strava.com.
OLD_API = "https://www.strava.com/api/v3"
NEW_HOST = "https://v3.api.strava.com"
NEW_API_CANDIDATES = (NEW_HOST, f"{NEW_HOST}/api/v3")  # Strava hasn't said whether the /api/v3 path stays
API = OLD_API
SCOPE = "read,activity:read_all"


def authorize_url(client_id: str, redirect_uri: str) -> str:
    return (
        f"{AUTHORIZE_URL}?client_id={client_id}&response_type=code"
        f"&redirect_uri={redirect_uri}&approval_prompt=force&scope={SCOPE}"
    )


def _token_request(data: dict) -> dict:
    r = requests.post(TOKEN_URL, data=data, timeout=30)
    r.raise_for_status()
    t = r.json()
    return {"access_token": t["access_token"], "refresh_token": t["refresh_token"], "expires_at": t["expires_at"]}


def exchange_code(client_id: str, client_secret: str, code: str) -> dict:
    return _token_request(
        {"client_id": client_id, "client_secret": client_secret, "code": code, "grant_type": "authorization_code"}
    )


def ensure_fresh(tok: dict) -> dict:
    """Refresh in place if the access token expires within 10 minutes. Strava may rotate the refresh token."""
    if tok.get("expires_at", 0) - time.time() > 600:
        return tok
    tok.update(
        _token_request(
            {
                "client_id": tok["client_id"],
                "client_secret": tok["client_secret"],
                "refresh_token": tok["refresh_token"],
                "grant_type": "refresh_token",
            }
        )
    )
    return tok


def _answers(base: str, tok: dict, get=requests.get) -> bool:
    """True when base serves this athlete's profile, i.e. the API really is live there."""
    try:
        r = get(f"{base}/athlete", headers={"Authorization": f"Bearer {tok['access_token']}"}, timeout=10)
        return r.status_code == 200 and isinstance(r.json(), dict) and "id" in r.json()
    except (requests.RequestException, ValueError):
        return False


def pick_api(tok: dict, get=requests.get) -> str:
    """Point API at the new host if it is live, else the current one. Returns the base in use.
    Remembers in tok when the new host first worked (tok["new_api_since"]) so the run can say so once."""
    global API
    for base in NEW_API_CANDIDATES:
        if _answers(base, tok, get):
            API = base
            if not tok.get("new_api_since"):
                tok["new_api_since"] = datetime.now(timezone.utc).isoformat(timespec="minutes")
            return API
    API = OLD_API
    return API


def fetch_activities(tok: dict, since: datetime) -> list[dict]:
    headers = {"Authorization": f"Bearer {tok['access_token']}"}
    out, page = [], 1
    while True:
        r = requests.get(
            f"{API}/athlete/activities",
            headers=headers,
            params={"after": int(since.timestamp()), "per_page": 100, "page": page},
            timeout=30,
        )
        r.raise_for_status()
        batch = r.json()
        if not batch:
            break
        out.extend(normalize(a) for a in batch)
        page += 1
        if page > 20:
            break
    return out


def fetch_rpe(tok: dict, activity_id: str):
    """Perceived exertion (1-10) the athlete rated in Strava, or None. Only the full activity carries it."""
    r = requests.get(f"{API}/activities/{activity_id}", headers={"Authorization": f"Bearer {tok['access_token']}"},
                     timeout=30)
    r.raise_for_status()
    v = r.json().get("perceived_exertion")
    return float(v) if v else None


def count_sets(description: str | None) -> int | None:
    """Total sets in a Caliber-style description ("• Dumbbell Bench Press (3 sets)"), or None."""
    found = re.findall(r"\((\d+)\s+sets?\)", description or "")
    return sum(int(n) for n in found) or None


def normalize(a: dict) -> dict:
    start = datetime.strptime(a["start_date"], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
    return {
        "id": f"strava:{a['id']}",
        "source": "strava",
        "date": a.get("start_date_local", a["start_date"])[:10],
        "start_utc": start.isoformat(),
        "sport": a.get("sport_type") or a.get("type") or "Workout",
        "name": a.get("name", ""),
        "duration_s": a.get("moving_time") or a.get("elapsed_time") or 0,
        "elapsed_s": a.get("elapsed_time") or 0,
        # e.g. "garmin_ping_123..." when Garmin Connect uploaded it; marks a copy of a Garmin activity.
        "external_id": a.get("external_id") or "",
        "sets": count_sets(a.get("description")),
        "distance_m": a.get("distance") or 0,
        # Indoor bikes (Peloton) send power but no heart rate: total work in kJ scores the ride.
        "kj": a.get("kilojoules"),
        "avg_watts": a.get("average_watts"),
        "trainer": bool(a.get("trainer")),
        "avg_hr": a.get("average_heartrate"),
        "max_hr": a.get("max_heartrate"),
        "device_load": None,
    }
