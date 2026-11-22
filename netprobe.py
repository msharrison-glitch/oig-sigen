#!/usr/bin/env python3
"""
Find out WHY the NAS loses DNS in the evening. READ-ONLY, and separate from
the agent on purpose: a bug here must not be able to touch the plant.

Every INTERVAL seconds (default 20) it takes one sample and appends a line to
`netprobe.log` beside the scripts:

    sys   a lookup through the SAME path the agent uses (getaddrinfo)
    ns    a direct DNS query to the nameserver in /etc/resolv.conf
    rt    a direct DNS query to the router, if the router answers DNS at all
    gw    a TCP connect to the router (proves the LAN path; a refusal counts)
    load  1-minute load average        io    % of CPU time in IO wait
    swapmb swap in use                 lag   how late the sleep woke us

and `--report` reads it back and classifies every sample:

    STALL       the probe itself woke seconds late: the NAS was starved, so
                every other number from that moment is suspect
    LAN         cannot reach the router at all
    RESOLVER    the system lookup failed while the direct query worked
    WAN-DNS     the nameserver is not answering but the router is
    UPSTREAM    the router is reachable yet internet DNS is not answering
    ROUTER-DNS  only the router's own DNS is down (the agent never uses it)
    SLOW        everything answered but something took over a second

The two hypotheses this separates, from docs on 2026-11-22: 54 of 117
DNS-failure minutes since 29 Oct coincided with a Modbus timeout to the
plant, a purely local connection, so the NAS being starved is as likely as the
internet. STALL and LAN point at the NAS and the local network; UPSTREAM and
WAN-DNS point at the router and the broadband.

    python3 netprobe.py                 # run the loop (stays in the foreground)
    python3 netprobe.py --once          # one sample, printed, nothing written
    python3 netprobe.py --report        # summarise netprobe.log
    python3 netprobe.py --report --days 3

Unix only (it reads /proc and checks a pid with os.kill). Stdlib only. It
never talks to the plant, Octopus's API, or any account: a DNS lookup of a
public hostname and a TCP connect to the router are all it sends.
"""

from __future__ import annotations

import argparse
import datetime as dt
import os
import random
import signal
import socket
import struct
import sys
import threading
import time
from collections import Counter

from config import state_path

LOG_FILE = "netprobe.log"
PID_FILE = ".netprobe.pid"
MAX_LOG_BYTES = 8 * 1024 * 1024     # one rotated copy kept: ~2 weeks at 20 s

# Public names the agent actually looks up. Rotated so one record's TTL or a
# bad cache entry cannot hide a pattern.
NAMES = ["api.octopus.energy", "api-eu.sigencloud.com",
         "api.onecta.daikineurope.com"]

DEFAULT_ROUTER = "192.168.2.1"
SLOW_MS = 1000.0
STALL_SECONDS = 3.0
EPISODE_GAP = dt.timedelta(seconds=90)

NA = "NA"            # this probe does not apply (router has no DNS, no /proc)

GAI_NAMES = {-2: "EAI_NONAME", -3: "EAI_AGAIN", -4: "EAI_FAIL"}


# --------------------------------------------------------------------------
# probes
# --------------------------------------------------------------------------

def build_query(name: str, qid: int) -> bytes:
    header = struct.pack(">HHHHHH", qid, 0x0100, 1, 0, 0, 0)
    labels = b"".join(bytes([len(p)]) + p.encode("ascii")
                      for p in name.rstrip(".").split("."))
    return header + labels + b"\x00" + struct.pack(">HH", 1, 1)


def is_reply(data: bytes, qid: int) -> bool:
    """A response to OUR query. Any rcode counts: an NXDOMAIN still proves the
    server is up and answering, which is all this measures."""
    return (len(data) >= 12
            and struct.unpack(">H", data[:2])[0] == qid
            and bool(data[2] & 0x80))


def query_dns(server: str, name: str, timeout: float = 2.0,
              port: int = 53) -> tuple:
    """(milliseconds, None) on a reply, (None, reason) on none."""
    qid = random.randint(0, 0xFFFF)
    packet = build_query(name, qid)
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    start = time.monotonic()
    deadline = start + timeout
    try:
        sock.sendto(packet, (server, port))
        while True:
            left = deadline - time.monotonic()
            if left <= 0:
                return None, "timeout"
            sock.settimeout(left)
            data, _ = sock.recvfrom(512)
            if is_reply(data, qid):
                return (time.monotonic() - start) * 1000.0, None
            # a stray or late packet for some other query: keep waiting
    except socket.timeout:
        return None, "timeout"
    except OSError as exc:
        return None, type(exc).__name__
    finally:
        sock.close()


def probe_system(name: str, timeout: float = 12.0) -> tuple:
    """The lookup the agent's own urllib calls make, through the system
    resolver. Run in a thread so a hung resolver cannot hang the probe."""
    out: dict = {}

    def work() -> None:
        start = time.monotonic()
        try:
            socket.getaddrinfo(name, 443, type=socket.SOCK_STREAM)
            out["ms"] = (time.monotonic() - start) * 1000.0
        except socket.gaierror as exc:
            out["err"] = GAI_NAMES.get(exc.errno, f"gai{exc.errno}")
        except OSError as exc:
            out["err"] = type(exc).__name__

    thread = threading.Thread(target=work, daemon=True)
    thread.start()
    thread.join(timeout)
    if thread.is_alive():
        return None, "hung"
    return out.get("ms"), out.get("err")


def probe_tcp(host: str, port: int = 443, timeout: float = 2.0) -> tuple:
    """Can we reach the router over the LAN? A refused connection is a yes:
    something answered."""
    start = time.monotonic()
    try:
        sock = socket.create_connection((host, port), timeout)
        sock.close()
    except ConnectionRefusedError:
        pass
    except socket.timeout:
        return None, "timeout"
    except OSError as exc:
        return None, type(exc).__name__
    return (time.monotonic() - start) * 1000.0, None


def system_nameserver(path: str = "/etc/resolv.conf") -> str:
    """The first nameserver the system is told to use, so `ns` measures the
    server the agent really depends on."""
    try:
        with open(path, encoding="utf-8") as handle:
            for line in handle:
                parts = line.split()
                if len(parts) >= 2 and parts[0] == "nameserver":
                    return parts[1]
    except OSError:
        pass
    return "1.1.1.1"


def _cpu_times():
    try:
        with open("/proc/stat", encoding="utf-8") as handle:
            fields = [int(x) for x in handle.readline().split()[1:]]
        return fields[4], sum(fields)           # iowait, total
    except (OSError, ValueError, IndexError):
        return None


def host_stats(previous_cpu) -> tuple:
    """(load1, io_wait_percent, swap_used_mb, cpu_times_now). None where this
    host has no /proc, so the probe still runs on a Mac."""
    load = io = swap = None
    try:
        with open("/proc/loadavg", encoding="utf-8") as handle:
            load = float(handle.read().split()[0])
    except (OSError, ValueError, IndexError):
        pass
    now_cpu = _cpu_times()
    if previous_cpu and now_cpu and now_cpu[1] > previous_cpu[1]:
        io = 100.0 * (now_cpu[0] - previous_cpu[0]) / (now_cpu[1]
                                                       - previous_cpu[1])
    try:
        info = {}
        with open("/proc/meminfo", encoding="utf-8") as handle:
            for line in handle:
                key, _, rest = line.partition(":")
                info[key] = int(rest.split()[0])
        swap = (info["SwapTotal"] - info["SwapFree"]) / 1024.0
    except (OSError, ValueError, KeyError, IndexError):
        pass
    return load, io, swap, now_cpu


# --------------------------------------------------------------------------
# the log line: written by the loop, read back by --report
# --------------------------------------------------------------------------

def fmt_probe(result) -> str:
    if result == NA:
        return NA
    ms, err = result
    return f"{ms:.1f}" if ms is not None else f"FAIL:{err}"


def fmt_num(value, spec="{:.1f}") -> str:
    return NA if value is None else spec.format(value)


def format_line(when: dt.datetime, s: dict) -> str:
    return (f"ts={when:%Y-%m-%dT%H:%M:%S} sys={fmt_probe(s['sys'])} "
            f"ns={fmt_probe(s['ns'])} rt={fmt_probe(s['rt'])} "
            f"gw={fmt_probe(s['gw'])} load={fmt_num(s['load'], '{:.2f}')} "
            f"io={fmt_num(s['io'])} swapmb={fmt_num(s['swap'], '{:.0f}')} "
            f"lag={fmt_num(s['lag'], '{:.2f}')}")


def _parse_probe(text: str):
    """float ms, None for a failure, or NA."""
    if text == NA:
        return NA
    if text.startswith("FAIL"):
        return None
    return float(text)


def _parse_num(text: str):
    return None if text == NA else float(text)


def parse_line(line: str):
    try:
        fields = dict(part.split("=", 1) for part in line.split())
        return {"t": dt.datetime.strptime(fields["ts"], "%Y-%m-%dT%H:%M:%S"),
                "sys": _parse_probe(fields["sys"]),
                "ns": _parse_probe(fields["ns"]),
                "rt": _parse_probe(fields["rt"]),
                "gw": _parse_probe(fields["gw"]),
                "load": _parse_num(fields["load"]),
                "io": _parse_num(fields["io"]),
                "swap": _parse_num(fields["swapmb"]),
                "lag": _parse_num(fields["lag"])}
    except (KeyError, ValueError):
        return None


def classify(s: dict) -> str:
    """One word for what a sample says. Order matters: a stalled probe makes
    every other figure unreliable, so STALL wins."""
    if s["lag"] is not None and s["lag"] >= STALL_SECONDS:
        return "STALL"
    if s["gw"] is None:
        return "LAN"
    sys_ok = s["sys"] is not None
    ns_ok = s["ns"] is not None
    rt = s["rt"]
    rt_ok = rt not in (None, NA)
    if sys_ok and ns_ok:
        if rt is None:
            return "ROUTER-DNS"
        slow = [v for v in (s["sys"], s["ns"], rt)
                if isinstance(v, float) and v >= SLOW_MS]
        return "SLOW" if slow else "ok"
    if not sys_ok and ns_ok:
        return "RESOLVER"
    return "WAN-DNS" if rt_ok else "UPSTREAM"


# --------------------------------------------------------------------------
# the report
# --------------------------------------------------------------------------

def summarise(samples: list) -> dict:
    samples = sorted(samples, key=lambda s: s["t"])
    counts: Counter = Counter()
    by_hour: dict = {h: Counter() for h in range(24)}
    episodes: list = []
    current = None
    for s in samples:
        kind = classify(s)
        counts[kind] += 1
        by_hour[s["t"].hour][kind] += 1
        if kind in ("ok", "SLOW"):
            continue
        if current and s["t"] - current["end"] <= EPISODE_GAP:
            current["end"] = s["t"]
            current["n"] += 1
            current["kinds"][kind] += 1
        else:
            current = {"start": s["t"], "end": s["t"], "n": 1,
                       "kinds": Counter({kind: 1}),
                       "load": 0.0, "io": 0.0, "lag": 0.0}
            episodes.append(current)
        current["load"] = max(current["load"], s["load"] or 0.0)
        current["io"] = max(current["io"], s["io"] or 0.0)
        current["lag"] = max(current["lag"], s["lag"] or 0.0)
    return {"total": len(samples), "counts": counts, "by_hour": by_hour,
            "episodes": episodes,
            "first": samples[0]["t"] if samples else None,
            "last": samples[-1]["t"] if samples else None}


def render(summary: dict) -> str:
    out = []
    total = summary["total"]
    if not total:
        return "no samples yet"
    counts = summary["counts"]
    out.append(f"{total} samples, {summary['first']} to {summary['last']}")
    out.append("")
    out.append("  class        samples   share")
    for kind, n in counts.most_common():
        out.append(f"  {kind:<12}{n:>7}  {100.0 * n / total:>5.1f}%")
    bad = {k: n for k, n in counts.items() if k not in ("ok", "SLOW")}
    out.append("")
    out.append("  hour   samples   failing")
    for hour in range(24):
        row = summary["by_hour"][hour]
        n = sum(row.values())
        if not n:
            continue
        failing = sum(v for k, v in row.items() if k not in ("ok", "SLOW"))
        kinds = ", ".join(f"{k} {v}" for k, v in row.most_common()
                          if k not in ("ok", "SLOW"))
        out.append(f"  {hour:02d}:00  {n:>7}   {failing:>6}  {kinds}")
    episodes = summary["episodes"]
    out.append("")
    out.append(f"  {len(episodes)} failing episode(s); most recent 15:")
    for ep in episodes[-15:]:
        kinds = ", ".join(f"{k} {v}" for k, v in ep["kinds"].most_common())
        out.append(f"  {ep['start']:%m-%d %H:%M:%S}  "
                   f"{(ep['end'] - ep['start']).total_seconds():>4.0f}s  "
                   f"{kinds}   load {ep['load']:.1f}  io {ep['io']:.0f}%  "
                   f"lag {ep['lag']:.1f}s")
    out.append("")
    if not bad:
        out.append("  Nothing has failed yet. Leave it running through a few "
                   "evenings.")
    else:
        top, n = max(bad.items(), key=lambda kv: kv[1])
        reading = {
            "STALL": "the NAS itself was starved: look at memory and "
                     "scheduled tasks, not the network",
            "LAN": "the local network or the NAS's connection to it",
            "RESOLVER": "the system resolver path, not the network",
            "WAN-DNS": "the nameserver, not the router: try pointing the "
                       "NAS at the router's DNS",
            "UPSTREAM": "the router/broadband side: DNS outside the house",
            "ROUTER-DNS": "only the router's DNS (the agent does not use it)",
        }[top]
        out.append(f"  Most common failure: {top} ({n} samples) -> {reading}.")
        out.append("  Treat this as a pointer, not a verdict, until a "
                   "handful of episodes agree.")
    return "\n".join(out)


def read_samples(path, since=None) -> list:
    samples = []
    for candidate in (str(path) + ".1", str(path)):
        try:
            with open(candidate, encoding="utf-8") as handle:
                for line in handle:
                    s = parse_line(line)
                    if s and (since is None or s["t"] >= since):
                        samples.append(s)
        except OSError:
            continue
    return samples


# --------------------------------------------------------------------------
# running it
# --------------------------------------------------------------------------

def take_sample(names: list, nameserver: str, router: str, use_router: bool,
                lag, cpu) -> tuple:
    name = random.choice(names)
    load, io, swap, cpu_now = host_stats(cpu)
    sample = {
        "sys": probe_system(name),
        "ns": query_dns(nameserver, name),
        "rt": query_dns(router, name) if use_router else NA,
        "gw": probe_tcp(router),
        "load": load, "io": io, "swap": swap, "lag": lag}
    return sample, cpu_now


def router_answers_dns(router: str, tries: int = 3) -> bool:
    for _ in range(tries):
        if query_dns(router, NAMES[0], timeout=1.5)[0] is not None:
            return True
    return False


def rotate(path, limit: int = MAX_LOG_BYTES) -> None:
    try:
        if os.path.getsize(path) > limit:
            os.replace(path, str(path) + ".1")
    except OSError:
        pass


def take_pid(path) -> bool:
    """One probe at a time. A stale pid is taken over; a live one refuses."""
    for _ in range(2):
        try:
            fd = os.open(str(path), os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o644)
            with os.fdopen(fd, "w") as handle:
                handle.write(str(os.getpid()))
            return True
        except FileExistsError:
            try:
                with open(path, encoding="utf-8") as handle:
                    other = int(handle.read().strip())
                os.kill(other, 0)
                return False                     # alive
            except (ValueError, ProcessLookupError):
                try:
                    os.remove(path)              # stale or garbage
                except OSError:
                    pass
            except PermissionError:
                return False                     # alive, someone else's
    return False


def run(interval: float, router: str, log_path, stop: threading.Event) -> None:
    nameserver = system_nameserver()
    use_router = router_answers_dns(router)
    print(f"netprobe: ns={nameserver} router={router} "
          f"router-dns={'yes' if use_router else 'no (not probed)'} "
          f"every {interval:g}s -> {log_path}", flush=True)
    lag, cpu = 0.0, _cpu_times()
    while not stop.is_set():
        started = time.monotonic()
        sample, cpu = take_sample(NAMES, nameserver, router, use_router,
                                  lag, cpu)
        rotate(log_path)
        with open(log_path, "a", encoding="utf-8") as handle:
            handle.write(format_line(dt.datetime.now(), sample) + "\n")
        delay = interval - (time.monotonic() - started)
        lag = 0.0
        if delay > 0:
            before = time.monotonic()
            stop.wait(delay)
            lag = max(0.0, time.monotonic() - before - delay)


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Why does the NAS lose DNS? Read-only.")
    parser.add_argument("--interval", type=float, default=20.0)
    parser.add_argument("--router", default=DEFAULT_ROUTER)
    parser.add_argument("--log", default=str(state_path(LOG_FILE)))
    parser.add_argument("--once", action="store_true",
                        help="one sample, printed; writes nothing")
    parser.add_argument("--report", action="store_true")
    parser.add_argument("--days", type=float, default=None,
                        help="with --report: only the last N days")
    args = parser.parse_args()

    if args.report:
        since = (dt.datetime.now() - dt.timedelta(days=args.days)
                 if args.days else None)
        print(render(summarise(read_samples(args.log, since))))
        return 0

    if args.once:
        nameserver = system_nameserver()
        use_router = router_answers_dns(args.router)
        sample, _ = take_sample(NAMES, nameserver, args.router, use_router,
                                0.0, _cpu_times())
        print(format_line(dt.datetime.now(), sample))
        print("class:", classify(parse_line(
            format_line(dt.datetime.now(), sample))))
        return 0

    pid_path = state_path(PID_FILE)
    if not take_pid(pid_path):
        print("netprobe is already running", file=sys.stderr)
        return 1
    stop = threading.Event()
    signal.signal(signal.SIGTERM, lambda *_: stop.set())
    signal.signal(signal.SIGINT, lambda *_: stop.set())
    try:
        run(args.interval, args.router, args.log, stop)
    finally:
        try:
            os.remove(pid_path)
        except OSError:
            pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
