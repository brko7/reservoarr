"""6.12.0: failures that took the stream down for reasons outside the stream.

- A numeric RESV_* setting that does not parse stopped every tune at import
  (`RESV_TARGET_S=30s`), `0` divided by zero at the first release, and `nan`
  released the stream unpaced. Now it is logged and the default used.
- A closed stderr (Dispatcharr gone first) raised BrokenPipeError in whatever
  thread logged, and the fetcher or the pacer died of it.
- A raw write to ffmpeg that took only part of a slice lost the rest, and every
  later write was off the 188-byte grid.
- ffmpeg folds a repeated line into `Last message repeated N times`, and a loop
  on one corrupt packet counted once.
"""
from __future__ import annotations

import importlib.util
import io
import math
import os
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent.parent
RESERVOIR_PATH = REPO_ROOT / "reservoarr.py"


@pytest.fixture
def load(tmp_path, monkeypatch):
    def _load(**env):
        for key in [k for k in os.environ if k.startswith("RESV_") and k != "RESV_FFMPEG_BIN"]:
            monkeypatch.delenv(key)
        monkeypatch.setenv("RESV_LOG_DIR", str(tmp_path))
        for key, value in env.items():
            monkeypatch.setenv(key, value)
        monkeypatch.setattr(sys, "argv", ["reservoarr", "http://offline/unit-test"])
        spec = importlib.util.spec_from_file_location("resv_hardening", str(RESERVOIR_PATH))
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        return mod
    return _load


# ----- numeric settings -----

@pytest.mark.parametrize("name, raw, attr, default", [
    ("RESV_TARGET_S", "30s", "TARGET_S", 30.0),
    ("RESV_TARGET_S", "0", "TARGET_S", 30.0),
    ("RESV_TARGET_S", "nan", "TARGET_S", 30.0),
    ("RESV_TARGET_S", "inf", "TARGET_S", 30.0),
    ("RESV_TARGET_S", "-5", "TARGET_S", 30.0),
    ("RESV_PREFILL_MAX_S", "inf", "PREFILL_MAX_S", 3.0),
    ("RESV_HEADSTART_S", "-1", "HEADSTART_S", 5.0),
    ("RESV_STALL_S", "25s", "STALL_S", 25.0),
    ("RESV_DRY_EXIT_S", "-1", "DRY_EXIT_S", 5.0),
    ("RESV_REPLAY_MAX_S", "0", "REPLAY_MAX_S", 60.0),
    ("RESV_MAX_BYTES", "256MB", "MAX_BYTES", 256 * 1024 * 1024),
    ("RESV_MAX_BYTES", "0", "MAX_BYTES", 256 * 1024 * 1024),
    ("RESV_PREFILL_BYTES", "1.5", "PREFILL_BYTES", 1536 * 1024),
    ("RESV_GIVEUP_TRIES", "-1", "GIVEUP_TRIES", 0),
    ("RESV_CC_ERR_PER_WIN", "0", "CC_ERR_PER_WIN", 3),
    ("RESV_SYNC_ERR_PER_WIN", "two", "SYNC_ERR_PER_WIN", 2),
    ("RESV_TS_SUSTAIN_WINS", "0", "TS_SUSTAIN_WINS", 2),
])
def test_an_unusable_value_is_logged_and_the_default_used(load, capsys, name, raw, attr, default):
    resv = load(**{name: raw})
    assert getattr(resv, attr) == default
    resv.Stream = lambda *a: type("NoTune", (), {"run": lambda self: None})()
    resv.main()
    err = capsys.readouterr().err
    assert f"[delaybuf] {name}={raw!r} is not a" in err
    assert f"using the default, {default}" in err
    assert f"{name}={raw!r}" in Path(resv.LOG_FILE).read_text()


@pytest.mark.parametrize("name, raw, attr, value", [
    ("RESV_TARGET_S", "40", "TARGET_S", 40.0),
    ("RESV_TARGET_S", " 12.5 ", "TARGET_S", 12.5),
    ("RESV_GRACE_S", "inf", "GRACE_S", math.inf),                    # documented: keeps 1.0 for good
    ("RESV_STALL_S", "0", "STALL_S", 0.0),                           # 0 = off
    ("RESV_DRY_EXIT_S", "0", "DRY_EXIT_S", 0.0),
    ("RESV_PREFILL_BYTES", "0", "PREFILL_BYTES", 0),
    ("RESV_MAX_BYTES", "134217728", "MAX_BYTES", 134217728),
    ("RESV_GIVEUP_TRIES", "3", "GIVEUP_TRIES", 3),
    ("RESV_TS_SUSTAIN_WINS", "1", "TS_SUSTAIN_WINS", 1),
])
def test_a_usable_value_is_taken_without_a_word(load, capsys, name, raw, attr, value):
    resv = load(**{name: raw})
    assert getattr(resv, attr) == value
    assert type(getattr(resv, attr)) is type(value)
    assert resv.SETTING_WARNINGS == []


def test_unset_and_empty_are_the_default_without_a_word(load):
    resv = load(RESV_TARGET_S="")
    assert resv.TARGET_S == 30.0
    assert resv.SETTING_WARNINGS == []


def test_a_bad_target_no_longer_divides_by_zero(load):
    resv = load(RESV_TARGET_S="0")
    assert resv.release_factor(0.0, 100.0) == 1.0


# ----- stderr closed under us -----

class ClosedPipe(io.StringIO):
    def write(self, _s):
        raise BrokenPipeError(32, "Broken pipe")


def test_logging_to_a_closed_stderr_does_not_raise(load, monkeypatch):
    resv = load()
    monkeypatch.setattr(sys, "stderr", ClosedPipe())
    resv.log("still here")
    assert "still here" in Path(resv.LOG_FILE).read_text()


def test_passing_the_stream_info_to_a_closed_stderr_does_not_raise(load, monkeypatch):
    resv = load(RESV_STREAM_INFO="1")
    monkeypatch.setattr(sys, "stderr", ClosedPipe())
    header = []
    resv.pass_stream_info(header, "Input #0, mpegts, from 'pipe:0':")
    resv.pass_stream_info(header, "Stream #0:0[0x100]: Video: h264 (High), yuv420p, 1280x720, 25 fps")
    resv.pass_stream_info(header, "Output #0, mpegts, to 'pipe:1':")
    assert "Output #0" in Path(resv.LOG_FILE).read_text()


# ----- short writes to ffmpeg -----

class Trickle:
    """A pipe that takes at most `most` bytes a write, as a raw write may."""
    def __init__(self, most):
        self.most = most
        self.got = bytearray()

    def write(self, data):
        n = min(len(data), self.most)
        self.got += bytes(data[:n])
        return n


def test_a_short_write_to_ffmpeg_is_finished(load):
    resv = load()
    pipe = Trickle(100)
    data = bytes(range(256)) * 47
    resv.write_all(pipe, data)
    assert bytes(pipe.got) == data


def test_the_pump_writes_whole_slices_through_a_pipe_that_takes_less(load):
    resv = load()
    stream = resv.Stream(resv.URL, resv.UA)
    data = bytes(range(188)) * 300
    for i in range(0, len(data), resv.CHUNK):
        stream.reservoir.put(data[i:i + resv.CHUNK])
    stream.reservoir.close()
    ff = type("FF", (), {"stdin": Trickle(1000)})()
    stream.pump(ff, None)
    assert bytes(ff.stdin.got) == data


# ----- ffmpeg's folded repeats -----

class FakeFfmpeg:
    def __init__(self, text):
        read_fd, write_fd = os.pipe()
        os.write(write_fd, text.encode())
        os.close(write_fd)
        self.stderr = io.FileIO(read_fd, "r")


CORRUPT = "[mpegts @ 0x55d0c0a0] Packet corrupt (stream = 0, dts = 501541200).\n"


def watched(resv, text):
    seen = []
    resv.stderr_watcher(FakeFfmpeg(text), seen.append)
    return seen


def test_a_folded_run_of_one_corrupt_packet_counts_each_repeat(load):
    resv = load()
    seen = watched(resv, CORRUPT + "    Last message repeated 2 times\n[h264 @ 0x1] no frame!\n")
    assert seen == [501541200] * 3


def test_a_long_folded_run_counts_up_to_the_detectors_limit(load):
    resv = load()
    seen = watched(resv, CORRUPT + "    Last message repeated 4000 times\n")
    assert seen == [501541200] * (1 + resv.CORRUPT_REPEATS)


def test_a_folded_run_of_another_line_does_not_count(load):
    resv = load()
    seen = watched(resv, CORRUPT + "[h264 @ 0x1] no frame!\n    Last message repeated 9 times\n")
    assert seen == [501541200]


def test_one_corrupt_packet_repeated_twice_now_reconnects_and_flushes(load):
    resv = load()
    stream = resv.Stream(resv.URL, resv.UA)
    resv.stderr_watcher(FakeFfmpeg(CORRUPT + "    Last message repeated 2 times\n"),
                        stream.upstream.register_corrupt)
    assert stream.upstream.take_request() is True
