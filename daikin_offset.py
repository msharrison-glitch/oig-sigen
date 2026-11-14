#!/usr/bin/env python3
"""
Set the Daikin's leaving-water OFFSET, once, and verify it took.

    python3 daikin_offset.py --status          # read only
    python3 daikin_offset.py --set 3           # change it, then read back
    python3 daikin_offset.py --set 5           # and back (the undo)

This is the weather-curve nudge from docs/proposal-ashp-load-shift.md. It is a
MANUAL, ONE-SHOT tool: nothing in the agent calls it, and it writes exactly one
value, `leavingWaterOffset` on the heating zone. `daikin.py` stays read-only
(test_daikin.py asserts it) and `daikin_boost.py` stays the only thing that
touches the room setpoint; this is a separate writer so neither guarantee is
loosened.

What it does and does not do:
  * Reads first and refuses if it cannot see the current offset or the unit's
    own limits. Writing without knowing how to put it back is the mistake this
    project keeps writing down.
  * Refuses a value outside the unit's min/max or off its step.
  * Prints the previous value, which is the undo.
  * Waits for the cloud to catch up before reading back, because a GET straight
    after a PATCH returns the OLD value (measured 2026-11-12).
  * Costs three of the 200 daily Onecta calls: read, write, read back.

An offset only moves the weather curve; it leaves the schedule and the room
setpoint alone, so the boost and the 23:30-05:30 schedule carry on unchanged.

Run it where the Onecta token lives (the NAS), not on a second host: a second
host re-authorising may invalidate the first one's token.
"""

from __future__ import annotations

import argparse
import json
import sys
import time
import urllib.error
import urllib.request
from dataclasses import dataclass

import daikin
from config import ConfigError, load_env

CHARACTERISTIC = "temperatureControl"
SETPOINT = "leavingWaterOffset"
SETTLE_SECONDS = 90          # the cloud shows the new value within ~90 s


@dataclass
class Offset:
    device_id: str
    embedded_id: str
    operation_mode: str
    value: float | None
    min_value: float
    max_value: float
    step: float

    @property
    def path(self) -> str:
        return f"/operationModes/{self.operation_mode}/setpoints/{SETPOINT}"


def parse(payload: list) -> Offset:
    """The heating zone's offset and its limits, from gateway-devices."""
    for device in payload:
        for point in device.get("managementPoints", []):
            if point.get("managementPointType") != "climateControl":
                continue
            op = (point.get("operationMode") or {}).get("value") or "heating"
            spec = (((point.get("temperatureControl") or {}).get("value")
                     or {}).get("operationModes", {}).get(op, {})
                    .get("setpoints", {}).get(SETPOINT))
            if not spec:
                raise daikin.DaikinError(
                    f"this unit exposes no {SETPOINT} in {op} mode")
            if spec.get("settable") is False:
                raise daikin.DaikinError(f"{SETPOINT} is read-only here")
            value = spec.get("value")
            return Offset(
                device_id=device["id"], embedded_id=point["embeddedId"],
                operation_mode=op,
                value=float(value) if value is not None else None,
                min_value=float(spec.get("minValue", -10)),
                max_value=float(spec.get("maxValue", 10)),
                step=float(spec.get("stepValue", 1)))
    raise daikin.DaikinError("no climateControl management point in payload")


def check_target(current: Offset, target: float) -> None:
    """Refuse anything the unit would not itself accept."""
    if current.value is None:
        raise daikin.DaikinError(
            "cannot read the current offset, so there would be no undo")
    if not (current.min_value <= target <= current.max_value):
        raise daikin.DaikinError(
            f"{target:g} is outside the unit's range "
            f"{current.min_value:g} to {current.max_value:g}")
    steps = (target - current.min_value) / current.step
    if abs(steps - round(steps)) > 1e-9:
        raise daikin.DaikinError(
            f"{target:g} is not on the unit's step of {current.step:g}")


class Api:
    """The two calls needed. Tests substitute a fake."""

    def __init__(self, env: dict) -> None:
        self.env = env

    def read(self) -> tuple:
        payload, remaining = daikin.gateway_devices(self.env)
        return parse(payload), remaining

    def write(self, current: Offset, value: float) -> None:
        url = (f"{daikin.API_BASE}/v1/gateway-devices/{current.device_id}"
               f"/management-points/{current.embedded_id}"
               f"/characteristics/{CHARACTERISTIC}")
        shown = int(value) if float(value).is_integer() else value
        body = json.dumps({"value": shown, "path": current.path}).encode()
        request = urllib.request.Request(url, data=body, method="PATCH")
        request.add_header("Authorization",
                           "Bearer " + daikin.access_token(self.env))
        request.add_header("Content-Type", "application/json")
        request.add_header("User-Agent", daikin.USER_AGENT)
        try:
            with urllib.request.urlopen(request,
                                        timeout=daikin.TIMEOUT) as response:
                if response.status not in (200, 202, 204):
                    raise daikin.DaikinError(f"HTTP {response.status}")
        except urllib.error.HTTPError as exc:
            if exc.code == 429:
                raise daikin.RateLimited("429: the 200/day budget is spent")
            detail = exc.read().decode("utf-8", "replace")[:300]
            raise daikin.DaikinError(f"HTTP {exc.code}: {detail}") from exc
        except urllib.error.URLError as exc:
            raise daikin.DaikinError(f"cannot reach Onecta: {exc.reason}") \
                from exc


def change(api, target: float, settle: float = SETTLE_SECONDS,
           sleep=time.sleep) -> int:
    """Read, write, wait, read back. Returns a process exit code."""
    before, remaining = api.read()
    check_target(before, target)
    print(f"offset now {before.value:g} (range {before.min_value:g} to "
          f"{before.max_value:g}, step {before.step:g}); "
          f"{remaining} requests left today")
    if before.value == target:
        print("already there; nothing written")
        return 0
    print(f"writing {target:g}   (undo: --set {before.value:g})")
    api.write(before, target)
    sleep(settle)
    after, _ = api.read()
    if after.value == target:
        print(f"CONFIRMED: offset is {after.value:g}")
        return 0
    print(f"NOT CONFIRMED: the unit reports {after.value} after {settle:g} s. "
          f"The write may still land; run --status before trying again.",
          file=sys.stderr)
    return 2


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--status", action="store_true")
    group.add_argument("--set", type=float, metavar="N",
                       help="new leavingWaterOffset")
    args = parser.parse_args()
    try:
        api = Api(load_env())
        if args.status:
            current, remaining = api.read()
            print(f"leavingWaterOffset {current.value} "
                  f"(range {current.min_value:g} to {current.max_value:g}, "
                  f"step {current.step:g}); {remaining} requests left today")
            return 0
        return change(api, args.set)
    except (ConfigError, daikin.DaikinError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
