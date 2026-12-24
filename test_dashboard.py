#!/usr/bin/env python3
"""
Offline test of the energy dashboard. No network, no devices, no plant.

Three things are worth pinning, and only one of them is about pixels:

  - it must have NO WRITE PATH. It reads five Shelly devices, any of which is
    one HTTP call away from switching a socket, and the owner's standing
    instruction is that nothing gets switched without consent. Asserted
    against the source so it cannot appear by accident later.

  - it must never open a Modbus connection. Two readers on a link with a
    1s minimum request spacing means the agent that commands the battery
    gets starved by a browser tab someone left open. Also asserted against
    the source, because "we agreed not to" is not a mechanism.

  - every source must degrade rather than raise. A dead Shelly, an expired
    cloud token or a missing log should render as "unavailable", because a
    dashboard that 500s is a blank screen at exactly the moment you wanted
    to look at something.

    python3 test_dashboard.py
"""

from __future__ import annotations

import datetime as dt
import io
import json
import re
from pathlib import Path

import dashboard

failures: list[str] = []


def check(label: str, got, want) -> None:
    ok = got == want
    print(f"  {'PASS' if ok else 'FAIL'}  {label:<58} got {got!r}")
    if not ok:
        failures.append(f"{label}: expected {want!r}, got {got!r}")


SOURCE = io.open(Path(__file__).with_name("dashboard.py"),
                 encoding="utf-8").read()


def main() -> int:
    print("\nIt cannot control anything, and that is structural")
    # The Shelly RPC verbs that switch a load, and the plant's write verb.
    for forbidden in ("Switch.Set", "Switch.Toggle", "/relay/",
                      "write_register", "set_mode", "EM1.SetConfig",
                      "Sys.SetConfig", "Shelly.Reboot"):
        check(f"no {forbidden!r} anywhere in the source",
              forbidden in SOURCE, False)
    # Only GET handlers exist.
    check("serves no POST/PUT/DELETE handler",
          bool(re.search(r"def do_(POST|PUT|DELETE|PATCH)", SOURCE)), False)

    print("\nIt never talks Modbus -- the agent owns that link")
    for forbidden in ("import sigen\n", "SigenClient", "read_registers",
                      "from sigen import"):
        check(f"no {forbidden.strip()!r} in the source",
              forbidden in SOURCE, False)

    print("\nSolar is the sum of both inverters, whichever a plant has")
    flow = {"solar": 0.11 + 0.0, "solar_third": 0.11, "solar_mppt": 0.0,
            "load": 0.39, "battery": -9.1, "grid": 8.82, "soc": 30.1,
            "ev": 0.0, "heat_pump": 0.0, "solar_today": 9.89}
    html = dashboard.render({"at": dt.datetime(2026, 9, 13, 18, 5),
                             "sigen": flow, "shellys": [],
                             "agent": {"log": "x", "error": "FileNotFoundError"}}
                            ).decode()
    check("solar is rendered", "0.11 kW" in html, True)
    check("house load is shown as measured", "0.39 kW" in html, True)
    check("today's solar total appears, undegraded",
          "9.89" in html, True)

    print("\nSigns are interpreted, not just printed")
    check("negative battery reads as discharging",
          "discharging" in html, True)
    check("positive grid reads as exporting", "exporting" in html, True)
    flipped = dict(flow, battery=4.0, grid=-2.0)
    html2 = dashboard.render({"at": dt.datetime(2026, 9, 13, 2, 0),
                              "sigen": flipped, "shellys": [],
                              "agent": {"log": "x", "error": "x"}}).decode()
    check("positive battery reads as charging", "charging" in html2, True)
    check("negative grid reads as importing", "importing" in html2, True)
    check("and the magnitude is shown unsigned", "2.00 kW" in html2, True)

    print("\nZero-power devices are not dressed up as active")
    check("an idle EV is omitted rather than shown as 0",
          "EV" in html and "0.00 kW" in html, False)

    print("\nEvery source can fail without taking the page with it")
    broken = dashboard.render({
        "at": dt.datetime(2026, 9, 13, 18, 5),
        "sigen": {"error": "TimeoutError: cloud"},
        "shellys": [{"host": "192.168.2.43", "error": "URLError",
                     "channels": []}],
        "agent": {"log": "observe.log", "error": "FileNotFoundError"},
    }).decode()
    check("a dead cloud says so", "Sigen cloud unavailable" in broken, True)
    check("a dead Shelly says so", "unreachable" in broken, True)
    check("a missing log says so", "No agent log" in broken, True)
    check("and the page still renders", broken.startswith("<!doctype"), True)

    print("\nA stale agent is called out, because silence looks like calm")
    fresh = {"log": "observe.log", "slots": [],
             "last_seen": dt.datetime.now(), "action": "idle"}
    stale = {"log": "observe.log", "slots": [],
             "last_seen": dt.datetime.now() - dt.timedelta(hours=3),
             "action": "idle"}
    check("a recent tick is not flagged",
          "STALE" in dashboard.agent_block(fresh), False)
    check("a three-hour-old tick is flagged",
          "STALE" in dashboard.agent_block(stale), True)

    print("\nAn open slot is visible, because that is money in motion")
    slot_open = {"log": "x", "slots": [
        {"start": dt.datetime(2026, 9, 13, 21, 0), "end": None,
         "soc_start": 12.0, "soc_end": None}], "holding": True}
    check("an unclosed slot renders as still open",
          "still open" in dashboard.agent_block(slot_open), True)
    banner = dashboard.render({"at": dt.datetime.now(), "sigen": flow,
                               "shellys": [], "agent": slot_open}).decode()
    check("and the page banners the cheap rate",
          "off-peak rate" in banner, True)

    print("\nShelly parsing, both generations, without a device")
    gen2 = {"host": "h", "name": "Freezer", "gen": 2, "model": "SNPL",
            "channels": [{"id": "switch:0", "kind": "switch", "on": True,
                          "watts": 162.2, "kwh": 214.99}]}
    row = dashboard.shelly_rows([gen2])
    check("gen2 switch shows watts", "162 W" in row, True)
    check("and its state", ">on<" in row, True)
    gen1 = {"host": "h", "name": "Kitchen right", "gen": 1, "model": "SHSW-25",
            "channels": [{"id": "relay:0", "kind": "switch", "on": False,
                          "watts": 0.0, "kwh": 0.34},
                         {"id": "relay:1", "kind": "switch", "on": False,
                          "watts": 0.0, "kwh": 0.88}]}
    row1 = dashboard.shelly_rows([gen1])
    # Counted by name rather than by tag: the markup is a design decision
    # and changing it must not look like a behaviour regression.
    check("a two-relay gen1 device renders both channels",
          row1.count("Kitchen right"), 2)
    check("and disambiguates them", "relay:0" in row1 and "relay:1" in row1, True)
    check("no devices at all is not a crash",
          "none configured" in dashboard.shelly_rows([]), True)

    print("\nLabels, because the Shelly app keeps names in the cloud")
    # sys.device.name reads null over the LAN when you name a device in the
    # app rather than its own web UI, so config has to be able to override.
    labels = {"192.168.2.149": "Fridge",
              "192.168.2.191": {"em1:0": "Hob & oven",
                                "em1:2": "Office AC"}}
    plug = {"host": "192.168.2.149", "name": None, "model": "SNPL-00112UK",
            "channels": [{"id": "switch:0", "kind": "switch", "on": True,
                          "watts": 39.9}]}
    check("config names an unnamed device",
          dashboard.label_for(plug, "switch:0", labels), "Fridge")
    named_device = dict(plug, host="10.0.0.9", name="Set on the device")
    check("a device's own name is used when config is silent",
          dashboard.label_for(named_device, "switch:0", labels),
          "Set on the device")
    bare = {"host": "10.0.0.8", "name": None, "model": None, "channels": []}
    check("and the IP is the last resort",
          dashboard.label_for(bare, "x", labels), "10.0.0.8")

    em = {"host": "192.168.2.191", "name": None, "model": "SPEM-003CEBEU",
          "channels": [{"id": "em1:0", "kind": "meter", "watts": -1.3},
                       {"id": "em1:1", "kind": "meter", "watts": 8.2},
                       {"id": "em1:2", "kind": "meter", "watts": 7.9}]}
    check("a 3EM clamp gets its own name",
          dashboard.label_for(em, "em1:0", labels), "Hob & oven")
    rows = dashboard.shelly_rows([em], labels)
    check("labelled clamps render by name", "Hob &amp; oven" in rows, True)
    check("an unlabelled clamp still shows its id",
          "em1:1" in rows, True)
    check("a labelled single-channel plug is not suffixed with its id",
          "switch:0" in dashboard.shelly_rows([plug], labels), False)
    check("a missing labels file is not fatal",
          dashboard.load_labels("/nonexistent/x.json"), {})

    print("\nSparklines are inline SVG -- no library, no CDN")
    series = [(f"t{i}", v) for i, v in enumerate([1, 3, 2, 5, 4, 6])]
    svg = dashboard.sparkline(series)
    check("produces an svg", svg.startswith("<svg"), True)
    check("with a polyline", "<polyline" in svg, True)
    check("and no external reference", "http" in svg, False)
    check("one point is not a line",
          "not enough data" in dashboard.sparkline([("t", 1)]), True)
    check("an empty series says so",
          "not enough data" in dashboard.sparkline([]), True)
    check("a flat series does not divide by zero",
          dashboard.sparkline([("a", 5), ("b", 5)]).startswith("<svg"), True)

    print("\nThe dashboard prefers the agent's published state to the log")
    import json as _json, tempfile as _tf, pathlib as _pl
    _d = _pl.Path(_tf.mkdtemp())
    log = _d / "observe.log"
    log.write_text(
        "2026-09-13 20:12:51 INFO    SOC 11.1% -> STARTED charging\n"
        "2026-09-13 20:30:00 INFO    SOC 24.4%  grid +11.4 kW  ESS +10.2 kW "
        "enable=0 mode=0 limit=unset work=9 -> holding\n", encoding="utf-8")

    from_log = dashboard.read_agent(str(log), state_file=str(_d / "absent.json"))
    check("with no state file it still reads the log",
          from_log["source"], "log")
    check("and finds the open slot", from_log["holding"], True)

    fresh = _d / "agent-state.json"
    fresh.write_text(_json.dumps({
        "local": dt.datetime.now().isoformat(timespec="seconds"),
        "soc": 63.5, "grid_kw": 11.4, "ess_kw": 10.2, "action": "holding",
        "cloud_held": True, "lease_held": False, "work_mode": 9}),
        encoding="utf-8")
    from_state = dashboard.read_agent(str(log), state_file=str(fresh))
    check("with one, it is preferred", from_state["source"], "state file")
    check("the reading is the agent's, not the log's",
          from_state["state"]["soc"], 63.5)
    check("and 'holding' comes from the agent, not inferred from a slot",
          from_state["holding"], True)
    # The log said holding too, but the agent is authoritative -- parse_slots
    # truncating on schedule churn once made the two disagree on one page.
    quiet = _d / "idle-state.json"
    quiet.write_text(_json.dumps({
        "local": dt.datetime.now().isoformat(timespec="seconds"),
        "soc": 20.0, "action": "idle", "cloud_held": False,
        "lease_held": False}), encoding="utf-8")
    check("a stale state file is still used for the reading",
          dashboard.read_agent(str(log), state_file=str(quiet))["state"]["soc"],
          20.0)

    corrupt = _d / "corrupt.json"
    corrupt.write_text("{not json", encoding="utf-8")
    check("a half-written file falls back rather than crashing",
          dashboard.read_agent(str(log), state_file=str(corrupt))["source"],
          "log")

    print("\nBattery capacity comes from the plant, never hard-coded")
    # 24.18 kWh is THIS plant. Baking it into a shared file hands the next
    # adopter a confidently wrong kWh figure with nothing to signal why.
    # Assert on the CODE, not the prose: the comment explaining why this
    # matters legitimately names the figure.
    code = "\n".join(l for l in SOURCE.splitlines()
                     if not l.lstrip().startswith("#"))
    check("no capacity literal is used in arithmetic",
          bool(re.search(r"\*\s*24\.18|24\.18\s*\*", code)), False)
    with_cap = dashboard.hero({"sigen": {"soc": 50.0},
                               "agent": {"state": {"capacity_kwh": 24.18}},
                               "tariff_soc": {}})
    check("published capacity is used", "12.1 kWh of 24.2" in with_cap, True)
    without = dashboard.hero({"sigen": {"soc": 50.0}, "agent": {},
                              "tariff_soc": {}})
    check("and without it, no invented kWh",
          "state of charge" in without, True)
    check("the percentage still shows either way", "50%" in without, True)

    print("\nAn idle CT clamp is not a fault")
    check("a small negative reads as zero", dashboard.watts(-1.0), "0 W")
    check("so does a small positive", dashboard.watts(0.4), "0 W")
    check("a real reading is untouched", dashboard.watts(38.2), "38 W")
    check("and a real negative survives", dashboard.watts(-120.0), "-120 W")

    print("\nMoney: a net INCOME must not read as a cost")
    # costs.py returns net = cost - income, so a profitable day is NEGATIVE.
    # Rendering that raw would show "-14.36" for a day you made money.
    good = {"import_kwh": 52.65, "import_cost": 2.37, "cheap_kwh": 52.64,
            "peak_kwh": 0.01, "export_kwh": 90.45, "export_income": 16.73,
            "export_unpriced_kwh": 0.0, "net": -14.36, "vs_all_peak": 13.30,
            "off_peak_p": 4.49, "peak_p": 29.757, "half_hours": 96}
    block_html = dashboard.money_block(good, 96)
    check("a negative net renders as income", "net income" in block_html, True)
    check("and is shown positive with a plus",
          "+&pound;14.36" in block_html, True)
    check("not as a negative number", "&pound;-14.36" in block_html, False)

    bad = dict(good, net=5.20, export_income=1.0)
    check("a positive net renders as a cost",
          "net cost" in dashboard.money_block(bad, 96), True)

    print("\nSettlement has three regimes, because a number too early misleads")
    # The owner read "+GBP 0.68" against 40 kWh of plant-measured export and
    # concluded revenue was low. It was not low, it was 10% settled. Below a
    # quarter, the headline is suppressed rather than invited into a
    # comparison it cannot survive.
    barely = dict(good, half_hours=9)
    early = dashboard.money_block(barely, 96)
    check("under a quarter settled shows no headline figure",
          "Not settled yet" in early, True)
    check("and says how little has arrived", "9%" in early, True)
    # Changed 2026-09-22: a series under a quarter settled now shows nothing
    # at all rather than a partial figure. Measured lags are 14 h for import
    # and 38 h for export, so "today" can never be a small version of the
    # truth -- it is a different number.
    check("and a barely-settled series claims nothing",
          "not published yet" in early, True)
    check("and points at the plant figures instead",
          "own figures under Balance" in early, True)

    partial = dict(good, half_hours=60)
    mid = dashboard.money_block(partial, 96)
    check("most of the way, the figure shows with a badge",
          "settled" in mid and "Settling" not in mid, True)
    check("a complete period does not nag",
          "settled" in dashboard.money_block(good, 96), False)

    print("\nSettlement is counted across BOTH series, not import alone")
    # Today had export rows and no import rows, so counting import alone
    # printed "0% settled" beside a real export figure.
    import costs as _c
    out = _c.summarise({}, {dt.datetime.now(): 3.93}, {}, [],
                       [(dt.date.min, 4.49, 29.757)])
    check("export-only data is not reported as zero coverage",
          out["half_hours"], 1)
    check("and the two series are countable separately",
          (out["import_half_hours"], out["export_half_hours"]), (0, 1))

    print("\nImport and export settle at different speeds")
    # Real shape, 2026-09-19: import complete (49 half hours), export stopped
    # at 00:30 that day (2). The page called the day settled and printed
    # "+GBP 0.00" of export income beside the plant's own record of a full
    # day's export. The energy was sold; Octopus had not published it.
    lagging = {"import_kwh": 48.805, "cheap_kwh": 48.805, "peak_kwh": 0.0,
               "import_cost": 2.1913, "export_kwh": 0.0, "export_income": 0.0,
               "net": 2.1913, "half_hours": 49, "import_half_hours": 49,
               "export_half_hours": 2, "off_peak_p": 4.49, "peak_p": 29.757}
    late = dashboard.money_block(lagging, 48)
    check("an export at 4% is reported as unpublished, not as zero",
          "not published yet" in late and "+&pound;0.00" not in late, True)
    check("and the reason is given", "Export settles later" in late, True)
    # A net of import minus an export nobody has published is not a net.
    check("the headline does not present a net", "net cost" in late, False)
    check("it shows the half that has settled",
          "import only" in late and "2.19" in late, True)
    # 49 half hours against an expected 48 must not read as "102% settled".
    check("coverage is capped at 100%", "102%" in late, False)

    # MEASURED 2026-09-22: import lags 13.9 h, export 37.9 h. Today held 2 of
    # 48 import half hours and 0 export. A figure built from 4% of a day is
    # not a small version of the truth -- 11.27 kWh against the plant's own
    # 39.47 -- and the owner reasonably read the zero as "earned nothing"
    # while 23.33 kWh of export sat further down the same page.
    today = {"import_kwh": 11.27, "cheap_kwh": 11.27, "peak_kwh": 0.0,
             "import_cost": 0.51, "export_kwh": 0.0, "export_income": 0.0,
             "net": 0.51, "half_hours": 2, "import_half_hours": 2,
             "export_half_hours": 0, "off_peak_p": 4.49, "peak_p": 29.757}
    early = dashboard.money_block(today, 48)
    check("an unsettled day claims no numbers at all",
          "11.27" in early or "0.00" in early, False)
    check("both lines say so", early.count("not published yet"), 2)
    check("and the real lag is stated", "about 38" in early, True)
    check("the headline does not imply a figure",
          "Not settled yet" in early, True)

    settled_both = dict(lagging, export_kwh=40.0, export_income=7.20,
                        net=-5.01, export_half_hours=48)
    good = dashboard.money_block(settled_both, 48)
    check("a fully settled period is unchanged",
          "net income" in good and "settling" not in good, True)
    check("and shows the real net", "5.01" in good, True)

    print("\nThe counterfactual is labelled as one")
    check("upper bound is stated", "upper bound" in block_html, True)
    check("standing charges are disclaimed",
          "standing charges" in block_html, True)
    check("a failure degrades",
          "Costs unavailable" in dashboard.money_block({"error": "CostError"}, 48),
          True)

    print("\nThe export card's spread is against the OVERNIGHT rate")
    # Reported 2026-10-18: the spread was measured against the CURRENT buy
    # price, so every afternoon read "-12.82p" (buy at 29.76, sell at 16.94)
    # for a decision nobody makes. The battery is filled overnight at the
    # off-peak rate, and that is what a kWh sold now actually cost.
    _n = dt.datetime.now().replace(second=0, microsecond=0)
    _ago = lambda m: (_n - dt.timedelta(minutes=m)).strftime("%Y%m%d %H:%M")
    sell_now = {"SELL_TARIFF": [(_ago(60), 0.1694), (_ago(5), 0.1694)]}
    peak_buy = dict(sell_now, BUY_TARIFF=[(_ago(5), 0.29757)])
    cards = dashboard.hero({"sigen": {"soc": 50.0}, "tariff_soc": peak_buy,
                            "off_peak_p": 4.279})
    check("the import rate still gets no headline card",
          "import now" in cards, False)
    check("the export price is shown", "16.94p" in cards, True)
    check("the spread is against off-peak: 16.94 - 4.279",
          "+12.66p" in cards, True)
    check("it says which rate it used", "vs 4.28p night" in cards, True)
    check("and ignores the current peak buy price entirely",
          "-12.82p" in cards, False)
    check("the same with no buy series at all",
          "+12.66p" in dashboard.hero({"sigen": {}, "tariff_soc": sell_now,
                                       "off_peak_p": 4.279}), True)
    check("an unset off-peak rate falls back to the default, not a crash",
          "+12.45p" in dashboard.hero({"sigen": {}, "tariff_soc": sell_now}),
          True)
    check("the spread follows a tariff change (7.6p from 31 Oct)",
          "+9.34p" in dashboard.hero({"sigen": {}, "tariff_soc": sell_now,
                                      "off_peak_p": 7.6}), True)
    # A bonus slot is also bought at the off-peak rate, so it cannot change
    # the figure; the old bonus-slot correction existed only to repair a
    # spread that was measured against the wrong price.
    for bonus in ("charging", "unconfirmed", None):
        check(f"bonus state {bonus!r} does not move the spread",
              "+12.45p" in dashboard.hero(
                  {"sigen": {}, "tariff_soc": peak_buy,
                   "agent": {"bonus": bonus}}), True)
    check("export alone still renders",
          "16.94p" in dashboard.hero({"sigen": {}, "tariff_soc": sell_now}),
          True)
    check("and no tariff data at all is not a crash",
          dashboard.hero({"sigen": {}, "tariff_soc": {}}), "")

    print("\nThe headline cards must not contradict the rows below them")
    # Seen on the phone, 2026-09-20 13:35: "0.0 kW import / importing" with
    # "Grid 0.00 kW idle" two rows below it on the same page.
    idle_grid = dashboard.hero({"sigen": {"grid": 0.0}})
    check("an idle grid is not called importing",
          "importing" in idle_grid, False)
    check("it says idle", "idle" in idle_grid, True)
    check("a real import still reads as importing",
          "importing" in dashboard.hero({"sigen": {"grid": -2.0}}), True)
    check("and a real export as exporting",
          "exporting" in dashboard.hero({"sigen": {"grid": 2.0}}), True)

    # Same screenshot: "spread -29.50p" in the green used for a good spread.
    # Export at 0.26p against import at 29.76p is a loss, and the colour said
    # otherwise. Agile Outgoing really does fall to 0.02p on a sunny Sunday.
    _n2 = dt.datetime.now().replace(second=0, microsecond=0)
    _a = lambda m: (_n2 - dt.timedelta(minutes=m)).strftime("%Y%m%d %H:%M")
    bad_spread = {"SELL_TARIFF": [(_a(5), 0.0026)]}
    card = dashboard.hero({"sigen": {}, "tariff_soc": bad_spread,
                           "off_peak_p": 4.49})
    check("the losing spread is shown", "-4.23p" in card, True)
    check("and coloured as a loss, not as cheap",
          'c-peak"><div class="big">0.26p' in card, True)
    good_spread = {"SELL_TARIFF": [(_a(5), 0.1694)]}
    check("a profitable spread stays green",
          'c-cheap"><div class="big">16.94p' in dashboard.hero(
              {"sigen": {}, "tariff_soc": good_spread}), True)

    print("\nThe page reads the log's tail, not the whole growing file")
    # Measured on the NAS (DS213j): parsing 16,700 lines cost 5.8 s of a
    # 7.3 s page load, on a page that refreshes every 30 s -- and the log
    # grows forever, so it was getting slower every day.
    big = _d / "big.log"
    body = "".join(f"2026-09-{(i % 28) + 1:02d} 10:00:00 DEBUG   sleeping 31s\n"
                   for i in range(5000))
    big.write_text(body + "2026-09-20 20:00:00 INFO    SOC 10.0% -> STARTED charging\n"
                          "2026-09-20 20:30:00 INFO    SOC 30.0% -> RELEASED\n")
    tail = dashboard.tail_lines(str(big), max_bytes=2000, max_lines=50)
    check("the tail is bounded", len(tail) <= 50, True)
    check("it is the END of the file, which is where now is",
          "RELEASED" in tail[-1], True)
    # A byte-bounded read lands mid-line; that fragment must not be parsed
    # as though it were a whole line.
    check("the partial first line is dropped",
          tail[0].startswith("2026-"), True)
    small = _d / "small.log"
    small.write_text("one\ntwo\nthree\n")
    check("a short file is returned whole",
          len(dashboard.tail_lines(str(small), max_bytes=10 ** 6)), 3)

    print("\nRotation must not hide the history the page is showing")
    # rotate-log.sh copies observe.log to observe-YYYY-MM-DD.log and truncates
    # the original, so on the morning of the 1st the live file holds minutes.
    # Reading it alone would show no slots at all -- indistinguishable from an
    # agent that had stopped.
    rot = _d / "rot"
    rot.mkdir(exist_ok=True)
    (rot / "observe-2026-09-01.log").write_text(
        "2026-08-30 20:00:00 INFO    SOC 10.0% -> STARTED charging\n"
        "2026-08-30 20:30:00 INFO    SOC 30.0% -> RELEASED\n")
    (rot / "observe.log").write_text(
        "2026-09-01 07:00:00 INFO    SOC 50.0%  grid +0.10 kW -> idle\n")
    import config
    found = config.log_files(str(rot / "observe.log"))
    check("the archive is found", len(found), 2)
    check("and comes first, oldest first",
          found[0].endswith("observe-2026-09-01.log"), True)
    after = dashboard.read_agent(str(rot / "observe.log"),
                                 state_file=str(_d / "absent.json"))
    check("the slot from before the rotation survives",
          len(after["slots"]), 1)
    check("with its real times",
          (after["slots"][0]["start"], after["slots"][0]["end"]),
          (dt.datetime(2026, 8, 30, 20, 0), dt.datetime(2026, 8, 30, 20, 30)))
    check("and the current file still supplies the latest tick",
          after["last_seen"], dt.datetime(2026, 9, 1, 7, 0))
    check("a log with no archives is unaffected",
          len(config.log_files(str(log))), 1)
    dashboard._agent_cache.update(at=None, key=None, value=None)

    print("\nParsing is cached, but never across different agents")
    dashboard._agent_cache.update(at=None, key=None, value=None)
    first = dashboard.read_agent(str(log), state_file=str(fresh))
    second = dashboard.read_agent(str(log), state_file=str(fresh))
    check("a repeat read is served from cache", second is first, True)
    # The state file belongs in the key. Without it, a second agent's page
    # would show the first agent's plant.
    other = dashboard.read_agent(str(log), state_file=str(quiet))
    check("a different state file is not served the first one's answer",
          other is first, False)
    check("and it reads the right state",
          other["state"]["soc"], 20.0)
    dashboard._agent_cache.update(at=None, key=None, value=None)

    print("\nHouse load is derived, so the metered circuits sit beside it")
    # The Sigen's load figure is solar - battery - grid, so the inverter's
    # conversion losses are inside it. Measured 2026-09-20: ~93% battery
    # round trip against 78-85% at the grid, so the gap is real money.
    circuits = [
        {"host": "3em", "channels": [
            {"id": "em1:0", "kind": "meter", "watts": -5.6},
            {"id": "em1:1", "kind": "meter", "watts": 14.8},
            {"id": "em1:2", "kind": "meter", "watts": 300.0}]},
        # A PLUG. Counted too since 2026-12-24: the plugs here are on none
        # of the circuits the 3EM meters, so nothing is counted twice.
        {"host": "plug", "channels": [
            {"id": "switch:0", "kind": "switch", "watts": 1771.7}]},
        {"host": "dead", "error": "URLError", "channels": []},
    ]
    check("circuit meters and plugs are both summed",
          round(dashboard.metered_circuits(circuits), 4), 2.0809)
    check("a dead device does not zero the total",
          dashboard.metered_circuits(circuits) > 0, True)
    check("a plug alone still counts",
          dashboard.metered_circuits([{"host": "p", "channels": [
              {"id": "switch:0", "kind": "switch", "watts": 40.0}]}]), 0.04)
    check("channels with no reading give no figure, not a false zero",
          dashboard.metered_circuits([{"host": "p", "channels": [
              {"id": "switch:0", "kind": "switch", "watts": None}]}]), None)
    check("and no devices at all is None too",
          dashboard.metered_circuits([]), None)

    house_row = dashboard.flow_rows(
        {"solar": 0.1, "load": 1.17, "battery": 10.2, "grid": -11.4},
        None, circuits)
    check("the derived figure is still the headline", "1.17 kW" in house_row,
          True)
    check("with the metered figure beside it",
          "(2.08 kW metered)" in house_row, True)
    check("and nothing is claimed when no meter answers",
          "metered)" in dashboard.flow_rows(
              {"solar": 0.1, "load": 1.17, "battery": 10.2, "grid": -11.4},
              None, []), False)

    print("\nHeat pump temperatures, from the snapshot and not from Daikin")
    # The API budget is 200 requests a day and the token lives on the polling
    # host. The dashboard reads the record daikin.py already wrote; a second
    # client would spend the same budget twice and fight over the token.
    for forbidden in ("onecta", "daikineurope", "import daikin"):
        check(f"no {forbidden!r} in the source", forbidden in SOURCE, False)

    def snapshot(when, room=22.1, outdoor=16):
        return json.dumps({
            "fetched_at": when,
            "points": {
                "climateControl": {
                    "onOffMode": "off", "setpointMode": "weatherDependent",
                    "sensors": {"roomTemperature": room,
                                "outdoorTemperature": outdoor,
                                "leavingWaterTemperature": 16}},
                "domesticHotWaterTank": {
                    "onOffMode": "on",
                    "sensors": {"tankTemperature": 46}}}}) + "\n"

    recent = (dt.datetime.now() - dt.timedelta(minutes=12)).strftime(
        "%Y-%m-%dT%H:%M:%S+0100")
    hp_file = _d / "hp.jsonl"
    # Two records: the last one wins, which is what "now" means here.
    hp_file.write_text(snapshot("2026-09-18T20:00:07+0100", room=19.0)
                       + snapshot(recent))
    hp = dashboard.read_heatpump(str(hp_file))
    check("the latest record is the one read",
          (hp["room"], hp["outdoor"]), (22.1, 16))
    check("hot water and leaving water too",
          (hp["tank"], hp["water"]), (46, 16))
    check("with the state around them",
          (hp["heating"], hp["water_on"]), ("off", "on"))
    check("a fresh snapshot is not stale", hp["stale"], False)

    row = dashboard.heatpump_row(hp)
    check("the room temperature is shown", "22.1&deg;C" in row, True)
    check("and the outdoor one", "16&deg;C" in row and "outdoor" in row, True)
    # Up to half an hour old by design, so the age is part of the reading.
    check("the age is stated", "12 min ago" in row, True)

    old = _d / "old.jsonl"
    old.write_text(snapshot((dt.datetime.now() - dt.timedelta(hours=3))
                            .strftime("%Y-%m-%dT%H:%M:%S+0100")))
    stale = dashboard.read_heatpump(str(old))
    check("an old snapshot is flagged", stale["stale"], True)
    check("and says so on the page",
          "STALE" in dashboard.heatpump_row(stale), True)

    # Outdoor temperature earns a headline card: it is what predicts the heat
    # pump's demand, and moving that demand into bonus slots is the case the
    # whole ASHP proposal rests on.
    hp_card = dashboard.hero({"sigen": {}, "heatpump": hp})
    check("outdoor gets a card", "16&deg;C" in hp_card or "16°C" in hp_card,
          True)
    check("with the inside temperature beside it",
          "22.1°C inside" in hp_card, True)
    # A stale snapshot must not headline: a quiet card reporting yesterday's
    # weather is worse than no card, because nothing on it looks wrong.
    check("a stale snapshot gets no card",
          "outdoor" in dashboard.hero({"sigen": {}, "heatpump": stale}), False)
    check("and the row's words match its colour",
          "STALE" in dashboard.heatpump_row(stale)
          and "stale" in dashboard.heatpump_row(stale), True)

    check("a missing file is not a crash",
          dashboard.read_heatpump(str(_d / "nope.jsonl")), {})
    check("and renders nothing at all", dashboard.heatpump_row({}), "")
    broken = _d / "broken.jsonl"
    broken.write_text("{not json\n")
    check("a corrupt line is not a crash",
          dashboard.read_heatpump(str(broken)), {})

    print("\nThe car, read from the charger and never commanded")
    # myenergi's API can start a charge, pause one, and set a boost. None of
    # those verbs may ever appear here: this page watches, like the rest of
    # the dashboard.
    # These are myenergi's own command endpoints -- the mode/boost setters.
    # Reading the word "boost" is fine: the hourly series has a boost field.
    for forbidden in ("cgi-zappi-mode", "cgi-boost-time", "cgi-set-"):
        check(f"no {forbidden!r} in the source", forbidden in SOURCE, False)

    live = {"power_kw": 7.29, "charging": True, "status": "Boosting",
            "mode": "Eco+", "plug": "EV connected", "added_kwh": 12.4}
    dashboard._zappi_cache["at"] = None
    got = dashboard.read_zappi(status_fn=lambda: live)
    check("the rate is read", got["power_kw"], 7.29)
    check("with the status that proves a dispatch is real",
          (got["status"], got["charging"]), ("Boosting", True))
    # A second call inside the TTL must not hit myenergi again: the page
    # refreshes every 30s and several people may have it open.
    calls = []

    def counted():
        calls.append(1)
        return live
    dashboard.read_zappi(status_fn=counted)
    check("a second read inside the TTL is served from cache", calls, [])
    dashboard._zappi_cache["at"] = None
    check("and expiring the cache reads again",
          dashboard.read_zappi(status_fn=counted)["power_kw"], 7.29)

    def boom():
        raise OSError("timed out")
    dashboard._zappi_cache["at"] = None
    check("an unreachable charger is an error, not a crash",
          dashboard.read_zappi(status_fn=boom), {"error": "OSError"})
    dashboard._zappi_cache["at"] = None
    check("no Zappi on the account says so",
          dashboard.read_zappi(status_fn=lambda: None)["error"],
          "no Zappi on the account")
    dashboard._zappi_cache["at"] = None

    flow = {"solar": 0.1, "load": 0.4, "battery": -1.0, "grid": 0.5}
    row = dashboard.flow_rows(flow, live)
    check("the car appears in the flow", "7.29 kW" in row, True)
    check("with its charger's own words", "Boosting, Eco+" in row, True)
    # Plugged in but paused is worth seeing: it is the state that decides
    # whether a planned dispatch will ever bill at 4.49p.
    paused = dict(live, power_kw=0.0, charging=False, status="Paused")
    check("a plugged-in car still shows at 0 kW",
          "Paused" in dashboard.flow_rows(flow, paused), True)
    check("an unreachable charger is visible on the page",
          "charger unreachable" in dashboard.flow_rows(flow,
                                                       {"error": "OSError"}),
          True)
    check("no charger configured adds no row",
          "Car" in dashboard.flow_rows(flow, {}), False)
    check("and Sigen's own evPower still shows if it ever reports one",
          "2.00 kW" in dashboard.flow_rows(dict(flow, ev=2.0), {}), True)

    card = dashboard.hero({"sigen": {}, "zappi": live})
    check("a drawing car gets a card", "7.29" in card and "kW car" in card,
          True)
    check("with what it has added", "12.4 kWh added" in card, True)
    check("a paused car does not",
          "kW car" in dashboard.hero({"sigen": {}, "zappi": paused}), False)

    print("\nThe Today chart re-prices confirmed bonus slots too")
    # Same blind spot as the card: Sigen's series draws every bonus slot at
    # peak, so the chart contradicted the "4.49p off-peak" card above it.
    _today = dt.datetime.now().strftime("%Y%m%d")
    _pt = lambda h, m: (f"{_today} {h:02d}:{m:02d}", 0.29757)
    series = {"BUY_TARIFF": [_pt(19, 0), _pt(20, 0), _pt(20, 30), _pt(21, 0)]}
    win = [(dt.datetime.now().replace(hour=20, minute=0, second=0,
                                      microsecond=0),
            dt.datetime.now().replace(hour=21, minute=0, second=0,
                                      microsecond=0))]
    block = dashboard.tariff_block(series, win, 4.49)
    check("the slot's low price reaches the range", "4.49p" in block, True)
    check("the correction is marked", "Import price *" in block, True)
    check("and explained", "knows only the fixed" in block, True)
    check("an uncorrected chart says nothing extra",
          "*" in dashboard.tariff_block(series, [], 4.49), False)

    fixed, corrected = dashboard.correct_buy_tariff(
        series["BUY_TARIFF"], win, 4.49)
    check("only points inside the window move",
          [round(v, 4) for _, v in fixed],
          [0.2976, 0.0449, 0.0449, 0.2976])
    check("and it reports that it changed something", corrected, True)
    # A price is only ever pulled DOWN: a wrong window cannot invent an
    # expensive half hour out of a cheap one.
    already = [(f"{_today} 23:45", 0.0449)]
    check("an already-cheap point is untouched",
          dashboard.correct_buy_tariff(already, win, 4.49), (already, False))
    check("no windows, no change",
          dashboard.correct_buy_tariff(series["BUY_TARIFF"], [], 4.49)[1],
          False)

    print("\nOnly dispatches the car actually drew in are re-priced")
    at = dt.datetime(2026, 9, 15, 21, 0, 0)
    confirmed_log = """
2026-09-15 18:00:05 INFO    SCHEDULE + added   18:00 -> 18:30 [dispatch]
2026-09-15 18:29:30 INFO    SOC 40.0% -> idle (dispatch unconfirmed)
2026-09-15 20:00:11 INFO    SCHEDULE + added   20:00 -> 23:30 [dispatch]
2026-09-15 20:09:20 INFO    DISPATCH ACTIVE: the car is drawing, so this slot is really off-peak -- proceeding
2026-09-15 20:09:26 INFO    SOC 12.3% -> STARTED charging
""".strip("\n").splitlines()
    spans = dashboard.confirmed_bonus_windows(confirmed_log, now=at)
    check("one window, the confirmed one", len(spans), 1)
    check("it starts at the dispatch, not at the confirmation",
          spans[0][0], dt.datetime(2026, 9, 15, 20, 0))
    # The slot runs to 23:30 but Octopus can still withdraw the rest, so
    # nothing past the clock is claimed as cheap.
    check("and stops at now, not at the slot's end", spans[0][1], at)
    check("a dispatch with no confirmation is not re-priced",
          any(s[0].hour == 18 for s in spans), False)

    print("\nA dispatch ends when it is WITHDRAWN, not at its published end")
    # Real shape, 2026-09-15: published to 23:30, withdrawn at 21:05:51 when
    # the car finished. Taking 23:30 would paint 2.4 hours of peak import as
    # off-peak -- on the chart, and in the money figures.
    withdrawn = """
2026-09-15 20:00:11 INFO    SCHEDULE + added   20:00 -> 23:30 [dispatch]
2026-09-15 20:09:20 INFO    DISPATCH ACTIVE: the car is drawing, so this slot is really off-peak -- proceeding
2026-09-15 20:30:17 INFO    SCHEDULE + added   20:30 -> 23:30 [dispatch]
2026-09-15 20:30:17 WARNING SCHEDULE - WITHDRAWN 20:00 -> 23:30 [dispatch] -- +30.3 min into it
2026-09-15 21:05:51 WARNING SCHEDULE - WITHDRAWN 20:30 -> 23:30 [dispatch] -- +35.9 min into it
2026-09-15 21:35:21 WARNING SCHEDULE - WITHDRAWN 22:00 -> 22:30 [dispatch] -- 24.6 min before it started
""".strip("\n").splitlines()
    later = dt.datetime(2026, 9, 15, 23, 59, 0)
    cover = dashboard.dispatch_coverage(withdrawn)
    check("the re-plan is one continuous period, not two", len(cover), 1)
    check("starting at the first dispatch",
          cover[0][0], dt.datetime(2026, 9, 15, 20, 0))
    check("and ending at the withdrawal",
          cover[0][1], dt.datetime(2026, 9, 15, 21, 5, 51))
    check("the confirmed window matches it",
          dashboard.confirmed_bonus_windows(withdrawn, now=later),
          [(dt.datetime(2026, 9, 15, 20, 0),
            dt.datetime(2026, 9, 15, 21, 5, 51))])
    # A slot withdrawn before it ever started covers nothing: it was added at
    # 22:00-22:30 and taken away at 21:35.
    check("a slot withdrawn before it started covers nothing",
          any(a.hour == 22 for a, _ in cover), False)
    # A dispatch still live has no withdrawal, so it runs to its published
    # end -- trimmed at now by confirmed_bonus_windows.
    live_log = withdrawn[:3]
    check("a live dispatch keeps its published end",
          dashboard.dispatch_coverage(live_log)[0][1],
          dt.datetime(2026, 9, 15, 23, 30))

    print("\nA slot logged long after its clock time belongs to TOMORROW")
    # Octopus publishes the next morning's dispatches late the previous
    # evening. Observed live on 2026-10-11: "+ added 08:00 -> 08:30" at
    # 19:25. Dated to today that is a block thirteen hours in the PAST, and
    # it would paint a period that never happened -- on the schedule strip,
    # and, whenever such a span merges with a real one, in the money figures.
    nextday = ["2026-10-11 19:25:22 INFO    SCHEDULE + added   08:00 -> 08:30 [dispatch]"]
    check("an evening-logged morning slot rolls to the next day",
          dashboard.dispatch_coverage(nextday)[0][0],
          dt.datetime(2026, 10, 12, 8, 0))
    check("and so does its end",
          dashboard.dispatch_coverage(nextday)[0][1],
          dt.datetime(2026, 10, 12, 8, 30))

    # Both edges, because the threshold is the whole fix. A start may
    # legitimately precede its log line -- TRIMMED TO NOW puts the agent up
    # to 30 min into a slot, and the snap-back to the half hour moves the
    # start up to 29 min earlier again -- so ~59 min is the honest maximum.
    same_day = ["2026-10-11 20:20:00 INFO    SCHEDULE + added   19:30 -> 21:00 [dispatch]"]
    check("a slot 50 min behind its log line is still today",
          dashboard.dispatch_coverage(same_day)[0][0],
          dt.datetime(2026, 10, 11, 19, 30))
    rolled = ["2026-10-11 20:20:00 INFO    SCHEDULE + added   17:00 -> 18:00 [dispatch]"]
    check("three hours behind is tomorrow",
          dashboard.dispatch_coverage(rolled)[0][0],
          dt.datetime(2026, 10, 12, 17, 0))

    # The midnight crossing must survive the roll: an end earlier than its
    # start is still the following day, counted from the rolled start.
    crossing = ["2026-10-11 22:50:00 INFO    SCHEDULE + added   23:00 -> 01:00 [dispatch]"]
    span = dashboard.dispatch_coverage(crossing)[0]
    check("a slot crossing midnight starts tonight",
          span[0], dt.datetime(2026, 10, 11, 23, 0))
    check("and ends tomorrow", span[1], dt.datetime(2026, 10, 12, 1, 0))

    # Two slots with the SAME clock time, one today and one tomorrow, must
    # stay apart -- that is what the live 2026-10-11 log actually contained.
    pair = ["2026-10-11 07:30:00 INFO    SCHEDULE + added   09:30 -> 10:00 [dispatch]",
            "2026-10-11 19:25:00 INFO    SCHEDULE + added   09:30 -> 10:00 [dispatch]"]
    days = sorted({a.date() for a, _ in dashboard.dispatch_coverage(pair)})
    check("today's and tomorrow's 09:30 slot do not merge into one",
          days, [dt.date(2026, 10, 11), dt.date(2026, 10, 12)])

    print("\nThe schedule strip never draws a planned slot as a cheap one")
    # The whole point of the row. IOG bills off-peak only for dispatches that
    # RAN, so a slot the car has not confirmed is an option on being cheap,
    # not a price. Drawing it solid would assert 4.49p where the bill may say
    # 29.757p -- the same trap as charging on plannedDispatches alone.
    conf = [(dt.datetime(2026, 10, 11, 19, 30), dt.datetime(2026, 10, 11, 19, 57))]
    covered = [(dt.datetime(2026, 10, 11, 6, 0), dt.datetime(2026, 10, 11, 9, 0)),
               (dt.datetime(2026, 10, 11, 19, 30), dt.datetime(2026, 10, 11, 23, 30))]
    # NOT `html` -- these checks live in the same function as the whole-page
    # render, and shadowing that name silently emptied the palette assertions
    # six hundred lines further down.
    strip = dashboard.schedule_row(conf, covered,
                                   now=dt.datetime(2026, 10, 11, 19, 50))
    check("the confirmed stretch is drawn solid", "s-conf" in strip, True)
    check("the unconfirmed one is drawn hatched", "s-plan" in strip, True)
    check("the guaranteed window is drawn too", "s-guar" in strip, True)
    check("inside a confirmed slot it reads cheap", ">cheap<" in strip, True)

    # Every state must be reachable, and "pending" is the honest one: Octopus
    # has planned this half hour, the car is not drawing, nobody knows the
    # price yet.
    def state_at(h, m=0):
        out = dashboard.schedule_row(conf, covered,
                                     now=dt.datetime(2026, 10, 11, h, m))
        for word in ("cheap", "pending", "peak"):
            if ">" + word + "<" in out:
                return word
        return None
    check("inside the guaranteed window it reads cheap", state_at(3), "cheap")
    # 07:00 sits in the morning dispatch, which no DISPATCH ACTIVE ever
    # confirmed -- the honest "nobody knows the price of this half hour yet".
    # NOT 22:00: that is inside the evening dispatch the car DID confirm and
    # which is still running, so it is cheap, and an earlier version of this
    # check asserted "pending" there only because its fixture froze the trim
    # at 19:57 in a way the real function never would.
    check("in a planned-but-unconfirmed slot it reads pending",
          state_at(7), "pending")
    check("but a confirmed dispatch stays cheap while it runs",
          state_at(22), "cheap")
    check("outside everything it reads peak", state_at(12), "peak")

    # The case the first cut got wrong, and the browser caught: a LIVE
    # confirmed slot is trimmed at now by confirmed_bonus_windows, so its end
    # IS now. Tested half-open, the moment the agent is actually charging
    # reads "pending" -- backwards, in the one half hour this row exists for.
    # ...and the same thing one step further out: read_agent CACHES the
    # trimmed windows, so the span the row is handed can be minutes behind
    # the clock. The confirmation still stands while its dispatch runs, so it
    # is carried forward to now. Found on the live page, not in a fixture.
    stale_end = dt.datetime(2026, 10, 11, 19, 57)      # cached a while ago
    rendered_at = dt.datetime(2026, 10, 11, 20, 3)
    stale = dashboard.schedule_row(
        [(dt.datetime(2026, 10, 11, 19, 30), stale_end)],
        [(dt.datetime(2026, 10, 11, 19, 30), dt.datetime(2026, 10, 11, 23, 30))],
        now=rendered_at)
    check("a cached trim does not make a live slot read pending",
          ">cheap<" in stale, True)

    live_now = dt.datetime(2026, 10, 11, 20, 2)
    check("a confirmed slot ending exactly at now still reads cheap",
          ">cheap<" in dashboard.schedule_row(
              [(dt.datetime(2026, 10, 11, 19, 30), live_now)],
              [(dt.datetime(2026, 10, 11, 19, 30),
                dt.datetime(2026, 10, 11, 23, 30))], now=live_now), True)

    # Nothing may be drawn twice: a segment painted over another would read
    # as a different, darker state and mean nothing.
    import re as _re
    def spans_of(html, cls):
        return _re.findall(r'class="seg ' + cls +
                           r'" style="left:([\d.]+)%;width:([\d.]+)%', html)
    overlapping = dashboard.schedule_row(
        [(dt.datetime(2026, 10, 11, 2, 0), dt.datetime(2026, 10, 11, 3, 0))],
        [(dt.datetime(2026, 10, 11, 1, 0), dt.datetime(2026, 10, 11, 4, 0))],
        now=dt.datetime(2026, 10, 11, 12, 0))
    edges = []
    for cls in ("s-guar", "s-conf", "s-plan"):
        for left, width in spans_of(overlapping, cls):
            edges.append((float(left), float(left) + float(width)))
    edges.sort()
    check("a confirmed slot inside the guaranteed window splits it, not stacks",
          all(edges[i][1] <= edges[i + 1][0] + 1e-9
              for i in range(len(edges) - 1)), True)

    # A span running past midnight must not spill off the end of the day.
    clipped = dashboard.schedule_row(
        (), [(dt.datetime(2026, 10, 11, 22, 0), dt.datetime(2026, 10, 12, 4, 0))],
        now=dt.datetime(2026, 10, 11, 12, 0))
    widest = max(float(l) + float(w)
                 for cls in ("s-guar", "s-plan", "s-conf")
                 for l, w in spans_of(clipped, cls))
    check("nothing is drawn past the right-hand edge of the day",
          widest <= 100.0001, True)

    # The strip's data is the AGENT's, not Sigen's, so losing the cloud must
    # not take it with it. Shipped the other way on 2026-10-17 and the row
    # vanished the first time the tariff fetch failed -- when the page had
    # least else to say.
    conf2 = [(dt.datetime(2026, 10, 11, 19, 30), dt.datetime(2026, 10, 11, 20, 0))]
    cov2 = [(dt.datetime(2026, 10, 11, 19, 30), dt.datetime(2026, 10, 11, 23, 30))]
    for label, tar in (("no tariff at all", {}),
                       ("a tariff error", {"error": "cloud unreachable"})):
        block = dashboard.tariff_block(tar, conf2, 4.279, cov2)
        check(f"the schedule strip survives {label}",
              "IOG schedule" in block, True)
    check("and a tariff error is still reported",
          "unreachable" in dashboard.tariff_block(
              {"error": "cloud unreachable"}, conf2, 4.279, cov2), True)

    check("subtract_spans removes the covered part",
          dashboard.subtract_spans(
              [(dt.datetime(2026, 10, 11, 1, 0), dt.datetime(2026, 10, 11, 5, 0))],
              [(dt.datetime(2026, 10, 11, 2, 0), dt.datetime(2026, 10, 11, 3, 0))]),
          [(dt.datetime(2026, 10, 11, 1, 0), dt.datetime(2026, 10, 11, 2, 0)),
           (dt.datetime(2026, 10, 11, 3, 0), dt.datetime(2026, 10, 11, 5, 0))])

    print("\nbonus_status reads the agent's verdict, and distrusts stale ones")
    at = dt.datetime(2026, 9, 15, 21, 0, 0)

    def lines(text):
        return text.strip("\n").splitlines()
    fresh_hold = {"_t": at - dt.timedelta(seconds=30), "cloud_held": True}
    check("a fresh hold is charging",
          dashboard.bonus_status([], fresh_hold, now=at), "charging")
    check("a stale hold is not trusted",
          dashboard.bonus_status([], {"_t": at - dt.timedelta(minutes=20),
                                      "cloud_held": True}, now=at), None)

    tonight = lines("""
2026-09-15 20:00:11 INFO    SCHEDULE + added   20:00 -> 23:30 [dispatch]
2026-09-15 20:00:18 INFO    Zappi: Paused, EV connected, not charging, 0.00 kW
2026-09-15 20:00:18 INFO    waiting: slot 20:00 is planned but the car is not drawing, so it may never complete and would bill at peak
2026-09-15 20:00:18 INFO    SOC 12.7%  grid -0.01 kW -> idle (dispatch unconfirmed)
2026-09-15 20:09:20 INFO    Zappi: Boosting, charging, 7.29 kW
2026-09-15 20:09:20 INFO    DISPATCH ACTIVE: the car is drawing, so this slot is really off-peak -- proceeding
2026-09-15 20:09:26 INFO    SOC 12.3%  grid +0.01 kW -> STARTED charging
2026-09-15 20:30:17 INFO    SCHEDULE + added   20:30 -> 23:30 [dispatch]
2026-09-15 20:30:17 WARNING SCHEDULE - WITHDRAWN 20:00 -> 23:30 [dispatch] -- +30.3 min into it
2026-09-15 20:58:00 INFO    SOC 95.0%  grid +11.40 kW -> RELEASED
2026-09-15 20:59:30 INFO    inside a cheap slot but SOC is 95.2% (target 95.0%, resume below 85.0%) -- nothing to gain
2026-09-15 20:59:30 INFO    SOC 95.2%  grid +0.40 kW -> idle (battery at target)
2026-09-15 21:00:00 INFO    cheap now [dispatch]: octopus until 23:29:30 local
""")
    # Released at target, the car still charging: the house is on 4.49p. The
    # agent stops asking the Zappi once confirmed, so the verdict has to come
    # from earlier in the dispatch -- across the 20:30 re-plan, too.
    check("confirmed and at target, across a re-plan",
          dashboard.bonus_status(tonight, {}, now=at), "confirmed")
    check("a line from a tick still in progress is ignored",
          dashboard.bonus_status(tonight[:-1], {}, now=at), "confirmed")

    waiting = lines("""
2026-09-15 18:00:05 INFO    SCHEDULE + added   18:00 -> 18:30 [dispatch]
2026-09-15 18:10:00 INFO    DISPATCH ACTIVE: the car is drawing, so this slot is really off-peak -- proceeding
2026-09-15 18:29:30 INFO    SOC 40.0%  grid +11.40 kW -> RELEASED
2026-09-15 20:55:02 INFO    SCHEDULE + added   20:30 -> 23:30 [dispatch]
2026-09-15 20:59:40 INFO    waiting: slot 20:30 is planned but the car is not drawing, so it may never complete and would bill at peak
2026-09-15 20:59:40 INFO    SOC 12.0%  grid +0.01 kW -> idle (dispatch unconfirmed)
""")
    check("a planned slot the car has not drawn in is unconfirmed",
          dashboard.bonus_status(waiting, {}, now=at), "unconfirmed")
    # The 18:10 confirmation belonged to a different dispatch. Carrying it
    # forward would price a slot that may never complete at off-peak.
    check("an earlier dispatch's confirmation does not carry over",
          dashboard.bonus_status(waiting, {}, now=at) != "confirmed", True)
    check("a stale tick is not evidence",
          dashboard.bonus_status(waiting, {},
                                 now=at + dt.timedelta(minutes=20)), None)
    idle = lines("""
2026-09-15 20:59:40 INFO    SOC 60.0%  grid +0.01 kW -> idle
""")
    check("no live slot is None", dashboard.bonus_status(idle, {}, now=at), None)
    check("read_agent never lets this raise",
          "bonus" in dashboard.read_agent(str(log),
                                          state_file=str(_d / "absent.json")),
          True)

    print("\nThe CURRENT price, not the last point in the series")
    # BUY_TARIFF carries all 288 points for the whole day including the
    # FUTURE, so points[-1] is always 23:55 -- inside the guaranteed cheap
    # window. The price card therefore read "4.49p off-peak" at any hour of
    # the day. SOC hid it, because its series stops at the present.
    day = dt.datetime.now().replace(hour=0, minute=0, second=0, microsecond=0)
    series = []
    for i in range(288):
        when = day + dt.timedelta(minutes=5 * i)
        cheap = when.time() >= dt.time(23, 30) or when.time() < dt.time(5, 30)
        series.append((when.strftime("%Y%m%d %H:%M"), 0.0449 if cheap else 0.29757))

    noon = [(w, v) for w, v in series
            if w <= day.replace(hour=12).strftime("%Y%m%d %H:%M")]
    check("midday reads the midday value, not 23:55",
          dashboard.value_now(noon), 0.29757)
    check("the last point of a full day is NOT what we want",
          series[-1][1], 0.0449)

    # A series entirely in the future (the day has not started) must not
    # return None and blank the card.
    future = [((day + dt.timedelta(days=1)).strftime("%Y%m%d %H:%M"), 0.1)]
    check("a not-yet-started series falls back to its first point",
          dashboard.value_now(future), 0.1)
    check("an empty series is None, not an exception",
          dashboard.value_now([]), None)
    check("an unparseable label does not crash it",
          dashboard.value_now([("not a time", 0.2)]), 0.2)

    print("\nSparklines are hoverable with CSS, not SVG titles or script")
    # Shipped once using SVG <title>, which SAFARI DOES NOT RENDER -- the
    # result was a crosshair cursor and no value, on the browser the owner
    # had moved to because Chrome could not reach the LAN. CSS :hover works
    # everywhere and still needs nothing loaded.
    _day = dt.datetime.now().replace(hour=0, minute=0, second=0, microsecond=0)
    _series = []
    for i in range(288):
        w = _day + dt.timedelta(minutes=5 * i)
        cheap = w.time() >= dt.time(23, 30) or w.time() < dt.time(5, 30)
        _series.append((w.strftime("%Y%m%d %H:%M"), 0.0449 if cheap else 0.29757))

    bands = dashboard.hover_bands(_series, lambda v: f"{v * 100:.2f}p")
    labels = re.findall(r"<b[^>]*>([^<]*)</b>", bands)
    check("288 five-minute points become 48 half-hour bands",
          len(labels), 48)
    check("a band carries its clock time and value",
          labels[0].replace("&middot;", "·").strip(), "00:00 · 4.49p")
    check("midday reads the peak rate", "29.76p" in labels[24], True)
    check("23:30 picks up the guaranteed window", "4.49p" in labels[47], True)
    check("no SVG <title> is relied on", "<title>" in bands, False)
    check("and no script", "<script" in bands, False)

    # The last band must not run off the edge of the card.
    check("bands near the right edge anchor right",
          "right:0" in bands, True)
    check("and near the left edge anchor left", "left:0" in bands, True)
    check("no points means no bands, not a crash",
          dashboard.hover_bands([], lambda v: str(v)), "")
    check("no formatter means no bands",
          dashboard.hover_bands(_series, None), "")

    print("\nThe tariff block answers 'was it cheap when we charged?'")
    # Time-relative, not hard-coded: value_now compares against the clock, so
    # a fixture pinned to one date would assert the wrong thing tomorrow. The
    # last point is deliberately in the PAST so "now" is well defined.
    _d = dt.datetime.now().replace(second=0, microsecond=0)
    _t = lambda mins: (_d - dt.timedelta(minutes=mins)).strftime("%Y%m%d %H:%M")
    tariff = {"BUY_TARIFF": [(_t(600), 0.0449), (_t(300), 0.2976),
                             (_t(5), 0.0449)],
              "SOC": [(_t(600), 1.0), (_t(5), 97.5)]}
    block = dashboard.tariff_block(tariff)
    check("prices are shown in pence", "4.49p" in block, True)
    check("and the peak too", "29.76p" in block, True)
    check("SOC is a percentage", "97.5%" in block, True)
    check("an unavailable series degrades",
          "unavailable" in dashboard.tariff_block({"error": "TimeoutError"}),
          True)
    # CHANGED 2026-10-17, deliberately. This used to assert "" -- correct
    # while every row came from Sigen. The IOG schedule strip does not: it is
    # built from the agent's own log, so it has to outlive the cloud. What
    # must still hold is that nothing PRETENDS to have Sigen's data.
    no_tariff = dashboard.tariff_block({})
    check("no tariff data still gives the strip, which is ours",
          "IOG schedule" in no_tariff, True)
    check("and says plainly that Sigen's series are missing",
          "No tariff series" in no_tariff, True)
    import re as _re
    # A price reads like "4.49p". The state word "cheap" ends in p too, so
    # matching "p</div>" failed between 23:30 and 05:30 -- a daytime-only pass.
    check("without inventing a price",
          _re.search(r"\d\.\d+p", no_tariff) is None, True)

    # Missing agent log: a confident "peak" would read as "no bonus slots".
    day = dt.datetime(2026, 10, 18, 14, 0)
    check("no log, outside the guaranteed window, says unknown",
          ">unknown<" in dashboard.schedule_row([], [], now=day, known=False),
          True)
    check("no log inside the guaranteed window is still cheap",
          ">cheap<" in dashboard.schedule_row(
              [], [], now=dt.datetime(2026, 10, 18, 2, 0), known=False), True)
    check("a read log with no slots is peak, not unknown",
          ">peak<" in dashboard.schedule_row([], [], now=day), True)
    check("an agent error means the windows are unknown",
          dashboard._windows_known({"error": "OSError"}), False)
    check("a computed-but-empty agent is known",
          dashboard._windows_known({"bonus_windows": []}), True)

    print("\nA dead Shelly is remembered, so it cannot slow every page load")
    calls = []
    real = dashboard.urllib.request.urlopen
    def dead(*args, **kw):
        calls.append(1)
        raise TimeoutError("no answer")
    dashboard.urllib.request.urlopen = dead
    try:
        dashboard._shelly_down.clear()
        first = dashboard.read_shelly("10.9.9.9", now=1000.0)
        probes = len(calls)
        again = dashboard.read_shelly("10.9.9.9", now=1030.0)
        check("first failure probes the device", probes > 0, True)
        check("and reports the error", first.get("error"), "TimeoutError")
        check("within the TTL it is NOT probed again", len(calls), probes)
        check("but the error is still reported", again.get("error"),
              "TimeoutError")
        dashboard.read_shelly("10.9.9.9", now=1000.0 + dashboard.SHELLY_DOWN_TTL + 1)
        check("after the TTL it is tried again", len(calls) > probes, True)
    finally:
        dashboard.urllib.request.urlopen = real
        dashboard._shelly_down.clear()

    print("\nConcurrent Sigen readers log in ONCE (it refuses two within 1 s)")
    import sys, threading, types, time as _time
    logins = []
    class FakeClient:
        station_id = "S1"
        token = None
        def ensure(self):
            if self.token is None:
                _time.sleep(0.05)          # a slow login, so threads overlap
                logins.append(1)
                self.token = "t"
    fake = types.ModuleType("sigencloud")
    fake.client_from_env = FakeClient
    saved = sys.modules.get("sigencloud")
    sys.modules["sigencloud"] = fake
    dashboard._sigen_client = None
    try:
        got = []
        ts = [threading.Thread(
                target=lambda: got.append(dashboard.shared_sigen_client()))
              for _ in range(4)]
        [x.start() for x in ts]; [x.join() for x in ts]
        check("four readers, one login", len(logins), 1)
        check("and they all got the same client",
              len({id(c) for c in got}), 1)
    finally:
        dashboard._sigen_client = None
        if saved is not None:
            sys.modules["sigencloud"] = saved
        else:
            del sys.modules["sigencloud"]

    print("\nSigen reads are cached for 20 s, failures included")
    calls = []
    def fn():
        calls.append(1)
        return {"n": len(calls)}
    t0 = dt.datetime(2026, 10, 18, 15, 0, 0)
    dashboard._sigen_cache.clear()
    first = dashboard._cached("k", fn, now=t0)
    again = dashboard._cached("k", fn, now=t0 + dt.timedelta(seconds=19))
    check("a second load inside 20 s reuses the result",
          (len(calls), again), (1, first))
    dashboard._cached("k", fn, now=t0 + dt.timedelta(seconds=21))
    check("after 20 s it asks again", len(calls), 2)
    dashboard._cached("other", fn, now=t0)
    check("different keys do not share a slot", len(calls), 3)
    def failing():
        calls.append(1)
        return {"error": "SigenCloudError"}
    n = len(calls)
    dashboard._cached("bad", failing, now=t0)
    dashboard._cached("bad", failing, now=t0 + dt.timedelta(seconds=5))
    check("an error is cached too, not retried every load",
          len(calls) - n, 1)
    dashboard._sigen_cache.clear()

    print("\nPlug history is DIFFERENCED, because a plug only counts upwards")
    # A Shelly plug exposes a lifetime kWh counter and nothing else -- no
    # yesterday, no last week. Per-period consumption can only come from the
    # difference between two recorded readings, which is why record_shellys
    # has to run on a timer and why an hour unrecorded is unrecoverable.
    t0 = dt.datetime(2026, 9, 13, 0, 0)
    hist = [{"_t": t0 + dt.timedelta(hours=h), "host": "h1",
             "channel": "switch:0", "kwh": 100.0 + h * 0.5}
            for h in range(5)]
    use = dashboard.shelly_usage(hist, t0, t0 + dt.timedelta(hours=4))
    check("consumption is last minus first",
          round(use[("h1", "switch:0")], 2), 2.0)
    half = dashboard.shelly_usage(hist, t0, t0 + dt.timedelta(hours=2))
    check("a shorter window gives less",
          round(half[("h1", "switch:0")], 2), 1.0)
    check("a window outside the data yields nothing",
          dashboard.shelly_usage(hist, t0 - dt.timedelta(days=2),
                                 t0 - dt.timedelta(days=1)), {})
    check("a single reading cannot be differenced",
          dashboard.shelly_usage(hist[:1], t0, t0 + dt.timedelta(hours=4)), {})

    # A counter that goes backwards means the device was reset or swapped.
    # The honest answer is "unknown" -- not a negative, and definitely not a
    # huge positive from treating the wrap as real consumption.
    reset = [{"_t": t0, "host": "h1", "channel": "switch:0", "kwh": 900.0},
             {"_t": t0 + dt.timedelta(hours=1), "host": "h1",
              "channel": "switch:0", "kwh": 0.4}]
    check("a counter reset is dropped, not reported as negative",
          dashboard.shelly_usage(reset, t0, t0 + dt.timedelta(hours=2)), {})

    check("channels are kept apart",
          len(dashboard.shelly_usage(hist + [
              {"_t": t0, "host": "h1", "channel": "switch:1", "kwh": 5.0},
              {"_t": t0 + dt.timedelta(hours=4), "host": "h1",
               "channel": "switch:1", "kwh": 9.0}], t0,
              t0 + dt.timedelta(hours=4))), 2)

    print("\nA missing history file is empty, not an error")
    check("no file yet", dashboard.load_shelly_history("/nonexistent/x.jsonl"), [])

    print("\nThe history file is parsed once, then only its new tail")
    import os as _os, tempfile
    def line(minute, kwh):
        return json.dumps({"at": f"2026-10-18T12:{minute:02d}:00",
                           "channel": "switch:0", "host": "h", "kwh": kwh}) + "\n"
    with tempfile.TemporaryDirectory() as tmp:
        hp = _os.path.join(tmp, "h.jsonl")
        open(hp, "w").write(line(0, 1.0) + line(1, 2.0))
        check("first read gets both rows",
              len(dashboard.load_shelly_history(hp)), 2)
        open(hp, "a").write(line(2, 3.0))
        got = dashboard.load_shelly_history(hp)
        check("an appended row is picked up", [r["kwh"] for r in got],
              [1.0, 2.0, 3.0])
        open(hp, "a").write(line(3, 4.0)[:20])          # torn, mid-write
        check("a half-written last line is ignored, not mis-parsed",
              len(dashboard.load_shelly_history(hp)), 3)
        open(hp, "a").write(line(3, 4.0)[20:])          # the recorder finishes
        check("and is read once it is complete",
              len(dashboard.load_shelly_history(hp)), 4)
        got.append("mutated")
        check("callers cannot corrupt the cache",
              len(dashboard.load_shelly_history(hp)), 4)
        open(hp, "w").write(line(5, 9.0))                # replaced, smaller
        check("a truncated file is re-read from scratch",
              [r["kwh"] for r in dashboard.load_shelly_history(hp)], [9.0])
        open(hp, "w").write(line(6, 7.0) + line(7, 8.0) + line(8, 9.5))
        check("a replaced, LARGER file is not served from the old cache",
              [r["kwh"] for r in dashboard.load_shelly_history(hp)],
              [7.0, 8.0, 9.5])
        _os.remove(hp)
        check("a deleted file is empty again",
              dashboard.load_shelly_history(hp), [])

    print("\nFinished days are kept, so a report never re-asks for them")
    import os as _os2, tempfile as _tf, types as _ty
    TODAY = dt.date(2026, 10, 18)

    with _tf.TemporaryDirectory() as tmp:
        sp = _os2.path.join(tmp, "d.json")
        st = dashboard.DayStore(sp)
        st.put_many("sigen", {"2026-10-01": {"a": 1.0}})
        check("a kept record round-trips through a fresh store",
              dashboard.DayStore(sp).get("sigen", "2026-10-01"), {"a": 1.0})
        st.put_many("costs", {"2026-10-01": {"n": 1}}, fp="AAA")
        check("a matching fingerprint is served",
              dashboard.DayStore(sp).get("costs", "2026-10-01", "AAA"), {"n": 1})
        check("a different fingerprint is NOT (rates or logic changed)",
              dashboard.DayStore(sp).get("costs", "2026-10-01", "BBB"), None)
        open(sp, "w").write("{not json")
        check("a corrupt file is empty, not an error",
              dashboard.DayStore(sp).get("sigen", "2026-10-01"), None)
        bad = dashboard.DayStore(_os2.path.join(tmp, "no", "such", "d.json"))
        bad.put_many("sigen", {"k": {"a": 1}})
        check("an unwritable path degrades quietly", True, True)
        check("and leaves no temp file behind",
              [f for f in _os2.listdir(tmp) if f.endswith(".tmp")], [])

    # ---- costs
    import costs as _costs
    class FakeCosts:
        calls = []
    def day_row(day, settled, kwh=1.0):
        return {"import_kwh": kwh, "cheap_kwh": kwh, "peak_kwh": 0.0,
                "import_cost": kwh * 0.05, "export_kwh": 0.0,
                "export_unpriced_kwh": 0.0, "export_income": 0.0,
                "net": kwh * 0.05, "import_half_hours": 48,
                "export_half_hours": 48, "settled": settled, "expected": 48}
    def make_fetch(settled_days):
        calls = []
        def fetch(a, b, log):
            calls.append((a, b))
            out, d = {}, a
            while d <= b:
                out[d] = day_row(d, d in settled_days)
                d += dt.timedelta(days=1)
            return out
        return fetch, calls

    with _tf.TemporaryDirectory() as tmp:
        st = dashboard.DayStore(_os2.path.join(tmp, "d.json"))
        span = (dt.date(2026, 10, 12), dt.date(2026, 10, 18))
        settled = {dt.date(2026, 10, n) for n in range(12, 17)}   # 12..16
        fetch, calls = make_fetch(settled)
        first = dashboard.report_costs(*span, "x", store=st, today=TODAY,
                                       fetch=fetch)
        check("first look asks for the whole span", calls, [span])
        check("and sums all seven days", round(first["import_kwh"], 6), 7.0)
        second = dashboard.report_costs(*span, "x", store=st, today=TODAY,
                                        fetch=fetch)
        check("the second look re-asks only the unsettled tail",
              calls[1], (dt.date(2026, 10, 17), dt.date(2026, 10, 18)))
        check("and the total is unchanged", second["import_kwh"],
              first["import_kwh"])
        check("yesterday, unsettled, was not kept",
              st.get("costs", "2026-10-17", _costs.fingerprint()), None)
        check("today is never kept, even if reported settled",
              dashboard.report_costs(
                  dt.date(2026, 10, 18), dt.date(2026, 10, 18), "x", store=st,
                  today=TODAY, fetch=make_fetch({TODAY})[0]) is not None
              and st.get("costs", "2026-10-18", _costs.fingerprint()), None)
        fetch2, calls2 = make_fetch(settled)
        old = _costs.fingerprint
        _costs.fingerprint = lambda: "CHANGED"
        try:
            dashboard.report_costs(*span, "x", store=st, today=TODAY,
                                   fetch=fetch2)
        finally:
            _costs.fingerprint = old
        check("changed rates/logic recompute the kept days", calls2[0], span)
        boom = dashboard.report_costs(
            *span, "x", store=dashboard.DayStore(_os2.path.join(tmp, "e.json")),
            today=TODAY, fetch=lambda a, b, l: 1 / 0)
        check("a failure is reported, not raised", "error" in boom, True)
        check("and nothing is kept from it",
              dashboard.DayStore(_os2.path.join(tmp, "e.json")).get(
                  "costs", "2026-10-12", _costs.fingerprint()), None)

    # ---- sigen
    class FakeSigen:
        def __init__(self, card=None): self.n = 0; self.card = card
        station_id = "S"
        def _call(self, method, path):
            self.n += 1
            return {"data": {"stationCards": [
                {"cardKey": "x", "value": 2.0}] if self.card is None
                else self.card}}
    fs = FakeSigen()
    real_shared = dashboard.shared_sigen_client
    dashboard.shared_sigen_client = lambda: fs
    try:
        with _tf.TemporaryDirectory() as tmp:
            st = dashboard.DayStore(_os2.path.join(tmp, "d.json"))
            sp7 = (dt.date(2026, 10, 12), dt.date(2026, 10, 18))
            got = dashboard.report_sigen(*sp7, "last7", store=st, today=TODAY)
            check("a week sums seven days", got["x"], 14.0)
            check("and makes seven calls the first time", fs.n, 7)
            fs.n = 0
            dashboard.report_sigen(*sp7, "last7", store=st, today=TODAY)
            check("then only the last two days (a 2-day margin for backfill)",
                  fs.n, 2)
            fs.n = 0
            dashboard.report_sigen(dt.date(2026, 10, 12), dt.date(2026, 10, 12),
                                   "day", store=st, today=TODAY)
            check("a kept day makes no call at all", fs.n, 0)
            dashboard.report_sigen(dt.date(2026, 9, 1), dt.date(2026, 9, 30),
                                   "month", store=st, today=TODAY)
            fs.n = 0
            dashboard.report_sigen(dt.date(2026, 9, 1), dt.date(2026, 9, 30),
                                   "month", store=st, today=TODAY)
            check("a finished month is one stored record", fs.n, 0)
            fs.n = 0
            dashboard.report_sigen(dt.date(2026, 10, 1), dt.date(2026, 10, 18),
                                   "month", store=st, today=TODAY)
            dashboard.report_sigen(dt.date(2026, 10, 1), dt.date(2026, 10, 18),
                                   "month", store=st, today=TODAY)
            check("this month, in progress, is never kept", fs.n, 2)
            empty = FakeSigen(card=[])
            dashboard.shared_sigen_client = lambda: empty
            dashboard.report_sigen(dt.date(2026, 8, 1), dt.date(2026, 8, 1),
                                   "day", store=st, today=TODAY)
            check("an empty answer is not kept as a zero",
                  st.get("sigen", "2026-08-01"), None)
    finally:
        dashboard.shared_sigen_client = real_shared

    # ---- zappi
    class FakeZappi:
        serial = "Z"
        def __init__(self, rows): self.rows = rows; self.n = 0
        def _get(self, path):
            self.n += 1
            return {"U1": self.rows}
    full = [{"hr": 0, "h1b": 3600000}] + [{"min": i} for i in range(1400)]
    with _tf.TemporaryDirectory() as tmp:
        st = dashboard.DayStore(_os2.path.join(tmp, "d.json"))
        fz = FakeZappi(full)
        r1 = dashboard.report_zappi(dt.date(2026, 10, 15), dt.date(2026, 10, 18),
                                    store=st, today=TODAY, client=fz)
        check("four days asked", fz.n, 4)
        fz.n = 0
        r2 = dashboard.report_zappi(dt.date(2026, 10, 15), dt.date(2026, 10, 18),
                                    store=st, today=TODAY, client=fz)
        check("only today is re-asked (finished days are kept)", fz.n, 1)
        check("and the total is the same", r2["total"], r1["total"])
        short = FakeZappi([{"hr": 0}] * 5)
        dashboard.report_zappi(dt.date(2026, 10, 1), dt.date(2026, 10, 1),
                               store=st, today=TODAY, client=short)
        check("a week-old day with a gap IS kept (the charger was offline)",
              st.get("zappi", "2026-10-01") is not None, True)
        fresh_st = dashboard.DayStore(_os2.path.join(tmp, "fresh.json"))
        dashboard.report_zappi(dt.date(2026, 10, 16), dt.date(2026, 10, 16),
                               store=fresh_st, today=TODAY, client=short)
        check("the same short answer from a RECENT day is not kept",
              fresh_st.get("zappi", "2026-10-16"), None)
        empty_z = FakeZappi([])
        dashboard.report_zappi(dt.date(2026, 9, 1), dt.date(2026, 9, 1),
                               store=fresh_st, today=TODAY, client=empty_z)
        check("an EMPTY answer is never kept, however old",
              fresh_st.get("zappi", "2026-09-01"), None)

    print("\nFormatting helpers")
    check("None power is a dash, not 0", dashboard.kw(None), "&mdash;")
    check("None watts is a dash", dashboard.watts(None), "&mdash;")
    check("kW is 2dp", dashboard.kw(1.2345), "1.23 kW")
    check("watts are whole numbers", dashboard.watts(162.24), "162 W")

    print("\nThe whole-property balance")
    # Real figures, 22 September 2026. The car is the point: the plant CT
    # reads 57.94 kWh of import and the settlement meter 69.22, because the
    # Zappi is wired outside that CT by design.
    REAL = {
        "sigen": {"FROM_SOLAR": 15.11, "TO_LOAD": 15.67, "FROM_GRID": 57.94,
                  "TO_GRID": 55.96, "TO_BATTERY": 54.85,
                  "FROM_BATTERY": 53.43},
        "costs": {"import_kwh": 69.223, "export_kwh": 57.839,
                  "import_half_hours": 48, "export_half_hours": 48},
        "zappi": {"total": 7.91605, "grid": 7.89725, "solar": 0.0188},
    }

    def names(side):
        return [n for n, _v, _t, _d in side]

    def value_of(side, want):
        return dict((n, v) for n, v, _t, _d in side)[want]

    bal = dashboard.balance(REAL, 48)
    check("the car is drawn", "Car" in names(bal["outs"]), True)
    check("its grid draw is added to import, which the CT cannot see",
          round(value_of(bal["ins"], "Grid import"), 3),
          round(57.94 + 7.89725, 3))
    check("and its diverted solar comes back off export",
          round(value_of(bal["outs"], "Grid export"), 4),
          round(55.96 - 0.0188, 4))
    check("so the two bars close exactly",
          abs(bal["gap"]) < dashboard.BALANCE_MIN_GAP, True)
    check("both bars total the same",
          round(sum(v for _, v, _t, _d in bal["ins"]), 6),
          round(sum(v for _, v, _t, _d in bal["outs"]), 6))
    check("segment widths sum to the bar total",
          round(sum(v for _, v, _t, _d in bal["outs"]), 6),
          round(bal["total"], 6))

    print("\n  ...and settlement coverage can never change a bar")
    # THE REGRESSION TEST. Drawing a part-published grid leg against fully
    # published solar and battery figures turned the unsettled tail into a
    # fake 14% "unaccounted" slice on Today, Last 7 days and This month.
    today = dict(REAL, costs=dict(REAL["costs"], import_half_hours=2,
                                  export_half_hours=2))
    bal2 = dashboard.balance(today, 48)
    check("an unsettled period still draws the car",
          "Car" in names(bal2["outs"]), True)
    check("with identical widths to the settled case",
          [round(v, 6) for _n, v, _t, _d in bal2["outs"]],
          [round(v, 6) for _n, v, _t, _d in bal["outs"]])
    check("and invents no residual", abs(bal2["gap"]) < 0.0001, True)
    check("the cross-check knows it cannot compare",
          bal2["settle"]["complete"], False)

    print("\n  ...and impossible widths are clamped, not drawn")
    # A self-consistent plant set whose export (0.5) is SMALLER than what the
    # Zappi says it diverted (3.0). Subtracting one from the other would give
    # a negative bar width, so it clamps at zero and the 2.5 kWh it could not
    # take becomes the residual rather than silently vanishing.
    sunny = dict(REAL,
                 sigen=dict(REAL["sigen"], TO_GRID=0.5, TO_LOAD=71.13),
                 zappi=dict(REAL["zappi"], solar=3.0, total=10.89725))
    bal3 = dashboard.balance(sunny, 48)
    check("diverted solar above export cannot go negative",
          value_of(bal3["outs"], "Grid export"), 0.0)
    check("and the clamped energy shows up as a residual",
          "Unaccounted" in names(bal3["ins"]), True)
    check("of exactly the amount the clamp could not take",
          round(value_of(bal3["ins"], "Unaccounted"), 4), 2.5)

    heavy = dict(REAL, sigen=dict(REAL["sigen"], TO_LOAD=40.0))
    bal4 = dashboard.balance(heavy, 48)
    check("a shortfall goes on the side that is short",
          "Unaccounted" in names(bal4["ins"]), True)
    check("never onto the other bar as a negative width",
          "Unaccounted" in names(bal4["outs"]), False)

    nocar = dict(REAL, zappi={"error": "myenergi unreachable"})
    bal5 = dashboard.balance(nocar, 48)
    check("no Zappi reading -> no Car slice", "Car" in names(bal5["outs"]),
          False)
    check("and the plant's own figures still close",
          abs(bal5["gap"]) < dashboard.BALANCE_MIN_GAP, True)

    check("an unavailable plant means no chart, not a crash",
          dashboard.balance({"sigen": {"error": "ConfigError"}}, 48), None)
    check("missing keys mean no chart",
          dashboard.balance({"sigen": {"FROM_SOLAR": 1.0}}, 48), None)
    check("an empty report means no chart", dashboard.balance({}, 48), None)

    bblock = dashboard.balance_block(bal)
    check("the grid legs are never described as the settlement meter",
          "Grid figures are Octopus" in bblock, False)
    check("settlement appears only as a cross-check",
          "Cross-check" in bblock, True)
    check("every figure appears as text too, not colour alone",
          "65.84" in bblock and "7.92" in bblock, True)
    check("an unsettled period says so instead of comparing",
          "too little to compare" in dashboard.balance_block(bal2), True)

    print("\n  ...and the hover layer needs no JavaScript")
    check("every slice carries a tip", bblock.count('class="tip"'),
          len(bal["ins"]) + len(bal["outs"]))
    check("the tip shows the composition, not just the total",
          "57.94 plant CT + 7.90 car" in bblock, True)
    check("reachable by keyboard and by tap, where :hover never fires",
          bblock.count('tabindex="0"'), len(bal["ins"]) + len(bal["outs"]))
    check("and screen readers get it as one flat string",
          'aria-label="Grid import: 65.84 kWh, 49.0%' in bblock, True)
    check("no script tag sneaks in with it", "<script" in bblock, False)

    print("\n  ...and the palette is the validated one, in both pages")
    for token, hexval in (("--solar", "#bb8726"), ("--house", "#566370"),
                          ("--batt", "#cf4c95"), ("--grid", "#3f86cf"),
                          ("--ev", "#4f9e33"), ("--circuit", "#1f918a")):
        check(f"live page defines {token}", f"{token}:{hexval}" in html, True)
    # The pair that failed: grid blue and battery purple were dE 1.3 apart for
    # deuteranopia, and both appear in the flow rows.
    check("the colourblind-unsafe grid blue is gone", "#5aa8e8" in html, False)
    check("and so is the purple it collided with", "#a98be0" in html, False)
    check("and the slate that matched house for NORMAL vision",
          "#5f8fa8" in html, False)
    # One constant, both pages -- so the claim that they cannot drift apart is
    # enforced by the code rather than asserted in a comment.
    report_html = dashboard.render_report(dict(
        REAL, period="yesterday", label="Yesterday", kind="day",
        start=dt.date(2026, 9, 22), end=dt.date(2026, 9, 22),
        labels={}, em={}, plugs={}, recording_since=None,
        daikin={"error": "none"},
        costs=dict(REAL["costs"], import_cost=8.38, export_income=14.00,
                   net=5.62, cheap_kwh=48.37, peak_kwh=20.85))).decode()
    check("the live page uses the shared palette constant",
          dashboard.SERIES_COLOURS in html, True)
    check("and so does the report page",
          dashboard.SERIES_COLOURS in report_html, True)
    check("the report page renders the hover layer too",
          'class="tip"' in report_html, True)

    print("\nCircuits read alphabetically, by label rather than wiring order")
    order = dashboard.shelly_rows([
        {"host": "h1", "channels": [
            {"id": "em1:0", "kind": "meter", "watts": 100.0},
            {"id": "em1:1", "kind": "meter", "watts": 200.0},
            {"id": "em1:2", "kind": "meter", "watts": 300.0}]}],
        {"h1": {"em1:0": "Upstairs", "em1:1": "Alarm", "em1:2": "kitchen"}})
    seen = re.findall(r'class="cname">([^<]+)<', order)
    check("live page sorts by name, not channel id", seen,
          ["Alarm", "kitchen", "Upstairs"])

    # The report page merges meters and plugs: two separately sorted runs in
    # one table reads as unsorted.
    mixed = dashboard.render_report(dict(
        REAL, period="yesterday", label="Yesterday", kind="day",
        start=dt.date(2026, 9, 22), end=dt.date(2026, 9, 22),
        labels={"h1": {"em1:0": "Zappi feed", "em1:1": "Boiler"},
                "h2": "Freezer"},
        em={"em1:0": 3.0, "em1:1": 4.0},
        plugs={("h2", "switch:0"): 1.0},
        recording_since=None, daikin={"error": "none"},
        costs=dict(REAL["costs"], import_cost=8.38, export_income=14.00,
                   net=5.62, cheap_kwh=48.37, peak_kwh=20.85))).decode()
    body = mixed[mixed.index("<h2>Circuits"):]
    names = re.findall(r'class="label">([^<]+)<', body)
    check("report page merges meters and plugs into one sorted run", names,
          ["Boiler", "Freezer", "Zappi feed"])

    print("\n  ...and one string label means one row, not one per relay")
    # 192.168.2.16 is a two-relay device carrying a single string label. A
    # string names the DEVICE, a dict names each CHANNEL -- so its relays sum.
    two = {"host": "h9", "channels": [
        {"id": "relay:0", "kind": "switch", "watts": 120.0, "on": True},
        {"id": "relay:1", "kind": "switch", "watts": 80.0, "on": True}]}
    one = dashboard.shelly_rows([two], {"h9": "Kitchen"})
    check("the two relays become a single row",
          re.findall(r'class="cname">([^<]+)<', one), ["Kitchen"])
    check("and their power is summed", "200 W" in one, True)
    check("the relay ids are gone from the label", "relay:0" in one, False)
    check("both on reads as on",
          re.findall(r'class="cstate[^>]*>([^<]*)<', one), ["on"])

    mixed_state = dashboard.shelly_rows([{"host": "h9", "channels": [
        dict(two["channels"][0]), dict(two["channels"][1], on=False)]}],
        {"h9": "Kitchen"})
    check("half a circuit live is not flattened to 'on'",
          "1 of 2 on" in mixed_state, True)

    apart = dashboard.shelly_rows([two], {"h9": {"relay:0": "Kitchen left",
                                                 "relay:1": "Kitchen right"}})
    check("a dict label still keeps the channels apart",
          re.findall(r'class="cname">([^<]+)<', apart),
          ["Kitchen left", "Kitchen right"])

    summed = dashboard.render_report(dict(
        REAL, period="yesterday", label="Yesterday", kind="day",
        start=dt.date(2026, 9, 22), end=dt.date(2026, 9, 22),
        labels={"h9": "Kitchen"}, em={},
        plugs={("h9", "relay:0"): 2.5, ("h9", "relay:1"): 1.25},
        recording_since=None, daikin={"error": "none"},
        costs=dict(REAL["costs"], import_cost=8.38, export_income=14.00,
                   net=5.62, cheap_kwh=48.37, peak_kwh=20.85))).decode()
    tail = summed[summed.index("<h2>Circuits"):]
    check("the report page sums them too",
          re.findall(r'class="label">([^<]+)<', tail), ["Kitchen"])
    check("to the right total", "3.75 kWh" in tail, True)
    check("no chart still renders prose",
          "not enough" in dashboard.balance_block(None).lower(), True)
    check("the no-car case says why the car is missing",
          "outside that CT" in dashboard.balance_block(bal5), True)

    print("\nThe page is self-contained -- it has to work over an SSH tunnel")
    check("no external scripts", "<script" in html, False)
    check("no CDN references", "http://" in html.replace("http-equiv", ""), False)

    print("\nTomorrow's export prices get their own row")
    tom = [(f"20261028 {h:02d}:{m:02d}", 0.10 + (0.15 if (h, m) == (17, 30)
                                                 else 0.0))
           for h in range(24) for m in range(0, 60, 5)]
    today_series = {"SELL_TARIFF": [(f"20261027 {h:02d}:00", 0.12)
                                    for h in range(24)],
                    "BUY_TARIFF": [(f"20261027 {h:02d}:00", 0.28)
                                   for h in range(24)]}
    with_tom = dashboard.tariff_block(today_series, tomorrow=tom)
    check("the row appears when tomorrow is published",
          "Export tomorrow" in with_tom, True)
    check("it names the best half hour", "best at 17:30" in with_tom, True)
    check("and shows the best price", "25.00p" in with_tom, True)
    check("it names the day", "Wed 28" in with_tom, True)
    check("no row when tomorrow is not published",
          "tomorrow" in dashboard.tariff_block(today_series), False)

    print("\nA part-published tomorrow is not drawn")
    orig = dashboard.read_tariff_soc
    try:
        dashboard.read_tariff_soc = lambda day=None, ttl=None: {
            "SELL_TARIFF": tom[:100]}
        check("a series cut off at lunchtime shows nothing",
              dashboard.read_tomorrow_export(), [])
        dashboard.read_tariff_soc = lambda day=None, ttl=None: {
            "SELL_TARIFF": tom}
        check("a full day is passed through",
              len(dashboard.read_tomorrow_export()), len(tom))
        dashboard.read_tariff_soc = lambda day=None, ttl=None: {
            "error": "SigenCloudError"}
        check("an error shows nothing, not a crash",
              dashboard.read_tomorrow_export(), [])
    finally:
        dashboard.read_tariff_soc = orig

    print("\nSigen calls are spaced, and a 429 is retried once")
    import sigencloud

    class FakeClient:
        station_id = "S1"
        def __init__(self, script):
            self.script, self.calls = list(script), 0
        def ensure(self):
            pass
        def _call(self, method, path):
            self.calls += 1
            step = self.script.pop(0)
            if isinstance(step, Exception):
                raise step
            return step

    class Clock:
        now = 100.0
        slept = []
        def __call__(self):
            return self.now
        def sleep(self, seconds):
            self.slept.append(seconds)
            self.now += seconds

    def run(script, clock):
        fake = FakeClient(script)
        dashboard._sigen_client = fake
        dashboard._sigen_last_call[0] = clock.now
        try:
            return fake, dashboard.sigen_get(lambda c: "p/" + c.station_id,
                                             sleep=clock.sleep, clock=clock)
        finally:
            dashboard._sigen_client = None

    clk = Clock()
    fake, out = run([{"data": 1}], clk)
    check("a call right after another waits out the gap",
          round(sum(clk.slept), 2) == dashboard.SIGEN_MIN_GAP, True)
    clk = Clock(); clk.now = 200.0; clk.slept = []
    fake, out = run([sigencloud.SigenCloudError("HTTP 429: b'{\"code\":1}'"),
                     {"data": 2}], clk)
    check("a 429 is retried and the retry's answer returned",
          (fake.calls, out), (2, {"data": 2}))
    clk = Clock(); clk.slept = []
    try:
        run([sigencloud.SigenCloudError("HTTP 429: x")] * 2, clk)
        gave_up = False
    except sigencloud.SigenCloudError:
        gave_up = True
    check("two 429s in a row are raised, not retried forever", gave_up, True)
    clk = Clock(); clk.slept = []
    fake = None
    try:
        fake, _ = run([sigencloud.SigenCloudError("HTTP 401: x"),
                       {"data": 3}], clk)
    except sigencloud.SigenCloudError:
        pass
    check("other errors are not retried", fake is None, True)

    print("\nThe TV page works on a 2017 webOS browser")
    tv_flow = {"solar": 0.11, "load": 0.39, "battery": -9.1, "grid": 8.82,
               "soc": 30.1, "ev": 0.0, "heat_pump": 0.0, "solar_today": 9.89}
    tv_snap = {"at": dt.datetime(2026, 10, 22, 18, 5), "sigen": tv_flow,
               "shellys": [], "agent": {"log": "x", "holding": True},
               "heatpump": {"room": 21.4, "outdoor": 8, "heating": "on"}}
    tv = dashboard.render_tv(tv_snap).decode()
    check("no CSS variables (old Chromium has none)", "var(--" in tv, False)
    check("no CSS grid", "grid" in tv.lower().replace("grid import", ""), False)
    check("no script at all", "<script" in tv, False)
    check("it refreshes itself", 'http-equiv="refresh"' in tv, True)
    check("house load is shown", "0.39" in tv, True)
    check("the heating state is shown", "heating on" in tv, True)
    check("a held slot gets a banner", "Commanding a cheap slot" in tv, True)
    tv_down = dashboard.render_tv(
        {"at": dt.datetime(2026, 10, 22, 18, 5),
         "sigen": {"error": "TimeoutError: cloud"}, "shellys": [],
         "agent": {"log": "x"}}).decode()
    check("a dead cloud shows a notice, not a stack trace",
          "Sigen cloud unavailable" in tv_down, True)

    print("\nToday is the front page: live state and the day's totals together")
    labels = {"em": {"em1:1": "Lounge / bedroom", "em1:2": "Ana / Office AC",
                     "em1:0": "Hob & oven"}, "p": "Fridge"}
    shellys = [{"host": "em", "gen": 2, "channels": [
        {"id": "em1:0", "kind": "meter", "watts": 0.0},
        {"id": "em1:1", "kind": "meter", "watts": 300.0},
        {"id": "em1:2", "kind": "meter", "watts": 200.0}]},
        {"host": "p", "gen": 2, "channels": [
            {"id": "switch:0", "kind": "switch", "on": True, "watts": 40.0}]}]
    day_rep = {"period": "today", "label": "Today",
               "start": dt.date(2026, 12, 24), "end": dt.date(2026, 12, 24),
               "kind": "day", "labels": labels, "em": {},
               "plugs": {("em", "em1:0"): 1.0, ("em", "em1:1"): 0.4,
                         ("em", "em1:2"): 0.2, ("p", "switch:0"): 0.3},
               "sigen": {"TO_LOAD": 10.0},
               "daikin": {"climateControl": 2.0, "domesticHotWaterTank": 1.0},
               "zappi": {"total": 5.5, "grid": 5.0, "solar": 0.5},
               "costs": {"error": "not yet"}}
    real_env = dashboard.load_env
    try:
        dashboard.load_env = lambda: {}
        check("without the setting, only names with the word AC count",
              dashboard.hvac_names(labels), {"Ana / Office AC"})
        dashboard.load_env = lambda: {
            "DASHBOARD_HVAC_CIRCUITS": "Lounge / bedroom, Ana / Office AC"}
        hvac = dashboard.hvac_names(labels)
        check("the setting lists them by name", hvac,
              {"Lounge / bedroom", "Ana / Office AC"})
    finally:
        dashboard.load_env = real_env
    live = dashboard.live_circuits(shellys, labels)
    today_c = dashboard.report_circuits(day_rep)
    hc = dashboard.heating_cooling_block({}, live, today_c,
                                         day_rep["daikin"], hvac)
    check("heating & cooling totals heat pump + air-con for the day",
          "3.60 kWh" in hc, True)
    check("and its now total is the air-con alone, footnoted",
          "500 W" in hc and "Air-con only" in hc, True)
    circ = dashboard.shelly_rows(shellys, labels, today=today_c, skip=hvac)
    check("the air-con is not listed twice", "Lounge" in circ, False)
    check("circuits show now and today", "40 W" in circ and "0.30 kWh" in circ,
          True)
    now, today_u = dashboard.unaccounted({"load": 1.2}, shellys, day_rep)
    check("unaccounted now = house - every circuit, plugs included",
          round(now, 3), 0.66)
    check("unaccounted today also takes off the heat pump",
          round(today_u, 3), round(10.0 - 1.6 - 0.3 - 3.0, 3))
    check("no Sigen, no unaccounted figure",
          dashboard.unaccounted({"error": "x"}, shellys, None), (None, None))
    e = dashboard.CONVERTER_EFFICIENCY
    check("converter efficiency is sqrt(0.81 / 0.93), ~93.3% each way",
          round(e, 4), 0.9333)
    check("23 Dec: 55.20 in, 34.73 out -> ~6.27 kWh of conversion loss",
          round(dashboard.conversion_loss(55.20, 34.73), 2), 6.27)
    lrep = dict(day_rep, sigen=dict(day_rep["sigen"], TO_BATTERY=20.0,
                                    FROM_BATTERY=10.0))
    loss_now, loss_day = dashboard.battery_losses({"battery": -3.0}, lrep)
    check("discharging 3 kW loses (1 - e) x 3 now", round(loss_now, 4),
          round(3.0 * (1 - e), 4))
    check("charging 3 kW loses (1/e - 1) x 3 now",
          round(dashboard.battery_losses({"battery": 3.0}, None)[0], 4),
          round(3.0 * (1 / e - 1), 4))
    _n, lt = dashboard.unaccounted({"load": 1.2, "battery": -3.0}, shellys, lrep)
    check("unaccounted today takes the losses off as well",
          round(lt, 3), round(10.0 - 1.6 - 0.3 - 3.0 - loss_day, 3))
    check("no battery figure, no loss and no subtraction",
          dashboard.battery_losses({"load": 1.0}, day_rep), (None, None))
    page = dashboard.render({"at": dt.datetime(2026, 12, 24, 11, 0),
                             "sigen": {"error": "off"}, "shellys": shellys,
                             "labels": labels, "agent": {"log": "x"}},
                            (dt.datetime(2026, 12, 24, 10, 55), day_rep)
                            ).decode()
    check("the front page carries the day's car total", "5.50 kWh" in page,
          True)
    check("and says how old the day figures are", "as of 10:55" in page, True)
    check("the Today tab is the front page",
          '<a class="on" href="/">Today</a>' in page, True)
    waiting = dashboard.render({"at": dt.datetime(2026, 12, 24, 11, 0),
                                "sigen": {"error": "off"}, "shellys": [],
                                "agent": {"log": "x"}}).decode()
    check("before the first day report, it says it is working",
          "Working out today" in waiting, True)

    print("\nReport pages: Heating & cooling grouped, Unaccounted at the end")
    week = dict(day_rep, period="last7", label="Last 7 days", kind="days",
                start=dt.date(2026, 12, 18), end=dt.date(2026, 12, 24),
                recording_since=dt.datetime(2026, 10, 1, 9, 0),
                daikin={"climateControl": 14.0, "domesticHotWaterTank": 7.0,
                        "days": 7}, sigen={"TO_LOAD": 70.0})
    try:
        dashboard.load_env = lambda: {
            "DASHBOARD_HVAC_CIRCUITS": "Lounge / bedroom, Ana / Office AC"}
        rhtml = dashboard.render_report(week).decode()
        hc_part = rhtml.split("Heating &amp; cooling", 1)[1].split("<h2>", 1)[0]
        circ_part = rhtml.split("<h2>Circuits</h2>", 1)[1]
        ac_names = sorted(n for n in dashboard.report_circuits(week)
                          if n in {"Lounge / bedroom", "Ana / Office AC"})
        check("the air-con circuits sit under Heating & cooling",
              all(__import__("html").escape(n) in hc_part for n in ac_names) and bool(ac_names),
              True)
        check("and not again under Circuits",
              any(__import__("html").escape(n) in circ_part for n in ac_names), False)
        ac_sum = sum(v for n, v in dashboard.report_circuits(week).items()
                     if n in ac_names)
        check("with a total of heat pump + air-con",
              f"{14.0 + 7.0 + ac_sum:.2f} kWh" in hc_part, True)
        meters = sum(week["plugs"].values())
        check("Unaccounted closes the circuit list for the period",
              "Unaccounted" in circ_part
              and f"{70.0 - meters - 21.0:.2f} kWh" in circ_part, True)
        week_l = dict(week, sigen={"TO_LOAD": 70.0, "TO_BATTERY": 100.0,
                                   "FROM_BATTERY": 80.0})
        lhtml = dashboard.render_report(week_l).decode().split(
            "<h2>Circuits</h2>", 1)[1]
        wl = dashboard.conversion_loss(100.0, 80.0)
        check("report pages list the battery losses before Unaccounted",
              f"{wl:.2f} kWh" in lhtml
              and lhtml.index("Battery conversion losses") < lhtml.index("<b>Unaccounted"),
              True)
        check("and take them off Unaccounted",
              f"{70.0 - meters - 21.0 - wl:.2f} kWh" in lhtml, True)
        short = dict(week, daikin=dict(week["daikin"], days=5))
        check("a heat pump archive missing days gives a reason, not a number",
              dashboard.report_unaccounted(short),
              (None, "heat pump archived for 5 of 7 days"))
        late = dict(week, recording_since=dt.datetime(2026, 12, 20, 8, 0))
        check("so does meter history that starts mid-period",
              dashboard.report_unaccounted(late), (None, "meter history starts 20 Dec"))
        month = dict(week, kind="month", start=dt.date(2026, 11, 1),
                     end=dt.date(2026, 11, 30),
                     daikin={"climateControl": 60.0, "domesticHotWaterTank": 30.0,
                             "days": 1, "source": "monthly archive"})
        check("a whole month from the monthly archive counts as complete",
              dashboard.report_unaccounted(month)[1], None)
    finally:
        dashboard.load_env = real_env

    print("\nThe day report refreshes off the request path")
    started, clock = [], [dt.datetime(2026, 12, 24, 10, 0)]
    bg = dashboard._Background(600, lambda: {"n": len(started)},
                               clock=lambda: clock[0],
                               start=lambda fn: started.append(fn))
    check("the first get returns at once with nothing", bg.get(), None)
    check("and starts one refresh", len(started), 1)
    bg.get()
    check("a second get does not start another while busy", len(started), 1)
    started[0]()
    check("once done, the value is served",
          bg.get(), (dt.datetime(2026, 12, 24, 10, 0), {"n": 1}))
    clock[0] += dt.timedelta(minutes=11)
    check("a stale value is still served immediately",
          bg.get()[1], {"n": 1})
    check("while a refresh is started", len(started), 2)
    boom = dashboard._Background(600, lambda: 1 / 0,
                                 start=lambda fn: fn())
    check("a failing refresh serves nothing rather than raising",
          boom.get(), None)
    old_day = dashboard._Background(600, lambda: "x", valid=lambda v: False,
                                    start=lambda fn: fn())
    old_day.get()
    check("an invalid value (yesterday's report) is never served",
          old_day.get(), None)

    print("\n" + "=" * 70)
    if failures:
        print(f"{len(failures)} FAILED:")
        for f in failures:
            print(f"  - {f}")
        return 1
    print("All checks passed. It observes, and it cannot command anything.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
