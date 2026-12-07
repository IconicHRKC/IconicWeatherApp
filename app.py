"""
app.py
Single service that does two jobs:
  1. Every POLL_INTERVAL_MINUTES, checks NOAA/SPC for new storm reports
     within 30 miles of Kansas City. When a genuinely new report shows
     up, it fires the SMS/WhatsApp alert via notifier.py.
  2. Serves the live dashboard (/) plus a small JSON API (/api/reports)
     that the dashboard's own JS polls every 60s to refresh in place -
     so anyone with the page open (including embedded via Wix iframe)
     always sees current data without reloading.

Run locally:
    pip install -r requirements.txt
    export TWILIO_ACCOUNT_SID=...   (see notifier.py / README.md)
    export TWILIO_AUTH_TOKEN=...
    export TWILIO_SMS_FROM=+1...
    export DASHBOARD_URL=http://localhost:10000
    python app.py

Deploy: see README.md (Render one-click instructions).
"""

import json
import os
import threading
from datetime import datetime, timezone
from pathlib import Path

import requests
from flask import Flask, jsonify, render_template, request
from apscheduler.schedulers.background import BackgroundScheduler

from storm_data import fetch_and_filter_reports, USER_AGENT, NOMINATIM_SEARCH
from notifier import send_storm_alert

app = Flask(__name__, template_folder=".")

STATE_FILE = Path(__file__).parent / "storm_state.json"
POLL_INTERVAL_MINUTES = int(os.environ.get("POLL_INTERVAL_MINUTES", "10"))

_lock = threading.Lock()


def _load_state():
    if STATE_FILE.exists():
        return json.loads(STATE_FILE.read_text())
    return {"seen_ids": [], "reports": [], "last_checked": None}


def _save_state(state):
    STATE_FILE.write_text(json.dumps(state, indent=2))


def poll_once():
    """Fetch current reports, diff against what we've already alerted
    on, send alerts for anything new, and persist the latest snapshot
    for the dashboard to read."""
    with _lock:
        state = _load_state()
        seen = set(state.get("seen_ids", []))

        try:
            reports = fetch_and_filter_reports()
        except Exception as exc:
            print(f"[app] poll failed: {exc}")
            return

        new_reports = [r for r in reports if r["id"] not in seen]

        if new_reports:
            print(f"[app] {len(new_reports)} new report(s) in radius - sending alert")
            try:
                send_storm_alert()
            except Exception as exc:
                print(f"[app] failed to send alert: {exc}")
            seen.update(r["id"] for r in new_reports)

        state["reports"] = reports
        state["seen_ids"] = list(seen)
        state["last_checked"] = datetime.now(timezone.utc).isoformat()
        _save_state(state)


@app.route("/")
def dashboard():
    state = _load_state()
    return render_template(
        "dashboard.html",
        reports=state.get("reports", []),
        last_checked=state.get("last_checked"),
    )


@app.route("/api/reports")
def api_reports():
    state = _load_state()
    return jsonify({
        "reports": state.get("reports", []),
        "last_checked": state.get("last_checked"),
    })


@app.route("/api/poll-now", methods=["GET", "POST"])
def api_poll_now():
    """Manual trigger - useful for testing without waiting for the
    scheduler. Accepts GET too so it can be triggered by just visiting
    the URL in a browser tab, no terminal needed."""
    poll_once()
    return jsonify({"status": "ok"})


_geo_cache = {}


@app.route("/api/geocode")
def api_geocode():
    """Turns an address or ZIP code typed in the dashboard search box into
    lat/lon (OpenStreetMap Nominatim, US only). Results are cached in
    memory so repeated searches don't hit Nominatim again."""
    q = (request.args.get("q") or "").strip()
    if len(q) < 3 or len(q) > 200:
        return jsonify({"found": False, "error": "Type at least 3 characters."}), 400
    key = q.lower()
    if key in _geo_cache:
        return jsonify(_geo_cache[key])

    params = {"format": "json", "limit": 1, "countrycodes": "us", "addressdetails": 1}
    if q.isdigit() and len(q) == 5:
        params["postalcode"] = q
    else:
        params["q"] = q
    try:
        resp = requests.get(NOMINATIM_SEARCH, params=params,
                            headers={"User-Agent": USER_AGENT}, timeout=10)
        resp.raise_for_status()
        results = resp.json()
    except Exception as exc:
        print(f"[app] geocode failed: {exc}", flush=True)
        return jsonify({"found": False, "error": "Address lookup is unavailable right now."}), 502

    if not results:
        out = {"found": False, "error": "Address not found. Try adding city and state."}
    else:
        r = results[0]
        out = {
            "found": True,
            "lat": float(r["lat"]),
            "lon": float(r["lon"]),
            "label": r.get("display_name", q),
            "zip": (r.get("address") or {}).get("postcode"),
        }
    if len(_geo_cache) < 500:
        _geo_cache[key] = out
    return jsonify(out)


def start_scheduler():
    scheduler = BackgroundScheduler()
    scheduler.add_job(poll_once, "interval", minutes=POLL_INTERVAL_MINUTES, next_run_time=datetime.now())
    scheduler.start()


if __name__ == "__main__":
    start_scheduler()
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", 10000)))
else:
    # Also start the scheduler under a production WSGI server (gunicorn).
    start_scheduler()
