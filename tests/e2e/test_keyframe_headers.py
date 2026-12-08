"""Invariant #4 through the real ffmpeg: every H.264 frame of the output starts
with its access unit delimiter, and every keyframe carries one SPS and one PPS.
Up to 6.10.3, on a tune where ffmpeg's probe found an SPS, each keyframe opened
with a second SPS/PPS ahead of the delimiter, and iMPlayer dropped frames on that
(discussion #46). RESV_START_AT_KEYFRAME makes sure the probe finds one: started
mid-GOP on this fixture it does not, and the old filter had nothing to add."""
from __future__ import annotations

import re

import pytest

from .harness import run_pipeline

SLICE, IDR, SPS, PPS, AUD, FILLER = 1, 5, 7, 8, 9, 12


def video_frames(path):
    """The NAL unit types of each video PES packet, up to its first slice. Read
    from the TS itself: ffmpeg tools would reorder or add the units under test."""
    data = path.read_bytes()
    frames, vpid = [], None
    for i in range(0, len(data) - 187, 188):
        assert data[i] == 0x47
        if not data[i + 3] & 0x10:
            continue
        pid = (data[i + 1] & 0x1F) << 8 | data[i + 2]
        start = i + 4 + (1 + data[i + 4] if data[i + 3] & 0x20 else 0)
        pusi = data[i + 1] & 0x40
        if vpid is None and pusi and data[start:start + 3] == b"\0\0\1" and data[start + 3] & 0xF0 == 0xE0:
            vpid = pid
        if pid != vpid:
            continue
        if pusi:
            frames.append(bytearray(data[start + 9 + data[start + 8]:i + 188]))
        else:
            frames[-1] += data[start:i + 188]
    out = []
    for frame in frames:
        types = []
        for m in re.finditer(b"\0\0\1(.)", frame, re.S):
            types.append(m.group(1)[0] & 0x1F)
            if types[-1] in (SLICE, IDR):
                break
        out.append(types)
    return out


def sparse_headers(src, dst):
    """src with SPS/PPS on every fourth keyframe only; on the others they become
    filler, in place, since a remux would put them back."""
    data = bytearray(src.read_bytes())
    for k, m in enumerate(re.finditer(b"\0\0\1[\x27\x47\x67].{1,60}?\0\0\1[\x28\x48\x68]", bytes(data), re.S)):
        if k % 4:
            data[m.start() + 3] = data[m.end() - 1] = FILLER
    dst.write_bytes(data)
    return dst


@pytest.mark.e2e
@pytest.mark.parametrize("sparse", [False, True])
def test_every_keyframe_has_one_set_of_headers_behind_the_delimiter(tmp_path, synth_ts, sparse):
    source = sparse_headers(synth_ts, tmp_path / "sparse.ts") if sparse else synth_ts
    run = run_pipeline(tmp_path, source, rate_bps=300_010, duration_s=20,
                       extra_env={"RESV_START_AT_KEYFRAME": "1"})
    frames = video_frames(run.out_ts)[:-1]                            # the last one may be cut off
    keyframes = [f for f in frames if IDR in f]
    assert len(keyframes) >= 5, run.resv_stderr
    assert any(FILLER in f for f in keyframes) == sparse
    assert [f for f in frames if f[:1] != [AUD] or f.count(AUD) != 1] == []
    assert [f for f in keyframes if f.count(SPS) != 1 or f.count(PPS) != 1] == []
