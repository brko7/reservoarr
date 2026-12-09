"""The Reservoir's arrival rate (the pacing reference before PCR lock) and its
RESV_MAX_BYTES cap."""
from __future__ import annotations

import threading

import pytest


@pytest.fixture
def clock(resv, monkeypatch):
    now = [5000.0]
    monkeypatch.setattr(resv.time, "monotonic", lambda: now[0])
    return now


def arrive(stream, clock, seconds, rate, every=0.5):
    for _ in range(round(seconds / every)):
        clock[0] += every
        stream.reservoir.put(b"\0" * round(rate * every))


# ----- in_rate() -----

def test_no_rate_before_two_arrivals(resv, stream, clock):
    assert stream.reservoir.in_rate() == resv.RATE_FLOOR
    stream.reservoir.put(b"\0" * 1_000_000)
    assert stream.reservoir.in_rate() == resv.RATE_FLOOR


def test_no_rate_from_a_window_under_five_seconds(resv, stream, clock):
    arrive(stream, clock, 5.0, 500_000)                               # 4.5s from the first mark to now
    assert stream.reservoir.in_rate() == resv.RATE_FLOOR


def test_a_steady_arrival_measures_its_rate(resv, stream, clock):
    arrive(stream, clock, 20.0, 500_000)
    # From the first mark to now: the first arrival's own bytes are not in it.
    assert stream.reservoir.in_rate() == pytest.approx(500_000, rel=0.01)


def test_the_window_ends_now_so_a_gap_still_going_lowers_the_rate(resv, stream, clock):
    """Ended at the last arrival, it left a gap in progress out and overstated
    the rate of a bursty feed (the v5 cushion bug)."""
    arrive(stream, clock, 20.0, 500_000)
    clock[0] += 20.0
    assert stream.reservoir.in_rate() == pytest.approx(250_000, rel=0.03)


def test_arrivals_older_than_the_window_are_forgotten(resv, stream, clock):
    arrive(stream, clock, 60.0, 2_000_000)
    arrive(stream, clock, resv.RATE_WINDOW_S + 10, 500_000)
    assert stream.reservoir.in_rate() == pytest.approx(500_000, rel=0.02)


def test_the_rate_never_goes_under_the_floor(resv, stream, clock):
    arrive(stream, clock, 20.0, 10_000)
    assert stream.reservoir.in_rate() == resv.RATE_FLOOR


# ----- RESV_MAX_BYTES -----

@pytest.fixture
def only_a_notify_wakes(stream, monkeypatch):
    """put() polls the cap once a second, so a test that waits 2s for it
    passes with every wake-up gone. At 60s only a notify frees it in time."""
    wait = stream.reservoir.cond.wait
    monkeypatch.setattr(stream.reservoir.cond, "wait", lambda timeout=None: wait(60))


def test_a_full_reservoir_holds_the_fetcher_until_the_pacer_takes(resv, stream, only_a_notify_wakes):
    resv.MAX_BYTES = 3 * resv.PACE_SLICE
    res = stream.reservoir
    res.put(b"a" * resv.MAX_BYTES)
    assert res.full
    t = threading.Thread(target=res.put, args=(b"b" * 188,), daemon=True)
    t.start()
    t.join(0.3)
    assert t.is_alive(), "put() went on into a full reservoir"
    d, _ = res.take(0)
    assert len(d) == resv.PACE_SLICE
    t.join(2)
    assert not t.is_alive(), "taking from the reservoir did not wake the fetcher"
    assert res.bytes == 2 * resv.PACE_SLICE + 188


def test_a_stop_frees_a_fetcher_held_by_a_full_reservoir(resv, stream, only_a_notify_wakes):
    resv.MAX_BYTES = resv.PACE_SLICE
    stream.reservoir.put(b"a" * resv.PACE_SLICE)
    t = threading.Thread(target=stream.reservoir.put, args=(b"b" * 188,), daemon=True)
    t.start()
    t.join(0.3)
    assert t.is_alive()
    stream.shutdown()
    t.join(2)
    assert not t.is_alive()


def test_take_counts_only_the_time_it_waits_on_an_empty_reservoir(resv):
    """The release starved: the pacer tells a dry reservoir from a write that
    blocked by it. An empty reservoir alone is no such sign: on a channel with
    no cushion it is empty between any two reads."""
    reservoir = resv.Reservoir(threading.Event())
    reservoir.put(b"\x47" * 188)
    reservoir.take(timeout=0.5)
    assert reservoir.waited == 0.0                                    # data waiting: no wait
    reservoir.take(timeout=0.05)
    assert 0.04 <= reservoir.waited < 0.5
