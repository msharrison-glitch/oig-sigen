#!/usr/bin/env python3
"""
Offline test of probe_instant.py. It commands the Sigen, so the parts that
matter are the ones that stop it: every abort rule must send the cancel, the
cancel must be sent even when the enable call raises, and the safety caps must
refuse before anything is written. No hardware, no network, no sleeping.

    python3 test_probe_instant.py
"""

from __future__ import annotations

import probe_instant as P

failures: list[str] = []


def check(label: str, got, want) -> None:
    ok = got == want
    print(f"  {'PASS' if ok else 'FAIL'}  {label:<58} got {got!r}")
    if not ok:
        failures.append(f"{label}: expected {want!r}, got {got!r}")


class Clock:
    def __init__(self): self.t = 1000.0
    def __call__(self): return self.t
    def sleep(self, s): self.t += s


class FakePlant:
    """Serves a scripted ESS/grid/work series; one value per read_sample."""

    def __init__(self, clock, ess_of_t, grid_of_t=None, work_of_t=None,
                 fail_after=None):
        self.clock, self.ess_of_t = clock, ess_of_t
        self.grid_of_t = grid_of_t or (lambda t: 0.3)
        self.work_of_t = work_of_t or (lambda t: 1)
        self.fail_after = fail_after
        self.reads = {}

    def read_u16(self, addr, holding=True):
        if self.fail_after is not None and self.clock() > self.fail_after:
            raise OSError("plant unreachable")
        if addr == 30003:
            return self.work_of_t(self.clock())
        if addr == 30014:
            return 400                       # 40.0 %
        raise AssertionError(addr)

    def read_s32(self, addr, holding=True):
        if addr == 30037:
            return int(self.ess_of_t(self.clock()) * 1000)
        if addr == 30005:
            return int(self.grid_of_t(self.clock()) * 1000)
        raise AssertionError(addr)


class FakeInstant:
    def __init__(self, clock, enable_raises=False, disable_raises=False):
        self.clock, self.calls = clock, []
        self.enable_raises, self.disable_raises = enable_raises, disable_raises
        self.cloud = self

    def enable(self, kw, minutes):
        self.calls.append(("enable", kw, minutes, self.clock()))
        if self.enable_raises:
            raise P.sigencloud.SigenCloudError("HTTP 500")
        return {"code": 0}

    def disable(self):
        self.calls.append(("disable", self.clock()))
        if self.disable_raises:
            raise P.sigencloud.SigenCloudError("HTTP 500")
        return {"code": 0}

    def state(self): return {"data": {}}
    def cloud_mode(self): return 1


def run(plant, inst, clock, **kw):
    lines = []
    args = dict(kw=2.0, minutes=30, hold=60, cancel_at_end=True, interval=2.0,
                clock=clock, sleep=clock.sleep, out=lines.append)
    args.update(kw)
    code = P.run_test(plant, inst, **args)
    return code, lines


def names(inst): return [c[0] for c in inst.calls]


# A healthy charge: ESS ramps to the limit 20 s after enable, then falls back
# after the disable. Time of enable is 1030 (30 s baseline).
def healthy_ess(t):
    return 2.0 if 1050 <= t < 1100 else -0.2 if t < 1050 else -0.2


print("healthy run, cancelled at the end")
clock = Clock()
inst = FakeInstant(clock)
plant = FakePlant(clock, healthy_ess,
                  grid_of_t=lambda t: 2.5 if 1050 <= t < 1100 else 0.3)
code, lines = run(plant, inst, clock)
check("enable then disable, once each", names(inst), ["enable", "disable"])
check("exit code 0", code, 0)
check("reports it passed", any("PASS  Sigen AI stays" in l for l in lines), True)

print("\nabort: 30003 leaves Sigen AI")
clock = Clock()
inst = FakeInstant(clock)
plant = FakePlant(clock, lambda t: 2.0 if t > 1040 else -0.2,
                  work_of_t=lambda t: 9 if t > 1045 else 1)
code, lines = run(plant, inst, clock, hold=600)
check("cancel sent", names(inst), ["enable", "disable"])
check("cancelled well before the hold ended", inst.calls[1][1] < 1030 + 100, True)
check("exit code non-zero", code != 0, True)

print("\nabort: ESS goes negative")
clock = Clock()
inst = FakeInstant(clock)
plant = FakePlant(clock, lambda t: -3.0 if t > 1040 else -0.2)
code, _ = run(plant, inst, clock, hold=600)
check("cancel sent", names(inst), ["enable", "disable"])

print("\nabort: limit not honoured (8 kW against 2)")
clock = Clock()
inst = FakeInstant(clock)
plant = FakePlant(clock, lambda t: 8.0 if t > 1040 else -0.2)
code, _ = run(plant, inst, clock, hold=600)
check("cancel sent", names(inst), ["enable", "disable"])

print("\nabort: grid starts exporting")
clock = Clock()
inst = FakeInstant(clock)
plant = FakePlant(clock, lambda t: 1.0 if t > 1040 else -0.2,
                  grid_of_t=lambda t: -2.0 if t > 1040 else 0.3)
code, _ = run(plant, inst, clock, hold=600)
check("cancel sent", names(inst), ["enable", "disable"])

print("\nabort: plant stops answering")
clock = Clock()
inst = FakeInstant(clock)
plant = FakePlant(clock, lambda t: 2.0, fail_after=1040)
code, _ = run(plant, inst, clock, hold=600)
check("cancel sent", names(inst), ["enable", "disable"])

print("\nan enable that raises is not taken as 'nothing happened'")
clock = Clock()
inst = FakeInstant(clock, enable_raises=True)
plant = FakePlant(clock, lambda t: -0.2)
try:
    run(plant, inst, clock)
    raised = False
except P.sigencloud.SigenCloudError:
    raised = True
check("the error still propagates", raised, True)
check("disable sent anyway", names(inst), ["enable", "disable"])

print("\na failing disable is reported loudly, not swallowed silently")
clock = Clock()
inst = FakeInstant(clock, disable_raises=True)
plant = FakePlant(clock, healthy_ess)
code, lines = run(plant, inst, clock)
check("says the disable failed", any("DISABLE FAILED" in l for l in lines), True)
check("tells the owner what to do", any("mySigen app" in l for l in lines), True)

print("\nexpiry run (--no-cancel) does not cancel when healthy")
clock = Clock()
inst = FakeInstant(clock)
plant = FakePlant(clock, lambda t: 2.0 if t < 1030 + 120 else -0.2,
                  grid_of_t=lambda t: 2.3 if t < 1030 + 120 else 0.3)
code, lines = run(plant, inst, clock, minutes=2, cancel_at_end=False)
check("enable only", names(inst), ["enable"])

print("\nexpiry run still cancels if an abort rule fires")
clock = Clock()
inst = FakeInstant(clock)
plant = FakePlant(clock, lambda t: 9.0 if t > 1040 else -0.2)
code, _ = run(plant, inst, clock, minutes=2, cancel_at_end=False)
check("enable then disable", names(inst), ["enable", "disable"])

print("\ncheck_abort, rule by rule")
ok = {"work": 1, "ess": 2.0, "grid": 2.3, "soc": 40.0}
check("healthy sample: no abort", P.check_abort(ok, 1, 0.3, 2.0), None)
check("work changed", P.check_abort({**ok, "work": 9}, 1, 0.3, 2.0) is not None, True)
check("ESS -0.3 is the line", P.check_abort({**ok, "ess": -0.31}, 1, 0.3, 2.0) is not None, True)
check("ESS just inside is fine", P.check_abort({**ok, "ess": -0.2}, 1, 0.3, 2.0), None)
check("ESS 3.5 on a 2 request is fine", P.check_abort({**ok, "ess": 3.5}, 1, 0.3, 2.0), None)
check("ESS 3.6 on a 2 request aborts", P.check_abort({**ok, "ess": 3.6}, 1, 0.3, 2.0) is not None, True)
check("export aborts", P.check_abort({**ok, "grid": -0.6}, 1, 0.3, 2.0) is not None, True)
check("baseline already exporting: no abort on grid",
      P.check_abort({**ok, "grid": -0.6}, 1, -1.0, 2.0), None)

print("\npreflight refusals (nothing is written)")
clock = Clock()
inst = FakeInstant(clock)
plant = FakePlant(clock, lambda t: 0.0)
check("kw above the cap", P.preflight(plant, inst, 3.5, 30)[1] is not None, True)
check("kw zero", P.preflight(plant, inst, 0, 30)[1] is not None, True)
check("minutes above the cap", P.preflight(plant, inst, 2, 61)[1] is not None, True)
check("a sane request passes", P.preflight(plant, inst, 2, 30)[1], None)
bad = FakePlant(clock, lambda t: 0.0, work_of_t=lambda t: 9)
check("not on Sigen AI", "not 1" in (P.preflight(bad, inst, 2, 30)[1] or ""), True)
check("no calls were made by preflight", inst.calls, [])

print()
if failures:
    print(f"{len(failures)} FAILED")
    for f in failures:
        print("  -", f)
    raise SystemExit(1)
print("all passed")
