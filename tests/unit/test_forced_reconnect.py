"""What a forced reconnect does to the reservoir, end to end through the fetcher.

The corrupt-loop watcher and the armed #5 detector ask for a reconnect that
flushes: the buffer holds the corrupt bytes, and replaying them is the failure
both exist to stop. The stall watchdog asks for one that keeps it. The request
side is tested in test_reconnect_precedence.py; this is the fetcher acting on it.
"""
from __future__ import annotations

import pytest


def pkt(pid, n):
    return bytes([0x47, pid >> 8 & 0x1F, pid & 0xFF, 0x10 | (n & 0x0F)]) + bytes([n & 0xFF]) * 184


def packets(pid, count):
    return b"".join(pkt(pid, n) for n in range(count))


class Answer:
    def __init__(self, data):
        self._chunks = [data]

    def read(self, _size):
        return self._chunks.pop(0) if self._chunks else b""

    def geturl(self):
        return "http://edge.test/live/stream.ts"

    def close(self):
        pass


@pytest.fixture
def reconnect_once(resv, stream, monkeypatch):
    """One forced reconnect through the real fetcher loop: the reservoir holds
    `stale`, the request is made, and the next connection brings `fresh`."""
    def go(flush, stale, fresh):
        resv.GIVEUP_TRIES = 0
        stream.reservoir.put(stale)
        assert stream.upstream.request_reconnect("t: forced", flush=flush)
        monkeypatch.setattr(resv.urllib.request, "urlopen", lambda *a, **k: Answer(fresh))
        monkeypatch.setattr(resv.time, "sleep", lambda _s: stream.stop.set())
        stream.upstream.run()
        return b"".join(stream.reservoir.chunks)

    return go


def test_a_corrupt_loop_reconnect_empties_the_reservoir_first(resv, stream, reconnect_once, tmp_path):
    stale, fresh = packets(0x100, 20), packets(0x101, 10)
    assert reconnect_once(True, stale, fresh) == fresh
    assert "flushed reservoir after corrupt-loop reconnect" in (tmp_path / "delaybuf.log").read_text()


def test_a_stall_reconnect_keeps_the_reservoir(resv, stream, reconnect_once, tmp_path):
    stale, fresh = packets(0x100, 20), packets(0x101, 10)
    assert reconnect_once(False, stale, fresh) == stale + fresh
    assert "flushed reservoir" not in (tmp_path / "delaybuf.log").read_text()


# ----- the #5 detector, armed and not, through the stats line -----

def two_bad_windows(resv, stream):
    level = resv.Level(None, resv.RATE_FLOOR, None, 0.0)
    for k in (1, 2):
        stream.parser.cc_errors = 10 * k
        stream.reservoir.in_total = 100_000 * k
        stream.report(level, 0.0, 0.0, 0.0)


def test_the_armed_detector_requests_a_flushing_reconnect(resv, stream, tmp_path):
    resv.TS_RECONNECT = True
    two_bad_windows(resv, stream)
    assert stream.upstream.take_request() is True
    log = (tmp_path / "delaybuf.log").read_text()
    assert "TS corruption detected (+10 ccerr/+0 sync this window x2 windows) - forcing upstream reconnect" in log
    assert "would-fire" not in log


def test_the_default_detector_only_logs(resv, stream, tmp_path):
    assert resv.TS_RECONNECT is False
    two_bad_windows(resv, stream)
    assert stream.upstream.take_request() is None
    assert "would-fire: TS corruption detected" in (tmp_path / "delaybuf.log").read_text()


# ----- the corrupt-loop watcher's window -----

def test_a_corrupt_dts_older_than_two_minutes_no_longer_counts(resv, stream, monkeypatch):
    clock = [1000.0]
    monkeypatch.setattr(resv.time, "monotonic", lambda: clock[0])
    up = stream.upstream
    for step in (0.0, 2.0, 119.0):                                    # the first is 121s old at the third
        clock[0] += step
        up.register_corrupt(7)
    assert up.take_request() is None
    clock[0] += 0.5
    up.register_corrupt(7)                                            # the second is 119.5s old: three in 120s
    assert up.take_request() is True
