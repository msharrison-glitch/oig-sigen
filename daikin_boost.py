#!/usr/bin/env python3
"""
Warm the house during an IOG bonus slot, then put the Daikin back.

A bonus slot prices the WHOLE PROPERTY at the off-peak rate, and the heat pump
is the biggest deferrable load after the car. So while a confirmed bonus slot
is live this raises the Daikin's ROOM setpoint (23 C by default), and when the
slot ends it puts the setpoint back to what the owner's own schedule says.

This is the only module that writes to the Daikin. daikin.py stays read-only
on purpose and test_daikin.py asserts it; the narrow write lives here so that
guarantee survives. What it can touch is ONE value: the heating room-
temperature setpoint, clamped to the unit's own range. It never edits the
schedule, switches the unit off, or touches hot water.

What was measured on the real unit, 2026-11-12 (not assumed):

  * A PATCH to the roomTemperature setpoint returns 204 and shows in the next
    read within 90 s. A read straight after a write is STALE.
  * It is an OVERRIDE: the schedule stays enabled and keeps its selection, and
    nothing restores the old value until the schedule's next action. The owner's
    schedule has two actions a day (00:00 -> 23 C, 05:30 -> 20 C), so a daytime
    boost would otherwise last until midnight. Hence the restore below.

Design, and why:

  * The restore target is what the SCHEDULE says for that moment, not the value
    read when the slot opened. A slot beside a schedule change (05:30) would
    otherwise capture the wrong one. It is looked a couple of minutes ahead, so
    a slot ending just before the schedule goes warm does not drop and re-raise.
  * It boosts only when the setpoint EQUALS the scheduled value. Anything else
    means the owner has set it by hand, and the owner wins -- the same rule as
    the Sigen stand-down. If the schedule is disabled, or the unit is off, it
    does nothing: it would not know what to restore to.
  * The record of how to undo it is written BEFORE the write, so a crash leaves
    something for --deadman (or the next tick) to act on. A boost that outlives
    its slot costs heating at the wrong time, never safety, but it is exactly
    the quiet failure this project keeps meeting.
  * API calls are rationed. Onecta allows 200 a day per application and this
    account was seen at 125 spent by evening with nothing of ours running. A
    slot costs about 4: one read and one write to start, the same to stop, and
    one read to confirm. Holding costs none (a local file touch), and the
    schedule is cached so "already warm by schedule" is decided without a call.
  * Nothing here may raise into the agent. Every failure becomes a log line.

    python3 daikin_boost.py --status     # the record and what the unit says
    python3 daikin_boost.py --deadman    # restore if a boost outlived its slot
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import sys
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone

import daikin
from config import ConfigError, load_env, state_path
from octopus import LOCAL_TZ

log = logging.getLogger("daikin_boost")

RECORD_FILE = ".daikin-boost.json"

DEFAULT_BOOST_C = 23.0
# The one thing this module will ever write, spelled out so a test can pin it.
SETPOINT = "roomTemperature"
MIN_C, MAX_C = 12.0, 30.0           # the unit's own range, checked again here

# A boost that outlives its slot by this long is the deadman's business.
GRACE = 300.0
# Look this far ahead when choosing what to put back, so a slot ending just
# before a schedule change does not drop the setpoint for a moment.
RESTORE_LOOKAHEAD = 120.0
# The API returns stale data for a while after a write. 90 s was enough on the
# day it was measured.
VERIFY_AFTER = 90.0
VERIFY_TRIES = 3
RETRY_AFTER = 120.0                 # after any failed call, leave it alone

DAYS = ("monday", "tuesday", "wednesday", "thursday", "friday", "saturday",
        "sunday")


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


# --------------------------------------------------------------------------
# reading the unit
# --------------------------------------------------------------------------

@dataclass
class Reading:
    """What one GET tells us about the space-heating zone."""
    device_id: str
    embedded_id: str
    on: bool
    control_mode: str | None
    operation_mode: str
    setpoint: float | None
    min_c: float
    max_c: float
    schedule_enabled: bool
    # weekday name -> sorted [(seconds since midnight, setpoint C)]
    actions: dict[str, list[tuple[int, float]]] = field(default_factory=dict)

    @property
    def path(self) -> str:
        return f"/operationModes/{self.operation_mode}/setpoints/{SETPOINT}"


def _seconds(clock: str) -> int:
    h, m, *rest = (int(p) for p in clock.split(":"))
    return h * 3600 + m * 60 + (rest[0] if rest else 0)


def parse(payload: list) -> Reading:
    """Pull the heating zone out of the gateway-devices payload."""
    for device in payload:
        for point in device.get("managementPoints", []):
            if point.get("managementPointType") != "climateControl":
                continue
            op = (point.get("operationMode") or {}).get("value") or "heating"
            setpoints = ((point.get("temperatureControl") or {}).get("value")
                         or {}).get("operationModes", {}).get(op, {}) \
                .get("setpoints", {})
            spec = setpoints.get(SETPOINT) or {}
            mode = (point.get("schedule") or {}).get("value", {}) \
                .get("modes", {}).get(op, {})
            enabled = bool((mode.get("enabled") or {}).get("value"))
            current = (mode.get("currentSchedule") or {}).get("value")
            raw = ((mode.get("schedules") or {}).get(current) or {}) \
                .get("actions") or {}
            actions: dict[str, list[tuple[int, float]]] = {}
            for day, steps in raw.items():
                items = []
                for clock, body in (steps or {}).items():
                    value = (body or {}).get(SETPOINT)
                    if value is not None:
                        items.append((_seconds(clock), float(value)))
                actions[day.lower()] = sorted(items)
            value = spec.get("value")
            return Reading(
                device_id=device["id"],
                embedded_id=point["embeddedId"],
                on=(point.get("onOffMode") or {}).get("value") == "on",
                control_mode=(point.get("controlMode") or {}).get("value"),
                operation_mode=op,
                setpoint=float(value) if value is not None else None,
                min_c=float(spec.get("minValue", MIN_C)),
                max_c=float(spec.get("maxValue", MAX_C)),
                schedule_enabled=enabled,
                actions=actions)
    raise daikin.DaikinError("no climateControl management point in payload")


def scheduled_setpoint(actions: dict, when: datetime) -> float | None:
    """What the schedule says the setpoint is at `when`, or None if it has no
    action at all. The value in force is the last action at or before now,
    which may be from an earlier day: the schedule's 05:30 action is still in
    force at 23:00."""
    local = when.astimezone(LOCAL_TZ)
    today = local.weekday()
    now_s = local.hour * 3600 + local.minute * 60 + local.second
    for back in range(8):
        steps = actions.get(DAYS[(today - back) % 7]) or []
        if back == 0:
            steps = [s for s in steps if s[0] <= now_s]
        if steps:
            return steps[-1][1]
    return None


# --------------------------------------------------------------------------
# writing to the unit
# --------------------------------------------------------------------------

class OnectaApi:
    """The two calls this module needs. Tests substitute a fake."""

    def __init__(self, env: dict) -> None:
        self.env = env

    def read(self) -> tuple[Reading, str | None]:
        payload, remaining = daikin.gateway_devices(self.env)
        return parse(payload), remaining

    def write(self, reading: Reading, value: float) -> None:
        if not (MIN_C <= value <= MAX_C):
            raise daikin.DaikinError(
                f"refusing to write {value}: outside {MIN_C}-{MAX_C}")
        if not (reading.min_c <= value <= reading.max_c):
            raise daikin.DaikinError(
                f"refusing to write {value}: the unit allows "
                f"{reading.min_c}-{reading.max_c}")
        url = (f"{daikin.API_BASE}/v1/gateway-devices/{reading.device_id}"
               f"/management-points/{reading.embedded_id}"
               f"/characteristics/temperatureControl")
        body = json.dumps({"value": value, "path": reading.path}).encode()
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


# --------------------------------------------------------------------------
# the record: how to undo what we did
# --------------------------------------------------------------------------

def read_record() -> dict | None:
    try:
        with open(state_path(RECORD_FILE), encoding="utf-8") as handle:
            data = json.load(handle)
        return data if isinstance(data, dict) else None
    except (OSError, ValueError):
        return None


def write_record(record: dict) -> None:
    path = state_path(RECORD_FILE)
    tmp = f"{path}.tmp"
    with open(tmp, "w", encoding="utf-8") as handle:
        json.dump(record, handle, indent=1)
    os.replace(tmp, path)


def clear_record() -> None:
    try:
        os.remove(state_path(RECORD_FILE))
    except OSError:
        pass


# --------------------------------------------------------------------------
# the controller
# --------------------------------------------------------------------------

class HeatBoost:
    """Driven once per agent tick with the slot (if any) that should be warm."""

    def __init__(self, api, boost_c: float = DEFAULT_BOOST_C,
                 dry_run: bool = False) -> None:
        if not (MIN_C <= boost_c <= MAX_C):
            raise ValueError(f"boost temperature must be {MIN_C}-{MAX_C}")
        self.api = api
        self.boost_c = float(boost_c)
        self.dry_run = dry_run
        self._schedule: tuple[bool, dict] | None = None   # (enabled, actions)
        self._skipped: set[str] = set()
        self._retry_after: datetime | None = None
        self._said_warm: set[str] = set()

    # -- the one entry point ---------------------------------------------

    def tick(self, slot, now: datetime) -> str:
        """`slot` is the confirmed bonus slot that should be warm now, or
        None. Never raises."""
        try:
            return self._tick(slot, now)
        except daikin.RateLimited as exc:
            self._retry_after = now + timedelta(minutes=30)
            log.warning("daikin: %s -- will not retry for 30 min", exc)
            return "daikin: rate limited"
        except Exception as exc:                      # noqa: BLE001
            self._retry_after = now + timedelta(seconds=RETRY_AFTER)
            log.warning("daikin: %s -- will retry", exc)
            return "daikin: error"

    def _tick(self, slot, now: datetime) -> str:
        record = read_record()
        if slot is None:
            if record is None:
                return "idle"
            if self._backing_off(now):
                return "daikin: backing off"
            return self._finish(record, now)
        if record is not None:
            if record.get("phase") == "restoring":
                # Still putting the last one back; start nothing new yet.
                if self._backing_off(now):
                    return "daikin: backing off"
                return self._finish(record, now)
            if record.get("unconfirmed"):
                if self._backing_off(now):
                    return "daikin: backing off"
                return self._confirm_boost(record)
            self._roll(record, slot)
            return "daikin: holding"
        key = slot.start.isoformat()
        if key in self._skipped or self._backing_off(now):
            return "idle"
        return self._start(slot, now, key)

    def _backing_off(self, now: datetime) -> bool:
        return self._retry_after is not None and now < self._retry_after

    # -- start -----------------------------------------------------------

    def _scheduled(self, now: datetime) -> float | None:
        if self._schedule is None or not self._schedule[0]:
            return None
        return scheduled_setpoint(self._schedule[1], now)

    def _start(self, slot, now: datetime, key: str) -> str:
        # Free check first: if the schedule already has the house this warm,
        # there is nothing to do and nothing to spend a call on. Re-evaluated
        # every tick, so a schedule step into the slot is noticed at once.
        warm = self._scheduled(now)
        if warm is not None and warm >= self.boost_c:
            if key not in self._said_warm:
                self._said_warm.add(key)
                log.info("daikin: schedule already holds %.1f C -- nothing to "
                         "do for this slot", warm)
            return "daikin: already warm"

        reading, remaining = self.api.read()
        self._schedule = (reading.schedule_enabled, reading.actions)
        if remaining is not None:
            log.info("daikin: %s API requests left today", remaining)

        def skip(why: str, remember: bool = True) -> str:
            log.info("daikin: not boosting -- %s", why)
            if remember:
                self._skipped.add(key)
            return "daikin: skipped"

        if not reading.on:
            return skip("heating is switched off")
        if reading.control_mode != SETPOINT or reading.setpoint is None:
            return skip(f"unit is not on a room setpoint "
                        f"(control mode {reading.control_mode})")
        if not reading.schedule_enabled:
            return skip("the schedule is disabled, so there is no way to "
                        "know what to put back")
        wanted = scheduled_setpoint(reading.actions, now)
        if wanted is None:
            return skip("the schedule has no setpoint action")
        if wanted >= self.boost_c:
            self._said_warm.add(key)
            log.info("daikin: schedule already holds %.1f C -- nothing to do "
                     "for this slot", wanted)
            return "daikin: already warm"
        if reading.setpoint != wanted:
            return skip(f"setpoint is {reading.setpoint:g} C but the "
                        f"schedule says {wanted:g} C -- set by hand, leaving "
                        f"it")
        if self.dry_run:
            return f"daikin: WOULD BOOST to {self.boost_c:g} C"

        # Record BEFORE the write, exactly as the Sigen paths do.
        write_record({
            "phase": "boosted",
            "boost": self.boost_c,
            "restore_to": wanted,
            "slot_end": slot.end.isoformat(),
            "expires_at": (slot.end + timedelta(seconds=GRACE)).isoformat(),
            "pid": os.getpid(),
        })
        try:
            self.api.write(reading, self.boost_c)
        except Exception:
            # A timeout does not mean the write failed, so the record STAYS:
            # if it landed the house is boosted and something must restore it.
            # Flagged, so the next tick reads the unit and settles which.
            record = read_record() or {}
            record["unconfirmed"] = True
            write_record(record)
            raise
        log.info("daikin: BOOSTED room setpoint %g -> %g C for the bonus slot "
                 "(schedule will want %g C afterwards)",
                 wanted, self.boost_c, wanted)
        return f"daikin: BOOSTED to {self.boost_c:g} C"

    def _confirm_boost(self, record: dict) -> str:
        """A write errored and we could not tell whether it landed. Look."""
        reading, _ = self.api.read()
        self._schedule = (reading.schedule_enabled, reading.actions)
        if reading.setpoint == float(record.get("boost", self.boost_c)):
            record.pop("unconfirmed", None)
            write_record(record)
            log.info("daikin: the write had landed after all -- boosted")
            return "daikin: BOOSTED (confirmed late)"
        clear_record()
        log.info("daikin: the boost did not land (setpoint is %s); nothing "
                 "owed", reading.setpoint)
        return "daikin: boost did not land"

    def _roll(self, record: dict, slot) -> None:
        """Alive and holding: push the deadline out. A local file only."""
        record["slot_end"] = slot.end.isoformat()
        record["expires_at"] = (slot.end
                                + timedelta(seconds=GRACE)).isoformat()
        record["pid"] = os.getpid()
        write_record(record)

    # -- finish ----------------------------------------------------------

    def _finish(self, record: dict, now: datetime) -> str:
        boost = float(record.get("boost", self.boost_c))
        if self.dry_run:
            return "daikin: WOULD RESTORE"
        if record.get("phase") == "restoring":
            return self._verify(record, now, boost)

        reading, _ = self.api.read()
        self._schedule = (reading.schedule_enabled, reading.actions)
        target = None
        if reading.schedule_enabled:
            target = scheduled_setpoint(
                reading.actions, now + timedelta(seconds=RESTORE_LOOKAHEAD))
        if target is None:
            target = float(record.get("restore_to", 20.0))

        if reading.setpoint is None or reading.setpoint != boost:
            # Not what we set: the owner (or the schedule) has moved it since.
            # Whatever it is now is theirs; restoring would undo a choice.
            log.info("daikin: setpoint is %s, not our %g C -- someone moved "
                     "it; leaving it alone", reading.setpoint, boost)
            clear_record()
            return "daikin: taken back, left alone"
        if reading.setpoint == target:
            clear_record()
            return "daikin: nothing to restore"
        self.api.write(reading, target)
        record.update(phase="restoring", target=target, tries=1,
                      wrote_at=now.isoformat(),
                      expires_at=(now + timedelta(hours=1)).isoformat())
        write_record(record)
        log.info("daikin: RESTORED room setpoint %g -> %g C", boost, target)
        return f"daikin: RESTORED to {target:g} C"

    def _verify(self, record: dict, now: datetime, boost: float) -> str:
        """Confirm a restore took. A read straight after a write is stale, so
        this waits, and retries a few times before saying so loudly."""
        wrote = datetime.fromisoformat(record["wrote_at"])
        if (now - wrote).total_seconds() < VERIFY_AFTER:
            return "daikin: restoring"
        reading, _ = self.api.read()
        self._schedule = (reading.schedule_enabled, reading.actions)
        target = float(record["target"])
        if reading.setpoint != boost:
            # Back to the target, or moved by someone since: either way ours
            # is done.
            clear_record()
            return "daikin: restore confirmed"
        tries = int(record.get("tries", 1))
        if tries >= VERIFY_TRIES:
            log.error("daikin: setpoint is STILL %g C after %d restores -- "
                      "the house is being held warm. Check the Onecta app, or "
                      "run: python3 daikin_boost.py --deadman", boost, tries)
            return "daikin: RESTORE FAILED"
        self.api.write(reading, target)
        record.update(tries=tries + 1, wrote_at=now.isoformat())
        write_record(record)
        log.warning("daikin: restore did not take; wrote %g C again "
                    "(attempt %d)", target, tries + 1)
        return "daikin: restoring (retry)"

    def release(self, now: datetime | None = None) -> str:
        """On shutdown: do not leave the house boosted. Never raises."""
        record = read_record()
        if record is None or record.get("phase") != "boosted":
            return "idle"
        try:
            return self._finish(record, now or utcnow())
        except Exception as exc:                      # noqa: BLE001
            log.error("daikin: could not restore on shutdown (%s). Run: "
                      "python3 daikin_boost.py --deadman", exc)
            return "daikin: RESTORE FAILED"


# --------------------------------------------------------------------------
# command line
# --------------------------------------------------------------------------

def deadman(api, now: datetime | None = None) -> int:
    """Restore if a boost outlived its slot. Idempotent; safe from cron."""
    now = now or utcnow()
    record = read_record()
    if record is None:
        return 0
    try:
        expires = datetime.fromisoformat(record["expires_at"])
    except (KeyError, ValueError):
        expires = now
    if record.get("phase") == "boosted" and now < expires:
        return 0                    # a live agent is still holding it
    boost = float(record.get("boost", DEFAULT_BOOST_C))
    controller = HeatBoost(api, boost)
    if record.get("phase") == "restoring":
        record["wrote_at"] = (now - timedelta(seconds=VERIFY_AFTER)
                              ).isoformat()
        write_record(record)
    result = controller._finish(record, now)
    print(result)
    return 0 if "FAILED" not in result else 1


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--status", action="store_true",
                        help="show the record and what the unit says")
    parser.add_argument("--deadman", action="store_true",
                        help="restore if a boost outlived its slot")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO,
                        format="%(asctime)s %(levelname)s %(message)s")
    try:
        api = OnectaApi(load_env())
        if args.deadman:
            return deadman(api)
        record = read_record()
        print("record:", json.dumps(record) if record else "none")
        reading, remaining = api.read()
        now = utcnow()
        print(f"unit: on={reading.on} setpoint={reading.setpoint} "
              f"schedule_enabled={reading.schedule_enabled} "
              f"schedule_says={scheduled_setpoint(reading.actions, now)}")
        print(f"requests left today: {remaining}")
        return 0
    except (ConfigError, daikin.DaikinError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
