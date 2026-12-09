#!/usr/bin/env python3
"""Copy a constant-rate MPEG-TS whose PCR rides on its video PID, moving the
PCR to a PID of its own partway through, as a channel can mid-connection. From
--at seconds after the first PCR, the video packets carry no PCR (the flag is
cleared, its six bytes become stuffing), and null packets at least --every
seconds apart become adaptation-only packets on --pid carrying the PCR of
their own position (a constant-rate mux runs its clock in step with its
bytes). A stretch without null packets, a large keyframe filling the mux,
leaves a gap: mux the source well above its content rate to keep those short.
The byte count stays the same, and so do the video and audio PIDs: only the
clock moves. With --announce the PMT names the new PID from there on (new
version_number, CRC recomputed); without, it keeps naming the video PID.

Usage: make_pcr_move_ts.py <in.ts> <out.ts> --at SECONDS [--pid 0x1F0] [--every 0.04] [--announce]
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path


def crc32_mpeg(data: bytes) -> int:
    crc = 0xFFFFFFFF
    for byte in data:
        crc ^= byte << 24
        for _ in range(8):
            crc = (crc << 1) ^ 0x04C11DB7 if crc & 0x80000000 else crc << 1
            crc &= 0xFFFFFFFF
    return crc


def pid_of(data, p):
    return (data[p + 1] & 0x1F) << 8 | data[p + 2]


def pcr_at(data, p):
    """(base, ext) of the packet's PCR, or None."""
    if not data[p + 3] & 0x20 or data[p + 4] < 7 or not data[p + 5] & 0x10:
        return None
    b = data[p + 6:p + 12]
    return b[0] << 25 | b[1] << 17 | b[2] << 9 | b[3] << 1 | b[4] >> 7, (b[4] & 1) << 8 | b[5]


def pcr_bytes(base, ext):
    return bytes([base >> 25 & 0xFF, base >> 17 & 0xFF, base >> 9 & 0xFF, base >> 1 & 0xFF,
                  (base & 1) << 7 | 0x7E | ext >> 8 & 1, ext & 0xFF])


def pmt_pid_of(data):
    for p in range(0, len(data) - 187, 188):
        if pid_of(data, p) == 0 and data[p + 1] & 0x40:
            s = p + 5 + data[p + 4]
            return (data[s + 10] & 0x1F) << 8 | data[s + 11]
    raise SystemExit("no PAT")


def announce(data, p, new_pid):
    """Rewrite the PCR_PID of a one-packet PMT section in place, one
    version_number on."""
    if not data[p + 1] & 0x40 or data[p + 3] & 0x20:
        return
    s = p + 5 + data[p + 4]
    total = 3 + ((data[s + 1] & 0x0F) << 8 | data[s + 2])
    if s + total > p + 188:
        return
    data[s + 5] = (data[s + 5] & 0xC1) | (((data[s + 5] >> 1) + 1) & 0x1F) << 1
    data[s + 8] = 0xE0 | new_pid >> 8
    data[s + 9] = new_pid & 0xFF
    data[s + total - 4:s + total] = crc32_mpeg(bytes(data[s:s + total - 4])).to_bytes(4, "big")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("inp")
    ap.add_argument("outp")
    ap.add_argument("--at", type=float, required=True, help="seconds after the first PCR")
    ap.add_argument("--pid", type=lambda v: int(v, 0), default=0x1F0)
    ap.add_argument("--every", type=float, default=0.04, help="seconds between PCRs on --pid, at least")
    ap.add_argument("--announce", action="store_true")
    args = ap.parse_args()

    data = bytearray(Path(args.inp).read_bytes())
    n = len(data) - len(data) % 188
    pcrs = [(p, pcr_at(data, p)) for p in range(0, n, 188)]
    pcrs = [(p, pcr) for p, pcr in pcrs if pcr]
    if len(pcrs) < 2:
        raise SystemExit("no PCR to move")
    video = pid_of(data, pcrs[0][0])
    seconds = [(base * 300 + ext) / 27e6 for _, (base, ext) in pcrs]
    rate = (pcrs[-1][0] - pcrs[0][0]) / (seconds[-1] - seconds[0])   # bytes per second of content
    move_at = next((p for (p, _), t in zip(pcrs, seconds, strict=True) if t - seconds[0] >= args.at), None)
    if move_at is None:
        raise SystemExit(f"the capture has no PCR {args.at:g}s in")
    pmt = pmt_pid_of(data)
    first_p, first_t = pcrs[0][0], seconds[0]

    last = None                                                       # content time of the last PCR put on --pid
    moved = longest = 0
    for p in range(move_at, n, 188):
        pid = pid_of(data, p)
        if pid == video and pcr_at(data, p):
            flags = data[p + 5]
            rest = data[p + 12:p + 5 + data[p + 4]]                   # any fields after the PCR, then stuffing
            data[p + 5:p + 5 + data[p + 4]] = bytes([flags & ~0x10]) + rest + b"\xff" * 6
        elif pid == 0x1FFF:
            t = first_t + (p - first_p) / rate
            if last is not None and t - last < args.every:
                continue
            longest = max(longest, t - last) if last is not None else 0
            last = t
            ticks = round(t * 27e6)
            packet = bytes([0x47, args.pid >> 8, args.pid & 0xFF, 0x20, 183, 0x10])
            packet += pcr_bytes(ticks // 300 % (1 << 33), ticks % 300)
            data[p:p + 188] = packet + b"\xff" * (188 - len(packet))
            moved += 1
        elif pid == pmt and args.announce:
            announce(data, p, args.pid)
    Path(args.outp).write_bytes(bytes(data))
    if longest > 1.0:
        # reservoarr takes another PID for a clock only while its PCRs are at
        # most 1s apart (PCR_RUN_STEP_MAX_S): mux the source with more headroom.
        print(f"warning: PCRs up to {longest:.2f}s apart; a move the PMT doesn't announce will not be followed",
              file=sys.stderr)
    print(f"{moved} PCRs on PID {args.pid:#x} instead of {video:#x} from {move_at / 1e6:.1f}MB ({args.at:g}s), "
          f"at most {longest:.2f}s apart{', PMT announces it' if args.announce else ''}")


if __name__ == "__main__":
    main()
