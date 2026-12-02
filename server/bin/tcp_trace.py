#!/usr/bin/env python3
"""Continuous trace of the kernel TCP sender: per-ACK congestion state and socket stats.

Two sources are recorded for every connection on the HTTP/2 port:

  tcp_trace.bt (bpftrace, kernel tracepoints) streams tcp_probe, congestion-state,
  retransmission and socket-state events. Their CLOCK_MONOTONIC timestamps are
  mapped to Unix time by the offset CLOCK_REALTIME - CLOCK_MONOTONIC read when each
  line arrives; the offset changes only by NTP slew, microseconds per second, so
  the error stays far below the RTT.

  ss -tin is sampled on a drift-free wall-clock grid. tcp_probe exposes the
  algorithm-agnostic state only; ss adds what belongs to the algorithm in force:
  for BBRv1 the bandwidth and min-RTT estimates, pacing and cwnd gains and the
  pacing rate, for CUBIC the pacing and delivery rates, and for both the name of
  the algorithm bound to the socket.

Output files in the log directory, appended with a header when new:

  tcp_probe.csv   ts, sk, cookie, cwnd_segments, ssthresh, srtt_us, inflight_bytes,
                  snd_wnd, rcv_wnd, data_len
  tcp_events.csv  ts, sk, event (cong_state | retransmit | sock_state), detail
                  (new congestion state; TCP state; old>new state with peer)
  tcp_ss.csv      ts, peer, cc, info (the full ss -i line, parsed downstream)

Every row is Unix-time stamped, so it joins the client transfer of the same
interval and the kernel algorithm logged in tcp_cc.csv.
"""

from __future__ import annotations

import argparse
import csv
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Optional, TextIO

PROBE_FIELDS = (
    "ts", "sk", "cookie", "cwnd_segments", "ssthresh", "srtt_us",
    "inflight_bytes", "snd_wnd", "rcv_wnd", "data_len",
)
EVENT_FIELDS = ("ts", "sk", "event", "detail")
SS_FIELDS = ("ts", "peer", "cc", "info")
ALGORITHMS = ("cubic", "bbr", "reno")


class CsvLog:
    def __init__(self, path: Path, fields: tuple[str, ...]) -> None:
        fresh = not path.exists() or path.stat().st_size == 0
        self._handle: TextIO = path.open("a", newline="")
        self._writer = csv.writer(self._handle)
        self._lock = threading.Lock()
        if fresh:
            self._writer.writerow(fields)
            self._handle.flush()

    def write(self, row: list[str]) -> None:
        with self._lock:
            self._writer.writerow(row)
            self._handle.flush()

    def close(self) -> None:
        self._handle.close()


def unix_from_monotonic(monotonic_ns: str) -> str:
    offset = time.time() - time.monotonic()
    return f"{int(monotonic_ns) / 1e9 + offset:.6f}"


def sample_ss(port: int, log: CsvLog, interval_s: float, stop: threading.Event) -> None:
    tick = time.time()
    while not stop.is_set():
        tick += interval_s
        output = subprocess.run(
            ["ss", "-tinH", "state", "established", f"sport = :{port}"],
            capture_output=True, text=True, check=False,
        ).stdout.splitlines()
        now = f"{time.time():.6f}"
        peer: Optional[str] = None
        for line in output:
            if not line.startswith((" ", "\t")):
                fields = line.split()
                peer = fields[-1] if fields else None
                continue
            info = line.strip()
            cc = next((word for word in info.split() if word in ALGORITHMS), "")
            log.write([now, peer or "", cc, info])
        stop.wait(max(0.0, tick - time.time()))


def main() -> int:
    parser = argparse.ArgumentParser(description="Trace the kernel TCP sender of the HTTP/2 port.")
    parser.add_argument("--port", type=int, required=True)
    parser.add_argument("--script", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--ss-interval", type=float, default=0.1)
    args = parser.parse_args()

    args.out.mkdir(parents=True, exist_ok=True)
    probe = CsvLog(args.out / "tcp_probe.csv", PROBE_FIELDS)
    events = CsvLog(args.out / "tcp_events.csv", EVENT_FIELDS)
    ss_log = CsvLog(args.out / "tcp_ss.csv", SS_FIELDS)
    stop = threading.Event()
    sampler = threading.Thread(target=sample_ss, args=(args.port, ss_log, args.ss_interval, stop), daemon=True)
    tracer = subprocess.Popen(
        ["bpftrace", "-B", "line", str(args.script), str(args.port)],
        stdout=subprocess.PIPE, text=True,
    )
    signal.signal(signal.SIGTERM, lambda *_: tracer.terminate())
    sampler.start()
    try:
        assert tracer.stdout is not None
        for line in tracer.stdout:
            kind, _, rest = line.rstrip("\n").partition(",")
            fields = rest.split(",")
            if kind == "probe" and len(fields) == len(PROBE_FIELDS):
                probe.write([unix_from_monotonic(fields[0]), *fields[1:]])
            elif kind in ("cong_state", "retransmit", "sock_state") and len(fields) >= 3:
                events.write([unix_from_monotonic(fields[0]), fields[1], kind, ",".join(fields[2:])])
    finally:
        stop.set()
        tracer.terminate()
        sampler.join(timeout=2)
        for log in (probe, events, ss_log):
            log.close()
    return tracer.wait()


if __name__ == "__main__":
    sys.exit(main())
