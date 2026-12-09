"""6.12.0: the PCR clock follows the PCR to another PID.

The parser locked onto the first PID that carried a PCR and never looked
again. A channel that moved its PCR to another PID mid-connection (a new PMT
after an encoder restart, say) stopped the clock: no more marks, the release
paced on a stale byte rate, the cushion read 0 and `drift` fell a second per
second. Now the clock moves once when a change in the PMT names the new PID,
or when its own PID has been silent for 3 of its own steps (2s at least) while
another ran a clock. Nothing makes it go back and forth.
"""
from __future__ import annotations

import pytest

PMT_PID = 0x1000


def packet(pid, pcr=None, payload=b"", pusi=False, cc=0):
    if pcr is None:
        body = payload + b"\xff" * (184 - len(payload))
        return bytes([0x47, (0x40 if pusi else 0) | pid >> 8, pid & 0xFF, 0x10 | cc & 0xF]) + body
    base = round(pcr * 90000)
    field = bytes([0x10, base >> 25 & 0xFF, base >> 17 & 0xFF, base >> 9 & 0xFF, base >> 1 & 0xFF,
                   (base & 1) << 7 | 0x7E, 0x00])
    return bytes([0x47, pid >> 8, pid & 0xFF, 0x20 | cc & 0xF, len(field)]) + field + b"\xff" * (183 - len(field))


def pat(*programs):
    entries = b"".join(bytes([n >> 8, n & 0xFF, 0xE0 | pid >> 8, pid & 0xFF]) for n, pid in programs or [(1, PMT_PID)])
    section = bytes([0x00, 0xB0, 9 + len(entries), 0, 1, 0xC1, 0, 0]) + entries + b"\0\0\0\0"
    return packet(0, payload=b"\x00" + section, pusi=True)


def pmt(pcr_pid, video=0x100, audio=0x101, program=1):
    streams = bytes([0x1B, 0xE0 | video >> 8, video & 0xFF, 0xF0, 0, 0x0F, 0xE0 | audio >> 8, audio & 0xFF, 0xF0, 0])
    body = bytes([program >> 8, program & 0xFF, 0xC1, 0, 0, 0xE0 | pcr_pid >> 8, pcr_pid & 0xFF, 0xF0, 0x00]) + streams
    section = bytes([0x02, 0xB0, len(body) + 4]) + body + b"\0\0\0\0"
    return packet(PMT_PID, payload=b"\x00" + section, pusi=True)


def clock(pid, start, end, step=0.04, filler=4):
    """PCRs on `pid` from start to end, `filler` payload packets between them."""
    out = []
    for k in range(round((end - start) / step)):
        out.append(packet(pid, round(start + k * step, 4)))
        out.extend(packet(pid + 1, cc=n) for n in range(filler))
    return b"".join(out)


@pytest.fixture
def feed(resv):
    p = resv.TsParser()

    def go(*parts):
        for part in parts:
            for i in range(0, len(part), 188 * 64):
                p.feed(part[i:i + 188 * 64])
        return p
    return go


@pytest.fixture
def moves(tmp_path):
    def count():
        log = tmp_path / "delaybuf.log"
        return log.read_text().count("pcr clock: moving") if log.exists() else 0
    return count


def interleaved(*clocks):
    """Packets of several PCR streams merged in PCR order: [(pid, start, end, step)]."""
    events = []
    for pid, start, end, step in clocks:
        events += [(round(start + k * step, 4), pid) for k in range(round((end - start) / step))]
    return b"".join(packet(pid, t) for t, pid in sorted(events))


def test_a_pid_the_pmt_names_takes_the_clock_at_its_first_pcr(feed, moves, tmp_path):
    p = feed(pat(), pmt(0x100), clock(0x100, 10.0, 14.0))
    assert p.pcr_pid == 0x100
    cum = p.cum_pcr
    p = feed(pmt(0x200), pmt(0x200), clock(0x200, 14.0, 18.0))           # a change counts on its second section
    assert p.pcr_pid == 0x200
    assert moves() == 1
    # The seam counts nothing; every step after it counts.
    assert p.cum_pcr == pytest.approx(cum + 4.0 - 0.04, abs=0.01)
    assert "pcr clock: moving from PID 0x100 to 0x200 (the PMT names it now)" in (tmp_path / "delaybuf.log").read_text()


def test_a_move_the_pmt_does_not_announce_is_followed_after_two_seconds(feed, tmp_path):
    p = feed(pat(), pmt(0x100), clock(0x100, 10.0, 14.0))
    cum = p.cum_pcr
    p = feed(clock(0x200, 14.0, 15.96))
    assert p.pcr_pid == 0x100, "moved before the old PID had been silent 2s"
    assert p.cum_pcr == cum
    p = feed(clock(0x200, 15.96, 20.0))
    assert p.pcr_pid == 0x200
    # The 2s it took are not counted; the clock runs again from the move.
    assert p.cum_pcr == pytest.approx(cum + 20.0 - 16.0 - 0.04, abs=0.05)
    assert "(no PCR on 0x100 for 2.0s)" in (tmp_path / "delaybuf.log").read_text()


def test_the_release_is_paced_again_after_the_move(feed):
    p = feed(pat(), pmt(0x100), clock(0x100, 10.0, 14.0))
    stuck = p.cush_marks[-1][0]
    p = feed(clock(0x200, 14.0, 20.0))
    at, _, pace_s = p.cush_marks[-1]
    assert at > stuck and pace_s is not None


def test_two_pids_that_both_carry_a_pcr_keep_the_first(feed, moves):
    p = feed(pat(), pmt(0x100), interleaved((0x100, 10.0, 18.0, 0.04), (0x200, 10.0, 18.0, 0.04)))
    assert p.pcr_pid == 0x100
    assert moves() == 0


def test_a_pid_that_sends_garbage_pcrs_moves_nothing(feed, moves):
    garbage = b"".join(packet(0x200, (k * 37.3) % 1000) for k in range(200))
    p = feed(pat(), pmt(0x100), clock(0x100, 10.0, 12.0), garbage, clock(0x100, 12.0, 14.0))
    assert p.pcr_pid == 0x100
    assert moves() == 0


def test_a_forward_jump_on_another_pid_is_no_silence(feed, moves):
    """The other PID's PCR jumping 5s ahead once must not read as 5s without
    a PCR on the clock's own PID, which kept sending."""
    jump = packet(0x200, 10.0) + packet(0x200, 10.02) + packet(0x200, 10.04) + packet(0x200, 15.04)
    p = feed(pat(), pmt(0x100), clock(0x100, 9.0, 10.0), jump, clock(0x100, 10.0, 12.0))
    assert p.pcr_pid == 0x100
    assert moves() == 0


def test_a_channel_with_sparse_pcrs_is_not_left_for_a_denser_pid(feed, moves):
    """Where the clock's PCRs are 2.5s apart, 2.46s of another PID's PCRs
    between two of them is not silence: the bar is 3 of the usual steps."""
    alone = b"".join(packet(0x100, 10.0 + 2.5 * k) for k in range(3))          # the usual step is known
    shared = b"".join(packet(0x100, 15.0 + 2.5 * k) + clock(0x200, 15.0 + 2.5 * k, 17.5 + 2.5 * k, filler=0)
                      for k in range(8))
    p = feed(pat(), pmt(0x100), alone, shared)
    assert p.pcr_pid == 0x100
    assert moves() == 0


def test_a_pmt_without_a_pcr_pid_names_none(feed):
    p = feed(pat(), pmt(0x1FFF))
    assert p.pmt_pcr_pid is None



def test_a_sparse_pcr_the_pmt_names_and_a_dense_one_do_not_take_turns(feed, moves):
    """Both from the first packet: the PMT names 0x100, with a PCR every 2.5s,
    and 0x200 has one every 40ms. Going back to the PMT's PID at each of its
    PCRs ran the release ~19% fast. The clock settles, and keeps time."""
    p = feed(pat(), pmt(0x100), interleaved((0x100, 10.0, 70.0, 2.5), (0x200, 10.0, 70.0, 0.04)))
    assert moves() <= 2
    assert p.pcr_pid == 0x200
    assert p.cum_pcr > 55.0


def test_another_programs_pmt_on_the_same_pid_is_not_ours(feed, moves):
    """An MPTS can carry every program's PMT on one PID. Program 2's naming its
    own PCR PID moved the clock at every PMT."""
    pmts = b"".join(pmt(0x100) + pmt(0x200, video=0x200, audio=0x201, program=2) for _ in range(20))
    both = interleaved((0x100, 10.0, 14.0, 0.04), (0x200, 10.0, 14.0, 0.04))
    p = feed(pat((1, PMT_PID), (2, PMT_PID)), pmts[:len(pmts) // 2], both, pmts[len(pmts) // 2:])
    assert p.pcr_pid == 0x100
    assert p.pmt_pcr_pid == 0x100
    assert p.video.pid == 0x100
    assert moves() == 0


def test_the_pmt_kept_for_a_keyframe_start_is_our_programs(feed):
    """RESV_START_AT_KEYFRAME writes the last whole PMT ahead of the keyframe:
    on an MPTS sharing one PMT PID that could be another program's."""
    ours, theirs = pmt(0x100), pmt(0x200, video=0x200, audio=0x201, program=2)
    p = feed(pat((1, PMT_PID), (2, PMT_PID)), ours, theirs)
    assert p.tables[PMT_PID] == ours


def test_a_single_programs_pmt_counts_whatever_its_number(feed):
    """A PMT may carry another program_number than its PAT entry; ffmpeg plays
    it, and the hole counters and RESV_START_AT_KEYFRAME need its PIDs."""
    p = feed(pat(), pmt(0x100, program=2), pmt(0x100, program=2))
    assert (p.video.pid, p.audio.pid, p.pmt_pcr_pid) == (0x100, 0x101, 0x100)


def test_a_pmt_that_keeps_naming_one_pid_then_the_other_moves_nothing(feed, moves):
    """Two muxers' PMTs, or an injected one, taking turns: a change counts only
    once two sections in a row carry it."""
    both = interleaved((0x100, 10.0, 20.0, 0.04), (0x101, 10.0, 20.0, 0.04))
    turns = b"".join(pmt(0x100 + k % 2) for k in range(100))
    mixed = b"".join(both[i:i + 188 * 20] + turns[k * 188:(k + 1) * 188]
                     for k, i in enumerate(range(0, len(both), 188 * 20)))
    feed(pat(), pmt(0x100), pmt(0x100), mixed)
    assert moves() == 0


def test_a_stray_pcr_on_the_pid_the_pmt_still_names_does_not_pull_the_clock_back(feed, moves):
    """After a move the PMT never announced, the PMT still names the old PID;
    one packet there with a PCR flag (a corrupt one, say) is no move."""
    p = feed(pat(), pmt(0x100), pmt(0x100), clock(0x100, 10.0, 14.0), clock(0x200, 14.0, 17.0), pmt(0x100))
    assert p.pcr_pid == 0x200
    p = feed(packet(0x100, 333.0), clock(0x200, 17.0, 19.0), pmt(0x100))
    assert p.pcr_pid == 0x200
    assert moves() == 1


def test_a_clock_pid_that_only_sends_garbage_is_left_for_a_running_clock(feed, moves):
    """Rejected PCRs on the clock's own PID don't count as it being alive."""
    garbage = [packet(0x100, 10.0 + (k * 37.3) % 1000) for k in range(100)]
    running = [packet(0x200, round(10.0 + k * 0.04, 4)) for k in range(100)]
    p = feed(pat(), pmt(0x1FFF), packet(0x100, 10.0), b"".join(g + r for g, r in zip(garbage, running, strict=True)))
    assert p.pcr_pid == 0x200
    assert moves() == 1
