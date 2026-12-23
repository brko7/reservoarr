"""A provider's notice ("channel offline") is a short clip on repeat: a valid TS
that read as corruption. In four months of one install's log every corrupt-loop
reconnect on 6.2.1 and later was such a clip (10s, PCR 10.6 -> 0.7, the same
`Packet corrupt` dts on seven channels). The parser says so, once per tune."""
from __future__ import annotations

import random

import pytest

from .test_ts_parser import _ts_packet

LINE = "upstream is repeating itself"
PCR_STEP_S = 0.1


def video(seconds, seed, start_s=0.7):
    """TS packets with a PCR every 0.1s from start_s; the payload depends on `seed` alone."""
    rng = random.Random(seed)
    out = bytearray()
    for i in range(round(seconds / PCR_STEP_S)):
        out += _ts_packet(pid=0x100, adaptation=True, pcr_base=round((start_s + i * PCR_STEP_S) * 90000))
        for _ in range(4):
            pkt = _ts_packet(pid=0x100, cc=0)
            pkt = bytearray(pkt)
            pkt[4:] = rng.randbytes(184)
            out += pkt
    return bytes(out)


@pytest.fixture
def feed(resv, tmp_path, monkeypatch):
    """feed(data, seconds): put data through one parser while the clock moves on by `seconds`."""
    now = [1000.0]
    monkeypatch.setattr(resv.time, "monotonic", lambda: now[0])
    parser = resv.TsParser()

    def run(data, seconds):
        step = 188 * 50
        for i in range(0, len(data), step):
            parser.feed(data[i:i + step])
            now[0] += seconds * min(step, len(data) - i) / len(data)

    run.parser = parser
    run.log = lambda: (tmp_path / "delaybuf.log").read_text() if (tmp_path / "delaybuf.log").exists() else ""
    return run


def test_a_clip_served_twice_per_connection(feed):
    """The production shape: 10s of video twice, an EOF, and again."""
    clip = video(10, seed=1)
    for _ in range(2):
        feed(clip * 2, 20)
        assert LINE not in feed.log()
        feed.parser.on_reconnect()
    feed(clip * 2, 20)
    assert feed.log().count(LINE) == 1
    assert "5 times in 4" in feed.log()
    for _ in range(5):                                                # once per tune
        feed.parser.on_reconnect()
        feed(clip * 2, 20)
    assert feed.log().count(LINE) == 1


def test_a_clip_looped_inside_one_connection(feed):
    feed(video(10, seed=1) * 6, 60)
    assert feed.log().count(LINE) == 1


def test_a_clip_that_flags_its_own_seam(feed):
    """With the discontinuity_indicator on its first PCR the loop is legal: no pcr_back."""
    clip = bytearray(video(10, seed=1))
    clip[5] |= 0x80
    feed(bytes(clip) * 6, 60)
    assert (feed.parser.pcr_back, feed.parser.pcr_disc) == (0, 5)
    assert feed.log().count(LINE) == 1


def test_a_clip_is_remembered_past_other_restarts(resv, feed):
    """The cap drops the restart seen longest ago, not the one first seen longest ago."""
    p = feed.parser
    for turn in range(3):
        p._restarted(b"clip", 1000.0 + turn * 50)
        for other in range(resv.CLIP_KEEP * 2 // 3):
            p._restarted(b"%d-%d" % (turn, other), 1001.0 + turn * 50)
    assert feed.log().count(LINE) == 1


def test_a_live_channel_that_rewinds_is_not_a_clip(feed):
    """Overlap replay (2026-07-08): 28s sent again every minute, never from the same place."""
    for minute in range(6):
        feed(video(60, seed=minute, start_s=5000 + minute * 32), 60)
    assert feed.parser.pcr_back == 5
    assert LINE not in feed.log()


def test_an_encoder_started_per_connection_is_not_a_clip(feed):
    """An on-demand channel begins at the same PCR every time, with other content."""
    for connection in range(6):
        feed(video(20, seed=connection), 20)
        feed.parser.on_reconnect()
    assert LINE not in feed.log()


def test_quick_reconnects_to_the_same_segment_are_not_a_clip(feed):
    """A live edge starts a new connection at its oldest segment, the same one for ~30s."""
    front = video(8, seed=1)
    for _ in range(12):
        feed(front, 3)                                                # 33s from the first start to the last
        feed.parser.on_reconnect()
    assert LINE not in feed.log()


def test_a_channel_that_loops_an_episode_is_not_a_clip(feed):
    episode = video(130, seed=1)
    for _ in range(5):
        feed(episode, 130)
    assert feed.parser.pcr_back == 4
    assert LINE not in feed.log()


def test_the_restarts_it_remembers_are_capped(resv, feed):
    for connection in range(resv.CLIP_KEEP + 20):
        feed(video(4, seed=connection), 4)
        feed.parser.on_reconnect()
    assert len(feed.parser.restarts) == resv.CLIP_KEEP


def test_one_jump_back_counts_once(feed):
    """Every PCR up to the re-anchor is behind the last one taken, and each was
    counted and logged: 26 lines and pcr_back=26 for one jump."""
    feed(video(30, seed=1, start_s=100), 30)
    feed(video(30, seed=2, start_s=109.9), 30)                        # 20s back
    p = feed.parser
    assert (p.pcr_back, p.pcr_rejects) == (1, 26)
    assert feed.log().count("pcr backward jump") == 1
    feed(video(10, seed=3, start_s=120), 10)
    assert p.pcr_back == 2


def test_a_jump_back_right_after_a_garbage_pcr_still_counts(feed):
    feed(video(10, seed=1, start_s=100), 10)
    feed(_ts_packet(pid=0x100, adaptation=True, pcr_base=90000 * 5000), 0.1)   # far ahead: rejected
    feed(video(10, seed=2, start_s=90), 10)
    assert feed.parser.pcr_back == 1
