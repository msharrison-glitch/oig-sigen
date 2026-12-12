#!/usr/bin/env python3
"""battery_alert.py: when it alerts, when it must stay quiet. Offline.

Plain script, not unittest -- run it literally: python3 test_battery_alert.py
"""
import os
import sys
import tempfile
from datetime import datetime
from pathlib import Path

import battery_alert as ba

failures = 0


def check(name, cond):
    global failures
    print(("  ok   " if cond else "  FAIL ") + name)
    if not cond:
        failures += 1


T = datetime(2026, 11, 23, 17, 30)
LOW, EMPTY = 10.0, 1.0


def d(soc, now=T, when=None, state=None, dispatch=False):
    return ba.decide(soc, when or now, now, state or {}, LOW, EMPTY, dispatch)


print("decide")
check("low at 9% in the evening", d(9.0)[0] == "low")
check("exactly at the threshold counts", d(10.0)[0] == "low")
check("quiet above threshold", d(10.1)[0] is None)
check("empty at 0% sends empty, not low", d(0.0)[0] == "empty")
check("empty after low was sent", d(0.0, state={"low": "x"})[0] == "empty")
check("low not repeated", d(8.0, state={"low": "x"})[0] is None)
check("empty not repeated", d(0.0, state={"low": "x", "empty": "x"})[0] is None)
check("no low after empty", d(5.0, state={"empty": "x"})[0] is None)
check("quiet when a dispatch is live or due", d(0.0, dispatch=True)[0] is None)
check("quiet in the cheap window 23:30-05:30",
      d(0.0, now=datetime(2026, 11, 23, 23, 45))[0] is None
      and d(0.0, now=datetime(2026, 11, 24, 5, 0))[0] is None)
check("05:30 is peak", d(0.0, now=datetime(2026, 11, 24, 5, 30))[0] == "empty")
check("23:29 is peak", d(0.0, now=datetime(2026, 11, 23, 23, 29))[0] == "empty")
check("stale tick is not judged",
      d(0.0, when=datetime(2026, 11, 23, 17, 0))[0] is None)
_, st, _ = d(25.0, state={"low": "x", "empty": "x"})
check("re-arms once SOC recovers past 20%", st == {})
_, st, _ = d(15.0, state={"low": "x"})
check("does not re-arm at 15%", st == {"low": "x"})

print("log parsing")
LOG = """\
2026-11-23 17:20:58 DEBUG   SOC 99.9% in a debug line
2026-11-23 17:21:10 INFO    SOC 2.9%  grid -0.02 kW  ESS -1.0 kW  work=1(Sigen AI) -> idle
2026-11-23 17:25:08 INFO    daikin: nothing
2026-11-23 17:30:16 INFO    SOC 0.0%  grid +0.08 kW  ESS +0.0 kW  work=1(Sigen AI) -> idle
""".splitlines()
seen = ba.last_soc(LOG)
check("last INFO SOC line wins", seen == (datetime(2026, 11, 23, 17, 30, 16), 0.0))
check("no SOC line -> None", ba.last_soc(["2026-11-23 17:00:00 INFO    hello"]) is None)

SCHED = [
    "2026-11-27 19:50:55 INFO    SCHEDULE   + added   19:49 -> 23:30 [dispatch]",
]
check("live dispatch found",
      ba.dispatch_soon(SCHED, datetime(2026, 11, 27, 19, 55)))
check("dispatch due within 30 min counts",
      ba.dispatch_soon(["2026-11-23 18:35:25 INFO    SCHEDULE   + added   "
                        "20:30 -> 23:30 [dispatch]"], datetime(2026, 11, 23, 20, 5)))
check("dispatch 2 h away does not",
      not ba.dispatch_soon(["2026-11-23 18:35:25 INFO    SCHEDULE   + added   "
                            "20:30 -> 23:30 [dispatch]"], datetime(2026, 11, 23, 18, 36)))
check("withdrawn dispatch does not",
      not ba.dispatch_soon(SCHED + ["2026-11-27 20:10:00 INFO    SCHEDULE   - WITHDRAWN "
                                    "19:49 -> 23:30 [dispatch]"],
                           datetime(2026, 11, 27, 20, 15)))

print("main, end to end")
tmp = Path(tempfile.mkdtemp())
ba.STATE_FILE = tmp / ".battery-alert.json"
log = tmp / "observe.log"
sent = []
real_send, real_env, real_now = ba.send, ba.load_env, ba.datetime


class Clock(datetime):
    fixed = datetime(2026, 11, 23, 17, 31)

    @classmethod
    def now(cls, tz=None):
        return cls.fixed


ba.datetime = Clock
ba.load_env = lambda: {"NTFY_TOPIC": "t"}
ba.send = lambda server, topic, title, body, prio, timeout=15.0: sent.append((topic, title, prio))
ba.save_state.__defaults__ = (ba.STATE_FILE,)
ba.load_state.__defaults__ = (ba.STATE_FILE,)

log.write_text("\n".join(LOG) + "\n")
rc = ba.main(["--log", str(log), "--dry-run"])
check("dry run sends and writes nothing", rc == 0 and sent == [] and not ba.STATE_FILE.exists())

rc = ba.main(["--log", str(log)])
check("empty alert sent once", rc == 0 and len(sent) == 1 and sent[0][1].startswith("Battery empty")
      and sent[0][2] == "high")
check("state records empty and low", set(ba.load_state()) == {"low", "empty"})
ba.main(["--log", str(log)])
check("second run is quiet", len(sent) == 1)


def boom(*a, **k):
    raise OSError("network down")


ba.STATE_FILE.unlink()
ba.send = boom
rc = ba.main(["--log", str(log)])
check("failed send is not recorded, so it retries", rc == 1 and not ba.STATE_FILE.exists())

ba.load_env = lambda: {}
check("no topic -> silent no-op", ba.main(["--log", str(log)]) == 0)

src = Path(ba.__file__).read_text()
check("never touches the plant",
      "SigenClient" not in src and "import sigen" not in src
      and "sigencloud" not in src)

ba.send, ba.load_env, ba.datetime = real_send, real_env, real_now
print()
if failures:
    print(f"{failures} FAILED")
    sys.exit(1)
print("All checks passed. Battery alerts fire when they should and only then.")
