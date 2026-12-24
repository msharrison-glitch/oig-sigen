#!/usr/bin/env python3
"""
Keep the SigenStor charging exactly when Octopus import is cheap.

Every tick this recomputes the desired schedule from octopus.cheap_slots(),
compares it to what the plant is actually doing, and writes only when the two
disagree. It is a reconciliation loop, not a scheduler: there is no queue of
pending actions to get out of step with reality, so a plant that changes
underneath us -- someone poking the app, a restart, a withdrawn dispatch
slot -- is corrected on the next pass rather than silently ignored.

Three constraints shape the whole design:

  * **No watchdog.** A latched charge command outlives the process that set
    it, straight into the peak rate. So this holds a control.Lease, and the
    lease is *short and rolled forward* -- LEASE_TTL_MINUTES, renewed every
    tick -- rather than taken out for the length of the slot. A loop that
    dies stops renewing, and the cron deadman releases it within the TTL.
    This is also how a six-hour off-peak window is covered without ever
    exceeding control.MAX_LEASE_MINUTES.

  * **Actuation takes 18-31 s.** Commands go out COMMAND_LEAD seconds before
    a slot opens and the release goes out RELEASE_LEAD seconds before it
    shuts, so the battery is at setpoint for the whole cheap period and is
    never still importing when the price steps back up.

  * **One second minimum between Modbus requests.** A tick costs ~6 s of
    wall clock in reads alone (six registers). The loop sleeps until the next moment a
    decision could actually change, so it is idle almost all the time.

If Octopus is unreachable the loop falls back to the *guaranteed* 23:30-05:30
window, which needs no API. That is deliberately conservative: a bonus
dispatch slot we cannot confirm is a slot we do not charge on.

Usage:
    python3 reconcile.py --dry-run          # log decisions, write nothing
    python3 reconcile.py                    # run the loop
    python3 reconcile.py --once             # one pass, then exit
    python3 reconcile.py --kw 5 --log-file /var/log/oig.log

Ask for an immediate re-poll the moment you plug the car in, because that
first dispatch starts between the scheduled polls:

    python3 reconcile.py --repoll             # works anywhere
    kill -HUP $(pgrep -f 'reconcile.py')      # Unix, if you can find the pid

--repoll drops a .repoll file beside the other state files and then waits to
watch the agent eat it, so it can tell you whether anything was actually
listening. It exists because the signal does not travel: Windows has no
SIGHUP at all, and on BusyBox hosts -- a Synology NAS, most embedded Linux --
pgrep -f does not match the full command line, so it silently finds nothing.
Run it from the same directory and environment as the agent, or the two will
disagree about where the file lives.
"""

from __future__ import annotations

import argparse
import atexit
import json
import logging
import os
import random
import signal
import sys
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

import control
import registers as R
from config import (ConfigError, env_setting, load_env, poll_seconds,
                    resolve_host, state_path)
from octopus import (LOCAL_TZ, OctopusClient, OctopusError, Slot,
                     merge, off_peak_windows)
from sigen import ModbusError, SigenClient
from zappi import ZappiClient, ZappiError

log = logging.getLogger("reconcile")

# Set by SIGHUP. A flag rather than an exception on purpose: an exception
# raised from a signal handler could land in the middle of a register write,
# and nothing is allowed to interrupt the lease sequence.
_refresh = False

# Granularity of the interruptible sleep. Small enough that SIGHUP and
# SIGTERM feel immediate, large enough to stay idle.
SLEEP_CHUNK = 5.0

# The portable half of SIGHUP: create this file and the sleep loop re-polls
# within SLEEP_CHUNK, then deletes it. Beside the other state files, so
# IOG_STATE_DIR moves it with them.
REPOLL_FILE = state_path(".repoll")
AGENT_LOCK_FILE = state_path(".agent.pid")

# Set when the trigger file cannot be deleted. Without this the loop would
# see it again on every chunk and re-poll forever, hammering Octopus.
_repoll_broken = False

# Longest a tick may sleep. The schedule is also consulted for nearer events,
# so this is an upper bound, not a cadence.
POLL_INTERVAL = 300.0

# --- poll cadences -------------------------------------------------------
#
# Both are overridable from .env, because the trade -- how much peak-rate
# exposure you tolerate against how heavy a guest you are on Octopus's API --
# is a judgement, not a fact.
#
# IOG_POLL_CHARGING_SECONDS: used whenever a slot is LIVE, both while we are
# charging and while we are waiting for the car to start drawing. This is the
# one that matters. Octopus withdraws slots at short notice -- observed two
# minutes after charging began -- and every second between the withdrawal and
# our noticing is imported at the PEAK rate. At the 30 s default, worst-case
# exposure is about 45 s (30 s to notice, 5-25 s to release), which is short
# enough to say plainly: if a slot is withdrawn, charging stops within a
# minute. Going much below this buys little, because at that point most of
# the delay is the plant's own actuation latency rather than detection.
DISPATCH_POLL_INTERVAL = poll_seconds("IOG_POLL_CHARGING_SECONDS", 30.0)

# Two different things need catching, and they need different cadences.
#
# Slot BOUNDARIES are half-hourly, so a confirmation poll at :25 and :55 --
# five minutes before each -- catches them precisely and cheaply.
POLL_MINUTES = (25, 55)

# IOG_POLL_IDLE_SECONDS: used when nothing is happening. It governs how
# quickly a NEW slot is noticed. That matters because the first dispatch
# after plugging in starts within a few minutes of the plug going in and runs
# only to the next half-hour boundary -- plug in at 18:07 for an 18:07-18:30
# slot and a half-hourly poll leaves four usable minutes of it. No money is
# at risk here, only opportunity, which is why the default is looser than the
# charging one. 5 minutes is 288 calls a day: modest for a personal tool.
BASE_POLL_INTERVAL = poll_seconds("IOG_POLL_IDLE_SECONDS", 300.0)

# Everyone running this is on the same tariff, so their slots begin at the
# same moments and synchronised polling from many installations is exactly
# the pattern that gets an API rate-limited. A few seconds of jitter costs
# nothing and spreads the load.
POLL_JITTER_SECONDS = 5.0

# A live slot whose dispatch is not yet confirmed uses the same cadence as
# charging: it is the active case, we simply have not committed yet. Observed
# 2026-08-30: the 23:00-23:30 dispatch was declined at 22:59 because the car
# was Paused, it began drawing shortly after the slot opened, and the
# dispatch completed -- so it was genuinely 4.49p and we sat out nearly all
# of it. Reacting fast here is how that slot gets caught.
CONFIRM_POLL_INTERVAL = DISPATCH_POLL_INTERVAL

# Actuation is 18-31 s, so lead the opening boundary comfortably.
COMMAND_LEAD = 60.0

# Wake this long before a slot opens purely to re-confirm it still exists.
# The schedule churns, and a slot withdrawn between the confirmation and the
# command is one we never start actuating for -- 20-30 s of pointless writes
# and, worse, a charge command for a period that is no longer cheap.
CONFIRM_LEAD = 300.0
# Release is 5-15 s. Give the price boundary a wider berth than that: the
# cost of stopping 30 s early is ~0.04 kWh, the cost of stopping late is
# peak-rate import.
RELEASE_LEAD = 30.0

# How long a CONFIRMED dispatch may ride out an Octopus API error on the last
# schedule we saw, provided the car is visibly being boosted. Octopus returned
# KT-CT-4340 "Unable to fetch planned dispatches" twice on 2026-12-11 in the
# middle of a live dispatch, and each one made the agent hand back a slot the
# car was drawing in. Bounded, because a long outage could hide a withdrawal.
OUTAGE_HOLD_MAX = timedelta(minutes=30)

# Rolling lease. Must stay well under control.MAX_LEASE_MINUTES, and
# comfortably above the renewal cadence so a slow tick never lets it lapse.
LEASE_TTL_MINUTES = 15

def _resume_band() -> float:
    """How far SOC must fall below the target before charging resumes.

    Without a band the release is stateless -- stop at the target, and the
    instant Sigen AI exports the battery a hair below it we acquire again.
    At its 11.8 kW export that is under two minutes. Observed 2026-09-03:
    four acquire/release cycles in twenty minutes, eight cloud mode writes.

    This bounds the switching rather than stopping it, deliberately. The
    cycling is *profitable* -- bought at 4.49p, exported at 13-24p, ~8.4p a
    kWh after the round trip -- so the argument for a band is reliability,
    not economics: every switch is a write to an unofficial API that has
    been seen to accept a request and silently ignore it.
    """
    default = 10.0
    try:
        value = float(load_env().get("IOG_RESUME_BAND_PCT", "") or default)
    except (ValueError, ConfigError):
        return default
    return min(max(value, 0.0), 50.0)


RESUME_BAND_PCT = _resume_band()


def _car_cap_minutes() -> int:
    """The car's daily off-peak allowance, in minutes. 0 turns the guard off.

    Intelligent Octopus Go gives the CAR up to 6 hours of off-peak smart
    charging per day, "measured midday to midday" (Octopus blog, 2026-05-07),
    and an extra dispatch outside 23:30-05:30 prices the HOME off-peak only
    "when it's within your car allowance". Past that, the half hour bills at
    the standard rate even though Octopus is still dispatching the car. Seen
    on this account 2026-12-23: the Zappi offers Charge Cap (currently off).
    """
    default = 6.0
    try:
        value = float(load_env().get("IOG_CAR_CAP_HOURS", "") or default)
    except (ValueError, ConfigError):
        value = default
    return int(round(min(max(value, 0.0), 24.0) * 60))


CAR_CAP_MINUTES = _car_cap_minutes()
# Safety margin: myenergi's per-minute history trails real time by a few
# minutes, and being a little early costs a half hour of cheap battery charge
# where being late costs that half hour at peak.
CAR_CAP_MARGIN_MIN = 10
CAR_CAP_REFRESH = timedelta(minutes=5)
# A minute counts as smart charging at >= 1 kW average from the grid boost
# channel. Only `h<phase>b`: an Octopus dispatch records there, while a manual
# Fast boost on 2026-12-16 recorded as `h1d` -- and Octopus does not count a
# boost (or solar) towards the allowance either.
CAR_MINUTE_JOULES = 60_000


def cap_day_start(now: datetime) -> datetime:
    """Start of the allowance day containing `now`: the latest local noon."""
    local = now.astimezone(LOCAL_TZ)
    noon = local.replace(hour=12, minute=0, second=0, microsecond=0)
    if local < noon:
        noon -= timedelta(days=1)
    return noon.astimezone(timezone.utc)


def car_charge_minutes(rows, start: datetime, end: datetime) -> int:
    """Minutes in [start, end) in which the car took smart charge.

    `rows` are myenergi cgi-jday per-minute records, which are in UTC and
    omit zero fields (no `hr` means hour 0). Pure: no I/O.
    """
    count = 0
    for row in rows:
        try:
            stamp = datetime(int(row["yr"]), int(row["mon"]), int(row["dom"]),
                             int(row.get("hr", 0)), int(row.get("min", 0)),
                             tzinfo=timezone.utc)
        except (KeyError, TypeError, ValueError):
            continue
        if not start <= stamp < end:
            continue
        boost = sum(v for k, v in row.items()
                    if len(k) == 3 and k[0] == "h" and k[1].isdigit()
                    and k[2] == "b" and isinstance(v, (int, float)))
        if boost >= CAR_MINUTE_JOULES:
            count += 1
    return count

def _configured_restore() -> tuple[int, int] | None:
    """The owner's declared operational mode, or None if they did not say.

    Everything else here infers it: read the plant immediately before
    switching and remember what it said. That reading is only as good as the
    moment it is taken, and the moment can be poisoned -- on 2026-09-03 a
    crashed run left the plant on the charging profile, the restart read that
    as "the owner's mode", and would have restored the plant INTO charging.

    Declaring it removes the whole class rather than guarding each site. It
    also fixes something worse for anyone who is not this project's original
    owner: DEFAULT_RESTORE_MODE is Sigen AI, so an owner on Maximum
    Self-Powered or TOU would be moved to a mode they never chose after every
    slot, silently, with nothing in the log to explain it.
    """
    try:
        env = load_env()
    except ConfigError:
        return None
    raw = (env.get("IOG_RESTORE_MODE") or "").strip()
    if not raw:
        return None
    try:
        mode = int(raw)
    except ValueError:
        log.warning("IOG_RESTORE_MODE=%r is not a number; ignoring it and "
                    "falling back to reading the plant", raw)
        return None
    try:
        profile = int((env.get("IOG_RESTORE_PROFILE") or "-1").strip())
    except ValueError:
        profile = -1
    return mode, profile


def is_our_own_mode(mode, profile, charge_profile_id) -> bool:
    """Could only WE have put the plant here? Then it is not a restore target.

    Two ways that happens, and neither is ever an owner's selection:
    the charging profile we select on the cloud path, and Remote EMS, which
    is what a Modbus lease looks like from the cloud's side. Seeing either
    means a previous run died mid-slot without restoring.

    The cloud path has guarded the first since d767ac9. The Modbus path
    guarded neither, so a run that died holding a lease could have mode 7
    recorded as "what the owner had" -- the same bug, one path over.
    """
    if charge_profile_id is not None and profile == charge_profile_id:
        return True
    return mode == R.EMS_WORK_MODE_REMOTE_EMS


# What to put the plant back on when we have no better answer. 1 is Sigen AI,
# which is what this project assumes the owner runs -- the whole point is to
# patch one blind spot in it, not to replace it. Owners on another mode should
# change this.
DEFAULT_RESTORE_MODE = 1

# Below this there is no point actuating at all -- the command would barely
# have taken effect before it was withdrawn.
MIN_SLOT_SECONDS = 120.0

AGENT_VERSION = "1.0"

# Heartbeats are fire-and-forget. Short timeout, every failure swallowed: the
# watchdog exists to observe the plant, and an observer that can stall or
# crash the controller is worse than no observer at all.
HEARTBEAT_TIMEOUT = 5.0

# What the plant looked like on the last tick, as JSON. The dashboard reads
# this instead of opening its own Modbus connection: sigen.py enforces the
# protocol's >=1s request spacing PER CLIENT INSTANCE, so a second reader
# would have both processes believing they were compliant while together
# exceeding it -- and this process is the one that commands the battery.
# Written from data already in hand, so it costs no extra Modbus traffic.
STATE_FILE = ".agent-state.json"

# How long past a slot's end the cloud deadman waits before undoing a
# charge selection. Long enough that a late tick is not treated as a failure,
# short enough that a real failure is caught within a few minutes.
CLOUD_GRACE = 300.0

# How long after selecting the charging profile before register 30003 is
# believed about what mode the plant is on. Measured on this plant: 39-43 s
# from the cloud call to 30003 reading 9, across nine slots; 63 s on a larger
# one. Below this the register is simply stale, and treating that as "someone
# took the plant back" would stand down on the very first tick of every slot.
MODE_CONFIRM_GRACE = 120.0

DEFAULT_CHARGE_KW = 5.0
SCHEDULE_HORIZON_HOURS = 24

# Charge limit is a U32 with gain 1000, so compare in kW with a little slack.
LIMIT_TOLERANCE_KW = 0.005


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _stop_requested() -> bool:
    """Signals raise KeyboardInterrupt directly, so nothing to poll here;
    kept as a seam so the chunked sleep reads the same either way."""
    return False


def request_refresh(signum=None, _frame=None) -> None:
    """SIGHUP handler. Sets a flag; the sleep loop picks it up."""
    global _refresh
    _refresh = True


def repoll_requested() -> bool:
    """Has someone asked for a re-poll by creating the trigger file?

    Consumes it, which is also how `--repoll` knows it was heard.
    """
    global _repoll_broken
    if _repoll_broken:
        return False
    try:
        if not REPOLL_FILE.exists():
            return False
        REPOLL_FILE.unlink(missing_ok=True)
    except OSError as exc:
        # A trigger we cannot delete would fire on every chunk forever, so
        # stop honouring it rather than spin. Said once, loudly, because the
        # re-poll silently not working is the whole thing this replaces.
        _repoll_broken = True
        log.error("cannot consume the re-poll trigger %s (%s) -- ignoring it "
                  "for the rest of this run; delete it by hand", REPOLL_FILE,
                  exc)
        return False
    return True


def clear_repoll_trigger() -> None:
    """Drop a trigger left over from a previous run.

    Startup polls anyway, so consuming it here loses nothing and stops the
    first sleep being cut short for no reason.
    """
    try:
        REPOLL_FILE.unlink(missing_ok=True)
    except OSError:
        pass                 # repoll_requested() will report it properly


def request_repoll(timeout: float = SLEEP_CHUNK * 2 + 2.0) -> int:
    """Ask a running agent to re-poll now, and report whether it heard.

    Waiting to watch the file vanish is the point. A trigger that nothing
    consumes looks exactly like one that worked, and "I told it to look and
    it quietly did not" is the precise failure this replaces -- BusyBox
    pgrep finding no pid, or a Windows host with no SIGHUP to send.
    """
    try:
        REPOLL_FILE.touch()
    except OSError as exc:
        log.error("cannot create %s: %s", REPOLL_FILE, exc)
        return 1
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if not REPOLL_FILE.exists():
            log.info("re-poll acknowledged -- the agent is looking now")
            return 0
        time.sleep(0.25)
    try:
        REPOLL_FILE.unlink(missing_ok=True)
    except OSError:
        pass
    log.error("nothing consumed %s within %.0f s. Either no agent is "
              "running, or it is running from a different directory or with "
              "a different IOG_STATE_DIR and is watching another path.",
              REPOLL_FILE, timeout)
    return 1


# --------------------------------------------------------------------------
# schedule -> intent   (pure functions; these are what the tests pin down)
# --------------------------------------------------------------------------

def effective_window(slot: Slot) -> tuple[datetime, datetime]:
    """The period we actually command, once lead times are applied."""
    return (slot.start - timedelta(seconds=COMMAND_LEAD),
            slot.end - timedelta(seconds=RELEASE_LEAD))


def is_worth_commanding(slot: Slot) -> bool:
    begin, finish = effective_window(slot)
    return (finish - begin).total_seconds() >= MIN_SLOT_SECONDS


def desired_slot(slots: list[Slot], now: datetime) -> Slot | None:
    """The slot we should be charging for right now, or None.

    Lead times are folded in here rather than at the call site so that the
    loop's notion of 'now is a charging moment' and its notion of 'when does
    that next change' cannot drift apart.
    """
    for slot in slots:
        if not is_worth_commanding(slot):
            continue
        begin, finish = effective_window(slot)
        if begin <= now < finish:
            return slot
    return None


def next_half_hour(moment: datetime) -> datetime:
    """The next settlement boundary strictly after `moment`.

    Octopus bills in half-hours, so this is the unit a release has to respect.
    A moment exactly on a boundary returns the NEXT one: 21:30:00 gives 22:00,
    because the half hour beginning at 21:30 has not been paid for yet.
    """
    base = moment.replace(minute=0, second=0, microsecond=0)
    for offset in (30, 60):
        stamp = base + timedelta(minutes=offset)
        if stamp > moment:
            return stamp
    return base + timedelta(minutes=90)


def next_poll(now: datetime,
              minutes: tuple[int, ...] = POLL_MINUTES) -> datetime:
    """The next scheduled poll on the half-hour grid."""
    candidates = []
    for base in (now, now + timedelta(hours=1)):
        for minute in minutes:
            stamp = base.replace(minute=minute, second=0, microsecond=0)
            if stamp > now:
                candidates.append(stamp)
    return min(candidates)


def upcoming(slots: list[Slot], now: datetime) -> list[Slot]:
    """Slots whose commanded window opens within CONFIRM_LEAD.

    These are the ones worth re-confirming: close enough to matter, far
    enough out that a withdrawal still costs us nothing.
    """
    out = []
    for slot in slots:
        if not is_worth_commanding(slot):
            continue
        begin, _ = effective_window(slot)
        if now < begin <= now + timedelta(seconds=CONFIRM_LEAD):
            out.append(slot)
    return out


def next_event(slots: list[Slot], now: datetime) -> datetime | None:
    """The next instant at which desired_slot() could return something else.

    Sleeping to exactly this point is what keeps the loop both punctual and
    almost entirely idle.
    """
    edges = []
    for slot in slots:
        if not is_worth_commanding(slot):
            continue
        begin, finish = effective_window(slot)
        # The confirmation wake is a first-class event: we want to be awake
        # and re-polling before a slot opens, not merely close to it because
        # the poll cap happened to land there.
        for edge in (begin - timedelta(seconds=CONFIRM_LEAD - COMMAND_LEAD),
                     begin, finish):
            if edge > now:
                edges.append(edge)
    return min(edges) if edges else None


def fallback_slots(now: datetime, hours: int) -> list[Slot]:
    """Guaranteed off-peak windows only. Computable with no network."""
    horizon_end = now + timedelta(hours=hours)
    return [s for s in merge(off_peak_windows(now, hours))
            if s.end > now and s.start < horizon_end]


# --------------------------------------------------------------------------
# plant
# --------------------------------------------------------------------------

@dataclass
class PlantState:
    enable: int
    mode: int
    soc: float | None
    charge_limit_kw: float | None
    grid_kw: float | None = None      # positive = importing
    ess_kw: float | None = None       # positive = charging
    # The app's operational mode, read locally from 30003. Logged, never
    # decided on -- see the note in registers.py about the enum mapping.
    work_mode: int | None = None

    def is_charging_at(self, kw: float) -> bool:
        return (self.enable == 1
                and self.mode == R.EMS_COMMAND_CHARGE_GRID_FIRST
                and self.charge_limit_kw is not None
                and abs(self.charge_limit_kw - kw) <= LIMIT_TOLERANCE_KW)


def _work_mode(value: int | None) -> str:
    """The app's operational mode, for the status line.

    Read locally from 30003 rather than the cloud. This exists because on
    2026-09-03 a restore silently did not take and the plant sat on a
    charging profile for eight hours -- every log line that night said
    enable=0 mode=0, which was true and useless, because the mode that
    mattered was the app's and we had no local sight of it. Now every line
    carries it.
    """
    if value is None:
        return "?"
    name = R.EMS_WORK_MODE_NAMES.get(value)
    return f"{value}({name})" if name else str(value)


def _kw(value: float | None) -> str:
    """Signed kW for the status line, or '?' when the read gave nothing.

    The sign is the whole point: grid positive means importing, ESS positive
    means charging, so the two together say where the energy is going.
    """
    return f"{value:+.2f} kW" if value is not None else "?"


def with_retry(fn, *args, attempts: int = 2, **kwargs):
    """One retry on a transport blip.

    A connection idle for five minutes may have been dropped by the plant,
    and SigenClient only finds out on the next call -- at which point it has
    already reconnected for us. Retrying once turns that into a non-event.
    """
    last: Exception | None = None
    for attempt in range(attempts):
        try:
            return fn(*args, **kwargs)
        except (ModbusError, OSError) as exc:
            last = exc
            if attempt + 1 < attempts:
                log.warning("modbus call failed (%s); retrying", exc)
                time.sleep(1.0)      # also honours the inter-request floor
    assert last is not None
    raise last


# --------------------------------------------------------------------------
# the loop
# --------------------------------------------------------------------------

class Reconciler:
    def __init__(self, client: SigenClient, octopus: OctopusClient | None,
                 charge_kw: float, target_soc: float,
                 dry_run: bool = False, heartbeat_url: str | None = None,
                 site_token: str | None = None,
                 bonus_only: bool = False,
                 zappi: "ZappiClient | None" = None,
                 cloud=None, charge_profile_id: int | None = None) -> None:
        self.heartbeat_url = heartbeat_url
        self.site_token = site_token
        self.bonus_only = bonus_only
        self.zappi = zappi
        # Cloud actuation: switch the plant's own operational mode to a
        # pre-made charging profile instead of taking a Remote EMS lease.
        # Nothing latches, and releasing does not revert the work mode --
        # which is the whole reason this path exists.
        self.cloud = cloud
        self.charge_profile_id = charge_profile_id
        self.cloud_held = False
        # When we selected the profile, so 30003 is given time to catch up
        # before it is trusted. See MODE_CONFIRM_GRACE.
        self._cloud_started_at: datetime | None = None
        self._capacity_kwh: float | None = None
        # Slots we have given up on because the plant was taken off our
        # profile by someone else. Keyed like _confirmed, so it expires
        # naturally as slots pass.
        self._stood_down: set[str] = set()
        # With Modbus actuation, the cloud client is used only to put the
        # operational mode back after a release -- the firmware always drops
        # it to Self-Consumption, and there is no Modbus register for it.
        self.restore_mode_via_cloud = False
        self._mode_before_lease: tuple[int, int] | None = None
        # Confirmation uses the Zappi API when configured (precise), else the
        # plant's own grid meter (works with any charger).
        self.confirm_dispatch = False
        # Slots whose dispatch we have SEEN activate, by start time. Once the
        # car has drawn during a slot, Octopus has activated it and the whole
        # window bills off-peak -- so we keep charging for the rest of it even
        # if the car pauses. Without that, a car that cycles would have us
        # acquiring and releasing every few minutes at 20-30 s a time.
        self._confirmed: set[str] = set()
        # True when a slot is live but the car is not yet drawing: keep
        # watching, because it may start at any moment.
        self._awaiting_confirmation = False
        # When we last handed control back, and therefore when the plant was
        # last dropped to Self-Consumption by the firmware. Reported in the
        # heartbeat so an owner running Sigen AI is TOLD, rather than finding
        # out the way this one did -- by the battery emptying to the grid.
        self._reverted_at: str | None = None
        self._slots: list[Slot] = []
        # When Octopus last answered. Bounds _hold_through_outage.
        self._last_octopus_ok: datetime | None = None
        self._known: set[tuple[str, str, str]] | None = None
        self.client = client
        self.octopus = octopus
        self.charge_kw = charge_kw
        self.target_soc = target_soc
        self.dry_run = dry_run
        self.lease = control.Lease(client, log=log.info)
        self._last_source = "none"
        self._holding_dispatch = False
        # Latched when SOC reaches the target, cleared only once it falls a
        # whole band below. Deliberately not persisted: a restart resumes at
        # whatever the SOC is, which is the old behaviour and safe -- it can
        # charge one extra time, not skip a slot.
        self._at_target = False
        # When the charger last reported the car FINISHED while we were
        # holding a dispatch. None means "not finished, as far as we know".
        # Deliberately not persisted: a restart re-observes it within one
        # tick, where a stale value from hours ago would release a slot that
        # is genuinely live.
        self._car_finished_at: datetime | None = None
        self._finish_announced = False
        # (fetched_at, minutes used at that moment) for the car allowance.
        self._car_used: tuple[datetime, int] | None = None
        self._car_cap_said: str | None = None
        # Optional: warm the house during a confirmed bonus slot. See
        # daikin_boost.py. None means off, and nothing below touches it.
        self.heat = None

    # -- inputs ----------------------------------------------------------

    def _note_changes(self, slots: list[Slot], now: datetime) -> None:
        """Log what moved since the last poll.

        Octopus revises the dispatch schedule through the night. A slot that
        quietly vanishes mid-charge is the expensive case, so say so out loud
        rather than just behaving differently.
        """
        current = {(s.start.isoformat(), s.end.isoformat(), s.source)
                   for s in slots}
        if self._known is None:            # first poll: nothing to compare
            self._known = current
            return
        for start, end, source in sorted(current - self._known):
            log.info("SCHEDULE + added   %s -> %s [%s]",
                     datetime.fromisoformat(start).astimezone(LOCAL_TZ)
                     .strftime("%H:%M"),
                     datetime.fromisoformat(end).astimezone(LOCAL_TZ)
                     .strftime("%H:%M"), source)
        for start, end, source in sorted(self._known - current):
            began = datetime.fromisoformat(start)
            finished = datetime.fromisoformat(end)
            span = (began.astimezone(LOCAL_TZ).strftime("%H:%M"),
                    finished.astimezone(LOCAL_TZ).strftime("%H:%M"))
            if finished <= now:
                # Not a withdrawal. The slot ran to its end and Octopus has
                # simply dropped the spent dispatch from plannedDispatches.
                # Observed 2026-09-02: a slot released cleanly at 22:59:42
                # was reported five minutes later as "WITHDRAWN -- +51.8 min
                # into it", which is past the end of a 47-minute slot. A
                # warning about a loss that never happened is worse than
                # silence, because this log is read after the fact and the
                # withdrawals in it are meant to be the expensive ones.
                log.info("SCHEDULE   ended   %s -> %s [%s]", *span, source)
                continue
            # How far into the slot the withdrawal landed. Negative means it
            # was pulled before it ever started. Logged because the useful
            # question -- is a fixed charging delay worth its cost? -- turns
            # entirely on whether withdrawals cluster early, and one
            # observation is not evidence.
            offset = (now - began).total_seconds() / 60
            when = (f"{offset:+.1f} min into it" if offset >= 0
                    else f"{-offset:.1f} min before it started")
            log.warning("SCHEDULE - WITHDRAWN %s -> %s [%s] -- %s",
                        *span, source, when)
        self._known = current

    def fetch_slots(self, now: datetime) -> list[Slot]:
        if self.octopus is None:
            if self.bonus_only:
                # Bonus slots exist only in the API. With no client there is
                # nothing to act on, and the guaranteed window is not ours.
                self._last_source = "no Octopus client, bonus-only"
                return []
            self._last_source = "off-peak only (no Octopus client)"
            return fallback_slots(now, SCHEDULE_HORIZON_HOURS)
        try:
            slots = self.octopus.cheap_slots(SCHEDULE_HORIZON_HOURS, now,
                                             self.bonus_only)
            self._last_source = "octopus"
            self._last_octopus_ok = now
            self._note_changes(slots, now)
            return slots
        except (OctopusError, OSError) as exc:
            # Conservative on purpose: we keep the window we can prove and
            # drop every bonus slot we cannot.
            if self.bonus_only:
                held = self._hold_through_outage(now, exc)
                if held is not None:
                    return held
                # There is no offline fallback for bonus slots: they are
                # knowable only from the API. Command nothing rather than
                # guess, and let the plant's own EMS carry on.
                log.warning("Octopus unreachable (%s) -- no bonus slots can "
                            "be confirmed, so commanding nothing", exc)
                self._last_source = "fallback (bonus-only: none)"
                return []
            log.warning("Octopus unreachable (%s) -- falling back to the "
                        "guaranteed off-peak window only", exc)
            self._last_source = "fallback"
            return fallback_slots(now, SCHEDULE_HORIZON_HOURS)

    def _hold_through_outage(self, now: datetime, exc) -> list | None:
        """Keep a confirmed, in-progress dispatch through an Octopus error.

        "No schedule, no charging" is right when we are deciding whether a
        slot is real. It is wrong for a slot already confirmed and in progress
        while the charger shows Octopus still boosting the car: the Zappi is
        then better evidence than an API that failed to answer. Returns the
        last known slots to carry on with, or None to fall back as before.

        Every condition must hold, and each fails towards releasing:
        - we are holding a dispatch, and the live slot in the last good
          schedule is one we confirmed;
        - Octopus answered within OUTAGE_HOLD_MAX;
        - the Zappi is reachable, in Boosting (Octopus's own command -- plain
          Charging could be solar diversion), and drawing real power.
        """
        if not self._holding_dispatch or self.zappi is None:
            return None
        if (self._last_octopus_ok is None
                or now - self._last_octopus_ok > OUTAGE_HOLD_MAX):
            return None
        live = desired_slot(self._slots, now)
        if (live is None or "dispatch" not in live.source
                or live.start.isoformat() not in self._confirmed):
            return None
        try:
            state = self.zappi.status()
        except (ZappiError, OSError):
            return None
        if not state:
            return None
        power = state.get("power_kw") or 0.0
        if state.get("status") != "Boosting" or power <= 0.2:
            return None
        age = (now - self._last_octopus_ok).total_seconds() / 60
        log.warning("Octopus unreachable (%s) -- but the car is boosting at "
                    "%.2f kW in a confirmed slot, so holding on the schedule "
                    "from %.0f min ago", exc, power, age)
        self._last_source = "octopus (held through outage)"
        return self._slots

    def read_plant(self) -> PlantState:
        enable = with_retry(self.client.read_u16, R.REMOTE_EMS_ENABLE.address)
        mode = with_retry(self.client.read_u16, R.REMOTE_EMS_MODE.address)
        soc = with_retry(R.read, self.client, R.ESS_SOC)
        limit = with_retry(R.read, self.client, R.ESS_MAX_CHARGE_LIMIT)
        grid = self._telemetry(R.GRID_ACTIVE_POWER)
        ess = self._telemetry(R.ESS_POWER)
        # Read as telemetry, so a firmware that does not serve 30003 logs a
        # blank rather than crashing the loop. NOTE: since the stand-down
        # check this is no longer purely cosmetic -- _lost_the_plant acts on
        # it. None still means "no evidence" there, so the swallow is still
        # the right behaviour, but it is no longer a field nothing reads.
        work = self._telemetry(R.EMS_WORK_MODE)
        return PlantState(enable, mode,
                          soc if isinstance(soc, (int, float)) else None,
                          limit if isinstance(limit, (int, float)) else None,
                          grid, ess,
                          int(work) if isinstance(work, (int, float)) else None)

    def _telemetry(self, reg):
        """Read a register whose absence must not crash the loop.

        Was "a register we only log, never decide on" until the stand-down
        check, which does act on 30003. What still holds is the reason for
        swallowing the error: None reaches the caller, and every caller
        treats None as no evidence rather than as a contradiction.

        Deliberately swallows a failure. read_plant runs at the top of every
        tick, so letting a cosmetic read raise would mean a firmware that does
        not serve this address crashes the loop on every pass -- with a lease
        possibly held and nothing left running to release it. A missing log
        field is not worth that.
        """
        try:
            # attempts=1 deliberately. The failure this guards against is an
            # illegal-data-address, which is deterministic -- a retry cannot
            # succeed, it just costs two more throttled seconds per tick and
            # emits with_retry's WARNING, which is indistinguishable from the
            # real transport faults the fail-safe path depends on us noticing.
            value = with_retry(R.read, self.client, reg, attempts=1)
        except (ModbusError, OSError) as exc:
            log.debug("telemetry read of %d failed (%s)", reg.address, exc)
            return None
        return value if isinstance(value, (int, float)) else None

    # -- outputs ---------------------------------------------------------

    def _settle_pending_restore(self) -> bool:
        """Put back any mode we still owe. True when nothing is outstanding.

        Retried every tick rather than attempted once, because a restore that
        quietly failed leaves the plant on a mode the owner did not choose.
        The same record is what lets cron recover it if we die first.
        """
        import sigencloud
        owed = sigencloud.pending_restore()
        if owed is None:
            return True
        mode, profile = owed
        try:
            current = self.cloud_restore_client.current_mode()
            if current.get("currentMode") == mode and \
                    current.get("currentProfileId", -1) == profile:
                sigencloud.clear_cloud_state()   # already back; nothing owed
                self._reverted_at = None
                return True
            self.cloud_restore_client.set_mode(mode, profile)
            log.info("restored operational mode %s (profile %s)",
                     mode, profile)
            sigencloud.clear_cloud_state()
            self._reverted_at = None
            return True
        except Exception as exc:                  # noqa: BLE001
            log.error("still cannot restore operational mode %s (%s) -- the "
                      "plant is on a mode you did not choose. Retrying; or "
                      "run: python3 sigencloud.py --deadman", mode, exc)
            return False

    def _cloud_start(self, slot: Slot) -> str:
        """Select the charging profile, recording how to undo it first."""
        if self.cloud_held:
            self._cloud_record(slot)          # roll the deadline forward
            return "holding"
        if self.dry_run:
            return "WOULD START charging (cloud)"
        before = self.cloud.current_mode()
        restore_mode = before.get("currentMode")
        restore_profile = before.get("currentProfileId", -1)
        if restore_mode is None:
            log.error("cannot read the current mode; refusing to switch "
                      "without knowing how to switch back")
            return "idle (mode unreadable)"
        declared = _configured_restore()
        if declared is not None:
            restore_mode, restore_profile = declared
        elif is_our_own_mode(restore_mode, restore_profile,
                             self.charge_profile_id):
            # Only we could have put it here, so a previous run died mid-slot.
            # Recording it would make the release restore the plant INTO
            # charging, at peak rate, and the deadman would agree.
            log.error("plant is on a mode only we could have set (mode %s, "
                      "profile %s) -- a previous run died mid-slot. Recording "
                      "%d instead. Set IOG_RESTORE_MODE to say what yours "
                      "should be.", restore_mode, restore_profile,
                      DEFAULT_RESTORE_MODE)
            restore_mode, restore_profile = DEFAULT_RESTORE_MODE, -1
        # State BEFORE the switch, exactly as the Modbus lease does: if we
        # die between here and the restore, the deadman still knows what to
        # put back.
        self._cloud_record(slot, restore_mode, restore_profile)
        self.cloud.set_mode_verified(9, self.charge_profile_id)
        self.cloud_held = True
        self._cloud_started_at = utcnow()
        log.info("cloud: selected charging profile %s (was mode %s)",
                 self.charge_profile_id, restore_mode)
        return "STARTED charging"

    def _cloud_record(self, slot: Slot, mode=None, profile=-1) -> None:
        import sigencloud
        existing = sigencloud.read_cloud_state() or {}
        # Grace past the slot so a tick that runs late does not trip the
        # deadman while we are still legitimately charging.
        deadline = slot.end + timedelta(seconds=CLOUD_GRACE)
        sigencloud.write_cloud_state({
            "restore_mode": existing.get("restore_mode", mode),
            "restore_profile": existing.get("restore_profile", profile),
            "expires_at": deadline.isoformat(),
            "slot_end": slot.end.isoformat(),
            "pid": os.getpid(),
        })

    def _cloud_stop(self) -> str:
        import sigencloud
        if not self.cloud_held:
            return "idle"
        if self.dry_run:
            return "WOULD RELEASE (cloud)"
        state = sigencloud.read_cloud_state() or {}
        restore = state.get("restore_mode", DEFAULT_RESTORE_MODE)
        profile = state.get("restore_profile", -1)
        try:
            # Verified, not fire-and-forget. A PUT that returns success and
            # changes nothing used to be indistinguishable from one that
            # worked -- and the next two lines delete the deadman's only
            # record, so believing it wrongly leaves nothing watching.
            #
            # The 2026-09-03 incident this was written for turned out to have
            # a different cause: a second controller overwrote a restore that
            # had genuinely taken. See set_mode_verified for the correction.
            # The check stays -- it is cheap and it catches both -- but one
            # agent per plant is what actually prevents that failure.
            # Urgent: a refused sign-in elsewhere must not make this wait out
            # the password cooldown. Stopping a charge is the one call that
            # cannot be put off. See sigencloud.PASSWORD_COOLDOWN.
            self.cloud.urgent = True
            try:
                self.cloud.set_mode_verified(int(restore), int(profile))
            finally:
                self.cloud.urgent = False
            log.info("cloud: restored mode %s", restore)
        except Exception as exc:                  # noqa: BLE001
            # Leave the state file: the deadman must still be able to undo
            # this, and clearing it would hide the problem.
            log.error("cloud restore FAILED (%s) -- the plant may still be "
                      "charging. Run: python3 sigencloud.py --deadman", exc)
            return "RESTORE FAILED"
        sigencloud.clear_cloud_state()
        self.cloud_held = False
        return "RELEASED"

    def _lost_the_plant(self, state: PlantState) -> bool:
        """Has someone taken the plant off our charging profile?

        Observed on a second plant 2026-09-07: the owner, who had not been
        told the agent was live, set the mode back to Sigen AI from the app.
        The agent went on reporting `holding` for nine minutes while 30003
        sat at 1, because nothing ever re-checked that the command was still
        in force. This is that check.

        It is deliberately hard to trigger, because a FALSE positive is worse
        than a missed one: standing down discards the restore record, so
        getting it wrong would orphan a plant that is still charging with
        nothing left that knows how to stop it. Three gates:

          - 30003 must be readable. Not knowing is not evidence.
          - MODE_CONFIRM_GRACE must have passed. The register lags the cloud
            call by 39-63 s, so before that it is stale, not contradictory.
          - the CLOUD must agree. It is the actuator's own view, and one
            witness is not enough to justify throwing away the only record of
            how to undo a charge.
        """
        if state.work_mode is None or state.work_mode == R.EMS_WORK_MODE_CUSTOM:
            return False
        if self._cloud_started_at is None:
            return False
        if (utcnow() - self._cloud_started_at).total_seconds() < \
                MODE_CONFIRM_GRACE:
            return False

        try:
            current = self.cloud.current_mode()
        except Exception as exc:                  # noqa: BLE001
            # Unreachable cloud is not agreement. Keep holding: the slot may
            # be wasted, but the restore record survives and the deadman can
            # still put the plant back.
            log.warning("30003 reads %s, not our profile, but the cloud is "
                        "unreachable (%s) -- holding rather than discarding "
                        "the restore record on one witness",
                        _work_mode(state.work_mode), exc)
            return False

        if current.get("currentProfileId") == self.charge_profile_id:
            log.warning("30003 reads %s but the cloud still reports profile "
                        "%s -- trusting the cloud and holding",
                        _work_mode(state.work_mode), self.charge_profile_id)
            return False
        return True

    def _stand_down(self, slot: Slot, state: PlantState) -> str:
        """Give up this slot, and leave the owner's chosen mode alone.

        NOT a re-assert. If the owner has taken their plant back, putting it
        straight back onto a grid-charging profile is the last thing this
        project should do -- it exists to enhance Sigen AI, not to wrestle
        the owner for control.

        And the restore record is DISCARDED rather than applied. Whatever
        mode is set now is theirs, so restoring "what was there before"
        would silently undo a deliberate choice -- which is a quieter and
        more annoying failure than not charging.
        """
        import sigencloud
        self._stood_down.add(slot.start.isoformat())
        self.cloud_held = False
        self._cloud_started_at = None
        log.error("PLANT TAKEN BACK: 30003 reads %s and the cloud agrees we "
                  "are no longer on profile %s. Standing down for this slot "
                  "and NOT re-asserting. Discarding the restore record: the "
                  "mode now set is the owner's, and restoring over it would "
                  "undo their choice.",
                  _work_mode(state.work_mode), self.charge_profile_id)
        if not self.dry_run:
            sigencloud.clear_cloud_state()
        return "STOOD DOWN (plant taken back)"

    def ensure_charging(self, slot: Slot, state: PlantState) -> str:
        if self.cloud is not None:
            if self.cloud_held and self._lost_the_plant(state):
                return self._stand_down(slot, state)
            return self._cloud_start(slot)
        if state.is_charging_at(self.charge_kw) and self.lease.held:
            self.lease.renew(LEASE_TTL_MINUTES)
            if self.restore_mode_via_cloud and self._mode_before_lease:
                # Roll the restore deadline forward too: alive and renewing,
                # the deadman stays out of it; dead, it expires and fires.
                import sigencloud
                sigencloud.record_pending_restore(
                    int(self._mode_before_lease[0]),
                    int(self._mode_before_lease[1]),
                    expires_in_seconds=LEASE_TTL_MINUTES * 60 + CLOUD_GRACE)
            return "holding"
        if self.dry_run:
            return "WOULD START charging"
        if self.restore_mode_via_cloud and self._mode_before_lease is None:
            # Capture what to put back BEFORE taking the lease. If we cannot
            # read it, take the lease anyway and warn: charging cheaply and
            # losing the mode beats not charging, but the owner should know.
            try:
                import sigencloud
                declared = _configured_restore()
                if declared is not None:
                    self._mode_before_lease = declared
                else:
                    before = self.cloud_restore_client.current_mode()
                    mode = before.get("currentMode")
                    profile = before.get("currentProfileId", -1)
                    if is_our_own_mode(mode, profile, self.charge_profile_id):
                        # Mode 7 is what a lease looks like from the cloud.
                        # Recording it would "restore" the plant to Remote
                        # EMS -- the state we are trying to leave.
                        log.error("plant is on a mode only we could have set "
                                  "(mode %s) -- a previous run died holding a "
                                  "lease. Recording %d instead. Set "
                                  "IOG_RESTORE_MODE to say what yours should "
                                  "be.", mode, DEFAULT_RESTORE_MODE)
                        mode, profile = DEFAULT_RESTORE_MODE, -1
                    self._mode_before_lease = (mode, profile)
                # Persist it NOW, not after the release. Held only in memory,
                # this knowledge dies with the process -- and a dead agent is
                # exactly when the owner is least likely to notice their plant
                # sitting on Self-Consumption. Written here, the deadman can
                # put it back on our behalf.
                sigencloud.record_pending_restore(
                    int(self._mode_before_lease[0]),
                    int(self._mode_before_lease[1]),
                    expires_in_seconds=LEASE_TTL_MINUTES * 60 + CLOUD_GRACE)
                log.info("will restore operational mode %s after release",
                         self._mode_before_lease[0])
            except Exception as exc:              # noqa: BLE001
                log.warning("cannot read the operational mode (%s) -- the "
                            "release will revert it and NOT restore", exc)

        # Covers both a cold start and a plant that drifted underneath us
        # (someone used the app, or it restarted). acquire() writes the state
        # file before any register, and orders limits -> mode -> enable.
        self.lease.acquire(R.EMS_COMMAND_CHARGE_GRID_FIRST,
                           self.charge_kw, LEASE_TTL_MINUTES)
        self.lease.renew(LEASE_TTL_MINUTES)
        return "STARTED charging"

    def ensure_released(self, state: PlantState) -> str:
        if self.cloud is not None:
            return self._cloud_stop()
        if self.lease.held:
            if self.dry_run:
                return "WOULD RELEASE"
            self.lease.release()
            self.lease = control.Lease(self.client, log=log.info)
            if self.restore_mode_via_cloud and self._mode_before_lease:
                # The record already exists from when the lease was taken;
                # make it due NOW so it is a debt rather than a live note.
                import sigencloud
                mode, profile = self._mode_before_lease
                sigencloud.record_pending_restore(int(mode), int(profile))
                self._mode_before_lease = None
                if self._settle_pending_restore():
                    return "RELEASED"
            self._reverted_at = utcnow().isoformat()
            log.warning(
                "MODE REVERTED: releasing Remote EMS has returned this plant "
                "to SELF-CONSUMPTION. If you run Sigen AI, TOU or Feed-in, "
                "reset it in the mySigen app -- it will not come back on its "
                "own.")
            return "RELEASED"
        if state.enable == 1:
            # Not our lease, but Remote EMS is on and we believe it should
            # not be. Say so; do not fight whatever set it.
            log.warning("Remote EMS is enabled but no lease of ours is held "
                        "-- another controller may be active. Leaving it.")
            return "foreign lease, untouched"
        if not self.dry_run:
            # Nothing is held and nothing is enabled, so any lease file left
            # here is stale. Dry run stays hands-off even about that.
            control.clear_state()
        return "idle"

    # -- one pass --------------------------------------------------------

    def tick(self, now: datetime | None = None) -> str:
        # An explicit time is a test pinning the clock; leave it alone.
        fixed_clock = now is not None
        now = now or utcnow()
        if self.restore_mode_via_cloud and not self._settle_pending_restore():
            # We owe the owner a mode we have not managed to set. Taking
            # another lease would compound that, so do nothing but keep
            # trying -- there is no cheap slot worth leaving someone on a
            # mode they did not choose.
            return "restore outstanding"
        slots = self.fetch_slots(now)
        self._slots = slots            # reused by sleep_seconds; do NOT refetch
        state = self.read_plant()

        # Decide on the time it is NOW, not when the tick began. Fetching the
        # schedule and reading six registers at the 1 s Modbus floor costs
        # 7-8 s, and deciding on the stale timestamp meant we once held a
        # lease two seconds after the deadline we had just printed -- the
        # release then fell to the next poll and ran 40 s late, past the slot
        # boundary and into peak rate. RELEASE_LEAD exists precisely to stop
        # that, so it must be measured against the moment of the decision.
        if not fixed_clock:
            now = utcnow()
        target = desired_slot(slots, now)
        # The heat pump does not care that the battery is full, so remember
        # the slot before the SOC and confirmation gates below discard it.
        live = target

        reason = ""
        if target is not None and state.soc is not None:
            resume_at = self.target_soc - RESUME_BAND_PCT
            if state.soc >= self.target_soc:
                self._at_target = True
            elif state.soc <= resume_at:
                self._at_target = False
            if self._at_target:
                log.info("inside a cheap slot but SOC is %.1f%% (target "
                         "%.1f%%, resume below %.1f%%) -- nothing to gain",
                         state.soc, self.target_soc, resume_at)
                target = None
                reason = " (battery at target)"

        # A planned dispatch is a forecast about the CAR, not a price
        # guarantee. If the car never draws, the dispatch never completes and
        # the period bills at PEAK -- so importing on the plan alone can buy
        # expensive electricity. Requiring the Zappi to be drawing turns the
        # forecast into an observation.
        self._awaiting_confirmation = False
        if target is not None and self.confirm_dispatch:
            key = target.start.isoformat()
            if key in self._confirmed and self._release_for_finished_car(now):
                target = None
                reason = " (car finished)"
            elif key not in self._confirmed:
                drawing = (self._zappi_drawing() if self.zappi is not None
                           else self._ev_drawing(state))
                if drawing:
                    self._confirmed.add(key)
                    log.info("DISPATCH ACTIVE: the car is drawing, so this "
                             "slot is really off-peak -- proceeding")
                else:
                    log.info("waiting: slot %s is planned but the car is not "
                             "drawing, so it may never complete and would "
                             "bill at peak",
                             target.local()[0].strftime("%H:%M"))
                    target = None
                    reason = " (dispatch unconfirmed)"
                    # Keep watching: a car that starts five minutes in still
                    # leaves most of the slot worth having.
                    self._awaiting_confirmation = True

        if target is not None and "dispatch" in target.source \
                and not self._car_allowance_left(now):
            target = None
            reason = " (car allowance used)"

        if target is not None and target.start.isoformat() in self._stood_down:
            # Already lost this one to the owner. Re-acquiring would be
            # exactly the fight _stand_down refuses to have.
            log.info("slot %s: stood down earlier because the plant was taken "
                     "back -- not re-acquiring",
                     target.local()[0].strftime("%H:%M"))
            target = None
            reason = " (stood down)"

        self._holding_dispatch = bool(
            target is not None and "dispatch" in target.source)

        for soon in upcoming(slots, now):
            begin, _ = effective_window(soon)
            log.info("CONFIRMED %s [%s] still scheduled; commanding in %.0fs",
                     soon.local()[0].strftime("%H:%M"), soon.source,
                     (begin - now).total_seconds())

        if target is not None:
            begin, finish = effective_window(target)
            log.info("cheap now [%s]: %s until %s local",
                     target.source, self._last_source,
                     finish.astimezone(LOCAL_TZ).strftime("%H:%M:%S"))
            action = self.ensure_charging(target, state)
        else:
            action = self.ensure_released(state)

        self._heat_step(live, target, reason, state, now)

        log.info("SOC %s  grid %s  ESS %s  enable=%d mode=%d limit=%s "
                 "work=%s -> %s%s",
                 f"{state.soc:.1f}%" if state.soc is not None else "?",
                 _kw(state.grid_kw), _kw(state.ess_kw),
                 state.enable, state.mode,
                 f"{state.charge_limit_kw:.2f} kW"
                 if state.charge_limit_kw is not None else "unset",
                 _work_mode(state.work_mode),
                 action, reason)
        self.write_state(state, action)
        self.send_heartbeat(state, action)
        return action

    def _heat_step(self, live, target, reason, state, now) -> None:
        """Drive the heat pump boost. Never raises, never delays the battery:
        it runs after the plant has been dealt with."""
        if self.heat is None:
            return
        try:
            slot = None
            # Only an extra bonus dispatch: the guaranteed window is already
            # covered by the Daikin's own schedule.
            if live is not None and "dispatch" in live.source:
                if target is not None:
                    slot = target        # confirmed, car still going
                elif reason == " (battery at target)" and \
                        self._slot_confirmed(live, state) and \
                        self._car_allowance_left(now):
                    slot = live          # the battery is full; the house is not
            result = self.heat.tick(slot, now)
            if result != "idle":
                log.info("%s", result)
        except Exception as exc:                   # noqa: BLE001
            log.warning("heat boost step failed (%s) -- battery unaffected",
                        exc)

    def _slot_confirmed(self, slot: Slot, state: PlantState) -> bool:
        """Has the car shown this dispatch is real, so it bills off-peak?

        The battery path does this inside tick(), but only for slots it is
        willing to charge on, so a full battery never reaches it.
        """
        if not self.confirm_dispatch:
            return True
        key = slot.start.isoformat()
        if key in self._confirmed:
            return True
        drawing = (self._zappi_drawing() if self.zappi is not None
                   else self._ev_drawing(state))
        if drawing:
            self._confirmed.add(key)
            log.info("DISPATCH ACTIVE: the car is drawing, so this slot is "
                     "really off-peak")
            return True
        self._awaiting_confirmation = True
        return False

    def _ev_drawing(self, state: PlantState) -> bool:
        """Charger-agnostic confirmation, from Octopus's own records.

        The plant's grid meter is NOT usable for this: EV chargers are
        commonly wired outside the plant's CT precisely so the battery does
        not chase the car's load, and an agent that watched for a load it can
        never see would silently never charge.

        A dispatch reaches completedDispatches only if the car actually drew
        during it, so a completion in the last half hour is evidence the car
        is charging now. It lags -- hence evidence, not proof -- which is why
        the poll rate matters and why a slot stays confirmed once seen.
        """
        if self.octopus is None:
            return False
        try:
            done = self.octopus.recent_completion()
        except (OctopusError, OSError) as exc:
            log.warning("cannot check completed dispatches (%s) -- "
                        "unconfirmed", exc)
            return False
        if done is None:
            log.info("no dispatch has completed recently -- the car does not "
                     "appear to be charging")
            return False
        log.info("dispatch %s-%s completed: the car is taking charge",
                 done.local()[0].strftime("%H:%M"),
                 done.local()[1].strftime("%H:%M"))
        return True

    def _release_for_finished_car(self, now: datetime) -> bool:
        """Should we hand back a confirmed slot because the car is done?

        A confirmed slot normally stays confirmed for its duration, so that a
        car which cycles does not make us acquire and release every few
        minutes at 20-30 s of actuation each. That is right for a car that
        PAUSES and wrong for one that has FINISHED: Octopus withdraws the
        remaining dispatch eventually, but observed 2026-09-04 it took about
        18 minutes, and every one of those minutes bills at peak.

        So keep consulting the charger after confirmation, but act only on the
        terminal state, and only at a settlement boundary.

        THE BOUNDARY IS THE POINT, and it is why this waits rather than
        releasing on the spot. Octopus bills in whole half-hours and does not
        truncate one to the moment charging stopped -- confirmed on this
        account 2026-09-25, when the car finished partway through 21:00-21:30
        local and that half hour still settled in full at -2 kWh. Releasing
        immediately would forfeit up to 30 minutes of charging already paid
        for at 4.49p, which the proposal reckoned would cost more than it
        saved about half the time. Releasing at the boundary captures exactly
        what is covered and nothing that is not.

        Only `finished` counts. Paused, Waiting and a bare 0 kW all mean "not
        now" rather than "not again", and a car that resumes cancels the
        pending release outright.
        """
        if self.zappi is None:
            return False
        try:
            state = self.zappi.status()
        except (ZappiError, OSError) as exc:
            # Unknown is not finished. Failing closed here would mean the
            # OPPOSITE of everywhere else in this file: it would hand back a
            # slot we are entitled to, on no evidence.
            log.warning("Zappi unreachable (%s) -- holding the slot", exc)
            return False
        if state is None:
            return False

        if not state.get("finished"):
            if self._car_finished_at is not None:
                log.info("Zappi: %s -- the car resumed, cancelling the "
                         "pending release", state["status"])
                self._car_finished_at = None
                self._finish_announced = False
            return False

        if self._car_finished_at is None:
            self._car_finished_at = now
            self._finish_announced = False
            log.info("Zappi: %s, %.2f kW -- the car has finished; releasing "
                     "at %s local, the end of this half hour",
                     state["status"], state["power_kw"] or 0.0,
                     next_half_hour(now).astimezone(LOCAL_TZ).strftime("%H:%M"))

        due = next_half_hour(self._car_finished_at) - timedelta(
            seconds=RELEASE_LEAD)
        if now < due:
            return False
        # Said once, not on every tick for the rest of the slot -- this keeps
        # returning True until the slot ends or the car resumes.
        if not self._finish_announced:
            self._finish_announced = True
            log.info("car finished at %s local and this half hour is now paid "
                     "for -- standing down rather than importing at peak",
                     self._car_finished_at.astimezone(LOCAL_TZ)
                     .strftime("%H:%M"))
        return True

    def _car_allowance_left(self, now: datetime) -> bool:
        """Would the half hour we are charging in still bill off-peak?

        False once the car's smart-charging minutes since midday, plus the
        rest of this half hour (assuming it charges throughout) and a margin,
        pass CAR_CAP_MINUTES. Counted from the Zappi's own per-minute history,
        cached for CAR_CAP_REFRESH and extrapolated in between as if the car
        were charging the whole time.

        Fails OPEN, unlike confirmation, but only with no count at all for
        this allowance day: if the history cannot be read we keep today's
        behaviour. The allowance is rarely reached on an
        evening (the count restarts at noon), and failing closed would hand
        back real cheap slots on every myenergi hiccup.
        """
        if not CAR_CAP_MINUTES or self.zappi is None \
                or not hasattr(self.zappi, "_get"):
            return True
        if self._car_used is None or \
                now - self._car_used[0] >= CAR_CAP_REFRESH:
            used = self._fetch_car_minutes(now)
            if used is not None:
                self._car_used = (now, used)
            elif self._car_used is None or \
                    cap_day_start(self._car_used[0]) != cap_day_start(now):
                return True       # never had a count for this day: fail open
            # else: one failed refresh must not throw away a good count --
            # after a refusal that would flip straight back to charging at
            # peak. Keep extrapolating from it, and retry next tick.
        fetched_at, used_then = self._car_used
        used = used_then + (now - fetched_at).total_seconds() / 60
        # The half hour we are deciding for: RELEASE_LEAD ahead, so a release
        # for the NEXT half hour lands before its boundary, not 30 s into it.
        ends = next_half_hour(now + timedelta(seconds=RELEASE_LEAD))
        projected = used + (ends - now).total_seconds() / 60 \
            + CAR_CAP_MARGIN_MIN
        if projected <= CAR_CAP_MINUTES:
            return True
        key = ends.isoformat()
        if self._car_cap_said != key:
            self._car_cap_said = key
            log.warning("car allowance: %.0f min of smart charging since noon "
                        "(cap %d), so the half hour to %s would bill at PEAK "
                        "-- not charging the battery in it", used,
                        CAR_CAP_MINUTES,
                        ends.astimezone(LOCAL_TZ).strftime("%H:%M"))
        return False

    def _fetch_car_minutes(self, now: datetime) -> int | None:
        start = cap_day_start(now)
        rows = []
        day = start.date()
        try:
            while day <= now.date():
                raw = self.zappi._get(f"/cgi-jday-Z{self.zappi.serial}-"
                                      f"{day.year}-{day.month}-{day.day}")
                rows.extend(raw[next(iter(raw))] if raw else [])
                day += timedelta(days=1)
        except (ZappiError, OSError, ValueError, KeyError, StopIteration,
                TypeError) as exc:
            log.warning("car allowance: cannot read the Zappi history (%s) "
                        "-- not limiting", exc)
            return None
        return car_charge_minutes(rows, start, now)

    def _zappi_drawing(self) -> bool:
        """Is the car actually taking charge right now?

        Fails closed: an unreachable Zappi means we do NOT know the dispatch
        activated, and guessing wrong costs peak rate.
        """
        if self.zappi is None:
            return False
        try:
            state = self.zappi.status()
        except (ZappiError, OSError) as exc:
            log.warning("Zappi unreachable (%s) -- treating the dispatch as "
                        "unconfirmed", exc)
            return False
        if state is None:
            log.warning("no Zappi on the account -- dispatch unconfirmed")
            return False
        # POWER, not status. Boosting is what an Octopus dispatch looks like,
        # but it only means the Zappi is OFFERING charge: on 2026-12-11 it sat
        # in Boosting at 0 kW for nine minutes while the car declined (fixed
        # by a replug), and the battery imported ~10 kW on a dispatch the car
        # was not completing. A dispatch only bills off-peak if the car draws.
        #
        # Normally Boosting reaches real power within 30-60 s (9 of 10 past
        # confirmations at 0 kW did), so this costs one tick at the start of a
        # slot. It applies to FIRST confirmation only: once confirmed, a car
        # that pauses keeps the slot (see _release_for_finished_car).
        power = state["power_kw"] or 0.0
        drawing = power > 0.2
        log.info("Zappi: %s, %s, %.2f kW", state["status"], state["plug"],
                 power)
        if state["charging"] and not drawing:
            log.info("Zappi is %s but the car is drawing nothing -- not yet "
                     "proof the dispatch will complete", state["status"])
        return drawing

    def write_state(self, state: PlantState, action: str) -> bool:
        """Publish this tick's plant reading. Never raises.

        Atomic: written to a temporary file in the same directory and
        renamed, because the dashboard may read at any moment and a
        half-written file would be a crash in the thing watching for
        trouble. Same reasoning as everything else here -- a monitoring
        aid must not be able to harm what it monitors, and that includes
        failing to write it.
        """
        path = state_path(STATE_FILE)
        # Read ONCE and cache. The battery's rated capacity never changes, and
        # publishing it means the dashboard can show kWh alongside SOC without
        # hard-coding this plant's 24.18 into a file meant to be shared -- a
        # second adopter would otherwise get a confidently wrong number.
        if self._capacity_kwh is None:
            try:
                self._capacity_kwh = self.client.read_u32(
                    R.ESS_RATED_CAPACITY.address, holding=False) / 100.0
            except Exception:                     # noqa: BLE001
                self._capacity_kwh = 0.0          # asked, unavailable
        payload = {
            "at": utcnow().isoformat(),
            "local": datetime.now().isoformat(timespec="seconds"),
            "soc": state.soc,
            "grid_kw": state.grid_kw,
            "ess_kw": state.ess_kw,
            "enable": state.enable,
            "mode": state.mode,
            "work_mode": state.work_mode,
            "charge_limit_kw": state.charge_limit_kw,
            "action": action,
            "lease_held": bool(self.lease.held),
            "cloud_held": bool(self.cloud_held),
            "slots_known": len(self._slots),
            "agent_version": AGENT_VERSION,
            "dry_run": bool(self.dry_run),
            "capacity_kwh": self._capacity_kwh or None,
        }
        try:
            temp = path.with_name(path.name + ".tmp")
            with open(temp, "w", encoding="utf-8") as handle:
                json.dump(payload, handle, sort_keys=True)
            os.replace(temp, path)
            return True
        except Exception as exc:                  # noqa: BLE001 - deliberate
            log.warning("could not write %s (%s) -- the plant is unaffected",
                        STATE_FILE, exc)
            return False

    def send_heartbeat(self, state: PlantState, action: str) -> bool:
        """Tell the off-box watchdog what we just saw. Never raises.

        The watchdog cannot command anything, so this is a one-way report.
        Everything is caught, including the unexpected: a controller that dies
        because a monitoring endpoint returned malformed JSON would be a
        spectacular own goal.
        """
        if not self.heartbeat_url or not self.site_token:
            return False
        lease = control.read_state()
        payload = {
            # BOTH actuators must be reported, and for a long time only one
            # was. The cloud path never touches self.lease -- it selects a
            # charge profile instead -- so `lease_held` was False through
            # every --via-cloud slot, and the watchdog's whole severity
            # judgement keys off it. An agent that died mid-charge on the
            # path that actually runs every night was therefore reported as
            # WARN ("nothing held -- plant is not at risk") when the plant
            # was in fact importing from the grid with nobody watching: the
            # one alarm that matters, wrong precisely when it mattered.
            "lease_held": bool(self.lease.held),
            "cloud_held": bool(self.cloud_held),
            "lease_expires": (lease or {}).get("expires_at"),
            "soc": state.soc,
            "mode": state.mode,
            "enable": state.enable,
            "action": action,
            "slots_known": len(self._slots),
            "reverted_at": self._reverted_at,
            "agent_version": AGENT_VERSION,
        }
        request = urllib.request.Request(
            self.heartbeat_url, data=json.dumps(payload).encode(),
            headers={"Content-Type": "application/json",
                     "Authorization": f"Bearer {self.site_token}"},
            method="POST")
        try:
            with urllib.request.urlopen(
                    request, timeout=HEARTBEAT_TIMEOUT) as response:
                return 200 <= response.status < 300
        except Exception as exc:                  # noqa: BLE001 - deliberate
            log.warning("heartbeat failed (%s) -- the plant is unaffected",
                        exc)
            return False

    def _sleep(self, seconds: float) -> None:
        """Sleep in chunks so a re-poll request can cut it short.

        The first dispatch after plugging in starts a few minutes after the
        plug goes in and runs to the next half-hour boundary, so it lands
        between scheduled polls. SIGHUP and the .repoll file are both ways to
        say "I have just plugged in, look now" without waiting for :25 or
        :55; the file is the one that works on every host.
        """
        global _refresh
        # Against the WALL CLOCK, not a countdown. If the host suspends -- a
        # closed laptop lid does exactly this -- the process freezes mid-sleep
        # and a countdown resumes as though no time passed, leaving the agent
        # hours behind the schedule it is meant to be reconciling. Comparing
        # to the clock means a suspend is noticed the instant we wake.
        deadline = utcnow() + timedelta(seconds=seconds)
        while not _stop_requested():
            now = utcnow()
            if now >= deadline:
                return
            if _refresh:
                _refresh = False
                log.info("SIGHUP -- re-polling now")
                return
            if repoll_requested():
                log.info("%s -- re-polling now", REPOLL_FILE.name)
                return
            time.sleep(min(SLEEP_CHUNK,
                           (deadline - now).total_seconds()))
        # A suspend long enough to overshoot the deadline lands here with the
        # next tick due immediately, which is what we want.

    def sleep_seconds(self, now: datetime, slots: list[Slot]) -> float:
        # Base cadence is the half-hour grid. The exception is actively
        # holding a bonus slot: a withdrawal mid-charge costs real money, so
        # that case keeps its own faster check.
        wake = min(next_poll(now),
                   now + timedelta(seconds=BASE_POLL_INTERVAL))
        if self._holding_dispatch:
            wake = min(wake, now + timedelta(seconds=DISPATCH_POLL_INTERVAL))
        if self._awaiting_confirmation:
            wake = min(wake, now + timedelta(seconds=CONFIRM_POLL_INTERVAL))
        event = next_event(slots, now)
        if event is not None:
            wake = min(wake, event)
        # A second of slack, so we wake just after the boundary rather than
        # a hair before it and have to go round again. Plus a little jitter,
        # so many installations on the same tariff do not poll in lockstep.
        delay = (wake - now).total_seconds() + 1.0
        return max(1.0, delay + random.uniform(0, POLL_JITTER_SECONDS))

    def run(self) -> int:
        # Only announce what is actually in force. On the cloud path the rate
        # comes from the app profile and there is no lease, so printing
        # "charge 5.00 kW, lease TTL 15 min" would describe machinery that is
        # not running. The SOC ceiling is announced either way because it is
        # applied in tick(), above the split, so it genuinely governs both.
        dry = ", DRY RUN" if self.dry_run else ""
        if self.cloud is not None:
            log.info("reconciler started (charging via cloud profile %s at "
                     "whatever rate it is configured for, target SOC %.1f%%, "
                     "no lease%s)",
                     self.charge_profile_id, self.target_soc, dry)
        else:
            log.info("reconciler started (charge %.2f kW, target SOC %.1f%%, "
                     "lease TTL %d min%s)", self.charge_kw, self.target_soc,
                     LEASE_TTL_MINUTES, dry)
        if not self.dry_run and self.cloud is None:
            # Say this every start, because it is the one thing that makes
            # this unsuitable for some plants and it cannot be detected from
            # here -- the operational mode has no Modbus register.
            #
            # Not on the cloud path: it never enables Remote EMS at all
            # (40029 stays 0), so there is no release to revert the mode.
            log.warning(
                "NOTE: releasing Remote EMS always returns this plant to "
                "SELF-CONSUMPTION, not to whatever mode was selected before. "
                "If your plant runs Self-Consumption anyway, that is a no-op. "
                "If it runs Sigen AI, every slot will cost you that setting "
                "until you restore it in the app.")
        clear_repoll_trigger()
        while True:
            now = utcnow()
            try:
                # No argument: tick reads the clock itself, twice -- once to
                # fetch, once to decide -- so the decision is not made on a
                # timestamp that is already six seconds old.
                self.tick()
                slots = self._slots      # tick() already polled; one call only
            except (ModbusError, OSError) as exc:
                # Fail safe: we would rather give the plant back and lose a
                # cheap slot than hold a charge command we cannot see.
                log.error("tick failed (%s) -- releasing and retrying", exc)
                self.safe_release()
                slots = []
            # The plant drops an idle TCP connection long before our next
            # 30-minute poll, so holding one open just means every tick opens
            # with a failed call and a retry. Observed overnight: 12 ticks,
            # 12 identical warnings. Close it deliberately and reconnect on
            # the next call, which SigenClient does for us.
            try:
                self.client.close()
            except OSError:
                pass
            delay = self.sleep_seconds(utcnow(), slots)
            log.debug("sleeping %.0fs", delay)
            before = utcnow()
            self._sleep(delay)
            overshoot = (utcnow() - before).total_seconds() - delay
            if overshoot > 60:
                log.warning("woke %.0fs later than intended -- the host was "
                            "probably suspended. Anything held would NOT have "
                            "been renewed or released while it slept.",
                            overshoot)

    def safe_release(self) -> None:
        """Release, swallowing failures. Called from the error path and from
        atexit, where raising would obscure the original problem."""
        try:
            if self.lease.held:
                self.lease.release()
        except (ModbusError, OSError) as exc:
            log.error("RELEASE FAILED (%s). The plant may still be under "
                      "Remote EMS control. Run: python3 control.py release",
                      exc)
        if self.heat is not None:
            # Do not leave the house boosted when the agent stops.
            self.heat.release()


# --------------------------------------------------------------------------
# startup
# --------------------------------------------------------------------------

def _pid_alive_posix(pid: int) -> bool | None:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False         # stale pid, the process is gone
    except PermissionError:
        return True          # alive, just not ours to signal
    except OSError:
        return None          # cannot tell
    return True


def _pid_alive_windows(pid: int) -> bool | None:
    import ctypes
    from ctypes import wintypes

    SYNCHRONIZE = 0x00100000
    ERROR_ACCESS_DENIED = 5
    WAIT_TIMEOUT = 0x00000102

    try:
        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        k32.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL,
                                    wintypes.DWORD)
        k32.OpenProcess.restype = wintypes.HANDLE
        k32.WaitForSingleObject.argtypes = (wintypes.HANDLE, wintypes.DWORD)
        k32.WaitForSingleObject.restype = wintypes.DWORD
        k32.CloseHandle.argtypes = (wintypes.HANDLE,)
        handle = k32.OpenProcess(SYNCHRONIZE, False, pid)
        if not handle:
            # ACCESS_DENIED means it exists and simply is not ours to open --
            # the same case as EPERM above. Anything else, in practice
            # ERROR_INVALID_PARAMETER, means there is no such pid.
            return ctypes.get_last_error() == ERROR_ACCESS_DENIED
        try:
            # A handle can outlive the process it names, so opening one is
            # not proof of life. Waiting zero milliseconds separates them:
            # a running process times out, an exited one signals at once.
            return k32.WaitForSingleObject(handle, 0) == WAIT_TIMEOUT
        finally:
            k32.CloseHandle(handle)
    except (OSError, AttributeError, ValueError):
        return None


def pid_alive(pid: int) -> bool | None:
    """Is that pid a live process? None if the platform will not say.

    os.kill(pid, 0) is the Unix idiom -- signal 0 is checked for permission
    and then delivered to nothing. On Windows os.kill means something else
    entirely: CPython implements it as TerminateProcess, so asking the
    question KILLS the process being asked about, ProcessLookupError is
    never raised, and Windows recycles pids fast enough that a stale
    .lease.json could aim that at something unrelated. Hence a real branch
    rather than a portable-looking one-liner.
    """
    if sys.platform == "win32":
        return _pid_alive_windows(pid)
    return _pid_alive_posix(pid)


def another_controller_running() -> int | None:
    """A live pid in the lease file that is not us means two controllers."""
    state = control.read_state()
    if not state:
        return None
    pid = state.get("pid")
    if not isinstance(pid, int) or pid == os.getpid():
        return None
    # "Cannot tell" reads as "not running", as it always has: a lease file we
    # are unable to interpret must not lock the agent out permanently.
    return pid if pid_alive(pid) else None


def _read_lock_pid() -> int | None:
    """Whatever pid the lock file names, ours included. None if unreadable."""
    try:
        text = AGENT_LOCK_FILE.read_text(encoding="utf-8").strip()
    except OSError:
        return None          # absent, or unreadable: both read as no lock
    try:
        return int(text)
    except ValueError:
        return None          # garbage, so stale


def _looks_like_an_agent(pid: int) -> bool | None:
    """Does that pid's command line name this agent? None if we cannot see.

    The lock is held for the WHOLE time the agent runs, where `.lease.json`
    existed only during a hold -- so after a power cut it always names a pid
    from the previous boot. If the kernel has since recycled that number to
    something unrelated and alive, every launcher would refuse for ever, and
    the plant would simply never charge again. This separates "our agent is
    already running" from "that number belongs to something else now".

    Linux only, which is where the agent is deployed and where a reboot
    therefore matters. Elsewhere there is no /proc, the answer is None, and
    the caller falls back to treating a live pid as a conflict -- the
    behaviour before this check existed.
    """
    try:
        with open(f"/proc/{pid}/cmdline", "rb") as handle:
            cmdline = handle.read()
    except OSError:
        return None          # no /proc, or not ours to read: cannot tell
    return b"reconcile" in cmdline


def _lock_holder() -> int | None:
    """A LIVE pid in the lock file, that is not us, that IS an agent."""
    pid = _read_lock_pid()
    if pid is None or pid == os.getpid():
        return None
    # "Cannot tell" reads as "not running", exactly as another_controller_
    # running() treats it, and for the same reason: a lock file we cannot
    # interpret must not lock the agent out permanently.
    if not pid_alive(pid):
        return None
    # Alive is not enough. Only a command line that positively does NOT name
    # the agent clears the lock -- "cannot tell" keeps it, so this can free a
    # recycled pid without ever freeing a real one.
    return None if _looks_like_an_agent(pid) is False else pid


def acquire_agent_lock() -> int | None:
    """Claim sole control of this plant. Returns the other pid if refused.

    The lease file cannot do this job, and that gap ran unnoticed for weeks.
    `.lease.json` exists only on the MODBUS path, so another_controller_
    running() guards nothing at all under --via-cloud -- the path that
    actually runs every night. On 2026-09-30 two agents had been running for
    five days: a transient DNS failure made one release and restore the
    owner's mode, and the other read its sibling's restore through all three
    _lost_the_plant gates -- 30003 AND the cloud, both telling the truth --
    as the owner taking the plant back, and stood down for the rest of a
    confirmed bonus slot. The gates cannot tell an owner from a sibling.

    _cloud_stop already said so in a comment: "one agent per plant is what
    actually prevents that failure". It was diagnosed and never enforced.
    This enforces it for BOTH actuators, because the next gap would
    otherwise be whichever one the guard was not written against.
    """
    for _ in range(3):
        try:
            fd = os.open(AGENT_LOCK_FILE,
                         os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o644)
        except FileExistsError:
            other = _lock_holder()
            if other is not None:
                return other
            try:
                AGENT_LOCK_FILE.unlink()   # stale: the pid in it is gone
            except OSError:
                pass                       # someone else cleared it first
            continue
        except OSError as exc:
            # A lock we cannot create must not stop the agent charging. The
            # duplicate is a costly bug; refusing to run at all is worse.
            log.warning("could not create %s (%s) -- starting UNGUARDED",
                        AGENT_LOCK_FILE, exc)
            return None
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                handle.write(f"{os.getpid()}\n")
        except OSError as exc:
            log.warning("could not write %s (%s) -- starting UNGUARDED",
                        AGENT_LOCK_FILE, exc)
            return None
        # Creating it is not the same as winning it. Two agents that both
        # find the SAME stale file can each unlink it and each create their
        # own, so the file is re-read: whoever it names is the holder.
        # This narrows the race to the gap between write and re-read rather
        # than closing it -- flock would close it, and is not on Windows,
        # which this agent supports. The race observed in the wild was 26
        # SECONDS wide, so the check is comfortably sized for it.
        holder = _read_lock_pid()
        return None if holder == os.getpid() else holder
    return _lock_holder()


def release_agent_lock() -> None:
    """Drop the lock, but only when it is still ours.

    A --dry-run run never took it, and an agent that lost the race above
    must not delete the winner's lock on its way out.
    """
    if _read_lock_pid() != os.getpid():
        return
    try:
        AGENT_LOCK_FILE.unlink()
    except OSError:
        pass


def setup_logging(path: str | None, verbose: bool) -> None:
    handlers: list[logging.Handler] = [logging.StreamHandler(sys.stdout)]
    if path:
        handlers.append(logging.FileHandler(path))
    logging.basicConfig(
        level=logging.DEBUG if verbose else logging.INFO,
        format="%(asctime)s %(levelname)-7s %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
        handlers=handlers,
    )


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("host", nargs="?",
                        help="SigenStor address (default: SIGEN_HOST in .env)")
    parser.add_argument("--port", type=int, default=502)
    parser.add_argument("--kw", type=float, default=DEFAULT_CHARGE_KW,
                        help=f"charge power limit (default {DEFAULT_CHARGE_KW})")
    parser.add_argument("--target-soc", type=float,
                        default=control.CHARGE_SOC_CEILING,
                        help="stop charging at this SOC")
    parser.add_argument("--once", action="store_true",
                        help="one reconcile pass, then exit")
    parser.add_argument("--dry-run", action="store_true",
                        help="log decisions but write no registers")
    parser.add_argument("--no-octopus", action="store_true",
                        help="ignore bonus slots; guaranteed window only")
    parser.add_argument("--via-cloud", action="store_true",
                        help="charge by selecting a cloud energy profile "
                             "instead of taking a Remote EMS lease. Avoids "
                             "the mode revert entirely; needs "
                             "--charge-profile and SIGEN_CLOUD_* in .env")
    parser.add_argument("--no-restore-mode", action="store_true",
                        help="do NOT put the operational mode back after a "
                             "Modbus release. Restoring happens by default "
                             "whenever SIGEN_CLOUD_* is configured, because "
                             "releasing Remote EMS always leaves the plant on "
                             "Maximum Self-Powered -- whatever you had "
                             "selected")
    parser.add_argument("--charge-profile", metavar="NAME",
                        help="name of the app profile that grid-charges, "
                             "e.g. 'OIG Charge'")
    parser.add_argument("--require-ev", action="store_true",
                        help="only charge once the car is actually drawing, "
                             "proving Octopus activated the dispatch. Without "
                             "it the agent acts on a forecast that may never "
                             "complete and would bill at peak. Works with any "
                             "charger, using Octopus's completed dispatches "
                             "-- but those lag, so it cannot confirm the "
                             "FIRST slot after you plug in. Use "
                             "--require-zappi instead if you have one")
    parser.add_argument("--require-zappi", action="store_true",
                        help="as --require-ev, but ask a myenergi Zappi "
                             "directly rather than inferring from house "
                             "load. More precise; myenergi only")
    parser.add_argument("--bonus-only", action="store_true",
                        help="command ONLY the extra slots outside "
                             "23:30-05:30. Recommended on a plant running "
                             "Sigen AI, which already handles the "
                             "guaranteed window")
    parser.add_argument("--daikin-boost", type=float, metavar="C",
                        help="while a confirmed bonus slot is live, raise "
                             "the Daikin's room setpoint to C degrees and "
                             "put it back to what its schedule says "
                             "afterwards. Also IOG_DAIKIN_BOOST_C in .env. "
                             "Needs the Daikin authorised (daikin.py "
                             "--auth-url); off by default. See "
                             "daikin_boost.py")
    parser.add_argument("--heartbeat-url",
                        help="off-box watchdog, e.g. "
                             "https://host/v1/heartbeat")
    parser.add_argument("--site-token", help="bearer token for the watchdog")
    parser.add_argument("--repoll", action="store_true",
                        help="tell a running agent to re-poll the schedule "
                             "NOW and exit. Worth doing the moment you plug "
                             "the car in: the first dispatch of a session "
                             "starts between the scheduled polls. Portable "
                             "where SIGHUP is not")
    parser.add_argument("--log-file")
    parser.add_argument("-v", "--verbose", action="store_true")
    args = parser.parse_args()

    setup_logging(args.log_file, args.verbose)

    if args.repoll:
        # Deliberately before every other check: it needs no config, no
        # network and no plant, and it must work when nothing else does.
        return request_repoll()

    if args.kw <= 0:
        log.error("--kw must be positive")
        return 2
    if LEASE_TTL_MINUTES > control.MAX_LEASE_MINUTES:
        log.error("LEASE_TTL_MINUTES exceeds the %d min ceiling",
                  control.MAX_LEASE_MINUTES)
        return 2

    other = another_controller_running()
    if other is not None:
        log.error("pid %d already holds %s -- refusing to start a second "
                  "controller", other, control.STATE_FILE.name)
        return 2

    if not args.dry_run:
        # --dry-run is exempt deliberately: it commands nothing, so two of
        # them cannot fight over the plant, and `--dry-run --once` is the
        # documented way to ask a running agent what it would do.
        other = acquire_agent_lock()
        if other is not None:
            log.error(
                "pid %d already holds %s -- refusing to start a second "
                "agent. One agent per plant: two of them take turns "
                "restoring the owner's mode, and read each other's restores "
                "as the owner taking the plant back. If that pid is not an "
                "agent, delete the file.", other, AGENT_LOCK_FILE)
            return 2

    try:
        host = resolve_host(args.host)
        cloud_client = None
        restore_client = None
        profile_id = None
        if not args.via_cloud and not args.no_restore_mode:
            # On by default: a release always leaves the plant on a mode the
            # owner did not choose, so restoring is the norm and declining is
            # the deliberate act.
            import sigencloud
            try:
                restore_client = sigencloud.client_from_env()
            except ConfigError:
                log.warning(
                    "NO MODE RESTORE: releasing Remote EMS always leaves this "
                    "plant on Maximum Self-Powered, whatever you had "
                    "selected, and there is no Modbus register to undo it. "
                    "Set SIGEN_CLOUD_* in .env to have it put back "
                    "automatically, or pass --no-restore-mode to silence "
                    "this.")
        if args.via_cloud:
            import sigencloud
            if not args.charge_profile:
                log.error("--via-cloud needs --charge-profile NAME")
                return 2
            cloud_client = sigencloud.client_from_env()
            wanted = args.charge_profile.strip().lower()
            for m in (cloud_client.modes().get("energyProfileItems") or []):
                if str(m.get("name", "")).strip().lower() == wanted:
                    profile_id = int(m["profileId"])
                    break
            if profile_id is None:
                log.error("no cloud profile called %r -- run "
                          "'python3 sigencloud.py --list'", args.charge_profile)
                return 2
            log.info("cloud actuation: profile %r is id %s",
                     args.charge_profile, profile_id)
        zappi_client = None
        if args.require_zappi:
            import zappi as _z
            zappi_client = _z.client_from_env()
        octopus = None
        if not args.no_octopus:
            env = load_env()
            octopus = OctopusClient(env["OCTOPUS_API_KEY"],
                                    env["OCTOPUS_ACCOUNT_NUMBER"])
    except (ConfigError, KeyError) as exc:
        log.error("configuration: %s", exc)
        return 1

    # The watchdog address is DEPLOYMENT config, not a per-run choice, so it
    # belongs beside the other IOG_* settings in .env. Putting it only on the
    # command line means editing the systemd unit, which needs root -- and the
    # owner who runs the agent usually is not root. That friction is why this
    # plant ran for weeks with no off-box watching at all. A flag still wins,
    # for a one-off run against a different watchdog.
    heartbeat_url = args.heartbeat_url or env_setting("IOG_HEARTBEAT_URL")
    site_token = args.site_token or env_setting("IOG_SITE_TOKEN")
    if heartbeat_url and not site_token:
        # send_heartbeat needs both truthy or it silently does nothing, which
        # would look exactly like a configured watchdog that never hears from
        # us. Some services (hc-ping and friends) authenticate by URL alone.
        site_token = "unused"
        log.info("no IOG_SITE_TOKEN set; sending an inert bearer token")
    if heartbeat_url:
        log.info("heartbeat -> %s", heartbeat_url)

    try:
        with SigenClient(host, port=args.port) as client:
            rec = Reconciler(client, octopus, args.kw, args.target_soc,
                             dry_run=args.dry_run,
                             heartbeat_url=heartbeat_url,
                             site_token=site_token,
                             bonus_only=args.bonus_only,
                             zappi=zappi_client, cloud=cloud_client,
                             charge_profile_id=profile_id)
            rec.confirm_dispatch = bool(args.require_ev or args.require_zappi)
            boost_c = args.daikin_boost
            if boost_c is None and env_setting("IOG_DAIKIN_BOOST_C"):
                try:
                    boost_c = float(env_setting("IOG_DAIKIN_BOOST_C"))
                except ValueError:
                    log.error("IOG_DAIKIN_BOOST_C is not a number -- heat "
                              "boost stays OFF")
            if boost_c is not None:
                import daikin_boost
                try:
                    rec.heat = daikin_boost.HeatBoost(
                        daikin_boost.OnectaApi(load_env()), boost_c,
                        dry_run=args.dry_run)
                    log.info("heat boost: room setpoint %g C during "
                             "confirmed bonus slots", boost_c)
                except (ValueError, ConfigError) as exc:
                    log.error("heat boost NOT enabled: %s", exc)
            if restore_client is not None:
                rec.cloud_restore_client = restore_client
                rec.restore_mode_via_cloud = True
                log.info("operational mode will be restored after each "
                         "release")

            def on_signal(signum, _frame):
                log.info("caught signal %d", signum)
                raise KeyboardInterrupt

            signal.signal(signal.SIGINT, on_signal)
            signal.signal(signal.SIGTERM, on_signal)
            if hasattr(signal, "SIGHUP"):
                signal.signal(signal.SIGHUP, request_refresh)
            atexit.register(rec.safe_release)

            try:
                if args.once:
                    rec.tick()
                    return 0
                return rec.run()
            except KeyboardInterrupt:
                log.info("interrupted -- releasing")
                return 0
            finally:
                rec.safe_release()
    except (ModbusError, OSError) as exc:
        log.error("%s", exc)
        return 1
    finally:
        # Outside the SigenClient block on purpose: resolve_host or the
        # cloud login can fail before it is ever entered, and a leaked lock
        # would then refuse every later start.
        release_agent_lock()


if __name__ == "__main__":
    sys.exit(main())
