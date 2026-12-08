"""
Flask web dashboard for LinkedIn Monitor.
Supports config.yml (local) or environment variables (Render / production).
"""

import logging
import threading
import random
import time
import os

from flask import Flask, render_template, jsonify, request
from flask_socketio import SocketIO, emit

import monitor as mon

# ---------------------------------------------------------------------------
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s"
)
log = logging.getLogger(__name__)

app = Flask(__name__)
app.config["SECRET_KEY"] = os.environ.get("SECRET_KEY", os.urandom(24))
socketio = SocketIO(app, cors_allowed_origins="*", async_mode="gevent")

profile_monitors: list[mon.ProfileMonitor] = []


# ---------------------------------------------------------------------------
# Config loading — config.yml first, env vars as fallback (for Render)
# ---------------------------------------------------------------------------

def load_config() -> dict:
    """
    Try config.yml. If missing, build config from environment variables:

      LI_PROFILE_1_EMAIL, LI_PROFILE_1_NAME, LI_PROFILE_1_COOKIE
      LI_PROFILE_2_EMAIL, LI_PROFILE_2_NAME, LI_PROFILE_2_COOKIE
      ...
      POLL_INTERVAL_SECONDS  (default 180)
      POLL_JITTER_SECONDS    (default 30)
    """
    if os.path.exists("config.yml"):
        import yaml
        with open("config.yml") as f:
            return yaml.safe_load(f)

    # Build from env vars
    profiles = []
    i = 1
    while True:
        email  = os.environ.get(f"LI_PROFILE_{i}_EMAIL", "").strip()
        if not email:
            break
        profiles.append({
            "email":        email,
            "name":         os.environ.get(f"LI_PROFILE_{i}_NAME", email),
            "li_at_cookie": os.environ.get(f"LI_PROFILE_{i}_COOKIE", ""),
            "password":     os.environ.get(f"LI_PROFILE_{i}_PASSWORD", ""),
        })
        i += 1

    return {
        "profiles": profiles,
        "monitor": {
            "poll_interval_seconds": int(os.environ.get("POLL_INTERVAL_SECONDS", 180)),
            "poll_jitter_seconds":   int(os.environ.get("POLL_JITTER_SECONDS", 30)),
            "notify_on_start":       False,
        },
        "server": {
            "host":  "0.0.0.0",
            "port":  int(os.environ.get("PORT", 5055)),
            "debug": False,
        },
    }


def build_monitors(cfg: dict) -> list[mon.ProfileMonitor]:
    notify_on_start = cfg.get("monitor", {}).get("notify_on_start", False)
    monitors = []
    for p in cfg.get("profiles", []):
        pm = mon.ProfileMonitor(
            email=p["email"],
            name=p.get("name", p["email"]),
            notify_on_start=notify_on_start,
            password=p.get("password", ""),
            li_at_cookie=p.get("li_at_cookie", ""),
        )
        monitors.append(pm)
    return monitors


# ---------------------------------------------------------------------------
# Polling
# ---------------------------------------------------------------------------

def _poll_loop(base: int, jitter: int):
    while True:
        delay = base + random.randint(-jitter, jitter)
        log.info("Next poll in %ds", delay)
        time.sleep(delay)
        poll_all()


def poll_all():
    for pm in profile_monitors:
        try:
            result = pm.poll()
            if result["messages"] > 0 or result["invitations"] > 0:
                socketio.emit("new_activity", {
                    "profile":     pm.name,
                    "messages":    result["messages"],
                    "invitations": result["invitations"],
                })
        except Exception as exc:
            log.error("Unexpected error polling %s: %s", pm.email, exc)

    socketio.emit("status_update", {
        "profiles": mon.get_profile_statuses(),
        "counts":   mon.get_unread_counts(),
    })


# ---------------------------------------------------------------------------
# Flask routes
# ---------------------------------------------------------------------------

@app.route("/")
def index():
    return render_template("index.html",
                           statuses=mon.get_profile_statuses(),
                           counts=mon.get_unread_counts())


@app.route("/api/activity")
def api_activity():
    feed = mon.get_activity_feed(
        limit=int(request.args.get("limit", 50)),
        event_type=request.args.get("type"),
        profile_email=request.args.get("profile"),
    )
    return jsonify(feed)


@app.route("/api/status")
def api_status():
    return jsonify({
        "profiles": mon.get_profile_statuses(),
        "counts":   mon.get_unread_counts(),
    })


@app.route("/api/poll", methods=["POST"])
def api_poll():
    threading.Thread(target=poll_all, daemon=True).start()
    return jsonify({"status": "polling"})


# ---------------------------------------------------------------------------
# SocketIO
# ---------------------------------------------------------------------------

@socketio.on("connect")
def on_connect():
    emit("status_update", {
        "profiles": mon.get_profile_statuses(),
        "counts":   mon.get_unread_counts(),
    })


# ---------------------------------------------------------------------------
# Startup — runs on import (gunicorn) AND direct run
# ---------------------------------------------------------------------------

def _startup():
    global profile_monitors
    cfg = load_config()

    # Use /data for persistent disk on Render, else local
    if os.path.isdir("/data"):
        mon.DB_PATH = "/data/linkedin_monitor.db"

    mon.init_db()
    profile_monitors = build_monitors(cfg)

    mon_cfg = cfg.get("monitor", {})
    base   = mon_cfg.get("poll_interval_seconds", 180)
    jitter = mon_cfg.get("poll_jitter_seconds", 30)
    log.info("Poll interval: %ds ± %ds", base, jitter)

    def _initial_connect():
        for pm in profile_monitors:
            pm.connect()

    threading.Thread(target=_initial_connect, daemon=True).start()
    threading.Thread(target=_poll_loop, args=(base, jitter), daemon=True).start()


_startup()

# ---------------------------------------------------------------------------
# Direct run (local dev)
# ---------------------------------------------------------------------------

if __name__ == "__main__":
    port = int(os.environ.get("PORT", 5055))
    log.info("Starting on http://0.0.0.0:%d", port)
    socketio.run(app, host="0.0.0.0", port=port, debug=False)
