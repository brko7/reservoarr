"""Pacing on real packets: the TsParser, Reservoir and Pacer as Stream.pump()
wires them, on a fake clock, over a TS built frame by frame. What the release
gains or loses here is its own doing: no network, no scheduler.

From 6.6.0 to 6.10.0 the content time of a stretch between two PCRs was held to
1/4..4x its byte-rate time, and what that cut off was never given back. A
keyframe is many times the size of the frames around it, so a channel with
large ones went out 1-5% slow, out of the player's buffer (discussion #46)."""
from __future__ import annotations

import bisect
import itertools
import time
from collections import deque
from pathlib import Path

import pytest

from .test_ts_parser import _ts_packet

FRAME_S = 0.04
FILLER = _ts_packet(pid=0x101)


class Clock:
    """Stands in for the time module."""

    def __init__(self):
        self.now = 1000.0
        self.longest = 0.0

    def monotonic(self):
        return self.now

    def sleep(self, s):
        self.now += s
        self.longest = max(self.longest, s)

    def __getattr__(self, name):                                      # strftime for log()
        return getattr(time, name)


class Channel:
    """A TS with one PCR at the head of every 40ms frame. `sizes`: packets per
    frame. `pcrs`: frame -> the PCR seconds it carries instead of its own, None
    for no PCR at all. `position()` is the true content time either way."""

    def __init__(self, sizes, pcrs=None):
        pcrs = pcrs or {}
        out = []
        for k, size in enumerate(sizes):
            t = pcrs.get(k, k * FRAME_S)
            out.append(FILLER if t is None else
                       _ts_packet(pid=0x100, cc=k & 0xF, adaptation=True, pcr_base=round((10 + t) * 90000)))
            out.append(FILLER * (size - 1))
        self.data = b"".join(out)
        self.starts = [188 * n for n in itertools.accumulate(sizes, initial=0)]
        self.seconds = len(sizes) * FRAME_S

    def position(self, offset):
        k = min(bisect.bisect_right(self.starts, offset), len(self.starts) - 1) - 1
        return FRAME_S * (k + (offset - self.starts[k]) / (self.starts[k + 1] - self.starts[k]))


class Release:
    """Releases a Channel slice by slice, with `ahead_s` of content fetched past
    the release. `lead`: (content s, its lead over realtime) after every slice."""

    def __init__(self, resv, monkeypatch, channel, ahead_s=10.0, parse_late=False):
        self.resv, self.channel, self.ahead_s, self.parse_late = resv, channel, ahead_s, parse_late
        self.clock = Clock()
        monkeypatch.setattr(resv, "time", self.clock)
        self.stream = resv.Stream(resv.URL, resv.UA)
        self.fetched = self.released = 0
        self.unparsed = []
        self.lead = []
        self.fetch()
        self.pacer = resv.Pacer(self.stream.parser, self.stream.reservoir)

    def fetch(self):
        ch = self.channel
        while self.fetched < len(ch.data) and ch.position(self.fetched) < ch.position(self.released) + self.ahead_s:
            piece = ch.data[self.fetched:self.fetched + self.resv.CHUNK]
            self.fetched += len(piece)
            self.stream.reservoir.put(piece)
            self.unparsed.append(piece)
            if not self.parse_late:
                self.parse()

    def parse(self):
        while self.unparsed:
            self.stream.parser.feed(self.unparsed.pop(0))

    def step(self):
        d, self.released = self.stream.reservoir.take(0)
        level = self.pacer.measure(self.released)
        self.parse()
        self.pacer.pace(len(d), level)
        content = self.channel.position(self.released)
        self.lead.append((content, content - self.clock.now))

    def run(self, until_s=None):
        until_s = self.channel.seconds - self.ahead_s - 1.0 if until_s is None else until_s
        while self.channel.position(self.released) < until_s:
            self.fetch()
            self.step()
        return self

    def swing(self, since_s=15.0):
        """Lowest and highest lead after `since_s`, against the lead there."""
        leads = [x for t, x in self.lead if t >= since_s]
        return min(leads) - leads[0], max(leads) - leads[0]


def gop(keyframe, others, frames):
    """`frames` long: a keyframe of that many packets, then frames of `others`."""
    return [keyframe] + [others] * (frames - 1)


CHANNELS = {
    "keyframe over 4x its share": gop(1500, 100, 50) * 40,            # 11.7x, 0.47s of bytes
    "keyframe over 1s of bytes": gop(2400, 30, 250) * 8,              # 2.4s of bytes at 1.5 Mbps
    "frames under a quarter of theirs": ([1000] + [40] * 4) * 320,    # 0.17x
}


@pytest.mark.parametrize("sizes", CHANNELS.values(), ids=CHANNELS.keys())
def test_every_frame_goes_out_in_the_time_it_plays_for(resv, monkeypatch, sizes):
    """The lead neither drifts nor dips on a keyframe. On 6.10.0 it ends 2.1s
    and 12.4s down, and 7.3s up, after 54s, 54s and 38s."""
    release = Release(resv, monkeypatch, Channel(sizes)).run()
    low, high = release.swing()
    assert low > -0.1 and high < 0.1
    assert release.pacer.drift() == pytest.approx(0.0, abs=0.15)


def test_the_drift_field_shows_a_release_that_runs_slow(resv, monkeypatch):
    """It is measured, not read off the pacer's own books: on 6.10.0 those said
    the release was on time."""
    release = Release(resv, monkeypatch, Channel([100] * 1500)).run(20.0)
    assert release.pacer.drift() == pytest.approx(0.0, abs=0.1)
    pace, clock = release.pacer.pace, release.clock

    def slow(n, level):                                               # 5% over what it thinks it charges
        before = clock.now
        pace(n, level)
        late = 0.05 * (clock.now - before)
        clock.now += late
        release.pacer.last += late

    release.pacer.pace = slow
    release.run(40.0)
    assert release.pacer.behind() < 0.1
    assert release.pacer.drift() == pytest.approx(-1.0, abs=0.15)


def test_the_drift_counts_a_dry_spell_until_it_is_paid_back(resv, monkeypatch):
    release = Release(resv, monkeypatch, Channel([100] * 1500)).run(20.0)
    release.clock.now += 5.0
    assert release.pacer.drift() == pytest.approx(-5.0, abs=0.1)      # still dry: the seconds show at once
    release.run(26.0)
    assert release.pacer.drift() == pytest.approx(-3.0, abs=0.1)      # 6s at 1.5x
    release.run(40.0)
    assert release.pacer.drift() == pytest.approx(0.0, abs=0.1)


def test_flushed_content_is_not_released_content(resv, monkeypatch):
    """Neither charged nor in the drift: the player never got it."""
    release = Release(resv, monkeypatch, Channel([100] * 1500)).run(20.0)
    release.clock.longest = 0.0
    start = release.clock.now
    release.stream.reservoir.flush()                                  # ~10s of content
    release.released = release.fetched
    before = release.channel.position(release.released)
    release.run(40.0)
    assert release.clock.longest < 0.06
    assert release.clock.now - start == pytest.approx(40.0 - before, abs=0.1)
    assert release.pacer.drift() == pytest.approx(0.0, abs=0.1)


def test_the_head_start_is_not_drift(resv, monkeypatch):
    release = Release(resv, monkeypatch, Channel([100] * 1500)).run(resv.HEADSTART_S + 1.0)
    assert release.clock.now - 1000.0 == pytest.approx(1.0, abs=0.1)
    assert release.pacer.drift() == pytest.approx(0.0, abs=0.1)


def test_the_drift_starts_where_the_content_can_be_measured(resv, monkeypatch):
    """No PCR for the first 20s: what went out before it is in neither clock."""
    release = Release(resv, monkeypatch, Channel([100] * 1500, {k: None for k in range(500)}))
    release.clock.now += 20.0
    release.stream.reservoir.in_rate = lambda: 100 * 188 / FRAME_S
    release.run(40.0)
    assert release.pacer.drift() == pytest.approx(0.0, abs=0.1)


def test_the_drift_without_a_head_start(resv, monkeypatch):
    monkeypatch.setattr(resv, "HEADSTART_S", 0.0)
    """A start at a keyframe 4s in: measurable, and paced, from the first slice."""
    release = Release(resv, monkeypatch, Channel([100] * 1500))
    keyframe = release.channel.starts[100]
    release.stream.reservoir.skip_to(keyframe)
    release.pacer.start_s = release.stream.parser.released_pcr(keyframe)
    release.run(20.0)
    assert release.pacer.drift() == pytest.approx(0.0, abs=0.1)
    release.clock.now += 5.0
    assert release.pacer.drift() == pytest.approx(-5.0, abs=0.1)


@pytest.mark.parametrize("jump, gained", [(1.0, 0.75), (5.0, 0.0), (9.9, 0.0)])
def test_a_garbage_pcr_jump_costs_a_fraction_of_a_second(resv, monkeypatch, jump, gained):
    """A forward jump under 10s passes the parser's plausibility window. Slept
    on, it would freeze the output for the whole jump: the -re failure that
    invariant #1 exists for. It costs 0.25s, and the second or so of rejects
    until the chain re-anchors goes out at the byte rate. After a jump so short
    that the real clock passes it before that, they go out faster than they play."""
    k = 750                                                           # 30s in
    release = Release(resv, monkeypatch, Channel([100] * 1500, {k: k * FRAME_S + jump})).run(20.0)
    release.clock.longest = 0.0
    release.run()
    low, high = release.swing()
    assert release.stream.parser.pcr_rejects > 0
    assert -0.3 < low < -0.2 and high < gained + 0.05
    assert release.clock.longest < 0.3


@pytest.mark.parametrize("at_s", [7, 13])
def test_a_garbage_pcr_early_in_a_tune_costs_no_more(resv, monkeypatch, at_s):
    """9.5s of garbage in 7s of content more than halves the content rate. The
    rejects after it are charged at the rate from before it."""
    sizes = [100] * 3 * 25 * 40
    pcrs = {k: k * FRAME_S if k % 2 == 0 else None for k in range(len(sizes))}   # 80ms apart: 2s of rejects
    k = at_s * 25 // 2 * 2
    pcrs[k] += 9.5
    release = Release(resv, monkeypatch, Channel(sizes, pcrs), ahead_s=7.0).run(40.0)
    low, high = release.swing(since_s=5.5)
    assert release.stream.parser.pcr_rejects == 26
    assert -0.3 < low < -0.2 and high < 0.05


@pytest.mark.parametrize("every", [13, 25, 50])
def test_sparse_pcrs_on_a_varying_bitrate_are_followed(resv, monkeypatch, every):
    """PCRs 0.5s, 1s and 2s apart, against the 0.1s the spec allows, on a bitrate
    that swings by 35%. A step is bounded by its bytes or by the usual step: by its
    bytes alone every light one was cut, and the release ran fast and emptied the
    cushion."""
    sizes = [size for k in range(50) for size in [135 if k % 2 else 65] * every]
    pcrs = {k: None for k in range(len(sizes)) if k % every}
    release = Release(resv, monkeypatch, Channel(sizes, pcrs)).run()
    low, high = release.swing()
    assert low > -0.1 and high < 0.1


def test_a_garbage_pcr_after_a_run_of_rejects_costs_a_quarter_second(resv, monkeypatch):
    """25 rejects, ~1s of content on which the clock does not move, then one
    garbage sample that is accepted: 6.6.0 was first written to charge 4x all
    those bytes there, a ~3s sleep."""
    k = 750
    pcrs = {k + j: k * FRAME_S - 100.0 - j for j in range(25)} | {k + 25: k * FRAME_S + 9.0}
    release = Release(resv, monkeypatch, Channel([100] * 1500, pcrs)).run(20.0)
    release.clock.longest = 0.0
    release.run(31.1)                                                 # just past it
    low, high = release.swing()
    assert -0.3 < low < -0.2 and high < 0.05
    assert release.clock.longest < 0.3


LOST = {"stuck": lambda k: 750 * FRAME_S, "missing": lambda k: None}


@pytest.mark.parametrize("ahead_s", [10.0, 0.5])
@pytest.mark.parametrize("seconds", [5, 15])
@pytest.mark.parametrize("pcr", LOST.values(), ids=LOST.keys())
def test_without_a_pcr_the_release_keeps_the_byte_rate(resv, monkeypatch, pcr, seconds, ahead_s):
    """A stuck or missing PCR does not let the stream out unpaced, and nothing
    bursts or freezes when it comes back: not with the next mark in the
    reservoir already, nor with the release past the last mark. After 15s the
    jump is out of the plausibility window, and the chain re-anchors."""
    pcrs = {k: pcr(k) for k in range(751, 750 + 25 * seconds)}
    release = Release(resv, monkeypatch, Channel([100] * 2000, pcrs), ahead_s=ahead_s).run(20.0)
    release.clock.longest = 0.0
    release.run()
    low, high = release.swing()
    assert low > -0.1 and high < 0.1
    assert release.clock.longest < 0.1


def test_a_hole_in_the_content_is_not_slept_on(resv, monkeypatch):
    """3s of content missing upstream: the PCR steps over it."""
    pcrs = {k: k * FRAME_S + 3.0 for k in range(750, 1500)}
    release = Release(resv, monkeypatch, Channel([100] * 1500, pcrs)).run()
    low, high = release.swing()
    assert -0.3 < low < -0.2 and high < 0.1
    assert release.pacer.drift() == pytest.approx(3.0 - 0.25, abs=0.1)   # the timestamps the player got ran ahead


def test_a_reconnect_seam_goes_out_at_the_byte_rate(resv, monkeypatch):
    """The first PCR of a connection has nothing to step from."""
    release = Release(resv, monkeypatch, Channel([100] * 1500)).run(20.0)
    release.stream.parser.on_reconnect()
    release.run()
    low, high = release.swing()
    assert low > -0.05 and high < 0.05


def test_the_release_may_run_ahead_of_the_parser(resv, monkeypatch):
    """Upstream.ingest() puts a piece in the reservoir before the parser sees
    it. With no cushion the release is past the last mark at every piece: it
    charges the byte rate and settles up at the next mark, both ways."""
    sizes = gop(700, 100, 50) * 40
    release = Release(resv, monkeypatch, Channel(sizes), ahead_s=0.05, parse_late=True)
    positions = []
    pace = release.pacer.pace
    release.pacer.pace = lambda n, level: (positions.append(level.pace_s), pace(n, level))
    release.run()
    paced = positions[len(positions) // 2:]
    assert None in paced and any(p is not None for p in paced)
    low, high = release.swing()
    assert low > -0.1 and high < 0.1                                  # 6.10.0: 0.8s down


def test_the_stats_line_signs_the_drift(resv, stream):
    level = resv.Pacer(stream.parser, stream.reservoir).measure(0)
    for drift in (-1.26, -0.04, 0.0, 2.0):
        stream.report(level, 0.0, 0.0, drift)
    lines = Path(resv.LOG_FILE).read_text().splitlines()
    assert [line.rsplit(" ", 1)[1] for line in lines] == ["drift=-1.3s", "drift=+0.0s", "drift=+0.0s", "drift=+2.0s"]


def test_a_mark_that_lands_behind_the_release_is_not_extrapolated(resv):
    """The fetcher appends marks while the pacer reads them, and the release can
    be past the next one: pieces reach the reservoir before the parser. A mark
    that came in between two of those reads was run on to the release, 0.04s for
    4 packets becoming 0.6s for a slice."""
    p = resv.TsParser()
    ch = Channel([100] * 100 + [4] * 100)
    late = ch.starts[101]
    p.feed(ch.data[:late])
    released = late + resv.PACE_SLICE

    class Marks(deque):
        def __len__(self):
            n = super().__len__()
            if n == 1 and p.fed == late:                              # the fetcher runs right after this is read
                p.feed(ch.data[late:])
            return n

    p.cush_marks = Marks(p.cush_marks)
    content, pace = p.positions(released)
    assert content is not None and pace is None
    assert len(p.cush_marks) > 2
    assert p.positions(released)[1] == pytest.approx(p.pace_s - (len(ch.data) - released) / (4 * 188) * FRAME_S, abs=0.05)


def test_a_pcr_that_never_settles_leaves_the_release_on_the_arrival_rate(resv, monkeypatch):
    """A few good PCRs, then nothing but rejects and re-anchors: there is a mark
    but never a content rate, and nothing to price the bytes at each re-anchor
    with. Counted as 0s they went out unpaced, the whole tune."""
    pcrs = {k: -100.0 * k for k in range(5, 3000)}
    release = Release(resv, monkeypatch, Channel([100] * 3000, pcrs))
    release.clock.now += 20.0                                         # past the head start, which the stuck PCR would hold open
    release.stream.reservoir.in_rate = lambda: 100 * 188 / FRAME_S
    release.run(60.0)
    start = release.clock.now
    release.run(100.0)
    assert release.stream.parser.content_rate() is None
    assert release.clock.now - start == pytest.approx(40.0, abs=0.1)
