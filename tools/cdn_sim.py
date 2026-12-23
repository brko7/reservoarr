#!/usr/bin/env python3
"""CDN simulator for reservoir testing. Replays a captured (or synthetic) TS
file over HTTP with the IPTorrents-IPTV delivery shape:

- a live edge that advances at the file's real byte rate, or with --pcr at
  its content time (the capture's PCR), which a VBR capture needs: at a
  fixed byte rate its dense stretches arrive slower than realtime
- each connection instantly receives FRONT_S seconds of backlog (front-load
  burst — the per-connection grace the reservoir's pacing depends on)
- STALLS: windows where the server withholds output while the edge keeps
  advancing; on resume the held backlog flushes at line speed (catch-up burst)
- FREEZES: windows where the edge itself stops advancing, so the connection
  resumes at realtime with no backlog (a provider with no catch-up burst);
  inside a stall window, a freeze shortens the burst by its length
- optional one-shot forced EOF mid-test (exercises the reconnect path)
- OUTAGES: windows where connections are dropped and new ones answered HTTP 500
- optional CC-corruption injection in served packets (exercises detector #5)
- --clip N: no live edge at all. Every connection gets the capture from its
  first byte, at its byte rate, N times over, and then an EOF: a provider's
  "channel offline" notice

Usage:
    cdn_sim.py <capture.ts> <rate_bytes_per_s> [--port N] [--front S] [--pcr]
               [--stall START:DURATION ...] [--freeze START:DURATION ...]
               [--down START:DURATION ...] [--eof-at S]
               [--corrupt-from S --corrupt-rate N] [--clip N]

The defaults reproduce the v6.1 e2e shape (12s stall absorbed, 30s trips #4,
forced EOF at 120s). Tests pass explicit flags.
"""
from __future__ import annotations

import argparse
import bisect
import contextlib
import http.server
import sys
import time


def pcr_index(data):
    """(offsets, seconds): every PCR on the capture's first PCR PID, as
    content seconds from the first one (33-bit wrap unwrapped)."""
    offsets, seconds, pid0, base0, prev = [], [], None, None, None
    for i in range(0, len(data) - 187, 188):
        if data[i] != 0x47 or not data[i + 3] & 0x20 or data[i + 4] < 7 or not data[i + 5] & 0x10:
            continue
        pid = (data[i + 1] & 0x1F) << 8 | data[i + 2]
        pid0 = pid if pid0 is None else pid0
        if pid != pid0:
            continue
        b = data[i + 6:i + 11]
        base = (b[0] << 25 | b[1] << 17 | b[2] << 9 | b[3] << 1 | b[4] >> 7) / 90000.0
        base0 = base if base0 is None else base0
        t = (base - base0) % ((1 << 33) / 90000.0)
        if prev is not None and t < prev:
            continue                                          # backward PCR: keep the edge monotonic
        offsets.append(i)
        seconds.append(t)
        prev = t
    return offsets, seconds


def parse_stalls(values):
    out = []
    for v in values or []:
        s, d = v.split(":")
        out.append((float(s), float(d)))
    return out


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("capture")
    ap.add_argument("rate", type=float, help="bytes/second the edge advances at (with --pcr: startup line only)")
    ap.add_argument("--pcr", action="store_true",
                    help="advance the edge at the capture's content time (its PCR), not at a fixed byte rate")
    ap.add_argument("--port", type=int, default=8099,
                    help="0 takes a free port; the startup line names the one it got")
    ap.add_argument("--front", type=float, default=25.0,
                    help="seconds of front-load backlog per connection")
    # NOTE: all event times below are on the EDGE CLOCK, which starts at
    # --front (the edge pretends `front` seconds of content already exist at
    # server start, so each connection gets an instant backlog). Wall-clock
    # time of an event = its edge time minus front. A value below `front`
    # means "active from the first served byte".
    ap.add_argument("--stall", action="append", default=[],
                    help="stall window 'start:duration' on the edge clock (wall time = start - front); repeatable")
    ap.add_argument("--freeze", action="append", default=[],
                    help="freeze window 'start:duration' on the edge clock: the edge stops advancing, so output "
                         "resumes at realtime with no backlog; repeatable")
    ap.add_argument("--down", action="append", default=[],
                    help="outage window 'start:duration' on the edge clock: live connections end, new ones get HTTP 500; repeatable")
    ap.add_argument("--eof-at", type=float, default=0.0,
                    help="force one EOF at this edge-clock time (0 = never; wall time = value - front)")
    ap.add_argument("--corrupt-from", type=float, default=0.0,
                    help="start CC-field corruption at this edge-clock time (0 = off; below `front` = from first byte)")
    ap.add_argument("--corrupt-rate", type=int, default=5,
                    help="how many packets per 15s to corrupt (matches real-incident rate)")
    ap.add_argument("--clip", type=int, default=0, metavar="N",
                    help="serve the whole capture N times from its start on every connection, then EOF; "
                         "the edge options do not apply")
    args = ap.parse_args()

    with open(args.capture, "rb") as f:
        data = bytearray(f.read())
    rate = args.rate
    pcr_offsets, pcr_seconds = pcr_index(data) if args.pcr else ([], [])
    stalls = parse_stalls(args.stall)
    outages = parse_stalls(args.down)
    freezes = parse_stalls(args.freeze)
    t0 = time.time() - args.front
    eof_done = False
    corrupt_done = 0
    last_corrupt_window = -1.0

    def edge_at(t):
        """Bytes of the capture that exist at edge-clock time t."""
        if not args.pcr:
            return min(max(int(t * rate), 0), len(data))
        k = bisect.bisect_right(pcr_seconds, t)
        return len(data) if k == len(pcr_seconds) else (pcr_offsets[k - 1] if k else 0)

    def produced(t):
        """Edge-clock time t less the frozen time before it: the content the edge has made."""
        return t - sum(min(max(t - s, 0.0), d) for s, d in freezes)

    def edge():
        return edge_at(produced(time.time() - t0))

    def stalled(t):
        return any(s <= t < s + d for s, d in stalls)

    def down(t):
        return any(s <= t < s + d for s, d in outages)

    def maybe_corrupt(byte_pos, byte_end, t):
        """Flip CC fields in payload packets within [byte_pos, byte_end) at the
        requested rate. Mutates the served buffer in-place. CC corruption is
        what the v6 stderr detector (same-dts-3x) MISSES — exactly the class of
        damage detector #5 exists to catch."""
        nonlocal corrupt_done, last_corrupt_window
        if args.corrupt_from <= 0 or t < args.corrupt_from:
            return
        # Reset budget each 15s window so it tracks the per-stats-window rate.
        win = (t - args.corrupt_from) // 15
        if win != last_corrupt_window:
            last_corrupt_window = win
            corrupt_done = 0
        budget = args.corrupt_rate - corrupt_done
        if budget <= 0:
            return
        # Walk TS packets in this slice; corrupt the first `budget` payload packets
        # by flipping the low nibble of byte 3 (the CC field).
        # Sync to the next 188 boundary first.
        start = byte_pos + (-byte_pos % 188)
        for p in range(start, byte_end - 188, 188):
            if data[p] != 0x47:
                continue
            afc = (data[p + 3] >> 4) & 0x3
            if not (afc & 0x1):                     # CC only meaningful on payload packets
                continue
            if (data[p + 1] & 0x1F) << 8 | data[p + 2] == 0x1FFF:
                continue                            # nor on null packets: reservoarr skips them, and a
                                                    # burst of nulls left a window with no CC error
            data[p + 3] ^= 0x05                     # jump CC by 5 — guaranteed discontinuity
            corrupt_done += 1
            budget -= 1
            if budget <= 0:
                return

    class H(http.server.BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.0"

        def do_GET(self):
            nonlocal eof_done
            if down(time.time() - t0):
                print(f"refused t={time.time() - t0:.0f}s (500)", flush=True)
                self.send_error(500)
                return
            self.send_response(200)
            self.send_header("Content-Type", "video/mp4")    # CDN mislabels TS; client must not care
            self.end_headers()
            if args.clip:
                print(f"client connect t={time.time() - t0:.0f}s clip x{args.clip}", flush=True)
                start, sent = time.time(), 0
                with contextlib.suppress(OSError):
                    while sent < len(data) * args.clip:
                        pos = sent % len(data)
                        n = min(len(data) - pos, max(int((time.time() - start) * rate) - sent, 0), 65536)
                        self.wfile.write(bytes(data[pos:pos + n]))
                        sent += n
                        time.sleep(0.05)
                return
            if edge() >= len(data):
                print(f"connect after exhaustion t={time.time() - t0:.0f}s -> empty", flush=True)
                return
            pos = edge_at(produced(time.time() - t0) - args.front)
            pos -= pos % 188                                  # packet-aligned start
            print(f"client connect t={time.time() - t0:.0f}s front={(edge() - pos) / 1e6:.1f}MB",
                  flush=True)
            while True:
                t = time.time() - t0
                if down(t):
                    print(f"outage dropped client t={t:.0f}s", flush=True)
                    return
                if args.eof_at > 0 and not eof_done and t >= args.eof_at:
                    eof_done = True
                    print(f"forced EOF t={t:.0f}s", flush=True)
                    return
                e = edge()
                if stalled(t) or pos >= e:
                    if pos >= len(data):
                        print(f"capture exhausted t={t:.0f}s", flush=True)
                        return
                    time.sleep(0.2)
                    continue
                n = min(e - pos, 65536)
                maybe_corrupt(pos, pos + n, t)
                try:
                    self.wfile.write(bytes(data[pos:pos + n]))
                except Exception:
                    print(f"client gone t={t:.0f}s", flush=True)
                    return
                pos += n

        def log_message(self, *a):                            # silence default access log
            pass

    http.server.ThreadingHTTPServer.allow_reuse_address = True
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", args.port), H)
    print(f"cdn_sim :{srv.server_address[1]} rate={rate:.0f}B/s pcr={args.pcr} capture={len(data) / 1e6:.0f}MB "
          f"dur={len(data) / rate:.0f}s stalls={stalls} freezes={freezes} outages={outages} eof_at={args.eof_at} "
          f"corrupt_from={args.corrupt_from} corrupt_rate={args.corrupt_rate}",
          flush=True)
    with contextlib.suppress(KeyboardInterrupt):
        srv.serve_forever()


if __name__ == "__main__":
    sys.exit(main() or 0)
