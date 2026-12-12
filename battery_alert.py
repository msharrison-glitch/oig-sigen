#!/usr/bin/env python3
"""Phone alert when the battery runs low at peak rate, via ntfy.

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
        state = {}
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
         timeout: float = 15.0) -> None:
    req = urllib.request.Request(
        f"{server.rstrip('/')}/{topic}", data=body.encode(), method="POST",
        headers={"Title": title, "Priority": priority,
                 "Tags": "battery", "User-Agent": USER_AGENT})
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
    seen = last_soc(lines)
    if seen is None:
        print(f"{stamp} no SOC line in {args.log}")
        return 0
    when, soc = seen
    now = datetime.now()
    # Only pay for the dashboard import when it can change the answer.
    need_dispatch = soc <= low and in_peak(now) and now - when <= STALE_AFTER
    dispatch = dispatch_soon(lines, now) if need_dispatch else False

    state = load_state()
    kind, new_state, reason = decide(soc, when, now, state, low, empty, dispatch)
    print(f"{stamp} {reason}")

    if kind and not args.dry_run:
        title, body, prio = message(kind, soc, when)
        try:
            send(server, topic, title, body, prio)
        except OSError as exc:      # URLError is an OSError
            print(f"{stamp} send failed, will retry next run: {exc}")
            return 1
        new_state[kind] = stamp
        if kind == "empty":
            new_state.setdefault("low", stamp)   # never send "low" after "empty"
        print(f"{stamp} sent: {title}")
    if new_state != state and not args.dry_run:
        save_state(new_state)
    return 0


if __name__ == "__main__":
    sys.exit(main())
