"""RESV_STREAM_INFO (discussion #62) through the real ffmpeg: started at a keyframe,
reservoarr's stderr carries the input's description the way Dispatcharr reads it;
on a tune where ffmpeg's probe finds no video size it carries none of it."""
from __future__ import annotations

import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest

from .harness import ffprobe_streams, run_pipeline

TOOLS = Path(__file__).resolve().parents[2] / "tools"


@pytest.fixture(scope="module")
def long_gop_ts(tmp_path_factory):
    if not shutil.which("ffmpeg"):
        pytest.skip("ffmpeg not found")
    out = tmp_path_factory.mktemp("gop") / "gop8.ts"
    env = {**os.environ, "SYNTH_DUR": "60", "SYNTH_GOP": "200"}
    subprocess.run(["bash", str(TOOLS / "make_synth_ts.sh"), str(out)], env=env, check=True,
                   stdout=subprocess.DEVNULL)
    return out


@pytest.mark.e2e
@pytest.mark.parametrize("at_keyframe", ["0", "1"])
def test_stream_info_reaches_stderr_only_with_a_video_size(tmp_path, long_gop_ts, at_keyframe):
    run = run_pipeline(tmp_path, long_gop_ts, rate_bps=300_000, duration_s=25, front_s=10.0,
                       extra_env={"RESV_STREAM_INFO": "1", "RESV_START_AT_KEYFRAME": at_keyframe})
    ours = [line for line in run.resv_stderr.splitlines() if not line.startswith("[delaybuf] ")]
    if at_keyframe == "1":
        expected = [r"Input #0, mpegts, from 'pipe:0':",
                    r"Stream #0:0\[0x100\]: Video: h264 .*, yuv420p.*, 1280x720 .*, 25 fps, .*",
                    r"Stream #0:1\[0x101\]: Audio: ac3 .*, 48000 Hz, mono, .*, 192 kb/s.*",
                    r"Output #0, mpegts, to 'pipe:1':"]
        assert len(ours) == len(expected), run.resv_stderr
        for pattern, line in zip(expected, ours, strict=True):
            assert re.fullmatch(pattern, line), line
    else:
        assert ours == [], run.resv_stderr
        assert "stream info not passed on" in run.log_text()
    assert "[info]" not in run.log_text() and "frame=" not in run.log_text() + run.resv_stderr
    assert {s["codec_type"] for s in ffprobe_streams(run.out_ts)} == {"video", "audio"}
    assert "Traceback" not in run.resv_stderr
