#!/usr/bin/env python3
"""
Offline test of the DNS / NAS-stall probe.

No internet and no router: a fake DNS server on localhost stands in for both.
What is worth pinning is what would make the diagnosis point the wrong way:

  - a reply only counts if it answers OUR query (right id, QR bit set), and
    a stray packet must not end the wait early;
  - the classifier's order: a stalled probe (late wake) beats everything,
    because a starved host makes every other figure unreliable;
  - each class means one thing: RESOLVER (system path only), WAN-DNS (router
    answers, nameserver does not), UPSTREAM (router reachable, no DNS answers);
  - a router that does not do DNS (rt = NA) must never be read as a failure;
  - the log line survives a round trip, including failures and NA fields;
  - episodes group failing samples and do not count ok/SLOW ones;
  - one probe at a time: a live pid refuses, a stale one is taken over.

    python3 test_netprobe.py
"""

from __future__ import annotations

import datetime as dt
import os
import socket
import struct
import tempfile
import threading
import time

import netprobe
from netprobe import NA

failures: list = []


def check(label: str, got, want) -> None:
    ok = got == want
    print(f"  {'PASS' if ok else 'FAIL'}  {label:<60} got {got!r}")
    if not ok:
        failures.append(f"{label}: expected {want!r}, got {got!r}")


class FakeDns(threading.Thread):
    """mode: 'answer' | 'silent' | 'stray-then-answer' | 'wrong-id'."""

    def __init__(self, mode: str) -> None:
        super().__init__(daemon=True)
        self.mode = mode
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.sock.bind(("127.0.0.1", 0))
        self.port = self.sock.getsockname()[1]
        self.sock.settimeout(3.0)

    def run(self) -> None:
        try:
            data, addr = self.sock.recvfrom(512)
        except socket.timeout:
            return
        qid = struct.unpack(">H", data[:2])[0]
        if self.mode == "silent":
            return
        if self.mode == "wrong-id":
            self.sock.sendto(self._reply((qid + 1) & 0xFFFF, data), addr)
            return
        if self.mode == "stray-then-answer":
            self.sock.sendto(self._reply((qid + 1) & 0xFFFF, data), addr)
        self.sock.sendto(self._reply(qid, data), addr)

    @staticmethod
    def _reply(qid: int, query: bytes) -> bytes:
        # flags: QR set, RD, RA; question echoed, no answers (an NXDOMAIN-like
        # reply is still a reply)
        return struct.pack(">HHHHHH", qid, 0x8183, 1, 0, 0, 0) + query[12:]


def query(mode: str, timeout: float = 0.6):
    server = FakeDns(mode)
    server.start()
    result = netprobe.query_dns("127.0.0.1", "api.octopus.energy",
                                timeout=timeout, port=server.port)
    server.sock.close()
    return result


print("query_dns")
ms, err = query("answer")
check("a real reply gives a latency and no error", (ms is not None, err),
      (True, None))
check("a silent server is a timeout", query("silent", 0.3), (None, "timeout"))
check("a reply to a DIFFERENT query does not count",
      query("wrong-id", 0.3), (None, "timeout"))
ms, err = query("stray-then-answer")
check("a stray packet does not end the wait early", (ms is not None, err),
      (True, None))
check("the query names the host in DNS wire format",
      netprobe.build_query("a.bc", 7)[12:],
      b"\x01a\x02bc\x00\x00\x01\x00\x01")

print("probe_tcp")
listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
listener.bind(("127.0.0.1", 0))
listener.listen(1)
port = listener.getsockname()[1]
ms, err = netprobe.probe_tcp("127.0.0.1", port, timeout=1.0)
check("an open port answers", (ms is not None, err), (True, None))
listener.close()
ms, err = netprobe.probe_tcp("127.0.0.1", port, timeout=1.0)
check("a REFUSED connection still counts as reachable",
      (ms is not None, err), (True, None))


print("classify")
OK = {"sys": 20.0, "ns": 15.0, "rt": 2.0, "gw": 1.0, "lag": 0.1,
      "load": 1.0, "io": 0.5, "swap": 100.0}


def c(**changes):
    return netprobe.classify(dict(OK, **changes))


check("everything answering is ok", c(), "ok")
check("a slow answer is SLOW, not a failure", c(sys=1500.0), "SLOW")
check("a late wake is a STALL", c(lag=4.0), "STALL")
check("STALL wins even if DNS also failed",
      c(lag=9.0, sys=None, ns=None, gw=None), "STALL")
check("router unreachable is LAN", c(gw=None, sys=None, ns=None), "LAN")
check("system lookup fails but direct works is RESOLVER",
      c(sys=None), "RESOLVER")
check("nameserver silent but router answers is WAN-DNS",
      c(sys=None, ns=None), "WAN-DNS")
check("router reachable but no DNS from anyone is UPSTREAM",
      c(sys=None, ns=None, rt=None), "UPSTREAM")
check("only the router's DNS failing is ROUTER-DNS",
      c(rt=None), "ROUTER-DNS")
check("a router with no DNS (NA) is never a failure", c(rt=NA), "ok")
check("NA router with real DNS failing is UPSTREAM",
      c(sys=None, ns=None, rt=NA), "UPSTREAM")


print("log line round trip")
when = dt.datetime(2026, 11, 21, 21, 39, 54)
sample = {"sys": (None, "EAI_AGAIN"), "ns": (12.34, None), "rt": NA,
          "gw": (0.8, None), "load": 9.5, "io": 41.2, "swap": 1023.0,
          "lag": 0.0}
line = netprobe.format_line(when, sample)
parsed = netprobe.parse_line(line)
check("the line says why the lookup failed", "sys=FAIL:EAI_AGAIN" in line,
      True)
check("failure parses to None, NA stays NA",
      (parsed["sys"], parsed["rt"], parsed["ns"]), (None, NA, 12.3))
check("time and host stats survive",
      (parsed["t"], parsed["load"], parsed["io"], parsed["swap"]),
      (when, 9.5, 41.2, 1023.0))
check("a missing /proc is NA, not a crash",
      netprobe.parse_line(netprobe.format_line(
          when, dict(sample, load=None, io=None, swap=None)))["load"], None)
check("a garbage line is skipped, not fatal",
      netprobe.parse_line("Traceback (most recent call last):"), None)


print("summarise / episodes")
base = dt.datetime(2026, 11, 21, 21, 0, 0)


def at(seconds, **changes):
    s = dict(OK, **changes)
    s["t"] = base + dt.timedelta(seconds=seconds)
    return s


samples = [at(0), at(20), at(40, sys=None, ns=None, rt=None),
           at(60, sys=None, ns=None, rt=None, load=9.0),
           at(80), at(100, sys=1500.0),
           at(3000, lag=6.0, io=44.0)]
summary = netprobe.summarise(samples)
check("two failing episodes, SLOW and ok excluded",
      len(summary["episodes"]), 2)
check("adjacent failing samples are one episode",
      summary["episodes"][0]["n"], 2)
check("the episode keeps the worst load seen",
      summary["episodes"][0]["load"], 9.0)
check("class counts", dict(summary["counts"]),
      {"ok": 3, "UPSTREAM": 2, "SLOW": 1, "STALL": 1})
check("samples are bucketed by hour",
      sum(summary["by_hour"][21].values()), 7)    # all seven, last is 21:50
check("an empty log renders a plain message",
      netprobe.render(netprobe.summarise([])), "no samples yet")
check("the report names the dominant cause",
      "Most common failure: UPSTREAM" in netprobe.render(summary), True)


print("pidfile and rotation")
with tempfile.TemporaryDirectory() as tmp:
    pid = os.path.join(tmp, "p.pid")
    check("first start takes the lock", netprobe.take_pid(pid), True)
    check("a second start while it is alive is refused",
          netprobe.take_pid(pid), False)
    with open(pid, "w", encoding="utf-8") as handle:
        handle.write("999999")                  # not a live pid
    check("a stale pid is taken over", netprobe.take_pid(pid), True)
    with open(pid, "w", encoding="utf-8") as handle:
        handle.write("garbage")
    check("a garbage pidfile is taken over", netprobe.take_pid(pid), True)

    log = os.path.join(tmp, "n.log")
    with open(log, "w", encoding="utf-8") as handle:
        handle.write("x" * 100)
    netprobe.rotate(log, limit=50)
    check("an oversized log is rotated to .1",
          (os.path.exists(log), os.path.exists(log + ".1")), (False, True))
    with open(log, "w", encoding="utf-8") as handle:
        handle.write(line + "\n")
    with open(log + ".1", "w", encoding="utf-8") as handle:
        handle.write(line.replace("21:39:54", "21:39:34") + "\n")
    check("the report reads the rotated copy too",
          len(netprobe.read_samples(log)), 2)


print("a real sample, end to end (no network needed to run, only to succeed)")
sample, _ = netprobe.take_sample(["localhost"], "127.0.0.1", "127.0.0.1",
                                 False, 0.0, None)
check("take_sample returns every field the line needs",
      sorted(sample), ["gw", "io", "lag", "load", "ns", "rt", "swap", "sys"])
check("router DNS skipped means rt is NA", sample["rt"], NA)
check("the line it produces parses",
      netprobe.parse_line(netprobe.format_line(when, sample)) is not None,
      True)


if failures:
    print(f"\n{len(failures)} FAILED")
    for f in failures:
        print("  -", f)
    raise SystemExit(1)
print("\nall passed")
