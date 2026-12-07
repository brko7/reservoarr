"""Large-keyframe e2e: a 1.8 Mbps stream with a keyframe every 10s, each ~1.6s
of its bytes, from an edge that sends it in realtime (cdn_sim --pcr). From 6.6.0
to 6.10.0 the release lost that much on each of them and never made it up, ~13%
under realtime on this stream, with a healthy stats line: the player's buffer,
and Dispatcharr's Buffer Budget with it, drained into reservoarr's cushion
(discussion #46). On 6.10.0 the lead here ends 10.8s down; paced between the PCR
marks it swings 0.2s on macOS, and the 1.5s bound leaves room for a loaded
runner."""
from __future__ import annotations

import pytest

from .harness import player_lead, run_pipeline


@pytest.mark.e2e
def test_the_player_lead_holds_on_large_keyframes(tmp_path, keyframes_ts):
    # 12s front-load: 5s headstart to the player, 7s banked, far under the target.
    run = run_pipeline(tmp_path, keyframes_ts, rate_bps=230_000, duration_s=100, front_s=12, pcr_paced=True)
    lead = [(t, x) for t, x in player_lead(run) if t >= 15]
    assert lead and lead[-1][0] >= 85, f"output ended early at {lead[-1][0] if lead else 0:.0f}s"
    leads = [x for _, x in lead]
    stats = run.stats_lines()
    raw = "\n  ".join(s["raw"] for s in stats)
    assert max(leads) - min(leads) < 1.5, (
        f"player lead swung {min(leads):.2f}..{max(leads):.2f}s; it should hold:\n  {raw}"
    )
    assert abs(stats[-1]["drift"]) < 1.0, f"the stats line should agree:\n  {raw}"
