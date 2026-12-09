"""RESV_STREAM_INFO (discussion #62): Dispatcharr gets ffmpeg's description of the
input, line for line, when its probe found the video size, and nothing else of
ffmpeg's info output. Warnings arrive as they do without it.

The ffmpeg lines are ffmpeg 9.0.2's, recorded with `-loglevel +level+info`, unless a comment says otherwise.
"""
from __future__ import annotations

import importlib.util
import io
import os
import sys
import time
from pathlib import Path

import pytest

RESERVOIR_PATH = Path(__file__).resolve().parent.parent.parent / "reservoarr.py"

INPUT = "Input #0, mpegts, from 'pipe:0':"
VIDEO = ("Stream #0:0[0x100]: Video: h264 (High) ([27][0][0][0] / 0x001B), yuv420p(tv, bt709/unknown/unknown, "
         "top first), 720x576 [SAR 1:1 DAR 5:4], 25 fps, 25 tbr, 90k tbn, start 1.480000")
AUDIO = ("Stream #0:1[0x101](hrv): Audio: mp2 (mp3float) ([3][0][0][0] / 0x0003), 48000 Hz, stereo, fltp, 384 kb/s, "
         "start 1.429978")
OUTPUT = "Output #0, mpegts, to 'pipe:1':"
NO_SIZE = "Stream #0:0[0x100]: Video: h264 ([27][0][0][0] / 0x001B), none, 25 fps, 25 tbr, 90k tbn, start 8.061333"
NO_LAYOUT = "Stream #0:2[0x102]: Audio: aac ([15][0][0][0] / 0x000F), 0 channels"
# Not recorded: only half of what makes a track known, so each half of PROBED_TRACK_RE is tested by itself.
SIZE_NO_FORMAT = NO_SIZE.replace("none,", "none, 1920x1080,")
FORMAT_NO_SIZE = NO_SIZE.replace("none,", "yuv420p,")
RATE_NO_LAYOUT = NO_LAYOUT.replace("0 channels", "48000 Hz, 0 channels")
LAYOUT_NO_RATE = NO_LAYOUT.replace("0 channels", "stereo, fltp")
LAST_PROGRESS = ("frame= 1000 fps=0.0 q=-1.0 Lsize=   31276KiB time=00:00:40.02 bitrate=6402.0kbits/s speed= 210x "
                 "elapsed=0:00:00.19")


def startup(*tracks):
    """What ffmpeg prints at info level before the first output byte."""
    return "".join(f"[info] {line}\n" for line in (
        INPUT, "  Duration: N/A, start: 1.400000, bitrate: N/A", "  Program 1 ", "    Metadata:",
        "      service_name    : Service01", *(f"  {t}" for t in tracks), "Stream mapping:",
        "  Stream #0:0 -> #0:0 (copy)", "  Stream #0:1 -> #0:1 (mp2 (mp3float) -> ac3 (native))", OUTPUT,
        "  Metadata:", "    encoder         : Lavf63.1.102",
        "  Stream #0:0: Video: h264 (High) ([27][0][0][0] / 0x001B), yuv420p, 720x576, q=2-31, 25 fps, 25 tbr, 90k tbn",
        "  Stream #0:1: Audio: ac3, 48000 Hz, stereo, fltp, 192 kb/s"))


class FakeFfmpeg:
    def __init__(self, text):
        read_fd, write_fd = os.pipe()
        os.write(write_fd, text.encode())
        os.close(write_fd)
        self.stderr = io.FileIO(read_fd, "r")


@pytest.fixture
def load(tmp_path, monkeypatch):
    def _load(**env):
        for key in ("RESV_STREAM_INFO", "RESV_FFMPEG_STATS"):         # a stray export in the developer's shell
            monkeypatch.delenv(key, raising=False)
        monkeypatch.setenv("RESV_LOG_DIR", str(tmp_path))
        for key, value in env.items():
            monkeypatch.setenv(key, value)
        monkeypatch.setattr(sys, "argv", ["reservoarr", "http://offline/unit-test"])
        spec = importlib.util.spec_from_file_location("resv_info", str(RESERVOIR_PATH))
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        return mod
    return _load


@pytest.fixture
def watch(load, capsys):
    """Feed ffmpeg stderr text through the watcher; returns (stderr lines, log file text, corrupt dts)."""
    def _watch(text, **env):
        resv = load(RESV_STREAM_INFO="1", **env)
        corrupt = []
        resv.stderr_watcher(FakeFfmpeg(text), corrupt.append)
        log = Path(resv.LOG_FILE)
        return capsys.readouterr().err.splitlines(), log.read_text() if log.exists() else "", corrupt
    return _watch


def test_off_by_default_leaves_the_command_alone(load):
    cmd = load().FFMPEG_CMD
    assert cmd[cmd.index("-loglevel") + 1] == "warning"
    assert "-nostats" not in cmd


@pytest.mark.parametrize("stats, flag", [("0", "-nostats"), ("1", "-stats")])
def test_command_asks_for_tagged_info_lines(load, stats, flag):
    cmd = load(RESV_STREAM_INFO="1", RESV_FFMPEG_STATS=stats).FFMPEG_CMD
    assert cmd[cmd.index("-loglevel") + 1] == "+level+info"
    assert [a for a in cmd if a in ("-stats", "-nostats")] == [flag]


def test_the_input_description_goes_out_without_our_prefix_and_nothing_else(watch):
    err, log, _ = watch(startup(VIDEO, AUDIO) + f"[info] {LAST_PROGRESS}\n")
    assert err == [INPUT, VIDEO, AUDIO, OUTPUT]
    assert [line.split("ffmpeg: ")[1] for line in log.splitlines()] == err


@pytest.mark.parametrize("video", [NO_SIZE, SIZE_NO_FORMAT, FORMAT_NO_SIZE])
def test_nothing_goes_out_without_a_video_size(watch, video):
    err, log, _ = watch(startup(video, AUDIO))
    assert len(err) == 1 and err[0].startswith("[delaybuf] stream info not passed on")
    assert "not passed on" in log


@pytest.mark.parametrize("audio", [NO_LAYOUT, RATE_NO_LAYOUT, LAYOUT_NO_RATE])
def test_a_track_the_probe_knows_nothing_about_is_left_out(watch, audio):
    err, _, _ = watch(startup(VIDEO, AUDIO, audio))
    assert err == [INPUT, VIDEO, AUDIO, OUTPUT]


@pytest.mark.parametrize("line", [
    "Stream #0:0[0x100]: Video: mpeg2video (Main) ([2][0][0][0] / 0x0002), yuv420p(tv, bt470bg/unknown/unknown, "
    "progressive), 720x576 [SAR 64:45 DAR 16:9], 25 fps, 25 tbr, 90k tbn, start 1.440000",
    "Stream #0:0[0x100]: Video: hevc (Main 10) (HEVC / 0x43564548), yuv420p10le(tv, bt2020nc/bt2020/arib-std-b67), "
    "3840x2160 [SAR 1:1 DAR 16:9], 50 fps, 50 tbr, 90k tbn, start 1.440000",
])
def test_other_video_codecs(watch, line):
    err, _, _ = watch(startup(line, AUDIO))
    assert err == [INPUT, line, AUDIO, OUTPUT]


@pytest.mark.parametrize("line", [
    "Stream #0:1[0x101]: Audio: eac3 (EAC3 / 0x33434145), 48000 Hz, 5.1(side), fltp, 448 kb/s, start 1.434667",
    "Stream #0:1[0x101]: Audio: aac (LC) ([15][0][0][0] / 0x000F), 48000 Hz, stereo, fltp, 124 kb/s, start 1.400000",
])
def test_other_audio_codecs(watch, line):
    err, _, _ = watch(startup(VIDEO, line))
    assert err == [INPUT, VIDEO, line, OUTPUT]


def test_warnings_read_as_they_do_without_it(watch):
    """The level tag comes off, the second line of a warning and the folding
    line have none, and the corrupt-loop detector still gets its dts, the
    folded repeats included."""
    err, log, corrupt = watch(
        "[in#0/mpegts @ 0x767cc64000] [warning] Could not find codec parameters for stream 2 (Audio: aac, 0 channels): "
        "unspecified sample format\n"
        "Consider increasing the value for the 'analyzeduration' (1000000) and 'probesize' (500000) options\n"
        + startup(VIDEO, AUDIO)
        + "[in#0/mpegts @ 0x76f6c44000] [warning] Packet corrupt (stream = 0, dts = 210720).\n"
        "    Last message repeated 7 times\n"
        "[out#0/mpegts @ 0x7bdd088480] [info] video:29242KiB audio:938KiB subtitle:0KiB\n"
        "[aist#0:1/aac @ 0x7b0d050600] [dec:aac @ 0x7b0cc5c140] [error] Error submitting packet to decoder: "
        "Invalid data found when processing input\n"
        "Killed")                                                     # not ffmpeg's: from outside its logger, no newline
    assert [line for line in err if line.startswith("[delaybuf]")] == [
        "[delaybuf] ffmpeg: [in#0/mpegts @ 0x767cc64000] Could not find codec parameters for stream 2 "
        "(Audio: aac, 0 channels): unspecified sample format",
        "[delaybuf] ffmpeg: Consider increasing the value for the 'analyzeduration' (1000000) and 'probesize' "
        "(500000) options",
        "[delaybuf] ffmpeg: [in#0/mpegts @ 0x76f6c44000] Packet corrupt (stream = 0, dts = 210720).",
        "[delaybuf] ffmpeg:     Last message repeated 7 times",
        "[delaybuf] ffmpeg: [aist#0:1/aac @ 0x7b0d050600] [dec:aac @ 0x7b0cc5c140] Error submitting packet to decoder: "
        "Invalid data found when processing input",
        "[delaybuf] ffmpeg: Killed",
    ]
    assert corrupt == [210720] * 4                                    # the line, and 3 of its 7 repeats
    assert "[warning]" not in log and "[info]" not in log


def test_a_warning_in_the_middle_does_not_split_the_description(watch):
    text = startup(VIDEO, AUDIO).replace("[info] Stream mapping:", "[aac @ 0x7b0cc6ca80] [error] invalid band type\n[info] Stream mapping:")
    err, _, _ = watch(text)
    assert err == ["[delaybuf] ffmpeg: [aac @ 0x7b0cc6ca80] invalid band type", INPUT, VIDEO, AUDIO, OUTPUT]


def test_the_corrupt_detector_sees_info_lines_too(watch):
    """Not recorded: ffmpeg prints a track line in pieces, and a warning from
    another of its threads could land in between, behind the [info] tag."""
    _, _, corrupt = watch("[info]   Stream #0:0Packet corrupt (stream = 0, dts = 5).\n")
    assert corrupt == [5]


@pytest.mark.parametrize("regex, line", [
    ("LEVEL_TAG_RE", "[ @ @ ] " * 24 + "x"),
    ("PROBED_TRACK_RE", "Stream #" + ": Audio: " * 20_000),
    ("PROBED_TRACK_RE", "Stream #" + ": Video: a, " * 20_000),
])
def test_a_crafted_line_does_not_hold_up_the_watcher(load, regex, line):
    """The first versions took 2.6s or more on each of these."""
    pattern = getattr(load(), regex)
    t0 = time.monotonic()
    assert pattern.match(line) is None
    assert time.monotonic() - t0 < 1


def test_progress_lines_with_ffmpeg_stats_too(watch):
    progress = "frame=  959 fps=173 q=-1.0 size=   29804KiB time=00:00:38.42 bitrate=6354.7kbits/s speed=6.93x"
    err, log, _ = watch(startup(VIDEO, AUDIO) + f"[info] {progress}    \r[info] {progress}    \r", RESV_FFMPEG_STATS="1")
    assert err == [INPUT, VIDEO, AUDIO, OUTPUT] + [f"[delaybuf] ffmpeg: {progress}"] * 2
    assert "speed=" not in log
