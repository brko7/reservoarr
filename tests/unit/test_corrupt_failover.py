"""RESV_CORRUPT_FAILOVER: the decode monitor's would-fire ends the process, and
the processes Dispatcharr starts on the same URL right after exit at once, so
its retries run out and it switches to the next stream."""
from __future__ import annotations

import time

from .test_decode_monitor import FRAME, analyzer, load, log_text, wait_for


def test_off_by_default_and_turns_the_monitor_on(tmp_path):
    resv = load(tmp_path)
    assert resv.CORRUPT_FAILOVER is False
    resv = load(tmp_path, RESV_CORRUPT_FAILOVER="1")
    assert resv.CORRUPT_FAILOVER is True and resv.DECODE_MONITOR is True


def test_first_fire_exits_and_sets_the_marker(tmp_path):
    resv = load(tmp_path, RESV_CORRUPT_FAILOVER="1")
    stream = resv.Stream("http://a.test/1.ts", "ua")
    assert stream.corrupt_failover("3 bursts in 20s") is True
    assert stream.stop.is_set() and stream.failover
    assert resv.marker_age("corrupt", "http://a.test/1.ts", time.time()) < 5
    assert "decoded picture corruption (3 bursts in 20s) - exiting so Dispatcharr can switch" in log_text(tmp_path)
    assert stream.corrupt_failover("again") is True                 # already leaving: no second claim, no log
    assert "not failing over" not in log_text(tmp_path)


def test_one_failover_per_url_per_window(tmp_path):
    resv = load(tmp_path, RESV_CORRUPT_FAILOVER="1")
    assert resv.Stream("http://a.test/1.ts", "ua").corrupt_failover("x") is True
    again = resv.Stream("http://a.test/1.ts", "ua")
    assert again.corrupt_failover("x") is False
    assert not again.stop.is_set()
    assert "not failing over, at most one per stream URL every 31 min (last one 0s ago)" in log_text(tmp_path)
    assert resv.Stream("http://a.test/2.ts", "ua").corrupt_failover("x") is True


def test_unwritable_marker_refuses(tmp_path):
    resv = load(tmp_path, RESV_CORRUPT_FAILOVER="1")
    resv.LOG_DIR = str(tmp_path / "missing")
    stream = resv.Stream("http://a.test/1.ts", "ua")
    assert stream.corrupt_failover("x") is False
    assert not stream.stop.is_set()


def test_hold_covers_the_retries_only(tmp_path):
    resv = load(tmp_path, RESV_CORRUPT_FAILOVER="1")
    url, now = "http://a.test/1.ts", time.time()
    assert resv.corrupt_hold(url, now) is None
    resv.claim_marker("corrupt", url, now, resv.CORRUPT_EVERY_S)
    assert resv.corrupt_hold(url, now + 1) == 1
    assert resv.corrupt_hold(url, now + resv.CORRUPT_HOLD_S) is None
    assert resv.corrupt_hold("http://a.test/2.ts", now + 1) is None


def test_hold_is_ignored_with_the_setting_off(tmp_path):
    on = load(tmp_path, RESV_CORRUPT_FAILOVER="1")
    on.claim_marker("corrupt", "http://a.test/1.ts", time.time(), on.CORRUPT_EVERY_S)
    assert load(tmp_path).corrupt_hold("http://a.test/1.ts", time.time()) is None


def test_run_on_a_held_url_exits_without_fetching(tmp_path):
    resv = load(tmp_path, RESV_CORRUPT_FAILOVER="1")
    resv.claim_marker("corrupt", "http://a.test/1.ts", time.time(), resv.CORRUPT_EVERY_S)
    stream = resv.Stream("http://a.test/1.ts", "ua")
    stream.upstream.run = lambda: (_ for _ in ()).throw(AssertionError("fetched"))
    t0 = time.monotonic()
    stream.run()
    assert time.monotonic() - t0 < 1
    assert "failed over on decoded corruption 0s ago; exiting at once" in log_text(tmp_path)


def test_analyzer_fire_ends_the_stream_instead_of_logging(tmp_path):
    resv = load(tmp_path, RESV_CORRUPT_FAILOVER="1")
    resv.DECODE_BURST_GAP_S = 0.01
    resv.DECODE_CMD = analyzer(
        "import sys, time\n"
        "for _ in range(3):\n"
        f"    sys.stderr.write({FRAME!r}); sys.stderr.flush(); time.sleep(0.1)\n"
        "sys.stdin.buffer.read()\n")
    stream = resv.Stream("http://a.test/1.ts", "ua")
    m = resv.DecodeMonitor(context=lambda: "reconnects=0 ccerr=0 sync=0", on_fire=stream.corrupt_failover)
    m.quiet_until = 0
    assert m.start()
    wait_for(stream.stop.is_set)
    m.close()
    text = log_text(tmp_path)
    assert "decode monitor on (failover armed)" in text
    assert "; reconnects=0 ccerr=0 sync=0) - exiting so Dispatcharr can switch to the next stream" in text
    assert "would-fire: decoded" not in text

