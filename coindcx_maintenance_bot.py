#!/usr/bin/env python3
"""Read public CoinDCX Statuspage notices and send Telegram messages."""
import argparse
import hashlib
import json
import math
import os
import re
import sys
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from html.parser import HTMLParser
from pathlib import Path
from zoneinfo import ZoneInfo
import xml.etree.ElementTree as ET

BASE = "https://status.coindcx.com"
SUMMARY = BASE + "/api/v2/summary.json"
MAINTENANCES = BASE + "/api/v2/scheduled-maintenances.json"
RSS = BASE + "/history.rss"
IST = ZoneInfo("Asia/Kolkata")
STATE = Path(__file__).resolve().parent / "coindcx_alert_state.json"
REMINDER_MINUTES = 60
ALERT_INCIDENTS = os.environ.get("ALERT_INCIDENTS", "true").lower() == "true"
REQUEST_HEADERS = {"User-Agent": "CoinDCX-Public-Maintenance-Monitor/1.0"}


def fetch(url):
    with urllib.request.urlopen(
        urllib.request.Request(url, headers=REQUEST_HEADERS), timeout=20
    ) as response:
        return response.read()


def fetch_json(url):
    return json.loads(fetch(url))


def parse_dt(value):
    if not value:
        return None
    try:
        result = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        return result if result.tzinfo else result.replace(tzinfo=timezone.utc)
    except (ValueError, TypeError):
        return None


def fmt(value):
    dt = parse_dt(value)
    return dt.astimezone(IST).strftime("%d %b %Y, %I:%M %p IST") if dt else "Not published"


class TextExtractor(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.parts = []

    def handle_data(self, data):
        self.parts.append(data)

    def handle_starttag(self, tag, attrs):
        if tag in {"br", "p", "div", "li"}:
            self.parts.append(" ")

    def handle_endtag(self, tag):
        if tag in {"p", "div", "li"}:
            self.parts.append(" ")


def clean(value):
    parser = TextExtractor()
    parser.feed(str(value or ""))
    return " ".join("".join(parser.parts).split())


def signature(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()


def empty_state():
    return {"events": {}, "rss": {}, "monitor_degraded": False}


def load_state():
    if not STATE.exists():
        return empty_state()
    data = json.loads(STATE.read_text(encoding="utf-8"))
    if not isinstance(data.get("events"), dict) or not isinstance(data.get("rss"), dict):
        raise ValueError("Invalid state file; refusing to reset duplicate protection")
    data.setdefault("monitor_degraded", False)
    return data


def persist(state):
    # Commit only changes, not each check. This file contains no secrets.
    tmp = STATE.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    tmp.replace(STATE)


def send(message):
    token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
    chat_id = os.environ.get("TELEGRAM_CHAT_ID", "").strip()
    if not token or not chat_id:
        raise RuntimeError("Add TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID repository secrets.")
    if not re.fullmatch(r"\d+:[A-Za-z0-9_-]+", token):
        raise RuntimeError("TELEGRAM_BOT_TOKEN format is invalid.")
    payload = json.dumps({
        "chat_id": chat_id,
        "text": message[:3000],
        "link_preview_options": {"is_disabled": True},
    }).encode("utf-8")
    request = urllib.request.Request(
        "https://api.telegram.org/bot" + token + "/sendMessage",
        data=payload,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=20) as response:
            result = json.load(response)
    except urllib.error.HTTPError as error:
        # Never print token-bearing URLs or raw exception objects.
        raise RuntimeError(f"Telegram HTTP {error.code}. Verify token, chat ID and /start.") from None
    except (OSError, ValueError):
        raise RuntimeError("Telegram request failed or returned invalid data.") from None
    if result.get("ok") is not True:
        raise RuntimeError("Telegram rejected the message. Verify the bot and chat ID.")
    print("Telegram message sent.")


def detail(event):
    updates = event.get("incident_updates") or []
    latest = max(updates, key=lambda u: parse_dt(u.get("display_at") or u.get("created_at"))
                 or datetime.min.replace(tzinfo=timezone.utc), default={})
    return clean(latest.get("body"))


def components(event):
    return ", ".join(sorted({clean(c.get("name")) for c in (event.get("components") or [])
                             if c.get("name")})) or "Not specified"


def event_link(event):
    event_id = str(event.get("id", ""))
    return BASE + "/incidents/" + event_id if re.fullmatch(r"[A-Za-z0-9]+", event_id) else BASE


def notify_event(event, kind, state, now):
    event_id = str(event.get("id", ""))
    if not event_id:
        raise ValueError("Statuspage event is missing its ID.")
    key = kind + ":" + event_id
    previous = state["events"].get(key, {})
    status = str(event.get("status", "unknown"))
    name = clean(event.get("name")) or "Unnamed event"
    start = event.get("scheduled_for")
    end = event.get("scheduled_until")
    scope = components(event)
    update = detail(event)
    marker = signature([name, status, start, end, scope, update])
    start_dt = parse_dt(start)
    minutes = (start_dt - now).total_seconds() / 60 if start_dt else None
    reminder_due = kind == "maintenance" and status == "scheduled" and (
        minutes is not None and 0 <= minutes <= REMINDER_MINUTES)
    reminded_start = previous.get("reminded_start")

    labels = {
        "scheduled": "🗓️ COINDCX SCHEDULED MAINTENANCE",
        "in_progress": "⚠️ COINDCX MAINTENANCE IN PROGRESS",
        "verifying": "🔎 COINDCX MAINTENANCE VERIFICATION",
        "completed": "✅ COINDCX MAINTENANCE COMPLETED",
    }
    heading = labels.get(status, "⚠️ COINDCX SERVICE INCIDENT") if kind == "maintenance" else "⚠️ COINDCX SERVICE INCIDENT"
    lines = [heading, "", name, f"Status: {status.replace('_', ' ').title()}"]
    if kind == "maintenance":
        lines += [f"Start: {fmt(start)}", f"End: {fmt(end)}"]
    lines += [f"Affected services: {scope}"]
    if reminder_due:
        lines += [f"Starts in approximately {math.ceil(minutes)} minutes."]
    if update:
        lines += ["", update[:1500]]
    lines += ["", f"Source: {event_link(event)}", f"Checked: {fmt(now.isoformat())}"]

    if marker != previous.get("signature"):
        send("\n".join(lines))
        if reminder_due:
            reminded_start = start
    elif reminder_due and reminded_start != start:
        send("\n".join(["⏰ COINDCX MAINTENANCE REMINDER", "", name,
                         f"Starts in approximately {math.ceil(minutes)} minutes.",
                         f"Start: {fmt(start)}", f"End: {fmt(end)}",
                         f"Affected services: {scope}", event_link(event)]))
        reminded_start = start
    else:
        return
    state["events"][key] = {"signature": marker, "reminded_start": reminded_start,
                            "status": status, "seen_at": now.isoformat()}
    persist(state)


def validate_list(data, name):
    items = data.get(name)
    if not isinstance(items, list) or any(not isinstance(item, dict) for item in items):
        raise ValueError(f"Invalid Statuspage {name} response.")
    return items


def status_checks(state, now):
    summary = fetch_json(SUMMARY)
    maintenance = validate_list(summary, "scheduled_maintenances")
    incidents = validate_list(summary, "incidents")
    # The summary includes upcoming and active events. The history endpoint
    # is checked separately so we can detect completion of previously seen events.
    return maintenance, incidents


def check_completion(state, now):
    try:
        history = validate_list(fetch_json(MAINTENANCES), "scheduled_maintenances")
    except (OSError, ValueError, TypeError, AttributeError):
        print("WARNING: maintenance history unavailable; completion checks deferred.")
        return
    for event in history:
        key = "maintenance:" + str(event.get("id", ""))
        if event.get("status") == "completed" and key in state["events"]:
            if state["events"][key].get("status") != "completed":
                notify_event(event, "maintenance", state, now)


def safe_rss_link(value):
    try:
        parsed = urllib.parse.urlsplit(value or "")
        if parsed.scheme == "https" and parsed.hostname == "status.coindcx.com":
            return value
    except ValueError:
        pass
    return BASE


def rss_checks(state, now):
    from email.utils import parsedate_to_datetime
    root = ET.fromstring(fetch(RSS))
    channel = root.find("channel")
    if channel is None:
        raise ValueError("RSS channel missing")
    items = channel.findall("item")
    for item in reversed(items):
        title = clean(item.findtext("title"))
        description = clean(item.findtext("description"))
        try:
            dt = parsedate_to_datetime(item.findtext("pubDate") or "")
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
        except (ValueError, TypeError, OverflowError):
            continue
        # Never replay the historical feed after installation.
        if dt < now - timedelta(days=2) or dt > now + timedelta(hours=1):
            continue
        text = title + " " + description
        # Exclude unrelated maintenance margin terminology.
        match_text = re.sub(r"\bmaintenance\s+margin\b", "", text, flags=re.I)
        maintenance = bool(re.search(r"\bmaintenance\b|\bsystem upgrade\b|\bscheduled downtime\b", match_text, re.I))
        incident = bool(re.search(r"\boutage\b|\bservice disruption\b|\bdegraded\b|\bincident\b", match_text, re.I))
        if not maintenance and not (ALERT_INCIDENTS and incident):
            continue
        link = safe_rss_link(item.findtext("link"))
        item_id = item.findtext("guid") or item.findtext("link") or signature([title, dt.isoformat()])
        key = signature(item_id)
        marker = signature([title, description])
        if state["rss"].get(key) == marker:
            continue
        send("\n".join(["⚠️ COINDCX STATUS UPDATE (RSS BACKUP)", "", title,
                         f"Published: {fmt(dt.isoformat())}", description[:1500],
                         "", "Verify the maintenance window on the official status page.", link]))
        state["rss"][key] = marker
        persist(state)


def check():
    state = load_state()
    now = datetime.now(timezone.utc)
    try:
        maintenance, incidents = status_checks(state, now)
    except (OSError, ValueError, TypeError, AttributeError):
        print("WARNING: CoinDCX summary API unavailable; trying official RSS.")
        if not state["monitor_degraded"]:
            send("⚠️ CoinDCX monitor: structured status API unavailable. Trying the official RSS feed. "
                 "Maintenance timings and advance reminders may be incomplete.\n" + BASE)
            state["monitor_degraded"] = True
            persist(state)
        try:
            rss_checks(state, now)
        except (OSError, ValueError, TypeError, AttributeError, ET.ParseError):
            raise RuntimeError("CoinDCX summary and RSS could not be read. Check Actions logs.") from None
        print("RSS fallback completed; structured monitoring remains degraded.")
        return

    if state["monitor_degraded"]:
        send("✅ CoinDCX monitor: structured status API is responding again.\n" + BASE)
        state["monitor_degraded"] = False
        persist(state)

    for event in maintenance:
        if event.get("status") in {"scheduled", "in_progress", "verifying"}:
            notify_event(event, "maintenance", state, now)
    if ALERT_INCIDENTS:
        for event in incidents:
            if event.get("status") not in {"resolved", "completed", "postmortem"}:
                notify_event(event, "incident", state, now)
    check_completion(state, now)
    print(f"Checked CoinDCX status: {len(maintenance)} maintenance event(s), {len(incidents)} incident(s).")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--mode", choices=["check", "test", "test-and-check"], default="check")
    args = parser.parse_args()
    try:
        if args.mode in {"test", "test-and-check"}:
            send("✅ COINDCX MAINTENANCE BOT — TEST SUCCESSFUL\n\n"
                 "Your Telegram connection is working. This is a test, not a maintenance notice.\n"
                 f"Time: {fmt(datetime.now(timezone.utc).isoformat())}\n{BASE}")
        if args.mode in {"check", "test-and-check"}:
            check()
    except (RuntimeError, ValueError, OSError) as error:
        # RuntimeError messages are authored locally; other exceptions may
        # contain URLs or system paths, so do not print them verbatim.
        print("ERROR:", str(error) if isinstance(error, RuntimeError) else type(error).__name__, file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
