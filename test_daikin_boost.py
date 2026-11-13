#!/usr/bin/env python3
"""
Offline test of daikin_boost.py, against a fake Onecta unit.

What has to hold, in rough order of how much it matters:

  * it writes ONE thing -- the heating room setpoint -- and nothing else;
  * it never boosts over a setpoint the owner set by hand, or with the
    schedule disabled, or with the unit off;
  * the record of how to undo a boost exists BEFORE the write;
  * the restore target is what the SCHEDULE says, not what was read earlier;
  * holding costs no API calls, and "already warm by schedule" costs none;
  * no failure raises into the agent;
  * a restore that did not take is retried, then reported loudly.

    python3 test_daikin_boost.py
"""

from __future__ import annotations

import io
import os
import sys
import tempfile
from datetime import datetime, timedelta, timezone

_STATE = tempfile.mkdtemp(prefix="daikin-boost-test-")
os.environ["IOG_STATE_DIR"] = _STATE      # never touch a real record

import daikin
import daikin_boost as B
from octopus import Slot

failures: list[str] = []


def check(label: str, got, want) -> None:
    ok = got == want
    print(f"  {'PASS' if ok else 'FAIL'}  {label:<62} got {got!r}")
    if not ok:
        failures.append(f"{label}: expected {want!r}, got {got!r}")


# Thursday 12 Nov 2026 -- GMT, so local time equals UTC and the arithmetic
# in the assertions can be read straight off the clock.
def at(h: int, m: int = 0, s: int = 0, day: int = 12) -> datetime:
    return datetime(2026, 11, day, h, m, s, tzinfo=timezone.utc)


def slot(start: datetime, minutes: int = 30) -> Slot:
    return Slot(start, start + timedelta(minutes=minutes), "dispatch")


def payload(setpoint=20.0, on=True, enabled=True, mode="roomTemperature",
            actions=None) -> list:
    """The shape of the real Altherma payload, captured 2026-11-12."""
    if actions is None:
        steps = {"00:00:00": {"roomTemperature": 23},
                 "05:30:00": {"roomTemperature": 20}}
        actions = {d: steps for d in B.DAYS}
    return [{"id": "dev-1", "managementPoints": [
        {"embeddedId": "climateControlMainZone",
         "managementPointType": "climateControl",
         "onOffMode": {"value": "on" if on else "off"},
         "controlMode": {"value": mode},
         "operationMode": {"value": "heating"},
         "temperatureControl": {"value": {"operationModes": {"heating": {
             "setpoints": {"roomTemperature": {
                 "value": setpoint, "minValue": 12, "maxValue": 30,
                 "stepValue": 0.5}}}}}},
         "schedule": {"value": {"modes": {"heating": {
             "enabled": {"value": enabled},
             "currentSchedule": {"value": "s1"},
             "schedules": {"s1": {"actions": actions}}}}}}},
        {"embeddedId": "domesticHotWaterTank",
         "managementPointType": "domesticHotWaterTank"}]}]


class FakeApi:
    def __init__(self, **kw) -> None:
        self.kw = dict(kw)
        self.setpoint = kw.get("setpoint", 20.0)
        self.reads = 0
        self.writes: list[float] = []
        self.ignore_writes = 0        # swallow this many writes (stale unit)
        self.fail_writes = 0          # raise on this many writes
        self.land_then_fail = False   # write lands, then the call raises
        self.rate_limited = False
        self.record_seen_at_write: list[bool] = []

    def read(self):
        self.reads += 1
        if self.rate_limited:
            raise daikin.RateLimited("429")
        kw = dict(self.kw)
        kw["setpoint"] = self.setpoint
        return B.parse(payload(**kw)), "150"

    def write(self, reading, value):
        self.record_seen_at_write.append(B.read_record() is not None)
        if self.fail_writes:
            self.fail_writes -= 1
            raise daikin.DaikinError("HTTP 500")
        self.writes.append(value)
        if self.ignore_writes:
            self.ignore_writes -= 1
            return
        self.setpoint = value
        if self.land_then_fail:
            raise daikin.DaikinError("timeout")


def fresh(**kw):
    B.clear_record()
    api = FakeApi(**kw)
    return api, B.HeatBoost(api, 23.0)


def main() -> int:
    print("\n== the schedule arithmetic")
    steps = {"00:00:00": {"roomTemperature": 23},
             "05:30:00": {"roomTemperature": 20}}
    parsed = B.parse(payload())
    check("03:00 is in the warm part", B.scheduled_setpoint(parsed.actions, at(3)), 23.0)
    check("05:29:59 is still warm", B.scheduled_setpoint(parsed.actions, at(5, 29, 59)), 23.0)
    check("05:30:00 has dropped", B.scheduled_setpoint(parsed.actions, at(5, 30)), 20.0)
    check("23:00 holds the 05:30 action", B.scheduled_setpoint(parsed.actions, at(23)), 20.0)
    check("00:00:00 is warm", B.scheduled_setpoint(parsed.actions, at(0)), 23.0)
    one_day = B.parse(payload(actions={"monday": {"07:00:00": {"roomTemperature": 21}}}))
    check("no action today: falls back to an earlier day",
          B.scheduled_setpoint(one_day.actions, at(3)), 21.0)
    check("a schedule with no actions at all", B.scheduled_setpoint({}, at(3)), None)
    check("parse reads the unit", (parsed.on, parsed.control_mode, parsed.setpoint,
                                    parsed.schedule_enabled, parsed.min_c, parsed.max_c),
          (True, "roomTemperature", 20.0, True, 12.0, 30.0))

    print("\n== a boost, start to finish")
    api, hb = fresh()
    s = slot(at(20, 0))
    out = hb.tick(s, at(19, 59, 30))
    check("starts: reads once, writes once", (api.reads, api.writes), (1, [23.0]))
    check("action says so", "BOOSTED" in out, True)
    check("the record existed BEFORE the write", api.record_seen_at_write, [True])
    rec = B.read_record()
    check("record holds what to restore to (the schedule's 20)", rec["restore_to"], 20.0)
    check("record phase", rec["phase"], "boosted")
    for t in (at(20, 1), at(20, 10), at(20, 20)):
        out = hb.tick(s, t)
    check("holding costs no API calls", (api.reads, len(api.writes), out),
          (1, 1, "daikin: holding"))
    out = hb.tick(None, at(20, 29, 30))
    check("slot over: reads, restores to the schedule's 20", (api.reads, api.writes), (2, [23.0, 20.0]))
    check("phase is restoring until confirmed", B.read_record()["phase"], "restoring")
    hb.tick(None, at(20, 30))
    check("verification waits out the stale window (no call)", api.reads, 2)
    out = hb.tick(None, at(20, 31, 30))
    check("confirms and clears the record", (B.read_record(), out), (None, "daikin: restore confirmed"))
    check("then idle", hb.tick(None, at(20, 40)), "idle")

    print("\n== it must not fight the owner")
    api, hb = fresh(setpoint=21.5)
    out = hb.tick(slot(at(20)), at(19, 59, 30))
    check("hand-set setpoint: no write, no record", (api.writes, B.read_record()), ([], None))
    reads = api.reads
    hb.tick(slot(at(20)), at(20, 5)); hb.tick(slot(at(20)), at(20, 10))
    check("and it does not re-read every tick for the same slot", api.reads, reads)
    api, hb = fresh(on=False)
    hb.tick(slot(at(20)), at(20)); check("heating off: nothing written", api.writes, [])
    api, hb = fresh(enabled=False)
    hb.tick(slot(at(20)), at(20)); check("schedule disabled: nothing written", api.writes, [])
    api, hb = fresh(mode="leavingWaterTemperature")
    hb.tick(slot(at(20)), at(20)); check("not on a room setpoint: nothing written", api.writes, [])
    api, hb = fresh()
    hb.tick(slot(at(20)), at(20))                      # boosted
    api.setpoint = 21.0                                # owner changes it mid-slot
    out = hb.tick(None, at(20, 30))
    check("owner moved it during the boost: left alone, record dropped",
          (api.writes, B.read_record(), out), ([23.0], None, "daikin: taken back, left alone"))

    print("\n== already warm by schedule costs nothing")
    api, hb = fresh(setpoint=23.0)
    outs = [hb.tick(slot(at(2)), at(1, 59, 30 + i)) for i in range(3)]
    check("night slot: one read to learn the schedule, then none",
          (api.reads, api.writes, outs[-1]), (1, [], "daikin: already warm"))
    print("\n== a slot beside a schedule change")
    api, hb = fresh(setpoint=23.0)
    s = slot(at(5, 30), 60)
    hb.tick(s, at(5, 29, 30))
    check("05:29:30 the schedule still holds 23: nothing to do", api.writes, [])
    api.setpoint = 20.0                                # the 05:30 action fires
    hb.tick(s, at(5, 30, 40))
    check("05:30:40 it has dropped: boosts without waiting for the next slot",
          api.writes, [23.0])
    print("\n== the restore looks ahead")
    two_step = {d: {"00:00:00": {"roomTemperature": 20},
                    "23:30:00": {"roomTemperature": 23}} for d in B.DAYS}
    api, hb = fresh(actions=two_step)
    s = slot(at(23, 0))
    hb.tick(s, at(22, 59, 30))
    check("boosted at 23:00 against a 20 C schedule", api.writes, [23.0])
    out = hb.tick(None, at(23, 29, 30))
    check("slot ends just before the schedule goes warm: no drop and re-raise",
          (api.writes, out), ([23.0], "daikin: nothing to restore"))

    print("\n== failure never reaches the agent")
    api, hb = fresh(); api.rate_limited = True
    out = hb.tick(slot(at(20)), at(20))
    check("rate limited: a string, not an exception", out, "daikin: rate limited")
    check("and it stays quiet for 30 minutes", (hb.tick(slot(at(20)), at(20, 10)), api.reads), ("idle", 1))
    api, hb = fresh(); api.fail_writes = 1
    out = hb.tick(slot(at(20)), at(20))
    check("write error: a string, record kept as unconfirmed", (out, B.read_record()["unconfirmed"]), ("daikin: error", True))
    out = hb.tick(slot(at(20)), at(20, 1))
    check("backs off rather than hammering", out, "daikin: backing off")
    out = hb.tick(slot(at(20)), at(20, 3))
    check("later: the unit never changed, so nothing is owed", (out, B.read_record()), ("daikin: boost did not land", None))
    api, hb = fresh(); api.land_then_fail = True
    hb.tick(slot(at(20)), at(20))
    out = hb.tick(slot(at(20)), at(20, 3))
    check("a timeout that actually landed is noticed and still restored",
          out, "daikin: BOOSTED (confirmed late)")
    api.land_then_fail = False
    out = hb.tick(None, at(20, 30))
    check("...and restored at the end", (api.writes[-1], out), (20.0, "daikin: RESTORED to 20 C"))

    print("\n== a restore that does not take")
    api, hb = fresh()
    hb.tick(slot(at(20)), at(20))
    api.ignore_writes = 2                              # unit ignores the next two
    hb.tick(None, at(20, 30))
    hb.tick(None, at(20, 32))
    check("still boosted after 90 s: writes again", api.writes[-1], 20.0)
    check("second attempt recorded", B.read_record()["tries"], 2)
    out = hb.tick(None, at(20, 34))
    check("a third attempt then lands", (api.setpoint, out), (20.0, "daikin: restoring (retry)"))
    out = hb.tick(None, at(20, 36))
    check("confirmed", (out, B.read_record()), ("daikin: restore confirmed", None))
    api, hb = fresh()
    hb.tick(slot(at(20)), at(20))
    api.ignore_writes = 99
    t = at(20, 30)
    outs = []
    for i in range(6):
        outs.append(hb.tick(None, t + timedelta(minutes=2 * i)))
    check("gives up loudly after three tries, keeping the record",
          ("daikin: RESTORE FAILED" in outs, B.read_record() is not None), (True, True))

    print("\n== dry run, deadman, shutdown")
    api, hb = fresh(); hb.dry_run = True
    out = hb.tick(slot(at(20)), at(20))
    check("dry run: says what it would do, writes and records nothing",
          ("WOULD BOOST" in out, api.writes, B.read_record()), (True, [], None))
    api, hb = fresh()
    hb.tick(slot(at(20)), at(20))
    check("deadman: a live boost is left alone", (B.deadman(api, at(20, 10)), api.writes), (0, [23.0]))
    rc = B.deadman(api, at(21, 0))
    check("deadman: an expired boost is restored", (rc, api.writes[-1]), (0, 20.0))
    check("deadman: nothing to do without a record", (B.clear_record(), B.deadman(api)), (None, 0))
    api, hb = fresh()
    hb.tick(slot(at(20)), at(20))
    check("release on shutdown restores", ("RESTORED" in hb.release(at(20, 5)), api.writes[-1]), (True, 20.0))
    check("release with nothing held is a no-op", hb.release(), "idle")

    print("\n== what it is allowed to write")
    try:
        B.HeatBoost(FakeApi(), 31.0)
        check("a boost above the unit's range is refused", "accepted", "ValueError")
    except ValueError:
        check("a boost above the unit's range is refused", "ValueError", "ValueError")
    real = B.OnectaApi({})
    rd = B.parse(payload())
    for bad in (35.0, 5.0):
        try:
            real.write(rd, bad)
            check(f"OnectaApi refuses {bad} before any network call", "wrote", "refused")
        except daikin.DaikinError:
            check(f"OnectaApi refuses {bad} before any network call", "refused", "refused")
    check("the only setpoint it names is the room one", (B.SETPOINT, rd.path),
          ("roomTemperature", "/operationModes/heating/setpoints/roomTemperature"))
    src = io.open(B.__file__, encoding="utf-8").read()
    check("it never names the schedule, hot water or power as a write target",
          [w for w in ("onOffMode\"", "powerfulMode\"", "domesticHotWaterTemperature\"",
                       "leavingWaterOffset\"", "holidayMode\"") if f'characteristics/{w[:-1]}' in src], [])
    check("daikin.py itself is still read-only",
          'method="PATCH"' in io.open(daikin.__file__, encoding="utf-8").read(), False)

    print()
    if failures:
        print(f"{len(failures)} FAILED")
        for f in failures:
            print("  -", f)
        return 1
    print("all passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
