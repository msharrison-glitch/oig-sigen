#!/usr/bin/env python3
"""
Offline test of the reconciliation loop.

Two halves. The first pins down the pure schedule arithmetic -- lead times,
which slot is live, when the decision next changes -- because that is where
an off-by-one costs real money at a price boundary. The second drives whole
ticks against the mock plant and checks the properties that matter:

  * it writes only when the plant actually disagrees with the schedule;
  * it releases when a slot is withdrawn underneath it;
  * it does not charge a battery that is already at target;
  * --dry-run touches nothing;
  * a Modbus fault does not leave a lease held.

    python3 test_reconcile.py
"""

from __future__ import annotations

import logging
import os
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import control
import reconcile
import registers as R
import sigen
import sigencloud as _sc
from octopus import OctopusError, Slot
from sigen import SigenClient
from test_mock import MockPlant
import tempfile

# Android has no /tmp -- Termux puts it at $PREFIX/tmp -- so the whole
# suite refused to run on a phone until this stopped being hardcoded.
_TMP = Path(tempfile.gettempdir())

failures: list[str] = []


def check(label: str, got, want) -> None:
    ok = got == want
    print(f"  {'PASS' if ok else 'FAIL'}  {label:<58} got {got!r}")
    if not ok:
        failures.append(f"{label}: expected {want!r}, got {got!r}")


# --------------------------------------------------------------------------
# harness
# --------------------------------------------------------------------------

class FakeOctopus:
    """Stands in for OctopusClient. `slots` is swapped between ticks to
    simulate Octopus adding or withdrawing a bonus dispatch."""

    def __init__(self, slots: list[Slot]) -> None:
        self.slots = slots
        self.calls = 0

    def cheap_slots(self, hours, now, bonus_only=False):
        self.calls += 1
        self.last_bonus_only = bonus_only
        return list(self.slots)


class BrokenOctopus:
    def cheap_slots(self, hours, now, bonus_only=False):
        raise OctopusError("simulated API outage")


def _s32(kw: float) -> tuple[int, int]:
    """Split a kW value into the two registers an S32 with gain 1000 uses."""
    raw = int(round(kw * 1000)) & 0xFFFFFFFF
    return (raw >> 16) & 0xFFFF, raw & 0xFFFF


def make_plant(soc_pct: float = 50.0, enable: int = 0,
               mode: int = 0, grid_kw: float = 0.5,
               ess_kw: float = -0.3) -> MockPlant:
    """An isolated plant, so tests cannot leak state into each other.

    grid_kw/ess_kw default to a plausible idle house -- importing a little,
    battery trickling out -- and are signed, so the log formatting is
    exercised in both directions rather than only on zero.
    """
    grid_hi, grid_lo = _s32(grid_kw)
    ess_hi, ess_lo = _s32(ess_kw)
    plant = MockPlant(
        holding={40029: enable, 40031: mode,
                 40032: 0, 40033: 0,       # charge limit u32
                 40034: 0, 40035: 0},      # discharge limit u32
        input_regs={30014: int(soc_pct * 10),
                    30005: grid_hi, 30006: grid_lo,   # grid power s32
                    30037: ess_hi, 30038: ess_lo},    # ESS power s32
    )
    plant.start()
    return plant


def client_for(plant: MockPlant) -> SigenClient:
    c = SigenClient("127.0.0.1", port=plant.port)
    c._throttle = lambda: None  # type: ignore[method-assign]
    c.connect()
    return c


def reconciler(plant: MockPlant, octopus, **kw) -> reconcile.Reconciler:
    return reconcile.Reconciler(client_for(plant), octopus,
                                charge_kw=kw.pop("charge_kw", 5.0),
                                target_soc=kw.pop("target_soc", 95.0), **kw)


def slot_at(now: datetime, start_min: float, end_min: float,
            source: str = "off-peak") -> Slot:
    return Slot(now + timedelta(minutes=start_min),
                now + timedelta(minutes=end_min), source)


def main() -> int:
    logging.disable(logging.CRITICAL)      # keep the loop's chatter out
    sigen.MIN_REQUEST_INTERVAL = 0.0       # the 1 s floor would make this crawl
    # .env may tune the poll cadences, and on a host where an owner has done
    # that the suite would go red for a reason with nothing to do with
    # safety -- which is the worst outcome for a check whose whole job is to
    # be run before touching the plant. Pin them, as the clock and the state
    # file are pinned. Observed 2026-09-03: IOG_POLL_IDLE_SECONDS=90 on the
    # phone failed "an imminent boundary shortens the sleep", because at a
    # 90 s base cadence a 120 s confirmation wake shortens nothing.
    reconcile.BASE_POLL_INTERVAL = 300.0
    reconcile.DISPATCH_POLL_INTERVAL = 30.0
    reconcile.CONFIRM_POLL_INTERVAL = 30.0
    reconcile.RESUME_BAND_PCT = 10.0
    # And the declared restore mode, for the same reason: an owner who has
    # set IOG_RESTORE_MODE in .env must not turn this suite red. Caught
    # immediately after adding the key, which is the second time a new
    # override has done this -- pin every one of them here as it is added.
    reconcile._configured_restore = lambda: None
    control.STATE_FILE = _TMP / ".lease-reconcile-test.json"
    control.clear_state()

    now = datetime(2026, 1, 15, 22, 0, tzinfo=timezone.utc)

    # ---------------------------------------------------------------- pure
    print("\nLead times around a slot boundary")
    s = slot_at(now, 10, 40)                     # opens in 10 min, 30 min long
    check("well before the slot -> nothing",
          reconcile.desired_slot([s], now), None)
    check("90 s before opening -> still nothing",
          reconcile.desired_slot([s], s.start - timedelta(seconds=90)), None)
    check("30 s before opening -> commanded (60 s lead)",
          reconcile.desired_slot([s], s.start - timedelta(seconds=30)) is s,
          True)
    check("mid-slot -> commanded",
          reconcile.desired_slot([s], s.start + timedelta(minutes=5)) is s,
          True)
    check("60 s before close -> still commanded",
          reconcile.desired_slot([s], s.end - timedelta(seconds=60)) is s,
          True)
    check("15 s before close -> released (30 s lead-out)",
          reconcile.desired_slot([s], s.end - timedelta(seconds=15)), None)
    check("after the slot -> nothing",
          reconcile.desired_slot([s], s.end + timedelta(minutes=1)), None)

    print("\nConfirmation wake, 5 min before a slot opens")
    # The schedule churns, so we want to be awake and re-polling shortly
    # before committing, not merely near the boundary by luck of the cap.
    far = slot_at(now, 30, 60, "dispatch")
    begin = far.start - timedelta(seconds=reconcile.COMMAND_LEAD)
    confirm_at = begin - timedelta(seconds=reconcile.CONFIRM_LEAD
                                   - reconcile.COMMAND_LEAD)
    check("the next wake is the confirmation, not the command",
          reconcile.next_event([far], now), confirm_at)
    check("nothing to confirm while still far out",
          reconcile.upcoming([far], now), [])
    check("inside the confirmation window it is flagged",
          reconcile.upcoming([far], confirm_at + timedelta(seconds=1))
          == [far], True)
    check("but still not commanded yet",
          reconcile.desired_slot([far], confirm_at + timedelta(seconds=1)),
          None)
    check("commanded once the lead-in arrives",
          reconcile.desired_slot([far], begin) is far, True)
    check("a slot withdrawn after confirming is simply not commanded",
          reconcile.desired_slot([], begin), None)

    print("\nThe decision uses the time it is MADE, not the tick start")
    # Observed live 2026-08-31: the tick began at 22:59:27, spent ~5s on
    # Modbus reads, and decided "still in the slot" against 22:59:27 -- two
    # seconds after the 22:59:30 deadline it had just printed. The release
    # then fell to the next poll and ran 40s late, past the boundary and into
    # peak rate, which is exactly what RELEASE_LEAD exists to prevent.
    import inspect
    src = inspect.getsource(reconcile.Reconciler.tick)
    check("tick re-reads the clock before deciding",
          "if not fixed_clock" in src and "now = utcnow()" in src, True)
    check("and desired_slot is evaluated after that",
          src.index("if not fixed_clock") < src.index("desired_slot"), True)
    check("a pinned clock is still honoured, so tests stay deterministic",
          "fixed_clock = now is not None" in src, True)
    run_src = inspect.getsource(reconcile.Reconciler.run)
    check("the loop lets tick read its own clock",
          "self.tick()" in run_src, True)

    print("\nSlots too short to be worth actuating")
    tiny = slot_at(now, 10, 10.5)                # 30 s
    check("30 s slot is skipped", reconcile.is_worth_commanding(tiny), False)
    check("and never becomes the target",
          reconcile.desired_slot([tiny], tiny.start), None)
    check("30 min slot is commanded", reconcile.is_worth_commanding(s), True)

    print("\nWhen does the decision next change")
    check("next event is the confirmation wake, well before the start",
          reconcile.next_event([s], now),
          s.start - timedelta(seconds=reconcile.CONFIRM_LEAD))
    check("and the lead-in is the wake after that",
          reconcile.next_event([s], s.start
                               - timedelta(seconds=reconcile.CONFIRM_LEAD)),
          s.start - timedelta(seconds=reconcile.COMMAND_LEAD))
    check("no slots -> no event", reconcile.next_event([], now), None)

    print("\nTelemetry decodes with the right sign and gain")
    # The status line is how a charge gets diagnosed after the fact, so a
    # swapped hi/lo word, a wrong gain, or GRID_ACTIVE_POWER mistyped as the
    # adjacent PLANT_ACTIVE_POWER (30031) would all ship green without this:
    # the operator would read a wrong-signed number and conclude the battery
    # was discharging while it charged.
    plant = make_plant(soc_pct=50.0, grid_kw=2.75, ess_kw=-1.25)
    st = reconciler(plant, FakeOctopus([])).read_plant()
    check("grid power decodes positive (importing)", st.grid_kw, 2.75)
    check("ESS power decodes negative (discharging)", st.ess_kw, -1.25)
    check("status line signs both", reconcile._kw(st.grid_kw), "+2.75 kW")
    check("status line marks a discharge", reconcile._kw(st.ess_kw),
          "-1.25 kW")

    print("\nA telemetry read that fails must not break the tick")
    # read_plant runs at the top of every tick. If a cosmetic read could
    # raise, a plant that does not serve 30005/30037 would crash the loop on
    # every pass -- possibly with a lease held and nothing left to release it.
    plant = make_plant(soc_pct=50.0)
    plant.input.pop(30005, None)      # as an unsupporting firmware would
    plant.input.pop(30006, None)
    st = reconciler(plant, FakeOctopus([])).read_plant()
    check("missing grid register -> None, not an exception", st.grid_kw, None)
    check("the decision-critical reads still land", st.soc, 50.0)
    check("unreadable telemetry prints as ?", reconcile._kw(st.grid_kw), "?")

    print("\nOctopus outage falls back to the guaranteed window")
    rec = reconciler(make_plant(), BrokenOctopus())
    fell_back = rec.fetch_slots(now)
    check("fetch_slots does not raise", isinstance(fell_back, list), True)
    check("source recorded as fallback", rec._last_source, "fallback")
    check("only guaranteed off-peak slots survive",
          sorted({x.source for x in fell_back}), ["off-peak"])

    # ------------------------------------------------------------ hardware
    print("\nA planned dispatch is a forecast; the car drawing is proof")

    class FakeZappi:
        def __init__(self, charging, power=7.0, finished=False):
            self.charging, self.power, self.calls = charging, power, 0
            self.finished = finished
            self.label = "Charging"
        def status(self):
            self.calls += 1
            return {"charging": self.charging, "power_kw": self.power,
                    "finished": self.finished,
                    "status": (self.label if self.charging
                               else "Complete" if self.finished else "Paused"),
                    "plug": "x"}

    class DeadZappi:
        def status(self):
            raise reconcile.ZappiError("unreachable")

    live = slot_at(now, -5, 55, "dispatch")

    # Car idle: the slot may never complete, so importing would bill at PEAK.
    plant_z = make_plant(soc_pct=40.0)
    rec_z = reconcile.Reconciler(client_for(plant_z), FakeOctopus([live]),
                                 5.0, 95.0, bonus_only=True,
                                 zappi=FakeZappi(charging=False, power=0.0))
    rec_z.confirm_dispatch = True
    plant_z.writes.clear()
    check("car not drawing -> do not charge", rec_z.tick(now), "idle")
    check("and nothing is written", len(plant_z.writes), 0)

    # Car drawing: Octopus has activated the dispatch, so it is really cheap.
    plant_y = make_plant(soc_pct=40.0)
    zap = FakeZappi(charging=True)
    rec_y = reconcile.Reconciler(client_for(plant_y), FakeOctopus([live]),
                                 5.0, 95.0, bonus_only=True, zappi=zap)
    rec_y.confirm_dispatch = True
    check("car drawing -> charge", rec_y.tick(now), "STARTED charging")
    check("mode 3 latched", plant_y.holding[40031], 3)

    # Once seen, the slot stays confirmed: a car that cycles must not make us
    # acquire and release every few minutes.
    zap.charging = False
    check("a mid-slot pause does not drop the lease",
          rec_y.tick(now), "holding")
    # The charger IS consulted again after confirmation -- that is how a
    # FINISHED car is noticed. What stays sticky is the confirmation itself:
    # a pause is "not now", not "not again", so the lease survives it.
    check("but the charger is still consulted, to catch a finished car",
          zap.calls, 2)

    # ------------------------------------------- the car finishes mid-slot
    # Octopus withdraws the rest of a dispatch once the car is done, but it
    # took ~18 minutes to do so on 2026-09-04, and every one of those minutes
    # bills at PEAK. So release ourselves -- at the settlement boundary, not
    # on the spot, because Octopus pays for the whole half hour containing
    # the car's last charging (confirmed 2026-09-25: the car stopped partway
    # through 21:00-21:30 local and that half hour still settled in full).
    print("\nA finished car hands the slot back, at the half-hour boundary")

    # 22:05, so the boundary is 22:30 and the arithmetic is readable.
    t05 = now.replace(minute=5, second=0, microsecond=0)
    span = slot_at(t05, -5, 115, "dispatch")     # 22:00 -> 00:00, well past it

    def finishing_rec():
        plant = make_plant(soc_pct=40.0)
        z = FakeZappi(charging=True)
        r = reconcile.Reconciler(client_for(plant), FakeOctopus([span]),
                                 5.0, 95.0, bonus_only=True, zappi=z)
        r.confirm_dispatch = True
        r.tick(t05)                              # confirm it while drawing
        return r, z

    rec_f, zap_f = finishing_rec()
    zap_f.charging, zap_f.finished = False, True
    check("the car finishes -> keep charging to the boundary",
          rec_f.tick(t05 + timedelta(minutes=10)), "holding")
    check("still holding one second before the release point",
          rec_f.tick(t05.replace(minute=30) - timedelta(seconds=31)),
          "holding")
    check("and hands back at the boundary, less RELEASE_LEAD",
          rec_f.tick(t05.replace(minute=30) - timedelta(seconds=30)),
          "RELEASED")

    # A PAUSED car is "not now", not "not again" -- it must not trigger this.
    rec_p, zap_p = finishing_rec()
    zap_p.charging, zap_p.power = False, 0.0     # paused, never finished
    check("a paused car never triggers the release",
          rec_p.tick(t05.replace(minute=59)), "holding")

    # Finished, then resumed: the pending release is cancelled outright.
    rec_r, zap_r = finishing_rec()
    zap_r.charging, zap_r.finished = False, True
    rec_r.tick(t05 + timedelta(minutes=5))       # arms the release
    zap_r.charging, zap_r.finished = True, False
    check("a car that resumes cancels the pending release",
          rec_r.tick(t05.replace(minute=30) + timedelta(minutes=1)),
          "holding")
    check("and the armed time is cleared", rec_r._car_finished_at, None)

    # Finishing at 22:29 must release at 22:30, not wait for 23:00.
    rec_e, zap_e = finishing_rec()
    zap_e.charging, zap_e.finished = False, True
    rec_e.tick(t05.replace(minute=29))
    check("finishing at :29 releases at :30, not an hour later",
          rec_e.tick(t05.replace(minute=30) - timedelta(seconds=30)),
          "RELEASED")

    check("boundary maths: 22:29 -> 22:30",
          reconcile.next_half_hour(t05.replace(minute=29)).minute, 30)
    check("22:30 is not its own boundary -- that half hour is unpaid",
          reconcile.next_half_hour(t05.replace(minute=30)).hour,
          (t05.hour + 1) % 24)

    # An unreachable charger must NOT release. Everywhere else in the agent
    # "unknown" fails closed; here that would mean giving back a slot we are
    # entitled to, on no evidence at all.
    rec_u, _ = finishing_rec()
    rec_u.zappi = DeadZappi()
    check("an unreachable charger holds the slot, it does not hand it back",
          rec_u.tick(t05 + timedelta(minutes=10)), "holding")

    # A car that starts mid-slot must still be caught: check again soon
    # rather than waiting for the next :25/:55 poll.
    plant_w = make_plant(soc_pct=40.0)
    zap_w = FakeZappi(charging=False, power=0.0)
    rec_w = reconcile.Reconciler(client_for(plant_w), FakeOctopus([live]),
                                 5.0, 95.0, bonus_only=True, zappi=zap_w)
    rec_w.confirm_dispatch = True
    check("declined while the car is idle", rec_w.tick(now), "idle")
    check("but flagged as worth watching",
          rec_w._awaiting_confirmation, True)
    check("so the next look is soon, not at :25",
          rec_w.sleep_seconds(now, [live]) <= reconcile.CONFIRM_POLL_INTERVAL
          + reconcile.POLL_JITTER_SECONDS + 1, True)
    # Boosting at 0 kW is the Zappi OFFERING charge, not the car taking it.
    # Observed 2026-12-11: nine minutes of this while the car declined, and
    # the battery imported ~10 kW on a dispatch that was not completing.
    zap_w.charging = True
    check("Boosting at 0 kW is not confirmation", rec_w.tick(now), "idle")
    check("and it keeps watching", rec_w._awaiting_confirmation, True)
    zap_w.power = 6.3
    check("car starts mid-slot -> we ride the remainder",
          rec_w.tick(now), "STARTED charging")
    check("and stop watching once committed",
          rec_w._awaiting_confirmation, False)

    # ------------------------------------- Octopus errors mid-dispatch
    # KT-CT-4340 "Unable to fetch planned dispatches" hit twice on 2026-12-11
    # in the middle of a live dispatch, and each one handed back a slot the
    # car was drawing in. A confirmed slot now rides it out on the last good
    # schedule -- but only while the Zappi shows Octopus boosting the car.
    print("\nA confirmed slot rides out an Octopus error while the car is boosted")

    class FlakyOctopus(FakeOctopus):
        down = False
        def cheap_slots(self, hours, now, bonus_only=False):
            if self.down:
                raise OctopusError("KT-CT-4340 simulated")
            return super().cheap_slots(hours, now, bonus_only)

    def outage_rec():
        plant = make_plant(soc_pct=40.0)
        z = FakeZappi(charging=True, power=7.1)
        z.label = "Boosting"
        o = FlakyOctopus([live])
        r = reconcile.Reconciler(client_for(plant), o, 5.0, 95.0,
                                 bonus_only=True, zappi=z)
        r.confirm_dispatch = True
        check("  (setup) confirmed and charging", r.tick(now),
              "STARTED charging")
        o.down = True
        return r, z

    rec_o, zap_o = outage_rec()
    check("Octopus error, car boosting -> keep holding",
          rec_o.tick(now + timedelta(minutes=1)), "holding")

    rec_o, zap_o = outage_rec()
    zap_o.power = 0.0
    check("Octopus error, car at 0 kW -> release as before",
          rec_o.tick(now + timedelta(minutes=1)), "RELEASED")

    rec_o, zap_o = outage_rec()
    zap_o.label = "Charging"          # could be solar diversion, not Octopus
    check("Octopus error, plain Charging (not Boosting) -> release",
          rec_o.tick(now + timedelta(minutes=1)), "RELEASED")

    rec_o, zap_o = outage_rec()
    rec_o.zappi = DeadZappi()
    check("Octopus error AND Zappi unreachable -> release",
          rec_o.tick(now + timedelta(minutes=1)), "RELEASED")

    rec_o, zap_o = outage_rec()
    check("still holding within OUTAGE_HOLD_MAX",
          rec_o.tick(now + timedelta(minutes=29)), "holding")
    check("but not past it: a long outage could hide a withdrawal",
          rec_o.tick(now + timedelta(minutes=31)), "RELEASED")

    # An UNconfirmed slot gains nothing from this: no schedule, no charging.
    plant_n = make_plant(soc_pct=40.0)
    zap_n = FakeZappi(charging=True, power=7.1)
    zap_n.label = "Boosting"
    oct_n = FlakyOctopus([live])
    oct_n.down = True
    rec_n = reconcile.Reconciler(client_for(plant_n), oct_n, 5.0, 95.0,
                                 bonus_only=True, zappi=zap_n)
    rec_n.confirm_dispatch = True
    check("Octopus error before any confirmation -> commands nothing",
          rec_n.tick(now), "idle")

    # Unreachable Zappi must fail closed, never open.
    plant_d = make_plant(soc_pct=40.0)
    rec_d = reconcile.Reconciler(client_for(plant_d), FakeOctopus([live]),
                                 5.0, 95.0, bonus_only=True,
                                 zappi=DeadZappi())
    rec_d.confirm_dispatch = True
    plant_d.writes.clear()
    check("unreachable Zappi -> do not charge", rec_d.tick(now), "idle")
    check("fails closed, writes nothing", len(plant_d.writes), 0)

    # No Zappi configured at all: unchanged behaviour, acts on the plan.
    plant_n = make_plant(soc_pct=40.0)
    rec_n = reconcile.Reconciler(client_for(plant_n), FakeOctopus([live]),
                                 5.0, 95.0, bonus_only=True)
    check("no Zappi configured -> old behaviour",
          rec_n.tick(now), "STARTED charging")

    print("\nWithdrawals record HOW FAR into the slot they landed")
    import logging as _lg, io as _io
    stream = _io.StringIO()
    handler = _lg.StreamHandler(stream)
    reconcile.log.addHandler(handler)
    _lg.disable(_lg.NOTSET)
    reconcile.log.setLevel(_lg.INFO)

    rec_o = reconciler(make_plant(), FakeOctopus([]))
    started = now - timedelta(minutes=4)
    doomed = Slot(started, started + timedelta(minutes=30), "dispatch")
    rec_o._note_changes([doomed], now)     # first poll: nothing to compare
    rec_o._note_changes([], now)           # gone
    logged = stream.getvalue()
    reconcile.log.removeHandler(handler)
    _lg.disable(_lg.CRITICAL)
    check("withdrawal is logged", "WITHDRAWN" in logged, True)
    check("with how far into the slot it was",
          "min into it" in logged, True)

    print("\nBonus-only refuses to guess when Octopus is down")
    rec_b = reconciler(make_plant(), BrokenOctopus(), )
    rec_b.bonus_only = True
    check("no bonus slots can be confirmed -> command nothing",
          rec_b.fetch_slots(now), [])
    rec_n = reconcile.Reconciler(client_for(make_plant()), None, 5.0, 95.0,
                                 bonus_only=True)
    check("and with no client at all, likewise",
          rec_n.fetch_slots(now), [])
    rec_p = reconciler(make_plant(), FakeOctopus([]))
    rec_p.bonus_only = True
    rec_p.fetch_slots(now)
    check("the flag is passed through to the client",
          rec_p.octopus.last_bonus_only, True)

    print("\nCharger-agnostic confirmation, from completed dispatches")
    # The plant's grid meter cannot be used: chargers are commonly wired
    # outside its CT so the battery does not chase the car. Octopus's own
    # completion record works whatever the charger is.
    live_e = slot_at(now, -5, 55, "dispatch")

    class OctopusWithCompletion(FakeOctopus):
        def __init__(self, slots, completed):
            super().__init__(slots)
            self.completed = completed
        def recent_completion(self, now=None, within_minutes=40.0):
            return self.completed

    def rec_completion(completed):
        pl = make_plant(soc_pct=40.0)
        r = reconcile.Reconciler(
            client_for(pl), OctopusWithCompletion([live_e], completed),
            5.0, 95.0, bonus_only=True)
        r.confirm_dispatch = True
        return pl, r

    pl1, r1 = rec_completion(None)
    check("nothing has completed -> car not charging -> decline",
          r1.tick(now), "idle")
    check("and nothing written", len(pl1.writes), 0)

    done = slot_at(now, -35, -5, "completed")
    pl2, r2 = rec_completion(done)
    check("a recent completion -> the car IS charging -> proceed",
          r2.tick(now), "STARTED charging")

    class BrokenCompletion(FakeOctopus):
        def recent_completion(self, now=None, within_minutes=40.0):
            raise OctopusError("api down")
    pl3 = make_plant(soc_pct=40.0)
    r3 = reconcile.Reconciler(client_for(pl3), BrokenCompletion([live_e]),
                              5.0, 95.0, bonus_only=True)
    r3.confirm_dispatch = True
    check("API failure fails closed", r3.tick(now), "idle")
    check("writes nothing", len(pl3.writes), 0)

    print("\nRestoring the owner's mode is retried until it succeeds")
    import sigencloud
    from pathlib import Path as _P2
    sigencloud.CLOUD_STATE = _TMP / ".cloud-mode-restore-test.json"
    sigencloud.clear_cloud_state()

    class RestoreCloud:
        def __init__(self, mode=1, profile=-1, fail=0):
            self.mode, self.profile = mode, profile
            self.sets, self.fail = [], fail
        def current_mode(self):
            return {"currentMode": self.mode, "currentProfileId": self.profile}
        def set_mode(self, m, p=-1):
            if self.fail > 0:
                self.fail -= 1
                raise RuntimeError("cloud down")
            self.sets.append((m, p)); self.mode, self.profile = m, p
            return {"code": 0}
        def set_mode_verified(self, m, p=-1):
            # Mirrors the real client: write, then read back and prove it.
            r = self.set_mode(m, p)
            cur = self.current_mode()
            if cur.get("currentMode") != m or (
                    p != -1 and cur.get("currentProfileId") != p):
                raise _sc.SigenCloudError("mode did not take")
            return r
        def firmware_revert(self):
            # What the plant actually does when Remote EMS is released:
            # drops to Maximum Self-Powered regardless of what was selected.
            self.mode, self.profile = 0, -1

    live_r = slot_at(now, -5, 55, "dispatch")

    def modbus_rec(cloud, slots=(live_r,)):
        pl = make_plant(soc_pct=40.0)
        r = reconcile.Reconciler(client_for(pl), FakeOctopus(list(slots)),
                                 5.0, 95.0, bonus_only=True)
        r.cloud_restore_client = cloud
        r.restore_mode_via_cloud = True
        return pl, r

    # Whatever mode was set is what comes back -- including a custom profile.
    pl, rec_r = modbus_rec(RestoreCloud(mode=9, profile=9664))
    check("captures mode AND profile before the lease",
          (rec_r.tick(now), rec_r._mode_before_lease),
          ("STARTED charging", (9, 9664)))
    rec_r.octopus.slots = []
    rec_r.cloud_restore_client.firmware_revert()
    check("releases", rec_r.tick(now), "RELEASED")
    check("restores the custom profile, not a default",
          rec_r.cloud_restore_client.sets, [(9, 9664)])
    check("nothing outstanding", sigencloud.pending_restore(), None)

    # The restore must survive the agent dying, so it is recorded when the
    # lease is TAKEN -- not after a release that may never happen.
    sigencloud.clear_cloud_state()
    pl_k, rec_k = modbus_rec(RestoreCloud(mode=9, profile=9664))
    rec_k.tick(now)
    st = sigencloud.read_cloud_state()
    check("mode recorded the moment the lease is taken",
          (st["restore_mode"], st["restore_profile"]), (9, 9664))
    check("but not yet a DEBT -- the agent is alive and holding",
          sigencloud.pending_restore(), None)
    check("because the record has a live deadline",
          datetime.fromisoformat(st["expires_at"]) > datetime.now(timezone.utc),
          True)
    check("and it becomes a debt once nobody renews it",
          sigencloud.pending_restore(
              datetime.now(timezone.utc) + timedelta(hours=1)), (9, 9664))
    first_deadline = st["expires_at"]
    rec_k.tick(now)                       # still holding
    check("and the deadline rolls forward while it holds",
          sigencloud.read_cloud_state()["expires_at"] >= first_deadline, True)
    rec_k.octopus.slots = []
    rec_k.cloud_restore_client.firmware_revert()
    rec_k.tick(now)
    check("cleared once the mode is actually back",
          sigencloud.pending_restore(), None)
    sigencloud.clear_cloud_state()

    # A failed restore is a debt, retried, not a logged shrug.
    sigencloud.clear_cloud_state()
    # fails twice: once during the release, once on the retry after it
    pl2, rec_f = modbus_rec(RestoreCloud(mode=1, fail=2))
    rec_f.tick(now)
    rec_f.octopus.slots = []
    rec_f.cloud_restore_client.firmware_revert()
    rec_f.tick(now)
    owed = sigencloud.pending_restore()
    check("a failed restore is recorded as owed", owed, (1, -1))
    plant_writes = len(pl2.writes)
    check("and blocks another lease while outstanding",
          rec_f.tick(now), "restore outstanding")
    check("no further plant writes while owing", len(pl2.writes), plant_writes)
    rec_f.octopus.slots = [live_r]
    check("next tick pays the debt and resumes",
          rec_f.tick(now), "STARTED charging")
    check("debt cleared", sigencloud.pending_restore(), None)

    # If the plant is already on the right mode, do not write pointlessly.
    sigencloud.clear_cloud_state()
    sigencloud.record_pending_restore(1, -1)
    rc = RestoreCloud(mode=1)     # plant already back on 1: nothing to do
    _, rec_ok = modbus_rec(rc, slots=())
    rec_ok.tick(now)
    check("already correct -> no pointless write", rc.sets, [])
    check("and the debt is cleared", sigencloud.pending_restore(), None)
    sigencloud.clear_cloud_state()

    print("\nCloud actuation: switch a profile, never take a lease")
    import sigencloud
    from pathlib import Path as _P
    sigencloud.CLOUD_STATE = _TMP / ".cloud-mode-reconcile-test.json"
    sigencloud.clear_cloud_state()

    class FakeCloud:
        def __init__(self, mode=1):
            self.mode, self.profile, self.sets = mode, -1, []
        def current_mode(self):
            return {"currentMode": self.mode, "currentProfileId": self.profile}
        def set_mode(self, m, p=-1):
            self.sets.append((m, p)); self.mode, self.profile = m, p
            return {"code": 0}
        def set_mode_verified(self, m, p=-1):
            # Mirrors the real client: write, then read back and prove it.
            r = self.set_mode(m, p)
            cur = self.current_mode()
            if cur.get("currentMode") != m or (
                    p != -1 and cur.get("currentProfileId") != p):
                raise _sc.SigenCloudError("mode did not take")
            return r

    live_c = slot_at(now, -5, 55, "dispatch")
    plant_c2 = make_plant(soc_pct=40.0)
    fc = FakeCloud(mode=1)
    rec_c2 = reconcile.Reconciler(client_for(plant_c2), FakeOctopus([live_c]),
                                  5.0, 95.0, bonus_only=True, cloud=fc,
                                  charge_profile_id=9664)
    plant_c2.writes.clear()
    check("starts by selecting the profile", rec_c2.tick(now),
          "STARTED charging")
    check("switched to mode 9 with the profile", fc.sets, [(9, 9664)])
    check("NO modbus write -- no lease, nothing latched",
          len(plant_c2.writes), 0)
    check("40029 untouched", plant_c2.holding[40029], 0)

    st = sigencloud.read_cloud_state()
    check("recorded how to undo it BEFORE switching",
          st["restore_mode"], 1)
    check("with a deadline past the slot",
          datetime.fromisoformat(st["expires_at"]) > live_c.end, True)

    fc.sets.clear()
    check("second tick just holds", rec_c2.tick(now), "holding")
    check("without switching again", fc.sets, [])

    oct_c2 = rec_c2.octopus
    oct_c2.slots = []
    check("slot gone -> restore the previous mode",
          rec_c2.tick(now), "RELEASED")
    check("restored to what was there before", fc.sets, [(1, -1)])
    check("state cleared", sigencloud.read_cloud_state(), None)

    print("\nThe plant being taken back mid-slot: stand down, do not fight")
    # Observed on a second plant 2026-09-07: the owner, not knowing the agent
    # was live, set the mode back to Sigen AI from the app. The agent went on
    # reporting `holding` for nine minutes because nothing re-checked that
    # its command was still in force. These pin the fix -- and, more
    # importantly, pin the three cases where it must NOT fire, because a
    # false stand-down discards the restore record and would orphan a plant
    # that is still charging.

    def held_reconciler(work_mode=None, mode=1, profile=-1):
        """A reconciler mid-slot, with 30003 answerable."""
        sigencloud.clear_cloud_state()
        plant = make_plant(soc_pct=40.0)
        if work_mode is not None:
            plant.input[30003] = work_mode
        cloud = FakeCloud(mode=mode)
        cloud.profile = profile
        rec = reconcile.Reconciler(client_for(plant), FakeOctopus([live_c]),
                                   5.0, 95.0, bonus_only=True, cloud=cloud,
                                   charge_profile_id=9664)
        rec.tick(now)                      # takes the slot
        return rec, cloud, plant

    # 1. Inside the grace window, a contradictory 30003 is STALE, not news.
    #    Measured: the register lags the cloud call by 39-43s here, 63s on a
    #    larger plant. Acting immediately would stand down on every slot's
    #    first tick.
    rec_s, cs, plant_s = held_reconciler(work_mode=R.EMS_WORK_MODE_AI)
    check("within the grace window it keeps holding", rec_s.tick(now),
          "holding")
    check("and the restore record survives",
          sigencloud.read_cloud_state() is not None, True)

    # 2. Past the grace window, with the cloud agreeing, it stands down.
    rec_s._cloud_started_at = (reconcile.utcnow()
                               - timedelta(seconds=reconcile.MODE_CONFIRM_GRACE + 60))
    cs.mode, cs.profile = R.EMS_WORK_MODE_AI, -1     # cloud agrees: not ours
    cs.sets.clear()
    check("past the grace window it stands down",
          rec_s.tick(now), "STOOD DOWN (plant taken back)")
    check("it does NOT re-assert the profile", cs.sets, [])
    check("it no longer believes it holds the plant", rec_s.cloud_held, False)
    # The owner's mode is now set. Restoring "what was there before" would
    # silently undo their choice, so the record is discarded, not applied.
    check("and the restore record is DISCARDED, not applied",
          sigencloud.read_cloud_state(), None)

    # 3. It must not grab the same slot back on the next tick.
    cs.sets.clear()
    check("the same slot is not re-acquired", rec_s.tick(now), "idle")
    check("still nothing written to the cloud", cs.sets, [])

    # 4. The cloud disagreeing means one witness only -- keep holding.
    rec_d, cd, _ = held_reconciler(work_mode=R.EMS_WORK_MODE_AI,
                                   mode=9, profile=9664)
    rec_d._cloud_started_at = (reconcile.utcnow()
                               - timedelta(seconds=reconcile.MODE_CONFIRM_GRACE + 60))
    check("30003 says lost but the cloud still says ours -> hold",
          rec_d.tick(now), "holding")
    check("record kept", sigencloud.read_cloud_state() is not None, True)

    # 5. An unreadable 30003 is not evidence of anything.
    rec_n, cn, _ = held_reconciler(work_mode=None)   # 30003 absent entirely
    rec_n._cloud_started_at = (reconcile.utcnow()
                               - timedelta(seconds=reconcile.MODE_CONFIRM_GRACE + 60))
    check("no 30003 -> holding, not standing down", rec_n.tick(now),
          "holding")

    # 6. An unreachable cloud must not cost us the restore record. Losing it
    #    while the plant is still charging is the one outcome worse than
    #    wasting a slot.
    rec_u, cu, _ = held_reconciler(work_mode=R.EMS_WORK_MODE_AI)
    rec_u._cloud_started_at = (reconcile.utcnow()
                               - timedelta(seconds=reconcile.MODE_CONFIRM_GRACE + 60))

    def _boom():
        raise RuntimeError("cloud down")
    cu.current_mode = _boom                         # type: ignore[method-assign]
    check("cloud unreachable -> holding", rec_u.tick(now), "holding")
    check("and the restore record is kept",
          sigencloud.read_cloud_state() is not None, True)
    sigencloud.clear_cloud_state()

    print("\nA crash-restart must not record the charge profile as its own restore")
    # 2026-09-03: an expired cloud token killed the agent AFTER it had
    # switched the plant. The restart read "currently on profile 9664" as the
    # owner's own setting and recorded it as the restore target, so the
    # release would have put the plant back INTO charging at peak rate.
    sigencloud.clear_cloud_state()
    plant_x = make_plant(soc_pct=40.0)
    xc = FakeCloud(mode=9)
    xc.profile = 9664                      # already on OUR charge profile
    rec_x = reconcile.Reconciler(client_for(plant_x), FakeOctopus([live_c]),
                                 5.0, 95.0, bonus_only=True, cloud=xc,
                                 charge_profile_id=9664)
    check("still charges -- the slot is real", rec_x.tick(now),
          "STARTED charging")
    stx = sigencloud.read_cloud_state()
    check("does NOT record the charge profile as the restore target",
          stx["restore_mode"] == 9 and stx["restore_profile"] == 9664, False)
    check("records the safe default instead",
          (stx["restore_mode"], stx["restore_profile"]),
          (reconcile.DEFAULT_RESTORE_MODE, -1))
    xc.sets.clear()
    rec_x.octopus.slots = []
    check("and the release puts the plant on that, not on charging",
          rec_x.tick(now), "RELEASED")
    check("restored away from the charge profile",
          xc.sets, [(reconcile.DEFAULT_RESTORE_MODE, -1)])
    sigencloud.clear_cloud_state()

    print("\nA restore that is accepted but ignored must NOT clear the deadman")
    # 2026-09-03, the expensive one. The PUT returned success, the agent
    # logged "restored mode 1" and deleted .cloud-mode.json -- and the plant
    # stayed on the charge profile for eight hours, battery frozen at 100%
    # through the whole morning peak. An unverified write is worse than a
    # failed one, because clearing the state file leaves nothing watching.
    sigencloud.clear_cloud_state()

    class DeafCloud(FakeCloud):
        """Accepts every write and changes nothing after the first."""
        def __init__(self, mode=1):
            super().__init__(mode); self.calls = 0
        def set_mode(self, m, p=-1):
            self.calls += 1
            self.sets.append((m, p))
            if self.calls == 1:                 # the acquire works
                self.mode, self.profile = m, p
            return {"code": 0}                  # ... and the restore lies

    plant_d = make_plant(soc_pct=40.0)
    dc = DeafCloud(mode=1)
    rec_d = reconcile.Reconciler(client_for(plant_d), FakeOctopus([live_c]),
                                 5.0, 95.0, bonus_only=True, cloud=dc,
                                 charge_profile_id=9664)
    check("acquires normally", rec_d.tick(now), "STARTED charging")
    rec_d.octopus.slots = []
    check("a restore that did not take is reported, not celebrated",
          rec_d.tick(now), "RESTORE FAILED")
    kept = sigencloud.read_cloud_state()
    check("and the deadman's record is KEPT, not cleared",
          kept is not None, True)
    check("still pointing at the owner's mode",
          (kept or {}).get("restore_mode"), 1)
    check("the plant really is still on the charge profile",
          dc.current_mode()["currentMode"], 9)
    sigencloud.clear_cloud_state()

    print("\nA declared restore mode beats anything read from the plant")
    # DEFAULT_RESTORE_MODE is Sigen AI, which is right for the plant this was
    # written on and wrong for anyone else. An owner on Maximum Self-Powered
    # would be moved to Sigen AI after every slot, silently. Declaring it
    # also removes the poisoned-reading class outright: there is no reading.
    sigencloud.clear_cloud_state()
    saved = reconcile._configured_restore
    try:
        reconcile._configured_restore = lambda: (0, -1)   # Max Self-Powered
        plant_r = make_plant(soc_pct=40.0)
        rc = FakeCloud(mode=9)
        rc.profile = 9664          # poisoned: we are already on OUR profile
        rec_r2 = reconcile.Reconciler(client_for(plant_r), FakeOctopus([live_c]),
                                      5.0, 95.0, bonus_only=True, cloud=rc,
                                      charge_profile_id=9664)
        check("charges as normal", rec_r2.tick(now), "STARTED charging")
        st_r = sigencloud.read_cloud_state()
        check("records what the OWNER declared, not what the plant said",
              (st_r["restore_mode"], st_r["restore_profile"]), (0, -1))
        rc.sets.clear()
        rec_r2.octopus.slots = []
        check("and releases to it", rec_r2.tick(now), "RELEASED")
        check("restored to the declared mode", rc.sets, [(0, -1)])
    finally:
        reconcile._configured_restore = saved
        sigencloud.clear_cloud_state()

    print("\nA mode only we could have set is never a restore target")
    check("our charge profile is ours",
          reconcile.is_our_own_mode(9, 9664, 9664), True)
    check("Remote EMS is ours -- that is what a lease looks like",
          reconcile.is_our_own_mode(reconcile.R.EMS_WORK_MODE_REMOTE_EMS,
                                    -1, 9664), True)
    check("Sigen AI is the owner's", reconcile.is_our_own_mode(1, -1, 9664),
          False)
    check("someone else's custom profile is the owner's",
          reconcile.is_our_own_mode(9, 5555, 9664), False)

    # The Modbus path had NEITHER protection: a run that died holding a lease
    # left the plant on Remote EMS, and the restart would record mode 7 as
    # "what the owner had" and restore the plant to it.
    pl_m = make_plant(soc_pct=40.0)
    mc = RestoreCloud(mode=reconcile.R.EMS_WORK_MODE_REMOTE_EMS, profile=-1)
    rec_m = reconcile.Reconciler(client_for(pl_m), FakeOctopus([live_r]),
                                 5.0, 95.0, bonus_only=True)
    rec_m.cloud_restore_client = mc
    rec_m.restore_mode_via_cloud = True
    rec_m.charge_profile_id = 9664
    check("Modbus path still charges", rec_m.tick(now), "STARTED charging")
    check("but does NOT record Remote EMS as the owner's mode",
          rec_m._mode_before_lease,
          (reconcile.DEFAULT_RESTORE_MODE, -1))
    control.clear_state()
    sigencloud.clear_cloud_state()

    print("\nCloud actuation refuses to switch blind")
    class BlindCloud(FakeCloud):
        def current_mode(self): return {}
    plant_b = make_plant(soc_pct=40.0)
    bc = BlindCloud()
    rec_b2 = reconcile.Reconciler(client_for(plant_b), FakeOctopus([live_c]),
                                  5.0, 95.0, bonus_only=True, cloud=bc,
                                  charge_profile_id=9664)
    check("cannot read the mode -> will not switch",
          rec_b2.tick(now), "idle (mode unreadable)")
    check("and wrote nothing", bc.sets, [])

    print("\nCold start inside a cheap slot")
    plant = make_plant(soc_pct=50.0)
    live = slot_at(now, -5, 55)
    oct_ = FakeOctopus([live])
    rec = reconciler(plant, oct_)
    plant.writes.clear()
    check("tick starts charging", rec.tick(now), "STARTED charging")
    check("write order is limit -> mode -> enable",
          [a for a, _ in plant.writes], [40032, 40031, 40029])
    check("mode 3, command charging grid first", plant.holding[40031], 3)
    check("remote EMS enabled", plant.holding[40029], 1)
    check("limit written as 5.0 kW (raw 5000)",
          plant.holding[40032] << 16 | plant.holding[40033], 5000)

    print("\nSecond tick: agrees with the plant, so writes nothing")
    plant.writes.clear()
    check("action is a no-op hold", rec.tick(now), "holding")
    check("no registers written", len(plant.writes), 0)

    print("\nLease is rolled forward, never taken out long")
    state = control.read_state()
    ttl = (datetime.fromisoformat(state["expires_at"])
           - datetime.now(timezone.utc)).total_seconds() / 60
    check("deadline is about the TTL ahead",
          round(ttl) in (reconcile.LEASE_TTL_MINUTES,
                         reconcile.LEASE_TTL_MINUTES - 1), True)
    check("and well under the 120 min ceiling",
          ttl < control.MAX_LEASE_MINUTES, True)
    check("renewal touches no registers", len(plant.writes), 0)

    print("\nOctopus withdraws the slot mid-charge")
    oct_.slots = []
    plant.writes.clear()
    check("tick releases", rec.tick(now), "RELEASED")
    check("remote EMS disabled", plant.holding[40029], 0)
    check("lease file cleared", control.read_state(), None)

    print("\nBattery already at target SOC")
    plant = make_plant(soc_pct=96.0)
    rec = reconciler(plant, FakeOctopus([live]), target_soc=95.0)
    plant.writes.clear()
    check("does not charge a full battery", rec.tick(now), "idle")
    check("nothing written", len(plant.writes), 0)

    print("\nDry run")
    plant = make_plant(soc_pct=50.0)
    rec = reconciler(plant, FakeOctopus([live]), dry_run=True)
    plant.writes.clear()
    check("reports intent only", rec.tick(now), "WOULD START charging")
    check("writes nothing at all", len(plant.writes), 0)
    check("remote EMS untouched", plant.holding[40029], 0)

    print("\nTransport blips and faults")
    plant = make_plant()
    c = client_for(plant)
    plant.faults = 1
    check("one bad response is retried through",
          reconcile.with_retry(c.read_u16, 40029), 0)
    plant.faults = 9
    try:
        reconcile.with_retry(c.read_u16, 40029)
        raised = False
    except Exception:
        raised = True
    check("a persistent fault still raises", raised, True)

    print("\nFail safe: a fault mid-tick must not leave a lease held")
    plant = make_plant(soc_pct=50.0)
    rec = reconciler(plant, FakeOctopus([live]))
    rec.tick(now)
    check("charging before the fault", plant.holding[40029], 1)
    rec.safe_release()
    check("safe_release gives the plant back", plant.holding[40029], 0)
    rec.safe_release()
    check("and is idempotent", plant.holding[40029], 0)

    print("\nRefuses to run beside another controller")
    control.write_state({"pid": os.getpid(), "expires_at":
                         datetime.now(timezone.utc).isoformat()})
    check("our own pid is not a conflict",
          reconcile.another_controller_running(), None)
    control.write_state({"pid": 999_999_999, "expires_at":
                         datetime.now(timezone.utc).isoformat()})
    check("a dead pid is not a conflict",
          reconcile.another_controller_running(), None)
    # pid 1 is init on Unix and pid 4 is the System process on Windows:
    # both are alive, and both refuse an ordinary user -- which is exactly
    # the case that must read as "alive", never as "gone".
    foreign = 4 if sys.platform == "win32" else 1
    control.write_state({"pid": foreign, "expires_at":
                         datetime.now(timezone.utc).isoformat()})
    check("a live foreign pid is a conflict (EPERM still means alive)",
          reconcile.another_controller_running(), foreign)
    control.clear_state()

    print("\nThe pid check must never kill what it is checking")
    check("our own process reads as alive",
          reconcile.pid_alive(os.getpid()), True)
    check("a pid that cannot exist reads as dead",
          reconcile.pid_alive(999_999_999), False)
    # The bug this pins down: os.kill(pid, 0) is a *test* on Unix and
    # TerminateProcess on Windows, so on Windows the liveness check would
    # kill the agent it is asking about -- or, with pids recycled, whatever
    # now holds that number. The branch must never reach os.kill there.
    saved_platform, saved_kill = sys.platform, os.kill
    saved_windows = reconcile._pid_alive_windows
    terminated: list[tuple] = []
    try:
        sys.platform = "win32"
        os.kill = lambda *a: terminated.append(a)   # TerminateProcess, really
        reconcile._pid_alive_windows = lambda pid: "asked windows"
        check("on Windows the question goes to the Windows branch",
              reconcile.pid_alive(4321), "asked windows")
        check("and os.kill is never reached", terminated, [])
    finally:
        sys.platform = saved_platform
        os.kill = saved_kill
        reconcile._pid_alive_windows = saved_windows

    # "Cannot tell" fails OPEN on purpose -- a lease file we are unable to
    # interpret must not lock the agent out for ever -- so pin the direction.
    saved_alive = reconcile.pid_alive
    control.write_state({"pid": 424_242, "expires_at":
                         datetime.now(timezone.utc).isoformat()})
    try:
        reconcile.pid_alive = lambda _pid: None
        check("a pid we cannot ask about does not block startup",
              reconcile.another_controller_running(), None)
    finally:
        reconcile.pid_alive = saved_alive
        control.clear_state()

    print("\nOne agent per plant, whichever actuator it uses")
    # The regression this pins: another_controller_running() reads
    # .lease.json, which --via-cloud NEVER writes, so the cloud path had no
    # two-controller guard at all. Every check below runs with NO lease
    # state present, which is exactly the situation that was unguarded.
    control.clear_state()
    reconcile.AGENT_LOCK_FILE = _TMP / ".agent-reconcile-test.pid"
    lock = reconcile.AGENT_LOCK_FILE
    lock.unlink(missing_ok=True)

    check("no lease state, so the OLD guard sees nothing",
          reconcile.another_controller_running(), None)
    check("a free lock is taken", reconcile.acquire_agent_lock(), None)
    check("and it names us", lock.read_text().strip(), str(os.getpid()))
    check("our own lock is not a conflict",
          reconcile.acquire_agent_lock(), None)

    # pid 1 (init) / pid 4 (System) are alive and refuse an ordinary user:
    # EPERM must read as alive, or the guard lets a second agent through.
    # _looks_like_an_agent is pinned here because the real init is NOT an
    # agent, so on Linux the recycled-pid check would rightly free it.
    saved_looks = reconcile._looks_like_an_agent
    lock.write_text(f"{foreign}\n")
    try:
        reconcile._looks_like_an_agent = lambda _pid: True
        check("a live foreign pid refuses the start",
              reconcile.acquire_agent_lock(), foreign)
        check("and the refusal leaves their lock alone",
              lock.read_text().strip(), str(foreign))
        reconcile.release_agent_lock()
        check("release must NOT remove a lock that is not ours",
              lock.exists(), True)

        # Only a positive "that is not an agent" frees a live pid, so the
        # check can never free a real agent, only a recycled number.
        reconcile._looks_like_an_agent = lambda _pid: None
        check("a live pid we cannot identify still refuses",
              reconcile.acquire_agent_lock(), foreign)

        # The reboot case. The lock is held for the whole run, not just
        # during a hold, so after a power cut it always names a pid from the
        # previous boot. If the kernel recycled that number to something
        # alive and unrelated, refusing for ever would mean the plant never
        # charges again -- the agent must take it over.
        reconcile._looks_like_an_agent = lambda _pid: False
        check("a recycled pid is not an agent, so it is taken over",
              reconcile.acquire_agent_lock(), None)
        check("and the lock then names us",
              lock.read_text().strip(), str(os.getpid()))
    finally:
        reconcile._looks_like_an_agent = saved_looks
    reconcile.release_agent_lock()

    check("a pid with no /proc entry cannot be identified",
          reconcile._looks_like_an_agent(999_999_999), None)
    if Path("/proc/self/cmdline").exists():
        # Only meaningful where /proc exists. It passes because this file is
        # itself named test_reconcile.py, which is the coupling to know about
        # if the suite is ever renamed.
        check("on Linux our own command line identifies us",
              reconcile._looks_like_an_agent(os.getpid()), True)

    lock.write_text("999999999\n")
    check("a dead pid is stale, so we take it over",
          reconcile.acquire_agent_lock(), None)
    check("and the lock now names us", lock.read_text().strip(), str(os.getpid()))

    lock.write_text("not a pid\n")
    check("garbage is stale too", reconcile.acquire_agent_lock(), None)

    reconcile.release_agent_lock()
    check("release drops our own lock", lock.exists(), False)
    reconcile.release_agent_lock()
    check("and is idempotent", lock.exists(), False)

    # Same direction as another_controller_running(): a pid we cannot ask
    # about must not lock the agent out for ever.
    lock.write_text("424242\n")
    saved_alive = reconcile.pid_alive
    try:
        reconcile.pid_alive = lambda _pid: None
        check("a pid we cannot ask about does not block the lock",
              reconcile.acquire_agent_lock(), None)
    finally:
        reconcile.pid_alive = saved_alive
    lock.unlink(missing_ok=True)

    print("\nThe schedule churns overnight, so poll and notice")
    plant_c = make_plant(soc_pct=50.0)
    oct_c = FakeOctopus([])
    rec_c = reconcile.Reconciler(client_for(plant_c), oct_c, 5.0, 95.0,
                                 bonus_only=True)
    oct_c.calls = 0
    rec_c.tick(now)
    check("one tick makes exactly one Octopus call", oct_c.calls, 1)
    check("and the slots are cached for the sleep calculation",
          rec_c._slots, [])

    bonus = slot_at(now, 30, 60, "dispatch")
    oct_c.slots = [bonus]
    rec_c.tick(now)
    check("a newly appeared slot is picked up", len(rec_c._slots), 1)
    oct_c.slots = []
    rec_c.tick(now)
    check("and a withdrawn one disappears again", len(rec_c._slots), 0)
    check("three ticks, three calls -- not six", oct_c.calls, 3)

    print("\nJitter so many installations do not poll in lockstep")
    rec_j = reconciler(make_plant(), FakeOctopus([]))
    waits = {round(rec_j.sleep_seconds(now, []), 3) for _ in range(20)}
    check("successive sleeps differ", len(waits) > 1, True)
    check("never below the interval", min(waits) >= reconcile.BASE_POLL_INTERVAL,
          True)
    check("never more than the jitter above it",
          max(waits) <= reconcile.BASE_POLL_INTERVAL
          + reconcile.POLL_JITTER_SECONDS + 1, True)

    print("\nSIGHUP cuts the sleep short, for the moment you plug in")
    import time as _t
    rec_h = reconciler(make_plant(), FakeOctopus([]))
    reconcile._refresh = False
    t0 = _t.monotonic()
    rec_h._sleep(1.0)                      # no refresh: sleeps normally
    check("a short sleep runs to completion",
          _t.monotonic() - t0 >= 0.9, True)
    reconcile.request_refresh()
    check("SIGHUP sets the flag", reconcile._refresh, True)
    t0 = _t.monotonic()
    rec_h._sleep(60.0)                     # would be a minute without it
    check("and the sleep returns at once", _t.monotonic() - t0 < 1.0, True)
    check("the flag is consumed, not sticky", reconcile._refresh, False)

    print("\nThe .repoll trigger, for hosts with no SIGHUP")
    reconcile.REPOLL_FILE = _TMP / ".repoll-test"
    reconcile._repoll_broken = False
    reconcile.clear_repoll_trigger()
    check("no file -> no request", reconcile.repoll_requested(), False)
    reconcile.REPOLL_FILE.touch()
    check("a file -> a request", reconcile.repoll_requested(), True)
    check("which is consumed, so it fires exactly once",
          reconcile.REPOLL_FILE.exists(), False)
    check("a second look sees nothing", reconcile.repoll_requested(), False)

    rec_r = reconciler(make_plant(), FakeOctopus([]))
    reconcile.REPOLL_FILE.touch()
    t0 = _t.monotonic()
    rec_r._sleep(60.0)                     # would be a minute without it
    check("the trigger cuts a long sleep short",
          _t.monotonic() - t0 < 1.0, True)
    check("and the sleep consumed it", reconcile.REPOLL_FILE.exists(), False)

    # A trigger we cannot delete would otherwise fire on every chunk for
    # ever, re-polling Octopus in a hot loop.
    reconcile.REPOLL_FILE.touch()
    saved_unlink = Path.unlink

    def _refuse(self, missing_ok=False):
        raise PermissionError("read-only")

    try:
        Path.unlink = _refuse
        check("an undeletable trigger is ignored, not spun on",
              reconcile.repoll_requested(), False)
        check("and is not retried", reconcile.repoll_requested(), False)
    finally:
        Path.unlink = saved_unlink
    reconcile._repoll_broken = False
    reconcile.clear_repoll_trigger()

    print("\n--repoll reports whether anything actually heard it")
    check("nobody listening -> failure, not a cheerful no-op",
          reconcile.request_repoll(timeout=0.5), 1)
    check("and no trigger is left lying around",
          reconcile.REPOLL_FILE.exists(), False)
    import threading
    consumer = threading.Thread(
        target=lambda: (_t.sleep(0.3), reconcile.repoll_requested()))
    consumer.start()
    check("an agent consuming it -> success",
          reconcile.request_repoll(timeout=5.0), 0)
    consumer.join()

    print("\nPolling sits on the half-hour grid, at :25 and :55")
    at = lambda h, m: datetime(2026, 1, 15, h, m, tzinfo=timezone.utc)
    check("just after the hour -> :25", reconcile.next_poll(at(21, 0)),
          at(21, 25))
    check("just after :25 -> :55", reconcile.next_poll(at(21, 26)),
          at(21, 55))
    check("just after :55 -> next hour's :25",
          reconcile.next_poll(at(21, 56)), at(22, 25))
    check("rolls over midnight", reconcile.next_poll(at(23, 59)),
          datetime(2026, 1, 16, 0, 25, tzinfo=timezone.utc))
    check("never more than 30 min away",
          max((reconcile.next_poll(at(21, m)) - at(21, m)).total_seconds()
              for m in range(60)) <= 1800, True)

    rec_c._holding_dispatch = False
    idle_wait = rec_c.sleep_seconds(at(21, 26), [])
    check("idle never waits longer than the base poll interval",
          idle_wait <= reconcile.BASE_POLL_INTERVAL
          + reconcile.POLL_JITTER_SECONDS + 1, True)
    rec_c._holding_dispatch = True
    held_wait = rec_c.sleep_seconds(at(21, 26), [])
    check("but holding a bonus slot still checks sooner",
          held_wait <= reconcile.DISPATCH_POLL_INTERVAL
          + reconcile.POLL_JITTER_SECONDS + 1, True)

    print("\nSleeping only until the decision could change")
    rec = reconciler(make_plant(), FakeOctopus([]))
    check("no events -> capped by the base poll, not the 25 min to :25",
          rec.sleep_seconds(now, []) <= reconcile.BASE_POLL_INTERVAL
          + reconcile.POLL_JITTER_SECONDS + 1, True)
    check("a new slot appearing is noticed within 5 min",
          reconcile.BASE_POLL_INTERVAL <= 300.0, True)
    soon = slot_at(now, 3, 60)
    wait = rec.sleep_seconds(now, [soon])
    check("an imminent boundary shortens the sleep",
          120 <= wait <= 121 + reconcile.POLL_JITTER_SECONDS, True)
    rec._holding_dispatch = True
    check("holding a bonus slot polls harder",
          rec.sleep_seconds(now, []) <= reconcile.DISPATCH_POLL_INTERVAL
          + reconcile.POLL_JITTER_SECONDS + 1, True)

    print("\nThe app's operational mode is read locally, from 30003")
    # Added 2026-09-04. CLAUDE.md had asserted no such register existed, and
    # believing that is why a silently-failed restore went unnoticed for
    # eight hours: every log line said enable=0 mode=0, both true, neither
    # the mode that mattered.
    pl_w = make_plant(soc_pct=50.0)
    pl_w.input[30003] = 1
    rec_w = reconciler(pl_w, FakeOctopus([]))
    st_w = rec_w.read_plant()
    check("read into PlantState", st_w.work_mode, 1)
    check("and named in the status line",
          reconcile._work_mode(st_w.work_mode), "1(Sigen AI)")
    check("an unknown value still prints", reconcile._work_mode(42), "42")
    check("and a missing one is not fatal", reconcile._work_mode(None), "?")

    # A firmware that does not serve 30003 must log a blank, not crash the
    # loop -- the same rule the other telemetry reads follow, and for the
    # same reason: a lease may be held and nothing else can release it.
    pl_n = make_plant(soc_pct=50.0)      # make_plant serves no 30003
    rec_n = reconciler(pl_n, FakeOctopus([]))
    st_n = rec_n.read_plant()
    check("absent register -> None, not an exception", st_n.work_mode, None)
    check("the decision-critical reads still land", st_n.soc, 50.0)

    print("\nThe SOC target has a band, so it does not chatter")
    # 2026-09-03: charge to 95%, release, Sigen AI exports 11.8 kW, SOC is
    # back under 95% inside two minutes, re-acquire. Four cycles in twenty
    # minutes, eight cloud writes. The cycling earns money; the switching is
    # what costs reliability, so bound the switching.
    def soc(plant, pct):
        plant.input[30014] = int(pct * 10)

    band_slot = slot_at(now, -5, 55, "dispatch")
    pl_h = make_plant(soc_pct=40.0)
    hc = FakeCloud(mode=1)
    rec_h = reconcile.Reconciler(client_for(pl_h), FakeOctopus([band_slot]),
                                 5.0, 95.0, bonus_only=True, cloud=hc,
                                 charge_profile_id=9664)
    check("well below target -> charges", rec_h.tick(now), "STARTED charging")
    soc(pl_h, 95.4)
    check("reaching the target releases", rec_h.tick(now), "RELEASED")
    soc(pl_h, 92.0)
    check("a dip just under the target does NOT re-acquire",
          rec_h.tick(now), "idle")
    soc(pl_h, 86.0)
    check("nor does one still inside the band", rec_h.tick(now), "idle")
    soc(pl_h, 84.5)
    check("below the band it resumes", rec_h.tick(now), "STARTED charging")
    check("two switches, not six", len(hc.sets), 3)

    # The band is a latch, not a floor: a plant that has never reached the
    # target must still charge at 92%, or a slot starting near full would
    # be sat out entirely.
    pl_h2 = make_plant(soc_pct=92.0)
    hc2 = FakeCloud(mode=1)
    rec_h2 = reconcile.Reconciler(client_for(pl_h2), FakeOctopus([band_slot]),
                                  5.0, 95.0, bonus_only=True, cloud=hc2,
                                  charge_profile_id=9664)
    check("never having hit the target, 92% still charges",
          rec_h2.tick(now), "STARTED charging")
    sigencloud.clear_cloud_state()

    print("\nA spent slot is not a withdrawal")
    spent = slot_at(now, -60, -10, "dispatch")   # ran and finished
    live = slot_at(now, -10, 50, "dispatch")     # started, still running
    seen: list[tuple[int, str]] = []

    class _Capture(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            seen.append((record.levelno, record.getMessage()))

    handler = _Capture()
    reconcile.log.addHandler(handler)
    logging.disable(logging.NOTSET)
    try:
        rec = reconciler(make_plant(), FakeOctopus([]))
        rec._known = None
        rec._note_changes([spent, live], now)  # first poll: just a baseline
        seen.clear()
        rec._note_changes([], now)             # both gone from the schedule
    finally:
        logging.disable(logging.CRITICAL)
        reconcile.log.removeHandler(handler)

    warnings = [m for lvl, m in seen if lvl >= logging.WARNING]
    infos = [m for lvl, m in seen if lvl < logging.WARNING]
    check("exactly one warning, for the slot that was still live",
          len(warnings), 1)
    check("and it is the withdrawal",
          warnings[0].startswith("SCHEDULE - WITHDRAWN") if warnings else None,
          True)
    check("a slot past its end is not warned about",
          any("WITHDRAWN" in m for m in infos), False)
    check("it is recorded as ended instead",
          sum("SCHEDULE   ended" in m for m in infos), 1)
    check("no bogus '+N min into it' for a slot that already finished",
          any("into it" in m for m in infos), False)

    print("\nThe agent publishes its tick so nothing else needs Modbus")
    import json as _json, tempfile as _tf, pathlib as _pl
    _dir = _pl.Path(_tf.mkdtemp())
    _state = _dir / "agent-state.json"
    plant = make_plant(soc_pct=42.0)
    rec = reconcile.Reconciler(client_for(plant), FakeOctopus([]), 5.0, 95.0)
    real = reconcile.state_path
    reconcile.state_path = lambda name: _state
    try:
        action = rec.tick()
        published = _json.loads(_state.read_text())
    finally:
        reconcile.state_path = real
    check("a tick writes the state file", _state.exists(), True)
    check("with the SOC it just read", published.get("soc"), 42.0)
    check("and the action it took", published.get("action"), action)
    check("and what it is holding, from the agent not inferred",
          (published.get("cloud_held"), published.get("lease_held")),
          (False, False))
    check("no .tmp left behind -- the write is atomic",
          list(_dir.glob("*.tmp")), [])

    # A monitoring aid must never be able to break what it monitors.
    reconcile.state_path = real
    bad = reconcile.Reconciler(client_for(make_plant()), FakeOctopus([]), 5.0, 95.0)
    real2 = reconcile.state_path
    reconcile.state_path = lambda name: _pl.Path("/nonexistent/dir/x.json")
    try:
        check("an unwritable state file does not break the tick",
              bad.tick(), "idle")
    finally:
        reconcile.state_path = real2

    print("\nHeat boost hook: a confirmed bonus slot, whatever the battery is doing")

    class FakeHeat:
        def __init__(self, boom=False):
            self.calls, self.boom, self.released = [], boom, 0
        def tick(self, slot, when):
            self.calls.append(slot)
            if self.boom:
                raise RuntimeError("onecta fell over")
            return "daikin: BOOSTED to 23 C"
        def release(self):
            self.released += 1

    bonus = slot_at(now, -5, 55, "dispatch")

    plant_h = make_plant(soc_pct=40.0)
    heat = FakeHeat()
    rec_h = reconcile.Reconciler(client_for(plant_h), FakeOctopus([bonus]), 5.0,
                                 95.0, bonus_only=True, zappi=FakeZappi(charging=True))
    rec_h.confirm_dispatch = True
    rec_h.heat = heat
    check("battery charging on a confirmed slot", rec_h.tick(now), "STARTED charging")
    check("heat is handed that slot", heat.calls[-1] is bonus, True)

    plant_h = make_plant(soc_pct=96.0)       # battery FULL
    heat = FakeHeat()
    rec_h = reconcile.Reconciler(client_for(plant_h), FakeOctopus([bonus]), 5.0,
                                 95.0, bonus_only=True, zappi=FakeZappi(charging=True))
    rec_h.confirm_dispatch = True
    rec_h.heat = heat
    check("full battery: nothing to charge", rec_h.tick(now), "idle")
    check("but the car is drawing, so the slot is real: heat gets it",
          heat.calls[-1] is bonus, True)

    plant_h = make_plant(soc_pct=96.0)
    heat = FakeHeat()
    rec_h = reconcile.Reconciler(client_for(plant_h), FakeOctopus([bonus]), 5.0,
                                 95.0, bonus_only=True,
                                 zappi=FakeZappi(charging=False, power=0.0))
    rec_h.confirm_dispatch = True
    rec_h.heat = heat
    rec_h.tick(now)
    check("full battery and the car NOT drawing: unconfirmed, no heat",
          heat.calls[-1], None)

    plant_h = make_plant(soc_pct=40.0)
    heat = FakeHeat()
    rec_h = reconcile.Reconciler(client_for(plant_h),
                                 FakeOctopus([slot_at(now, -5, 55, "off-peak")]),
                                 5.0, 95.0)
    rec_h.heat = heat
    rec_h.tick(now)
    check("a guaranteed-window slot is the Daikin's own schedule: no heat",
          heat.calls[-1], None)

    plant_h = make_plant(soc_pct=40.0)
    heat = FakeHeat(boom=True)
    rec_h = reconcile.Reconciler(client_for(plant_h), FakeOctopus([bonus]), 5.0,
                                 95.0, bonus_only=True, zappi=FakeZappi(charging=True))
    rec_h.confirm_dispatch = True
    rec_h.heat = heat
    check("a heat failure cannot stop the battery", rec_h.tick(now), "STARTED charging")
    rec_h.safe_release()
    check("shutdown also puts the Daikin back", heat.released >= 1, True)

    print("\nThe car's 6-hour allowance: past it, a bonus slot bills at peak")
    utc = timezone.utc

    def minutes_rows(start, count, joules=420_000, key="h1b"):
        """Per-minute cgi-jday rows from `start` (UTC), zero fields omitted."""
        rows = []
        for i in range(count):
            t = start + timedelta(minutes=i)
            row = {"yr": t.year, "mon": t.month, "dom": t.day, key: joules}
            if t.hour:
                row["hr"] = t.hour
            if t.minute:
                row["min"] = t.minute
            rows.append(row)
        return rows

    eve = datetime(2026, 1, 15, 21, 0, tzinfo=utc)       # GMT: local = UTC
    check("allowance day starts at noon",
          reconcile.cap_day_start(eve), datetime(2026, 1, 15, 12, 0, tzinfo=utc))
    check("before noon it is yesterday's noon",
          reconcile.cap_day_start(datetime(2026, 1, 16, 7, 0, tzinfo=utc)),
          datetime(2026, 1, 15, 12, 0, tzinfo=utc))
    check("noon in summer is 11:00 UTC",
          reconcile.cap_day_start(datetime(2026, 7, 1, 20, 0, tzinfo=utc)),
          datetime(2026, 7, 1, 11, 0, tzinfo=utc))
    rows = (minutes_rows(datetime(2026, 1, 15, 11, 30, tzinfo=utc), 90)  # 30 before noon
            + minutes_rows(datetime(2026, 1, 15, 14, 0, tzinfo=utc), 10, joules=30_000)
            + minutes_rows(datetime(2026, 1, 15, 15, 0, tzinfo=utc), 10, key="h1d")
            + [{"yr": 2026, "mon": 1, "dom": 15}])            # midnight, no hr/min
    check("counts boost minutes since noon only; trickle, diverted and "
          "midnight-zero rows ignored",
          reconcile.car_charge_minutes(rows, reconcile.cap_day_start(eve), eve), 60)
    check("a junk row is skipped, not fatal",
          reconcile.car_charge_minutes([{"h1b": 9e9}], eve - timedelta(hours=9), eve), 0)

    class HistoryZappi(FakeZappi):
        serial = "123"

        def __init__(self, rows, broken=False):
            super().__init__(charging=True)
            self.rows, self.broken, self.gets = rows, broken, []

        def _get(self, path):
            self.gets.append(path)
            if self.broken:
                raise reconcile.ZappiError("down")
            return {"U123": [r for r in self.rows
                             if path.endswith(f"-{r['yr']}-{r['mon']}-{r['dom']}")]}

    cap = reconcile.CAR_CAP_MINUTES
    reconcile.CAR_CAP_MINUTES = 360
    try:
        bonus = slot_at(eve, -10, 50, "dispatch")

        def run(used_min, broken=False, at=eve, extra=0):
            """`used_min` of charging ending at 21:00, then `extra` more."""
            plant = make_plant(soc_pct=40.0)
            zap = HistoryZappi(minutes_rows(eve - timedelta(minutes=used_min),
                                            used_min + extra), broken)
            rec = reconcile.Reconciler(client_for(plant), FakeOctopus([bonus]), 5.0,
                                       95.0, bonus_only=True, zappi=zap)
            rec.confirm_dispatch = True
            return rec, zap, rec.tick(at)

        rec, zap, act = run(120)
        check("2 h used: the slot is cheap, charge", act, "STARTED charging")
        check("history read for today only", zap.gets, ["/cgi-jday-Z123-2026-1-15"])
        _, _, act = run(330)
        check("5.5 h used + this half hour + margin > 6 h: do not charge",
              act, "idle")
        _, _, act = run(319)
        check("319 min + 30 + 10 = 359: still inside, charge", act, "STARTED charging")
        _, _, act = run(330, broken=True)
        check("history unreadable: fail OPEN, behave as before", act,
              "STARTED charging")

        rec, zap, act = run(300, extra=40)     # and the car keeps going
        check("300 min used at 21:00: charge", act, "STARTED charging")
        later = eve + timedelta(minutes=2)
        rec.tick(later)
        check("cached: no new history read within 5 minutes", len(zap.gets), 1)
        # At 21:29:45 the decision is for 21:30-22:00: 329 used + 30 + 10 > 360.
        act = rec.tick(eve + timedelta(minutes=29, seconds=45))
        check("the next half hour would cross the cap: released before it",
              act, "RELEASED")

        rec, zap, act = run(330)
        check("refused at 21:00", act, "idle")
        zap.broken = True
        act = rec.tick(eve + timedelta(minutes=6))
        check("a failed refresh keeps the last good count: still refused",
              act, "idle")
        check("and it did try again", len(zap.gets) >= 2, True)

        reconcile.CAR_CAP_MINUTES = 0
        _, _, act = run(600)
        check("IOG_CAR_CAP_HOURS=0 turns the guard off", act, "STARTED charging")
    finally:
        reconcile.CAR_CAP_MINUTES = cap

    print("\n" + "=" * 72)
    if failures:
        print(f"{len(failures)} FAILED:")
        for f in failures:
            print(f"  - {f}")
        return 1
    print("All checks passed. Schedule arithmetic and fail-safe paths hold.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
