"""Pacing controller unit tests: the clamp behavior + the grace-period floor
flip of release_factor() — the v5 cushion bug came from the floor cancelling
out, so the math has to stay exactly as specced.

  r = rate * clamp(1 + 0.3 * level_err, floor, 1.15)
  level_err = (cushion - TARGET_S) / TARGET_S
  floor = 1.0 for the first GRACE_S, RESV_FLOOR (default 1.0) after
"""
from __future__ import annotations

import importlib.util
import os
import sys
import threading
import time
from pathlib import Path

import pytest

RESERVOIR_PATH = Path(__file__).resolve().parent.parent.parent / "reservoarr.py"

IN_GRACE = 0.0
AFTER_GRACE = 1e6


def load(tmp_path, **env):
    os.environ["RESV_LOG_DIR"] = str(tmp_path)
    os.environ.update(env)
    sys.argv = ["reservoarr", "http://offline/unit-test"]
    try:
        spec = importlib.util.spec_from_file_location("resv_pacing", str(RESERVOIR_PATH))
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
    finally:
        for key in env:
            os.environ.pop(key, None)
    return mod


@pytest.fixture
def pacing_factor(resv):
    def factor(cushion_s, target_s, in_grace):
        assert target_s == resv.TARGET_S
        return resv.release_factor(cushion_s, IN_GRACE if in_grace else AFTER_GRACE)
    return factor


def test_at_target_factor_is_one(pacing_factor):
    # cushion=30 == TARGET_S(30) -> factor exactly 1.0 -> realtime release
    assert pacing_factor(30, 30, in_grace=False) == 1.0


def test_above_target_speeds_up(pacing_factor):
    # cushion 45, target 30 -> err=0.5 -> 1 + 0.15 = 1.15 (hits ceiling)
    assert pacing_factor(45, 30, in_grace=False) == 1.15
    # cushion 35 -> err=0.167 -> 1.05
    assert abs(pacing_factor(35, 30, in_grace=False) - 1.05) < 1e-6


def test_below_target_never_goes_below_realtime_by_default(pacing_factor):
    """A release under 1.0 banks cushion out of the player's own buffer: a
    client with a small live buffer stutters every few tens of seconds until
    the cushion reaches the target (discussion #46)."""
    # cushion 15, target 30 -> err=-0.5 -> 1 - 0.15 = 0.85 -> floored to 1.0
    assert pacing_factor(15, 30, in_grace=False) == 1.0
    assert pacing_factor(0, 30, in_grace=False) == 1.0
    assert pacing_factor(29.9, 30, in_grace=False) == 1.0


def test_a_floor_under_one_slows_down_after_grace(tmp_path):
    resv = load(tmp_path, RESV_FLOOR="0.97")
    # cushion 15 -> 0.85 -> floored to 0.97; cushion 28.5 -> err=-0.05 -> 0.985
    assert resv.release_factor(15, AFTER_GRACE) == 0.97
    assert abs(resv.release_factor(28.5, AFTER_GRACE) - 0.985) < 1e-9
    assert resv.release_factor(15, IN_GRACE) == 1.0
    assert resv.release_factor(45, AFTER_GRACE) == 1.15


def test_the_floor_cannot_go_below_the_controller(tmp_path):
    # an empty cushion asks for 1 - 0.3 = 0.7; a lower floor changes nothing
    resv = load(tmp_path, RESV_FLOOR="0.5")
    assert abs(resv.release_factor(0, AFTER_GRACE) - 0.7) < 1e-9


@pytest.mark.parametrize("raw, value", [
    ("0.97", 0.97), (" 0.97 ", 0.97), (".97", 0.97), ("1", 1.0), ("1.0", 1.0), ("0.5", 0.5),
])
def test_floor_values(tmp_path, raw, value):
    resv = load(tmp_path, RESV_FLOOR=raw)
    assert resv.FLOOR_OK
    assert value == resv.FLOOR


@pytest.mark.parametrize("raw", ["", "0", "0.0", "1.5", "1.01", "-0.97", "97", "0,97", "inf", "nan", "abc", ".\u0669\u0667"])
def test_anything_else_is_realtime(tmp_path, raw):
    resv = load(tmp_path, RESV_FLOOR=raw)
    assert resv.FLOOR == 1.0
    assert resv.release_factor(15, AFTER_GRACE) == 1.0


def test_an_invalid_floor_is_logged_once(tmp_path, capsys):
    resv = load(tmp_path, RESV_FLOOR="1.5")
    resv.Upstream.run = lambda self: self.reservoir.close()
    resv.main()
    assert capsys.readouterr().err.count("RESV_FLOOR='1.5' is not a decimal above 0 and at most 1") == 1


@pytest.mark.parametrize("env", [{}, {"RESV_FLOOR": ""}, {"RESV_FLOOR": "0.97"}])
def test_an_unset_or_valid_floor_logs_nothing(tmp_path, capsys, env):
    resv = load(tmp_path, **env)
    resv.Upstream.run = lambda self: self.reservoir.close()
    resv.main()
    assert "RESV_FLOOR" not in capsys.readouterr().err


def test_below_target_holds_realtime_during_grace(pacing_factor):
    """The first GRACE_S after release-start, the player owns only the small
    headstart — sub-realtime would drain it before the bank settles. Floor=1.0."""
    assert pacing_factor(15, 30, in_grace=True) == 1.0
    assert pacing_factor(5, 30, in_grace=True) == 1.0


def test_clamp_ceiling_never_exceeds_1_15(pacing_factor):
    """Bigger-than-target cushion can't bleed faster than 1.15× content rate —
    bleeding too fast IS the v5 bug (chasing arrival rate ate the surplus)."""
    assert pacing_factor(300, 30, in_grace=False) == 1.15
    assert pacing_factor(300, 30, in_grace=True) == 1.15


def test_grace_constants_match_script(resv):
    """Sanity: the constants in the script are what we expect. If someone bumps
    TARGET_S, GRACE_S or the FLOOR default, these tests need to retune alongside it."""
    assert resv.TARGET_S == 30.0
    assert resv.GRACE_S == 45.0
    assert resv.FLOOR == 1.0
    assert resv.RATE_FLOOR == 125_000   # 1 Mbps


def test_the_floor_flips_exactly_at_grace_end(tmp_path):
    resv = load(tmp_path, RESV_FLOOR="0.97")
    assert resv.release_factor(15, resv.GRACE_S - 0.01) == 1.0
    assert resv.release_factor(15, resv.GRACE_S) == 0.97


class FakeClock:
    """Stands in for the time module: every sleep runs `over` long."""

    def __init__(self, over):
        self.now = 1000.0
        self.over = over

    def monotonic(self):
        return self.now

    def sleep(self, s):
        self.now += s + self.over

    def __getattr__(self, name):                                      # strftime for log()
        return getattr(time, name)


@pytest.mark.parametrize("over", [0.0, 0.00025, 0.0036])
def test_the_pacer_pays_back_oversleep(resv, monkeypatch, over):
    """time.sleep() runs long, ~0.23ms on Linux and ~3.6ms on macOS. The pacer
    used to drop the overrun after every sleep: 2% under the target rate on an
    8 Mbps channel on Linux, 9% at 2.4 Mbps on macOS."""
    clock = FakeClock(over)
    monkeypatch.setattr(resv, "time", clock)
    pacer = resv.Pacer(resv.TsParser(), resv.Reservoir(threading.Event()))
    clock.now += 20                                                   # past the headstart window
    rate = 1_000_000                                                  # 8 Mbps
    level = resv.Level(crate=rate, rate=rate, cush_pcr=None, cush=resv.TARGET_S)
    pacer.pace(resv.PACE_SLICE, level)                                # anchors: the 20s before it is not owed
    start = clock.now
    for _ in range(1000):
        pacer.pace(resv.PACE_SLICE, level)
    assert clock.now - start == pytest.approx(1000 * resv.PACE_SLICE / rate, rel=0.005)


class Content:
    """Feeds the pacer what Stream.pump() would: after each slice, the release's
    position on the parser's clocks and the cushion behind it, for a stream
    whose content carries `density` bytes per content second, with a PCR mark
    every 40ms. The clocks themselves are tested in test_keyframe_pacing.py."""

    MARK_S = 0.04

    def __init__(self, resv, rate, density):
        self.resv = resv
        self.rate = rate
        self.density = density
        self.parser = resv.TsParser()
        self.released = 0.0                                           # content seconds released
        self.lead = 10.0                                              # content seconds buffered past the release

    def level(self):
        released_s = self.released // self.MARK_S * self.MARK_S       # the last PCR mark released
        self.parser.cum_pcr = released_s + self.lead
        return self.resv.Level(crate=self.rate, rate=self.rate, cush_pcr=self.lead, cush=self.lead,
                               released_s=released_s, pace_s=self.released)

    def run(self, pacer, seconds):
        """Release `seconds` of content slice by slice."""
        end = self.released + seconds
        while self.released < end:
            self.released += self.resv.PACE_SLICE / self.density
            pacer.pace(self.resv.PACE_SLICE, self.level())


def content_pacer(resv, monkeypatch, rate, density):
    clock = FakeClock(0.0)
    monkeypatch.setattr(resv, "time", clock)
    content = Content(resv, rate, density)
    pacer = resv.Pacer(content.parser, resv.Reservoir(threading.Event()))
    clock.now += 20                                                   # past the headstart window
    content.run(pacer, 1.0)                                           # anchors: the 20s before it is not owed
    return clock, content, pacer


@pytest.mark.parametrize("density", [0.1, 0.5, 1.0, 1.3, 2.0, 10.0])
def test_the_release_follows_content_time_not_the_average_rate(resv, monkeypatch, density):
    """The content rate is a 90s average. Paced on bytes, content denser than
    that average went out under realtime: after a drop in bitrate ended, the
    average still held the low rate and the player was fed 40% of realtime
    (discussion #46). The release now takes as long as the content it carries,
    at any density: 6.6.0 to 6.10.0 stopped following it outside 1/4..4x."""
    rate = 1_000_000
    clock, content, pacer = content_pacer(resv, monkeypatch, rate, density * rate)
    start = clock.now
    content.run(pacer, 60.0)
    assert clock.now - start == pytest.approx(60.0, abs=0.05)


def test_the_release_factor_applies_to_content_time(resv, monkeypatch):
    rate = 1_000_000
    clock, content, pacer = content_pacer(resv, monkeypatch, rate, 2 * rate)
    content.lead = 45.0                                               # over the 30s target: 1.15x
    start = clock.now
    content.run(pacer, 60.0)
    assert clock.now - start == pytest.approx(60.0 / 1.15, abs=0.05)


def timed(clock, fn):
    start = clock.now
    fn()
    return clock.now - start


def log_text(resv):
    return Path(resv.LOG_FILE).read_text() if Path(resv.LOG_FILE).exists() else ""


def test_a_dry_spell_is_paid_back_at_the_payback_factor(resv, monkeypatch):
    """Discussion #46: a dry spell over 2s was written off, and the provider's
    catch-up burst refilled the cushion instead, so the player and Dispatcharr's
    ingest buffer detection never got those seconds back. Now the release goes
    out at 1.5x until it is back where it would have been."""
    rate = 1_000_000
    clock, content, pacer = content_pacer(resv, monkeypatch, rate, rate)
    start = clock.now
    clock.now += 5.0                                                  # reservoir dry for 5s
    assert timed(clock, lambda: content.run(pacer, 3.0)) == pytest.approx(2.0, abs=0.05)   # 1.5x, not line speed
    assert pacer.behind() == pytest.approx(5.0 - 1.0, abs=0.05)
    content.run(pacer, 12.0)
    assert pacer.owed == 0.0
    assert clock.now - start == pytest.approx(15.0, abs=0.05)        # where it would be without the spell
    assert timed(clock, lambda: content.run(pacer, 30.0)) == pytest.approx(30.0, abs=0.05)
    assert log_text(resv).count("payback: release 5.0s behind its pace") == 1


def test_a_dry_spell_of_up_to_2s_goes_out_at_line_speed(resv, monkeypatch):
    rate = 1_000_000
    clock, content, pacer = content_pacer(resv, monkeypatch, rate, rate)
    clock.now += 1.5
    content.run(pacer, 0.012)
    assert pacer.behind() == pytest.approx(1.5, abs=0.02)
    assert timed(clock, lambda: content.run(pacer, 10.0)) == pytest.approx(10.0 - 1.5, abs=0.05)
    assert pacer.owed == 0.0
    assert "payback" not in log_text(resv)


def test_two_dry_spells_add_up(resv, monkeypatch):
    """Nothing paid between them (no cushion above 3s): both are owed."""
    rate = 1_000_000
    clock, content, pacer = content_pacer(resv, monkeypatch, rate, rate)
    start = clock.now
    content.lead = 2.0
    clock.now += 3.0
    content.run(pacer, 0.6)
    clock.now += 4.0
    content.run(pacer, 0.6)
    assert pacer.owed == pytest.approx(7.0, abs=0.05)
    content.lead = 10.0
    content.run(pacer, 30.0)
    assert clock.now - start == pytest.approx(31.2, abs=0.05)
    assert pacer.behind() < 0.01


def starve(clock, pacer, seconds):
    """The reservoir sits empty: the pump waits in take(), no slice goes out."""
    clock.now += seconds
    pacer.reservoir.waited += seconds


def bursts(clock, content, pacer, count, starved=True):
    """A feed that arrives in 10s bursts with nothing between them: each adds
    10s to a cushion near 0, so what goes out faster than realtime leaves the
    reservoir empty before the next. Unstarved, the time to the next burst
    goes on a write that blocks instead."""
    for _ in range(count):
        start = clock.now
        content.lead += 10.0
        while content.lead > 0.05:
            before = content.released
            content.run(pacer, 0.1)
            content.lead -= content.released - before
        wait = start + 10.0 - clock.now
        if wait > 0:
            if starved:
                starve(clock, pacer, wait)
            else:
                clock.now += wait


def test_a_payback_that_runs_the_reservoir_dry_holds_the_debt(resv, monkeypatch):
    """10s bursts after a stall the feed never caught up on: each burst lifts
    the cushion over 3s, the payback drains it, and the reservoir runs dry
    before the next. Booked as a new spell, that went on at every burst; 6.10.0
    to 6.12.1 dropped the debt there instead, for the rest of the tune. Now it
    is held, and paid back only out of what the cushion can spare: nothing
    here, so the reservoir stops running dry, until the debt expires."""
    rate = 1_000_000
    clock, content, pacer = content_pacer(resv, monkeypatch, rate, rate)
    content.lead = 2.0
    starve(clock, pacer, 5.0)                                         # owed, nothing to pay from
    content.run(pacer, 0.1)
    content.lead = 0.0
    bursts(clock, content, pacer, 2)
    log = log_text(resv)
    assert log.count("payback: release") == 2
    assert "behind again while paying back, reservoir dry" in log
    assert pacer.held and pacer.owed > 5.0
    owed, paid = pacer.owed, pacer.paid_total
    bursts(clock, content, pacer, 50)
    assert pacer.paid_total == paid                                   # nothing to spare: nothing paid back,
    assert log_text(resv).count("payback: release") == 2              # so the reservoir runs dry no more
    assert pacer.owed == owed
    assert "dropped" not in log_text(resv)
    bursts(clock, content, pacer, 10)                                 # 600s after the last spell
    assert pacer.owed == 0.0 and not pacer.held
    assert log_text(resv).count("still owed 600s after the release fell behind; the cushion never had") == 1
    # The next spell is paid back from its burst at once again.
    content.lead = 10.0
    starve(clock, pacer, 5.0)
    assert timed(clock, lambda: content.run(pacer, 15.0)) == pytest.approx(10.0, abs=0.05)
    assert pacer.owed == 0.0


def test_falling_behind_with_data_waiting_while_paying_back_drops_the_debt(resv, monkeypatch):
    """The same bursts, but the release never waits on an empty reservoir: the
    time goes on writes that block, a downstream that takes no more than
    realtime. Paying back into it is pointless, and held, the debt was booked
    again every few seconds: it is dropped, as before 6.12.2."""
    rate = 1_000_000
    clock, content, pacer = content_pacer(resv, monkeypatch, rate, rate)
    content.lead = 2.0
    starve(clock, pacer, 5.0)
    content.run(pacer, 0.1)
    content.lead = 0.0
    bursts(clock, content, pacer, 20, starved=False)
    log = log_text(resv)
    assert log.count("payback: release") == 1
    assert log.count("while paying back, with data waiting (a write blocked)") == 1
    assert pacer.owed == 0.0 and not pacer.held


def test_a_held_debt_is_paid_back_once_the_cushion_can_spare_it(resv, monkeypatch):
    """Discussion #46 (sm0keb0x, 6.11.0): 2.0s owed and 1.97s of it paid back
    out of the cushion, then the next gap ran the reservoir dry for 2.2s. All
    2.2s were dropped, and the player stayed that far behind for the 12
    minutes left with the cushion at 4-12s. Now the debt is held, and paid
    back out of what the cushion has spared for SPARE_WINDOW_S."""
    rate = 1_000_000
    clock, content, pacer = content_pacer(resv, monkeypatch, rate, rate)
    start, released = clock.now, content.released
    content.lead = 6.0
    starve(clock, pacer, 3.0)
    content.run(pacer, 5.4)                                           # 1.8s of the 3s paid back
    assert pacer.owed == pytest.approx(1.2, abs=0.05)
    content.lead = 0.1                                                # the last of the cushion
    content.run(pacer, 0.1)
    starve(clock, pacer, 2.5)
    content.lead = 6.0                                                # a burst
    content.run(pacer, 0.1)
    assert pacer.held
    assert "behind again while paying back, reservoir dry" in log_text(resv)
    owed = pacer.owed
    assert owed == pytest.approx(1.2 + 2.5, abs=0.05)
    wait = resv.SPARE_WINDOW_S - 5.0
    assert timed(clock, lambda: content.run(pacer, wait)) == pytest.approx(wait, abs=0.05)
    assert pacer.owed == owed                                         # the dry spell is in the window
    content.run(pacer, 30.0)
    assert pacer.owed == 0.0 and not pacer.held
    assert clock.now - start == pytest.approx(content.released - released, abs=0.05)
    assert "dropped" not in log_text(resv)


def test_a_spell_that_ends_in_a_burst_is_not_a_fall_behind_while_paying_back(resv, monkeypatch):
    """Nothing paid back from a cushion under the gate, then a second spell
    whose burst lifts the cushion over it. The slice that ended the spell was
    counted as paying back before the fall behind was booked, so both spells
    were dropped as a fall behind while paying back (6.10.0 to 6.12.1)."""
    rate = 1_000_000
    clock, content, pacer = content_pacer(resv, monkeypatch, rate, rate)
    content.lead = 2.0
    starve(clock, pacer, 3.0)
    content.run(pacer, 1.0)
    assert pacer.owed == pytest.approx(3.0, abs=0.05) and pacer.paid == 0.0
    starve(clock, pacer, 4.0)
    content.lead = 10.0
    content.run(pacer, 0.012)
    assert pacer.owed == pytest.approx(7.0, abs=0.05)
    assert not pacer.held and "dropped" not in log_text(resv)


def test_a_dry_spell_after_a_payback_is_paid_back_at_once(resv, monkeypatch):
    """Only a fall behind while paying back holds the debt. A spell soon after
    a debt was paid off is paid back from its burst at once, as since 6.10.0:
    two outages a minute apart both come back to the player, though on a feed
    with gaps that come as regularly it means a dry spell at each gap."""
    rate = 1_000_000
    clock, content, pacer = content_pacer(resv, monkeypatch, rate, rate)
    content.lead = 6.0
    starve(clock, pacer, 2.5)
    content.run(pacer, 10.0)
    assert pacer.owed == 0.0
    content.lead = 0.1
    content.run(pacer, 0.1)
    starve(clock, pacer, 2.5)
    content.lead = 6.0
    assert timed(clock, lambda: content.run(pacer, 7.5)) == pytest.approx(5.0, abs=0.05)
    assert pacer.owed == 0.0 and not pacer.held


def hold(clock, content, pacer):
    """sm0keb0x's sequence: a spell, part of it paid back, then the next gap
    runs the reservoir dry while paying back: the debt is held."""
    content.lead = 6.0
    starve(clock, pacer, 3.0)
    content.run(pacer, 5.4)
    content.lead = 0.1
    content.run(pacer, 0.1)
    starve(clock, pacer, 2.5)
    content.lead = 6.0
    content.run(pacer, 0.1)
    assert pacer.held


def test_a_held_debt_is_not_paid_back_from_a_byte_estimate(resv, monkeypatch):
    """Without a PCR cushion there is no telling how low it went: the payback
    stops, and starts again only once the PCR has been back a whole window."""
    rate = 1_000_000
    clock, content, pacer = content_pacer(resv, monkeypatch, rate, rate)
    hold(clock, content, pacer)
    held = pacer.owed
    while pacer.owed > held - 0.5:                                    # paying back out of spare
        content.run(pacer, 0.1)
    level = content.level
    content.level = lambda: level()._replace(cush_pcr=None)          # cush= is now a byte estimate
    owed = pacer.owed
    assert timed(clock, lambda: content.run(pacer, 200.0)) == pytest.approx(200.0, abs=0.05)
    assert pacer.owed == owed
    content.level = level
    content.run(pacer, resv.SPARE_WINDOW_S - 5.0)
    assert pacer.owed == owed
    content.run(pacer, 30.0)
    assert pacer.owed == 0.0


def test_waits_that_keep_up_with_the_content_are_not_a_dry_reservoir(resv, monkeypatch):
    """A feed at realtime with no cushion: the release waits for every slice,
    and those waits are what the content takes to arrive. A fall behind while
    paying back that is a blocked write still drops the debt."""
    rate = 1_000_000
    clock, content, pacer = content_pacer(resv, monkeypatch, rate, rate)
    content.lead = 6.0
    starve(clock, pacer, 3.0)
    content.run(pacer, 1.5)                                           # paying back
    clock.now += 1.5                                                  # a write blocks: under the line
    content.run(pacer, 0.012)
    content.lead = 0.0
    slice_s = resv.PACE_SLICE / rate
    for _ in range(5000):                                             # 60s, each slice waited for
        content.released += slice_s
        starve(clock, pacer, slice_s)
        pacer.pace(resv.PACE_SLICE, content.level())
    assert -2.0 < pacer.debt < -1.0
    clock.now += 0.7                                                  # a write blocks again
    content.run(pacer, 0.012)
    assert "while paying back, with data waiting (a write blocked)" in log_text(resv)
    assert pacer.owed == 0.0 and not pacer.held


def test_a_dry_spell_caught_up_on_does_not_make_a_later_blocked_write_dry(resv, monkeypatch):
    """A fall behind counts its waits from the last time the release was on
    its pace, not from the last time it was booked."""
    rate = 1_000_000
    clock, content, pacer = content_pacer(resv, monkeypatch, rate, rate)
    content.lead = 6.0
    starve(clock, pacer, 3.0)
    content.run(pacer, 1.5)                                           # paying back
    starve(clock, pacer, 1.5)                                         # under the line: caught up at once
    content.run(pacer, 3.0)
    assert pacer.debt >= 0.0
    clock.now += 2.5                                                  # a write blocks
    content.run(pacer, 0.012)
    assert "while paying back, with data waiting (a write blocked)" in log_text(resv)
    assert pacer.owed == 0.0 and not pacer.held


def test_the_spare_counts_a_slice_after_a_wait_as_no_cushion(resv):
    """A flush empties the reservoir at once: no low slice comes before the
    wait. Nothing is spare until a whole window has passed, and without the
    PCR the window starts over."""
    pacer = resv.Pacer(resv.TsParser(), resv.Reservoir(threading.Event()))
    t = 1000.0
    for i in range(130):
        pacer.track_spare(t + i, 6.0, False)
        assert pacer.spare(t + i) == (0.0 if i < resv.SPARE_WINDOW_S - 1 else pytest.approx(6.0))
    pacer.track_spare(t + 130, 6.0, True)
    for i in range(131, 249):
        pacer.track_spare(t + i, 6.0, False)
        assert pacer.spare(t + i) == 0.0
    for i in range(252, 260):
        pacer.track_spare(t + i, 6.0, False)
    assert pacer.spare(t + 259) == pytest.approx(6.0)
    pacer.track_spare(t + 260, None, False)
    pacer.track_spare(t + 261, 6.0, False)
    assert pacer.spare(t + 261) == 0.0


def test_a_held_debt_keeps_two_reads_of_cushion_on_a_slow_channel(resv, monkeypatch):
    """At 1 Mbps a read is 0.77s: the cushion dips that far between two reads
    however healthy the channel."""
    rate = 1_000_000
    clock, content, pacer = content_pacer(resv, monkeypatch, rate, rate)
    assert 2 * pacer.parser.chunk_s() > resv.SPARE_MARGIN_S + 0.3    # no byte rate yet: RATE_FLOOR
    hold(clock, content, pacer)
    owed = pacer.owed
    content.lead = resv.SPARE_MARGIN_S + 0.3                          # the lowest it goes, for a window
    content.run(pacer, resv.SPARE_WINDOW_S + 5.0)
    content.lead = 5.0
    content.run(pacer, 10.0)
    assert pacer.owed == owed


def test_the_spare_window_keeps_one_low_a_second(resv, monkeypatch):
    rate = 4_000_000                                                  # 32 Mbps: ~330 slices a second
    clock, content, pacer = content_pacer(resv, monkeypatch, rate, rate)
    for i in range(300):
        content.lead = 5.0 + i % 7
        content.run(pacer, 1.0)
    assert len(pacer.lows) <= resv.SPARE_WINDOW_S + 2


def test_no_floor_under_one_while_the_player_is_owed(tmp_path, monkeypatch):
    resv = load(tmp_path, RESV_FLOOR="0.97")
    rate = 1_000_000
    clock, content, pacer = content_pacer(resv, monkeypatch, rate, rate)
    content.lead = 2.0
    content.run(pacer, resv.GRACE_S)
    assert timed(clock, lambda: content.run(pacer, 10.0)) == pytest.approx(10.0 / 0.97, abs=0.05)
    clock.now += 5.0
    assert timed(clock, lambda: content.run(pacer, 30.0)) == pytest.approx(30.0, abs=0.05)
    assert pacer.owed == pytest.approx(5.0, abs=0.05)


def test_nothing_is_paid_back_from_a_cushion_under_the_gate(resv, monkeypatch):
    """A provider back at realtime with no catch-up burst leaves nothing to pay
    from: the cushion is not drained under PAYBACK_MIN_CUSHION_S, and the debt
    waits for a cushion to pay it from."""
    rate = 1_000_000
    clock, content, pacer = content_pacer(resv, monkeypatch, rate, rate)
    content.lead = resv.PAYBACK_MIN_CUSHION_S
    clock.now += 5.0
    assert timed(clock, lambda: content.run(pacer, 30.0)) == pytest.approx(30.0, abs=0.05)
    assert pacer.owed == pytest.approx(5.0, abs=0.02)
    content.lead = 10.0                                               # a burst came
    assert timed(clock, lambda: content.run(pacer, 15.0)) == pytest.approx(10.0, abs=0.05)
    assert pacer.owed == 0.0


def test_a_correction_does_not_add_to_what_is_owed(resv, monkeypatch):
    """Past the last PCR mark a slice is charged its byte-rate time. When the
    next mark says that was too much, the charge is negative: the release gets
    the time back at once, and the debt to the player stays as it was."""
    rate = 1_000_000
    clock, content, pacer = content_pacer(resv, monkeypatch, rate, rate)
    clock.now += 5.0
    content.run(pacer, 1.0)
    owed, paid = pacer.owed, pacer.paid
    pacer.mark += 0.3                                                 # 0.3s of byte-rate charges too many
    content.run(pacer, 0.012)
    assert pacer.owed == owed and pacer.paid == paid
    assert pacer.debt == pytest.approx(-(0.3 - resv.PACE_SLICE / rate) / resv.PAYBACK_FACTOR, abs=0.02)


def test_the_payback_is_capped(resv, monkeypatch):
    rate = 1_000_000
    clock, content, pacer = content_pacer(resv, monkeypatch, rate, rate)
    clock.now += 40.0
    assert timed(clock, lambda: content.run(pacer, 60.0)) == pytest.approx(60.0 - resv.PAYBACK_MAX_S, abs=0.05)
    assert pacer.owed == 0.0


def test_what_cannot_be_paid_back_is_dropped(resv, monkeypatch):
    rate = 1_000_000
    clock, content, pacer = content_pacer(resv, monkeypatch, rate, rate)
    content.lead = 2.0
    clock.now += 5.0
    content.run(pacer, resv.PAYBACK_EXPIRE_S - 1.0)
    assert pacer.owed == pytest.approx(5.0, abs=0.02)
    content.run(pacer, 2.0)
    assert pacer.owed == 0.0
    assert "payback: dropped 5.0s still owed 120s after" in log_text(resv)
    content.lead = 10.0
    assert timed(clock, lambda: content.run(pacer, 30.0)) == pytest.approx(30.0, abs=0.05)


@pytest.mark.parametrize("gap", [0.0, 3.0])
def test_a_slow_head_start_is_not_owed_but_a_gap_after_it_is(resv, monkeypatch, gap):
    """The head start goes out as fast as it comes in. How long that took is
    not time the release fell behind; before 6.10.0 the first paced slice saw
    all of it as such, harmless only while anything over 2s was written off."""
    rate = 1_000_000
    clock = FakeClock(0.0)
    monkeypatch.setattr(resv, "time", clock)
    content = Content(resv, rate, rate)
    pacer = resv.Pacer(content.parser, resv.Reservoir(threading.Event()))
    while content.released < resv.HEADSTART_S + Content.MARK_S:     # trickles in over 4s
        content.released += resv.PACE_SLICE / rate
        clock.now += 0.8 * resv.PACE_SLICE / rate
        pacer.pace(resv.PACE_SLICE, content.level())
    assert clock.now - 1000.0 == pytest.approx(0.8 * (resv.HEADSTART_S + Content.MARK_S), abs=0.02)
    clock.now += gap
    assert timed(clock, lambda: content.run(pacer, 20.0)) == pytest.approx(20.0 - gap, abs=0.05)
    assert pacer.behind() < 0.01


def test_payback_overrides_a_floor_under_one_and_the_floor_holds_outside_it(tmp_path, monkeypatch):
    resv = load(tmp_path, RESV_FLOOR="0.97")
    rate = 1_000_000
    clock, content, pacer = content_pacer(resv, monkeypatch, rate, rate)
    content.lead = 15.0                                               # under the target: the floor applies
    content.run(pacer, resv.GRACE_S)                                  # past the grace
    assert timed(clock, lambda: content.run(pacer, 30.0)) == pytest.approx(30.0 / 0.97, abs=0.05)
    clock.now += 5.0
    assert timed(clock, lambda: content.run(pacer, 15.0)) == pytest.approx(10.0, abs=0.05)
    assert pacer.owed == 0.0
    assert timed(clock, lambda: content.run(pacer, 30.0)) == pytest.approx(30.0 / 0.97, abs=0.05)
