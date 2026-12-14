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

print("charge events")
NIGHT = """\
2026-12-12 19:29:52 INFO    SOC 30.3%  grid -0.01 kW  ESS -2.06 kW  work=1(Sigen AI) -> idle (dispatch unconfirmed)
2026-12-12 19:31:14 INFO    Zappi: Boosting, charging, 7.17 kW
2026-12-12 19:31:14 INFO    DISPATCH ACTIVE: the car is drawing, so this slot is really off-peak -- proceeding
2026-12-12 19:31:18 INFO    cloud: selected charging profile 9664 (was mode 1)
2026-12-12 19:31:18 INFO    cheap now [dispatch]: octopus until 20:29:30 local
2026-12-12 19:31:18 INFO    SOC 30.1%  grid +7.1 kW  ESS +0.0 kW  work=1(Sigen AI) -> STARTED charging
2026-12-12 19:59:12 INFO    SOC 51.8%  grid +13.33 kW  ESS +10.24 kW  work=9(Custom profile) -> holding
2026-12-12 19:59:42 INFO    cloud: restored mode 1
2026-12-12 19:59:42 INFO    SOC 52.2%  grid +13.05 kW  ESS +10.25 kW  work=9(Custom profile) -> RELEASED
""".splitlines()
evs = ba.charge_events(NIGHT)
check("start and stop found", [e["kind"] for e in evs] == ["start", "stop"])
check("start carries SOC, car power, slot end",
      evs[0]["soc"] == 30.1 and evs[0]["car_kw"] == 7.17 and evs[0]["until"] == "20:29")
check("stop carries SOC after and before", evs[1]["soc"] == 52.2
      and evs[1]["start_soc"] == 30.1 and evs[1]["start_ts"] == "2026-12-12 19:31:18")
title, body, prio, tags = ba.charge_message(evs[0])
check("start message", "19:31" in body and "30%" in body and "7.2 kW" in body
      and "20:29" in body and prio == "low")
title, body, prio, tags = ba.charge_message(evs[1])
check("stop message", "28 min" in body and "30% -> 52%" in body and "5.2 kWh" in body)
FAIL = ["2026-12-12 20:00:00 ERROR   cloud restore FAILED (timeout) -- the plant may still be charging."]
fe = ba.charge_events(NIGHT[:6] + FAIL)
check("restore failure is urgent", fe[-1]["kind"] == "failed"
      and ba.charge_message(fe[-1])[2] == "urgent")
STALE = ["2026-12-13 22:43:10 INFO    SOC 89.4%  grid -9.3 kW  ESS -11.8 kW  work=1(Sigen AI) -> idle",
         "2026-12-13 22:48:38 INFO    cloud: selected charging profile 9664 (was mode 1)",
         "2026-12-13 22:48:38 INFO    SOC 84.5%  grid -9.27 kW  ESS -11.83 kW  work=1(Sigen AI) -> STARTED charging"]
check("start SOC is the reading taken as charging starts, not the stale one before",
      ba.charge_events(STALE)[0]["soc"] == 84.5)
TAKEN = ["2026-12-12 19:45:00 ERROR   PLANT TAKEN BACK: 30003 reads 1(Sigen AI) and the cloud agrees"]
check("plant taken back ends a charge",
      ba.charge_events(NIGHT[:6] + TAKEN)[-1]["kind"] == "taken")

now = datetime(2026, 12, 12, 20, 3)
todo, cur = ba.decide_charge(evs, None, now, "2026-12-12 19:59:42")
check("first run sends nothing, cursor at end of log",
      todo == [] and cur == "2026-12-12 19:59:42")
todo, cur = ba.decide_charge(evs, "2026-12-12 19:30:00", now, "x")
check("both new events sent once, cursor advanced",
      len(todo) == 2 and cur == "2026-12-12 19:59:42")
todo, _ = ba.decide_charge(evs, cur, now, "x")
check("nothing repeated", todo == [])
todo, cur = ba.decide_charge(evs, "2026-12-12 19:00:00",
                             datetime(2026, 12, 12, 22, 0), "x")
check("events over an hour old are skipped, not replayed",
      todo == [] and cur == "2026-12-12 19:59:42")
_, st, _ = d(25.0, state={"low": "x", "charge_cursor": "c"})
check("battery re-arm keeps the charge cursor", st == {"charge_cursor": "c"})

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
ba.send = lambda server, topic, title, body, prio, timeout=15.0, tags="battery": sent.append((topic, title, prio))
ba.save_state.__defaults__ = (ba.STATE_FILE,)
ba.load_state.__defaults__ = (ba.STATE_FILE,)

log.write_text("\n".join(LOG) + "\n")
rc = ba.main(["--log", str(log), "--dry-run"])
check("dry run sends and writes nothing", rc == 0 and sent == [] and not ba.STATE_FILE.exists())

rc = ba.main(["--log", str(log)])
check("empty alert sent once", rc == 0 and len(sent) == 1 and sent[0][1].startswith("Battery empty")
      and sent[0][2] == "high")
check("state records empty and low", {"low", "empty"} <= set(ba.load_state()))
ba.main(["--log", str(log)])
check("second run is quiet", len(sent) == 1)


def boom(*a, **k):
    raise OSError("network down")


ba.STATE_FILE.unlink()
ba.send = boom
rc = ba.main(["--log", str(log)])
check("failed send is not recorded, so it retries",
      rc == 1 and "empty" not in ba.load_state())

ba.STATE_FILE.unlink()
ba.send = lambda server, topic, title, body, prio, timeout=15.0, tags="battery": sent.append((topic, title, prio))
Clock.fixed = datetime(2026, 12, 12, 20, 3)
log.write_text("\n".join(NIGHT) + "\n")
sent.clear()
ba.main(["--log", str(log)])
check("enabling it does not replay the log", sent == [])
log.write_text("\n".join(NIGHT[:6]) + "\n")
ba.STATE_FILE.unlink()
ba.main(["--log", str(log)])                     # cursor at 19:31:18
log.write_text("\n".join(NIGHT) + "\n")
ba.main(["--log", str(log)])
check("stop sent end to end", [t for _, t, _ in sent] == ["Bonus charge ended"])
ba.main(["--log", str(log)])
check("and only once", len(sent) == 1)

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
