"""A provider's "channel offline" notice through the real ffmpeg: a 10s clip,
served twice per connection and then an EOF, as one provider does. reservoarr
plays it on and names it in the log."""
from __future__ import annotations

import os
import shutil
import subprocess

import pytest

from .harness import run_pipeline


@pytest.fixture(scope="module")
def clip_ts(tmp_path_factory):
    ffmpeg = os.environ.get("RESV_FFMPEG_BIN") or shutil.which("ffmpeg")
    if not ffmpeg:
        pytest.skip("ffmpeg not found")
    out = tmp_path_factory.mktemp("clip") / "clip.ts"
    subprocess.run(
        [ffmpeg, "-hide_banner", "-loglevel", "error", "-y",
         "-f", "lavfi", "-i", "testsrc2=size=640x360:rate=30", "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=48000",
         "-t", "10", "-c:v", "libx264", "-preset", "ultrafast", "-g", "60", "-b:v", "350k", "-c:a", "aac", "-b:a", "64k",
         "-f", "mpegts", str(out)], check=True)
    return out


@pytest.mark.e2e
def test_a_looping_provider_clip_is_named(tmp_path, clip_ts):
    run = run_pipeline(tmp_path, clip_ts, rate_bps=clip_ts.stat().st_size / 10, duration_s=60, clip=2)
    log = run.log_text()
    assert log.count("upstream is repeating itself") == 1, log
    assert not run.exited_by_itself, log                              # log-only
    stats = run.stats_lines()
    assert stats[-1]["reconnects"] >= 2, log                          # an EOF every 20s
    assert stats[-1]["pcr_back"] >= 1, log
    for line in stats:                                                # one per loop, not one per PCR
        assert line["pcr_back"] == log[:log.index(line["raw"])].count("pcr backward jump") <= 4, log
