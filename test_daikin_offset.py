#!/usr/bin/env python3
"""
Offline test of the one-shot leaving-water offset writer.

A fake Onecta stands in for the network. What is worth pinning is what stops it
doing damage to a heating system:

  - it refuses to write when it cannot read the current value (no undo);
  - it refuses a value outside the unit's own range or off its step;
  - it writes nothing when the value is already right;
  - it reports NOT CONFIRMED, with a nonzero exit, when the read-back disagrees,
    rather than claiming success on a 204;
  - it can only ever address `leavingWaterOffset` on `temperatureControl`.

    python3 test_daikin_offset.py
"""

from __future__ import annotations

import daikin
import daikin_offset

failures: list = []


def check(label: str, got, want) -> None:
    ok = got == want
    print(f"  {'PASS' if ok else 'FAIL'}  {label:<58} got {got!r}")
    if not ok:
        failures.append(f"{label}: expected {want!r}, got {got!r}")


def payload(value=5, settable=True, **extra):
    spec = {"value": value, "minValue": -10, "maxValue": 10, "stepValue": 1,
            "settable": settable}
    spec.update(extra)
    return [{"id": "dev-1", "managementPoints": [
        {"managementPointType": "domesticHotWaterTank", "embeddedId": "tank"},
        {"managementPointType": "climateControl",
         "embeddedId": "climateControlMainZone",
         "operationMode": {"value": "heating"},
         "temperatureControl": {"value": {"operationModes": {"heating": {
             "setpoints": {"leavingWaterOffset": spec}}}}}}]}]


class FakeApi:
    def __init__(self, value=5, lands=True):
        self.value, self.lands, self.writes = value, lands, []

    def read(self):
        return daikin_offset.parse(payload(self.value)), 190

    def write(self, current, value):
        self.writes.append((current.embedded_id, current.path, value))
        if self.lands:
            self.value = value


def run(api, target):
    return daikin_offset.change(api, target, settle=0, sleep=lambda s: None)


print("parse")
off = daikin_offset.parse(payload(5))
check("finds the heating zone's offset", (off.value, off.embedded_id),
      (5.0, "climateControlMainZone"))
check("addresses the heating operation mode's setpoint",
      off.path, "/operationModes/heating/setpoints/leavingWaterOffset")
check("limits come from the unit", (off.min_value, off.max_value, off.step),
      (-10.0, 10.0, 1.0))
try:
    daikin_offset.parse(payload(5, settable=False))
    check("a read-only offset is refused", "parsed", "refused")
except daikin.DaikinError:
    check("a read-only offset is refused", "refused", "refused")
try:
    daikin_offset.parse([{"id": "x", "managementPoints": []}])
    check("no climateControl is an error", "parsed", "error")
except daikin.DaikinError:
    check("no climateControl is an error", "error", "error")


print("check_target")
def refused(current, target):
    try:
        daikin_offset.check_target(current, target)
        return False
    except daikin.DaikinError:
        return True

check("in range, on step: accepted", refused(off, 3), False)
check("above the unit's maximum: refused", refused(off, 11), True)
check("below the unit's minimum: refused", refused(off, -11), True)
check("off the step: refused", refused(off, 3.5), True)
unknown = daikin_offset.Offset("d", "e", "heating", None, -10, 10, 1)
check("unreadable current value: refused (no undo)", refused(unknown, 3), True)


print("change")
api = FakeApi(5)
check("5 -> 3 succeeds", run(api, 3), 0)
check("exactly one write, to the right place",
      api.writes, [("climateControlMainZone",
                    "/operationModes/heating/setpoints/leavingWaterOffset", 3)])

api = FakeApi(3)
check("already 3: exit 0", run(api, 3), 0)
check("already 3: nothing written", api.writes, [])

api = FakeApi(5, lands=False)
check("read-back disagrees: exit 2, not success", run(api, 3), 2)

api = FakeApi(5)
try:
    run(api, 99)
    check("out-of-range target raises", "no error", "error")
except daikin.DaikinError:
    check("out-of-range target raises", "error", "error")
check("out-of-range target writes nothing", api.writes, [])

check("the only thing it can address is the offset",
      (daikin_offset.CHARACTERISTIC, daikin_offset.SETPOINT),
      ("temperatureControl", "leavingWaterOffset"))


if failures:
    print(f"\n{len(failures)} FAILED")
    for f in failures:
        print("  -", f)
    raise SystemExit(1)
print("\nall passed")
