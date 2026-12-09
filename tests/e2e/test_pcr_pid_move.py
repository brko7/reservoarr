"""6.12.0: a channel that moves its PCR to another PID mid-connection keeps a
clock. The capture's PCR leaves the video PID 30s in, for a PID of its own
(tools/make_pcr_move_ts.py), with the PMT naming the new PID or not. The
capture is muxed at 3.2 Mbps for 2.2 Mbps of content, so the null packets that
carry the moved PCR come at most ~0.2s apart. The edge front-loads 25s, so the
move arrives ~5s into the tune and the release reaches it ~20s later.

Before, the clock stayed on the video PID and stopped there: from that point
the cushion read 0 and `drift` fell a second per second, -20s by the 45s line.
Now it moves once the old PID has been silent long enough, and drift loses only
that stretch: half a second where the PMT names the new PID, 2s where it
doesn't."""
from __future__ import annotations

import os
import re
import subprocess
import sys

import pytest

from .harness import REPO_ROOT, run_pipeline


@pytest.mark.e2e
@pytest.mark.parametrize("announce, why", [
    (True, r"\(no PCR on 0x100 for 0\.\ds, the PMT names it\)"),
    (False, r"\(no PCR on 0x100 for 2\.\ds\)"),
])
def test_the_clock_follows_a_pcr_that_moves_to_another_pid(tmp_path, announce, why):
    source, moved = tmp_path / "source.ts", tmp_path / "moved.ts"
    subprocess.run(["bash", str(REPO_ROOT / "tools" / "make_synth_ts.sh"), str(source)], check=True,
                   capture_output=True, env={**os.environ, "SYNTH_DUR": "120", "SYNTH_MUX": "3200k"})
    subprocess.run([sys.executable, str(REPO_ROOT / "tools" / "make_pcr_move_ts.py"), str(source), str(moved),
                    "--at", "30", *(["--announce"] if announce else [])], check=True, capture_output=True)
    run = run_pipeline(tmp_path, moved, rate_bps=400_000, duration_s=65)
    log = run.log_text()
    assert len(re.findall(r"pcr clock: moving ", log)) == 1, log
    assert re.search(rf"pcr clock: moving from PID 0x100 to 0x1f0 {why}", log), log
    stats = run.stats_lines()
    assert len(stats) >= 4, log
    for s in stats[-2:]:                                              # the 45s and 60s lines, past the move
        assert s["src"] == "pcr" and s["cushion"] >= 10, s["raw"]
        assert s["drift"] > -4.0, s["raw"]
    assert "Traceback" not in run.resv_stderr
