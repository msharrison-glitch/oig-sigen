#!/usr/bin/env python3
"""
Local energy dashboard. READ-ONLY, and structurally incapable of control.

One page showing what the house is actually doing -- solar, battery, grid,
load, EV, heat pump, and whatever Shelly devices you point it at -- with the
IOG tariff overlaid. That last part is the reason it exists: neither the
mySigen app nor the Shelly app knows Intelligent Go exists, so neither can
tell you whether the power you are watching is costing 4.49p or 29.757p.

    python3 dashboard.py --serve --port 8099
    python3 dashboard.py --once            # print a snapshot and exit

THE RULE THAT SHAPES THIS FILE: it never opens a Modbus connection to the
plant. The protocol mandates >= 1000 ms between requests, so a second reader
competes directly with the agent that commands your battery -- and a browser
tab left open overnight would starve it. Plant state therefore comes from
`observe.log`, which the agent writes on every tick anyway. Zero contention,
zero extra load, and the dashboard shows exactly what the agent saw.

Where each number comes from:

  solar / load / battery / grid / EV / heat pump
        -> Sigen cloud, device/sigen/station/energyflow/async
           `thirdPvPower` is the AC-coupled SolarEdge; `pvPower` is the
           SigenStor's own MPPTs and reads 0 on a plant like this one.
           `loadPower` is MEASURED here, which matters: from Modbus alone
           the balance PV + grid - ESS = load has two unknowns and cannot
           be solved.
  agent state, slot history
        -> observe.log, parsed with heatreport's existing helpers
  per-circuit power
        -> Shelly devices over local HTTP, no cloud, no rate limit

Every source is optional. A dead Shelly, an expired cloud token or a missing
log degrades to "unavailable" on the page rather than a stack trace, because
a dashboard that fails closed is just a blank screen at the moment you wanted
to look at something.
"""

from __future__ import annotations

import argparse
import io
import json
import os
import re
import sys
import threading
import time
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from html import escape
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import heatreport
from config import load_env, log_files, ConfigError, state_path

# A Shelly with eco_mode on sleeps its wifi hard and takes a full 2 s to
# answer the first request -- measured on two Plus Plugs from the NAS. Five
# of those probed in parallel from a slow host pushed past a 4 s budget and
# reported perfectly healthy plugs as unreachable, so this is deliberately
# generous. One asleep device still cannot stall the page, because the probes
# run concurrently and the result is cached.
SHELLY_TIMEOUT = 8.0

# Eco mode means the FIRST request wakes the radio and may still time out.
# A single retry costs nothing when the device is awake and is the difference
# between "unreachable" and a reading when it is not.
SHELLY_RETRIES = 2

# The cloud call is the only one that leaves the network. A refresh-happy
# browser must not turn into a poll loop against someone else's API.
CACHE_SECONDS = 15.0

# The page refreshes itself; no JS, so this is the only way.
PAGE_REFRESH_SECONDS = 30

# One definition of the series colours, interpolated into BOTH pages, so the
# live view and the report pages cannot drift apart. Validated with the dataviz
# skill's scripts/validate_palette.js against BOTH surfaces -- a single mid-tone
# set rather than a light/dark pair, because there is then only one thing to
# keep right. The hue order below is the order `flow_rows` emits, so the pairs a
# reader actually compares are the adjacent ones the validator checks.
#
# What this replaced was a genuine accessibility fault, not a matter of taste:
#   grid #5aa8e8 vs battery #a98be0   dE 1.3 deuteranopia -- indistinguishable
#   circuit #5f8fa8 vs house #7f8c94  dE 4.5 NORMAL vision -- no label excuses
# and both pairs appear together in the flow rows. Now 6.2 and 21.4. A CVD
# figure in the 6-8 band is legal only alongside secondary encoding, which
# holds here: every bar sits beside its own text label, and the balance chart
# repeats every value in its key list.
#
# TWO KNOWING EXCEPTIONS, both under the validator's chroma floor. --house is
# deliberately neutral because it is the aggregate, the "everything else" slot;
# --circuit sits 4% under. Both are always direct-labelled, so identity is
# never carried by colour alone. Do not "fix" these by saturating them --
# re-run the validator first, because raising --house's chroma is what drove
# the old dE 4.5 collision with --circuit.
SERIES_COLOURS = ("--solar:#bb8726; --house:#566370; --batt:#cf4c95; "
                  "--grid:#3f86cf; --ev:#4f9e33; --heat:#8f62c9; "
                  "--circuit:#1f918a;")

# The report is expensive (a Zappi call per day) and changes slowly.
REPORT_CACHE_SECONDS = 600.0

DEFAULT_LOG = "observe.log"

# Lifetime counters, written down so they can be differenced later. Nothing
# else records the plugs; see record_shellys().
SHELLY_HISTORY_FILE = ".shelly-history.jsonl"


# --------------------------------------------------------------------------
# sources
# --------------------------------------------------------------------------

# Sigen refuses a login within a second of another (code 2028), and each
# page load used to build one client per reader and log them all in at the
# same instant -- so one always lost, and for the tariff series it was always
# the same one. One shared client logs in once, under a lock; its token lasts
# about a day and _call re-authenticates on expiry.
_sigen_lock = threading.Lock()
_sigen_client = None


def shared_sigen_client():
    """A logged-in Sigen cloud client, shared by every reader in this process."""
    global _sigen_client
    import sigencloud
    # Off-switch, read from .env so it survives a reboot. Added 2026-12-24
    # when Sigen began demanding an emailed code for password sign-ins and
    # refused a re-login with 2005 "sent too frequently". Normally unneeded
    # now: all processes share sigencloud's saved session, renewed by refresh
    # token (see `sigencloud.py --verify`). Kept for a future lockout, since
    # the AGENT needs the account far more than this page does.
    from config import load_env
    if (load_env().get("DASHBOARD_SIGEN_CLOUD") or "").lower() == "off":
        raise sigencloud.SigenCloudError(
            "Sigen cloud disabled for the dashboard (DASHBOARD_SIGEN_CLOUD=off)")
    with _sigen_lock:
        if _sigen_client is None:
            _sigen_client = sigencloud.client_from_env()
        _sigen_client.ensure()
        return _sigen_client


SIGEN_MIN_GAP = 1.1          # seconds between calls; see sigen_get
SIGEN_RETRY_WAIT = 1.6
_sigen_gate = threading.Lock()
_sigen_last_call = [0.0]


def sigen_get(path_for, sleep=time.sleep, clock=time.monotonic) -> dict:
    """One GET against the Sigen cloud, spaced and retried.

    Sigen answers HTTP 429 (`{"code":1}`) and occasionally 502 when two calls
    arrive within about a second of each other, and the page makes the flow
    call and the tariff call together on every refresh -- so the export
    price dropped out of the page on roughly every other load. Calls are
    therefore made one at a time, at least SIGEN_MIN_GAP apart, and a 429 or
    502 is retried once after a pause.

    `path_for` takes the client, because the station id is on it.
    """
    import sigencloud
    client = shared_sigen_client()
    with _sigen_gate:
        for attempt in (1, 2):
            wait = SIGEN_MIN_GAP - (clock() - _sigen_last_call[0])
            if wait > 0:
                sleep(wait)
            try:
                return client._call("GET", path_for(client))
            except sigencloud.SigenCloudError as exc:
                if attempt == 2 or not str(exc).startswith(
                        ("HTTP 429", "HTTP 502", "HTTP 503")):
                    raise
                sleep(SIGEN_RETRY_WAIT)
            finally:
                _sigen_last_call[0] = clock()


SIGEN_TTL = timedelta(seconds=20)
TOMORROW_MIN_POINTS = 264        # of 288 five-minute points; 276 seen live
_sigen_cache: dict = {}          # key -> (when, value)


def _cached(key, fn, ttl=SIGEN_TTL, now=None):
    """fn()'s result, reused for ttl. FAILURES ARE CACHED TOO: an error is a
    result here, and re-asking an unhappy cloud on every page load is how a
    refreshing tab hammers an API that already rate-limits us."""
    now = now or datetime.now()
    with _sigen_lock:
        hit = _sigen_cache.get(key)
        if hit and now - hit[0] < ttl:
            return hit[1]
    value = fn()
    with _sigen_lock:
        _sigen_cache[key] = (now, value)
    return value


def read_sigen() -> dict:
    """Live flow from the Sigen cloud, cached 20 s. Never raises."""
    return _cached("flow", _read_sigen)


def _read_sigen() -> dict:
    try:
        data = sigen_get(lambda c: (
            f"device/sigen/station/energyflow/async"
            f"?id={c.station_id}&refreshFlag=false")).get("data") or {}
    except Exception as exc:                      # noqa: BLE001 - deliberate
        return {"error": f"{type(exc).__name__}: {exc}"}

    def num(key):
        value = data.get(key)
        return float(value) if isinstance(value, (int, float)) else None

    return {
        # thirdPvPower is the SolarEdge; pvPower is the SigenStor's MPPTs.
        # Sum them so this works on either wiring without a config flag.
        "solar": (num("thirdPvPower") or 0.0) + (num("pvPower") or 0.0),
        "solar_mppt": num("pvPower"),
        "solar_third": num("thirdPvPower"),
        "load": num("loadPower"),
        "battery": num("batteryPower"),       # negative = discharging
        "grid": num("buySellPower"),          # positive = exporting
        "soc": num("batterySoc"),
        "ev": num("evPower"),
        "heat_pump": num("heatPumpPower"),
        "solar_today": num("pvDayNrg"),
        "on_grid": data.get("onGrid"),
    }


# The car is polled straight from myenergi, not taken from the agent's log:
# the agent asks the Zappi only while it is waiting to confirm a slot, and
# stops once confirmed, so the log has nothing live to offer most of the time.
# Sigen's own evPower is no use either -- it reads 0 on this plant, because
# the charger is not registered with the Sigen gateway.
ZAPPI_TTL = timedelta(seconds=20)
_zappi_cache = {"at": None, "value": {}}
_zappi_lock = threading.Lock()


def read_zappi(status_fn=None, ttl=ZAPPI_TTL) -> dict:
    """The car charger, READ-ONLY. Never raises.

    Cached briefly: the page refreshes every 30 s and several people may have
    it open, and myenergi's API is a third party's, not ours to hammer. An
    unreachable charger degrades to an error line, exactly as a Shelly does.
    """
    now = datetime.now()
    with _zappi_lock:
        if _zappi_cache["at"] and now - _zappi_cache["at"] < ttl:
            return _zappi_cache["value"]
    try:
        if status_fn is None:
            import zappi
            status_fn = zappi.client_from_env().status
        state = status_fn()
        if state is None:
            out = {"error": "no Zappi on the account"}
        else:
            out = {
                "power_kw": state.get("power_kw"),
                "charging": bool(state.get("charging")),
                "status": state.get("status"),
                "mode": state.get("mode"),
                "plug": state.get("plug"),
                "added_kwh": state.get("added_kwh"),
            }
    except ConfigError:
        out = {}                        # not configured: the car is not shown
    except Exception as exc:                      # noqa: BLE001
        out = {"error": f"{type(exc).__name__}"}
    with _zappi_lock:
        _zappi_cache["at"], _zappi_cache["value"] = now, out
    return out


HEATPUMP_FILE = ".daikin-history.jsonl"
# The snapshot task runs at most every ~29 minutes, to stay inside Daikin's
# 200-requests-a-day budget, so a reading up to half an hour old is NORMAL.
# Past an hour something has stopped and the page should say so rather than
# present a stale temperature as the current one.
HEATPUMP_STALE = timedelta(hours=1)


def read_heatpump(path=None) -> dict:
    """Temperatures from the heat pump snapshot file. Never raises.

    Reads what daikin.py --snapshot already wrote; makes NO API call. The
    budget is 200 requests a day and the token lives on the host that polls,
    so the dashboard stays a reader of the record, not a second client.
    """
    path = path or str(state_path(HEATPUMP_FILE))
    try:
        with io.open(path, "rb") as handle:       # last line, cheaply
            handle.seek(0, os.SEEK_END)
            size = handle.tell()
            handle.seek(max(0, size - 8192))
            last = handle.read().decode("utf-8", "replace").strip().splitlines()
        record = json.loads(last[-1])
    except (OSError, ValueError, IndexError):
        return {}
    points = record.get("points") or {}
    climate = (points.get("climateControl") or {})
    tank = (points.get("domesticHotWaterTank") or {})
    sensed = climate.get("sensors") or {}
    out = {
        "room": sensed.get("roomTemperature"),
        "outdoor": sensed.get("outdoorTemperature"),
        "water": sensed.get("leavingWaterTemperature"),
        "tank": (tank.get("sensors") or {}).get("tankTemperature"),
        "heating": climate.get("onOffMode"),
        "water_on": tank.get("onOffMode"),
    }
    try:
        out["at"] = heatreport.parse_time(record["fetched_at"])
    except (KeyError, ValueError):
        return out
    out["stale"] = (datetime.now() - out["at"]) > HEATPUMP_STALE
    return out


# A Shelly that does not answer costs the full timeout on EVERY page load,
# and the page waits for the slowest source -- one dead plug made the whole
# dashboard take 6 s. Remember a failure briefly and skip the host meanwhile.
SHELLY_DOWN_TTL = 60.0
_shelly_down: dict = {}          # host -> (monotonic time, error name)


def read_shelly(host: str, now=None) -> dict:
    """One Shelly, whatever generation. Never raises."""
    out = {"host": host, "name": None, "gen": None, "channels": []}
    clock = time.monotonic() if now is None else now
    failed = _shelly_down.get(host)
    if failed and clock - failed[0] < SHELLY_DOWN_TTL:
        out["error"] = failed[1]
        return out

    def get(path):
        url = f"http://{host}{path}"
        last = None
        for attempt in range(SHELLY_RETRIES):
            try:
                with urllib.request.urlopen(
                        url, timeout=SHELLY_TIMEOUT) as response:
                    return json.loads(response.read())
            except Exception as exc:              # noqa: BLE001
                last = exc
                # The first request is what wakes an eco-mode radio; by the
                # second it is usually listening. No backoff: the delay is
                # the device waking, not congestion.
        raise last

    try:
        info = get("/shelly")
    except Exception as exc:                      # noqa: BLE001
        out["error"] = f"{type(exc).__name__}"
        _shelly_down[host] = (clock, out["error"])
        return out
    _shelly_down.pop(host, None)

    out["gen"] = info.get("gen", 1)
    out["model"] = info.get("model") or info.get("type")
    out["name"] = info.get("name")

    try:
        if out["gen"] >= 2:
            status = get("/rpc/Shelly.GetStatus")
            if not out["name"]:
                config = get("/rpc/Shelly.GetConfig")
                out["name"] = ((config.get("sys") or {})
                               .get("device") or {}).get("name")
            for key in sorted(status):
                node = status[key]
                if not isinstance(node, dict):
                    continue
                if key.startswith("switch:"):
                    out["channels"].append({
                        "id": key, "kind": "switch",
                        "on": node.get("output"),
                        "watts": node.get("apower"),
                        # aenergy.total is WATT-hours on Gen2, so this is a
                        # division not a rename. Stored raw it made a fridge
                        # look like it drew 3 kW.
                        "kwh": ((node.get("aenergy") or {}).get("total") or 0)
                               / 1000.0,
                    })
                elif key.startswith("em1:"):
                    # The matching em1data:N node carries the LIFETIME
                    # counter, in the same response. That matters: walking
                    # the device's minute history costs ~46 calls per channel
                    # per day at 31 records a call, which took 150 s for a
                    # single day and was hopeless for a month. Differencing
                    # the counter, exactly as the plugs must be handled,
                    # turns the whole report into one fast call.
                    meta = status.get("em1data:" + key.split(":", 1)[1]) or {}
                    out["channels"].append({
                        "id": key, "kind": "meter",
                        "watts": node.get("act_power"),
                        "volts": node.get("voltage"),
                        "kwh": (meta.get("total_act_energy") or 0) / 1000.0,
                    })
        else:
            status = get("/status")
            settings = get("/settings")
            out["name"] = settings.get("name")
            relays = status.get("relays") or []
            meters = status.get("meters") or []
            for i, relay in enumerate(relays):
                meter = meters[i] if i < len(meters) else {}
                out["channels"].append({
                    "id": f"relay:{i}", "kind": "switch",
                    "on": relay.get("ison"),
                    "watts": meter.get("power"),
                    # Gen1 counts watt-minutes.
                    "kwh": (meter.get("total") or 0) / 60000.0,
                })
    except Exception as exc:                      # noqa: BLE001
        out["error"] = f"{type(exc).__name__}"
    return out


AGENT_STATE_FILE = ".agent-state.json"


def read_agent_state(path=None) -> dict:
    """This tick's plant reading, published by the agent itself.

    Fresher and structured, where the log gives a formatted line up to five
    minutes old. Still not a Modbus connection: the agent writes what it
    already read, so this costs no extra traffic on a link that mandates
    >=1s between requests and is shared with the thing commanding the
    battery.
    """
    try:
        raw = json.loads(io.open(path or str(state_path(AGENT_STATE_FILE)),
                                 encoding="utf-8").read())
    except (OSError, ValueError):
        return {}
    try:
        raw["_t"] = datetime.fromisoformat(raw["local"])
    except (KeyError, ValueError):
        return {}
    return raw


# How old the agent's evidence may be before the price card stops trusting
# it. Inside a slot the agent ticks every ~30 s, so five minutes of silence
# means something is wrong -- and a dead agent must not leave the card
# claiming cheap electricity.
BONUS_FRESH = timedelta(minutes=5)

# What the agent logs, in the tick it decides, while a dispatch slot is live:
# charging it, sitting it out because the battery is at target, or waiting
# for the car.
LIVE_SLOT = ("cheap now [dispatch]", "inside a cheap slot", "waiting: slot")


def bonus_status(lines, state=None, now=None):
    """Is the house on the off-peak rate because of a bonus slot, right now?

    Sigen's BUY_TARIFF cannot say: it knows only the static 23:30-05:30
    schedule, so it prices a bonus slot at peak. The agent knows, and this
    reads its verdict rather than asking Octopus or the Zappi again.

      "charging"     the agent holds a confirmed slot now
      "confirmed"    a slot is live and the car was seen drawing during this
                     dispatch -- even if the agent has since stopped charging
                     because the battery reached its target
      "unconfirmed"  a slot is planned but the car has not been seen drawing,
                     so it may never complete and would bill at PEAK
      None           no live slot, or the evidence is stale

    Confirmation counts from anywhere in the current dispatch window, not
    only the latest tick, because the agent stops asking the Zappi once a
    slot is confirmed and never asks while the battery is at target.
    """
    now = now or datetime.now()
    if (state and state.get("_t") and now - state["_t"] <= BONUS_FRESH
            and (state.get("cloud_held") or state.get("lease_held"))):
        return "charging"

    # The latest COMPLETE tick: its summary line, and the lines before it back
    # to the previous summary. Lines after it belong to a tick in progress.
    tick_at, live = None, False
    for raw in reversed(lines[-300:]):
        found = heatreport.LOG_LINE.match(raw)
        if not found:
            continue
        rest = found.group(2)
        if rest.startswith("SOC "):
            if tick_at is not None:
                break
            tick_at = heatreport.parse_time(found.group(1))
        elif tick_at is not None and rest.startswith(LIVE_SLOT):
            live = True
    if not live or tick_at is None or now - tick_at > BONUS_FRESH:
        return None

    window = next((w for w in dispatch_coverage(lines)
                   if w[0] <= now < w[1]), None)
    if window is not None:
        for raw in reversed(lines):
            found = heatreport.LOG_LINE.match(raw)
            if not found:
                continue
            when = heatreport.parse_time(found.group(1))
            if when < window[0]:
                break
            if found.group(2).startswith("DISPATCH ACTIVE") and when <= now:
                return "confirmed"
    return "unconfirmed"


# "SCHEDULE + added   20:30 -> 23:30 [dispatch]" and the WITHDRAWN twin.
SCHEDULE_EVENT = re.compile(
    r"^SCHEDULE\s+(\+ added|- WITHDRAWN)\s+"
    r"(\d{2}):(\d{2})\s*->\s*(\d{2}):(\d{2})")


# How far a slot's start may trail its log line before it is next day's.
# See the reasoning in dispatch_coverage.
NEXT_DAY_GAP = timedelta(hours=2)


def dispatch_coverage(lines) -> list:
    """When a dispatch was actually in force, from the agent's log.

    A dispatch does NOT run to the end it was published with. Octopus
    withdraws it when the car finishes: on 2026-09-15 the 20:30->23:30 slot
    was withdrawn at 21:05:51, so the cheap period was 20:00-21:05 and not
    the three and a half hours the schedule lines imply. Taking the published
    end would paint two and a half hours of peak import as off-peak.

    So a slot runs from its start to whichever comes first: its published end
    or the moment it was withdrawn. Overlapping spans are merged, which is
    what makes a re-plan (20:00 withdrawn, 20:30 added) one continuous
    period rather than two.

    Starts are snapped back to the half hour for the same reason costs.py
    does it: Octopus dispatches are half-hour aligned, but the agent logs a
    slot TRIMMED TO NOW when it first sees one, so "20:47 -> 23:30" is
    really the 20:30 half hour.
    """
    spans, live = [], {}
    for raw in lines:
        if "SCHEDULE" not in raw:         # cheap reject before any regex
            continue
        found = heatreport.LOG_LINE.match(raw)
        if not found:
            continue
        event = SCHEDULE_EVENT.match(found.group(2))
        if not event:
            continue
        when = heatreport.parse_time(found.group(1))
        kind, sh, sm, eh, em = event.groups()
        start = when.replace(hour=int(sh), minute=int(sm), second=0,
                             microsecond=0)
        # A slot logged LONG after its own clock time belongs to TOMORROW.
        # Octopus publishes the next morning's dispatches late the previous
        # evening, so "+ added 08:00 -> 08:30" at 19:25 is 08:00 tomorrow --
        # dating it to today puts a block thirteen hours in the past and
        # paints a period that never happened.
        #
        # A start may legitimately PRECEDE its log line, but only by about an
        # hour: the agent logs a slot TRIMMED TO NOW when it first meets one
        # mid-slot (up to 30 min in) and the snap-back below moves the start
        # up to 29 min earlier again. Two hours clears that with margin and
        # is far short of the gaps a next-day slot produces.
        if when - start > NEXT_DAY_GAP:
            start += timedelta(days=1)
        end = start.replace(hour=int(eh), minute=int(em))
        if end <= start:                          # crosses midnight
            end += timedelta(days=1)
        start = start.replace(minute=0 if start.minute < 30 else 30)
        key = (start, end)
        if kind == "+ added":
            live.setdefault(key, when)
        elif key in live:
            spans.append((start, min(end, when)))  # withdrawn: ends HERE
            del live[key]
    for (start, end) in live:                     # never withdrawn: full span
        spans.append((start, end))
    spans.sort()
    merged = []
    for start, end in spans:
        if merged and start <= merged[-1][1]:
            merged[-1][1] = max(merged[-1][1], end)
        else:
            merged.append([start, end])
    return [(a, b) for a, b in merged if b > a]


def confirmed_bonus_windows(lines, now=None) -> list:
    """Dispatch periods in which the car was actually seen drawing.

    Only DISPATCH ACTIVE counts: without a confirmation gate the agent
    charges on the plan alone, and a plan that never completes bills at peak
    -- so a period with no confirmation is left priced at peak.

    Trimmed at now. A live slot runs into the future and Octopus can still
    withdraw the rest of it, so nothing ahead of the clock is claimed.
    """
    now = now or datetime.now()
    active = [heatreport.parse_time(m.group(1))
              for m in (heatreport.LOG_LINE.match(raw) for raw in lines
                        if "DISPATCH ACTIVE" in raw)
              if m and m.group(2).startswith("DISPATCH ACTIVE")]
    spans = [(start, min(end, now))
             for start, end in dispatch_coverage(lines)
             if any(start <= when < end for when in active)]
    return [(a, b) for a, b in spans if b > a]


# The guaranteed IOG off-peak window, local time. octopus.OFF_PEAK_START and
# OFF_PEAK_END are the source of truth; repeated rather than imported because
# this page deliberately imports nothing that holds a credential or can
# command the plant, and two fixed tariff times will not drift.
GUARANTEED_START = (23, 30)
GUARANTEED_END = (5, 30)


def guaranteed_spans(day) -> list:
    """The 23:30-05:30 window as it falls inside one local day.

    Two pieces on any ordinary day: the tail of last night up to 05:30, and
    tonight's from 23:30 to midnight.
    """
    midnight = datetime.combine(day, datetime.min.time())
    return [(midnight,
             midnight + timedelta(hours=GUARANTEED_END[0],
                                  minutes=GUARANTEED_END[1])),
            (midnight + timedelta(hours=GUARANTEED_START[0],
                                  minutes=GUARANTEED_START[1]),
             midnight + timedelta(days=1))]


def subtract_spans(spans, cuts) -> list:
    """Everything in spans that no cut covers. Both are (start, end) lists."""
    out = []
    for start, end in spans:
        pieces = [(start, end)]
        for cut_a, cut_b in cuts:
            keep = []
            for a, b in pieces:
                if cut_b <= a or cut_a >= b:      # no overlap
                    keep.append((a, b))
                    continue
                if cut_a > a:
                    keep.append((a, cut_a))
                if cut_b < b:
                    keep.append((cut_b, b))
            pieces = keep
        out.extend(pieces)
    return [(a, b) for a, b in out if b > a]


def schedule_row(confirmed, covered, now=None, known=True) -> str:
    """The IOG schedule as one strip across today, 00:00 to 24:00.

    THREE states, and the distinction is the whole point. A planned dispatch
    is a forecast about the CAR, not a price guarantee -- IOG bills off-peak
    only for dispatches that actually ran -- so a slot the car has not
    confirmed is drawn hatched, not solid. Drawing the two the same way
    asserts a price this page does not know, and the bill may say 29.757p.

    Solid comes from confirmed_bonus_windows, which is also what re-prices
    the import line below it, so the strip and that line cannot disagree.
    """
    now = now or datetime.now()
    day = now.date()
    midnight = datetime.combine(day, datetime.min.time())
    tomorrow = midnight + timedelta(days=1)

    def clip(spans):
        out = []
        for a, b in spans:
            a, b = max(a, midnight), min(b, tomorrow)
            if b > a:
                out.append((a, b))
        return out

    cov = clip(covered)

    # confirmed_bonus_windows trims a live span at the moment it is COMPUTED,
    # and read_agent caches its result -- so by the time the page renders, the
    # trim can be minutes stale. Left alone, the row reads "pending" while the
    # car is drawing and the agent is holding: wrong in the one half hour this
    # exists for, and invisible to a test that builds its own fixture.
    #
    # A confirmation stands for as long as its dispatch does, so carry it
    # forward to now -- and never past it, because Octopus can still withdraw
    # the remainder and nothing ahead of the clock is ours to claim.
    def carry_forward(spans):
        out = []
        for a, b in spans:
            for cov_a, cov_b in cov:
                if cov_a <= a and b <= cov_b:
                    b = max(b, min(now, cov_b))
                    break
            out.append((a, b))
        return out

    conf = carry_forward(clip(confirmed))
    guar_all = clip(guaranteed_spans(day))
    guar = subtract_spans(guar_all, conf)
    # Hatched is what the schedule covers that is neither confirmed nor
    # already guaranteed cheap -- so nothing is drawn twice.
    plan = subtract_spans(cov, conf + guar_all)

    def seg(a, b, cls, what):
        left = (a - midnight).total_seconds() / 864.0
        width = (b - a).total_seconds() / 864.0
        return (f'<i class="seg {cls}" style="left:{left:.3f}%;'
                f'width:{width:.3f}%"><b>{a:%H:%M}&ndash;{b:%H:%M} '
                f'&middot; {escape(what)}</b></i>')

    parts = [seg(a, b, "s-guar", "guaranteed window") for a, b in guar]
    parts += [seg(a, b, "s-plan", "bonus planned -- cheap only if the car draws")
              for a, b in plan]
    parts += [seg(a, b, "s-conf", "bonus confirmed -- car drew") for a, b in conf]
    parts.append('<i class="nowline" style="left:'
                 f'{(now - midnight).total_seconds() / 864.0:.3f}%"></i>')

    def inside(spans, closed=False):
        return any(a <= now <= b if closed else a <= now < b
                   for a, b in spans)
    # A confirmed span is TRIMMED AT NOW by confirmed_bonus_windows -- the
    # live one always ends exactly here, because nothing ahead of the clock
    # is claimed. A half-open test therefore never finds now inside it, and
    # the row read "pending" while the agent was holding and the car drawing:
    # backwards, and wrong in precisely the half hour the row exists for.
    if inside(guar_all):
        state, tone = "cheap", "cheap"     # fixed by contract, needs no log
    elif not known:
        # No agent log: "no bonus slots" and "cannot see any" look the same
        # on the strip, and only one of them is true. Say which.
        state, tone = "unknown", "muted"
    elif inside(conf, closed=True):
        state, tone = "cheap", "cheap"
    elif inside(plan):
        state, tone = "pending", "muted"       # planned, car not yet drawing
    else:
        state, tone = "peak", "peak"

    return (
        '<div class="sparkrow">'
        '<div class="sname">IOG schedule'
        '<span class="srange">guaranteed &middot; bonus</span></div>'
        f'<div class="sline schedline">{"".join(parts)}</div>'
        f'<div class="snow g-{tone}">{state}</div>'
        '</div>')


def correct_buy_tariff(points, windows, off_peak_p):
    """Re-price the bonus slots Sigen's series shows at peak.

    Returns (points, corrected). Only ever moves a price DOWN to the off-peak
    rate, and only inside a confirmed window, so a wrong window cannot invent
    an expensive half hour.
    """
    if not windows or not points:
        return points, False
    off = off_peak_p / 100.0
    out, corrected = [], False
    for label, value in points:
        try:
            when = datetime.strptime(label, "%Y%m%d %H:%M")
        except (ValueError, TypeError):
            out.append((label, value))
            continue
        if (value is not None and value > off
                and any(a <= when < b for a, b in windows)):
            out.append((label, off))
            corrected = True
        else:
            out.append((label, value))
    return out, corrected


# Parsing the log is the most expensive thing the page does, so it is cached
# for less than one page refresh: several viewers, or a browser reloading
# hard, then cost one parse rather than one each.
AGENT_TTL = timedelta(seconds=20)
_agent_cache = {"at": None, "key": None, "value": None}
_agent_lock = threading.Lock()

# How much of the log the page needs. It shows the last six slots and today's
# dispatch periods; 9000 lines is over a week at the observed 600-1200 lines a
# day. The log itself grows forever, so without a bound the page gets slower
# every day it runs.
AGENT_TAIL_LINES = 9000
AGENT_TAIL_BYTES = 2_500_000


def tail_lines(path: str, max_bytes=AGENT_TAIL_BYTES, max_lines=AGENT_TAIL_LINES):
    """The last chunk of a file, as lines. Never reads the whole thing."""
    with io.open(path, "rb") as handle:
        handle.seek(0, os.SEEK_END)
        size = handle.tell()
        handle.seek(max(0, size - max_bytes))
        raw = handle.read().decode("utf-8", "replace")
    lines = raw.splitlines(True)
    if size > max_bytes and lines:
        lines = lines[1:]                 # first line is probably a fragment
    return lines[-max_lines:]


def read_agent(log_path: str, state_file=None) -> dict:
    """What the agent last saw and did. Parses, never polls.

    Slot history comes from the log because only the log has history. The
    CURRENT reading prefers the state file and falls back to the log line,
    so a dashboard pointed at an agent too old to publish one still works.
    """
    out = {"log": log_path}
    try:
        stat = os.stat(log_path)
        # The state file belongs in the key: without it a second call for a
        # different agent returns the first one's answer. The tests caught
        # exactly that.
        key = (log_path, state_file, stat.st_size, stat.st_mtime)
        now = datetime.now()
        with _agent_lock:
            if (_agent_cache["key"] == key and _agent_cache["at"]
                    and now - _agent_cache["at"] < AGENT_TTL):
                return _agent_cache["value"]
        # Only the tail: the log grows forever and the whole file is not
        # needed for six slots and today's dispatch periods. Spanning the
        # archives matters on the 1st of the month: the morning after a
        # rotation the live file holds minutes, and a page showing no slots
        # at all would look like an agent that had stopped.
        lines = []
        for path in reversed(log_files(log_path)):
            lines = tail_lines(path, max_lines=AGENT_TAIL_LINES
                               - len(lines)) + lines
            if len(lines) >= AGENT_TAIL_LINES:
                break
    except OSError as exc:
        out["error"] = f"{type(exc).__name__}"
        return out

    out["slots"] = heatreport.parse_slots(lines)[-6:]
    for raw in reversed(lines[-400:]):
        if "SOC " in raw and "grid " in raw:
            out["last_tick"] = raw.strip()
            try:
                out["last_seen"] = heatreport.parse_time(raw[:19])
            except Exception:                     # noqa: BLE001
                pass
            out["action"] = raw.rstrip().split("-> ")[-1] if "-> " in raw else None
            break
    holding = [s for s in out.get("slots", []) if not s.get("end")]
    out["holding"] = bool(holding)

    published = read_agent_state(state_file)
    if published:
        out["state"] = published
        out["last_seen"] = published["_t"]
        out["action"] = published.get("action") or out.get("action")
        # The agent knows what it is holding; the log only implies it from an
        # unclosed slot, which is why parse_slots truncating on schedule churn
        # once made the two disagree on the same page.
        out["holding"] = bool(published.get("cloud_held")
                              or published.get("lease_held")) or out["holding"]
        out["source"] = "state file"
    else:
        out["source"] = "log"
    try:
        out["bonus"] = bonus_status(lines, published)
        out["bonus_windows"] = confirmed_bonus_windows(lines)
        out["covered_windows"] = dispatch_coverage(lines)
    except Exception:                             # noqa: BLE001
        out["bonus"] = None           # unknown: the card falls back to Sigen
        out["bonus_windows"] = []
        out["covered_windows"] = []
        out["windows_known"] = False
    with _agent_lock:
        _agent_cache.update(at=now, key=key, value=out)
    return out


def record_shellys(shelly_hosts, path=None) -> tuple:
    """Append one reading per channel, so the plugs get a history at all.

    THE REASON THIS EXISTS: a Shelly plug keeps a lifetime kWh counter and
    nothing else. There is no yesterday on the device, no last week, no last
    month -- ask it what it used on Tuesday and it cannot tell you, and never
    could. The Pro 3EM is the exception; it stores two months at one-minute
    resolution, which is why it needs none of this.

    So consumption per period has to be reconstructed by DIFFERENCING this
    counter between two readings, which means somebody has to write the
    readings down. Nothing else will. Every hour this does not run is an hour
    that cannot be recovered later, which is the same argument that put the
    Daikin monthly figures in a file.

    Cheap by construction: one line per channel per run, appended, no
    rewrite. Run it from cron or DSM Task Scheduler every few minutes.
    """
    path = path or str(state_path(SHELLY_HISTORY_FILE))
    now = datetime.now()
    written = 0
    with ThreadPoolExecutor(max_workers=8) as pool:
        devices = list(pool.map(read_shelly, shelly_hosts))
    with io.open(path, "a", encoding="utf-8") as handle:
        for device in devices:
            if device.get("error"):
                continue
            for channel in device["channels"]:
                # kwh is the lifetime counter; watts is only useful as a
                # sanity check when reading the file back.
                if channel.get("kwh") is None:
                    continue
                handle.write(json.dumps({
                    "at": now.isoformat(timespec="seconds"),
                    "host": device["host"],
                    "channel": channel["id"],
                    "kwh": channel["kwh"],
                    "watts": channel.get("watts"),
                }, sort_keys=True) + "\n")
                written += 1
    return path, written, len(devices)


# The history file only ever grows (record_shellys appends), and it reached
# 70,000 rows / 8 MB -- which took ~11 s to parse on the NAS, on every cold
# report page. So it is read ONCE and then only its new tail is parsed.
# Keyed by path; `head` guards against the file having been replaced rather
# than appended to, which a size check alone would miss.
_hist_cache: dict = {}
_hist_lock = threading.Lock()
_HEAD_BYTES = 64


def load_shelly_history(path=None) -> list:
    path = path or str(state_path(SHELLY_HISTORY_FILE))
    with _hist_lock:
        try:
            size = os.path.getsize(path)
            with open(path, "rb") as handle:
                head = handle.read(_HEAD_BYTES)
        except OSError:
            _hist_cache.pop(path, None)
            return []
        c = _hist_cache.get(path)
        if (c is None or size < c["offset"]
                or head[:len(c["head"])] != c["head"]):
            c = {"offset": 0, "head": head, "rows": []}
        if size > c["offset"]:
            with open(path, "rb") as handle:
                handle.seek(c["offset"])
                data = handle.read(size - c["offset"])
            # Whole lines only: the recorder may be mid-write, and a torn
            # last line must be picked up next time, not parsed half-formed.
            data = data[:data.rfind(b"\n") + 1]
            rows = c["rows"]
            ordered = True
            for line in data.decode("utf-8", "replace").splitlines():
                line = line.strip()
                if not line:
                    continue
                try:
                    row = json.loads(line)
                    row["_t"] = datetime.fromisoformat(row["at"])
                except (ValueError, KeyError):
                    continue
                if rows and row["_t"] < rows[-1]["_t"]:
                    ordered = False
                rows.append(row)
            if not ordered:
                rows.sort(key=lambda r: r["_t"])
            c["offset"] += len(data)
        _hist_cache[path] = c
        return list(c["rows"])


def shelly_usage(history, start, end) -> dict:
    """kWh per channel between two instants, by differencing the counter.

    Returns {(host, channel): kwh}. A counter that goes BACKWARDS means the
    device was reset or replaced, and the correct answer then is "we do not
    know", not a negative number or a huge positive one -- so that channel is
    dropped rather than guessed at.
    """
    per = {}
    for row in history:
        if start <= row["_t"] <= end:
            per.setdefault((row["host"], row["channel"]), []).append(row["kwh"])
    out = {}
    for key, values in per.items():
        if len(values) < 2:
            continue                       # nothing to difference yet
        delta = values[-1] - values[0]
        if delta < 0:
            continue                       # counter reset; unknowable
        out[key] = delta
    return out


def load_labels(path: str) -> dict:
    """Friendly names for devices and channels.

    Needed because the Shelly APP stores the name you set in Shelly Cloud,
    not on the device -- `sys.device.name` reads null over the LAN. It is also
    the only way to name a Pro 3EM's three clamps, which sit on three
    unrelated circuits behind one device name.
    """
    try:
        return json.loads(io.open(path, encoding="utf-8").read())
    except (OSError, ValueError):
        return {}


def label_for(device: dict, channel_id: str, labels: dict) -> str:
    """Config wins, then the device's own name, then the model, then the IP."""
    entry = labels.get(device["host"])
    if isinstance(entry, dict):
        named = entry.get(channel_id)
        if named:
            return named
    elif isinstance(entry, str) and entry:
        return entry
    return (device.get("name") or device.get("model") or device["host"])


def read_tariff_soc(day: str | None = None, ttl=SIGEN_TTL) -> dict:
    day = day or datetime.now().strftime("%Y%m%d")
    return _cached(("tariff", day), lambda: _read_tariff_soc(day), ttl=ttl)


TOMORROW_TTL = timedelta(minutes=5)


def read_tomorrow_export() -> list:
    """Tomorrow's Agile Outgoing prices as (label, value) points, or [].

    Octopus publishes them around 4pm, so before then the series is absent
    or partial -- and a partial day is not shown, because a line that stops
    at lunchtime reads as "the price falls to nothing". Cached longer than
    the live reads: published prices do not move, and every extra Sigen call
    is spaced a second apart.
    """
    day = (datetime.now() + timedelta(days=1)).strftime("%Y%m%d")
    series = read_tariff_soc(day, ttl=TOMORROW_TTL)
    points = [] if series.get("error") else (series.get("SELL_TARIFF") or [])
    return points if len(points) >= TOMORROW_MIN_POINTS else []


def _read_tariff_soc(day: str) -> dict:
    """Today's price and SOC, five-minute resolution, from the Sigen cloud.

    This is the series the whole project is about: BUY_TARIFF shows the IOG
    bonus slots as the plant itself sees them, so plotting SOC against it
    answers "did we actually charge when it was cheap" from one source.
    """
    day = day or datetime.now().strftime("%Y%m%d")
    try:
        data = sigen_get(lambda c: (
            f"data-process/sigen/station/statistics/tariff-soc/day"
            f"?stationId={c.station_id}&dt={day}&needPrediction=false"
        )).get("data") or {}
    except Exception as exc:                      # noqa: BLE001
        return {"error": f"{type(exc).__name__}"}

    out = {}
    for series in data.get("dataSeries") or []:
        name = series.get("id")
        if name == "VIRTUAL_BATTERY_SOC":
            continue                               # constant 50 here; noise
        points = [(p.get("time"), p.get("value"))
                  for p in (series.get("points") or [])
                  if p.get("value") is not None]
        if points:
            out[name] = points
    return out


def snapshot(shelly_hosts, log_path, labels=None, history=False) -> dict:
    """Everything, gathered in parallel so the slowest source sets the pace."""
    result = {"at": datetime.now(), "labels": labels or {}}
    with ThreadPoolExecutor(max_workers=10) as pool:
        sigen = pool.submit(read_sigen)
        agent = pool.submit(read_agent, log_path)
        zappi = pool.submit(read_zappi)
        heatpump = pool.submit(read_heatpump)
        tariff = pool.submit(read_tariff_soc) if history else None
        tomorrow = pool.submit(read_tomorrow_export) if history else None
        shellys = [pool.submit(read_shelly, h) for h in shelly_hosts]
        result["sigen"] = sigen.result()
        result["agent"] = agent.result()
        result["zappi"] = zappi.result()
        result["heatpump"] = heatpump.result()
        result["shellys"] = [f.result() for f in shellys]
        result["tariff_soc"] = tariff.result() if tariff else {}
        result["tomorrow_export"] = tomorrow.result() if tomorrow else []
    # The same .env rate costs.py prices with, so the card and the money
    # figures cannot disagree about what off-peak costs.
    import costs
    result["off_peak_p"] = costs.rates_from_env()[0]
    return result


# --------------------------------------------------------------------------
# rendering
# --------------------------------------------------------------------------

def kw(value, dp=2):
    if value is None:
        return "&mdash;"
    return f"{value:.{dp}f} kW"


# A CT clamp reads a little either side of zero when nothing is drawing.
# Showing "-1 W" makes an idle circuit look like a fault.
WATT_NOISE_FLOOR = 3.0


def watts(value):
    if value is None:
        return "&mdash;"
    if abs(value) < WATT_NOISE_FLOOR:
        return "0 W"
    return f"{value:.0f} W"


def bar(value, peak, tone) -> str:
    """A proportional bar. Pure CSS, because a chart library is a CDN away
    and this page has to render over an SSH tunnel with nothing installed."""
    if not value or not peak or peak <= 0:
        return '<div class="bar"></div>'
    width = max(1.5, min(100.0, abs(value) / peak * 100.0))
    return (f'<div class="bar"><i style="width:{width:.1f}%" '
            f'class="t-{tone}"></i></div>')


def metered_circuits(shellys) -> float:
    """Live watts across every Shelly we read -- Pro 3EM circuits and plugs
    -- in kW.

    CORRECTED 2026-12-24: this used to count the Pro 3EM channels only, on the
    belief that the plugs sat downstream of a circuit it meters and would
    count twice. They do not: the Pro 3EM meters Hob & oven and the two
    air-con circuits, and the plugs (fridge, air fryer, washer, kitchen) are
    on none of those. If a plug is ever placed on a metered circuit this
    double counts, so keep the two sets apart. A floor on house load, never a
    total.
    """
    total = 0.0
    seen = False
    for device in shellys or []:
        if device.get("error"):
            continue
        for channel in device.get("channels") or []:
            if channel.get("watts") is not None:
                total += channel["watts"]
                seen = True
    return total / 1000.0 if seen else None


def flow_rows(sigen: dict, zappi=None, shellys=None) -> str:
    """The four quantities that make up the house's energy balance.

    Shown as proportional bars against the largest of them, because the point
    is the RELATIONSHIP -- 11 kW into the battery while the house uses 0.5 --
    and four numbers in a column do not show that.
    """
    if sigen.get("error"):
        return (f'<p class="empty">Sigen cloud unavailable &mdash; '
                f'{escape(sigen["error"])}</p>')
    battery, grid = sigen.get("battery"), sigen.get("grid")
    rows = [
        ("Solar", sigen.get("solar"), "solar",
         "generating" if (sigen.get("solar") or 0) > 0.01 else "dark"),
        # The Sigen's load figure is DERIVED -- solar minus battery minus grid
        # -- so the inverter's own conversion losses are inside it. The
        # bracket is what the circuit meters actually see, and the gap between
        # the two is losses plus whatever circuits are not metered.
        ("House", sigen.get("load"), "house",
         (lambda m: f"({m:.2f} kW metered)" if m is not None else "")(
             metered_circuits(shellys))),
        ("Battery", abs(battery) if battery is not None else None, "batt",
         "charging" if (battery or 0) > 0.01 else
         ("discharging" if (battery or 0) < -0.01 else "idle")),
        ("Grid", abs(grid) if grid is not None else None, "grid",
         "exporting" if (grid or 0) > 0.01 else
         ("importing" if (grid or 0) < -0.01 else "idle")),
    ]
    zappi = zappi or {}
    car = zappi.get("power_kw")
    if zappi.get("error"):
        rows.append(("Car", None, "ev", f"charger unreachable "
                                        f"({zappi['error']})"))
    elif car is not None and (car > 0.01 or zappi.get("plug")):
        # Shown even at 0 kW when the car is plugged in: "connected, not
        # charging" is the state that decides whether a bonus slot counts.
        rows.append(("Car", car, "ev",
                     ", ".join(x for x in (zappi.get("status"),
                                           zappi.get("mode")) if x)))
    elif (sigen.get("ev") or 0) > 0.01:
        rows.append(("Car", sigen["ev"], "ev", "charging"))
    if (sigen.get("heat_pump") or 0) > 0.01:
        rows.append(("Heat pump", sigen["heat_pump"], "heat", "running"))

    peak = max([abs(v) for _n, v, _t, _s in rows if v] or [1.0])
    out = []
    for name, value, tone, state in rows:
        out.append(
            f'<div class="flow">'
            f'<div class="fname">{escape(name)}</div>'
            f'<div class="fbar">{bar(value, peak, tone)}</div>'
            f'<div class="fval">{kw(value)}</div>'
            f'<div class="fstate s-{tone}">{escape(state)}</div>'
            f'</div>')
    return "".join(out)


def heatpump_row(hp: dict) -> str:
    """Heat pump temperatures, with the age of the reading.

    The age is not decoration. This is a snapshot taken up to half an hour
    ago, not a live sensor like everything else in this panel, and a room
    temperature presented as current when it is 40 minutes old would be
    indistinguishable from a working feed.
    """
    if not hp:
        return ""
    bits = []
    for label, key, unit in (("room", "room", "&deg;C"),
                             ("outdoor", "outdoor", "&deg;C"),
                             ("water out", "water", "&deg;C"),
                             ("tank", "tank", "&deg;C")):
        value = hp.get(key)
        if value is not None:
            bits.append(f'<span><span class="hval">{value:g}{unit}</span> '
                        f'{escape(label)}</span>')
    if not bits:
        return ""
    state = []
    if hp.get("heating"):
        state.append(f'heating {escape(hp["heating"])}')
    if hp.get("water_on"):
        state.append(f'hot water {escape(hp["water_on"])}')
    when = hp.get("at")
    age = ""
    if when:
        minutes = (datetime.now() - when).total_seconds() / 60
        # One threshold, read from the flag, so the colour and the words
        # cannot disagree about whether this reading is trustworthy.
        age = (f'{minutes / 60:.1f} h ago &mdash; STALE, has the snapshot '
               f'task stopped?' if hp.get("stale")
               else f'{minutes:.0f} min ago')
    footer = " &middot; ".join(x for x in (", ".join(state), age) if x)
    return (f'<div class="hp{" stale" if hp.get("stale") else ""}">'
            f'<span class="hname">Heat pump</span>'
            + "".join(bits)
            + (f'<span class="hage">{footer}</span>' if footer else "")
            + '</div>')


def live_circuits(shellys, labels=None) -> list:
    """(name, watts, state, kind) per circuit, as the live page names them."""
    labels = labels or {}
    live = []
    for device in shellys:
        if device.get("error"):
            live.append((label_for(device, "", labels), None,
                         f'unreachable ({device["error"]})', None))
            continue

        # A STRING label names the whole DEVICE; a DICT names each channel.
        # That distinction is already how .shelly-labels.json reads, so a
        # two-relay device under one string label is one thing measured twice
        # and its channels are SUMMED into a single row. Previously they were
        # split out as "Kitchen · relay:0" and "· relay:1", which showed the
        # wiring rather than the circuit. Give the device a dict label if you
        # do want the channels apart.
        #
        # An EXPLICIT string label is required, not merely the absence of a
        # dict. An unlabelled multi-channel device falls back to its model or
        # IP, and merging those would hide channels the reader has no way to
        # name -- they keep their id suffix instead, which is also the hint
        # that they want labelling.
        entry = labels.get(device["host"])
        channels = device["channels"]
        if isinstance(entry, str) and entry and len(channels) > 1:
            # Not `watts` -- that is the module-level formatter, and shadowing
            # it here raised UnboundLocalError further down the function.
            drawn = [c.get("watts") for c in channels
                     if isinstance(c.get("watts"), (int, float))]
            switches = [c for c in channels if c["kind"] == "switch"]
            on = [c for c in switches if c.get("on")]
            state = ""
            if switches:
                # Don't flatten a mixed device to "on": half a circuit live is
                # not the same as all of it, and that difference is the reason
                # to look at the row at all.
                state = ("on" if len(on) == len(switches)
                         else "off" if not on
                         else f"{len(on)} of {len(switches)} on")
            live.append((label_for(device, "", labels),
                         sum(drawn) if drawn else None, state,
                         channels[0]["kind"]))
            continue

        for channel in channels:
            name = label_for(device, channel["id"], labels)
            if len(channels) > 1 and name == label_for(device, "", labels):
                name = f'{name} · {channel["id"]}'
            state = ""
            if channel["kind"] == "switch":
                state = "on" if channel.get("on") else "off"
            live.append((name, channel.get("watts"), state, channel["kind"]))

    return live


CIRCUIT_HEAD = ('<div class="circuit chead"><div class="cname"></div>'
                '<div class="cbar"></div><div class="cval">now</div>'
                '<div class="ckwh">today</div></div>')


def circuit_row(name, value, peak, tone="circuit", state="", today=None,
                with_today=False) -> str:
    """One circuit line. With a today column the on/off word gives way to the
    day's kWh, and anything worth saying (unreachable) moves under the name."""
    if with_today:
        note = (f'<span class="cnote">{escape(state)}</span>'
                if state not in ("", "on", "off") else "")
        return (f'<div class="circuit">'
                f'<div class="cname">{escape(str(name))}{note}</div>'
                f'<div class="cbar">{bar(value, peak, tone)}</div>'
                f'<div class="cval">{watts(value)}</div>'
                f'<div class="ckwh">{kwh(today)} kWh</div></div>')
    cls = "on" if state == "on" else ""
    return (f'<div class="circuit">'
            f'<div class="cname">{escape(str(name))}</div>'
            f'<div class="cbar">{bar(value, peak, tone)}</div>'
            f'<div class="cval">{watts(value)}</div>'
            f'<div class="cstate {cls}">{escape(state)}</div>'
            f'</div>')


def shelly_rows(shellys, labels=None, today=None, skip=()) -> str:
    """The Circuits panel. `today` (name -> kWh) adds a column for the day so
    far, and also lists circuits that have a day total but no live reading;
    `skip` leaves out names shown elsewhere (the air-con, under heating)."""
    live = [r for r in live_circuits(shellys, labels) if r[0] not in skip]
    if today is not None:
        seen = {str(r[0]) for r in live}
        live += [(name, None, "", None) for name in today
                 if name not in seen and name not in skip]
    if not live:
        return '<p class="empty">none configured</p>'
    # Alphabetical by label, not by the order the devices were polled -- that
    # order is whatever `.env` lists and it shifts when a device is added, so
    # the rows moved underneath the reader for no reason they could see.
    # Case-insensitive, name as tiebreak, so it is stable.
    live.sort(key=lambda r: (str(r[0]).lower(), str(r[0])))
    peak = max([abs(w) for _n, w, _s, _k in live if w] or [1.0])
    with_today = today is not None
    return ((CIRCUIT_HEAD if with_today else "") + "".join(
        circuit_row(name, value, peak, state=state,
                    today=(today or {}).get(str(name)), with_today=with_today)
        for name, value, state, _kind in live))


def value_now(points):
    """The value for the CURRENT half hour, not the last point in the series.

    BUY_TARIFF and SELL_TARIFF carry all 288 five-minute points for the whole
    day, INCLUDING THE FUTURE. Taking points[-1] therefore always read 23:55,
    which is inside the guaranteed cheap window -- so the price card showed
    "4.49p off-peak" at two in the afternoon. SOC hid the bug because its
    series stops at the present, making its last point genuinely current.

    Returns the latest point at or before now, falling back to the first
    point if the series has not started yet.
    """
    if not points:
        return None
    now = datetime.now()
    best = None
    for label, value in points:
        try:
            when = datetime.strptime(label, "%Y%m%d %H:%M")
        except (ValueError, TypeError):
            continue
        if when <= now:
            best = value
        else:
            break
    return best if best is not None else points[0][1]


def hover_bands(points, fmt) -> str:
    """Half-hour hover targets laid over a sparkline, revealed by CSS.

    NOT SVG <title>: Safari does not render those as tooltips, which is how
    this shipped once already showing a crosshair and nothing else. NOT
    JavaScript either -- the page must work over an SSH tunnel on a host with
    nothing installed. Plain :hover needs neither.

    The label lives in HTML rather than inside the <svg>, because the
    sparkline uses preserveAspectRatio="none" and anything drawn inside it
    gets stretched with the graph.
    """
    if not points or not fmt:
        return ""
    per_band = max(1, len(points) // 48)
    out = []
    total = len(points)
    for begin in range(0, total, per_band):
        chunk = [pt for pt in points[begin:begin + per_band]
                 if pt[1] is not None]
        if not chunk:
            continue
        label = chunk[0][0]
        clock = label[-5:] if isinstance(label, str) else ""
        left = 100.0 * begin / total
        width = 100.0 * min(per_band, total - begin) / total
        # Nudge the label inward at the edges so it cannot overflow the card.
        side = "left:0" if left < 12 else ("right:0" if left > 82
                                           else f"left:{left:.2f}%")
        out.append(
            f'<i class="band" style="left:{left:.2f}%;width:{width:.2f}%">'
            f'<b style="{side}">{escape(clock)} &middot; '
            f'{escape(fmt(chunk[-1][1]))}</b></i>')
    return "".join(out)


def sparkline(points, width=320, height=48, fill=False,
              zero_base=True, fmt=None) -> str:
    """An inline SVG line. No library, no CDN, no build step.

    Pass `fmt` to make it hoverable: each half hour gets a
    transparent rect with an SVG <title>, which browsers render
    as a tooltip natively.
    """
    values = [v for _, v in points if v is not None]
    if len(values) < 2:
        return '<span class="empty">not enough data</span>'
    low = min(min(values), 0.0) if zero_base else min(values)
    high = max(values)
    span = (high - low) or 1.0
    step = width / (len(points) - 1)
    coords = []
    for i, (_, value) in enumerate(points):
        if value is None:
            continue
        x = i * step
        y = height - ((value - low) / span) * height
        coords.append(f"{x:.1f},{y:.1f}")
    path = " ".join(coords)
    area = ""
    if fill and coords:
        area = (f'<polygon points="0,{height} {path} {width},{height}" '
                f'fill="currentColor" opacity="0.14"/>')
    return (f'<svg class="spark" viewBox="0 0 {width} {height}" '
            f'preserveAspectRatio="none" role="img">'
            f'{area}<polyline points="{path}" fill="none" '
            f'stroke="currentColor" stroke-width="1.7" '
            f'vector-effect="non-scaling-stroke"/></svg>')


def _windows_known(agent) -> bool:
    """True only if the agent log was read and its windows computed."""
    agent = agent or {}
    return not agent.get("error") and agent.get("windows_known", True)


def _tomorrow_row(points, pence) -> str:
    """Tomorrow's export line, on its own 00:00-24:00 axis.

    Deliberately a SEPARATE row rather than a 48-hour axis: the strip, import
    price and SOC above have nothing to say about tomorrow, and stretching
    them would leave half of each empty. The cost is that the two export
    lines do not share an x axis, so the column reading used on today's rows
    does not carry across. The right-hand figure is the BEST price, with its
    time beside the name -- the half hour worth planning a discharge for.
    """
    priced = [(label, v) for label, v in points if v is not None]
    best_label, best = max(priced, key=lambda item: item[1])
    day = datetime.strptime(priced[0][0], "%Y%m%d %H:%M").strftime("%a %d")
    return (
        f'<div class="sparkrow">'
        f'<div class="sname">Export tomorrow'
        f'<span class="srange">{escape(day)} &middot; best at '
        f'{escape(best_label[-5:])}</span></div>'
        f'<div class="sline g-cheap">{sparkline(points, fill=True)}'
        f'{hover_bands(points, pence)}</div>'
        f'<div class="snow">{pence(best)}</div>'
        f'</div>')


def tariff_block(tariff: dict, windows=(), off_peak_p=None,
                 covered=(), known=True, tomorrow=()) -> str:
    """Price and SOC for today, which is the question this project asks.

    The import series comes from Sigen, which knows only the static
    23:30-05:30 schedule -- so every bonus slot draws at peak unless the
    agent's own record corrects it. Same evidence as the price card.
    """
    # The schedule strip is OURS -- every segment comes from the agent's own
    # log -- so it must survive Sigen being unreachable. It was first written
    # behind these guards, which made the one row we can always compute
    # disappear exactly when the cloud was down and the page was least
    # informative. The guaranteed window alone always draws something.
    tariff = tariff or {}
    rows = [schedule_row(windows, covered, known=known)]
    if tariff.get("error"):
        rows.append(f'<p class="empty">Tariff history unavailable &mdash; '
                    f'{escape(tariff["error"])}</p>')
        return "".join(rows)
    def pence(v):
        return f"{v * 100:.2f}p"

    def percent(v):
        return f"{v:.1f}%"

    for key, title, tone, fmt in (
            ("BUY_TARIFF", "Import price", "peak", pence),
            ("SELL_TARIFF", "Export price", "cheap", pence),
            ("SOC", "Battery SOC", "batt", percent)):
        points = tariff.get(key)
        if not points:
            continue
        if key == "BUY_TARIFF":
            import costs
            points, corrected = correct_buy_tariff(
                points, windows, off_peak_p or costs.DEFAULT_OFF_PEAK_P)
            if corrected:
                title += " *"
        values = [v for _, v in points]
        current = value_now(points)
        if current is None:
            current = values[-1]
        if key.endswith("TARIFF"):
            lo, hi = f"{min(values) * 100:.2f}p", f"{max(values) * 100:.2f}p"
            now = f"{current * 100:.2f}p"
        else:
            lo, hi = f"{min(values):.0f}%", f"{max(values):.0f}%"
            now = f"{current:.1f}%"
        rows.append(
            f'<div class="sparkrow">'
            f'<div class="sname">{escape(title)}'
            f'<span class="srange">{lo} &ndash; {hi}</span></div>'
            f'<div class="sline g-{tone}">{sparkline(points, fill=True)}{hover_bands(points, fmt)}</div>'
            f'<div class="snow">{now}</div>'
            f'</div>')
        if key == "SELL_TARIFF" and tomorrow:
            rows.append(_tomorrow_row(tomorrow, pence))
    if len(rows) == 1:          # the strip, and nothing from Sigen
        rows.append('<p class="empty">No tariff series for today yet.</p>')
    if any(" *" in row for row in rows):
        # Say that the line is not Sigen's own, and why. A silently rewritten
        # price would be indistinguishable from Sigen having understood IOG.
        rows.append('<p class="meta">* bonus slots re-priced to '
                    f'{(off_peak_p or 4.49):.2f}p from the agent\'s log; '
                    'Sigen prices them at peak because it knows only the '
                    'fixed 23:30&ndash;05:30 window.</p>')
    return "".join(rows)


def agent_block(agent: dict) -> str:
    if agent.get("error"):
        return (f'<p class="empty">No agent log at '
                f'{escape(agent["log"])} &mdash; {escape(agent["error"])}</p>')
    bits = []
    seen = agent.get("last_seen")
    if seen:
        age = (datetime.now() - seen).total_seconds()
        stale = age > 900
        if stale:
            bits.append(f'<p class="alarm">Last tick '
                        f'{escape(seen.strftime("%H:%M:%S"))} '
                        f'({age / 60:.0f} min ago) &mdash; STALE, is the agent '
                        f'running?</p>')
        else:
            bits.append(f'<p class="meta">Last tick '
                        f'{escape(seen.strftime("%H:%M:%S"))} '
                        f'&middot; {age / 60:.0f} min ago &middot; '
                        f'<strong>{escape(agent.get("action") or "?")}</strong>'
                        f'</p>')
    slots = agent.get("slots") or []
    if slots:
        rows = []
        for slot in reversed(slots):
            end = slot.get("end")
            when = slot["start"].strftime("%d %b %H:%M")
            if end:
                mins = (end - slot["start"]).total_seconds() / 60
                # "&ge;": the log stopped showing the hold here, so the slot
                # ran at least this long -- the agent restarted or died.
                inferred = slot.get("end_inferred")
                span = (f'{when} &rarr; {"&ge;" if inferred else ""}'
                        f'{end.strftime("%H:%M")}'
                        f'<span class="mins">{mins:.0f} min'
                        f'{" or more" if inferred else ""}</span>')
                live = ""
            else:
                span = f'{when} &rarr; <strong>still open</strong>'
                live = " live"
            gain = ""
            if slot.get("soc_start") is not None and slot.get("soc_end") is not None:
                gain = (f'{slot["soc_start"]:.0f}% &rarr; {slot["soc_end"]:.0f}%'
                        f'<span class="delta">'
                        f'+{slot["soc_end"] - slot["soc_start"]:.0f}</span>')
            rows.append(f'<div class="slot{live}"><div>{span}</div>'
                        f'<div class="soc">{gain}</div></div>')
        bits.append("".join(rows))
    else:
        bits.append('<p class="empty">No commanded slots in the log yet.</p>')
    return "".join(bits)


def hero_cards(snap: dict) -> list:
    """The things worth seeing from across the room, as (value, caption,
    tone, sub) tuples -- shared by the phone page and the TV page.

    The export card carries the SPREAD against the overnight import rate:
    energy bought at 4.49p and sold at 16.94p is worth doing, and the same
    export when the battery was filled at 29.76p would not be -- the export
    price alone answers neither.
    """
    sigen = snap["sigen"]
    tariff = snap.get("tariff_soc") or {}
    cards = []

    # The spread is export-now minus what the energy in the battery COST,
    # which is the OVERNIGHT rate -- that is when this plant is filled, and
    # a kWh sold at 6pm was bought at 4.28p at 2am whatever the import price
    # happens to be right now. It used to be measured against the CURRENT
    # buy price, so every afternoon read a large negative number ("buy at
    # 28p, sell at 17p") for a decision nobody was making. Sigen's own
    # BUY_TARIFF is no longer consulted here, which also retires the
    # bonus-slot correction that existed only to repair it: a bonus slot is
    # bought at the off-peak rate too.
    #
    # off_peak_p is the rate in force TODAY (config.rates_at), so the figure
    # steps on a tariff change rather than being rewritten into history.
    sell = (tariff.get("SELL_TARIFF") or [])
    if sell and not tariff.get("error"):
        import costs
        night_p = snap.get("off_peak_p") or costs.DEFAULT_OFF_PEAK_P
        current = value_now(sell)
        out_p = (current if current is not None else sell[0][1]) * 100
        # What a kWh through the battery is worth right now, before
        # round-trip losses (roughly 19% AC to AC on this plant).
        spread = out_p - night_p
        sub = (f"spread {spread:+.2f}p vs {night_p:.2f}p night"
               if abs(spread) >= 0.005 else f"spread flat vs {night_p:.2f}p night")
        # Colour by the SIGN, not by the card: selling below what the energy
        # cost is a loss, and green would say the opposite.
        tone = "peak" if spread < -0.005 else "cheap"
        cards.append((f"{out_p:.2f}p", "export now", tone, sub))

    soc = sigen.get("soc")
    if soc is not None:
        # Capacity comes from the agent, which reads register 30083 once.
        # Hard-coding this plant's 24.18 would hand a second adopter a
        # confidently wrong kWh figure with nothing to indicate why.
        capacity = ((snap.get("agent") or {}).get("state") or {}).get(
            "capacity_kwh")
        sub = (f"{soc / 100 * capacity:.1f} kWh of {capacity:.1f}"
               if capacity else "state of charge")
        cards.append((f"{soc:.0f}%", "battery", "batt", sub))

    grid = sigen.get("grid")
    if grid is not None:
        # Zero is IDLE, not importing. Anything not positive used to read as
        # "importing", so a grid sitting at 0.00 contradicted the flow row
        # two lines below it on the same page. Same deadband as flow_rows.
        if grid > 0.01:
            cap, state = "kW export", "exporting"
        elif grid < -0.01:
            cap, state = "kW import", "importing"
        else:
            cap, state = "kW grid", "idle"
        cards.append((f"{abs(grid):.1f}", cap, "grid", state))

    # The car earns a card only while it is actually drawing: that is what
    # makes a planned dispatch real, and the bonus slots exist because of it.
    zappi = snap.get("zappi") or {}
    car = zappi.get("power_kw")
    if car is not None and car > 0.01:
        added = zappi.get("added_kwh")
        cards.append((f"{car:.2f}", "kW car", "ev",
                      f"{zappi.get('status') or 'charging'}"
                      + (f" · {added:.1f} kWh added" if added else "")))

    # Outdoor temperature earns a card because it is the number that predicts
    # the heat pump's demand, and the ASHP case is about moving that demand
    # into bonus slots. A stale snapshot gets no card: the row below says so
    # instead, rather than a headline quietly reporting yesterday's weather.
    hp = snap.get("heatpump") or {}
    if hp.get("outdoor") is not None and not hp.get("stale"):
        inside = (f"{hp['room']:g}°C inside"
                  if hp.get("room") is not None else "outdoor")
        cards.append((f"{hp['outdoor']:g}°C", "outdoor", "heat",
                      inside + (", heating on" if hp.get("heating") == "on"
                                else "")))

    today = sigen.get("solar_today")
    if today is not None:
        cards.append((f"{today:.2f} kWh", "solar today", "solar",
                      "generated"))

    return cards


def hero(snap: dict) -> str:
    return "".join(
        f'<div class="card c-{tone}">'
        f'<div class="big">{escape(value)}</div>'
        f'<div class="cap">{escape(caption)}</div>'
        f'<div class="sub">{escape(sub)}</div></div>'
        for value, caption, tone, sub in hero_cards(snap))


def nav_links(current: str) -> str:
    """The period tabs. Today IS the front page: live state and the day's
    totals on one screen, so it links to / rather than to a report."""
    return " ".join(
        f'<a class="{"on" if key == current else ""}" '
        f'href="{"/" if key == "today" else f"/report?period={key}"}">'
        f'{escape(name)}</a>'
        for key, name, _kind in PERIODS)


def hvac_names(labels=None) -> set:
    """Circuits that heat or cool the house, shown beside the heat pump.

    DASHBOARD_HVAC_CIRCUITS in .env is a comma-separated list of circuit
    names as the page shows them. Without it, any circuit whose name has the
    word AC in it counts -- which misses a unit named for its room, hence the
    setting."""
    try:
        listed = load_env().get("DASHBOARD_HVAC_CIRCUITS") or ""
    except ConfigError:
        listed = ""
    if listed.strip():
        return {n.strip() for n in listed.split(",") if n.strip()}
    names = set()
    for entry in (labels or {}).values():
        for name in (entry.values() if isinstance(entry, dict) else [entry]):
            if isinstance(name, str) and re.search(r"\bAC\b", name):
                names.add(name)
    return names


def heating_cooling_block(hp, live, today_circuits, daikin, hvac) -> str:
    """Heat pump and air-con together: what heats and cools the house.

    The heat pump has NO live power figure -- Daikin reports kWh per day and
    the Sigen does not see it -- so the "now" total is the air-con alone, and
    the page says so rather than letting 0 W read as "heat pump off"."""
    ac_live = {str(n): w for n, w, _s, _k in live if str(n) in hvac}
    names = sorted(set(ac_live) | {n for n in (today_circuits or {})
                                   if n in hvac},
                   key=lambda n: (n.lower(), n))
    rows = [heatpump_row(hp or {})]
    if not names and daikin is None:
        return "".join(rows)
    peak = max([abs(w) for w in ac_live.values() if w] or [1.0])
    rows.append(CIRCUIT_HEAD)
    total, now_total = 0.0, None
    if daikin is not None:
        if daikin.get("error"):
            rows.append(circuit_row("Heat pump", None, peak, "heat",
                                    f'unavailable ({daikin["error"]})',
                                    None, True))
        else:
            for label, key in (("Heat pump \u2014 heating", "climateControl"),
                               ("Heat pump \u2014 hot water",
                                "domesticHotWaterTank")):
                value = daikin.get(key)
                total += value or 0.0
                rows.append(circuit_row(label, None, peak, "heat", "",
                                        value, True))
    for name in names:
        w, k = ac_live.get(name), (today_circuits or {}).get(name)
        if isinstance(w, (int, float)):
            now_total = (now_total or 0.0) + w
        if isinstance(k, (int, float)):
            total += k
        rows.append(circuit_row(name, w, peak, "heat", "", k, True))
    rows.append(f'<div class="circuit ctotal"><div class="cname">Total</div>'
                f'<div class="cbar"></div>'
                f'<div class="cval">{watts(now_total)}'
                f'{"<sup>*</sup>" if names else ""}</div>'
                f'<div class="ckwh">{kwh(total)} kWh</div></div>')
    if names:
        rows.append('<p class="fnote"><sup>*</sup> Air-con only. The heat pump '
                    'has no live power reading: Daikin reports kWh per day, '
                    'and the Sigen does not see it.</p>')
    return "".join(rows)


# Battery conversion losses, ESTIMATED from the round trip measured 12-20 Sep
# 2026 (see CLAUDE.md "Where the losses are"): ~81% grid-AC in to grid-AC out,
# of which ~93% is the battery itself (register 30037). The Sigen's battery
# totals are battery-side -- checked 2026-12-24: 23 Dec charged 55.20 and
# discharged 34.73, net 20.47 kWh, against SOC 1.9% -> 87.9% = 20.8 kWh -- so
# the battery's own loss shows up as SOC, and only the converter's share lands
# in the derived house figure. That share is split evenly between charging
# and discharging: sqrt(0.81 / 0.93) = ~93.3% each way. A CT clamp on the
# Sigen's AC feed would replace all of this with a measurement.
AC_ROUND_TRIP = 0.81
BATTERY_ROUND_TRIP = 0.93
CONVERTER_EFFICIENCY = (AC_ROUND_TRIP / BATTERY_ROUND_TRIP) ** 0.5


def conversion_loss(into_battery, out_of_battery) -> float:
    """Converter loss for energy (or power) moved into and out of the battery,
    both measured on the battery side: charging draws more AC than reaches the
    battery, discharging delivers less AC than left it."""
    e = CONVERTER_EFFICIENCY
    return into_battery * (1 / e - 1) + out_of_battery * (1 - e)


def battery_losses(sigen, rep) -> tuple:
    """(kW now, kWh today) of estimated conversion loss; None where the
    battery figure is missing."""
    now = None
    b = (sigen or {}).get("battery")
    if isinstance(b, (int, float)):
        now = conversion_loss(max(b, 0.0), max(-b, 0.0))
    today = None
    s = (rep or {}).get("sigen") or {}
    into, out = s.get("TO_BATTERY"), s.get("FROM_BATTERY")
    if (not s.get("error") and isinstance(into, (int, float))
            and isinstance(out, (int, float))):
        today = conversion_loss(float(into), float(out))
    return now, today


def unaccounted(sigen, shellys, rep) -> tuple:
    """House consumption no meter of ours explains: (kW now, kWh today).

    The Sigen's house figure minus EVERY metered circuit -- the Pro 3EM
    channels and the plugs (see metered_circuits for why both) -- minus the
    heat pump for the day, minus the ESTIMATED battery conversion losses
    (battery_losses), which the derived house figure otherwise contains. What
    is left is everything unmetered: lights, sockets, standby. The car is outside the
    plant CT and was never in it. Now cannot take the heat pump off: it has no
    live power reading, so the live figure still includes it."""
    now = None
    load = (sigen or {}).get("load")
    metered = metered_circuits(shellys)
    loss_now, loss_today = battery_losses(sigen, rep)
    if isinstance(load, (int, float)) and metered is not None:
        now = load - metered - (loss_now or 0.0)
    today = None
    if rep:
        house = (rep.get("sigen") or {}).get("TO_LOAD")
        meters = [v for v in (rep.get("plugs") or {}).values()
                  if isinstance(v, (int, float))]
        d = rep.get("daikin") or {}
        heat = [d.get(k) for k in ("climateControl", "domesticHotWaterTank")]
        if (isinstance(house, (int, float)) and meters and not d.get("error")
                and all(isinstance(h, (int, float)) for h in heat)):
            today = float(house) - sum(meters) - sum(heat) - (loss_today or 0.0)
    return now, today


def report_unaccounted(rep: dict) -> tuple:
    """(kWh, reason) for a report period; kWh is None when a part is missing.

    Same residual as the live page's today figure. A residual is only as good
    as its weakest input, and it fails LOUD in the wrong direction: a meter
    history that starts mid-period, or a heat pump archive missing days, does
    not shrink the number, it inflates it by everything not subtracted. So a
    period either has every input for every day, or it gets a reason."""
    start, end = rep.get("start"), rep.get("end")
    since = rep.get("recording_since")
    if since is not None and start is not None and since.date() > start:
        return None, f"meter history starts {since:%d %b}"
    d = rep.get("daikin") or {}
    if d.get("error"):
        return None, "no heat pump figures"
    if (d.get("source") != "monthly archive" and start is not None
            and end is not None and d.get("days", 0) < (end - start).days + 1):
        return None, (f"heat pump archived for {d.get('days', 0)} of "
                      f"{(end - start).days + 1} days")
    if (rep.get("sigen") or {}).get("error"):
        return None, "no Sigen house figure"
    value = unaccounted(None, None, rep)[1]
    return value, (None if value is not None else "not enough data")


def unaccounted_row(sigen, shellys, rep) -> str:
    now, today = unaccounted(sigen, shellys, rep)
    loss_now, loss_today = battery_losses(sigen, rep)
    losses = (f'<div class="circuit"><div class="cname">Battery conversion losses'
              f'<span class="cnote">estimate: {AC_ROUND_TRIP:.0%} measured round '
              f'trip</span></div><div class="cbar"></div>'
              f'<div class="cval">{watts(loss_now * 1000 if loss_now is not None else None)}'
              f'</div><div class="ckwh">{kwh(loss_today)} kWh</div></div>')
    return losses + (f'<div class="circuit ctotal"><div class="cname">Unaccounted'
            f'<span class="cnote">house total minus all circuits, heating '
            f'&amp; cooling and losses; now still includes the heat pump</span></div><div class="cbar"></div>'
            f'<div class="cval">{watts(now * 1000 if now is not None else None)}'
            f'</div><div class="ckwh">{kwh(today)} kWh</div></div>')


def today_panels(day) -> dict:
    """Money, Balance and Car for today, from the background day report.

    `day` is (computed at, report) or None while the first one is still being
    worked out -- the report takes ~7 s cold, and the live page must not wait
    for it on its 30 s refresh."""
    if not day:
        waiting = ('<p class="empty">Working out today\'s totals &mdash; '
                   'they appear on the next refresh.</p>')
        return {"money": waiting, "balance": waiting, "car": waiting,
                "asof": ""}
    at, rep = day
    expected = max(1, (rep["end"] - rep["start"]).days * 48 + 48)
    z = rep.get("zappi") or {}
    if z.get("error"):
        car = circuit_row("Zappi", None, 1, "ev",
                          f'unavailable ({z["error"]})', None, True)
    else:
        car = (f'<div class="circuit"><div class="cname">Zappi'
               f'<span class="cnote">{kwh(z.get("grid"))} from grid, '
               f'{kwh(z.get("solar"))} diverted solar</span></div>'
               f'<div class="cbar"></div><div class="cval"></div>'
               f'<div class="ckwh">{kwh(z.get("total"))} kWh</div></div>')
    return {"money": money_block(rep.get("costs") or {}, expected),
            "balance": balance_block(balance(rep, expected)),
            "car": car,
            "asof": f'<span class="asof">as of {at:%H:%M}</span>'}


# The day report's blocks, restyled for the live page. Scoped under .rep
# because the live page already uses .bar (the thin flow bars) and .seg (the
# schedule strip) for different things; these rules put them back the way
# the report draws them, inside a .rep panel only.
TODAY_CSS = """
.rep { --tipbg:#e9eef1; --tipfg:#10161a; }
@media (prefers-color-scheme: light) { .rep { --tipbg:#1e252a; --tipfg:#f4f7f9; } }
.rep .barrow { margin:0 0 .9rem; position:relative; }
.rep .cap2 { font-size:.66rem; font-weight:700; letter-spacing:.12em;
  text-transform:uppercase; color:var(--muted); margin-bottom:.3rem; }
.rep .bar { display:flex; gap:2px; height:38px; background:none;
  border-radius:0; overflow:visible; }
.rep .seg { position:relative; top:auto; bottom:auto; border-radius:3px;
  display:flex; align-items:center; justify-content:center; min-width:0;
  cursor:default; }
.rep .sv { font-size:12px; font-weight:700; color:#fff; padding:0 3px;
  overflow:hidden; white-space:nowrap; }
.rep .tip { position:absolute; left:0; right:0; bottom:calc(100% + 6px);
  background:var(--tipbg); color:var(--tipfg); padding:.4rem .6rem;
  border-radius:7px; font-size:.78rem; text-align:center; opacity:0;
  pointer-events:none; z-index:6; }
.rep .barrow .seg { position:static; }
.rep .seg:hover .tip, .rep .seg:focus .tip { opacity:1; }
.rep .tip i { font-style:normal; opacity:.72; }
.rep .s-solar { background:var(--solar); } .rep .s-grid { background:var(--grid); }
.rep .s-batt { background:var(--batt); } .rep .s-house { background:var(--house); }
.rep .s-ev { background:var(--ev); }
.rep .s-gap { background:repeating-linear-gradient(45deg, #8b969d 0 3px,
  transparent 3px 6px); border:1px solid #8b969d; }
.rep .keys { list-style:none; display:flex; flex-wrap:wrap; gap:.1rem 1rem;
  margin:.4rem 0 0; padding:0; font-size:.8rem; color:var(--muted); }
.rep .keys li { display:flex; align-items:center; gap:.35rem; }
.rep .keys b { color:var(--text); font-weight:650; }
.rep .keys i { width:10px; height:10px; border-radius:2px; display:inline-block; }
.rep .k-solar { background:var(--solar); } .rep .k-grid { background:var(--grid); }
.rep .k-batt { background:var(--batt); } .rep .k-house { background:var(--house); }
.rep .k-ev { background:var(--ev); } .rep .k-gap { background:#8b969d; }
.rep .money { margin:.1rem 0 .6rem; }
.rep .mbig { font-size:1.7rem; font-weight:680; letter-spacing:-.02em;
  font-variant-numeric:tabular-nums; line-height:1.05; }
.rep .mbig.settling { color:var(--muted); font-size:1.3rem; }
.rep .money.good .mbig { color:var(--cheap); } .rep .money.bad .mbig { color:var(--peak); }
.rep .settled { font-size:.7rem; font-weight:600; color:var(--muted); margin-left:.5rem; }
.rep .mrow { display:grid; grid-template-columns:1fr 6rem 6rem; gap:.5rem;
  padding:.3rem 0; border-bottom:1px solid var(--line); font-size:.9rem; }
.rep .mrow .good { color:var(--cheap); } .rep .mrow .bad { color:var(--peak); }
.rep .value { text-align:right; font-variant-numeric:tabular-nums; font-weight:640; }
.rep .empty, .rep .muted { color:var(--muted); font-size:.8rem; }
.chead { padding-top:0; }
.chead .cval, .chead .ckwh { font-size:.64rem; text-transform:uppercase;
  letter-spacing:.1em; color:var(--muted); font-weight:650; }
.ckwh { grid-area:state; text-align:right; font-variant-numeric:tabular-nums;
  font-weight:600; font-size:.9rem; color:var(--muted); white-space:nowrap; }
.cnote { display:block; font-size:.72rem; color:var(--muted); }
.ctotal { border-top:2px solid var(--line); }
.ctotal .cname, .ctotal .cval, .ctotal .ckwh { font-weight:700; color:var(--text); }
.fnote { color:var(--muted); font-size:.74rem; margin:.5rem 0 0; }
.asof { text-transform:none; letter-spacing:0; font-weight:500; margin-left:.4rem; }
.panel .hp { margin-bottom:.5rem; }
.circuit { grid-template-columns:minmax(9.5rem, auto) 1fr 4.4rem 5.4rem; }
@media (max-width:560px) {
  .rep .mrow { grid-template-columns:1fr 5.2rem 5.2rem; }
  .circuit { grid-template-columns:1fr 4.2rem 4.9rem; }
}
"""


def render(snap: dict, day=None) -> bytes:
    sigen = snap["sigen"]
    holding = snap["agent"].get("holding")
    banner = ""
    if holding:
        banner = ('<div class="banner">Commanding a cheap slot now &mdash; '
                  'this import is at the off-peak rate</div>')
    tariff = snap.get("tariff_soc") or {}
    labels = snap.get("labels")
    live = live_circuits(snap.get("shellys") or [], labels)
    hvac = hvac_names(labels)
    rep = day[1] if day else None
    today_circuits = report_circuits(rep) if rep else None
    panels = today_panels(day)
    return f"""<!doctype html><html><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1,viewport-fit=cover">
<meta http-equiv="refresh" content="{PAGE_REFRESH_SECONDS}">
<meta name="color-scheme" content="dark light">
<meta name="apple-mobile-web-app-capable" content="yes">
<meta name="apple-mobile-web-app-status-bar-style" content="black-translucent">
<title>Energy &middot; {snap['at']:%H:%M}</title>
<style>
:root {{
  --bg:#0e1113; --panel:#161a1d; --line:#252b30; --text:#e7ecef;
  --muted:#8b979e;
  {SERIES_COLOURS}
  /* Reserved status colours -- never reuse these for a series. */
  --cheap:#3fb98c; --peak:#e0705e;
}}
@media (prefers-color-scheme: light) {{
  :root {{ --bg:#f6f7f8; --panel:#fff; --line:#e2e6e9; --text:#151a1d;
           --muted:#68757c; }}
}}
* {{ box-sizing:border-box; }}
body {{ margin:0; padding:1.1rem; background:var(--bg); color:var(--text);
  font:15px/1.45 -apple-system, BlinkMacSystemFont, "Segoe UI", system-ui,
  sans-serif; max-width:1080px; }}
header {{ display:flex; justify-content:space-between; align-items:baseline;
  flex-wrap:wrap; gap:.4rem; margin-bottom:1rem; }}
h1 {{ font-size:1.05rem; margin:0; font-weight:650; letter-spacing:-.01em; }}
.when {{ color:var(--muted); font-size:.85rem;
  font-variant-numeric:tabular-nums; }}
.when a {{ color:var(--muted); padding:.35rem 0; display:inline-block; }}
h2 {{ font-size:.7rem; text-transform:uppercase; letter-spacing:.1em;
  color:var(--muted); font-weight:650; margin:0 0 .7rem; }}

.nav-shared {{}}
nav {{ display:flex; flex-wrap:wrap; gap:.4rem; margin:0 0 1rem; }}
nav a {{ padding:.34rem .75rem; border:1px solid var(--line);
  border-radius:7px; text-decoration:none; color:var(--muted);
  font-size:.85rem; background:var(--panel); }}
nav a.on {{ background:var(--cheap); color:#04231a; border-color:var(--cheap);
  font-weight:650; }}
.cards {{ display:grid; gap:.7rem; margin-bottom:1rem;
  grid-template-columns:repeat(auto-fit, minmax(148px, 1fr)); }}
.card {{ background:var(--panel); border:1px solid var(--line);
  border-radius:12px; padding:.85rem .95rem; position:relative;
  overflow:hidden; }}
.card::before {{ content:""; position:absolute; inset:0 auto 0 0; width:3px;
  background:currentColor; }}
.big {{ font-size:1.85rem; font-weight:680; letter-spacing:-.02em;
  font-variant-numeric:tabular-nums; line-height:1.05; color:var(--text); }}
.cap {{ font-size:.78rem; color:var(--muted); margin-top:.15rem; }}
.sub {{ font-size:.72rem; color:currentColor; margin-top:.3rem;
  font-weight:600; opacity:.95; }}
.c-cheap {{ color:var(--cheap); }} .c-peak {{ color:var(--peak); }}
.c-batt {{ color:var(--batt); }} .c-grid {{ color:var(--grid); }}
.c-solar {{ color:var(--solar); }}

.banner {{ background:var(--cheap); color:#04231a; padding:.55rem .85rem;
  border-radius:10px; font-weight:650; font-size:.9rem; margin-bottom:1rem; }}

.panel {{ background:var(--panel); border:1px solid var(--line);
  border-radius:12px; padding:.95rem 1rem 1.05rem; margin-bottom:.9rem; }}
.cols {{ display:grid; gap:.9rem; grid-template-columns:1fr; }}
@media (min-width:860px) {{ .cols {{ grid-template-columns:1.05fr .95fr; }} }}

.flow, .circuit {{ display:grid; align-items:center; gap:.2rem .6rem;
  grid-template-columns:minmax(9.5rem, auto) 1fr 4.6rem 4.4rem;
  grid-template-areas:"name bar val state"; padding:.32rem 0;
  border-bottom:1px solid var(--line); }}
.fname, .cname {{ grid-area:name; }}
.fbar, .cbar {{ grid-area:bar; min-width:0; }}
.fval, .cval {{ grid-area:val; }}
.fstate, .cstate {{ grid-area:state; }}
.flow:last-child, .circuit:last-child {{ border-bottom:0; }}
.fname, .cname {{ font-size:.9rem; overflow:hidden; text-overflow:ellipsis;
  white-space:nowrap; }}
.fval, .cval {{ text-align:right; font-variant-numeric:tabular-nums;
  font-weight:640; font-size:.9rem; }}
.fstate, .cstate {{ font-size:.72rem; color:var(--muted); text-align:right; }}
.cstate.on {{ color:var(--cheap); font-weight:600; }}
.bar {{ height:7px; border-radius:4px; background:var(--line);
  overflow:hidden; }}
.bar i {{ display:block; height:100%; border-radius:4px; }}
.t-solar {{ background:var(--solar); }} .t-grid {{ background:var(--grid); }}
.t-batt {{ background:var(--batt); }} .t-house {{ background:var(--house); }}
.t-ev {{ background:var(--ev); }} .t-heat {{ background:var(--heat); }}
.t-circuit {{ background:var(--circuit); }}
.s-solar {{ color:var(--solar); }} .s-grid {{ color:var(--grid); }}
.s-batt {{ color:var(--batt); }} .s-ev {{ color:var(--ev); }}
.s-heat {{ color:var(--heat); }}

@media (max-width:560px) {{
  body {{ padding:.8rem; }}
  .flow, .circuit {{ grid-template-columns:1fr 4.4rem 3.6rem;
    grid-template-areas:"name val state" "bar bar bar"; gap:.15rem .5rem;
    padding:.45rem 0; }}
  .fname, .cname {{ white-space:normal; }}
  .big {{ font-size:1.55rem; }}
  .card {{ padding:.7rem .75rem; }}
  .sparkrow {{ grid-template-columns:1fr 3.4rem;
    grid-template-areas:"name now" "line line"; }}
  .sname {{ grid-area:name; }} .sline {{ grid-area:line; }}
  .snow {{ grid-area:now; }}
  .slot {{ flex-direction:column; gap:.1rem; }}
  .soc {{ font-size:.8rem; }}
  header {{ gap:.15rem; }}
  .when {{ font-size:.8rem; }}
}}
.sparkrow {{ display:grid; grid-template-columns:8.5rem 1fr 3.6rem;
  gap:.6rem; align-items:center; padding:.4rem 0;
  border-bottom:1px solid var(--line); }}
.sparkrow:last-child {{ border-bottom:0; }}
.sname {{ font-size:.85rem; }}
.srange {{ display:block; color:var(--muted); font-size:.72rem;
  font-variant-numeric:tabular-nums; }}
.snow {{ text-align:right; font-weight:640; font-size:.88rem;
  font-variant-numeric:tabular-nums; }}
.spark {{ width:100%; height:40px; display:block; }}
.sline {{ position:relative; }}
.band {{ position:absolute; top:0; bottom:0; cursor:crosshair; }}
.band b {{ position:absolute; bottom:calc(100% + 5px); white-space:nowrap;
  background:var(--text); color:var(--bg); font-size:.8rem; font-weight:700;
  padding:.22rem .5rem; border-radius:5px; opacity:0; pointer-events:none;
  font-variant-numeric:tabular-nums; z-index:5; letter-spacing:.01em;
  box-shadow:0 2px 8px #0007; }}
.band:hover b {{ opacity:1; }}
/* The tint goes on a pseudo-element, NOT on .band. opacity applies to
   descendants, so tinting the band directly rendered its own label at 14%
   -- visible, unreadable, and easy to mistake for a styling preference. */
.band::before {{ content:""; position:absolute; inset:0;
  background:currentColor; opacity:0; }}
.band:hover::before {{ opacity:.16; }}
.g-peak {{ color:var(--peak); }} .g-cheap {{ color:var(--cheap); }}
.g-batt {{ color:var(--batt); }} .g-muted {{ color:var(--muted); }}

/* The IOG schedule strip. A solid block asserts the period WAS off-peak;
   hatching says Octopus planned it and the car has not confirmed, which is
   peak-rate electricity with an option on being cheap. --cheap is a reserved
   status colour, and this is the row it is reserved for. */
.schedline {{ height:15px; border-radius:4px; background:var(--line); }}
.seg {{ position:absolute; top:0; bottom:0; border-radius:3px;
  cursor:crosshair; }}
.s-guar {{ background:var(--cheap); opacity:.32; }}
.s-conf {{ background:var(--cheap); }}
.s-plan {{ background:repeating-linear-gradient(135deg,
    var(--cheap) 0 3px, transparent 3px 7px);
  box-shadow:inset 0 0 0 1px rgba(63,185,140,.55); }}
.seg b {{ position:absolute; bottom:calc(100% + 6px); left:0;
  white-space:nowrap; background:var(--text); color:var(--bg);
  font-size:.78rem; font-weight:700; padding:.22rem .45rem;
  border-radius:5px; opacity:0; pointer-events:none; transition:opacity .1s;
  z-index:5; }}
.seg:hover b {{ opacity:1; }}
.nowline {{ position:absolute; top:-4px; bottom:-4px; width:2px;
  background:var(--text); border-radius:1px; pointer-events:none; }}

.slot {{ display:flex; justify-content:space-between; gap:.6rem;
  padding:.36rem 0; border-bottom:1px solid var(--line); font-size:.85rem;
  font-variant-numeric:tabular-nums; }}
.slot:last-child {{ border-bottom:0; }}
.slot.live {{ color:var(--cheap); font-weight:600; }}
.mins {{ color:var(--muted); margin-left:.45rem; font-weight:400; }}
.soc {{ color:var(--muted); white-space:nowrap; }}
.delta {{ color:var(--cheap); margin-left:.4rem; font-weight:640; }}
.meta {{ color:var(--muted); font-size:.82rem; margin:0 0 .6rem; }}
.alarm {{ color:var(--peak); font-weight:640; font-size:.85rem;
  margin:0 0 .6rem; }}
.empty {{ color:var(--muted); font-size:.85rem; margin:.2rem 0; }}
/* The heat pump is a SNAPSHOT up to half an hour old, not a live sensor like
   the rows above it. It reads as its own block rather than a flow row for
   that reason -- but not as grey small print, which was too easy to miss. */
.hp {{ color:var(--muted); font-size:.9rem; margin:.7rem 0 0;
  padding-top:.6rem; border-top:1px solid var(--line); line-height:1.9;
  display:flex; flex-wrap:wrap; gap:.15rem .7rem; align-items:baseline; }}
.hp.stale {{ color:var(--peak); }}
.hname {{ color:var(--heat); font-weight:700; font-size:.95rem;
  letter-spacing:.01em; width:100%; }}
.hval {{ color:var(--text); font-variant-numeric:tabular-nums;
  font-weight:700; font-size:1.15rem; }}
.hage {{ color:var(--muted); font-size:.78rem; width:100%; }}
footer {{ color:var(--muted); font-size:.75rem; line-height:1.5;
  margin-top:.4rem; }}
footer code {{ font-size:.95em; }}
{TODAY_CSS}
</style></head><body>
<header>
  <h1>8 Sycamore Ave</h1>
  <div class="when">{snap['at']:%a %d %b %H:%M:%S} &middot; read-only</div>
</header>
<nav>{nav_links('today')}</nav>

<div class="cards">{hero(snap)}</div>
{banner}

<div class="cols">
  <div>
    <div class="panel">
      <h2>Now</h2>
      {flow_rows(sigen, snap.get("zappi"), snap.get("shellys"))}
    </div>
    <div class="panel">
      <h2>Heating &amp; cooling</h2>
      {heating_cooling_block(snap.get("heatpump") or {}, live, today_circuits,
                             (rep or {}).get("daikin"), hvac)}
    </div>
    <div class="panel">
      <h2>Circuits</h2>
      {shelly_rows(snap['shellys'], labels, today=today_circuits, skip=hvac)}
      {unaccounted_row(sigen, snap.get('shellys'), rep)}
    </div>
    <div class="panel">
      <h2>Car today</h2>
      {panels["car"]}
    </div>
  </div>
  <div>
    {('<div class="panel"><h2>Today</h2>'
      + tariff_block(tariff, (snap.get("agent") or {}).get("bonus_windows") or (),
                     snap.get("off_peak_p"),
                     (snap.get("agent") or {}).get("covered_windows") or (),
                     known=_windows_known(snap.get("agent")),
                     tomorrow=snap.get("tomorrow_export") or ())
      + '</div>')}
    <div class="panel">
      <h2>Agent &amp; cheap slots</h2>
      {agent_block(snap['agent'])}
    </div>
    <div class="panel rep">
      <h2>Money today {panels["asof"]}</h2>
      {panels["money"]}
    </div>
    <div class="panel rep">
      <h2>Balance today</h2>
      {panels["balance"]}
    </div>
  </div>
</div>

<footer>
Solar is <code>thirdPvPower</code> (the SolarEdge, AC-coupled via the gateway)
plus <code>pvPower</code> (the SigenStor's own MPPTs, 0 on this plant). House
load is measured, not derived. Plant state comes from the agent's log, never
from a second Modbus connection &mdash; two readers on a link with a
1&thinsp;s minimum would starve the thing that commands the battery.
Refreshes every {PAGE_REFRESH_SECONDS}s.
</footer>
</body></html>""".encode("utf-8")


# --------------------------------------------------------------------------
# serving
# --------------------------------------------------------------------------

class _Cache:
    def __init__(self, seconds):
        self.seconds = seconds
        self.at = 0.0
        self.value = None
        self.lock = threading.Lock()

    def get(self, produce):
        with self.lock:
            if self.value is None or (time.time() - self.at) > self.seconds:
                self.value = produce()
                self.at = time.time()
            return self.value


class _KeyedCache:
    """One cached value per period. Longer TTL than the live page: a month
    total does not change minute to minute, and each Zappi day is a call."""

    def __init__(self, seconds):
        self.seconds = seconds
        self.entries = {}
        self.lock = threading.Lock()

    def get(self, key, produce):
        with self.lock:
            at, value = self.entries.get(key, (0.0, None))
            if value is None or (time.time() - at) > self.seconds:
                value = produce()
                self.entries[key] = (time.time(), value)
            return value


class _Background:
    """A value refreshed OFF the request path: get() never waits.

    Today's report takes ~7 s cold (measured on the NAS, 2026-12-24) and the
    front page refreshes every 30 s, so computing it inline would stall the
    page for seven seconds every time the cache expired. Instead the first
    get() starts a refresh and returns None, and every later get() returns the
    last good (when, value) at once, starting a new refresh once it is older
    than `seconds`. A value whose `valid` check fails (yesterday's report
    after midnight) is never served. An exception keeps the old value."""

    def __init__(self, seconds, produce, valid=lambda v: True,
                 clock=datetime.now, start=None):
        self.seconds, self.produce, self.valid = seconds, produce, valid
        self.clock = clock
        self.start = start or (lambda fn: threading.Thread(
            target=fn, daemon=True).start())
        self.lock = threading.Lock()
        self.value = None              # (computed at, value)
        self.busy = False

    def _run(self):
        try:
            value = self.produce()
            with self.lock:
                self.value = (self.clock(), value)
        except Exception as exc:                  # noqa: BLE001
            print(f"background refresh failed: {exc!r}", file=sys.stderr)
        finally:
            with self.lock:
                self.busy = False

    def get(self):
        with self.lock:
            current = self.value
            if current is not None and not self.valid(current[1]):
                current = self.value = None
            stale = (current is None or (self.clock() - current[0]).total_seconds()
                     > self.seconds)
            launch = stale and not self.busy
            if launch:
                self.busy = True
        # Outside the lock: _run takes it, and a starter that runs the
        # refresh inline (the tests do) would otherwise deadlock.
        if launch:
            self.start(self._run)
        return current


TV_REFRESH_SECONDS = 30

# Literal colours, not CSS variables: the page is written for a 2017 LG
# (webOS 3.5), whose browser is an old Chromium that has neither custom
# properties nor grid. Floats and inline-blocks only, no script at all.
TV_TONES = {"cheap": "#3fb98c", "peak": "#e0705e", "batt": "#e0589c",
            "grid": "#5aa8e8", "ev": "#6cc24a", "heat": "#a98be0",
            "solar": "#e0a93a", "house": "#9aa8b3"}


def render_tv(snap: dict) -> bytes:
    """A read-only wall display of the live state, for a TV browser."""
    sigen = snap["sigen"]
    cards = hero_cards(snap)
    load = sigen.get("load")
    if load is not None:
        cards.insert(2, (f"{load:.2f}", "kW house", "house", "consuming"))
    tiles = "".join(
        f'<div class="t"><div class="in" style="border-left-color:'
        f'{TV_TONES.get(tone, "#9aa8b3")}">'
        f'<div class="v">{escape(value.split(" ")[0])}'
        f'<span class="u">{escape(" ".join(value.split(" ")[1:]))}</span></div>'
        f'<div class="c">{escape(caption)}</div>'
        f'<div class="s">{escape(sub)}</div></div></div>'
        for value, caption, tone, sub in cards)
    banner = ""
    if snap["agent"].get("holding"):
        banner = ('<div class="ban">Commanding a cheap slot now &mdash; '
                  'this import is at the off-peak rate</div>')
    note = ""
    if sigen.get("error"):
        note = (f'<div class="ban bad">Sigen cloud unavailable &mdash; '
                f'{escape(sigen["error"])}</div>')
    return f"""<!doctype html><html><head><meta charset="utf-8">
<meta http-equiv="refresh" content="{TV_REFRESH_SECONDS}">
<title>Energy {snap['at']:%H:%M}</title>
<style>
html,body {{ margin:0; background:#0e1113; color:#e7ecef; }}
body {{ font-family:Helvetica,Arial,sans-serif; padding:2vw; }}
.top {{ overflow:hidden; margin-bottom:2vw; }}
.top h1 {{ float:left; margin:0; font-size:3vw; font-weight:600; }}
.top .when {{ float:right; font-size:3vw; color:#8b979e; }}
.t {{ float:left; width:25%; }}
.in {{ margin:0 1vw 2vw 0; padding:1.6vw 1.8vw; background:#161a1d;
  height:13vw; overflow:hidden; border-left:.6vw solid #9aa8b3; }}
.v {{ font-size:5.4vw; font-weight:700; line-height:1.05;
  white-space:nowrap; }}
.u {{ font-size:2.4vw; color:#8b979e; margin-left:.6vw; }}
.c {{ font-size:2.2vw; color:#8b979e; margin-top:.5vw; }}
.s {{ font-size:1.8vw; color:#b4bec4; margin-top:.4vw; min-height:2.2vw; }}
.ban {{ clear:both; font-size:2.6vw; padding:1.2vw 1.8vw; margin-bottom:2vw;
  background:#12352b; color:#3fb98c; }}
.ban.bad {{ background:#3a1d18; color:#e0705e; }}
.foot {{ clear:both; font-size:1.6vw; color:#5c6870; }}
</style></head><body>
<div class="top"><h1>8 Sycamore Ave</h1>
<div class="when">{snap['at']:%a %d %b %H:%M}</div></div>
{banner}{note}
{tiles}
<div class="foot">Refreshes every {TV_REFRESH_SECONDS} s &middot; read-only</div>
</body></html>""".encode()


def make_handler(shelly_hosts, log_path, cache, labels=None, history=True,
                 em_host=None, report_cache=None):
    report_cache = report_cache or _KeyedCache(REPORT_CACHE_SECONDS)
    today_report = _Background(
        REPORT_CACHE_SECONDS,
        lambda: report_snapshot("today", shelly_hosts, labels, em_host),
        valid=lambda rep: rep["start"] == datetime.now().date())

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_args):
            pass                                   # quiet by default

        def do_GET(self):                          # noqa: N802
            path = self.path.split("?")[0]
            if path == "/healthz":
                body = b"ok"
                ctype = "text/plain"
            elif path in ("/", "/index.html"):
                snap = cache.get(lambda: snapshot(shelly_hosts, log_path, labels, history))
                body = render(snap, today_report.get())
                ctype = "text/html; charset=utf-8"
            elif path == "/tv":
                snap = cache.get(lambda: snapshot(shelly_hosts, log_path, labels, history))
                body = render_tv(snap)
                ctype = "text/html; charset=utf-8"
            elif path == "/report":
                import urllib.parse as _up
                query = _up.parse_qs(self.path.partition("?")[2])
                period = (query.get("period") or ["today"])[0]
                if period not in dict((p[0], p) for p in PERIODS):
                    period = "today"
                if period == "today":
                    # Today is the front page now; keep old links working.
                    self.send_response(302)
                    self.send_header("Location", "/")
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                # Its own cache: a month total does not change minute to
                # minute, and the Zappi is a call per day.
                snap = report_cache.get(
                    period,
                    lambda: report_snapshot(period, shelly_hosts, labels,
                                            em_host))
                body = render_report(snap)
                ctype = "text/html; charset=utf-8"
            elif path == "/snapshot.json":
                snap = cache.get(lambda: snapshot(shelly_hosts, log_path, labels, history))
                body = json.dumps(snap, default=str, indent=1).encode()
                ctype = "application/json"
            else:
                self.send_error(404)
                return
            self.send_response(200)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    return Handler


def shelly_hosts_from(args) -> list:
    if args.shelly:
        return args.shelly
    try:
        raw = (load_env().get("IOG_SHELLY_HOSTS") or "").strip()
    except ConfigError:
        raw = ""
    raw = raw or os.environ.get("IOG_SHELLY_HOSTS", "")
    return [h.strip() for h in raw.split(",") if h.strip()]


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Local energy dashboard. Read-only.")
    parser.add_argument("--serve", action="store_true")
    parser.add_argument("--once", action="store_true",
                        help="print one snapshot and exit")
    parser.add_argument("--port", type=int, default=8099)
    parser.add_argument("--bind", default="127.0.0.1",
                        help="default is loopback; it has no auth, so think "
                             "before binding it to the LAN")
    parser.add_argument("--shelly", action="append",
                        help="Shelly host or IP; repeatable. Falls back to "
                             "IOG_SHELLY_HOSTS in .env")
    parser.add_argument("--log", default=DEFAULT_LOG)
    parser.add_argument("--labels", default=".shelly-labels.json",
                        help="JSON of friendly names; the Shelly app keeps "
                             "names in Shelly Cloud, not on the device, so a "
                             "LAN-only dashboard cannot read them")
    parser.add_argument("--record", action="store_true",
                        help="append one reading per channel and exit. Put "
                             "this on a timer: a Shelly plug keeps only a "
                             "lifetime counter, so per-period consumption "
                             "has to be differenced, and an hour not "
                             "recorded cannot be recovered")
    parser.add_argument("--no-history", action="store_true",
                        help="skip the tariff/SOC series (one extra cloud "
                             "call per refresh)")
    args = parser.parse_args()

    hosts = shelly_hosts_from(args)
    labels = load_labels(args.labels)
    if args.record:
        path, written, seen = record_shellys(hosts)
        print(f"recorded {written} channel reading(s) from {seen} device(s) "
              f"-> {path}")
        return 0
    history = not args.no_history
    if args.once:
        snap = snapshot(hosts, args.log, labels, history)
        print(json.dumps(snap, default=str, indent=1))
        return 0

    if not args.serve:
        parser.print_help()
        return 2

    cache = _Cache(CACHE_SECONDS)
    em_host = next((h for h, e in (labels or {}).items()
                    if isinstance(e, dict)
                    and any(k.startswith("em1:") for k in e)), None)
    handler = make_handler(hosts, args.log, cache, labels, history, em_host)
    server = ThreadingHTTPServer((args.bind, args.port), handler)
    print(f"dashboard on http://{args.bind}:{args.port}  "
          f"({len(hosts)} Shelly host(s), {len(labels)} label(s), "
          f"log {args.log})")
    # Parse the plug history now, off the request path, so the first report
    # page after a restart is not the one that pays for it.
    threading.Thread(target=load_shelly_history, daemon=True).start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nstopped")
    return 0




# --------------------------------------------------------------------------
# reporting: consumption per period
# --------------------------------------------------------------------------

# Which periods the page offers, in the order they appear. "kind" decides how
# the Sigen totals are fetched: dateFlag=1 is a single DAY and returns zeros
# for a range, dateFlag=2 is a whole MONTH in one call. Asking for a month
# day-by-day would be 30 calls for a number the API already aggregates.
PERIODS = (
    ("today", "Today", "day"),
    ("yesterday", "Yesterday", "day"),
    ("last7", "Last 7 days", "days"),
    ("month", "This month", "month"),
    ("lastmonth", "Last month", "month"),
)


def period_range(name: str, today=None) -> tuple:
    """(start date, end date inclusive, label, kind). Defaults to today."""
    today = today or datetime.now().date()
    label = dict((p[0], p[1]) for p in PERIODS).get(name, "Today")
    kind = dict((p[0], p[2]) for p in PERIODS).get(name, "day")
    if name == "yesterday":
        day = today - timedelta(days=1)
        return day, day, label, kind
    if name == "last7":
        return today - timedelta(days=6), today, label, kind
    if name == "month":
        return today.replace(day=1), today, label, kind
    if name == "lastmonth":
        last_day = today.replace(day=1) - timedelta(days=1)
        return last_day.replace(day=1), last_day, label, kind
    return today, today, label, kind


# --------------------------------------------------------------------------
# finished days are kept, not recomputed
# --------------------------------------------------------------------------

DAY_STORE_FILE = ".day-totals.json"


class DayStore:
    """Totals for days that cannot change any more, in one small JSON file.

    Every report page used to re-ask Sigen, myenergi and Octopus for days
    that finished weeks ago and will never read differently. Each record is
    keyed by source and day; costs also carry a fingerprint of what priced
    them, so editing the rates or fixing the pricing code recomputes them
    rather than serving the old answer.

    It is an OPTIMISATION: every failure here (unreadable file, full disk)
    degrades to "recompute", never to an error on the page. And only a
    result that is known to be final is ever put in -- never an error, never
    a partial day.
    """

    def __init__(self, path=None):
        self._path = path
        self._lock = threading.Lock()
        self._data = None

    def _file(self) -> str:
        return self._path or str(state_path(DAY_STORE_FILE))

    def _ensure(self) -> dict:
        if self._data is None:
            try:
                with io.open(self._file(), encoding="utf-8") as handle:
                    data = json.load(handle)
                self._data = data if isinstance(data, dict) else {}
            except (OSError, ValueError):
                self._data = {}
        return self._data

    def get(self, kind, key, fp=None):
        with self._lock:
            rec = (self._ensure().get(kind) or {}).get(key)
        if not isinstance(rec, dict) or "v" not in rec:
            return None
        if fp is not None and rec.get("fp") != fp:
            return None
        return rec["v"]

    def put_many(self, kind, items, fp=None) -> None:
        if not items:
            return
        with self._lock:
            bucket = self._ensure().setdefault(kind, {})
            for key, value in items.items():
                rec = {"v": value}
                if fp is not None:
                    rec["fp"] = fp
                bucket[key] = rec
            path = self._file()
            tmp = path + ".tmp"
            try:
                # Write beside it and rename, so a crash mid-write leaves the
                # old file intact instead of a half-written one.
                with io.open(tmp, "w", encoding="utf-8") as handle:
                    json.dump(self._data, handle)
                os.replace(tmp, path)
            except OSError:
                pass


DAY_STORE = DayStore()

# Sigen's cloud can backfill a day after the plant was offline, so a day is
# trusted only once it is two days old. The Zappi is read straight from the
# charger and has no such lag.
SIGEN_FINAL_DAYS = 2
ZAPPI_FINAL_DAYS = 1
ZAPPI_FULL_DAY_ROWS = 1300       # per-minute rows; a real day has ~1440
# A day with a gap (the charger was offline for hours: 1173 rows on 6 Sep,
# 9.4 kWh of it real) is still history, once it is old enough that the gap
# is not simply the API being slow. Never kept while it is recent.
ZAPPI_PARTIAL_DAYS = 7


def _days_between(start, end):
    out, day = [], start
    while day <= end:
        out.append(day)
        day += timedelta(days=1)
    return out


def report_sigen(start, end, kind, store=None, today=None) -> dict:
    """Energy totals for the period. One call for a day or a month.

    Finished days (and finished months) come from the day store; only what
    is missing is asked of the cloud, and a good answer is kept.
    """
    store = store or DAY_STORE
    today = today or datetime.now().date()
    final = lambda d: d <= today - timedelta(days=SIGEN_FINAL_DAYS)

    def usable(card) -> bool:
        return bool(card) and any(isinstance(v, (int, float))
                                  for v in card.values())

    try:
        def fetch(s, e, flag):
            data = sigen_get(lambda c: (
                f"data-process/sigen/station/statistics/v1/energy/custom"
                f"?stationId={c.station_id}&startDate={s:%Y%m%d}"
                f"&endDate={e:%Y%m%d}&dateFlag={flag}"
                f"&resourceIds=energy_card")).get("data") or {}
            return {c.get("cardKey"): c.get("value")
                    for c in (data.get("stationCards") or [])}

        if kind == "month":
            # A COMPLETE month, kept under its own key: summing thirty days
            # would be thirty calls, and dateFlag=2 is one.
            done = (start.day == 1 and (end + timedelta(days=1)).day == 1
                    and final(end))
            key = f"M:{start:%Y-%m}"
            if done:
                hit = store.get("sigen", key)
                if hit is not None:
                    return hit
            card = fetch(start, end, 2)
            if done and usable(card):
                store.put_many("sigen", {key: card})
            return card
        if kind == "day":
            key = start.isoformat()
            if final(start):
                hit = store.get("sigen", key)
                if hit is not None:
                    return hit
            card = fetch(start, end, 1)
            if final(start) and usable(card):
                store.put_many("sigen", {key: card})
            return card
        # A span of days: the API returns zeros for a ranged dateFlag=1, so
        # sum the days -- but only fetch the ones not already kept.
        cards = {}
        missing = []
        for day in _days_between(start, end):
            hit = store.get("sigen", day.isoformat()) if final(day) else None
            if hit is not None:
                cards[day] = hit
            else:
                missing.append(day)
        if missing:
            with ThreadPoolExecutor(max_workers=4) as pool:
                got = list(pool.map(lambda d: fetch(d, d, 1), missing))
            keep = {}
            for day, card in zip(missing, got):
                cards[day] = card
                if final(day) and usable(card):
                    keep[day.isoformat()] = card
            store.put_many("sigen", keep)
        total = {}
        for day in _days_between(start, end):
            for key, value in cards[day].items():
                if isinstance(value, (int, float)):
                    total[key] = total.get(key, 0.0) + value
        return total
    except Exception as exc:                          # noqa: BLE001
        return {"error": f"{type(exc).__name__}"}


def report_zappi(start, end, store=None, today=None, client=None) -> dict:
    """Car charging for the period, in kWh.

    myenergi reports JOULES PER MINUTE in h1b/h1d/h2b/... where the suffix is
    b for boost (grid) and d for diverted (surplus solar). Sum only fields
    that match that shape: `hr` and `min` are the timestamp and summing by
    prefix silently counted the hour as energy.
    """
    try:
        store = store or DAY_STORE
        today = today or datetime.now().date()
        days = _days_between(start, end)
        kept = {}
        for d in days:
            if d <= today - timedelta(days=ZAPPI_FINAL_DAYS):
                hit = store.get("zappi", d.isoformat())
                if hit is not None:
                    kept[d] = (hit["grid"], hit["solar"], True)
        todo = [d for d in days if d not in kept]
        if todo and client is None:
            import zappi as zappi_mod
            client = zappi_mod.client_from_env()

        def one(d):
            """One day's joules. Never raises: a month must not fail on a
            single bad day, and myenergi returns nothing for a date before
            the charger was commissioned."""
            try:
                raw = client._get(f"/cgi-jday-Z{client.serial}-"
                                  f"{d.year}-{d.month}-{d.day}")
                rows = raw[next(iter(raw))] if raw else []
            except Exception:                          # noqa: BLE001
                return 0.0, 0.0, False, 0
            grid = solar = 0.0
            for row in rows:
                for key, value in row.items():
                    # h<phase><b|d>: b is boost (grid), d is diverted solar.
                    # Matching on the prefix alone counted `hr`, the HOUR.
                    if len(key) == 3 and key[0] == "h" and key[1].isdigit():
                        if key[2] == "b":
                            grid += value
                        elif key[2] == "d":
                            solar += value
            # A real day, even a quiet one, is ~1440 per-minute rows of zeros
            # (measured). An empty or short answer is the API hiccuping, and
            # keeping THAT would turn a glitch into a permanent zero.
            return grid, solar, True, len(rows)

        # A day at a time is how this API works, so a month is 30 round
        # trips. Sequentially that took long enough to time the page out;
        # concurrently it is one round trip's worth of waiting.
        results = dict(kept)
        if todo:
            with ThreadPoolExecutor(max_workers=8) as pool:
                fetched = list(pool.map(one, todo))
            keep = {}
            for d, (g, sl, ok, nrows) in zip(todo, fetched):
                results[d] = (g, sl, ok)
                full = (nrows >= ZAPPI_FULL_DAY_ROWS
                        or (nrows > 0 and d <= today - timedelta(
                            days=ZAPPI_PARTIAL_DAYS)))
                if (ok and full
                        and d <= today - timedelta(days=ZAPPI_FINAL_DAYS)):
                    keep[d.isoformat()] = {"grid": g, "solar": sl}
            store.put_many("zappi", keep)

        grid = sum(results[d][0] for d in days)
        solar = sum(results[d][1] for d in days)
        return {"grid": grid / 3600000.0, "solar": solar / 3600000.0,
                "total": (grid + solar) / 3600000.0,
                "days": sum(1 for d in days if results[d][2]),
                "days_asked": len(days)}
    except Exception as exc:                          # noqa: BLE001
        return {"error": f"{type(exc).__name__}"}


def report_costs(start, end, log_path, store=None, today=None,
                 fetch=None) -> dict:
    """Money, from costs.py. Never raises.

    Meter readings lag roughly 22 hours, so "today" will be empty or partial
    and that is the meter's doing. Reported as a count of half-hours so the
    page can say how complete it is rather than presenting a third of a day
    as if it were the whole thing.

    A day is KEPT only once it is settled -- every half hour published for
    both import and export, all priced, dispatch windows read -- and only
    ever as a whole-day result, so a range is the sum of its days. Anything
    not yet settled is asked for again each time, because it will change.
    """
    try:
        import costs
        store = store or DAY_STORE
        today = today or datetime.now().date()
        fetch = fetch or costs.report_by_day
        fp = costs.fingerprint()
        schedule = costs.config.rate_schedule()

        days = _days_between(start, end)
        rows = {}
        for d in days:
            if d < today:
                hit = store.get("costs", d.isoformat(), fp)
                if hit is not None:
                    rows[d] = hit
        missing = [d for d in days if d not in rows]
        if missing:
            fresh = fetch(min(missing), max(missing), log_path)
            keep = {}
            for d in missing:
                row = fresh.get(d)
                if row is None:
                    continue
                rows[d] = row
                if d < today and row.get("settled"):
                    keep[d.isoformat()] = row
            store.put_many("costs", keep, fp)
        return costs.combine([rows[d] for d in days if d in rows],
                             start, end, schedule)
    except Exception as exc:                          # noqa: BLE001
        return {"error": f"{type(exc).__name__}: {exc}"[:120]}


def report_daikin(start, end, kind="day") -> dict:
    """Heat pump kWh, from whichever archive daikin.py keeps for that span.

    A WHOLE MONTH must come from the monthly archive, not by summing days.
    The daily archive only began on 2026-09-13 and reaches back a fortnight,
    so asking it for August returned 31 August alone and reported one day as
    a month -- 2 kWh where the real figure was 67. The monthly file has run
    since January 2025 and is authoritative for any complete month.
    """
    out = {"climateControl": 0.0, "domesticHotWaterTank": 0.0, "days": 0}

    if kind == "month" and start.day == 1:
        try:
            monthly = json.loads(io.open(
                state_path(".daikin-consumption.json"), encoding="utf-8").read())
        except (OSError, ValueError):
            monthly = {}
        entry = monthly.get(f"{start.year}-{start.month:02d}")
        if entry:
            for field in ("climateControl", "domesticHotWaterTank"):
                value = entry.get(field)
                if isinstance(value, (int, float)):
                    out[field] = float(value)
            out["days"] = 1
            out["source"] = "monthly archive"
            return out
        # No monthly figure yet: fall through and sum what days we have,
        # which is right for a month still in progress.

    try:
        store = json.loads(io.open(
            state_path(".daikin-daily.json"), encoding="utf-8").read())
    except (OSError, ValueError):
        return {"error": "no daily archive yet"}
    day = start
    while day <= end:
        entry = store.get(day.isoformat())
        if entry:
            out["days"] += 1
            for kind in ("climateControl", "domesticHotWaterTank"):
                value = entry.get(kind)
                if isinstance(value, (int, float)):
                    out[kind] += value
        day += timedelta(days=1)
    return out


def report_snapshot(period, shelly_hosts, labels, em_host=None) -> dict:
    start, end, label, kind = period_range(period)
    out = {"period": period, "label": label, "start": start, "end": end,
           "kind": kind, "labels": labels or {}}
    with ThreadPoolExecutor(max_workers=6) as pool:
        sigen = pool.submit(report_sigen, start, end, kind)
        zap = pool.submit(report_zappi, start, end)
        daikin_f = pool.submit(report_daikin, start, end, kind)
        money = pool.submit(report_costs, start, end, "observe.log")

        out["sigen"] = sigen.result()
        out["zappi"] = zap.result()
        out["daikin"] = daikin_f.result()
        out["costs"] = money.result()
        out["em"] = {}
    history = load_shelly_history()
    begin = datetime.combine(start, datetime.min.time())
    finish = datetime.combine(end + timedelta(days=1), datetime.min.time())
    out["plugs"] = shelly_usage(history, begin, finish)
    out["recording_since"] = history[0]["_t"] if history else None
    return out


def kwh(value, dp=2):
    if value is None:
        return "&mdash;"
    return f"{value:.{dp}f}"


def money_block(c: dict, expected_half_hours: int) -> str:
    """Pounds. The only unit that answers "was any of this worth doing"."""
    if c.get("error"):
        return (f'<p class="empty">Costs unavailable &mdash; '
                f'{escape(c["error"])}</p>')
    got = c.get("half_hours") or 0
    pct_settled = (100.0 * got / expected_half_hours
                   if expected_half_hours else 0.0)

    # THE TWO SERIES SETTLE AT DIFFERENT SPEEDS, and judging them together
    # hides the case that matters. Observed 2026-09-20: import for the 19th
    # was complete (49 half hours) while export stopped at 00:30 that day (2
    # half hours), so the day looked fully settled and the page printed
    # "+GBP 0.00" of export income beside the plant's own record of a day's
    # worth of export. The energy was sold; Octopus had not published it yet.
    #
    # Capped: a day can return 49 half hours at a clock change, or simply an
    # extra boundary row, and "102% settled" reads like a bug.
    expected = expected_half_hours or 1
    imp_pct = min(100.0, 100.0 * (c.get("import_half_hours") or 0) / expected)
    exp_pct = min(100.0, 100.0 * (c.get("export_half_hours") or 0) / expected)
    export_settling = exp_pct < 90 and c.get("export_half_hours") is not None
    import_settling = imp_pct < 90 and c.get("import_half_hours") is not None

    def amount_for(kind, pct, kwh_value, money_value, sign):
        """kWh and money for one series, or a plain statement that it is late.

        MEASURED 2026-09-22: import lags 13.9 h and export 37.9 h. Today held
        2 of 48 import half hours and 0 export; yesterday 48 import and 2
        export. So neither series settles the same day, and export does not
        settle the next one either.

        A number built from 4% of a day is not a small version of the truth,
        it is a different number -- 11.27 kWh against the plant's own 39.47 --
        and a 0.00 is a claim that nothing was earned. Below a quarter of the
        period, say it is not published instead.
        """
        if pct < 25:
            return (kind, "&mdash;", "not published yet")
        return (f"{kind} so far" if pct < 90 else kind,
                f"{kwh_value:.2f} kWh",
                f"{sign}&pound;{money_value:.2f}"
                + (f' <span class="settled">{pct:.0f}% settled</span>'
                   if pct < 90 else ""))

    # Below this, the figures cover so little of the period that showing them
    # as a headline invites a comparison they cannot survive -- the owner
    # reasonably read "+GBP 0.68" against 40 kWh of plant-measured export and
    # concluded revenue was low, when in fact a tenth of the day had settled.
    if pct_settled < 25:
        rows = "".join(
            f'<div class="mrow"><div class="label">{name}</div>'
            f'<div class="value">{kwh_text}</div>'
            f'<div class="value">{amount}</div></div>'
            for name, kwh_text, amount in (
                amount_for("Imported", imp_pct, c["import_kwh"],
                           c["import_cost"], "&minus;"),
                amount_for("Exported", exp_pct, c["export_kwh"],
                           c["export_income"], "+")))
        return (f'<div class="money"><div class="mbig settling">Not settled '
                f'yet</div><div class="cap">{pct_settled:.0f}% of this period '
                f'has reached the meter</div></div>{rows}'
                f'<p class="empty">Measured lag: import about 14 hours, '
                f'export about 38, so a day is only fully priced two days '
                f'later. An empty line here means unpublished, not unearned '
                f'&mdash; the plant\'s own figures under Balance are measured '
                f'now.</p>')

    # THE TWO SERIES SETTLE AT DIFFERENT SPEEDS, and judging them together
    # hides the case that matters. Observed 2026-09-20: import for the 19th
    # was complete (49 half hours) while export stopped at 00:30 that day (2
    # half hours), so the day looked fully settled and the page printed
    # "+GBP 0.00" of export income beside the plant's own record of a day's
    # worth of export. The energy was sold; Octopus had not published it yet.
    expected = expected_half_hours or 1
    # Capped: a day can return 49 half hours at a clock change, or simply an
    # extra boundary row, and "102% settled" reads like a bug.
    imp_pct = min(100.0, 100.0 * (c.get("import_half_hours") or 0) / expected)
    exp_pct = min(100.0, 100.0 * (c.get("export_half_hours") or 0) / expected)
    export_settling = exp_pct < 90 and c.get("export_half_hours") is not None
    import_settling = imp_pct < 90 and c.get("import_half_hours") is not None

    note = ""
    settled = ""
    if got < expected_half_hours * 0.9:
        # Not an error: Octopus publishes meter readings about 22 hours late.
        pct = 100.0 * got / expected_half_hours if expected_half_hours else 0
        settled = (f'<span class="settled">{pct:.0f}% settled</span>')
        note = ('<p class="empty">Octopus publishes meter readings about a '
                'day late, so recent periods fill in afterwards.</p>')
    if export_settling and not note:
        note = (f'<p class="empty">Export settles later than import &mdash; '
                f'{exp_pct:.0f}% of this period\'s export half hours have '
                f'reached the meter against {imp_pct:.0f}% of import, so the '
                f'income here is not yet what was earned. Compare the plant\'s '
                f'own figures under Balance.</p>')

    net = c.get("net", 0.0)
    # Negative net means income exceeded cost.
    days = max(1, expected_half_hours // 48)
    per_day = abs(net) / days
    compare = (f'{"+" if net < 0 else "&minus;"}&pound;{per_day:.2f} a day'
               if days > 1 else "")
    if export_settling and not import_settling:
        # A net of import minus an export that has not been published is not
        # a net of anything. Show the half that IS settled and say so.
        headline = (f'<div class="money bad"><div class="mbig">'
                    f'&minus;&pound;{c["import_cost"]:.2f}'
                    f'<span class="settled">import only</span></div>'
                    f'<div class="cap">import settled &middot; export still '
                    f'settling ({exp_pct:.0f}% of half hours)</div></div>')
    else:
        headline = (f'<div class="money {"good" if net < 0 else "bad"}">'
                    f'<div class="mbig">{"+" if net < 0 else "&minus;"}'
                    f'&pound;{abs(net):.2f}{settled}</div>'
                    f'<div class="cap">{"net income" if net < 0 else "net cost"}'
                    f'{" &middot; " + compare if compare else ""}</div></div>')

    rows = [
        ("Imported", f"{c['import_kwh']:.2f} kWh",
         f"&minus;&pound;{c['import_cost']:.2f}", "bad"),
        ("&nbsp;&nbsp;at off-peak", f"{c['cheap_kwh']:.2f} kWh",
         f"@ {c['off_peak_p']:.2f}p", ""),
        ("&nbsp;&nbsp;at peak", f"{c['peak_kwh']:.2f} kWh",
         f"@ {c['peak_p']:.3f}p", ""),
        amount_for("Exported", exp_pct, c["export_kwh"],
                   c["export_income"], "+") + ("good",),
    ]
    if c.get("export_unpriced_kwh"):
        rows.append(("&nbsp;&nbsp;unpriced",
                     f"{c['export_unpriced_kwh']:.2f} kWh",
                     "no rate published", ""))
    table = "".join(
        f'<div class="mrow"><div class="label">{name}</div>'
        f'<div class="value">{kwh}</div>'
        f'<div class="value {tone}">{amount}</div></div>'
        for name, kwh, amount, tone in rows)

    extra = ""
    if c.get("vs_all_peak"):
        extra = (f'<p class="empty">Off-peak import would have cost '
                 f'&pound;{c["vs_all_peak"]:.2f} more at the peak rate '
                 f'(upper bound &mdash; without a battery the house would '
                 f'not have imported the same kWh).</p>')
    return headline + table + extra + (
        '<p class="empty">Unit rates only; standing charges are not '
        'included, so this will not reconcile with a bill on its own.</p>'
        + note)


# The balance chart draws the WHOLE PROPERTY from two instruments that
# together cover it exactly: the plant's own CT, and the Zappi's meter.
#
# The correction is the whole trick. The charger is wired OUTSIDE the plant CT
# by design, so that CT understates import by whatever the car drew, and
# overstates export by the solar the Zappi diverted into the car -- it saw that
# energy leave and assumed it went to the grid. Put both back:
#
#     grid_in  = FROM_GRID + zappi.grid
#     grid_out = TO_GRID   - zappi.solar
#
# and the residual collapses to (FROM_SOLAR + FROM_GRID + FROM_BATTERY) -
# (TO_LOAD + TO_GRID + TO_BATTERY), which is zero because TO_LOAD is itself
# derived from the other three. So the bars close exactly, on every period,
# with the car included and no coverage arithmetic anywhere.
#
# OCTOPUS'S SETTLEMENT METER IS A CROSS-CHECK SENTENCE, NEVER A BAR WIDTH, and
# that is a correction of a real bug rather than a preference. It lags, so its
# coverage runs behind the plant's: measured 2026-09-23, 100% for Yesterday and
# Last month but 86% for Last 7 days and 96% for This month. Drawing a
# part-published grid leg against fully-published solar and battery figures
# turned the unsettled tail into a 14% "unaccounted" slice -- inventing a
# missing flow on three of the five tabs. Coverage may gate a sentence; it must
# never gate a width.
#
# The residual is still drawn when it appears, rather than absorbed into the
# house figure. House is the one quantity here that is derived rather than
# measured, and quietly parking an error inside it is exactly how `loadPower`
# came to be believed for months.
BALANCE_MIN_GAP = 0.05           # kWh; below this the residual is not drawn
BALANCE_LABEL_PCT = 4.0          # narrower slices carry no inline number
BALANCE_SETTLED_PCT = 99.0       # below this the cross-check prints no numbers


def balance(rep: dict, expected_half_hours: int):
    """Whole-property energy balance, or None if it cannot be drawn."""
    s = rep.get("sigen") or {}
    if s.get("error"):
        return None
    need = ("FROM_SOLAR", "TO_LOAD", "FROM_GRID", "TO_GRID",
            "TO_BATTERY", "FROM_BATTERY")
    if any(not isinstance(s.get(k), (int, float)) for k in need):
        return None

    z = rep.get("zappi") or {}
    car_grid, car_solar, car_total = None, None, None
    if not z.get("error"):
        car_grid, car_solar, car_total = z.get("grid"), z.get("solar"), z.get("total")
    has_car = all(isinstance(v, (int, float))
                  for v in (car_grid, car_solar, car_total))

    grid_in, grid_out = float(s["FROM_GRID"]), float(s["TO_GRID"])
    in_detail = f"{grid_in:.2f} plant CT"
    out_detail = f"{grid_out:.2f} plant CT"
    if has_car:
        in_detail += f" + {float(car_grid):.2f} car"
        out_detail += f" less {float(car_solar):.2f} diverted to the car"
        grid_in += float(car_grid)
        # Clamped: on a low-export day the diverted figure can exceed the
        # plant's export, and a negative bar width is nonsense. Whatever the
        # clamp swallows reappears in the residual, which is the point of it.
        grid_out = max(0.0, grid_out - float(car_solar))

    ins = [("Solar", float(s["FROM_SOLAR"]), "solar", None),
           ("Grid import", grid_in, "grid", in_detail),
           ("Battery", float(s["FROM_BATTERY"]), "batt", None)]
    outs = [("House", float(s["TO_LOAD"]), "house", None)]
    if has_car:
        outs.append(("Car", float(car_total), "ev",
                     f"{float(car_grid):.2f} from grid, "
                     f"{float(car_solar):.2f} diverted solar"))
    outs.append(("Grid export", grid_out, "grid", out_detail))
    outs.append(("Battery", float(s["TO_BATTERY"]), "batt", None))

    gap = sum(v for _, v, _, _ in ins) - sum(v for _, v, _, _ in outs)
    if gap > BALANCE_MIN_GAP:
        outs.append(("Unaccounted", gap, "gap", None))
    elif gap < -BALANCE_MIN_GAP:
        ins.append(("Unaccounted", -gap, "gap", None))

    total = max(sum(v for _, v, _, _ in ins), sum(v for _, v, _, _ in outs))
    if total <= 0:
        return None

    c = rep.get("costs") or {}
    expected = max(1, expected_half_hours)
    pct = min(100.0, 100.0 * min(c.get("import_half_hours") or 0,
                                 c.get("export_half_hours") or 0) / expected)
    settle = None
    if isinstance(c.get("import_kwh"), (int, float)):
        settle = {"pct": pct, "complete": pct >= BALANCE_SETTLED_PCT,
                  "import_kwh": c.get("import_kwh"),
                  "export_kwh": c.get("export_kwh"),
                  "our_in": grid_in, "our_out": grid_out}

    return {"ins": ins, "outs": outs, "total": total, "gap": gap,
            "car": has_car, "settle": settle}


def balance_block(bal) -> str:
    """Two proportional bars. No split between sources and sinks is implied,
    because the data cannot support one -- six totals that balance exactly
    leave two degrees of freedom, so any Sankey ribbon would be a convention
    presented as a measurement."""
    if not bal:
        return ('<p class="muted">Not enough of this period has been measured '
                'to draw a balance yet.</p>')

    def side(items, caption):
        segs, keys = [], []
        for name, value, tone, detail in items:
            pct = 100.0 * value / bal["total"]
            flat = f"{name}: {value:.2f} kWh, {pct:.1f}%"
            tip = (f'<b>{escape(name)}</b> &middot; {value:.2f} kWh '
                   f'&middot; {pct:.1f}%')
            if detail:
                flat += f" ({detail})"
                tip += f'<br><i>{escape(detail)}</i>'
            inner = (f'<span class="sv">{value:.1f}</span>'
                     if pct >= BALANCE_LABEL_PCT else "")
            segs.append(f'<div class="seg s-{tone}" style="flex:{value:.4f}" '
                        f'tabindex="0" aria-label="{escape(flat)}">{inner}'
                        f'<span class="tip">{tip}</span></div>')
            keys.append(f'<li><i class="k-{tone}"></i>{escape(name)} '
                        f'<b>{value:.2f}</b> '
                        f'<span class="pc">{pct:.0f}%</span></li>')
        return (f'<div class="barrow"><div class="cap2">{caption}</div>'
                f'<div class="bar">{"".join(segs)}</div>'
                f'<ul class="keys">{"".join(keys)}</ul></div>')

    if bal["car"]:
        note = ('Grid figures are the <b>plant\'s own CT with the car folded '
                'in</b> from the Zappi\'s meter. The charger is wired outside '
                'that CT, so its draw is added to import and the solar it '
                'diverted is taken back off export &mdash; which is why the '
                'two bars balance exactly.')
    else:
        note = ('Grid figures are the <b>plant\'s own CT</b>. The car is wired '
                'outside that CT and the charger did not report, so it is not '
                'counted here.')

    gap = abs(bal["gap"])
    if gap > BALANCE_MIN_GAP:
        note += (f' The hatched {gap:.2f} kWh &mdash; '
                 f'{100.0 * gap / bal["total"]:.1f}% of throughput &mdash; is '
                 f'what the two instruments disagree by. It is shown rather '
                 f'than folded into the house figure, which is derived rather '
                 f'than measured.')

    st = bal["settle"]
    if st and st["complete"] and isinstance(st["export_kwh"], (int, float)):
        def drift(theirs, ours):
            return f"{100.0 * (theirs - ours) / ours:+.0f}%" if ours else "n/a"
        note += (f' Cross-check: Octopus\'s settlement meter read '
                 f'{st["import_kwh"]:.2f} kWh in and {st["export_kwh"]:.2f} '
                 f'out over the same period &mdash; '
                 f'{drift(st["import_kwh"], st["our_in"])} and '
                 f'{drift(st["export_kwh"], st["our_out"])} against the bars '
                 f'above. Different instruments; the billed figures are the '
                 f'ones in Money.')
    elif st:
        note += (f' Octopus\'s settlement meter has published '
                 f'{st["pct"]:.0f}% of this period, too little to compare '
                 f'against.')

    return (side(bal["ins"], "In &mdash; where it came from")
            + side(bal["outs"], "Out &mdash; where it went")
            + f'<p class="muted">Both bars total {bal["total"]:.2f} kWh. '
            + note + '</p>')


def report_circuits(rep: dict) -> dict:
    """Circuit name -> kWh over the report's period, named as the live page
    names them."""
    named = {}

    def add(name, value):
        if isinstance(value, (int, float)):
            named[str(name)] = named.get(str(name), 0.0) + float(value)
        else:
            named.setdefault(str(name), value)

    for channel, value in (rep.get("em") or {}).items():
        name = channel
        for _host, entry in (rep["labels"] or {}).items():
            if isinstance(entry, dict) and channel in entry:
                name = entry[channel]
        add(name, value)
    for (host, channel), value in (rep.get("plugs") or {}).items():
        entry = (rep["labels"] or {}).get(host)
        name = entry if isinstance(entry, str) else (
            entry.get(channel, f"{host} {channel}")
            if isinstance(entry, dict) else f"{host} {channel}")
        add(name, value)
    return named


def render_report(rep: dict) -> bytes:
    tabs = nav_links(rep["period"])

    s = rep["sigen"]
    if s.get("error"):
        sigen_rows = (f'<tr><td colspan="2" class="muted">unavailable '
                      f'&mdash; {escape(s["error"])}</td></tr>')
    else:
        sigen_rows = "".join(
            f'<tr><td class="label">{escape(title)}</td>'
            f'<td class="value">{kwh(s.get(key))} kWh</td></tr>'
            for key, title in (("FROM_SOLAR", "Solar generated"),
                               ("TO_LOAD", "House consumed"),
                               ("FROM_GRID", "Imported (plant CT)"),
                               ("TO_GRID", "Exported (plant CT)"),
                               ("TO_BATTERY", "Into battery"),
                               ("FROM_BATTERY", "Out of battery"))
            if s.get(key) is not None)

    z = rep["zappi"]
    if z.get("error"):
        zap = (f'<tr><td class="label">Car (Zappi)</td>'
               f'<td class="value muted">{escape(z["error"])}</td></tr>')
    else:
        zap = (f'<tr><td class="label">Car (Zappi)<br>'
               f'<span class="note">{kwh(z.get("grid"))} from grid, '
               f'{kwh(z.get("solar"))} diverted solar</span></td>'
               f'<td class="value">{kwh(z.get("total"))} kWh</td></tr>')

    d = rep["daikin"]
    if d.get("error"):
        heat = (f'<tr><td class="label">Heat pump</td>'
                f'<td class="value muted">{escape(d["error"])}</td></tr>')
    else:
        heat = (f'<tr><td class="label">Heat pump &mdash; space heating</td>'
                f'<td class="value">{kwh(d.get("climateControl"))} kWh</td></tr>'
                f'<tr><td class="label">Heat pump &mdash; hot water</td>'
                f'<td class="value">{kwh(d.get("domesticHotWaterTank"))} kWh'
                f'</td></tr>')
        if d.get("source") != "monthly archive" and rep["kind"] == "month":
            heat += (f'<tr><td colspan="2" class="muted">summed from '
                     f'{d.get("days", 0)} archived day(s) &mdash; the month is '
                     f'not complete in the monthly archive yet</td></tr>')
        if d.get("days", 0) == 0:
            heat += ('<tr><td colspan="2" class="muted">no daily figures '
                     'archived for this period yet</td></tr>')

    # Alphabetical by the name you actually see, not by the raw channel key --
    # sorting on the key ordered them by "em1:0", "em1:1", "switch:0", which is
    # the wiring order and means nothing to a reader. Meters and plugs are
    # merged into one sequence for the same reason: two separately sorted runs
    # in one table reads as unsorted. Case-insensitive, with the name as the
    # tiebreak so the order is stable rather than dependent on dict insertion.
    # Rows that share a display name are ONE thing measured on several
    # channels -- a two-relay device under a single string label -- so they are
    # summed rather than listed twice. Same rule as the live page; see
    # shelly_rows. A dict label in .shelly-labels.json keeps them apart.
    named = report_circuits(rep)

    # Heating & cooling, grouped as on the live page: the heat pump's two
    # Daikin figures plus the air-con circuits named in DASHBOARD_HVAC_CIRCUITS,
    # which then leave the circuit list so nothing is shown twice.
    hvac = hvac_names(rep.get("labels"))
    ac = sorted(((n, v) for n, v in named.items() if n in hvac),
                key=lambda r: (r[0].lower(), r[0]))
    heat += "".join(f'<tr><td class="label">{escape(n)}</td>'
                    f'<td class="value">{kwh(v)} kWh</td></tr>' for n, v in ac)
    parts = [] if d.get("error") else [d.get("climateControl"),
                                         d.get("domesticHotWaterTank")]
    parts += [v for _n, v in ac]
    if parts and all(isinstance(v, (int, float)) for v in parts):
        heat += (f'<tr class="total"><td class="label"><b>Total</b></td>'
                 f'<td class="value"><b>{kwh(sum(parts))} kWh</b></td></tr>')

    circuits = [f'<tr><td class="label">{escape(name)}</td>'
                f'<td class="value">{kwh(value)} kWh</td></tr>'
                for name, value in sorted(named.items(),
                                          key=lambda r: (r[0].lower(), r[0]))
                if name not in hvac]
    loss = battery_losses(None, rep)[1]
    circuits.append(
        f'<tr><td class="label est">Battery conversion losses<br><span class="note">'
        f'estimate: {AC_ROUND_TRIP:.0%} measured round trip</span></td>'
        f'<td class="value">{kwh(loss)} kWh</td></tr>')
    left, why = report_unaccounted(rep)
    circuits.append(
        f'<tr class="total"><td class="label"><b>Unaccounted</b><br><span class="note">'
        f'house total minus all circuits above, heating &amp; cooling and '
        f'battery losses'
        f'{" &mdash; " + escape(why) if why else ""}</span></td>'
        f'<td class="value">{kwh(left)} kWh</td></tr>')
    since = rep.get("recording_since")
    if not rep.get("plugs"):
        note = ("plug history starts when the recorder does"
                if not since else
                f"recording since {since:%d %b %H:%M}; not enough yet "
                f"for this period")
        circuits.append(f'<tr><td colspan="2" class="muted">{escape(note)}'
                        f'</td></tr>')

    return f"""<!doctype html><html><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1,viewport-fit=cover">
<title>Energy &middot; {escape(rep['label'])}</title>
<style>
:root {{ color-scheme: light dark; --line:#8883; --muted:#8886;
  {SERIES_COLOURS} --gap:#8b969d;
  /* The tooltip needs its OWN colours. This page sets no --bg or --text -- it
     rides the browser's default light/dark body colours -- so the tip was
     styled `background:var(--text)` against variables that do not exist here,
     resolved to nothing, and rendered as transparent text over the heading.
     Invisible in the HTML, obvious the moment it was hovered in a browser.
     Inverted against the page in each mode, so it reads as an overlay. */
  --tipbg:#1e252a; --tipfg:#f4f7f9; }}
@media (prefers-color-scheme: dark) {{
  :root {{ --tipbg:#e9eef1; --tipfg:#10161a; }}
}}
body {{ font:15px/1.5 -apple-system, system-ui, sans-serif; margin:0;
        padding:1.2rem; max-width:780px; }}
/* The hover layer is CSS only. test_dashboard.py fails the build if a
   <script> tag ever appears on this page, and that rail is worth more than a
   tooltip library -- the page has to render over an SSH tunnel with nothing
   installed. tabindex makes it reachable by keyboard and by tap, where :hover
   never fires.

   The tip is anchored to the SEGMENT. A first version anchored it to the row
   instead, to dodge a narrow end segment pushing it off a phone screen, and
   that was plainly wrong the moment it was looked at in a browser: hovering
   the 6%-wide Solar slice at the far left put its tooltip in the middle of
   the row, floating over Grid import, and high enough to cross the section
   heading. It read as belonging to the wrong slice.

   The overflow problem it was dodging is instead solved by clamping the two
   ends -- first segment aligns its tip left, last aligns right -- so nothing
   can leave the page and every tip still points at what it describes. */
.barrow {{ margin:0 0 1.1rem; }}
.cap2 {{ font-size:.68rem; font-weight:700; letter-spacing:.13em;
  text-transform:uppercase; color:var(--muted); margin-bottom:.35rem; }}
.bar {{ display:flex; gap:2px; height:46px; }}
.seg {{ border-radius:3px; display:flex; align-items:center;
  justify-content:center; min-width:0; cursor:default; position:relative; }}
.seg:first-child {{ border-radius:5px 3px 3px 5px; }}
.seg:last-child {{ border-radius:3px 5px 5px 3px; }}
.sv {{ font-size:12.5px; font-weight:700; color:#fff; padding:0 3px;
  overflow:hidden; white-space:nowrap; }}
.seg:focus {{ outline:2px solid var(--text); outline-offset:2px; }}
.tip {{ position:absolute; left:50%; bottom:calc(100% + 9px);
  --slide:3px; transform:translateX(-50%) translateY(var(--slide));
  background:var(--tipbg); color:var(--tipfg); padding:.42rem .6rem;
  border-radius:7px; font-size:.78rem; line-height:1.4; text-align:center;
  width:max-content; max-width:min(17rem, 78vw); opacity:0;
  pointer-events:none; z-index:6;
  transition:opacity .12s ease, transform .12s ease;
  box-shadow:0 3px 10px rgba(0,0,0,.28); }}
.tip b {{ font-weight:700; }}
.tip i {{ font-style:normal; opacity:.72; }}
/* The pointer, so the tip is tied to its slice by shape and not only by
   proximity -- adjacent slices are only 2px apart. */
.tip::after {{ content:""; position:absolute; top:100%; left:50%;
  margin-left:-5px; border:5px solid transparent;
  border-top-color:var(--tipbg); }}
/* Clamp the ends so a tip can never leave the page. The arrow stays over the
   slice even though the box no longer centres on it. */
.seg:first-child .tip {{ left:0; transform:translateX(0)
  translateY(var(--slide)); }}
.seg:first-child .tip::after {{ left:16px; }}
.seg:last-child .tip {{ left:auto; right:0; transform:translateX(0)
  translateY(var(--slide)); }}
.seg:last-child .tip::after {{ left:auto; right:11px; }}
.seg:hover .tip, .seg:focus .tip {{ opacity:1; --slide:0px; }}
@media (hover:none) {{ .tip {{ transition:none; }} }}
/* On a phone the end-clamps are not enough: they only rescue the first and
   last slice, and a tip centred on a NARROW MIDDLE slice still runs off the
   screen -- at 400px the bar is ~368px and a tip up to 272px, so the 6%-wide
   Car slice would hang off the left edge. Below 560px the tip therefore spans
   the whole row and drops its arrow: at that size the finger is already on
   the slice, so pointing at it adds nothing that touch has not said. .seg
   goes static so the tip resolves against .barrow instead of the slice, and
   the end-clamps are explicitly undone -- they are more specific than .tip
   and would otherwise survive. */
@media (max-width:560px) {{
  .barrow {{ position:relative; }}
  .seg {{ position:static; }}
  .seg .tip, .seg:first-child .tip, .seg:last-child .tip {{
    left:0; right:0; width:auto; max-width:none;
    transform:translateY(var(--slide)); }}
  .tip::after {{ display:none; }}
  .seg:hover .tip, .seg:focus .tip {{ transform:translateY(0); }}
}}
.s-solar {{ background:var(--solar); }} .s-grid {{ background:var(--grid); }}
.s-batt {{ background:var(--batt); }} .s-house {{ background:var(--house); }}
.s-ev {{ background:var(--ev); }}
.s-gap {{ background:repeating-linear-gradient(45deg, var(--gap) 0 3px,
  transparent 3px 6px); border:1px solid var(--gap); }}
.keys {{ list-style:none; display:flex; flex-wrap:wrap; gap:.15rem 1.1rem;
  margin:.45rem 0 0; padding:0; font-size:.85rem; }}
.keys li {{ display:flex; align-items:center; gap:.36rem;
  color:var(--muted); }}
.keys b {{ color:inherit; font-weight:650; }}
.keys .pc {{ font-variant-numeric:tabular-nums; }}
.keys i {{ width:10px; height:10px; border-radius:2.5px;
  display:inline-block; flex:none; }}
.k-solar {{ background:var(--solar); }} .k-grid {{ background:var(--grid); }}
.k-batt {{ background:var(--batt); }} .k-house {{ background:var(--house); }}
.k-ev {{ background:var(--ev); }}
.k-gap {{ background:repeating-linear-gradient(45deg, var(--gap) 0 2px,
  transparent 2px 4px); outline:1px solid var(--gap); outline-offset:-1px; }}
h1 {{ font-size:1.1rem; margin:0 0 .1rem; font-weight:600; }}
h2 {{ font-size:.78rem; text-transform:uppercase; letter-spacing:.09em;
      margin:1.6rem 0 .4rem; color:var(--muted); font-weight:600; }}
nav {{ margin:.9rem 0 .2rem; display:flex; flex-wrap:wrap; gap:.4rem; }}
nav a {{ padding:.28rem .7rem; border:1px solid var(--line); border-radius:5px;
         text-decoration:none; color:inherit; font-size:.9rem; }}
nav a.on {{ background:#4a9; color:#fff; border-color:#4a9; font-weight:600; }}
table {{ border-collapse:collapse; width:100%; }}
td {{ padding:.34rem 0; border-bottom:1px solid var(--line); }}
.label {{ width:62%; }}
.money {{ margin:.2rem 0 .9rem; }}
.mbig.settling {{ color:var(--muted); font-size:1.5rem; }}
.settled {{ font-size:.72rem; font-weight:600; color:var(--muted);
  margin-left:.55rem; vertical-align:middle; }}
.mbig {{ font-size:2rem; font-weight:680; letter-spacing:-.02em;
  font-variant-numeric:tabular-nums; line-height:1.05; }}
.money.good .mbig {{ color:#1e6b34; }}
.money.bad .mbig {{ color:#b3261e; }}
.mrow {{ display:grid; grid-template-columns:1fr 6.5rem 6.5rem; gap:.5rem;
  padding:.3rem 0; border-bottom:1px solid var(--line); }}
.mrow .good {{ color:#1e6b34; }} .mrow .bad {{ color:#b3261e; }}
@media (max-width:560px) {{
  .mrow {{ grid-template-columns:1fr 5.4rem 5.4rem; font-size:.9rem; }}
}}
.value {{ text-align:right; font-variant-numeric:tabular-nums;
          font-weight:600; }}
.note, .muted {{ color:var(--muted); font-size:.88rem; font-weight:400; }}
footer {{ margin-top:2rem; color:var(--muted); font-size:.82rem; }}
</style></head><body>
<h1>Energy report &mdash; {escape(rep['label'])}</h1>
<p class="muted">{rep['start']:%a %d %b} &ndash; {rep['end']:%a %d %b} &middot;
<a href="/" style="color:inherit">live view</a></p>
<nav>{tabs}</nav>

<h2>Money</h2>
{money_block(rep.get("costs") or {}, max(1, (rep["end"] - rep["start"]).days * 48 + 48))}

<h2>Balance</h2>
{balance_block(balance(rep, max(1, (rep["end"] - rep["start"]).days * 48 + 48)))}

<h2>Plant</h2>
<p class="muted">Measured by the SigenStor's own CT, over the whole period.
Money above uses Octopus's settlement meter and only settled half-hours, so
the two import and export figures are different instruments answering
different questions and will not match.</p>
<table>{sigen_rows}</table>

<h2>Heating &amp; cooling</h2>
<table>{heat}</table>

<h2>Car</h2>
<table>{zap}</table>

<h2>Circuits</h2>
<table>{"".join(circuits)}</table>

<footer>
Plant totals come from the Sigen cloud &mdash; one call for a day or a whole
month. Circuits metered by the Pro 3EM come from the device's own two months
of minute data. The plugs keep only a lifetime counter, so their figures are
differenced from recorded readings and only cover the period since recording
began. Heat pump figures come from the daily buckets Daikin keeps for a
rolling fortnight, archived locally so they outlive it.
</footer>
</body></html>""".encode("utf-8")

if __name__ == "__main__":
    raise SystemExit(main())
