#!/usr/bin/env python3
"""Phone alerts via ntfy: battery low at peak rate, and bonus-slot charging.

Why: an empty battery in the evening means the house imports at peak
(34.96p). Plugging the car in usually gets an Octopus dispatch within
minutes, and a dispatch prices the WHOLE property at off-peak. That is
worth doing, but only a person can do it. Measured on the 2026-12-08
statement: 9.6 kWh of peak import on two evenings (23 and 27 Nov),
about GBP 3.35.

READ-ONLY with respect to the plant. It reads observe.log, never opens a
Modbus connection (see dashboard.py for why a second client is wrong) and
never calls the Sigen cloud. Its only writes are its own state file and
one HTTP POST to ntfy.

Two alerts, each sent once until the battery recovers:
  low    SOC <= BATTERY_ALERT_LOW_PCT (default 10), early enough to act
  empty  SOC <= BATTERY_ALERT_EMPTY_PCT (default 1); the plant reads 0.0
Only between 05:30 and 23:30 (the peak period), and NOT when a dispatch is
live or starts within LOOKAHEAD: then the car is already plugged in and
the price is already cheap, so the alert would be noise. Both re-arm once
SOC climbs past REARM_PCT.

Charge notifications (built 2026-12-12), from the agent's own log lines:
  start   "cloud: selected charging profile"   -> SOC, car power, slot end
  stop    "cloud: restored mode" or "PLANT TAKEN BACK"  -> SOC before/after
  FAILED  "cloud restore FAILED"   -> urgent: the plant may still be
          charging at peak rate until someone runs the deadman
Each is sent once, tracked by a timestamp cursor. The first run only sets
the cursor, so enabling this does not replay history, and an event older
than EVENT_MAX_AGE when first seen (the job was down) is skipped.

A failed send is not recorded as sent, so the next run retries it.

Config (.env):  NTFY_TOPIC (required; unset = do nothing, quietly)
                NTFY_SERVER (default https://ntfy.sh)
                BATTERY_ALERT_LOW_PCT, BATTERY_ALERT_EMPTY_PCT

    python3 battery_alert.py             # one check; run every 5 minutes
    python3 battery_alert.py --dry-run   # decide and print; send/write nothing
    python3 battery_alert.py --test      # send a test notification
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
import urllib.request
from datetime import datetime, time as dtime, timedelta
from pathlib import Path

from config import load_env, state_path

STATE_FILE = state_path(".battery-alert.json")
DEFAULT_SERVER = "https://ntfy.sh"
USER_AGENT = "oig-sigen-battery-alert/1"

PEAK_START = dtime(5, 30)          # IOG guaranteed window is 23:30-05:30
PEAK_END = dtime(23, 30)
STALE_AFTER = timedelta(minutes=15)  # agent ticks every ~5 min when idle
LOOKAHEAD = timedelta(minutes=30)
REARM_PCT = 20.0
TAIL_BYTES = 600_000               # ~5 days of observe.log, DEBUG included

EVENT_MAX_AGE = timedelta(minutes=60)
KWH_PER_PCT = 0.2367               # into the battery per 1% SOC (CLAUDE.md, 30037)

TICK = re.compile(
    r"^(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2})\s+INFO\s+SOC\s+([\d.]+)%")


def read_tail(path: Path, size: int = TAIL_BYTES) -> list[str]:
    with open(path, "rb") as fh:
        fh.seek(0, os.SEEK_END)
        end = fh.tell()
        fh.seek(max(0, end - size))
        data = fh.read()
    lines = data.decode("utf-8", errors="replace").splitlines()
    return lines[1:] if end > size else lines   # first line may be partial


def last_soc(lines) -> tuple[datetime, float] | None:
    for line in reversed(lines):
        m = TICK.match(line)
        if m:
            return (datetime.strptime(m.group(1), "%Y-%m-%d %H:%M:%S"),
                    float(m.group(2)))
    return None


STAMP = r"^(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2})\s+[A-Z]+\s+"
EVENTS = [
    ("start", re.compile(STAMP + r"cloud: selected charging profile")),
    ("stop", re.compile(STAMP + r"cloud: restored mode")),
    ("taken", re.compile(STAMP + r"PLANT TAKEN BACK")),
    ("failed", re.compile(STAMP + r"cloud restore FAILED")),
]
ZAPPI_KW = re.compile(STAMP + r"Zappi: .*?(-?[\d.]+) kW\s*$")
UNTIL = re.compile(STAMP + r"cheap now \[dispatch\].* until (\d{2}:\d{2})")
LINE_TS = re.compile(r"^(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2})")


def _ts(text: str) -> datetime:
    return datetime.strptime(text, "%Y-%m-%d %H:%M:%S")


def charge_events(lines) -> list[dict]:
    """Every charge start/stop/failure in the log, with the context the
    notification needs. Pure: no I/O."""
    out, last_start = [], None
    for i, line in enumerate(lines):
        for kind, rx in EVENTS:
            m = rx.match(line)
            if not m:
                continue
            ev = {"kind": kind, "ts": m.group(1)}
            if kind == "start":
                # The tick logged WITH the start ("-> STARTED charging") is
                # read at the moment of switching. The one before it can be
                # minutes stale while Sigen AI exports at 11 kW: 2026-12-13
                # reported 89% for a start at 84.5%.
                ev["soc"] = _soc_near(lines, i, before=False)
                if ev["soc"] is None:
                    ev["soc"] = _soc_near(lines, i, before=True)
                ev["car_kw"] = _last_before(lines, i, ZAPPI_KW, minutes=3)
                ev["until"] = _until_near(lines, i)
                last_start = ev
            else:
                ev["soc"] = _soc_near(lines, i, before=False)
                if last_start is not None:
                    ev["start_ts"] = last_start["ts"]
                    ev["start_soc"] = last_start["soc"]
                if kind != "failed":
                    last_start = None
            out.append(ev)
            break
    return out


def _soc_near(lines, i, before: bool):
    rng = range(i, -1, -1) if before else range(i, min(len(lines), i + 40))
    for j in rng:
        m = TICK.match(lines[j])
        if m:
            return float(m.group(2))
    return None


def _last_before(lines, i, rx, minutes: int):
    at = _ts(LINE_TS.match(lines[i]).group(1))
    for j in range(i, max(-1, i - 60), -1):
        m = rx.match(lines[j])
        if m:
            if at - _ts(m.group(1)) > timedelta(minutes=minutes):
                return None
            return float(m.group(2))
    return None


def _until_near(lines, i):
    """The slot end the agent was charging towards: the nearest 'cheap now
    [dispatch] ... until HH:MM' within a few lines either side."""
    for j in list(range(i, min(len(lines), i + 15))) + \
            list(range(i - 1, max(-1, i - 15), -1)):
        m = UNTIL.match(lines[j])
        if m:
            return m.group(2)
    return None


def decide_charge(events, cursor, now: datetime, last_line_ts):
    """(events to send, new cursor). No cursor yet = start from the end of
    the log without sending, so turning this on does not replay history."""
    if cursor is None:
        return [], last_line_ts
    fresh = [e for e in events if e["ts"] > cursor]
    send_now = [e for e in fresh if now - _ts(e["ts"]) <= EVENT_MAX_AGE]
    return send_now, max((e["ts"] for e in fresh), default=cursor)


def charge_message(ev) -> tuple[str, str, str, str]:
    """(title, body, priority, tags)."""
    at = ev["ts"][11:16]
    soc = ev.get("soc")
    if ev["kind"] == "start":
        bits = [f"Started {at}"]
        if ev.get("until"):
            bits[0] += f", slot until {ev['until']}"
        if soc is not None:
            bits.append(f"battery {soc:.0f}%")
        if ev.get("car_kw") is not None:
            bits.append(f"car drawing {ev['car_kw']:.1f} kW")
        return ("Bonus slot: battery charging", ", ".join(bits) + ".",
                "low", "zap")
    if ev["kind"] == "failed":
        return ("Charge restore FAILED",
                f"At {at} the agent could not hand the plant back to Sigen AI, "
                "so it may still be charging at peak rate. Check the app, or "
                "run the cloud deadman on the NAS.", "urgent", "rotating_light")
    title = ("Bonus charge ended" if ev["kind"] == "stop"
             else "Bonus charge stopped: plant taken back")
    body = f"Ended {at}"
    start_soc = ev.get("start_soc")
    if ev.get("start_ts"):
        mins = round((_ts(ev["ts"]) - _ts(ev["start_ts"])).total_seconds() / 60)
        body += f" after {mins} min"
    if start_soc is not None and soc is not None:
        gained = soc - start_soc
        body += (f". Battery {start_soc:.0f}% -> {soc:.0f}%"
                 f" (about {max(0.0, gained) * KWH_PER_PCT:.1f} kWh)")
    elif soc is not None:
        body += f". Battery {soc:.0f}%"
    return title, body + ".", "low", "battery"


def in_peak(moment: datetime) -> bool:
    return PEAK_START <= moment.time() < PEAK_END


def dispatch_soon(lines, now: datetime) -> bool:
    """A dispatch live now, or starting within LOOKAHEAD."""
    import dashboard   # deferred: ~1 s to import on the NAS, needed only here
    horizon = now + LOOKAHEAD
    return any(start < horizon and end > now
               for start, end in dashboard.dispatch_coverage(lines))


def load_state(path: Path = STATE_FILE) -> dict:
    try:
        return json.loads(path.read_text())
    except (OSError, ValueError):
        return {}


def save_state(state: dict, path: Path = STATE_FILE) -> None:
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(state))
    os.replace(tmp, path)
    # DSM's Task Scheduler runs this as root (see deploy/synology/README.md);
    # hand the file back so a manual run as the owner can still rewrite it.
    if hasattr(os, "geteuid") and os.geteuid() == 0:
        try:
            st = path.parent.stat()
            os.chown(path, st.st_uid, st.st_gid)
        except OSError:
            pass


def decide(soc: float, when: datetime, now: datetime, state: dict,
           low: float, empty: float, dispatch: bool) -> tuple[str | None, dict, str]:
    """(alert to send or None, new state, reason). Pure: no I/O."""
    state = dict(state)
    if soc >= REARM_PCT and (state.get("low") or state.get("empty")):
        state.pop("low", None)
        state.pop("empty", None)
        return None, state, f"SOC {soc:.1f}% -- re-armed"
    if now - when > STALE_AFTER:
        return None, state, f"last tick {when:%H:%M} is stale -- not judging"
    if not in_peak(now):
        return None, state, "off-peak window"
    if soc > low:
        return None, state, f"SOC {soc:.1f}% above {low:g}%"
    if dispatch:
        return None, state, f"SOC {soc:.1f}% but a dispatch is live or due"
    if soc <= empty and not state.get("empty"):
        return "empty", state, f"SOC {soc:.1f}% -- empty"
    if not state.get("low") and not state.get("empty"):
        return "low", state, f"SOC {soc:.1f}% -- low"
    return None, state, f"SOC {soc:.1f}% -- already alerted"


def message(kind: str, soc: float, when: datetime) -> tuple[str, str, str]:
    """(title, body, priority)."""
    if kind == "empty":
        return (f"Battery empty ({soc:.0f}%)",
                f"Importing at peak rate since about {when:%H:%M}. "
                "No bonus slot is scheduled -- plug the car in to ask "
                "Octopus for one.", "high")
    return (f"Battery low ({soc:.0f}%)",
            "No bonus slot is scheduled and peak rate runs until 23:30. "
            "Plug the car in now to ask Octopus for one.", "default")


def send(server: str, topic: str, title: str, body: str, priority: str,
         timeout: float = 15.0, tags: str = "battery") -> None:
    req = urllib.request.Request(
        f"{server.rstrip('/')}/{topic}", data=body.encode(), method="POST",
        headers={"Title": title, "Priority": priority,
                 "Tags": tags, "User-Agent": USER_AGENT})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        if resp.status >= 300:
            raise OSError(f"ntfy returned HTTP {resp.status}")


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--log", default=str(Path(__file__).with_name("observe.log")))
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--test", action="store_true")
    args = ap.parse_args(argv)

    env = load_env()
    topic = env.get("NTFY_TOPIC", "").strip()
    server = env.get("NTFY_SERVER", "").strip() or DEFAULT_SERVER
    low = float(env.get("BATTERY_ALERT_LOW_PCT") or 10)
    empty = float(env.get("BATTERY_ALERT_EMPTY_PCT") or 1)
    stamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")

    if not topic:
        if args.test or args.dry_run:
            print("NTFY_TOPIC is not set in .env", file=sys.stderr)
            return 1
        return 0   # optional feature; stay quiet when unconfigured

    if args.test:
        send(server, topic, "Battery alert test",
             "If you can read this, battery alerts will reach this phone.",
             "default")
        print(f"{stamp} test notification sent")
        return 0

    lines = read_tail(Path(args.log))
    now = datetime.now()
    state = load_state()
    new_state = dict(state)
    rc = 0

    # Charge start/stop notifications.
    last_line_ts = next((m.group(1) for m in map(LINE_TS.match, reversed(lines))
                         if m), now.strftime("%Y-%m-%d %H:%M:%S"))
    todo, cursor = decide_charge(charge_events(lines),
                                 state.get("charge_cursor"), now, last_line_ts)
    for ev in todo:
        title, body, prio, tags = charge_message(ev)
        if args.dry_run:
            print(f"{stamp} would send: {title} -- {body}")
            continue
        try:
            send(server, topic, title, body, prio, tags=tags)
        except OSError as exc:
            print(f"{stamp} send failed, will retry next run: {exc}")
            # Keep the cursor just before the one that failed.
            cursor = max([e["ts"] for e in todo if e["ts"] < ev["ts"]]
                         + [state.get("charge_cursor") or ""])
            rc = 1
            break
        print(f"{stamp} sent: {title} -- {body}")
    if cursor:
        new_state["charge_cursor"] = cursor

    # Battery-low alerts.
    seen = last_soc(lines)
    if seen is None:
        print(f"{stamp} no SOC line in {args.log}")
    else:
        when, soc = seen
        # Only pay for the dashboard import when it can change the answer.
        need_dispatch = soc <= low and in_peak(now) and now - when <= STALE_AFTER
        dispatch = dispatch_soon(lines, now) if need_dispatch else False
        kind, new_state, reason = decide(soc, when, now, new_state, low, empty,
                                         dispatch)
        print(f"{stamp} {reason}")
        if kind and not args.dry_run:
            title, body, prio = message(kind, soc, when)
            try:
                send(server, topic, title, body, prio)
            except OSError as exc:      # URLError is an OSError
                print(f"{stamp} send failed, will retry next run: {exc}")
                rc = 1
            else:
                new_state[kind] = stamp
                if kind == "empty":
                    new_state.setdefault("low", stamp)   # never "low" after "empty"
                print(f"{stamp} sent: {title}")
    if new_state != state and not args.dry_run:
        save_state(new_state)
    return rc

if __name__ == "__main__":
    sys.exit(main())
