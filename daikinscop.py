#!/usr/bin/env python3
"""
Heat pump efficiency proxy: electrical kWh per heating degree-day. READ-ONLY.

SCOP is heat delivered over electricity used, and Onecta reports only the
electricity. There is no heat meter, so SCOP cannot be measured here and this
report does not pretend to. What it measures is

    space-heating kWh per heating degree-day, with the room held at a known
    temperature

which moves in the opposite direction to COP and lets one setting be compared
with another. It is only a fair comparison while the room stays where it was,
so every day carries its mean and minimum room temperature: a lower leaving-
water offset that saves 15% of the kWh by letting the house go 1.5 C cold has
saved nothing.

Inputs, all read from files and nothing else:
    .daikin-history.jsonl   ~10-minute snapshots: outdoor, room, leaving water,
                            on/off, offset, room setpoint
    .daikin-daily.json      whole-kWh electricity per calendar day, kept by
                            `daikin.py --snapshot`
    observe.log (optional)  which days had a bonus-slot boost

Writes nothing, commands nothing, needs no credentials or network.

    python3 daikinscop.py                 # last 21 days + summary by offset
    python3 daikinscop.py --days 60 --base 15.5

THE CAVEATS, which are the point of the report:

  * kWh per day is a WHOLE NUMBER. Each day is good to +-0.5 kWh on a total
    of 3-9, so one day says almost nothing. The summary prints the rounding
    uncertainty on every group's figure; do not read a difference smaller
    than that.
  * Days with a bonus-slot boost are grouped apart. The boost raises the room
    setpoint, so those days heat harder for a different reason than the
    offset, and mixing them would credit the offset with the boost's work.
  * A day with more than one offset in it is "mixed" and is left out of every
    group, because it belongs to neither setting.
  * Degree-days come from the unit's own outdoor sensor (whole degrees, and it
    reads warm while the unit runs). Consistent with itself, not with a
    weather station.
  * Today, and any day after the latest snapshot, is ignored. The daily store
    can hold figures for days that have not happened (a stale poll early on a
    Monday labels last week's values onto this week; they are overwritten as
    the days arrive), so a day is trusted only once its snapshots end after it.
"""

from __future__ import annotations

import argparse
import datetime as dt
import io
import json
import math
import re
import sys

from config import log_files, state_path
from heatreport import load_history, sensor

HISTORY_FILE = ".daikin-history.jsonl"
DAILY_FILE = ".daikin-daily.json"
DEFAULT_LOG = "observe.log"

# A snapshot speaks for at most this long after it was taken. The poller runs
# about every ten minutes, but it has gaps, and a reading must not be stretched
# across a four-hour outage as if it were still true.
MAX_HOLD_MINUTES = 30.0

# A day is usable if snapshots cover this much of it, the unit was heating for
# this much of the covered time, and it was cold enough to divide by.
MIN_COVERAGE = 0.80
MIN_ON_FRACTION = 0.50
MIN_HDD = 2.0

BOOSTED = re.compile(r"^(\d{4}-\d{2}-\d{2}) \d{2}:\d{2}:\d{2}\s+\w+\s+daikin: BOOSTED room")

# sd of a value rounded to a whole number: 1/sqrt(12)
ROUNDING_SD = 1.0 / math.sqrt(12.0)


def _point(rec: dict, name: str) -> dict:
    return (rec.get("points") or {}).get(name) or {}


def _setpoint(rec: dict, key: str):
    return (_point(rec, "climateControl").get("setpoints") or {}).get(key)


def day_features(history: list, day: dt.date) -> dict:
    """Time-weighted facts about one calendar day, from its snapshots."""
    start = dt.datetime.combine(day, dt.time.min)
    end = start + dt.timedelta(days=1)
    rows = [r for r in history if start <= r["_t"] < end]
    sums = {"outdoor": [0.0, 0.0], "room": [0.0, 0.0],
            "leaving": [0.0, 0.0], "tank": [0.0, 0.0],
            "setpoint": [0.0, 0.0]}
    on_minutes = 0.0
    covered = 0.0
    offsets = set()
    room_min = None

    for rec, nxt in zip(rows, rows[1:] + [None]):
        until = min(nxt["_t"] if nxt else end, end)
        minutes = min((until - rec["_t"]).total_seconds() / 60.0,
                      MAX_HOLD_MINUTES)
        if minutes <= 0:
            continue
        covered += minutes
        if _point(rec, "climateControl").get("onOffMode") == "on":
            on_minutes += minutes
        for key, value in (
                ("outdoor", sensor(rec, "climateControl", "outdoorTemperature")),
                ("room", sensor(rec, "climateControl", "roomTemperature")),
                ("leaving", sensor(rec, "climateControl", "leavingWaterTemperature")),
                ("tank", sensor(rec, "domesticHotWaterTank", "tankTemperature")),
                ("setpoint", _setpoint(rec, "heating/roomTemperature"))):
            if isinstance(value, (int, float)):
                sums[key][0] += value * minutes
                sums[key][1] += minutes
        room = sensor(rec, "climateControl", "roomTemperature")
        if isinstance(room, (int, float)):
            room_min = room if room_min is None else min(room_min, room)
        offset = _setpoint(rec, "heating/leavingWaterOffset")
        if offset is not None:
            offsets.add(offset)

    def mean(key):
        total, weight = sums[key]
        return total / weight if weight else None

    return {"day": day, "samples": len(rows),
            "coverage": covered / 1440.0,
            "on_fraction": (on_minutes / covered) if covered else 0.0,
            "outdoor": mean("outdoor"), "room": mean("room"),
            "room_min": room_min, "leaving": mean("leaving"),
            "tank": mean("tank"), "setpoint": mean("setpoint"),
            "offset": (next(iter(offsets)) if len(offsets) == 1
                       else ("mixed" if offsets else None))}


def load_daily(path) -> dict:
    try:
        with io.open(path, encoding="utf-8") as handle:
            raw = json.load(handle)
    except (OSError, ValueError):
        return {}
    out = {}
    for key, entry in raw.items():
        try:
            out[dt.date.fromisoformat(key)] = entry
        except ValueError:
            continue
    return out


def boosted_days(lines) -> set:
    days = set()
    for raw in lines:
        m = BOOSTED.match(raw)
        if m:
            days.add(dt.date.fromisoformat(m.group(1)))
    return days


def build_rows(history: list, daily: dict, boosts: set, base: float) -> list:
    """One row per trustworthy day. Untrustworthy days are dropped, not zeroed."""
    if not history:
        return []
    last_day = history[-1]["_t"].date()
    rows = []
    for day in sorted(daily):
        if day >= last_day:                      # today, or not yet happened
            continue
        feat = day_features(history, day)
        if not feat["samples"]:
            continue
        entry = daily[day]
        heat = entry.get("climateControl")
        feat["heat_kwh"] = heat
        feat["dhw_kwh"] = entry.get("domesticHotWaterTank")
        feat["boosted"] = day in boosts
        outdoor = feat["outdoor"]
        feat["hdd"] = max(0.0, base - outdoor) if outdoor is not None else None
        feat["usable"] = bool(
            heat is not None and feat["hdd"] is not None
            and feat["coverage"] >= MIN_COVERAGE
            and feat["on_fraction"] >= MIN_ON_FRACTION
            and feat["hdd"] >= MIN_HDD
            and feat["offset"] not in (None, "mixed"))
        rows.append(feat)
    return rows


def summarise(rows: list) -> list:
    """kWh per degree-day, grouped by (offset, boosted). Ratio of sums, not
    mean of ratios: a mild day with 2 degree-days must not weigh as much as a
    cold one."""
    groups = {}
    for row in rows:
        if not row["usable"]:
            continue
        groups.setdefault((row["offset"], row["boosted"]), []).append(row)
    out = []
    for (offset, boosted), members in sorted(
            groups.items(), key=lambda kv: (kv[0][0], kv[0][1])):
        kwh = sum(r["heat_kwh"] for r in members)
        hdd = sum(r["hdd"] for r in members)
        n = len(members)
        out.append({
            "offset": offset, "boosted": boosted, "days": n,
            "kwh": kwh, "hdd": hdd,
            "per_hdd": kwh / hdd,
            # Rounding alone: n independent whole-number errors, sd 0.29 each.
            "rounding_pm": (ROUNDING_SD * math.sqrt(n)) / hdd,
            "room": sum(r["room"] for r in members) / n,
            "room_min": min(r["room_min"] for r in members
                            if r["room_min"] is not None),
            "leaving": _avg([r["leaving"] for r in members]),
        })
    return out


def _avg(values):
    values = [v for v in values if v is not None]
    return sum(values) / len(values) if values else None


def _fmt(value, spec="{:.1f}", missing="  -"):
    return missing if value is None else spec.format(value)


def print_report(rows: list, groups: list, shown: int, base: float) -> None:
    print(f"\nHeating kWh per degree-day (base {base:g} C)")
    print("-" * 96)
    print(f"{'day':<11}{'off':>4}{'HDD':>6}{'kWh':>5}{'kWh/HDD':>9}"
          f"{'out':>6}{'room':>6}{'min':>6}{'flow':>6}{'sp':>6}"
          f"{'on%':>5}{'cov%':>6}  note")
    for row in rows[-shown:]:
        per = (row["heat_kwh"] / row["hdd"]
               if row["usable"] else None)
        notes = []
        if row["boosted"]:
            notes.append("boost")
        if row["offset"] == "mixed":
            notes.append("mixed offset")
        if not row["usable"]:
            if row["coverage"] < MIN_COVERAGE:
                notes.append("thin data")
            elif row["on_fraction"] < MIN_ON_FRACTION:
                notes.append("heating off")
            elif row["hdd"] is not None and row["hdd"] < MIN_HDD:
                notes.append("too mild")
        print(f"{row['day']!s:<11}{_fmt(row['offset'], '{}'):>4}"
              f"{_fmt(row['hdd']):>6}{_fmt(row['heat_kwh'], '{}'):>5}"
              f"{_fmt(per, '{:.2f}'):>9}{_fmt(row['outdoor']):>6}"
              f"{_fmt(row['room']):>6}{_fmt(row['room_min']):>6}"
              f"{_fmt(row['leaving']):>6}{_fmt(row['setpoint']):>6}"
              f"{100 * row['on_fraction']:>5.0f}{100 * row['coverage']:>6.0f}"
              f"  {', '.join(notes)}")

    print("\nBy leaving-water offset (usable days only)")
    print("-" * 96)
    if not groups:
        print("  no usable days yet")
        return
    print(f"{'offset':>7}{'boost':>7}{'days':>6}{'kWh':>6}{'HDD':>7}"
          f"{'kWh/HDD':>10}{'+-round':>9}{'room':>7}{'room min':>10}"
          f"{'flow':>7}")
    for g in groups:
        print(f"{g['offset']:>7}{'yes' if g['boosted'] else 'no':>7}"
              f"{g['days']:>6}{g['kwh']:>6}{g['hdd']:>7.1f}"
              f"{g['per_hdd']:>10.3f}{g['rounding_pm']:>9.3f}"
              f"{g['room']:>7.1f}{g['room_min']:>10.1f}"
              f"{_fmt(g['leaving']):>7}")
    print("\n  +-round is the uncertainty from whole-kWh rounding ALONE. Two")
    print("  groups differ only if their gap exceeds both, AND the room")
    print("  temperature held. A lower offset that lets the room slip is not")
    print("  an efficiency gain.")
    if len({g["offset"] for g in groups}) < 2:
        print("\n  Only one offset in the data so far -- this is the BASELINE.")
        print("  Change the offset, wait a fortnight of cold weather, and run")
        print("  this again.")


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Heat pump kWh per degree-day. Read-only.")
    parser.add_argument("--history", default=str(state_path(HISTORY_FILE)))
    parser.add_argument("--daily", default=str(state_path(DAILY_FILE)))
    parser.add_argument("--log", default=DEFAULT_LOG)
    parser.add_argument("--days", type=int, default=21,
                        help="how many recent days to list (default 21)")
    parser.add_argument("--base", type=float, default=15.5,
                        help="degree-day base temperature, C (default 15.5)")
    args = parser.parse_args()

    history = load_history(args.history)
    daily = load_daily(args.daily)
    if not history or not daily:
        print(f"need both {args.history} and {args.daily}", file=sys.stderr)
        return 1

    lines = []
    for path in log_files(args.log):
        try:
            lines += io.open(path, encoding="utf-8",
                             errors="replace").readlines()
        except OSError:
            continue
    if not lines:
        print(f"no agent log at {args.log}: boost days cannot be flagged",
              file=sys.stderr)

    rows = build_rows(history, daily, boosted_days(lines), args.base)
    print_report(rows, summarise(rows), args.days, args.base)
    return 0


if __name__ == "__main__":
    sys.exit(main())
