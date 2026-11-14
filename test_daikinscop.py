#!/usr/bin/env python3
"""
Offline test of the heat pump kWh-per-degree-day report.

No network, no files. What is worth pinning is what could make the figure
quietly wrong, because the whole report exists to compare one setting with
another and a biased number would hide or invent a difference:

  - a snapshot speaks for at most MAX_HOLD_MINUTES, so an outage is not
    averaged over as if the last reading still held;
  - today and days after the last snapshot are dropped (the daily store can
    hold figures for days that have not happened);
  - a day with two offsets in it is "mixed" and joins no group;
  - boost days are a separate group from non-boost days;
  - groups are ratio of sums, not mean of ratios;
  - the thin-data / heating-off / too-mild days are excluded, not zeroed.

    python3 test_daikinscop.py
"""

from __future__ import annotations

import datetime as dt

import daikinscop

failures: list = []


def check(label: str, got, want) -> None:
    ok = got == want
    print(f"  {'PASS' if ok else 'FAIL'}  {label:<58} got {got!r}")
    if not ok:
        failures.append(f"{label}: expected {want!r}, got {got!r}")


def near(label: str, got, want, tol=1e-6) -> None:
    ok = got is not None and abs(got - want) <= tol
    print(f"  {'PASS' if ok else 'FAIL'}  {label:<58} got {got!r}")
    if not ok:
        failures.append(f"{label}: expected ~{want!r}, got {got!r}")


def rec(when, outdoor=5.0, room=21.0, offset=5, on="on", sp=21.0):
    return {"_t": when,
            "points": {"climateControl": {
                "onOffMode": on,
                "sensors": {"outdoorTemperature": outdoor,
                            "roomTemperature": room,
                            "leavingWaterTemperature": 30},
                "setpoints": {"heating/leavingWaterOffset": offset,
                              "heating/roomTemperature": sp}},
                "domesticHotWaterTank": {"sensors": {"tankTemperature": 45}}}}


def full_day(day, **kw):
    """A snapshot every 10 minutes, all day."""
    start = dt.datetime.combine(day, dt.time.min)
    return [rec(start + dt.timedelta(minutes=10 * i), **kw)
            for i in range(144)]


D = dt.date


print("day_features: time weighting and the hold cap")
# 00:00 reading at 10 C, then nothing until 05:00 -- 30 min hold only, so the
# 10 C reading must not dominate the day. Then 5 C readings every 10 minutes
# for the rest of it.
day = D(2026, 11, 1)
t0 = dt.datetime.combine(day, dt.time.min)
hist = [rec(t0, outdoor=10.0)]
hist += [rec(t0 + dt.timedelta(hours=5, minutes=10 * i), outdoor=5.0)
         for i in range(114)]            # 05:00 .. 23:50
feat = daikinscop.day_features(hist, day)
# 30 min at 10 C, then 114 readings x 10 min at 5 C = 1140 min
near("outdoor mean weights 30 min at 10 C against 1140 at 5 C",
     feat["outdoor"], (10.0 * 30 + 5.0 * 1140) / 1170.0)
near("coverage counts only held time", feat["coverage"], 1170.0 / 1440.0)

feat = daikinscop.day_features(full_day(day, offset=5), day)
check("one offset reported as that offset", feat["offset"], 5)
near("a full day has coverage 1.0", feat["coverage"], 1.0, 0.01)

mixed = full_day(day, offset=5)[:72] + full_day(day, offset=3)[72:]
check("two offsets in a day is 'mixed'",
      daikinscop.day_features(mixed, day)["offset"], "mixed")


print("build_rows: which days are trusted")
d1, d2, d3, d4 = D(2026, 11, 1), D(2026, 11, 2), D(2026, 11, 3), D(2026, 11, 4)
history = (full_day(d1, outdoor=9.5) + full_day(d2, outdoor=9.5)
           + full_day(d3, outdoor=9.5)[:30]      # thin
           + full_day(d4, outdoor=9.5))          # d4 is the latest day = today
daily = {d1: {"climateControl": 4}, d2: {"climateControl": 5},
         d3: {"climateControl": 4},
         d4: {"climateControl": 3},                 # today: partial
         D(2026, 11, 5): {"climateControl": 9}}     # has not happened
rows = daikinscop.build_rows(history, daily, set(), 15.5)
check("today and the future are dropped", [r["day"] for r in rows],
      [d1, d2, d3])
check("thin data day is kept but not usable",
      [r["usable"] for r in rows], [True, True, False])
near("HDD from mean outdoor", rows[0]["hdd"], 6.0)

off_hist = full_day(d1, outdoor=9.5, on="off") + full_day(d2, outdoor=9.5)
rows = daikinscop.build_rows(off_hist, {d1: {"climateControl": 0}},
                             set(), 15.5)
check("heating-off day is not usable", rows[0]["usable"], False)

mild = full_day(d1, outdoor=15.0) + full_day(d2, outdoor=15.0)
rows = daikinscop.build_rows(mild, {d1: {"climateControl": 1}}, set(), 15.5)
check("a mild day (HDD < 2) is not divided by", rows[0]["usable"], False)


print("summarise: ratio of sums, boost apart, mixed excluded")
cold = {"usable": True, "offset": 5, "boosted": False, "heat_kwh": 9,
        "hdd": 10.0, "room": 21.0, "room_min": 20.5, "leaving": 30.0}
mild_day = {"usable": True, "offset": 5, "boosted": False, "heat_kwh": 2,
            "hdd": 4.0, "room": 22.0, "room_min": 21.5, "leaving": 28.0}
boost = dict(cold, boosted=True, heat_kwh=12)
other = dict(cold, offset=3, heat_kwh=7)
unusable = dict(cold, usable=False, heat_kwh=99)
mixed_row = dict(cold, offset="mixed", usable=False)
groups = daikinscop.summarise(
    [cold, mild_day, boost, other, unusable, mixed_row])
by = {(g["offset"], g["boosted"]): g for g in groups}
check("groups are (offset, boosted), nothing else",
      sorted(by), [(3, False), (5, False), (5, True)])
near("ratio of sums: (9+2)/(10+4), not mean of 0.9 and 0.5",
     by[(5, False)]["per_hdd"], 11.0 / 14.0)
check("an unusable day adds nothing", by[(5, False)]["kwh"], 11)
check("boost days are counted apart", by[(5, True)]["kwh"], 12)
near("rounding uncertainty: sd 0.289 per day, root-n, over HDD",
     by[(5, False)]["rounding_pm"], (1 / 12 ** 0.5) * 2 ** 0.5 / 14.0)
near("coldest room reported, not averaged", by[(5, False)]["room_min"], 20.5)


print("boosted_days: reads the agent's own words")
lines = [
    "2026-11-12 20:53:23 INFO    daikin: BOOSTED room setpoint 20 -> 23 C for the bonus slot (x)\n",
    "2026-11-12 20:53:23 INFO    daikin: BOOSTED to 23 C\n",
    "2026-11-12 23:29:38 INFO    daikin: RESTORED room setpoint 23 -> 20 C\n",
    "2026-11-11 21:00:00 INFO    daikin: not boosting -- no confirmed slot\n",
]
check("only a real BOOSTED line marks a day",
      daikinscop.boosted_days(lines), {D(2026, 11, 12)})


if failures:
    print(f"\n{len(failures)} FAILED")
    for f in failures:
        print("  -", f)
    raise SystemExit(1)
print("\nall passed")
