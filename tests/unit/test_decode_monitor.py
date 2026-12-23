"""RESV_DECODE_MONITOR: count decoder error bursts on a copy of the released
video and log a would-fire line; never touch the stream itself."""
from __future__ import annotations

import importlib.util
import io
import os
import sys
import time
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent.parent
RESERVOIR_PATH = REPO_ROOT / "reservoarr.py"

FRAME = "[vist#0:0/h264 @ 0x1] [dec:h264 @ 0x2] corrupt decoded frame\n"
CONCEAL = "[h264 @ 0x1] concealing 1620 DC, 1620 AC, 1620 MV errors in P frame\n"   # info-level: never seen
MB = "[h264 @ 0x1] error while decoding MB 33 21, bytestream -7\n"


class FakeStdin:
    def __init__(self, max_write=None, broken=False):
        self.data, self.closed = b"", False
        self.max_write, self.broken = max_write, broken

    def write(self, b):
        if self.broken:
            raise BrokenPipeError
        n = len(b) if self.max_write is None else min(len(b), self.max_write)
        self.data += bytes(b[:n])
        return n

    def close(self):
        self.closed = True


class FakeProc:
    def __init__(self, **kw):
        self.stdin = FakeStdin(**kw)


class FakeFfmpeg:
    def __init__(self):
        self.stdin = io.BytesIO()


def analyzer(code):
    return [sys.executable, "-c", code]


def log_text(tmp_path):
    p = tmp_path / "delaybuf.log"
    return p.read_text() if p.exists() else ""


def wait_for(cond, timeout=5.0):
    deadline = time.monotonic() + timeout
    while not cond():
        assert time.monotonic() < deadline, "timed out"
        time.sleep(0.02)


def load(tmp_log_dir, **env):
    os.environ["RESV_LOG_DIR"] = str(tmp_log_dir)
    os.environ.update(env)
    sys.argv = ["reservoarr", "http://offline/unit-test"]
    spec = importlib.util.spec_from_file_location("resv_decode", str(RESERVOIR_PATH))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    for key in env:
        os.environ.pop(key, None)
    return mod


def test_off_by_default(tmp_path):
    assert load(tmp_path).DECODE_MONITOR is False
    assert load(tmp_path, RESV_DECODE_MONITOR="1").DECODE_MONITOR is True
    assert load(tmp_path).Stream("http://offline/x", "ua").decode is None


def test_three_bursts_in_window_fire_once(tmp_path):
    resv = load(tmp_path)
    m = resv.DecodeMonitor(now=0.0)
    t = resv.DECODE_GRACE_S + 1
    assert m.observe(FRAME, t) is None
    assert m.observe(MB, t + 0.5) is None                             # same burst
    assert m.observe(FRAME, t + 10) is None
    detail = m.observe(FRAME, t + 20)
    assert detail and detail.startswith("3 bursts in 20s")
    assert m.fired == 1 and m.errors == 4
    assert m.observe(FRAME, t + 30) is None                         # counting restarts after a fire


def test_lines_within_the_gap_are_one_burst(tmp_path):
    resv = load(tmp_path)
    m = resv.DecodeMonitor(now=0.0)
    t = resv.DECODE_GRACE_S + 1
    for i in range(6):
        assert m.observe(FRAME, t + i * 1.5) is None                # 7.5s, each line inside the 2s gap
    assert len(m.bursts) == 1 and m.fired == 0


def test_errors_that_never_stop_still_fire(tmp_path):
    """A picture that stays broken never leaves a 2s pause: it is cut into
    bursts of DECODE_BURST_MAX_S, so it fires after ~20s and every ~30s after."""
    resv = load(tmp_path)
    m = resv.DecodeMonitor(now=0.0)
    t = resv.DECODE_GRACE_S + 1
    fires = [i * 0.25 for i in range(240) if m.observe(MB, t + i * 0.25)]   # 60s of errors
    assert fires == [20.0, 50.0]
    assert m.errors == 240


def test_bursts_outside_the_window_do_not_add_up(tmp_path):
    resv = load(tmp_path)
    m = resv.DecodeMonitor(now=0.0)
    t = resv.DECODE_GRACE_S + 1
    for i in range(10):
        assert m.observe(FRAME, t + i * 31) is None                 # at most 2 per 60s
    assert m.fired == 0


def test_grace_and_other_lines_are_ignored(tmp_path):
    resv = load(tmp_path)
    m = resv.DecodeMonitor(now=0.0)
    for i in range(5):
        assert m.observe(FRAME, i * 3.0) is None                      # tune-in, mid-GOP
    t = resv.DECODE_GRACE_S + 1
    for i in range(5):
        assert m.observe("[mpegts @ 0x1] PES packet size mismatch\n", t + i * 3.0) is None
        assert m.observe(CONCEAL, t + i * 3.0 + 1) is None             # info-level, not part of the rule
    assert m.errors == 0


@pytest.mark.parametrize("line", [
    "[hevc @ 0x1] Skipping invalid undecodable NALU: 1",
    '[hevc @ 0x1] Failed to parse header of NALU (type 20): "Invalid data found when processing input". Skipping NALU.',
    "[hevc @ 0x1] The cu_qp_delta -39 is outside the valid range [-26, 25].",
    "[hevc @ 0x1] CABAC_MAX_BIN : 7",
])
def test_hevc_damage_counts(tmp_path, line):
    """HEVC frames carry no corrupt flag: ffmpeg 9.0.2 prints these instead."""
    resv = load(tmp_path)
    m = resv.DecodeMonitor(now=0.0)
    t = resv.DECODE_GRACE_S + 1
    assert [bool(m.observe(line, t + i * 5.0)) for i in range(3)] == [False, False, True]


@pytest.mark.parametrize("line", [
    "[hevc @ 0x1] PPS id out of range: 0",                             # a tune-in or a seam, before the headers
    "[h264 @ 0x1] top block unavailable for requested intra mode -1",  # an `error while decoding MB` follows
])
def test_lines_that_are_not_the_rule_s(tmp_path, line):
    resv = load(tmp_path)
    m = resv.DecodeMonitor(now=0.0)
    for i in range(5):
        assert m.observe(line, resv.DECODE_GRACE_S + 1 + i * 5.0) is None
    assert m.errors == 0


def test_full_queue_drops_without_blocking_and_marks_the_gap(tmp_path):
    resv = load(tmp_path)
    m = resv.DecodeMonitor(now=0.0)
    for _ in range(resv.DECODE_QUEUE_CHUNKS + 3):
        m.feed(b"\x47" * 188)                                         # no analyzer draining it
    assert m.dropped == 3
    assert m.quiet_until == resv.DECODE_GRACE_S                       # the drop alone does not quiet
    m.q.get_nowait()
    m.feed(b"after")
    items = [m.q.get_nowait() for _ in range(resv.DECODE_QUEUE_CHUNKS)]
    assert [gap for _, gap, _ in items] == [False] * (resv.DECODE_QUEUE_CHUNKS - 1) + [True]


def test_quiet_starts_when_the_writer_reaches_the_gap(tmp_path):
    resv = load(tmp_path)
    m = resv.DecodeMonitor(now=-1e9)
    m.proc = FakeProc()
    m.q.put((b"before", False, 0.0))
    m.q.put((b"after", True, 0.0))
    m.q.put(None)
    before = time.monotonic()
    m._writer()
    assert m.proc.stdin.data == b"beforeafter"
    assert m.quiet_until >= before + resv.DECODE_DROP_QUIET_S


def test_writer_finishes_partial_writes(tmp_path):
    resv = load(tmp_path)
    m = resv.DecodeMonitor()
    m.proc = FakeProc(max_write=100)
    data = bytes(range(256)) * 188 * 2
    m.q.put((data, False, 0.0))
    m.q.put(None)
    m._writer()
    assert m.proc.stdin.data == data and m.proc.stdin.closed


def test_writer_marks_a_broken_pipe_dead(tmp_path):
    resv = load(tmp_path)
    m = resv.DecodeMonitor()
    m.proc = FakeProc(broken=True)
    m.q.put((b"x" * 188, False, 0.0))
    m._writer()
    assert m.dead.is_set()
    m.feed(b"x" * 188)
    assert m.q.empty() and m.dropped == 0


def test_pump_feeds_the_copy_exactly_what_ffmpeg_gets(tmp_path):
    resv = load(tmp_path)
    stream = resv.Stream("http://offline/x", "ua")
    stream.decode = resv.DecodeMonitor()
    data = bytes(range(256)) * 188 * 3
    for i in range(0, len(data), resv.CHUNK):
        stream.reservoir.put(data[i:i + resv.CHUNK])
    stream.reservoir.close()
    ff = FakeFfmpeg()
    stream.pump(ff, None, head=b"\x47" * 188)
    copied = b""
    while not stream.decode.q.empty():
        copied += stream.decode.q.get_nowait()[0]
    assert copied == ff.stdin.getvalue() == b"\x47" * 188 + data


def test_stats_window_logs_errors_and_drops_when_either_is_nonzero(tmp_path):
    resv = load(tmp_path)
    stream = resv.Stream("http://offline/x", "ua")
    stream.decode = resv.DecodeMonitor(now=time.monotonic())
    pacer = resv.Pacer(stream.parser, stream.reservoir)
    stream.report(pacer.measure(0), 0.0, pacer.behind(), pacer.drift())
    assert "decoder error lines" not in log_text(tmp_path)
    stream.decode.observe(FRAME, time.monotonic())                  # inside the grace: still raw-counted
    stream.decode.observe(MB, time.monotonic())
    stream.report(pacer.measure(0), 0.0, pacer.behind(), pacer.drift())
    assert "decode monitor: 2 decoder error lines, 0 chunks dropped this window" in log_text(tmp_path)
    for _ in range(resv.DECODE_QUEUE_CHUNKS + 3):
        stream.decode.feed(b"\x47" * 188)                             # no analyzer draining it
    stream.report(pacer.measure(0), 0.0, pacer.behind(), pacer.drift())
    assert "decode monitor: 0 decoder error lines, 3 chunks dropped this window" in log_text(tmp_path)
    assert stream.decode.take_window() == (0, 0)
    assert stream.decode.dropped == 3                               # the closing line keeps the total


def test_queue_holds_the_default_head_start_at_39_mbps(tmp_path):
    """It goes out unpaced: a smaller queue drops chunks on a healthy tune."""
    resv = load(tmp_path)
    assert resv.DECODE_QUEUE_CHUNKS * resv.PACE_SLICE >= 5.0 * 39e6 / 8


def test_an_analyzer_too_far_behind_drops_before_the_queue_is_full(tmp_path, monkeypatch):
    """At 4 Mbps a full queue is 49s of content: its lines came that late."""
    resv = load(tmp_path)
    clock = [1000.0]
    monkeypatch.setattr(resv.time, "monotonic", lambda: clock[0])
    m = resv.DecodeMonitor()
    m.feed(b"a")
    clock[0] += resv.DECODE_BEHIND_MAX_S
    m.feed(b"b")
    assert m.dropped == 0
    clock[0] += 0.1
    m.feed(b"c")
    assert m.dropped == m.win_dropped == 1
    m.q.get_nowait()                                                # the analyzer moves on
    m.feed(b"d")
    assert m.dropped == 1
    assert [(d, gap) for d, gap, _ in m.q.queue] == [(b"b", False), (b"d", True)]
    while not m.q.empty():
        m.q.get_nowait()
    clock[0] += 60                                                  # a dry spell: an empty queue is not behind
    m.feed(b"e")
    m.feed(b"f")
    assert m.dropped == 1


def test_analyzer_errors_reach_a_would_fire_line_with_context(tmp_path):
    resv = load(tmp_path)
    resv.DECODE_BURST_GAP_S = 0.01
    resv.DECODE_CMD = analyzer(
        "import sys, time\n"
        "for _ in range(3):\n"
        f"    sys.stderr.write({FRAME!r}); sys.stderr.flush(); time.sleep(0.1)\n"
        "sys.stdin.buffer.read()\n")
    m = resv.DecodeMonitor(context=lambda: "reconnects=2 ccerr=5 sync=0")
    m.quiet_until = 0
    assert m.start()
    wait_for(lambda: m.fired == 1)
    m.close()
    text = log_text(tmp_path)
    assert "would-fire: decoded picture corruption (3 bursts in" in text
    assert "; reconnects=2 ccerr=5 sync=0); RESV_DECODE_MONITOR is log-only" in text
    assert "exited on its own" not in text
    assert "decode monitor: errors=3 would-fire=1 dropped=0" in text


def test_analyzer_exiting_mid_tune_is_logged_and_stops_the_copy(tmp_path):
    """An audio-only input makes ffmpeg exit (rc=234). That used to read as a
    slow host: every later chunk counted as dropped."""
    resv = load(tmp_path)
    resv.DECODE_CMD = analyzer(
        "import sys\n"
        "sys.stdin.buffer.read(188)\n"
        "sys.stderr.write(\"Stream map '0:v:0' matches no streams.\\n\")\n"
        "sys.stderr.write('Error opening output files: Invalid argument\\n')\n"
        "sys.exit(234)\n")
    m = resv.DecodeMonitor()
    assert m.start()
    m.feed(b"\x47" * 188)
    wait_for(lambda: "exited on its own" in log_text(tmp_path))
    assert m.dead.is_set()
    for _ in range(resv.DECODE_QUEUE_CHUNKS * 2):
        m.feed(b"\x47" * 188)
    assert m.dropped == 0
    m.close()
    text = log_text(tmp_path)
    assert "decode monitor: analyzer exited on its own (rc=234; last: " in text
    assert "Stream map '0:v:0' matches no streams. | Error opening output files" in text
    assert "); off for this tune" in text
    assert "decode monitor: errors=0 would-fire=0 dropped=0" in text


def test_close_stops_a_running_analyzer_quietly(tmp_path):
    resv = load(tmp_path)
    resv.DECODE_CMD = analyzer("import time\ntime.sleep(60)\n")     # ignores its stdin closing
    m = resv.DecodeMonitor()
    assert m.start()
    for _ in range(5):
        m.feed(b"\x47" * 188)
    t0 = time.monotonic()
    m.close()
    assert time.monotonic() - t0 < 5
    assert m.proc.returncode is not None and not m.reader.is_alive()
    m.quiet_until = 0
    m._line(FRAME)                                                  # the decoder flushing a cut-short frame
    assert m.errors == 0
    text = log_text(tmp_path)
    assert "exited on its own" not in text
    assert "decode monitor: errors=0 would-fire=0 dropped=0" in text


def test_analyzer_runs_at_a_lower_priority(tmp_path):
    resv = load(tmp_path)
    resv.DECODE_CMD = analyzer("import sys\nsys.stdin.buffer.read()\n")
    m = resv.DecodeMonitor()
    assert m.start()
    try:
        expected = min(19, os.getpriority(os.PRIO_PROCESS, 0) + resv.DECODE_NICE)
        assert os.getpriority(os.PRIO_PROCESS, m.proc.pid) == expected
    finally:
        m.close()


def test_missing_analyzer_turns_it_off(tmp_path):
    resv = load(tmp_path, RESV_FFMPEG_BIN=str(tmp_path / "no-ffmpeg"))
    assert resv.DecodeMonitor().start() is False
    assert "analyzer did not start" in (tmp_path / "delaybuf.log").read_text()
