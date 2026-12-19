#!/usr/bin/env python3
"""BA reward flight alerts.

Checks seats.aero (cached search) for reward seats on British Airways-operated
flights, compares with what it saw last time, and sends an alert for every
seat that has newly appeared. Standard library only; needs Python 3.11+.

Usage:
    python ba_alerts.py                 # check once and alert on new seats
    python ba_alerts.py --dry-run       # check and print, send nothing, save nothing
    python ba_alerts.py --test-alert    # send one test alert to every notifier
    python ba_alerts.py --loop 15       # keep checking every 15 minutes

Secrets come from environment variables (see README.md), never config.toml.
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import smtplib
import sys
import time
import tomllib
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from email.message import EmailMessage
from pathlib import Path

API_BASE = "https://seats.aero"
SEARCH_PATH = "/partnerapi/search"
CABINS = {"economy": "Y", "premium": "W", "business": "J", "first": "F"}
CABIN_NAMES = {v: k.title() for k, v in CABINS.items()}
# BA releases reward seats 355 days ahead; look a few days further to be safe.
RELEASE_HORIZON_DAYS = 360
DEFAULT_SOURCES = ["american", "qantas"]
BA_BOOKING_URL = "https://www.britishairways.com/travel/redeem/execclub/"
USER_AGENT = "ba-reward-alerts/1.0"


# ---------------------------------------------------------------- config --

@dataclass
class Watch:
    name: str
    origins: list[str]
    destinations: list[str]
    cabins: list[str]
    start_date: dt.date
    end_date: dt.date
    min_seats: int = 1
    direct_only: bool = True
    both_directions: bool = False
    weekdays: list[int] = field(default_factory=list)  # 0=Mon .. 6=Sun, empty = any


def _parse_date(value, today: dt.date, default: dt.date) -> dt.date:
    if value in (None, ""):
        return default
    if isinstance(value, dt.date):
        return value
    text = str(value).strip().lower()
    if text in ("release", "max", "latest"):
        return today + dt.timedelta(days=RELEASE_HORIZON_DAYS)
    if text == "today":
        return today
    if text.startswith("+") and text[1:].isdigit():
        return today + dt.timedelta(days=int(text[1:]))
    return dt.date.fromisoformat(text)


# Built-in airport groups; add your own under [settings.groups] in config.toml.
DEFAULT_GROUPS = {
    "LON": ["LHR", "LGW", "LCY"],
    "NYC": ["JFK", "EWR"],
    "TYO": ["HND", "NRT"],
}
DEFAULT_ORIGINS = ["LON"]


def _codes(value, groups: dict[str, list[str]] | None = None) -> list[str]:
    """Normalise airport codes and expand group names (e.g. LON, or your own)."""
    groups = groups or {}
    if isinstance(value, str):
        value = value.split(",")
    out: list[str] = []
    for v in value:
        code = v.strip().upper()
        if not code:
            continue
        for c in groups.get(code, [code]):
            if c not in out:
                out.append(c)
    return out


WEEKDAY_NAMES = ["mon", "tue", "wed", "thu", "fri", "sat", "sun"]


def load_config(path: Path, today: dt.date | None = None) -> dict:
    today = today or dt.date.today()
    with open(path, "rb") as fh:
        raw = tomllib.load(fh)
    settings = raw.get("settings", {})
    groups = {k.upper(): [c.strip().upper() for c in v] for k, v in DEFAULT_GROUPS.items()}
    groups.update({k.upper(): _codes(v) for k, v in settings.get("groups", {}).items()})
    watches = []
    for i, w in enumerate(raw.get("watch", [])):
        cabins = [c.strip().lower() for c in w.get("cabins", ["business"])]
        bad = [c for c in cabins if c not in CABINS]
        if bad:
            raise ValueError(f"watch {i}: unknown cabin(s) {bad}; use {list(CABINS)}")
        weekdays = []
        for d in w.get("weekdays", []):
            d = str(d).strip().lower()[:3]
            if d not in WEEKDAY_NAMES:
                raise ValueError(f"watch {i}: unknown weekday {d!r}")
            weekdays.append(WEEKDAY_NAMES.index(d))
        start = max(_parse_date(w.get("start_date"), today, today), today)
        end = _parse_date(w.get("end_date"), today, today + dt.timedelta(days=RELEASE_HORIZON_DAYS))
        if end < start:
            raise ValueError(f"watch {i}: end_date is before start_date")
        origins = _codes(w.get("origins", DEFAULT_ORIGINS), groups)
        dests = _codes(w.get("destinations", []), groups)
        if not origins or not dests:
            raise ValueError(f"watch {i}: destinations are required")
        watches.append(Watch(
            name=w.get("name") or f"{'/'.join(origins)} to {'/'.join(dests)}",
            origins=origins,
            destinations=dests,
            cabins=cabins,
            start_date=start,
            end_date=end,
            min_seats=int(w.get("min_seats", 1)),
            direct_only=bool(w.get("direct_only", True)),
            both_directions=bool(w.get("both_directions", False)),
            weekdays=weekdays,
        ))
    if not watches:
        raise ValueError("config has no [[watch]] entries")
    return {
        "watches": watches,
        "sources": [s.strip().lower() for s in settings.get("sources", DEFAULT_SOURCES)],
        "carrier": str(settings.get("carrier", "BA")).upper(),
        "state_file": settings.get("state_file", "state.json"),
        "notifiers": [n.strip().lower() for n in settings.get("notifiers", ["console"])],
        "alert_on_first_run": bool(settings.get("alert_on_first_run", False)),
    }


# ------------------------------------------------------------------- api --

class SeatsAeroClient:
    def __init__(self, api_key: str, opener=None):
        self.api_key = api_key
        self.opener = opener or urllib.request.urlopen
        self.calls = 0

    def _get(self, url: str) -> dict:
        req = urllib.request.Request(url, headers={
            "Partner-Authorization": self.api_key,
            "Accept": "application/json",
            "User-Agent": USER_AGENT,
        })
        for attempt in range(3):
            try:
                self.calls += 1
                with self.opener(req, timeout=60) as resp:
                    return json.loads(resp.read().decode("utf-8"))
            except urllib.error.HTTPError as exc:
                if exc.code in (429, 500, 502, 503, 504) and attempt < 2:
                    time.sleep(5 * (attempt + 1))
                    continue
                body = exc.read().decode("utf-8", "replace")[:300]
                raise RuntimeError(f"seats.aero returned HTTP {exc.code}: {body}") from exc
        raise RuntimeError("seats.aero request failed after retries")

    def search(self, origins, destinations, start, end, sources, carrier, cabins, direct_only):
        params = {
            "origin_airport": ",".join(origins),
            "destination_airport": ",".join(destinations),
            "start_date": start.isoformat(),
            "end_date": end.isoformat(),
            "sources": ",".join(sources),
            "carriers": carrier,
            "cabins": ",".join(cabins),
            "only_direct_flights": "true" if direct_only else "false",
            "take": "1000",
        }
        url = f"{API_BASE}{SEARCH_PATH}?{urllib.parse.urlencode(params)}"
        seen_ids, results = set(), []
        for _ in range(50):  # hard stop on pagination
            page = self._get(url)
            for item in page.get("data", []) or []:
                if item.get("ID") not in seen_ids:
                    seen_ids.add(item.get("ID"))
                    results.append(item)
            more = page.get("moreURL")
            if not page.get("hasMore") or not more:
                break
            url = more if more.startswith("http") else f"{API_BASE}{more}"
        return results


# ------------------------------------------------------------- matching --

def _route(item) -> tuple[str, str]:
    route = item.get("Route") or {}
    return (
        (route.get("OriginAirport") or item.get("OriginAirport") or "").upper(),
        (route.get("DestinationAirport") or item.get("DestinationAirport") or "").upper(),
    )


def _airlines(value) -> list[str]:
    return [a.strip().upper() for a in str(value or "").split(",") if a.strip()]


def extract_seats(items, watch: Watch, carrier: str) -> dict[str, dict]:
    """Turn API rows into {key: seat} for one watch. Key = date|from|to|cabin.

    The same flight can appear under several programmes (american, qantas);
    they collapse into one key, keeping the most seats seen.
    """
    found: dict[str, dict] = {}
    for item in items:
        origin, dest = _route(item)
        date_text = str(item.get("Date", ""))[:10]
        try:
            date = dt.date.fromisoformat(date_text)
        except ValueError:
            continue
        if not (watch.start_date <= date <= watch.end_date):
            continue
        if watch.weekdays and date.weekday() not in watch.weekdays:
            continue
        for cabin in watch.cabins:
            p = CABINS[cabin]
            if not item.get(f"{p}Available"):
                continue
            airlines = _airlines(item.get(f"{p}Airlines"))
            if carrier and airlines and carrier not in airlines:
                continue
            if watch.direct_only and item.get(f"{p}Direct") is False:
                continue
            seats = int(item.get(f"{p}RemainingSeats") or 0)
            # 0 means "unknown" in seats.aero; only filter when a number is given
            if seats and seats < watch.min_seats:
                continue
            key = f"{date_text}|{origin}|{dest}|{p}"
            prev = found.get(key)
            seat = {
                "date": date_text,
                "origin": origin,
                "destination": dest,
                "cabin": CABIN_NAMES[p],
                "seats": seats,
                "airlines": ",".join(airlines) or carrier,
                "sources": sorted({str(item.get("Source", "")).lower()} | set(prev["sources"] if prev else [])),
                "watch": watch.name,
            }
            if prev:
                seat["seats"] = max(seats, prev["seats"])
            found[key] = seat
    return found


def diff_new(current: dict[str, dict], previous: dict[str, dict]) -> list[dict]:
    """Seats that are open now and were not open last time (or gained seats)."""
    new = []
    for key, seat in current.items():
        old = previous.get(key)
        if old is None:
            new.append({**seat, "change": "new"})
        elif seat["seats"] and old.get("seats") and seat["seats"] > old["seats"]:
            new.append({**seat, "change": f"up from {old['seats']}"})
    new.sort(key=lambda s: (s["date"], s["origin"], s["destination"], s["cabin"]))
    return new


# -------------------------------------------------------------- alerting --

def format_alert(new: list[dict], limit: int = 25) -> tuple[str, str]:
    title = f"{len(new)} new BA reward seat{'s' if len(new) != 1 else ''}"
    lines = []
    for s in new[:limit]:
        day = dt.date.fromisoformat(s["date"]).strftime("%a %d %b %Y")
        seats = f"{s['seats']} seat{'s' if s['seats'] != 1 else ''}" if s["seats"] else "seats"
        lines.append(f"{s['origin']}-{s['destination']} {day} {s['cabin']}: {seats} ({s['watch']})")
    if len(new) > limit:
        lines.append(f"...and {len(new) - limit} more")
    lines.append(f"Book: {BA_BOOKING_URL}")
    return title, "\n".join(lines)


def notify_console(title, body):
    print(f"\n=== {title} ===\n{body}\n")


def notify_ntfy(title, body):
    topic_url = os.environ.get("NTFY_TOPIC_URL")
    if not topic_url:
        raise RuntimeError("NTFY_TOPIC_URL is not set")
    headers = {"Title": title, "Tags": "airplane", "Priority": "high", "Click": BA_BOOKING_URL}
    if os.environ.get("NTFY_TOKEN"):
        headers["Authorization"] = f"Bearer {os.environ['NTFY_TOKEN']}"
    req = urllib.request.Request(topic_url, data=body.encode("utf-8"), headers=headers, method="POST")
    urllib.request.urlopen(req, timeout=30).close()


def notify_telegram(title, body):
    token, chat = os.environ.get("TELEGRAM_BOT_TOKEN"), os.environ.get("TELEGRAM_CHAT_ID")
    if not token or not chat:
        raise RuntimeError("TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID must be set")
    data = urllib.parse.urlencode({"chat_id": chat, "text": f"{title}\n\n{body}",
                                   "disable_web_page_preview": "true"}).encode()
    urllib.request.urlopen(f"https://api.telegram.org/bot{token}/sendMessage", data=data, timeout=30).close()


def notify_email(title, body):
    need = ["SMTP_HOST", "SMTP_USER", "SMTP_PASSWORD", "ALERT_EMAIL_TO"]
    missing = [n for n in need if not os.environ.get(n)]
    if missing:
        raise RuntimeError(f"email settings missing: {', '.join(missing)}")
    msg = EmailMessage()
    msg["Subject"] = title
    msg["From"] = os.environ.get("ALERT_EMAIL_FROM", os.environ["SMTP_USER"])
    msg["To"] = os.environ["ALERT_EMAIL_TO"]
    msg.set_content(body)
    port = int(os.environ.get("SMTP_PORT", "587"))
    with smtplib.SMTP(os.environ["SMTP_HOST"], port, timeout=30) as smtp:
        smtp.starttls()
        smtp.login(os.environ["SMTP_USER"], os.environ["SMTP_PASSWORD"])
        smtp.send_message(msg)


NOTIFIERS = {"console": notify_console, "ntfy": notify_ntfy,
             "telegram": notify_telegram, "email": notify_email}


def send_alert(notifiers, title, body) -> list[str]:
    errors = []
    for name in notifiers:
        fn = NOTIFIERS.get(name)
        if fn is None:
            errors.append(f"unknown notifier {name!r}")
            continue
        try:
            fn(title, body)
        except Exception as exc:  # one broken channel must not stop the others
            errors.append(f"{name}: {exc}")
    return errors


# ---------------------------------------------------------------- state --

def load_state(path: Path) -> dict:
    if path.exists():
        return json.loads(path.read_text())
    return {"seats": {}, "last_run": None}


def save_state(path: Path, seats: dict, now: dt.datetime):
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps({"seats": seats, "last_run": now.isoformat(timespec="seconds")},
                              indent=1, sort_keys=True))
    tmp.replace(path)


# ------------------------------------------------------------------ run --

def run_once(cfg: dict, client: SeatsAeroClient, state_path: Path, dry_run=False,
             today: dt.date | None = None) -> list[dict]:
    today = today or dt.date.today()
    state = load_state(state_path)
    first_run = state.get("last_run") is None
    current: dict[str, dict] = {}
    for w in cfg["watches"]:
        legs = [(w.origins, w.destinations)]
        if w.both_directions:
            legs.append((w.destinations, w.origins))
        for origins, dests in legs:
            items = client.search(origins, dests, w.start_date, w.end_date, cfg["sources"],
                                  cfg["carrier"], w.cabins, w.direct_only)
            current.update(extract_seats(items, w, cfg["carrier"]))
    # Forget past dates so the state file stays small.
    previous = {k: v for k, v in state.get("seats", {}).items() if v["date"] >= today.isoformat()}
    new = diff_new(current, previous)
    print(f"[{dt.datetime.now():%Y-%m-%d %H:%M}] {len(current)} open, {len(new)} new, "
          f"{client.calls} API calls")
    if new and (not first_run or cfg["alert_on_first_run"]):
        title, body = format_alert(new)
        if dry_run:
            notify_console(title, body)
        else:
            for err in send_alert(cfg["notifiers"], title, body):
                print(f"alert error: {err}", file=sys.stderr)
    elif new and first_run:
        print("First run: saved what is open now. You'll be alerted to anything new from here on.")
    if not dry_run:
        save_state(state_path, current, dt.datetime.now(dt.timezone.utc))
    return new


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Alert on new British Airways reward seats.")
    ap.add_argument("--config", default="config.toml")
    ap.add_argument("--dry-run", action="store_true", help="print results, send and save nothing")
    ap.add_argument("--test-alert", action="store_true", help="send a test alert and exit")
    ap.add_argument("--loop", type=float, metavar="MINUTES", help="repeat every N minutes")
    args = ap.parse_args(argv)

    cfg = load_config(Path(args.config))
    if args.test_alert:
        errors = send_alert(cfg["notifiers"], "BA reward alerts: test",
                            "If you can read this, alerts are working.")
        for e in errors:
            print(f"alert error: {e}", file=sys.stderr)
        return 1 if errors else 0

    api_key = os.environ.get("SEATS_AERO_API_KEY")
    if not api_key:
        print("Set SEATS_AERO_API_KEY (seats.aero > Settings > API).", file=sys.stderr)
        return 2
    state_path = Path(args.config).resolve().parent / cfg["state_file"]
    while True:
        client = SeatsAeroClient(api_key)
        try:
            run_once(cfg, client, state_path, dry_run=args.dry_run)
        except Exception as exc:
            print(f"check failed: {exc}", file=sys.stderr)
            if not args.loop:
                return 1
        if not args.loop:
            return 0
        time.sleep(max(args.loop, 5) * 60)
        cfg = load_config(Path(args.config))  # pick up edits and roll the date window


if __name__ == "__main__":
    sys.exit(main())
