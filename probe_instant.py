#!/usr/bin/env python3
"""Probe the Sigen cloud's "Instant Manual Control" -- see
docs/test-plan-instant-manual-control.md, which is the thing to read first.

    python3 probe_instant.py status             cloud only, READ-ONLY
    python3 probe_instant.py watch [--seconds]  registers + cloud, READ-ONLY
    python3 probe_instant.py cancel             WRITES: sends enable=false
    python3 probe_instant.py run --kw 2 ...     WRITES: grid-charges the Sigen

`status` works from anywhere. `watch` and `run` read the plant over Modbus, so
run them on the NAS (the Mac cannot reach the Sigen):

    ssh nas 'cd ~/oig-sigen && /usr/local/bin/python3.9 probe_instant.py status'

`run` is the short test (steps 3-6): enable, watch, cancel. `run --no-cancel`
is the expiry test (step 7): it never cancels unless an abort rule fires, and
watches until the duration has run out plus five minutes.

Safety, all enforced in code rather than by remembering:
  * `run` is capped at 3 kW and 60 minutes, and refuses to start unless the
    plant reads Sigen AI (30003 = 1), SOC is 5-90 %, and nothing of ours is
    holding it (.cloud-mode.json / .lease.json absent).
  * It asks you to type "charge" first unless --yes.
  * The cancel is in a `finally`, so Ctrl-C, an exception, or an abort rule all
    send it. Abort rules: 30003 leaves its starting value; ESS goes negative;
    ESS is more than 1.5 kW above the limit; the grid starts EXPORTING; three
    failed register reads in a row.
  * An error from the `enable` call is NOT taken as "nothing happened": it may
    have been applied, so the cancel is sent anyway.

Mode "0" (Charging) is the only mode this will ever send. The others are
unverified and one may discharge or export.

Nothing here is used by the agent. It is a probe, not part of the system.
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from datetime import datetime
from pathlib import Path

import config
import sigen
import sigencloud

HERE = Path(__file__).resolve().parent

PATH = "device/energy-profile/instant/manunal"
MODE_CHARGING = "0"

MAX_KW = 3.0
MAX_MINUTES = 60
SOC_MIN, SOC_MAX = 5.0, 90.0
WORK_SIGEN_AI = 1

ESS_OVER_LIMIT_KW = 1.5      # ESS this far above the request: limit not honoured
ESS_NEGATIVE_KW = -0.3       # ESS below this after enable: it is discharging
GRID_EXPORT_KW = -0.5        # grid below this (and baseline above it): exporting
MAX_READ_FAILURES = 3
CLOUD_EVERY_S = 20           # cloud calls are rate-limited; registers are not
EXPIRY_TAIL_S = 300          # watch this long after the duration should end
RECOVERY_S = 60              # watch this long after a cancel


# -- the cloud calls ---------------------------------------------------------

class Instant:
    """The three calls. Uses SigenCloud._call so login, token expiry retry and
    the required headers are not reimplemented; sigencloud.py is untouched."""

    def __init__(self, cloud: sigencloud.SigenCloud) -> None:
        self.cloud = cloud

    def state(self) -> dict:
        self.cloud.ensure()
        return self.cloud._call("GET", f"{PATH}/{self.cloud.station_id}")

    def enable(self, kw: float, minutes: int) -> dict:
        self.cloud.ensure()
        return self.cloud._call("PUT", PATH, body={
            "enable": True,
            "stationId": self.cloud.station_id,
            "mode": MODE_CHARGING,
            "duration": str(int(minutes)),
            "powerLimitation": f"{kw:g}",
        })

    def disable(self) -> dict:
        self.cloud.ensure()
        return self.cloud._call("PUT", PATH, body={
            "enable": False,
            "stationId": self.cloud.station_id,
            "mode": "",
            "duration": "",
            "powerLimitation": "",
        })

    def cloud_mode(self):
        return self.cloud.current_mode().get("currentMode")


# -- the plant ---------------------------------------------------------------

def read_sample(m) -> dict:
    """One reading. Four input registers, so ~4 s at the 1 s Modbus spacing."""
    return {
        "work": m.read_u16(30003, holding=False),
        "ess": m.read_s32(30037, holding=False) / 1000.0,
        "grid": m.read_s32(30005, holding=False) / 1000.0,
        "soc": m.read_u16(30014, holding=False) / 10.0,
    }


def check_abort(s: dict, start_work: int, baseline_grid: float,
                kw: float) -> str | None:
    """The reason to cancel NOW, or None. Pure, so it can be tested."""
    if s["work"] != start_work:
        return (f"30003 changed {start_work} -> {s['work']}: the override is "
                f"not sitting on top of the profile")
    if s["ess"] < ESS_NEGATIVE_KW:
        return f"ESS {s['ess']:+.2f} kW is negative: discharging or exporting"
    if s["ess"] > kw + ESS_OVER_LIMIT_KW:
        return (f"ESS {s['ess']:+.2f} kW against a {kw:g} kW request: the "
                f"limit is not honoured")
    if s["grid"] < GRID_EXPORT_KW and baseline_grid >= GRID_EXPORT_KW:
        return f"grid {s['grid']:+.2f} kW: exporting when it should import"
    return None


def preflight(m, inst: Instant, kw: float, minutes: int) -> tuple[dict, str | None]:
    """Everything that must hold before a write. Returns (sample, problem)."""
    if not 0 < kw <= MAX_KW:
        return {}, f"--kw must be above 0 and at most {MAX_KW:g}"
    if not 1 <= minutes <= MAX_MINUTES:
        return {}, f"--minutes must be 1-{MAX_MINUTES}"
    for name in (".cloud-mode.json", ".lease.json"):
        if (HERE / name).exists():
            return {}, f"{name} exists: the agent is holding the plant"
    s = read_sample(m)
    if s["work"] != WORK_SIGEN_AI:
        return s, f"30003 is {s['work']}, not {WORK_SIGEN_AI} (Sigen AI)"
    if not SOC_MIN <= s["soc"] <= SOC_MAX:
        return s, f"SOC {s['soc']:.1f}% outside {SOC_MIN:g}-{SOC_MAX:g}%"
    return s, None


# -- the run -----------------------------------------------------------------

def watch_until(m, stop_at: float, *, interval: float, clock, sleep, rows: list,
                tag: str, out, check=None) -> str | None:
    """Sample until `stop_at`. Returns an abort reason, or None."""
    failures = 0
    while clock() < stop_at:
        try:
            s = read_sample(m)
            failures = 0
        except Exception as exc:                       # noqa: BLE001
            failures += 1
            out(f"  read failed ({failures}/{MAX_READ_FAILURES}): {exc!r}")
            if failures >= MAX_READ_FAILURES:
                return f"{MAX_READ_FAILURES} register reads failed in a row"
            sleep(interval)
            continue
        s["t"] = clock()
        s["tag"] = tag
        rows.append(s)
        out(f"  {tag:<9} work={s['work']} ess={s['ess']:+6.2f} "
            f"grid={s['grid']:+6.2f} soc={s['soc']:5.1f}")
        if check:
            reason = check(s)
            if reason:
                return reason
        sleep(interval)
    return None


def run_test(m, inst: Instant, *, kw: float, minutes: int, hold: float,
             cancel_at_end: bool, interval: float = 2.0,
             clock=time.time, sleep=time.sleep, out=print) -> int:
    rows: list[dict] = []
    start_sample = read_sample(m)
    start_work = start_sample["work"]

    out("baseline (30 s)")
    watch_until(m, clock() + 30, interval=interval, clock=clock, sleep=sleep,
                rows=rows, tag="baseline", out=out)
    base = [r for r in rows if r["tag"] == "baseline"] or [start_sample]
    base_ess = sum(r["ess"] for r in base) / len(base)
    base_grid = sum(r["grid"] for r in base) / len(base)
    out(f"baseline ess {base_ess:+.2f} kW  grid {base_grid:+.2f} kW")

    enabled = False
    aborted: str | None = None
    t_enable = None
    t_end = None
    try:
        out(f"ENABLE  charging {kw:g} kW, duration {minutes} min")
        enabled = True            # an error below may still have applied it
        t_enable = clock()
        out(f"  enable  -> {json.dumps(inst.enable(kw, minutes))[:300]}")
        out(f"  state   -> {json.dumps(inst.state())[:300]}")
        out(f"  cloud mode: {inst.cloud_mode()}")

        stop = t_enable + (hold if cancel_at_end else minutes * 60 + EXPIRY_TAIL_S)
        aborted = watch_until(
            m, stop, interval=interval, clock=clock, sleep=sleep, rows=rows,
            tag="active", out=out,
            check=lambda s: check_abort(s, start_work, base_grid, kw))
        t_end = clock()
        if not aborted:
            out(f"  cloud mode now: {inst.cloud_mode()}")
    finally:
        if enabled and (aborted or cancel_at_end or sys.exc_info()[0]):
            t_end = clock()
            out(f"CANCEL{'  (ABORT: ' + aborted + ')' if aborted else ''}")
            try:
                out(f"  disable -> {json.dumps(inst.disable())[:300]}")
            except Exception as exc:                   # noqa: BLE001
                out(f"  !! DISABLE FAILED: {exc!r}")
                out("  !! Switch the mode in the mySigen app and run "
                    "sigencloud.py --deadman. Worst case is a charge at the "
                    "requested rate until the duration runs out.")
        if enabled:
            out(f"recovery ({RECOVERY_S} s)")
            try:
                watch_until(m, clock() + RECOVERY_S, interval=interval,
                            clock=clock, sleep=sleep, rows=rows,
                            tag="recovery", out=out)
            except Exception as exc:                   # noqa: BLE001
                out(f"  recovery watch failed: {exc!r}")

    return summarise(rows, kw=kw, start_work=start_work, base_ess=base_ess,
                     base_grid=base_grid, t_enable=t_enable, t_end=t_end,
                     aborted=aborted, expiry_test=not cancel_at_end, out=out)


def summarise(rows, *, kw, start_work, base_ess, base_grid, t_enable, t_end,
              aborted, expiry_test, out) -> int:
    active = [r for r in rows if r["tag"] == "active"]
    after = [r for r in rows if r["tag"] == "recovery"]
    out("\n== result ==")
    if aborted:
        out(f"ABORTED: {aborted}")
    if not active or t_enable is None:
        out("no samples while active; nothing to conclude")
        return 1

    steady = [r for r in active if r["t"] - t_enable > 45] or active
    mean_ess = sum(r["ess"] for r in steady) / len(steady)
    mean_grid = sum(r["grid"] for r in steady) / len(steady)
    ramp = next((r["t"] - t_enable for r in active
                 if r["ess"] - base_ess >= 0.8 * kw), None)

    def verdict(ok): return "PASS" if ok else "FAIL"

    checks = [
        ("Sigen AI stays selected (30003)",
         all(r["work"] == start_work for r in active + after)),
        ("charges at about the limit",
         abs(mean_ess - kw) <= 0.5),
        ("source is the GRID (grid rose with it)",
         mean_grid - base_grid >= 0.7 * kw),
        ("limit honoured (never far above)",
         max(r["ess"] for r in active) <= kw + 0.5),
    ]
    for name, ok in checks:
        out(f"  {verdict(ok)}  {name}")
    out(f"  ramp to 80% of limit: "
        f"{'%.0f s' % ramp if ramp is not None else 'never reached'}")
    out(f"  steady ess {mean_ess:+.2f} kW (baseline {base_ess:+.2f}), "
        f"grid {mean_grid:+.2f} kW (baseline {base_grid:+.2f})")

    fall = next((r["t"] - t_end for r in after
                 if r["ess"] <= base_ess + 0.5), None) if t_end else None
    label = "fell back by itself after expiry" if expiry_test else \
        "fell back after the cancel"
    out(f"  {label}: "
        f"{'%.0f s' % fall if fall is not None else 'NOT SEEN in the watch'}")
    if expiry_test:
        out("  (expiry run: judge the line above against the duration; if ESS "
            "was still charging at the end, it did not expire.)")
    return 0 if all(ok for _, ok in checks) and not aborted else 1


# -- command line ------------------------------------------------------------

def make_logger():
    path = HERE / f"probe_instant-{datetime.now():%Y%m%d-%H%M%S}.log"
    handle = open(path, "a", buffering=1)

    def out(line: str) -> None:
        stamped = f"{datetime.now():%H:%M:%S} {line}"
        print(stamped, flush=True)
        handle.write(stamped + "\n")
    out(f"logging to {path}")
    return out


def connect_plant() -> sigen.SigenClient:
    m = sigen.SigenClient(config.resolve_host(None))
    m.connect()
    return m


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawTextHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("status", help="READ-ONLY. GET the state and the cloud mode.")
    w = sub.add_parser("watch", help="READ-ONLY. Sample registers and cloud.")
    w.add_argument("--seconds", type=int, default=60)
    sub.add_parser("cancel", help="WRITES. Send enable=false.")
    r = sub.add_parser("run", help="WRITES. Grid-charge the Sigen.")
    r.add_argument("--kw", type=float, default=2.0)
    r.add_argument("--minutes", type=int, default=30,
                   help="the duration sent to the API")
    r.add_argument("--hold", type=int, default=180,
                   help="seconds to watch before cancelling (ignored with "
                        "--no-cancel)")
    r.add_argument("--no-cancel", action="store_true",
                   help="expiry test: do not cancel; watch it end by itself")
    r.add_argument("--yes", action="store_true", help="skip the confirmation")
    args = ap.parse_args()

    try:
        inst = Instant(sigencloud.client_from_env())

        if args.cmd == "status":
            print("state:", json.dumps(inst.state(), indent=2))
            print("cloud currentMode:", inst.cloud_mode())
            try:
                m = connect_plant()
                try:
                    print("registers:", read_sample(m))
                finally:
                    m.close()
            except Exception as exc:                   # noqa: BLE001
                print(f"registers: unavailable here ({exc!r}); run on the NAS")
            return 0

        if args.cmd == "cancel":
            print("disable ->", json.dumps(inst.disable()))
            print("state   ->", json.dumps(inst.state()))
            return 0

        out = make_logger()
        m = connect_plant()
        try:
            if args.cmd == "watch":
                rows: list[dict] = []
                watch_until(m, time.time() + args.seconds, interval=2.0,
                            clock=time.time, sleep=time.sleep, rows=rows,
                            tag="watch", out=out)
                out(f"cloud mode {inst.cloud_mode()}  state "
                    f"{json.dumps(inst.state())[:300]}")
                return 0

            # run
            sample, problem = preflight(m, inst, args.kw, args.minutes)
            if problem:
                out(f"REFUSING TO START: {problem}")
                return 2
            out(f"state before: {json.dumps(inst.state())[:300]}")
            out(f"plant: {sample}")
            plan = (f"Charge the Sigen from the grid at {args.kw:g} kW, "
                    f"duration {args.minutes} min, "
                    + ("NO cancel (expiry test)" if args.no_cancel
                       else f"cancel after {args.hold} s"))
            out(plan)
            if not args.yes:
                print("Is the agent idle and no dispatch live or imminent? "
                      "Type 'charge' to go: ", end="", flush=True)
                if sys.stdin.readline().strip() != "charge":
                    out("not confirmed; nothing sent")
                    return 2
            return run_test(m, inst, kw=args.kw, minutes=args.minutes,
                            hold=args.hold, cancel_at_end=not args.no_cancel,
                            out=out)
        finally:
            m.close()
    except (sigencloud.SigenCloudError, config.ConfigError,
            sigen.ModbusError, OSError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
