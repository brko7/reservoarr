"""6.10.0: seconds the player lost while the reservoir was dry are paid back
out of the provider's catch-up burst, at 1.5x and only from the cushion above
3s. Before, a dry spell over 2s was written off and the burst refilled the
cushion, so the player stayed that much further behind for good: Dispatcharr's
ingest buffer detection drained its Buffer Budget on it and switched streams
(discussion #46).

The lead is measured on the output, as the player gets it (player_lead): the
content that has arrived minus the wall time, both from the first output PCR.
A ~10s front-load leaves a ~5s cushion after the head start, so a 9s stall runs
the reservoir dry for ~4s. Times on the sim's edge clock: wall time = edge time
- front (see run_pipeline). RESV_DRY_EXIT_S=0 keeps the process through the
silence, as on a second outage within the exit's 31 minutes."""
from __future__ import annotations

import statistics

import pytest

from .harness import player_lead, run_pipeline

STAY = {"RESV_DRY_EXIT_S": "0"}
STALL = (20.0, 9.0)                                                   # wall ~10-19s; dry ~15-19s


def lead_over(lead, start, end):
    values = [v for t, v in lead if start <= t < end]
    assert values, f"no output between {start}s and {end}s"
    return statistics.median(values)


def show(run):
    lead = player_lead(run)
    every_2s = [f"{t:.0f}s:{v:.2f}" for i, (t, v) in enumerate(lead) if i % 50 == 0]
    return "\n  ".join([" ".join(every_2s)] + [s["raw"] for s in run.stats_lines()])


@pytest.mark.e2e
def test_a_dry_spell_is_paid_back_out_of_the_catch_up_burst(tmp_path, synth_ts):
    run = run_pipeline(tmp_path, synth_ts, rate_bps=300_010, duration_s=70, front_s=10.0,
                       stalls=[STALL], extra_env=STAY)
    lead = player_lead(run)
    before = lead_over(lead, 3, 9)
    dry = before - min(v for t, v in lead if 9 <= t < 25)
    assert dry >= 2.5, f"the stall should have run the reservoir dry:\n  {show(run)}"
    # 1.5x pays back 4s in 8s of wall time once the burst is in, ~19s
    assert lead_over(lead, 31, 37) == pytest.approx(before, abs=0.5), show(run)
    assert lead_over(lead, 45, 68) == pytest.approx(before, abs=0.5), show(run)
    stats = run.stats_lines()
    assert sum(s["dry"] for s in stats) >= 2.5, show(run)                # the spell may span two lines
    assert stats[-1]["owed"] < 0.5, show(run)
    # The burst paid the player first: the cushion is back where it was, not
    # grown by the dry time as before (~9s).
    assert stats[-1]["cushion"] <= 6, show(run)
    assert "payback: release" in run.log_text()


@pytest.mark.e2e
def test_a_partial_burst_is_paid_from_the_cushion_above_3s_only(tmp_path, synth_ts):
    """The edge stops for 4s of the 9s stall, so its burst brings back 5s:
    enough to pay ~2s of the ~4s before the cushion is down to 3s."""
    run = run_pipeline(tmp_path, synth_ts, rate_bps=300_010, duration_s=70, front_s=10.0,
                       stalls=[STALL], freezes=[(20.0, 4.0)], extra_env=STAY)
    lead = player_lead(run)
    low = min(v for t, v in lead if 9 <= t < 25)
    paid = lead_over(lead, 45, 68) - low
    assert 1.0 <= paid <= 3.0, show(run)
    stats = run.stats_lines()
    last_dry = max((i for i, s in enumerate(stats) if s["dry"] > 0), default=None)
    assert last_dry is not None and len(stats) - last_dry > 2, show(run)
    # Held at 3s, it dips under between two reads; paid back with no gate it
    # would end under 1s (5s burst, ~4s owed).
    assert all(s["cushion"] >= 2 for s in stats[last_dry + 1:]), show(run)
    assert 1.0 <= stats[-1]["owed"] <= 3.0, show(run)


@pytest.mark.e2e
def test_with_no_burst_the_seconds_stay_owed_and_the_release_holds_realtime(tmp_path, synth_ts):
    """The edge itself stops: it comes back at realtime with nothing to catch
    up on, and there is no cushion to pay from."""
    run = run_pipeline(tmp_path, synth_ts, rate_bps=300_010, duration_s=70, front_s=10.0,
                       freezes=[STALL], extra_env=STAY)
    lead = player_lead(run)
    low = min(v for t, v in lead if 9 <= t < 25)
    assert lead_over(lead, 45, 68) == pytest.approx(low, abs=0.5), show(run)
    stats = run.stats_lines()
    assert stats[-1]["owed"] >= 2.5, show(run)
    ratio = sum(s["out_mbps"] for s in stats[-2:]) / sum(s["crate_mbps"] for s in stats[-2:])
    assert 0.97 <= ratio <= 1.03, show(run)


@pytest.mark.e2e
def test_two_dry_spells_are_both_paid_back(tmp_path, synth_ts):
    run = run_pipeline(tmp_path, synth_ts, rate_bps=300_010, duration_s=90, front_s=10.0,
                       stalls=[STALL, (55.0, 9.0)], extra_env=STAY)
    lead = player_lead(run)
    before = lead_over(lead, 3, 9)
    assert before - min(v for t, v in lead if 44 <= t < 60) >= 2.5, show(run)
    assert lead_over(lead, 33, 43) == pytest.approx(before, abs=0.5), show(run)
    assert lead_over(lead, 72, 88) == pytest.approx(before, abs=0.5), show(run)
    assert run.log_text().count("payback: release") >= 2, show(run)
    assert "payback: dropped" not in run.log_text(), show(run)
    assert run.stats_lines()[-1]["owed"] < 0.5, show(run)


@pytest.mark.e2e
def test_a_fall_behind_while_paying_back_is_held_not_dropped(tmp_path, synth_ts):
    """Discussion #46 (sm0keb0x): the next gap ran the reservoir dry while a
    spell was being paid back. 6.10.0 to 6.12.1 dropped the debt there, and the
    player stayed that far behind for the rest of the tune. Now it is held:
    paid back only once the cushion has kept enough for SPARE_WINDOW_S, which
    this run does not reach, so it ends still owed and the lead still down.
    The second stall starts as the payback of the first one does, wall ~21s,
    and runs the reservoir dry at ~27-31s."""
    run = run_pipeline(tmp_path, synth_ts, rate_bps=300_010, duration_s=70, front_s=10.0,
                       stalls=[STALL, (31.0, 10.0)], extra_env=STAY)
    log = run.log_text()
    assert "behind again while paying back, reservoir dry" in log, show(run)
    assert "payback: dropped" not in log, show(run)
    owed = run.stats_lines()[-1]["owed"]
    assert owed >= 2.5, show(run)
    lead = player_lead(run)
    assert lead_over(lead, 3, 9) - lead_over(lead, 50, 68) == pytest.approx(owed, abs=0.7), show(run)
