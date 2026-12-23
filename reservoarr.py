#!/usr/bin/env python3
"""Delay-buffer stream profile entrypoint for Dispatcharr.

The IPTorrents CDN delivers live TS in ~10s bursts with occasional 10-20s
gaps; Plex Live TV tolerates only a few seconds of input starvation. This
wrapper drains the CDN socket eagerly into a RAM reservoir and releases it
to ffmpeg at the stream's content rate, so playback runs ~30s behind live
and gaps shorter than the cushion are invisible to Plex.

Pacing is done HERE, not with ffmpeg -re: the provider's streams carry
occasional corrupt packets with garbage DTS values, and -re sleeps on them
(observed 25s output freeze with a full reservoir). Release is executed as
sleeps in Python, paced on the content time each slice carries: the parser's
PCR clock, which drops a garbage sample instead of sleeping on it, and lets
one that gets through add about a quarter of a second to the time its bytes
take at the content rate, the bytes-per-PCR-second measured on ingest. Pacing
on bytes alone fed a VBR channel below realtime whenever it ran denser than
its 90s average (6.6.0). v5 paced against the measured *arrival* rate, which squandered
the CDN's per-connection front-load burst (released at 5-7 Mbps chasing the
inflated arrival rate) and could never rebuild a cushion at steady state
(arrival averages exactly realtime; the 0.97 floor was cancelled by a gap
exclusion bias in the rate window). Pacing at the PCR-derived content rate
banks the front-load surplus by construction - on every connect, including
the reconnect after a corrupt-loop flush.

Invoked by Dispatcharr as: reservoarr.py {streamUrl} {userAgent}
stdout -> Dispatcharr relay pipe (must carry ONLY the TS stream)
stderr -> Dispatcharr's transcode logger (INFO only for lines containing
          stream/input/output/video/audio; everything else lands at DEBUG)
stats  -> /data/scripts/logs/delaybuf.log

Dispatcharr stops the channel with SIGKILL, to the whole process group since
0.32.0 and to this pid alone before, where the broken pipes make ffmpeg exit on
its own. Nothing here runs at a stop, so whatever a log has to show is written
while the stream plays. On SIGTERM we reap ffmpeg and write the closing lines.

Layout: a Stream owns one tune. Its Upstream (fetcher thread) cuts each
connection into whole TS packets (PacketAligner), passes them through the
optional ReplaySkip gate into the Reservoir and the TsParser; Stream.pump()
takes them out through the Pacer into ffmpeg's stdin. The stall watchdog,
the corrupt-loop watcher on ffmpeg's stderr and the #5 CorruptionDetector
ask the Upstream to reconnect. An outage that outlasts the reservoir ends the
process, once per URL per half hour, so Dispatcharr acts on it. Settings are module constants read from
the environment at import.
"""
import fcntl
import hashlib
import json
import math
import os
import queue
import re
import signal
import socket
import subprocess
import sys
import threading
import time
import urllib.parse
import urllib.request
from collections import deque
from typing import NamedTuple

if len(sys.argv) < 2 or not sys.argv[1].strip():
    sys.stderr.write("[delaybuf] usage: reservoarr.py <streamUrl> [userAgent]\n")
    sys.exit(2)
URL = sys.argv[1]
UA = sys.argv[2] if len(sys.argv) > 2 and sys.argv[2].strip() else "Mozilla/5.0"

SETTING_WARNINGS = []                                                 # logged by main(): the log isn't set up yet


def env_num(name, default, kind=float, low=0, above=False, allow_inf=False):
    """A numeric RESV_* setting, or its default when the value is unusable.
    Read straight, `RESV_TARGET_S=30s` stopped every tune at import, `0` divided
    by zero at the first release and `nan` released the stream at line speed.
    Now such a value is logged and the default used, as RESV_FLOOR does.
    Unset or empty is the default, silently."""
    raw = os.getenv(name, "").strip()
    if not raw:
        return default
    try:
        value = kind(raw)
        if (not math.isnan(value) and (allow_inf or not math.isinf(value))   # OverflowError: an int too big for these
                and (value > low if above else value >= low)):
            return value
    except (ValueError, OverflowError):
        pass
    what = "a whole number" if kind is int else "a number" if allow_inf else "a finite number"
    SETTING_WARNINGS.append(f"{name}={raw!r} is not {what} {'above' if above else 'of at least'} {low}; "
                            f"using the default, {default}")
    return default


CHUNK = 188 * 512                                                     # TS-aligned ~94KB reads
PACE_SLICE = 188 * 64                                                 # ~12KB write slices for smooth pacing
PREFILL_BYTES = env_num("RESV_PREFILL_BYTES", 1536 * 1024, int)
PREFILL_MAX_S = env_num("RESV_PREFILL_MAX_S", 3.0)                    # sniff only: Plex tuner bails ~15s
MAX_BYTES = env_num("RESV_MAX_BYTES", 256 * 1024 * 1024, int, low=1)  # reservoir hard cap
HEADSTART_S = env_num("RESV_HEADSTART_S", 5.0)                        # content-seconds released unpaced at start
TARGET_S = env_num("RESV_TARGET_S", 30.0, above=True)                 # reservoir level to hold
GRACE_S = env_num("RESV_GRACE_S", 45.0, allow_inf=True)               # floor 1.0 this long, then FLOOR (see release_factor)
# Lowest release rate, as a multiple of the content rate, once GRACE_S is over.
# Under 1.0 the reservoir banks content by feeding the player below realtime,
# and every banked second comes out of the player's own buffer: a client with
# a small live buffer (Channels, TiviMate) stutters until the cushion reaches
# TARGET_S. The fixed 0.97 before 6.5.0 did that on every tune whose front-load
# fell short of the target (discussion #46). Worth it only where the client
# buffers deeply but the tuner dies on input silence (Plex), on a CDN whose
# catch-up bursts do not rebuild the cushion. A decimal in (0, 1]; else 1.0.
FLOOR_REQUESTED = os.getenv("RESV_FLOOR", "").strip()
FLOOR_OK = re.fullmatch(r"0?\.\d+|1(\.0*)?", FLOOR_REQUESTED, re.ASCII) is not None and float(FLOOR_REQUESTED) > 0
FLOOR = float(FLOOR_REQUESTED) if FLOOR_OK else 1.0
RATE_WINDOW_S = 120.0                                                 # arrival-rate fallback window
RATE_FLOOR = 125_000                                                  # 1 Mbps floor (bytes/s)
STATS_EVERY_S = 15.0
# Most a PCR step may claim over the byte-rate time of its bytes, or over the
# channel's usual PCR step where that is longer: about what one garbage PCR can
# cost. There is no bound the other way. 6.6.0 to 6.10.0 also held the
# step to 1/4..4x the byte-rate time, and a keyframe many times its share of the
# bitrate was charged more than it plays for: 1-5% under realtime, for good.
PCR_STEP_OVER_S = 0.25
# The clock follows the PCR to another PID once the PID it is on has sent no
# PCR it could take for PCR_SILENT_STEPS of its own recent PCR steps while the
# other PID ran a clock (steps of at most PCR_RUN_STEP_MAX_S): at least
# PCR_SILENT_NAMED_MIN_S for the PID the PMT names, PCR_SILENT_MIN_S for any
# other. Locked to the first carrier for good, a clock whose PCR moved stopped,
# and the release went on at a stale byte rate with the cushion reading 0.
# The silence counts only where the bytes since the clock's last step, at the
# byte rate, cover PCR_SILENT_BYTE_SHARE of it: a mux that sends seconds of one
# PID's packets and then the next PID's (PCRs on both) is no silence, and moving
# on it double-counted content and released at ~0.6x realtime. Only for the first
# PCR_SILENT_BYTE_MAX_S of it: a run of one PID ends, a move lasts, and the byte
# rate does not change while the clock waits, so a move to a feed at under a
# quarter of the bitrate (a failover to an SD backup) was never followed.
PCR_SILENT_STEPS = 3
PCR_SILENT_MIN_S = 2.0
PCR_SILENT_NAMED_MIN_S = 0.5
PCR_RUN_STEP_MAX_S = 1.0
PCR_SILENT_BYTE_SHARE = 0.25
PCR_SILENT_BYTE_MAX_S = 10.0
# Time the release fell behind its pace (a dry reservoir, a write that blocked)
# is owed to the player. Up to OWED_LINE_S goes out as fast as data comes in.
# Past that, all of it used to be written off, so a dry spell's seconds were lost to
# the player for good and the provider's catch-up burst refilled the cushion
# instead: Dispatcharr's ingest buffer detection then drains its Buffer Budget
# and switches streams (discussion #46). Now that time is paid back at
# PAYBACK_FACTOR, only out of the cushion above PAYBACK_MIN_CUSHION_S, at most
# PAYBACK_MAX_S of it, and what is still owed PAYBACK_EXPIRE_S after the last
# spell is dropped: by then the player has rebuffered and Dispatcharr has acted.
# A payback moves seconds from the cushion to the player; it makes none. On a
# feed whose gaps need all of its cushion, the next gap then runs the reservoir
# dry again: a re-fall. 6.10.0 to 6.12.1 dropped the whole debt at a re-fall,
# the new spell too, for the rest of the tune, even where the feed calmed down a
# minute later (discussion #46: a Buffer Budget at 3.4s for good with the cushion
# at 4-12s). Now a re-fall while paying back, with the release starved (waiting
# on an empty reservoir), holds the debt: it is paid back only out of the
# cushion the last SPARE_WINDOW_S did not need (the lowest it went, less what was
# paid back since; off the PCR clock, over a whole window) above SPARE_MARGIN_S,
# or two reads' worth on a slow channel, and what is still held HELD_EXPIRE_S
# after the last spell is dropped. Paid back as before, it ran the reservoir dry
# at each gap, booked as a new spell every time.
# Falling behind with data waiting while paying back is a write that blocked: a
# downstream that takes no more than realtime. That debt is dropped, as before;
# held, it was booked again every few seconds.
OWED_LINE_S = 2.0
PAYBACK_FACTOR = 1.5
PAYBACK_MIN_CUSHION_S = 3.0
PAYBACK_MAX_S = 15.0
PAYBACK_EXPIRE_S = 120.0
SPARE_WINDOW_S = 120.0
SPARE_MARGIN_S = 1.0
HELD_EXPIRE_S = 600.0
# Ingest-side TS-corruption detector (#5): a sustained CC/sync error rate while
# data still flows = wedged/corrupt upstream, detectable ~30s before the ffmpeg
# stderr loop trigger. Log-only ("would-fire") until a 2nd real episode confirms
# the threshold; set RESV_TS_RECONNECT=1 to arm the forced reconnect.
TS_RECONNECT = os.getenv("RESV_TS_RECONNECT", "0") == "1"
CC_ERR_PER_WIN = env_num("RESV_CC_ERR_PER_WIN", 3, int, low=1)        # CC errors per stats window = flagged
SYNC_ERR_PER_WIN = env_num("RESV_SYNC_ERR_PER_WIN", 2, int, low=1)    # sync losses per stats window = flagged
TS_SUSTAIN_WINS = env_num("RESV_TS_SUSTAIN_WINS", 2, int, low=1)      # consecutive flagged windows before acting
STALL_S = env_num("RESV_STALL_S", 25.0)                               # no-ingest watchdog (#4); >CDN burst-gap, <urlopen 30s; 0=off
GIVEUP_TRIES = env_num("RESV_GIVEUP_TRIES", 0, int)                   # exit after N no-data upstream tries so Dispatcharr fails over; 0=retry forever
DRY_EXIT_S = env_num("RESV_DRY_EXIT_S", 5.0)                          # reservoir empty and no byte for this long: exit so Dispatcharr acts; 0=off
DRY_EXIT_EVERY_S = 1860.0                                             # at most one such exit per URL; over Dispatcharr's 1800s retry window
DRY_SPELL_MIN_S = 0.5                                                 # shortest empty spell the stats line's dry= counts
REJECT_MP4 = os.getenv("RESV_REJECT_MP4", "0") == "1"
# RESV_START_AT_KEYFRAME=1: ffmpeg's input starts at the first video packet with
# random_access_indicator, behind the last PAT and PMT, instead of wherever the
# prefill ends (#32). Started mid-GOP, ffmpeg's 500KB probe has no SPS on a long
# GOP: it writes the video with no size, and a downstream remux keeps the audio only.
START_AT_KEYFRAME = os.getenv("RESV_START_AT_KEYFRAME", "0") == "1"
KEYFRAME_WAIT_S = 6.0                                                 # from the tune, under Dispatcharr's 8s startup timeout
AUDIO_ARGS = {
    "ac3": ["-c:a", "ac3", "-b:a", "192k", "-ac", "2"],
    "aac": ["-c:a", "aac", "-b:a", "192k", "-ac", "2", "-ar", "48000"],
}
AUDIO_CODEC_REQUESTED = os.getenv("RESV_AUDIO_CODEC", "ac3").strip().lower()
AUDIO_CODEC = AUDIO_CODEC_REQUESTED if AUDIO_CODEC_REQUESTED in AUDIO_ARGS else "ac3"
AUDIO_FILL_GAPS = os.getenv("RESV_AUDIO_FILL_GAPS", "0") == "1"
# RESV_DUMP_EXTRA=1: put the SPS/PPS ffmpeg's probe found ahead of every keyframe, as
# releases before 6.11.0 did. Off by default: they land ahead of the access unit
# delimiter, which must come first in a frame, and iMPlayer drops frames on that
# (discussion #46). The source's own SPS/PPS are in the copied video, and ffmpeg's
# mpegts muxer adds the probed ones, in the right place, to an H.264 IDR without any.
DUMP_EXTRA = os.getenv("RESV_DUMP_EXTRA", "0") == "1"
REPLAY_SKIP = os.getenv("RESV_REPLAY_SKIP", "0") == "1"
REPLAY_MAX_S = env_num("RESV_REPLAY_MAX_S", 60.0, above=True)
REPLAY_HOLD_BYTES = 1024 * 1024
REPLAY_MIN_CUSHION_S = 3.0
REPLAY_STEP_MAX_S = 10.0
TS_WRAP_S = (1 << 33) / 90000.0                                       # PCR base wraps every ~26.5h
VIDEO_STREAM_TYPES = frozenset({0x01, 0x02, 0x10, 0x1B, 0x24, 0x42, 0xEA})
AUDIO_STREAM_TYPES = frozenset({0x03, 0x04, 0x0F, 0x11, 0x81, 0x87})
AUDIO_DESCRIPTOR_TAGS = frozenset({0x6A, 0x7A, 0x7C})
# A provider answers for a channel that is down, or over the connection limit,
# with a short clip on repeat. It is a valid TS at a steady rate, so nothing here
# called it an outage; its seams read as corruption instead (CC errors, a PCR
# jump back, the same `Packet corrupt` dts every time). What gives it away: the
# bytes from the first PCR on are the same at every restart. The PCR alone does
# not: an encoder started for each connection begins at the same one every time.
# A live edge can resend its newest segments to a quick reconnect, hence the span.
CLIP_SAMPLE_BYTES = 188 * 174                                         # ~32KB from a restart's first PCR packet
CLIP_TIMES = 3                                                        # the same sample this many times...
CLIP_SPAN_S = 40.0                                                    # ...over at least this long
CLIP_GAP_S = 120.0                                                    # ...each this soon after the last: a channel that loops an episode is no clip
CLIP_KEEP = 64                                                        # restarts remembered
STREAM_HOLE_S = 0.5
TRACK_MISSING_AFTER_S = 5.0
PSI_MAX_BYTES = 1024
PES_HEAD_BYTES = 19

FFMPEG_BIN = os.getenv("RESV_FFMPEG_BIN", "/usr/local/bin/ffmpeg")    # Dispatcharr AIO container default
# Dispatcharr's buffering watchdog only reads `speed=` off a stderr line that also
# carries `frame=`, and `-loglevel warning` hides ffmpeg's progress line. Off by
# default: turning it on hands Dispatcharr the signal it needs to fail a starving
# feed over to the next stream, at the cost of a progress line every 0.5s.
FFMPEG_STATS = os.getenv("RESV_FFMPEG_STATS", "0") == "1"
# RESV_STREAM_INFO=1: Dispatcharr takes a stream's resolution, codecs, fps and audio
# layout from the description ffmpeg prints at info level, and saves them at the line
# that starts with `Output #`, so it gets that block without our prefix
# (pass_stream_info). `level` tags every line with its level, which tells the info
# lines from the warnings the rest of this file is about. The leading + keeps
# ffmpeg's folding of repeated messages; without it a corruption storm logs each one.
STREAM_INFO = os.getenv("RESV_STREAM_INFO", "0") == "1"
LEVEL_TAG_RE = re.compile(r"((?:\[[^]]* @ [0-9a-fx]+\] )*)\[(info|warning|error|fatal|panic)\](?: |$)")
# A track ffmpeg's probe knows nothing about yet reads `Video: h264, none` or
# `Audio: aac, 0 channels`, and Dispatcharr would save that over good values.
PROBED_TRACK_RE = re.compile(r"Stream #(?:[^:]|:(?! ))*: (?:Video: [^,]+, (?!none\b).*\b\d{3,5}x\d{3,5}\b"
                             r"|Audio: .*\b[1-9]\d* Hz, (?!0 channels))")
# Three lowercase letters (ISO 639-2) or nothing: ffmpeg's mpegts muxer writes
# any other value as no tag at all, and "FRA" is stored as typed.
AUDIO_LANG = os.getenv("RESV_AUDIO_LANG", "").strip().lower()
AUDIO_LANG_OK = re.fullmatch(r"[a-z]{3}", AUDIO_LANG) is not None
# No `-fflags +nobuffer`: it costs the whole first GOP of video. The demuxer
# hands packets on before it has the video's parameter sets, so ffmpeg emits
# audio from the first sample and video only from the next IDR. On a channel
# with an 8.3s GOP the muxed output opened with 7.75s of audio and no picture,
# and every default probe window downstream expired first - ffprobe reported
# width=0, players showed a blank frame with sound. Dropping the flag put the
# same input back to a 0.05s seam. The reservoir already absorbs the latency
# this was meant to save.
# ffmpeg's muxer holds back the packets of one stream until it has those of the
# others, for up to max_interleave_delta: 10s unless set. A channel whose audio
# stopped or had a hole held its video that long: the output went quiet for the
# length of the hole, up to 10s, and where the audio did not come back the
# picture ran 10s late for the rest of the tune; only aholes showed anything
# (ffmpeg kept reading). 10s is also as far as the MPEG-TS buffer model lets
# H.264, HEVC and AAC run apart in the stream, so 2s is a trade-off, not a
# limit from the standard: a source that sends its video more than 2s ahead of
# its audio now gets the excess as audio arriving late against the output's
# PCR. Never 0: that holds the video for as long as the audio is missing.
MUX_INTERLEAVE_US = "2000000"

FFMPEG_CMD = [
    FFMPEG_BIN, "-hide_banner", "-loglevel", "+level+info" if STREAM_INFO else "warning",
    *(["-stats"] if FFMPEG_STATS else ["-nostats"] if STREAM_INFO else []),   # at info the progress line is on by default
    "-analyzeduration", "1000000", "-probesize", "500000",
    "-i", "pipe:0",
    "-map", "0:v", "-map", "0:a:0",
    "-c:v", "copy",
    *(["-bsf:v", "dump_extra=freq=keyframe"] if DUMP_EXTRA else []),
    *AUDIO_ARGS[AUDIO_CODEC],
    *(["-af", "aresample=async=1"] if AUDIO_FILL_GAPS else []),
    *(["-metadata:s:a:0", f"language={AUDIO_LANG}"] if AUDIO_LANG_OK else []),
    "-f", "mpegts", "-muxdelay", "0", "-muxpreload", "0", "-max_interleave_delta", MUX_INTERLEAVE_US, "pipe:1",
]
# Log-only: decode a copy of the released video in a second ffmpeg and log a
# would-fire line when decoded pictures keep coming out damaged while the TS
# layer is clean (no CC/sync errors, full rate), which none of the TS-side
# detectors can see. Off by default: it costs one video decode per channel.
DECODE_MONITOR = os.getenv("RESV_DECODE_MONITOR", "0") == "1"
# Warning-level lines: the H.264 slice decoder's per-MB error, and the per-frame
# corrupt flag (H.264, MPEG-2). error_resilience's "concealing N DC ..." is
# info-level, so it never reaches this analyzer. The HEVC decoder sets no such
# flag: it says it skipped a NAL unit it could not decode, or names the value it
# choked on. It says less than H.264's: flipped bits often decode without a word.
# The NALU header line comes from the NAL splitter H.264 and HEVC share.
DECODE_ERROR_RE = re.compile(r"corrupt decoded frame|error while decoding MB"
                             r"|Skipping invalid undecodable NALU|Failed to parse header of NALU"
                             r"|cu_qp_delta -?\d+ is outside|CABAC_MAX_BIN")
DECODE_GRACE_S = 20.0                                                 # tune-in: first GOP decodes from mid-stream
DECODE_BURST_GAP_S = 2.0                                              # error lines closer than this are one burst
DECODE_BURST_MAX_S = 10.0                                             # ...up to this long: errors that never stop open a new one
DECODE_WINDOW_S = 60.0
DECODE_BURSTS = 3
DECODE_DROP_QUIET_S = 5.0                                             # a dropped copy chunk breaks the analyzer's own decode
DECODE_QUEUE_CHUNKS = 2048                                            # of PACE_SLICE, ~25MB: the default 5s head start, unpaced, up to ~39 Mbps
DECODE_BEHIND_MAX_S = 10.0                                            # ...and no chunk is queued behind one older than this
DECODE_NICE = 10                                                      # the analyzer yields the CPU to ffmpeg and the pacer
DECODE_CMD = [
    FFMPEG_BIN, "-hide_banner", "-nostats", "-loglevel", "repeat+warning",   # repeat: no "Last message repeated N times"
    "-threads", "1", "-f", "mpegts", "-i", "pipe:0", "-map", "0:v:0", "-f", "null", "-",
]
TS_CHANNEL = re.sub(r"[^A-Za-z0-9_-]", "", os.getenv("RESV_TS_CHANNEL", ""))[:64]
TS_WALLCLOCK = os.getenv("RESV_TS_WALLCLOCK", "1") != "0"             # without a channel: start the output on the wall clock
TS_SEAM_S = 1.0
TS_SAVE_EVERY_S = 2.0
TS_MAX_LEAD_S = 30.0
RELAY_DRAIN_S = 2.0

# All interval math (pacing debt, watchdogs, debounces, rate windows) uses
# time.monotonic(): time.time() is the wall clock, and a backward NTP step of
# T seconds turned into a single time.sleep(T) inside the pacing loop - long
# enough and the cushion drains while we sleep, starving the player. Wall
# clock remains only in log-line timestamps, the output timestamp origin
# (output_ts_offset(), the RESV_TS_CHANNEL timeline) and the marker of
# claim_dry_exit(), which has to outlive this process.

# Last path segment, for log tagging. Strip any query string and cap length so
# a future provider URL shape can't leak an embedded key into the logs.
STREAM_ID = URL.split("?", 1)[0].rstrip("/").rsplit("/", 1)[-1][:48] or "stream"
LOG_DIR = os.getenv("RESV_LOG_DIR", "/data/scripts/logs")              # Dispatcharr AIO container default
try:
    os.makedirs(LOG_DIR, exist_ok=True)
except OSError:
    pass                                                              # unwritable: log() already drops file writes, stderr still works
LOG_FILE = os.path.join(LOG_DIR, "delaybuf.log")
LOG_ROTATE_BYTES = 10 * 1024 * 1024
_log_writes = 0


def _maybe_rotate():
    """Rotate delaybuf.log past LOG_ROTATE_BYTES, keeping one .1. Called at
    startup AND every 512th log() line: rotation used to run only at process
    start, so a single long-lived tune (24/7 channel) grew the file unboundedly
    until the next channel start. Cross-process safe: log() reopens per line,
    and a concurrent rotator losing the os.replace race just raises ENOENT
    here (swallowed)."""
    try:
        if os.path.getsize(LOG_FILE) > LOG_ROTATE_BYTES:
            os.replace(LOG_FILE, LOG_FILE + ".1")
    except OSError:
        pass


_maybe_rotate()


def log(msg, stderr=True, file=True):
    global _log_writes
    if file:
        _log_writes += 1
        if _log_writes % 512 == 0:                                    # ~2h at stats cadence; ~5min under
            _maybe_rotate()                                           # an ffmpeg-stderr storm
        line = f"{time.strftime('%Y-%m-%dT%H:%M:%S%z')} [{STREAM_ID}] {msg}"
        try:
            with open(LOG_FILE, "a") as f:
                f.write(line + "\n")
        except OSError:
            pass
    if stderr:
        write_stderr(f"[delaybuf] {msg}\n")


def write_stderr(text):
    """Write to stderr, Dispatcharr's pipe. Once it has closed that pipe, a
    write raised BrokenPipeError in whatever thread was logging. The fetcher or
    the ffmpeg stderr watcher died of it while the process went on, and with the
    watcher gone nobody read ffmpeg's stderr: ffmpeg blocked once 64KB of it
    piled up, and the stream froze."""
    try:
        sys.stderr.write(text)
        sys.stderr.flush()
    except (OSError, ValueError):
        pass


def write_all(f, data):
    """Write all of data to an unbuffered pipe. A raw write may take only part
    of it (a signal during a blocked write), and the rest would be lost, with
    every later write off the 188-byte grid (invariant #10)."""
    view = memoryview(data)
    while view:
        view = view[f.write(view):]


def ffmpeg_cmd(ts_offset=None):
    if ts_offset is None:
        return FFMPEG_CMD
    return [*FFMPEG_CMD[:-1], "-output_ts_offset", f"{ts_offset:.6f}", FFMPEG_CMD[-1]]


def output_ts_offset(timeline, now):
    """The -output_ts_offset for this process, or None for none. A restart
    with the client still connected used to send PTS back to zero, by however
    long the previous process ran. On the wall clock the next process starts
    where real time has got to, so an outage moves the timestamps forward; a
    switch with no gap can still step back by what the old process's output
    ran ahead of the wall clock. RESV_TS_CHANNEL removes that step too."""
    if timeline:
        return timeline.offset
    return now % TS_WRAP_S if TS_WALLCLOCK else None


def claim_dry_exit(url, now):
    """May this process exit on a dry reservoir? Dispatcharr counts each exit as
    a failure, and three on one channel with no other stream to try end it,
    disconnecting the viewers. Only a stream switch or 1800s without a failure
    clears the count, and a blip short enough to be back within its 8s startup
    clock does neither: three 8s blips ended a one-stream channel where they had
    been three freezes. So one exit per URL per DRY_EXIT_EVERY_S, kept in a marker
    file because the next exit is by another process; later outages ride it out
    and Dispatcharr's health monitor still acts on them. Returns None when
    granted, else the seconds since the last exit. A marker that cannot be
    written cannot keep the limit, so it refuses (float inf). The name is a hash:
    provider URLs carry credentials."""
    path = os.path.join(LOG_DIR, f"dryexit-{hashlib.sha256(url.encode()).hexdigest()[:16]}")
    try:
        age = now - os.path.getmtime(path)
    except OSError:
        age = None
    if age is not None and 0 <= age < DRY_EXIT_EVERY_S:
        return age
    try:
        with open(path, "w"):
            pass
        os.utime(path, (now, now))
    except OSError:
        return float("inf")
    return None


def timeline_path():
    return os.path.join(LOG_DIR, f"pts-{TS_CHANNEL}.json")


def timeline_projection(path, now):
    try:
        with open(path) as f:
            state = json.load(f)
        end, wall = float(state["end"]), float(state["wall"])
    except (OSError, ValueError, KeyError, TypeError, OverflowError):
        return None
    if not (math.isfinite(end) and math.isfinite(wall)):
        return None
    projected = end + max(now - wall, 0.0)
    return projected if projected - now < TS_WRAP_S / 2 else None


def pes_pts(buf_, i):
    if not buf_[i + 1] & 0x40 or not buf_[i + 3] & 0x10:
        return None
    p = i + 4
    if buf_[i + 3] & 0x20:
        p += 1 + buf_[i + 4]
    if p + 14 > i + 188 or buf_[p:p + 3] != b"\x00\x00\x01" or not buf_[p + 7] & 0x80:
        return None
    b = buf_[p + 9:p + 14]
    return ((b[0] >> 1) & 0x07) << 30 | b[1] << 22 | (b[2] >> 1) << 15 | b[3] << 7 | b[4] >> 1


class Timeline:
    def __init__(self, path, now):
        self.path = path
        projected = timeline_projection(path, now)
        self.origin = now if projected is None else max(now, projected + TS_SEAM_S)
        self.offset = self.origin % TS_WRAP_S
        self.started = time.monotonic()
        self.high = None
        self.rejected = 0
        self.saved_at = float("-inf")

    def observe(self, pts, now=None):
        expected = self.origin + ((time.monotonic() if now is None else now) - self.started)
        base = self.origin - self.offset + pts / 90000.0
        seconds = base + round((expected - base) / TS_WRAP_S) * TS_WRAP_S
        if seconds > expected + TS_MAX_LEAD_S:
            self.rejected += 1
            return
        if self.high is None or seconds > self.high:
            self.high = seconds

    def end(self):
        return self.high

    def save(self, now):
        self.saved_at = time.monotonic()
        end = self.end()
        if end is None:
            return
        try:
            with open(f"{self.path}.lock", "a") as lock:
                fcntl.flock(lock, fcntl.LOCK_EX)
                projected = timeline_projection(self.path, now)
                if projected is not None and projected > end:
                    return
                tmp = f"{self.path}.{os.getpid()}"
                with open(tmp, "w") as f:
                    json.dump({"end": end, "wall": now}, f)
                os.replace(tmp, self.path)
        except OSError:
            pass


def stdout_relay(ff, timeline, out=None):
    out = out or sys.stdout.buffer
    carry = b""
    try:
        while True:
            chunk = os.read(ff.stdout.fileno(), CHUNK)
            if not chunk:
                break
            out.write(chunk)
            out.flush()
            data = carry + chunk
            i = data.find(0x47)
            while 0 <= i and i + 188 <= len(data):
                if data[i] != 0x47:
                    i = data.find(0x47, i + 1)
                    continue
                pts = pes_pts(data, i)
                if pts is not None:
                    timeline.observe(pts)
                i += 188
            carry = data[i:] if 0 <= i else b""
    except (BrokenPipeError, OSError, ValueError):
        pass
    finally:
        try:
            ff.stdout.close()
        except Exception:
            pass


def ts_sync(buf_, start):
    n = len(buf_)
    i = buf_.find(0x47, start)
    while 0 <= i:
        if i + 376 >= n:
            return -1                                                 # not enough data to confirm; carry
        if buf_[i + 188] == 0x47 and buf_[i + 376] == 0x47:
            return i
        i = buf_.find(0x47, i + 1)
    return -1


def pcr_seconds(buf_, i):
    base = (buf_[i + 6] << 25 | buf_[i + 7] << 17 | buf_[i + 8] << 9
            | buf_[i + 9] << 1 | buf_[i + 10] >> 7)
    ext = (buf_[i + 10] & 0x01) << 8 | buf_[i + 11]
    return (base * 300 + ext) / 27_000_000.0


def pes_time(buf_, i):
    return ((buf_[i] >> 1 & 0x7) << 30 | buf_[i + 1] << 22 | (buf_[i + 2] >> 1) << 15
            | buf_[i + 3] << 7 | buf_[i + 4] >> 1)


def opens_with_sps(buf_, start, end, stream_type):
    """Whether the PES payload of a random-access packet carries a sequence
    parameter set: H.264 NAL 7, HEVC 32-34 (VPS/SPS/PPS lead an IRAP). Some
    providers set random_access_indicator on packets with no IDR in them (#32);
    released from one, ffmpeg's probe still finds no SPS. Other codecs: the flag alone."""
    if stream_type not in (0x1B, 0x24):
        return True
    if buf_[start:start + 3] == b"\x00\x00\x01" and end - start >= 9:
        start += 9 + buf_[start + 8]                                  # past the PES header
    i = buf_.find(b"\x00\x00\x01", start, end - 3)
    while i >= 0:
        b = buf_[i + 3]
        if (b & 0x1F == 7) if stream_type == 0x1B else (32 <= b >> 1 & 0x3F <= 34):
            return True
        i = buf_.find(b"\x00\x00\x01", i + 3, end - 3)
    return False


def carries_audio(stream_type, buf_, start, end):
    if stream_type in AUDIO_STREAM_TYPES:
        return True
    if stream_type != 0x06:
        return False
    while start + 2 <= end:
        if buf_[start] in AUDIO_DESCRIPTOR_TAGS:
            return True
        start += 2 + buf_[start + 1]
    return False


class TrackHoles:
    def __init__(self):
        self.pid = None
        self.last = None
        self.span = 0.0
        self.holes = 0.0
        self.seen = False
        self.pending_disc = False
        self.head = None

    def adopt(self, pid):
        if pid != self.pid:
            self.pid = pid
            self.last = None
            self.head = None

    def observe(self, t):
        skip, self.pending_disc = self.pending_disc, False
        self.seen = True
        last, self.last = self.last, t
        if last is None or skip:
            return
        delta = ((t - last) % (1 << 33)) / 90000.0
        if delta >= 10.0:
            return
        self.span += delta
        if delta > STREAM_HOLE_S:
            self.holes += delta

    def take(self):
        span, holes, seen = self.span, self.holes, self.seen
        self.span = self.holes = 0.0
        self.seen = False
        return (round(100 * holes / span) if span > 0 else 0), seen, span


def packet_pcr(buf_, i):
    if not buf_[i + 3] & 0x20:
        return None
    aflen = buf_[i + 4]
    if aflen < 7 or not buf_[i + 5] & 0x10:
        return None
    pid = (buf_[i + 1] & 0x1F) << 8 | buf_[i + 2]
    return pid, pcr_seconds(buf_, i), bool(buf_[i + 5] & 0x80)


class TsParser:
    """Observes the ingest byte stream at TS-packet level. Two jobs:

    1. PCR clock: bytes-per-PCR-second is the content's true byte rate.
       Garbage PCRs (the CDN corruption family that freezes -re) are
       rejected by a plausibility window on the wrap-aware delta; a wedged
       chain re-anchors after a run of rejects. Two clocks run on it, and
       each mark holds both at a stream offset. cum_pcr, the accepted steps
       as they are, gives the cushion in real seconds of media instead of a
       byte estimate. pace_s is what the release is paced on: the same steps,
       each bounded (PCR_STEP_OVER_S), plus the stretches cum_pcr leaves out
       because no PCR step covers them, at the byte rate.
    2. Continuity counters per PID: telemetry only in v6 (counted, logged,
       never acted on) - evidence first, actions later.

    Deque append/popleft are thread-safe; the fetcher feeds, the pacer
    reads. Stats counters are plain ints (GIL-atomic reads, drift is fine).
    Marks are keyed on the stream offset of the end of the packet carrying
    the PCR, counted in `fed`, the bytes fed so far: every piece the fetcher
    puts in the reservoir is fed here once, so `fed` tracks the reservoir's
    in_total and the pacer's released-byte count lines up with the marks.
    """

    def __init__(self):
        self.fed = 0
        self.base = 0                                                 # stream offset of the buffer being parsed
        self.cc_errors = 0
        self.sync_losses = 0
        self.pcr_rejects = 0
        self.pcr_disc = 0
        self.pcr_back = 0                                             # backward PCR jumps (CDN overlap-replay signal)
        self.cum_pcr = 0.0
        self.pace_s = 0.0                                             # the pacing clock at pace_at, the last PCR it took in
        self.pace_at = 0
        self.held_rate = None                                         # content rate from before a step that was cut, for the next mark
        self.rate_marks = deque()                                     # (fed, cum_pcr), ~90s content span
        self.cush_marks = deque()                                     # (fed, cum_pcr, pace_s or None), popped as released
        self.pmt_pid = None
        self.program = None                                           # our program_number, where programs share the PMT PID
        self.pmt_pcr_pid = None                                       # PCR_PID the PMT names, None for none (0x1FFF)
        self.first_rap = None                                         # stream offset of the first video random-access packet
        self.tables = {}                                              # pid -> packets of the last whole PAT/PMT before first_rap
        self.table_pkts = {}                                          # pid -> packets of the PAT/PMT section being assembled
        self.video_type = None                                        # PMT stream_type of the video PID
        self.video = TrackHoles()
        self.audio = TrackHoles()
        self.holes_lock = threading.Lock()
        self.restarts = {}                                            # sample digest -> (first seen, last seen, times), latest last
        self.clip = False                                             # the upstream was found to repeat a clip
        self.on_reconnect()

    def on_reconnect(self):
        """New HTTP connection: new CC phase, PCR chain re-anchors without
        advancing cum_pcr (the seam counts as 0s of content - slightly
        underestimates cushion, never overestimates). Marks are kept so the
        cushion stays measurable across plain EOF reconnects."""
        self.carry = b""
        self.synced = False
        self.cc = {}                                                  # pid -> (last_cc, dup_seen)
        self.pcr_pid = None
        self.last_pcr = None
        self.reject_run = 0
        self.others = {}                                              # pid -> (last PCR, seconds run, count) since pcr_pid's last
        self.own_steps = deque(maxlen=8)                              # the clock's last accepted steps, on this PID
        self.video.last = self.audio.last = None
        self.video.head = self.audio.head = None
        self.psi = {}
        self.sample = None                                            # packets since a restart, until CLIP_SAMPLE_BYTES
        self.rewound = False                                          # the last PCR was already behind last_pcr

    def feed(self, data):
        self.base = self.fed - len(self.carry)                       # stream offset of buf_[0]
        self.fed += len(data)
        buf_ = self.carry + data if self.carry else data
        n = len(buf_)
        i = 0 if self.synced else self._sync(buf_, 0)
        while 0 <= i and i + 188 <= n:
            if buf_[i] != 0x47:
                self.sync_losses += 1
                self.synced = False
                i = self._sync(buf_, i + 1)
                continue
            self._packet(buf_, i)
            i += 188
        self.carry = buf_[i:] if i >= 0 else buf_[-376:]

    def _sync(self, buf_, start):
        """Find a 0x47 confirmed by two more at 188-byte stride."""
        i = ts_sync(buf_, start)
        if i >= 0:
            self.synced = True
        return i

    def _packet(self, buf_, i):
        b3 = buf_[i + 3]
        pid = (buf_[i + 1] & 0x1F) << 8 | buf_[i + 2]
        if pid == 0x1FFF:                                             # null packets: CC undefined by spec
            return
        afc = b3 >> 4 & 0x3
        disc = False
        if afc & 0x2:                                                 # adaptation field present
            aflen = buf_[i + 4]
            if aflen >= 1 and buf_[i + 5] & 0x80:
                disc = True                                           # discontinuity_indicator: CC jump legal
            if aflen >= 7 and buf_[i + 5] & 0x10:                     # PCR_flag
                self._pcr(buf_, i, pid, disc)
        if self.sample is not None:
            self.sample += buf_[i:i + 188]
            if len(self.sample) >= CLIP_SAMPLE_BYTES:
                self._restarted(hashlib.sha256(self.sample).digest(), time.monotonic())
                self.sample = None
        if disc and pid in (self.pcr_pid, self.video.pid, self.audio.pid):
            self.video.pending_disc = self.audio.pending_disc = True
        if afc & 0x1:
            start = i + 4 + (1 + buf_[i + 4] if afc & 0x2 else 0)
            end = i + 188
            pusi = buf_[i + 1] & 0x40
            if start < end:
                if pid == 0 or pid == self.pmt_pid:
                    if self.first_rap is None:                        # keep every packet of the section, not just its first
                        pkts = [] if pusi else self.table_pkts.get(pid, [])
                        self.table_pkts[pid] = pkts + [bytes(buf_[i:i + 188])]
                    if self._psi(buf_, start, end, pid, pusi) and self.first_rap is None:
                        self.tables[pid] = b"".join(self.table_pkts.pop(pid, []))
                elif pid == self.video.pid and (pusi or self.video.head is not None):
                    if (self.first_rap is None and pusi and afc & 0x2 and buf_[i + 4] and buf_[i + 5] & 0x40
                            and opens_with_sps(buf_, start, end, self.video_type)):
                        self.first_rap = self.base + i
                    self._pes(buf_, start, end, self.video, pusi)
                elif pid == self.audio.pid and (pusi or self.audio.head is not None):
                    self._pes(buf_, start, end, self.audio, pusi)
        if afc & 0x1:                                                 # CC increments only on payload packets
            cc = b3 & 0x0F
            prev = self.cc.get(pid)
            if prev is None or disc:
                self.cc[pid] = (cc, False)
            else:
                last, dup = prev
                if cc == (last + 1) & 0xF:
                    self.cc[pid] = (cc, False)
                elif cc == last and not dup:
                    self.cc[pid] = (cc, True)                         # one duplicate packet is legal
                else:
                    self.cc_errors += 1
                    self.cc[pid] = (cc, False)

    def _pcr(self, buf_, i, pid, disc):
        pcr = pcr_seconds(buf_, i)
        if self.pcr_pid is None:
            self.pcr_pid = pid                                        # lock onto the first PCR carrier
        elif pid != self.pcr_pid and not self._moved_to(pid, pcr, i):
            return                                                    # one clock only
        if self.last_pcr is None:
            self.last_pcr = pcr
            self._watch_restart()
            self._mark(i)
            return
        if pcr == self.last_pcr:                                      # duplicate packet (legal): not garbage
            return
        raw = pcr - self.last_pcr                                     # signed: small negatives = real rewind
        if disc:
            if -TS_WRAP_S / 2 < raw < -0.5:
                self._watch_restart()                                 # a loop that flags its own seam
            self.pcr_disc += 1
            self.last_pcr = pcr                                       # legal jump: re-anchor, no cum advance
            self.others.clear()
            self._mark(i)
            return
        rewound, self.rewound = self.rewound, -TS_WRAP_S / 2 < raw < -0.5   # large negatives = wrap aliasing (ignore)
        # Once per jump: every PCR up to the re-anchor is behind last_pcr too,
        # and each used to be counted and logged, 26 for one jump.
        if self.rewound and not rewound:
            self.pcr_back += 1
            self._watch_restart()
            log(f"pcr backward jump: {raw:.1f}s "
                f"(last={self.last_pcr:.1f} cur={pcr:.1f})", stderr=False)
        delta = (pcr - self.last_pcr) % TS_WRAP_S
        if 0.0 < delta < 10.0:
            self.reject_run = 0
            self.cum_pcr += delta
            self.last_pcr = pcr
            self.own_steps.append(delta)
            if self.others:
                self.others.clear()                                   # the clock's PID is alive; rejects don't say so
            self._mark(i, delta)
            self.rate_marks.append((self.pace_at, self.cum_pcr))
            rm = self.rate_marks
            while len(rm) > 2 and self.cum_pcr - rm[0][1] > 90.0:
                rm.popleft()
        else:
            self.pcr_rejects += 1
            self.reject_run += 1
            if self.reject_run > 25:                                  # chain wedged on an accepted garbage
                self.last_pcr = pcr                                   # sample: re-anchor on the live values
                self.reject_run = 0
                self._mark(i)

    def _watch_restart(self):
        """The stream starts here, or starts over: sample it, from this packet on."""
        if not self.clip:
            self.sample = bytearray()

    def _restarted(self, digest, now):
        """One restart's sample. Log-only, once per tune: the upstream repeats itself."""
        first, last, times = self.restarts.pop(digest, (now, now, 0))
        if now - last > CLIP_GAP_S:
            first, times = now, 0
        times += 1
        self.restarts[digest] = (first, now, times)
        if len(self.restarts) > CLIP_KEEP:
            del self.restarts[next(iter(self.restarts))]
        if times >= CLIP_TIMES and now - first >= CLIP_SPAN_S:
            self.clip = True
            log(f"upstream is repeating itself: the same video from the same start, {times} times in {now - first:.0f}s. "
                f"Likely a provider notice on a loop (channel offline, too many connections), "
                f"or an edge stuck on old content")

    def _moved_to(self, pid, pcr, i):
        """A PCR on another PID than the clock's: whether the clock moves there.
        Only once the clock's PID has sent no PCR the chain took, while this one
        ran a clock (steps of at most PCR_RUN_STEP_MAX_S), for PCR_SILENT_STEPS
        of the clock's own recent steps: at least PCR_SILENT_NAMED_MIN_S if the
        PMT names this PID, PCR_SILENT_MIN_S if not; and only if the bytes since
        then bear that silence out (PCR_SILENT_BYTE_SHARE), for up to
        PCR_SILENT_BYTE_MAX_S of it. That follows a move
        the PMT announces, one it doesn't, and leaves a clock PID that only
        sends garbage. A PID whose PCRs keep coming at its usual spacing keeps
        the clock whatever the PMT says (taking the PMT's word at once ran the
        release fast where a sparse PCR it named and a dense one elsewhere took
        turns), and a stray PCR, a jump, or PCRs alongside the clock's own move
        nothing. The new chain starts as one after a reconnect: no content
        counted for the seam, its bytes at the byte rate."""
        last, ran, count = self.others.get(pid, (pcr, 0.0, 0))
        step = (pcr - last) % TS_WRAP_S
        if step > PCR_RUN_STEP_MAX_S:
            ran, count = 0.0, 0                                       # not a running clock: start over
        else:
            ran += step
        self.others[pid] = (pcr, ran, count + 1)
        named = pid == self.pmt_pcr_pid
        floor = PCR_SILENT_NAMED_MIN_S if named else PCR_SILENT_MIN_S
        if count < PCR_SILENT_STEPS or ran < max(floor, PCR_SILENT_STEPS * max(self.own_steps, default=0.0)):
            return False
        rate = self.byte_rate()
        if (rate and self.rate_marks and ran < PCR_SILENT_BYTE_MAX_S
                and (self.base + i + 188 - self.rate_marks[-1][0]) / rate < PCR_SILENT_BYTE_SHARE * ran):
            return False                                              # one PID's run of packets, not silence
        why = f"no PCR on {self.pcr_pid:#x} for {ran:.1f}s" + (", the PMT names it" if named else "")
        log(f"pcr clock: moving from PID {self.pcr_pid:#x} to {pid:#x} ({why})", stderr=False)
        self.pcr_pid = pid
        self.last_pcr = None
        self.reject_run = 0
        self.others.clear()
        self.own_steps.clear()
        return True

    def _mark(self, i, delta=None):
        """Advance the pacing clock to the PCR packet at i and put a mark there.
        `delta` is the PCR step since the last accepted one, None where the
        chain broke (a new connection, a discontinuity flag, a re-anchor): the
        bytes since the last mark then count at the byte rate."""
        # Keyed on the end of this packet, not of the chunk it came in: a chunk
        # is 94KB, 0.75s of a 1 Mbps channel, and the pacer reads its position
        # off these marks (6.6.0).
        at = self.base + i + 188
        rate = self.held_rate or self.content_rate()
        self.held_rate = None
        if rate:
            step = byte_s = (at - self.pace_at) / rate
            if delta is not None:
                rm = self.rate_marks
                usual = (rm[-1][1] - rm[0][1]) / (len(rm) - 1)        # or light stretches of a channel with sparse PCRs are cut
                step = min(delta, max(byte_s, usual) + PCR_STEP_OVER_S)
                if step < delta:
                    # Likely garbage, and the content rate takes it in whole:
                    # early in a tune that halves it, and the rejects up to the
                    # re-anchor would be charged twice their time.
                    self.held_rate = rate
            self.pace_s += step
        self.pace_at = at
        if self.cum_pcr:                                              # unmeasurable before the first accepted step
            # No pacing position before the content rate is known: there is
            # nothing to price a break with, and a PCR that never settles would
            # have every byte between its breaks count as 0s.
            self.cush_marks.append((at, self.cum_pcr, self.pace_s if rate else None))

    def _psi(self, buf_, start, end, pid, pusi):
        if pusi:
            begin = start + 1 + buf_[start]
            if begin >= end:
                self.psi.pop(pid, None)
                return
            section = bytearray(buf_[begin:end])
        elif pid in self.psi:
            section = self.psi[pid] + buf_[start:end]
        else:
            return
        if len(section) >= 3:
            total = 3 + ((section[1] & 0x0F) << 8 | section[2])
            if total > PSI_MAX_BYTES:
                self.psi.pop(pid, None)
                return
            if len(section) >= total:
                self.psi.pop(pid, None)
                if total < 8 or not section[5] & 0x01:
                    return
                if pid == 0:
                    self._pat(bytes(section[:total]))
                elif not self._pmt(bytes(section[:total])):
                    return                                            # not our program's: not a table to keep
                return True
        self.psi[pid] = section

    def _pat(self, section):
        if section[0] != 0x00:
            return
        programs = [(section[j] << 8 | section[j + 1], (section[j + 2] & 0x1F) << 8 | section[j + 3])
                    for j in range(8, len(section) - 7, 4) if section[j] << 8 | section[j + 1]]
        if programs:
            program, pmt_pid = programs[0]
            if pmt_pid != self.pmt_pid:
                self.psi.pop(self.pmt_pid, None)
                self.pmt_pid = pmt_pid
            # Programs that share one PMT PID have to be told apart by the number
            # in each section. Only then: a PMT may carry another number than its
            # PAT entry, and ffmpeg plays it.
            self.program = program if any(p == pmt_pid for _, p in programs[1:]) else None

    def _pmt(self, section):
        """Our program's PMT: True when it was one."""
        stop = len(section) - 4
        if section[0] != 0x02 or stop < 12:
            return False
        if self.program is not None and section[3] << 8 | section[4] != self.program:
            return False                                              # another program's PMT on the same PID
        pcr_pid = (section[8] & 0x1F) << 8 | section[9]
        self.pmt_pcr_pid = None if pcr_pid == 0x1FFF else pcr_pid    # 0x1FFF: the program carries no PCR
        j = 12 + ((section[10] & 0x0F) << 8 | section[11])
        video = audio = None
        while j + 5 <= stop:
            pid = (section[j + 1] & 0x1F) << 8 | section[j + 2]
            info = (section[j + 3] & 0x0F) << 8 | section[j + 4]
            if video is None and section[j] in VIDEO_STREAM_TYPES:
                video = pid
                self.video_type = section[j]
            elif audio is None and carries_audio(section[j], section, j + 5, min(j + 5 + info, stop)):
                audio = pid
            j += 5 + info
        with self.holes_lock:
            self.video.adopt(video)
            self.audio.adopt(audio)
        return True

    def _pes(self, buf_, start, end, track, pusi):
        if pusi:
            head = bytes(buf_[start:min(end, start + PES_HEAD_BYTES)])
        else:
            head = track.head + bytes(buf_[start:min(end, start + PES_HEAD_BYTES - len(track.head))])
        track.head = None
        if len(head) < 9:
            track.head = head
            return
        if head[:3] != b"\x00\x00\x01":
            return
        flags = head[7] & 0xC0
        need = 19 if flags == 0xC0 else 14 if flags & 0x80 else 0
        if not need:
            return
        if len(head) < need:
            track.head = head
            return
        t = pes_time(head, 14 if flags == 0xC0 else 9)
        with self.holes_lock:
            track.observe(t)

    def take_holes_pct(self):
        with self.holes_lock:
            video, video_seen, video_span = self.video.take()
            audio, audio_seen, audio_span = self.audio.take()
            video_pid, audio_pid = self.video.pid, self.audio.pid
        if video_span >= TRACK_MISSING_AFTER_S and audio_pid is not None and not audio_seen:
            audio = 100
        if audio_span >= TRACK_MISSING_AFTER_S and video_pid is not None and not video_seen:
            video = 100
        return video, audio

    def byte_rate(self):
        """Mux bytes per second of content time, or None before PCR lock."""
        rm = self.rate_marks
        if len(rm) < 2:
            return None
        (o0, p0), (o1, p1) = rm[0], rm[-1]
        if p1 - p0 < 1.5:                                             # startup: even a short span beats the
            return None                                               # burst-inflated arrival rate
        return (o1 - o0) / (p1 - p0)

    def content_rate(self):
        """byte_rate() as a pacing reference: never under RATE_FLOOR."""
        rate = self.byte_rate()
        return None if rate is None else max(rate, RATE_FLOOR)

    def chunk_s(self):
        """Seconds one upstream read takes at this channel's bitrate: r.read(CHUNK)
        returns only once it has the whole CHUNK, so a slow channel arrives in
        lumps this far apart however healthy it is. RATE_FLOOR is not a floor on
        the channel here, only the guess before PCR lock."""
        return CHUNK / (self.byte_rate() or RATE_FLOOR)

    def positions(self, released_total):
        """Where the release is on both clocks, off one read of the marks.
        Content: cum_pcr at the last mark at or before released_total, or None
        if unmeasurable (pre-PCR-lock, or right after a reconnect seam).
        Pacing: pace_s interpolated by bytes between the marks around it, or
        None before the content rate is known and with no mark past it yet,
        at the end of a near-empty reservoir."""
        cm = self.cush_marks
        while len(cm) >= 2 and cm[1][0] <= released_total:
            cm.popleft()
        if not cm or cm[0][0] > released_total:
            return None, None
        o0, released_s, p0 = cm[0]
        if p0 is None or len(cm) < 2:
            return released_s, None
        o1, _, p1 = cm[1]
        if o1 <= released_total:                                      # the fetcher put it there since the loop above
            return released_s, None
        return released_s, p0 + (p1 - p0) * (released_total - o0) / (o1 - o0)

    def released_pcr(self, released_total):
        return self.positions(released_total)[0]

    def cushion_s(self, released_total):
        """Seconds of media in the reservoir, or None if unmeasurable."""
        released = self.released_pcr(released_total)
        return None if released is None else self.cum_pcr - released


class Reservoir:
    """The RAM buffer between the fetcher (put) and the pacer (take). Every
    field moves under `cond`; `in_total - bytes` is the released-or-flushed
    byte count the parser's cushion marks are compared against."""

    def __init__(self, stop):
        self.stop = stop
        self.cond = threading.Condition()
        self.chunks = deque()
        self.bytes = 0
        self.in_total = 0
        self.eof = False                                              # the fetcher has ended; nothing more will arrive
        self.in_marks = deque()                                       # (monotonic ts, in_total) samples
        self.dry_since = None                                         # when the release emptied it, None while it holds data
        self.dry_counted_to = 0.0                                     # empty time up to here has been reported
        self.dry_spells = []                                          # (spell length, part not reported yet) since take_dry()
        self.waited = 0.0                                             # seconds take() waited on it empty (pump thread)

    @property
    def full(self):
        return self.bytes >= MAX_BYTES

    def put(self, piece):
        with self.cond:
            while self.bytes >= MAX_BYTES and not self.stop.is_set():
                self.cond.wait(1)
            if self.dry_since is not None:
                now = time.monotonic()
                if now - self.dry_since >= DRY_SPELL_MIN_S:
                    self.dry_spells.append((now - self.dry_since, now - max(self.dry_since, self.dry_counted_to)))
                self.dry_since = None
            self.chunks.append(piece)
            self.bytes += len(piece)
            self.in_total += len(piece)
            self.in_marks.append((time.monotonic(), self.in_total))
            self.cond.notify_all()

    def take(self, timeout):
        """Pop up to PACE_SLICE bytes, returning the released-byte total
        snapshotted under the same lock (in_total and bytes both move under
        cond, so reading them together avoids a torn read). Returns (None, 0)
        on stop or once the fetcher has ended and the reservoir is drained,
        and (b"", released) when nothing arrived within `timeout`: the caller
        keeps its telemetry going while the reservoir is dry. The time it
        waits is added to `waited`: the release starved, where an empty
        reservoir alone may only be between two reads."""
        with self.cond:
            if not self.chunks and not self.eof and not self.stop.is_set():
                start = time.monotonic()
                self.cond.wait(timeout)
                self.waited += time.monotonic() - start
            if self.stop.is_set() or (not self.chunks and self.eof):
                return None, 0
            if not self.chunks:
                return b"", self.in_total - self.bytes
            d = self.chunks.popleft()
            if len(d) > PACE_SLICE:
                self.chunks.appendleft(d[PACE_SLICE:])
                d = d[:PACE_SLICE]
            self.bytes -= len(d)
            if not self.chunks:
                self.dry_since = time.monotonic()
            self.cond.notify_all()
            return d, self.in_total - self.bytes

    def skip_to(self, offset):
        """Drop what is left before stream offset `offset`; it counts as
        released. Takes the offset, not a count, so it holds after a take or
        a flush too: what has left the reservoir is not dropped again."""
        with self.cond:
            n = offset - (self.in_total - self.bytes)
            while n > 0 and self.chunks:
                d = self.chunks.popleft()
                if len(d) > n:
                    self.chunks.appendleft(d[n:])
                    d = d[:n]
                self.bytes -= len(d)
                n -= len(d)
            self.cond.notify_all()

    def flush(self):
        with self.cond:
            if self.chunks:
                self.dry_since = time.monotonic()
            self.chunks.clear()
            self.bytes = 0
            self.cond.notify_all()

    def close(self):
        """The fetcher has ended: wake the prefill and the pacer."""
        with self.cond:
            self.eof = True
            self.cond.notify_all()

    def wake(self):
        with self.cond:
            self.cond.notify_all()

    def wait_prefill(self, min_bytes, max_s):
        t0 = time.monotonic()
        with self.cond:
            while (self.bytes < min_bytes and not self.eof
                   and time.monotonic() - t0 < max_s and not self.stop.is_set()):
                self.cond.wait(0.5)

    def take_dry(self, min_spell):
        """Seconds it sat empty since the last call, in spells of at least
        min_spell. A spell still open counts up to now and goes on from there."""
        now = time.monotonic()
        with self.cond:
            total = sum(part for spell, part in self.dry_spells if spell >= min_spell)
            self.dry_spells.clear()
            if self.dry_since is not None and now - self.dry_since >= min_spell:
                total += now - max(self.dry_since, self.dry_counted_to)
                self.dry_counted_to = now
        return total

    def in_rate(self):
        """Rolling arrival byte rate (fallback when PCR is unavailable). The
        window ends at *now*, not the last arrival - ending at the last arrival
        excluded in-progress gaps and overstated the rate by ~4% on a bursty
        feed, which cancelled the 0.97 release floor (v5 cushion bug)."""
        marks = self.in_marks
        now = time.monotonic()
        while len(marks) > 2 and now - marks[0][0] > RATE_WINDOW_S:
            marks.popleft()
        if len(marks) < 2:
            return RATE_FLOOR
        (t0, b0) = marks[0]
        b1 = marks[-1][1]
        if now - t0 < 5:
            return RATE_FLOOR
        return max((b1 - b0) / (now - t0), RATE_FLOOR)


class ReplaySkip:
    """RESV_REPLAY_SKIP: after a plain reconnect the edge often resends seconds
    that were already ingested. Holds the new connection's bytes until its PCR
    passes the last PCR taken before the seam, drops what came before that
    point, and passes everything through untouched whenever the seam can't be
    placed."""

    def __init__(self, parser, reservoir):
        self.parser = parser
        self.reservoir = reservoir
        self.seam = None
        self.held = bytearray()
        self.scan = self.first = self.prev = None
        self.advanced_at = 0

    def arm(self, allowed=True):
        self.held = bytearray()
        self.scan = self.first = self.prev = None
        self.advanced_at = 0
        p = self.parser
        ready = allowed and REPLAY_SKIP and p.pcr_pid is not None and p.last_pcr is not None
        self.seam = (p.pcr_pid, p.last_pcr) if ready else None

    def _release(self, reason):
        out, self.held = self.held, bytearray()
        self.seam = None
        if reason:
            log(f"replay after reconnect: {reason}; passing through", stderr=False)
        return out

    def release_held(self):
        if self.seam is None or not self.held:
            return b""
        return self._release("connection ended before the seam")

    def running_low(self):
        crate = self.parser.content_rate()
        return crate is not None and self.reservoir.bytes < crate * REPLAY_MIN_CUSHION_S

    def feed(self, data):
        if self.seam is None:
            return data
        held = self.held
        held.extend(data)
        if self.reservoir.bytes + len(held) > MAX_BYTES:
            return self._release("replay does not fit in the reservoir")
        if self.running_low():
            return self._release("reservoir running low")
        if self.scan is None:
            start = ts_sync(held, 0)
            if start < 0:
                return self._release("no TS sync within the hold limit") if len(held) > REPLAY_HOLD_BYTES else b""
            self.scan = self.advanced_at = start
        pid_seam, seam = self.seam
        i = self.scan
        while i + 188 <= len(held):
            if i - self.advanced_at > REPLAY_HOLD_BYTES:
                return self._release("no PCR within the hold limit" if self.first is None
                                     else "PCR not advancing through the replay")
            if held[i] != 0x47:
                return self._release("lost TS sync")
            found = packet_pcr(held, i)
            if found and found[0] == pid_seam:
                _, pcr, disc = found
                if disc:
                    return self._release("discontinuity flag")
                ahead = (pcr - seam) % TS_WRAP_S
                past_seam = 0 < ahead < TS_WRAP_S / 2
                if self.first is None:
                    if past_seam:
                        return self._release("")
                    behind = (seam - pcr) % TS_WRAP_S
                    if behind > REPLAY_MAX_S:
                        return self._release(f"{behind:.0f}s back is beyond RESV_REPLAY_MAX_S")
                    self.first = self.prev = pcr
                    self.advanced_at = i
                else:
                    step = (pcr - self.prev) % TS_WRAP_S
                    if step > REPLAY_STEP_MAX_S:
                        return self._release("PCR not advancing through the replay")
                    if step > 0:
                        self.prev = pcr
                        self.advanced_at = i
                    if past_seam:
                        skipped = (seam - self.first) % TS_WRAP_S
                        log(f"replay after reconnect: skipped {skipped:.1f}s "
                            f"({i / 1e6:.1f}MB) already delivered", stderr=False)
                        del held[:i]
                        self.held = bytearray()
                        self.seam = None
                        return held
            i += 188
        self.scan = i
        return b""


class PacketAligner:
    """Cuts one upstream connection into whole TS packets, so everything in
    the reservoir starts on a packet boundary. align_to_188() on the write side
    counts bytes; that keeps writes aligned only while every byte before them
    was. A connection that started mid-packet, or ended mid-packet (an EOF
    lands wherever the edge stopped), shifted every later write by the
    leftover, for the rest of the tune. Within a connection the bytes are
    contiguous, so after the first sync only the unfinished last packet is
    carried; garbage inside the stream is passed on for the parser to count,
    as before. A connection with no TS sync in its first CHUNK is not a TS at
    all: it passes through, so ffmpeg fails on it as it always did instead of
    the stream going quiet. So does a short answer that never showed a sync
    (an error text, a fragment of under three packets). Either is padded with
    0xFF to the next packet boundary when its connection ends, so whatever
    follows starts back on the grid; ffmpeg skips filler as it skips the junk
    before it."""

    def __init__(self):
        self.carry = b""
        self.state = "seeking"                                        # -> "aligned", or "raw" when there is no TS to align
        self.lead = 0                                                 # bytes dropped before the first packet
        self.passed = 0                                               # bytes passed on unaligned (raw mode)

    def feed(self, data):
        buf_ = self.carry + data if self.carry else data
        self.carry = b""
        if self.state == "raw":
            self.passed += len(buf_)
            return buf_
        start = 0
        if self.state == "seeking":
            start = ts_sync(buf_, 0)
            if start < 0:
                if len(buf_) < CHUNK:
                    self.carry = buf_
                    return b""
                self.state = "raw"
                self.passed = len(buf_)
                log(f"upstream connection: no TS sync in its first {len(buf_) // 1024}KB; passing it on unaligned")
                return buf_
            self.state = "aligned"
            self.lead = start
        end = start + (len(buf_) - start) // 188 * 188
        self.carry = buf_[end:]
        return buf_[start:end]

    def finish(self):
        """The connection is over. Returns (rest, dropped): bytes still to pass
        on (what an unaligned connection left, padded to the packet grid), and
        the unfinished last packet of an aligned stream, which can never
        complete and is dropped."""
        carry, self.carry = self.carry, b""
        if self.state == "aligned":
            return b"", len(carry)
        pad = -(self.passed + len(carry)) % 188
        return carry + b"\xff" * pad, 0


def abort_read(response):
    """Unblock an r.read() stuck in the fetcher thread on a silent socket.
    response.close() cannot: the buffered reader holds its lock for the whole
    blocked read, and close() waits for that lock, i.e. for the socket timeout.
    shutdown() acts on the socket itself and the read returns at once. Called
    through socket.socket so an SSL socket's TLS state is not touched from this
    thread. The read ends at once: an EOF over HTTP, an OSError over TLS; the
    fetcher takes either as the reconnect it asked for."""
    if response is None:
        return
    sock = getattr(getattr(getattr(response, "fp", None), "raw", None), "_sock", None)
    if sock is not None:
        try:
            socket.socket.shutdown(sock, socket.SHUT_RDWR)
            return
        except OSError:
            pass
    try:
        response.close()
    except Exception:
        pass


def edge_of(url):
    """host[:port] of the URL the edge answered from, without any
    user:password@ that the provider URL may carry."""
    return urllib.parse.urlsplit(url).netloc.rpartition("@")[2]


BACKOFF_RESET_BYTES = 1024 * 1024                                      # a connection resets the reconnect backoff after this
BACKOFF_RESET_S = 10.0                                                 # many bytes or this long, not on its first chunk


def is_mp4(head):
    return head[:1] != b"\x47" and head[4:8] == b"ftyp"


NON_TS_SIGNATURES = (
    (b"#EXTM3U", "an HLS playlist"),
    (b"<!doctype", "an HTML page"),
    (b"<html", "an HTML page"),
    (b"<?xml", "an XML document"),
)


def non_ts_kind(head):
    """What a connection's first chunk is when it can never be a live TS, or
    None. Matched on content, not Content-Type (CDNs label live TS as
    video/mp4) and not on 'first byte != 0x47' (a TS may start mid-packet;
    ts_sync resyncs). MP4 is opt-in via RESV_REJECT_MP4; the rest are always
    rejected: ffmpeg's mpegts demuxer cannot play them, and the small body used
    to look like data, which reset the backoff and kept RESV_GIVEUP_TRIES from
    firing."""
    if REJECT_MP4 and is_mp4(head):
        return "an MP4 file"
    if head[:1] == b"\x47":
        return None
    start = head[:16].lstrip(b"\xef\xbb\xbf \t\r\n").lower()
    for sig, kind in NON_TS_SIGNATURES:
        if start.startswith(sig.lower()):
            return kind
    return None


class Upstream:
    """The fetcher thread, which drains the CDN socket eagerly into the
    reservoir, and everything that asks it to reconnect: the corrupt-loop
    watcher on ffmpeg's stderr, the #5 detector and the stall watchdog (#4)."""

    def __init__(self, url, ua, reservoir, parser, stop):
        self.url = url
        self.ua = ua
        self.reservoir = reservoir
        self.parser = parser
        self.stop = stop
        self.replay = ReplaySkip(parser, reservoir)
        self.lock = threading.Lock()                                  # guards the request fields below
        self.force = threading.Event()                                # a reconnect has been requested
        self.flush_pending = False                                    # sticky flush request: set by a flush caller, cleared by the fetcher after it flushes
        # Debounce anchors are -inf, not 0.0: monotonic time can be under 90s
        # shortly after host boot, and 0.0 would rate-limit the first forced
        # reconnect then.
        self.last_forced_flush = float("-inf")                        # corrupt-loop / #5 debounce (flush=True)
        self.last_forced_stall = float("-inf")                        # stall watchdog #4 debounce (flush=False)
        self.response = None                                          # live urllib response (for a forced abort)
        self.corrupt_seen = deque()                                   # (monotonic ts, dts) from ffmpeg stderr
        self.arrived_total = 0                                        # bytes off the wire, held replay and dropped partials included
        self.last_arrival = None                                      # monotonic time of the last of them
        self.max_gap = 0.0                                            # longest wait between reads since take_max_gap()
        self.reconnects = 0
        self.backoff = 1

    def request_reconnect(self, reason, flush=True):
        """Forced reconnect shared by the corrupt-loop / #5 detectors (flush=True —
        buffer is poisoned) and the stall watchdog (#4, flush=False — buffer is good).
        Debounced PER CLASS (<=1 per 90s each) so a benign stall can never rate-limit
        away a corrupt flush; the flush request is sticky and is never downgraded by a
        concurrent no-flush. Returns True if it fired, False if rate-limited."""
        now = time.monotonic()
        with self.lock:
            if flush:
                if now - self.last_forced_flush <= 90:
                    return False
                self.last_forced_flush = now
                self.flush_pending = True                             # sticky; the fetcher clears it after flushing
            else:
                if now - self.last_forced_stall <= 90:
                    return False
                self.last_forced_stall = now                          # leave flush_pending alone (never downgrade a flush)
            self.force.set()
            # Taken under the lock with the request: once force is set, the next
            # connection the fetcher publishes is the answer to this request, and
            # aborting it would cut the fresh connection instead of the stale one.
            live = self.response
        log(reason)
        abort_read(live)
        return True

    def take_request(self):
        """Fetcher side: consume a pending reconnect request. Returns None when
        there is none, True when the reservoir must be flushed, else False."""
        with self.lock:
            if not self.force.is_set():
                return None
            flush, self.flush_pending = self.flush_pending, False
            self.force.clear()
        return flush

    @property
    def flush_requested(self):
        with self.lock:
            return self.flush_pending

    def register_corrupt(self, dts, stream=0):
        """CDN edges sometimes wedge a single long-lived connection into serving
        the same corrupt packet in a loop, while fresh connections are clean
        (verified live 2026-06-12). Same dts on the same stream reported 3x =>
        reconnect + flush. The stream counts since 6.12.0: video and audio
        timestamps meet every 0.32s at 25fps and 48kHz, so ordinary loss on both
        reported one dts twice, and a third mapped stream could make it three."""
        now = time.monotonic()
        seen = self.corrupt_seen
        seen.append((now, (stream, dts)))
        while seen and now - seen[0][0] > 120:
            seen.popleft()
        same = sum(1 for _, d in seen if d == (stream, dts))
        if same >= 3:
            self.request_reconnect(
                f"corrupt-loop detected in stream (dts={dts} x{same}) - forcing upstream reconnect + buffer flush")

    def stall_watchdog(self):
        """No ingest progress for STALL_S while running => silently wedged upstream
        (socket open, no data, not EOF). urlopen's own timeout is 30s, by which point
        the cushion has drained; this trips sooner and reconnects WITHOUT flushing, to
        grab a fresh front-load while the good buffer keeps draining. STALL_S sits
        above the CDN's normal burst-gap so a normal gap never trips it. A full
        reservoir is not a stall: put() stops reading on purpose then, so the clock
        restarts while it is full."""
        last_in = -1
        last_adv = time.monotonic()
        while not self.stop.wait(2):
            cur = self.arrived_total
            if cur != last_in or self.reservoir.full:
                last_in = cur
                last_adv = time.monotonic()
            elif (time.monotonic() - last_adv > STALL_S and not self.force.is_set()
                    and self.request_reconnect(
                        f"upstream stalled (no data {time.monotonic() - last_adv:.0f}s) - reconnecting, buffer kept",
                        flush=False)):
                last_adv = time.monotonic()

    def take_max_gap(self):
        """The longest wait between arrivals since the last call, the one still
        going included. Reconnects fall inside a gap, a full reservoir does not:
        put() stops the reading on purpose then."""
        gap, self.max_gap = self.max_gap, 0.0
        last = self.last_arrival
        return gap if last is None or self.reservoir.full else max(gap, time.monotonic() - last)

    def ingest(self, d):
        for start in range(0, len(d), CHUNK):
            piece = bytes(d[start:start + CHUNK])
            self.reservoir.put(piece)
            self.parser.feed(piece)                                   # observe outside the reservoir lock

    def run(self):
        first = True
        tries_without_data = 0
        while not self.stop.is_set():
            flushed = False
            try:
                if self.take_request():
                    self.reservoir.flush()
                    # The replay held from the connection being dropped goes
                    # with it. Reset only at the next connect, it came back into
                    # the emptied reservoir when that connect failed.
                    self.replay.arm(allowed=False)
                    flushed = True
                    log("flushed reservoir after corrupt-loop reconnect")
                req = urllib.request.Request(self.url, headers={"User-Agent": self.ua})
                r = urllib.request.urlopen(req, timeout=30)
                with self.lock:
                    self.response = r
                self.replay.arm(allowed=not flushed)
                self.parser.on_reconnect()
                log(f"upstream connected edge={edge_of(r.geturl())}")
                if not first:
                    self.reconnects += 1
                first = False
                self.drain(r)
            except Exception as e:
                log(f"upstream error {type(e).__name__}: {e}; retry in {self.retry_wait()}s")
            if self.stop.is_set():
                break
            held = b"" if self.flush_requested else self.replay.release_held()
            if held:
                self.ingest(held)
            if self.arrived_total == 0:
                tries_without_data += 1
                if GIVEUP_TRIES and tries_without_data >= GIVEUP_TRIES:
                    log(f"giving up: no data after {tries_without_data} upstream attempts "
                        f"(RESV_GIVEUP_TRIES={GIVEUP_TRIES}); exiting so Dispatcharr can try the next stream")
                    break
            if self.force.is_set():
                continue                                             # intentional reconnect: flush + reconnect now, no backoff
            time.sleep(self.retry_wait())
            self.backoff = min(self.backoff * 2, 8)
        self.reservoir.close()

    def retry_wait(self):
        """Seconds to the next attempt. With the reservoir empty and the exit on a
        dry reservoir still ahead, once a second: at 1s, 2s, 4s the provider could
        be back for 2s when the process gives up on it, with nothing but the
        backoff in the way."""
        last = self.last_arrival
        if (last is not None and not self.reservoir.bytes
                and time.monotonic() - last < DRY_EXIT_S):
            return 1
        return self.backoff

    def drain(self, r):
        """Read one connection until EOF, an error, stop or a reconnect request.
        Only whole TS packets go on to the reservoir (see PacketAligner)."""
        aligner = PacketAligner()
        checked = False
        conn_bytes = 0
        conn_t0 = time.monotonic()
        try:
            while not self.stop.is_set() and not self.force.is_set():
                try:
                    d = r.read(CHUNK)
                except Exception:
                    if self.force.is_set():
                        break                                        # our own abort unblocked the read; not an error
                    raise                                            # genuine read error -> backoff path in run()
                if not d:
                    if not self.force.is_set():                      # an aborted read ends as an EOF too
                        log("upstream EOF")
                    break
                if not checked:
                    checked = True
                    kind = non_ts_kind(d)
                    if kind:
                        hint = (" (reservoarr needs a raw MPEG-TS URL, see README)"
                                if kind == "an HLS playlist" else "")
                        log(f"upstream sent {kind}, not a live TS; counted as an attempt without data{hint}")
                        return
                conn_bytes += len(d)
                if len(d) >= CHUNK or conn_bytes >= BACKOFF_RESET_BYTES or time.monotonic() - conn_t0 >= BACKOFF_RESET_S:
                    self.backoff = 1                                  # reset only once a connection has carried real
                    #                                                   data: an empty or tiny answer must keep
                    #                                                   backing off, not hammer the provider at 1/s
                now = time.monotonic()
                if self.last_arrival is not None:
                    self.max_gap = max(self.max_gap, now - self.last_arrival)
                self.last_arrival = now
                self.arrived_total += len(d)
                self.pass_on(aligner.feed(d))
                self.last_arrival = time.monotonic()                  # a put() blocked on a full reservoir is not a gap
        finally:
            with self.lock:
                self.response = None
            rest, tail = aligner.finish()
            if not self.stop.is_set():
                self.pass_on(rest)
                if aligner.lead or tail:
                    log(f"upstream connection ended: dropped {aligner.lead}B before its first TS packet "
                        f"and {tail}B of an unfinished last packet", stderr=False)
            try:
                r.close()
            except Exception:
                pass

    def pass_on(self, d):
        if d:
            d = self.replay.feed(d)
        if d:
            self.ingest(d)


def pass_stream_info(header, line):
    """RESV_STREAM_INFO: one info line of ffmpeg's. Collects the input's
    description in `header` and writes it to stderr, without our prefix, at the
    `Output #` line that ends it (ffmpeg prints one per process). Without a
    video size nothing is written, so what Dispatcharr saved from an earlier
    tune stays. Every other info line is dropped. One write: our other threads
    log to stderr too."""
    if line.startswith("Output #"):
        if any(": Video: " in track for track in header):
            for out in (*header, line):
                log(f"ffmpeg: {out}", stderr=False)
            write_stderr("\n".join((*header, line)) + "\n")
        else:
            log("stream info not passed on: ffmpeg found no video size at the start of this tune")
    elif line.startswith("Input #") or PROBED_TRACK_RE.match(line):
        header.append(line)


def stderr_watcher(ff, on_corrupt):
    """Relay ffmpeg stderr (Dispatcharr's logger reads ours) and hand the dts
    and stream of every `Packet corrupt` line to on_corrupt (the corrupt-loop
    detector)."""
    pat = re.compile(rb"Packet corrupt \(stream = (\d+), dts = (\d+)\)")
    header = []                                                       # pass_stream_info()'s

    def relay(raw):
        line = raw.decode("utf-8", "replace").rstrip()
        # Untagged lines (the second line of a warning, `Last message repeated`,
        # a crash message from outside ffmpeg's logger) go on as they are.
        tag = LEVEL_TAG_RE.match(line) if STREAM_INFO else None
        if tag:
            line = tag[1] + line[tag.end():]
            # ffmpeg prints a last progress line even with -nostats
            if tag[2] == "info" and not (FFMPEG_STATS and line.startswith("frame=")):
                pass_stream_info(header, line.strip())
                line = ""                                             # not for the log; the corrupt check below still runs
        if line:
            # The progress line is for Dispatcharr's watchdog, not for the
            # journal: at two lines a second it would rotate delaybuf.log
            # away from under the cushion telemetry it exists to keep.
            log(f"ffmpeg: {line}", file=not line.startswith("frame="))
        m = pat.search(raw)
        if m:
            on_corrupt(int(m.group(2)), int(m.group(1)))

    pending = b""
    while True:
        # os.read on the fd returns whatever is already in the pipe, raw or
        # buffered. Not read1(): ff is spawned bufsize=0, so stderr is a FileIO,
        # which has no read1. Dispatcharr's stats watchdog needs this real-time.
        chunk = os.read(ff.stderr.fileno(), 4096)
        if not chunk:
            break
        pending += chunk
        # ffmpeg terminates its progress line with \r, so readline() used to hold
        # every one of them until an unrelated \n arrived. Splitting on both is a
        # no-op while RESV_FFMPEG_STATS is off: nothing else ends in \r.
        while True:
            breaks = [i for i in (pending.find(b"\n"), pending.find(b"\r")) if i != -1]
            if not breaks:
                break
            idx = min(breaks)
            raw, pending = pending[:idx], pending[idx + 1:]
            relay(raw)
    # readline() handed back the last line even without a terminator; a crash
    # message on the way out arrives exactly that way.
    if pending:
        relay(pending)


def align_to_188(tail, chunk):
    """TS-packet-aligned write helper. r.read() and the deque produce arbitrary-
    length byte runs, but ffmpeg's mpegts demuxer assumes each write to its stdin
    starts at a 188-byte packet boundary. Mid-packet writes cause spurious
    `timestamp discontinuity` detections plus AAC `channel element X.Y is not
    allocated` errors as half-frames hit the decoder, which present to the viewer
    as audio/video desync drifting worse over a session.

    Discovered 2026-06-16 evening: a live session produced 100+ disc lines per
    minute that disappeared when ffmpeg consumed the same captured upstream as a
    regular file (offline reads naturally land 188-aligned). Fix: only ever pass
    188-multiples downstream; carry the unaligned tail to the next call.

    Counting bytes keeps writes aligned only if every byte before them was on a
    packet boundary; PacketAligner makes that hold at each connection seam
    (6.4.0). This stays as the write-side guard.

    Returns (aligned_bytes, new_tail). Both bytes objects, possibly empty.
    """
    buf_ = tail + chunk if tail else chunk
    n = (len(buf_) // 188) * 188
    return buf_[:n], buf_[n:]


def release_factor(cushion_s, since_release_s):
    """Release rate as a multiple of the content rate: hold the cushion near
    TARGET_S. Floor FLOOR, 1.0 by default: the player is never fed below
    realtime, and the cushion comes from front-load and burst surplus. A
    FLOOR under 1.0 still holds 1.0 for the first GRACE_S - the player owns
    only the small headstart then, and a sub-realtime feed could drain it
    before the bank settles. Ceiling 1.15: bleeding a big cushion faster IS
    the v5 bug. The Pacer's dry-spell payback goes past it, but only by the
    seconds the player lost and only from the cushion above 3s."""
    floor = 1.0 if since_release_s < GRACE_S else FLOOR
    level_err = (cushion_s - TARGET_S) / TARGET_S
    return min(max(1.0 + 0.3 * level_err, floor), 1.15)


class Level(NamedTuple):
    crate: float | None                                               # PCR content rate, None before lock
    rate: float                                                       # pacing reference: crate, else arrival rate
    cush_pcr: float | None                                            # cushion off the PCR clock, None if unmeasurable
    cush: float                                                       # cushion in seconds (PCR, else a byte estimate)
    released_s: float | None = None                                   # content position of the release, None if unmeasurable
    pace_s: float | None = None                                       # the same on the pacing clock, None with no mark past it


class Pacer:
    """Paces the release on the content time it carries (never ffmpeg -re:
    invariant #1). Each slice is charged how far it moves the release on the
    parser's pacing clock, read between the PCR marks on either side of it, so
    a keyframe's bytes go out in the time the keyframe plays for, however many
    they are. A garbage PCR the parser let through costs a quarter of a second
    or so (PCR_STEP_OVER_S). With no mark past the release yet, a slice is
    charged its byte-rate time, and the next position corrects that. Bytes
    alone will not do: the content rate is a 90s average, and a VBR channel ran
    under realtime whenever it was denser than that, down to ~40% of realtime
    when a drop in bitrate ended.

    Time the release falls behind its pace, while the reservoir is dry or a
    write blocks, is owed to the player: see OWED_LINE_S, PAYBACK_*, SPARE_*
    and HELD_EXPIRE_S."""

    def __init__(self, parser, reservoir, start_s=0.0):
        self.parser = parser
        self.reservoir = reservoir
        self.start_s = start_s                                        # content position the release starts at
        self.release_start = time.monotonic()                         # set once; intentionally NOT reset on
        #                                                               reconnect (no per-seam headstart re-dump)
        self.headstart_bytes = 0                                      # byte backstop before PCR lock
        self.debt = 0.0                                               # seconds of sleep owed; under 0, behind the pace
        self.last = None                                              # the previous slice; None before the first
        self.owed = 0.0                                               # seconds behind, once past OWED_LINE_S: paid back slower
        self.owed_at = 0.0                                            # when the last of it fell behind
        self.paid = 0.0                                               # of it paid back since then
        self.paid_total = 0.0                                         # all ever paid back
        self.held = False                                             # re-fell: paid back only out of spare()
        self.lows = deque()                                           # [second, lowest cushion + paid_total in it]
        self.waited_seen = 0.0                                        # reservoir.waited at the last slice
        self.starved = 0.0                                            # of this fall behind, seconds waiting for data
        self.mark = None                                              # pacing-clock position charged up to, None = unanchored
        self.released_total = 0                                       # bytes out of the reservoir at the last measure()
        self.released_s = None                                        # content position at the last measure()
        self.sent_s = 0.0                                             # content released, off the PCR clock
        self.drift_from = None                                        # (monotonic ts, sent_s) at the end of the head start

    def measure(self, released_total):
        crate = self.parser.content_rate()
        rate = crate if crate is not None else self.reservoir.in_rate()
        released_s, pace_s = self.parser.positions(released_total)
        cush_pcr = None if released_s is None else self.parser.cum_pcr - released_s
        cush = cush_pcr if cush_pcr is not None else self.reservoir.bytes / rate
        # More left than one slice since the last call: a flush. The content
        # it skipped was never released, so it is not charged.
        if released_total - self.released_total > PACE_SLICE:
            self.mark = None
        elif self.released_s is not None:
            self.sent_s += released_s - self.released_s
        self.released_total = released_total
        self.released_s = released_s
        return Level(crate, rate, cush_pcr, cush, released_s, pace_s)

    def pace(self, n, level):
        """Sleep off what releasing n more bytes costs: the content time they
        carry, at the release factor."""
        now = time.monotonic()
        waited = self.reservoir.waited
        wait, self.waited_seen = waited - self.waited_seen, waited     # on an empty reservoir since the last slice
        # Head start: HEADSTART_S seconds of *content* go out unpaced so
        # Plex gets its startup buffer fast; everything else of the CDN's
        # per-connection front-load burst stays banked in the reservoir.
        released_s = level.released_s
        headstart = (now - self.release_start < 15
                     and (released_s - self.start_s < HEADSTART_S if released_s is not None
                          else self.headstart_bytes < 2560 * 1024))
        if headstart or released_s is None or self.drift_from is None:
            self.drift_from = (now, self.sent_s)
        if headstart:
            self.headstart_bytes += n
            self.last = now                                           # the head start is no pause to pay back
            return
        if self.last is None:
            self.last = now                                           # nothing before the first slice is owed
        self.track_spare(now, level.cush_pcr, wait > 0.0)
        expire = HELD_EXPIRE_S if self.held else PAYBACK_EXPIRE_S
        if self.owed and now - self.owed_at > expire:
            why = ("the cushion never had that much to spare" if self.held
                   else f"not enough cushion above {PAYBACK_MIN_CUSHION_S:g}s to pay it from")
            log(f"payback: dropped {self.owed:.1f}s still owed {expire:.0f}s after the release fell behind; {why}",
                stderr=False)
            self.owed = 0.0
            self.held = False
        factor = release_factor(level.cush, now - self.release_start)
        if self.owed:                                                 # no floor under 1.0 while the player is owed
            can_pay = level.cush > PAYBACK_MIN_CUSHION_S and (
                not self.held or self.spare(now) > max(SPARE_MARGIN_S, 2 * self.parser.chunk_s()))
            factor = max(factor, PAYBACK_FACTOR if can_pay else 1.0)
        charge = n / level.rate                                       # content seconds this slice carries
        if level.pace_s is not None:
            if self.mark is not None:
                charge = level.pace_s - self.mark                     # under 0 after byte-rate charges that were too high
            self.mark = level.pace_s
        elif self.mark is not None:
            self.mark += charge
        # Content released at the factor takes 1/factor of its time: the rest
        # is what the player gets back. A correction gives nothing back.
        paid = min(max(charge, 0.0) * (1.0 - 1.0 / factor), self.owed) if factor > 1.0 and self.owed else 0.0
        step = charge / factor - (now - self.last)                    # under 0: the release fell behind by that
        self.debt += step
        self.last = now
        if step < 0.0:
            # The part of it spent waiting for data. Waits that only keep up
            # with the content (a feed at realtime and no cushion) are none.
            self.starved += min(wait, -step)
        if self.debt < -OWED_LINE_S:
            # Too far behind to send at line speed: the reservoir was dry, or a
            # write blocked. This slice went out late: it paid nothing back.
            # Counted as paid, it made a spell that ended in a burst read as a
            # fall behind while paying back.
            self.fell_behind(now)
            return
        if paid:
            self.owed -= paid
            self.paid += paid
            self.paid_total += paid
            if self.owed <= 0.0:
                self.owed = 0.0
                self.held = False
        if self.debt >= 0.0:
            self.starved = 0.0                                        # on its pace: a fall behind starts here
        if self.debt > 0.005:
            # The debt stays: the next call takes the whole sleep off it, so an
            # oversleep is paid back. Zeroing it here lost every oversleep -
            # ~0.23ms per 12ms slice on Linux, 2% under the target rate on an
            # 8 Mbps channel, which a small player buffer runs dry on.
            time.sleep(self.debt)

    def fell_behind(self, now):
        """Book the release's fall behind its pace, more than OWED_LINE_S, as
        owed to the player; it used to be written off. Falling behind again
        while paying back with data waiting is a write that blocked: the debt
        is dropped. Starved, the payback took cushion the feed needed: the
        debt is held."""
        behind = -self.debt
        self.debt = 0.0
        starved = self.starved >= behind / 2
        self.starved = 0.0
        paying = self.owed > 0.0 and self.paid > 0.0
        if paying and not starved:
            log(f"payback: dropped {self.owed + behind:.1f}s; the release fell {behind:.1f}s behind again while "
                f"paying back, with data waiting (a write blocked)", stderr=False)
            self.owed = 0.0
            self.held = False
        else:
            self.owed = min(self.owed + behind, PAYBACK_MAX_S)
            self.owed_at = now
            if paying and not self.held:
                self.held = True
                log(f"payback: release {behind:.1f}s behind again while paying back, reservoir dry; "
                    f"{self.owed:.1f}s owed, held: paid back only out of cushion the last "
                    f"{SPARE_WINDOW_S:.0f}s did not need", stderr=False)
            else:
                how = (f"held: paid back only out of cushion the last {SPARE_WINDOW_S:.0f}s did not need"
                       if self.held else
                       f"paid back at {PAYBACK_FACTOR:g}x from the cushion above {PAYBACK_MIN_CUSHION_S:g}s")
                log(f"payback: release {behind:.1f}s behind its pace (reservoir dry or a write blocked); "
                    f"{self.owed:.1f}s owed, {how}", stderr=False)
        self.paid = 0.0

    def track_spare(self, now, cush_pcr, waited):
        """Keep the lowest cushion of each second for SPARE_WINDOW_S, plus what
        had been paid back by then: less what has been paid back since, it is
        how low the cushion would have gone had that been paid at the start.
        Only off the PCR clock: a byte estimate is no cushion to pay from, and
        without the PCR there is no telling how low it went, so the window
        starts over. A slice that `waited` on an empty reservoir had no cushion
        before it, however much arrived: a dry spell, or a flush that emptied
        the reservoir at once, counts as a low of 0 at its end."""
        if cush_pcr is None:
            self.lows.clear()
            return
        low = self.paid_total + (0.0 if waited else cush_pcr)
        if self.lows and now - self.lows[-1][0] < 1.0:
            self.lows[-1][1] = min(self.lows[-1][1], low)
        else:
            self.lows.append([now, low])
            while now - self.lows[0][0] > SPARE_WINDOW_S:
                self.lows.popleft()

    def spare(self, now):
        """Seconds of cushion the last SPARE_WINDOW_S did not need: the lowest
        it went, less what has been paid back since. Nothing until it has seen
        a whole window."""
        if not self.lows or now - self.lows[0][0] < SPARE_WINDOW_S - 1.0:
            return 0.0
        return min(low for _, low in self.lows) - self.paid_total

    def behind(self):
        """Seconds the release is behind its pace: still owed, plus what goes
        out as fast as data comes in. A dry spell still going is not counted
        until the release resumes."""
        return self.owed + max(-self.debt, 0.0)

    def drift(self):
        """Content released since the head start minus the time that took: how
        far the player's lead has moved. Off the PCR clock and the wall clock,
        not off what was charged: the pacer that ran 1% slow from 6.6.0 to
        6.10.0 was on time by its own books."""
        if self.drift_from is None:
            return 0.0
        since, sent_s = self.drift_from
        return self.sent_s - sent_s - (time.monotonic() - since)


class CorruptionDetector:
    """#5 ingest-side corruption detector: sustained CC/sync errors while bytes
    still flow => wedged/corrupt upstream (fires ~30s before the ffmpeg-stderr
    loop trigger). NOT pcrrej (recoverable). Fed once per stats window with the
    parser's cumulative counters."""

    def __init__(self):
        self.prev = (0, 0, 0)                                         # (cc_errors, sync_losses, in_total) last window
        self.bad_wins = 0

    def window(self, cc_errors, sync_losses, in_total):
        """Returns a detail string when the rule trips this window, else None."""
        dcc = cc_errors - self.prev[0]
        dsy = sync_losses - self.prev[1]
        ingest_adv = in_total - self.prev[2]
        self.prev = (cc_errors, sync_losses, in_total)
        if ingest_adv > 0 and (dcc >= CC_ERR_PER_WIN or dsy >= SYNC_ERR_PER_WIN):
            self.bad_wins += 1
        else:
            self.bad_wins = 0
        if self.bad_wins < TS_SUSTAIN_WINS:
            return None
        detail = f"+{dcc} ccerr/+{dsy} sync this window x{self.bad_wins} windows"
        self.bad_wins = 0
        return detail


class DecodeMonitor:
    """RESV_DECODE_MONITOR, log-only: a second ffmpeg decodes a copy of the
    released video and its error lines are counted in bursts. A provider can
    send a TS that is clean at the packet layer (no CC or sync errors, full
    rate) while the picture inside is damaged; only a decoder sees that.
    The copy never holds up the stream: feed() drops a chunk when the queue is
    full or the analyzer DECODE_BEHIND_MAX_S behind, which keeps its lines near
    the stats they are read against at any bitrate, and the analyzer's errors right after it reaches the hole are not
    counted. An analyzer that exits on its own is logged and the copy stops
    for the rest of the tune."""

    def __init__(self, now=None, context=None):
        now = time.monotonic() if now is None else now
        self.quiet_until = now + DECODE_GRACE_S
        self.context = context                                        # () -> "reconnects=N ccerr=N ...", for the would-fire line
        self.last_error = None
        self.burst_start = None
        self.bursts = deque()
        self.errors = 0
        self.fired = 0
        self.dropped = 0
        self.gap = False                                              # a chunk was dropped since the last one queued
        self.win_errors = 0                                           # raw error lines since the last stats line
        self.win_dropped = 0                                          # chunks dropped since then; feed() and report() share a thread
        self.win_lock = threading.Lock()
        self.q = queue.Queue(maxsize=DECODE_QUEUE_CHUNKS)
        self.proc = None
        self.reader = None
        self.dead = threading.Event()                                 # analyzer gone or closing: stop copying
        self.closing = False
        self.last_lines = deque(maxlen=3)                             # for the exit line: ffmpeg says why before it goes

    def observe(self, line, now):
        """One analyzer stderr line. Returns a detail string when DECODE_BURSTS
        bursts landed within DECODE_WINDOW_S, else None."""
        if not DECODE_ERROR_RE.search(line):
            return None
        with self.win_lock:
            self.win_errors += 1
        if now < self.quiet_until:
            return None
        self.errors += 1
        # A picture that stays broken prints errors without a pause, so a burst
        # also ends after DECODE_BURST_MAX_S: minutes of damage are several
        # bursts, not one that never closes.
        new_burst = (self.last_error is None or now - self.last_error > DECODE_BURST_GAP_S
                     or now - self.burst_start >= DECODE_BURST_MAX_S)
        self.last_error = now
        if not new_burst:
            return None
        self.burst_start = now
        self.bursts.append(now)
        while self.bursts and now - self.bursts[0] > DECODE_WINDOW_S:
            self.bursts.popleft()
        if len(self.bursts) < DECODE_BURSTS:
            return None
        detail = f"{len(self.bursts)} bursts in {now - self.bursts[0]:.0f}s; last: {line.strip()[:120]}"
        self.bursts.clear()
        self.fired += 1
        return detail

    def take_window(self):
        """(error lines, chunks dropped) since the last call."""
        with self.win_lock:
            errors, self.win_errors = self.win_errors, 0
        dropped, self.win_dropped = self.win_dropped, 0
        return errors, dropped

    def start(self):
        try:
            self.proc = subprocess.Popen(DECODE_CMD, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL,
                                         stderr=subprocess.PIPE, bufsize=0)
        except OSError as e:
            log(f"decode monitor: analyzer did not start ({e}); off for this tune")
            return False
        try:
            # After the spawn rather than in a preexec_fn: the analyzer has no
            # input yet, so its decoder threads, which inherit the niceness of
            # the thread that starts them, do not exist either.
            nice = min(19, os.getpriority(os.PRIO_PROCESS, 0) + DECODE_NICE)
            os.setpriority(os.PRIO_PROCESS, self.proc.pid, nice)
        except OSError:
            pass
        threading.Thread(target=self._writer, daemon=True).start()
        self.reader = threading.Thread(target=self._reader, daemon=True)
        self.reader.start()
        log("decode monitor on (log-only)", stderr=False)
        return True

    def feed(self, data):
        if self.dead.is_set():
            return
        now = time.monotonic()
        try:
            behind = now - self.q.queue[0][2]                         # only _writer removes: at worst it just took this one
        except IndexError:
            behind = 0.0
        try:
            if behind > DECODE_BEHIND_MAX_S:
                raise queue.Full
            self.q.put_nowait((data, self.gap, now))
            self.gap = False
        except queue.Full:
            self.dropped += 1
            self.win_dropped += 1
            self.gap = True

    def _writer(self):
        try:
            while not self.dead.is_set():
                item = self.q.get()
                if item is None:
                    break
                data, after_gap, _ = item
                if after_gap:
                    # The analyzer reaches the hole only now, up to a full queue
                    # after the drop: its errors from here are the drop's.
                    self.quiet_until = max(self.quiet_until, time.monotonic() + DECODE_DROP_QUIET_S)
                write_all(self.proc.stdin, data)
        except (OSError, ValueError):
            self.dead.set()
        try:
            self.proc.stdin.close()
        except OSError:
            pass

    def _reader(self):
        fd = self.proc.stderr.fileno()
        pending = b""
        while True:
            try:
                chunk = os.read(fd, 4096)
            except OSError:
                break
            if not chunk:
                break
            *lines, pending = (pending + chunk).split(b"\n")
            pending = pending[-4096:]
            for raw in lines:
                self._line(raw.decode("utf-8", "replace"))
        self._line(pending.decode("utf-8", "replace"))
        self.dead.set()
        if self.closing:
            return
        try:
            rc = self.proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            rc = None
        if not self.closing:
            last = f"; last: {' | '.join(line[:120] for line in self.last_lines)}" if self.last_lines else ""
            log(f"decode monitor: analyzer exited on its own (rc={rc}{last}); off for this tune", stderr=False)

    def _line(self, line):
        line = line.strip()
        if not line:
            return
        self.last_lines.append(line)
        if self.closing:
            return                                                    # the decoder flushing a frame cut short by close()
        detail = self.observe(line, time.monotonic())
        if detail:
            ctx = f"; {self.context()}" if self.context else ""
            log(f"would-fire: decoded picture corruption ({detail}{ctx}); "
                f"RESV_DECODE_MONITOR is log-only", stderr=False)

    def close(self):
        if self.proc is None:
            return
        self.closing = True
        self.dead.set()
        try:
            self.q.put_nowait(None)
        except queue.Full:
            pass
        try:
            self.proc.terminate()
            self.proc.wait(timeout=5)
        except Exception:
            try:
                self.proc.kill()
            except Exception:
                pass
        if self.reader:
            self.reader.join(timeout=1)
        log(f"decode monitor: errors={self.errors} would-fire={self.fired} dropped={self.dropped}",
            stderr=False)


def announce_audio_codec():
    if AUDIO_CODEC_REQUESTED and AUDIO_CODEC != AUDIO_CODEC_REQUESTED:
        log(f"RESV_AUDIO_CODEC={AUDIO_CODEC_REQUESTED!r} is not one of {', '.join(AUDIO_ARGS)}; "
            f"encoding audio as {AUDIO_CODEC}")


class Stream:
    """One tune: Upstream fills the Reservoir, pump() releases it to ffmpeg
    through the Pacer, and the watchers on both ends run beside it."""

    def __init__(self, url, ua):
        self.stop = threading.Event()
        self.parser = TsParser()
        self.reservoir = Reservoir(self.stop)
        self.upstream = Upstream(url, ua, self.reservoir, self.parser, self.stop)
        self.detector = CorruptionDetector()
        self.decode = None                                            # DecodeMonitor when RESV_DECODE_MONITOR=1
        self.start_s = 0.0                                            # content position of the first release

    def shutdown(self):
        self.stop.set()
        self.reservoir.wake()

    def dry_exit_due(self):
        """Seconds without a byte if it is time to give the channel back to
        Dispatcharr, else None. Called with the reservoir empty and data already
        delivered. Dispatcharr only sees an outage through its health monitor,
        20-25s of dead air and then the same URL first; on exit it acts at once.
        A process that has delivered nothing never gets here: it stays to wait
        for its first byte, which is what lets a channel with no backups recover.
        Junk that no PCR ever came out of does not count as delivered either."""
        if DRY_EXIT_S <= 0 or self.parser.cum_pcr <= 0 or self.upstream.last_arrival is None:
            return None
        silent = time.monotonic() - self.upstream.last_arrival
        return silent if silent >= max(DRY_EXIT_S, 2 * self.parser.chunk_s()) else None

    def watch_ffmpeg(self, ff):
        """Relay ffmpeg's stderr until it closes, i.e. until ffmpeg is gone. If
        nothing asked it to go (OOM kill, crash), end the stream: with the
        reservoir empty nothing writes to its stdin, so the dead pipe went
        unnoticed and the channel sat on dead air instead of ending, which is
        what lets Dispatcharr retry or fail over."""
        stderr_watcher(ff, self.upstream.register_corrupt)
        if self.stop.is_set():
            return
        try:
            rc = ff.wait(timeout=5)
        except subprocess.TimeoutExpired:
            return
        if self.stop.is_set():
            return
        log(f"ffmpeg exited on its own (rc={rc}); shutting down")
        self.shutdown()

    def start_at_keyframe(self, t0):
        """RESV_START_AT_KEYFRAME: wait for the first video random-access packet
        (KEYFRAME_WAIT_S from the tune at most), drop the reservoir up to it, and
        return the PAT and PMT packets to write ahead of it, so ffmpeg opens on
        the tables and an SPS. b"" if none came: release from the start."""
        p, res = self.parser, self.reservoir
        while (p.first_rap is None and not res.eof and not self.stop.is_set()
               and time.monotonic() - t0 < KEYFRAME_WAIT_S):
            time.sleep(0.05)
        if self.stop.is_set():
            return b""
        if p.first_rap is None:
            log(f"no video keyframe {time.monotonic() - t0:.1f}s into the tune; releasing from the start")
            return b""
        res.skip_to(p.first_rap)
        # The head start counts from here, not from the first byte fetched:
        # what was dropped never reached ffmpeg.
        self.start_s = p.released_pcr(p.first_rap) or 0.0
        log(f"starting at the first video keyframe: dropped {p.first_rap / 1e6:.2f}MB ahead of it, "
            f"{time.monotonic() - t0:.1f}s into the tune")
        return b"".join(p.tables[pid] for pid in (0, p.pmt_pid) if pid in p.tables)

    def run(self):
        threading.Thread(target=self.upstream.run, daemon=True).start()

        t0 = time.monotonic()
        self.reservoir.wait_prefill(PREFILL_BYTES, PREFILL_MAX_S)
        if self.reservoir.eof and not self.reservoir.bytes:
            log(f"no data before the fetcher gave up ({time.monotonic() - t0:.1f}s); exiting without ffmpeg")
            return
        log(f"prefill done: {self.reservoir.bytes / 1e6:.1f}MB in {time.monotonic() - t0:.1f}s, "
            f"releasing stream to ffmpeg")
        head = self.start_at_keyframe(t0) if START_AT_KEYFRAME else b""

        timeline = Timeline(timeline_path(), time.time()) if TS_CHANNEL else None
        offset = output_ts_offset(timeline, time.time())
        ff = subprocess.Popen(ffmpeg_cmd(offset), stdin=subprocess.PIPE,
                              stdout=subprocess.PIPE if timeline else None, stderr=subprocess.PIPE, bufsize=0)
        threading.Thread(target=self.watch_ffmpeg, args=(ff,), daemon=True).start()
        relay = None
        if timeline:
            log(f"ts timeline: channel {TS_CHANNEL} starts at {timeline.origin:.3f}s "
                f"(output offset {timeline.offset:.3f}s)")
            relay = threading.Thread(target=stdout_relay, args=(ff, timeline), daemon=True)
            relay.start()
        elif offset is not None:
            log(f"output timestamps start on the wall clock (offset {offset:.3f}s)")
        if STALL_S > 0:
            threading.Thread(target=self.upstream.stall_watchdog, daemon=True).start()
        if DECODE_MONITOR:
            # Reconnect seams and flushes break the decode too: the would-fire
            # line carries the counts that tell them from provider damage.
            monitor = DecodeMonitor(context=lambda: f"reconnects={self.upstream.reconnects} "
                                    f"ccerr={self.parser.cc_errors} sync={self.parser.sync_losses}")
            if monitor.start():
                self.decode = monitor

        def on_term(signum, frame):
            self.shutdown()
            try:
                ff.stdin.close()
            except Exception:
                pass
            try:
                ff.terminate()
            except Exception:
                pass
        signal.signal(signal.SIGTERM, on_term)
        signal.signal(signal.SIGINT, on_term)

        try:
            self.pump(ff, timeline, head)
        except (BrokenPipeError, OSError) as e:
            log(f"stream consumer gone ({type(e).__name__}); shutting down")
        except ValueError:
            # on_term (signal handler, runs in this thread) closes ff.stdin - the
            # close is deliberate: it unblocks a write wedged on a full pipe. But
            # if the signal lands between take() and the write, the write
            # hits a *closed* file object and raises ValueError, not OSError.
            # Expected only during shutdown; anything else is a real bug.
            if not self.stop.is_set():
                raise
            log("shutdown during write (ff.stdin closed by signal handler)")
        finally:
            self.shutdown()
            try:
                ff.stdin.close()
            except Exception:
                pass
            try:
                ff.terminate()
                ff.wait(timeout=5)
            except Exception:
                try:
                    ff.kill()
                except Exception:
                    pass
            if relay:
                relay.join(timeout=RELAY_DRAIN_S)
            if self.decode:
                self.decode.close()
            if timeline:
                timeline.save(time.time())
                if timeline.rejected:
                    log(f"ts timeline: ignored {timeline.rejected} output PTS more than "
                        f"{TS_MAX_LEAD_S:.0f}s ahead of the wall clock")
            log(f"stream wrapper exit (ffmpeg rc={ff.returncode})")

    def pump(self, ff, timeline, head=b""):
        """Release the reservoir to ffmpeg's stdin at the content rate, and log
        the telemetry line every STATS_EVERY_S - also while the reservoir is
        dry, when the cushion it reports is the one thing worth knowing. Returns
        once the fetcher has ended, or once the upstream has been down too long
        with nothing left to release (dry_exit_due)."""
        pacer = Pacer(self.parser, self.reservoir, self.start_s)
        if head:
            write_all(ff.stdin, head)                                 # PAT and PMT ahead of the keyframe
            if self.decode:
                self.decode.feed(head)
        delivered = False
        told_staying = False
        out_since_stats = 0
        last_stats = time.monotonic()
        tail = b""                                                    # see align_to_188(): ffmpeg expects 188-aligned writes
        while not self.stop.is_set():
            d, released_total = self.reservoir.take(timeout=0.5)
            if d is None:
                break
            level = pacer.measure(released_total)
            if d:
                pacer.pace(len(d), level)
                aligned, tail = align_to_188(tail, d)
                if aligned:
                    write_all(ff.stdin, aligned)
                    if self.decode:
                        self.decode.feed(aligned)
                    out_since_stats += len(aligned)
                    delivered = True
                told_staying = False
            elif delivered:
                silent = self.dry_exit_due()
                if silent is not None:
                    refused = claim_dry_exit(self.upstream.url, time.time())
                    if refused is None:
                        log(f"upstream down and reservoir dry (no data {silent:.0f}s); "
                            f"exiting so Dispatcharr can reconnect or fail over")
                        break
                    if not told_staying:
                        told_staying = True
                        since = "marker not writable" if refused == float("inf") else f"last exit {refused:.0f}s ago"
                        log(f"upstream down and reservoir dry (no data {silent:.0f}s); "
                            f"staying, at most one exit per stream URL every {DRY_EXIT_EVERY_S / 60:.0f} min ({since})")
            now = time.monotonic()
            if timeline and now - timeline.saved_at >= TS_SAVE_EVERY_S:
                timeline.save(time.time())
            if now - last_stats >= STATS_EVERY_S:
                self.report(level, out_since_stats / (now - last_stats), pacer.behind(), pacer.drift())
                out_since_stats = 0
                last_stats = now

    def report(self, level, orate, behind, drift):
        p, res = self.parser, self.reservoir
        src = "pcr" if level.cush_pcr is not None else "byte"
        vholes, aholes = p.take_holes_pct()
        log(f"cushion={level.cush:.0f}s({src}) buf={res.bytes / 1e6:.1f}MB "
            f"out={orate * 8 / 1e6:.2f}Mbps in={res.in_rate() * 8 / 1e6:.2f}Mbps "
            f"crate={(level.crate or 0) * 8 / 1e6:.2f}Mbps in_total={res.in_total / 1e6:.0f}MB "
            f"reconnects={self.upstream.reconnects} ccerr={p.cc_errors} "
            f"pcrrej={p.pcr_rejects} disc={p.pcr_disc} sync={p.sync_losses} "
            f"pcr_back={p.pcr_back} vholes={vholes}% aholes={aholes}% "
            f"dry={res.take_dry(max(DRY_SPELL_MIN_S, 2 * p.chunk_s())):.1f}s "
            f"maxgap={self.upstream.take_max_gap():.1f}s owed={behind:.1f}s "
            f"drift={round(drift, 1) + 0.0:+.1f}s",                   # + 0.0: no "-0.0"
            stderr=False)
        if self.decode:
            # Drops too, and here: the closing line is lost to Dispatcharr's
            # SIGKILL, and a hole makes the analyzer print errors of its own.
            errors, dropped = self.decode.take_window()
            if errors or dropped:
                log(f"decode monitor: {errors} decoder error lines, {dropped} chunks dropped this window",
                    stderr=False)
        detail = self.detector.window(p.cc_errors, p.sync_losses, res.in_total)
        if detail:
            if TS_RECONNECT:
                self.upstream.request_reconnect(
                    f"TS corruption detected ({detail}) - forcing upstream reconnect + buffer flush")
            else:
                log(f"would-fire: TS corruption detected ({detail}); "
                    f"RESV_TS_RECONNECT=0 (log-only)", stderr=False)


def main():
    for warning in SETTING_WARNINGS:
        log(warning)
    if AUDIO_LANG and not AUDIO_LANG_OK:
        log(f"RESV_AUDIO_LANG={AUDIO_LANG!r} is not a 3-letter code (e.g. fra); ignored")
    if FLOOR_REQUESTED and not FLOOR_OK:
        log(f"RESV_FLOOR={FLOOR_REQUESTED!r} is not a decimal above 0 and at most 1 (e.g. 0.97); "
            f"releasing the stream at no less than realtime (1.0)")
    announce_audio_codec()
    Stream(URL, UA).run()


if __name__ == "__main__":
    main()
