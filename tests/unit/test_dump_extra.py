"""RESV_DUMP_EXTRA: the keyframe header filter is opt-in (invariant #4, #46)."""
from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import pytest

RESERVOIR_PATH = Path(__file__).resolve().parent.parent.parent / "reservoarr.py"


@pytest.mark.parametrize("value, on", [(None, False), ("0", False), ("", False), ("1", True)])
def test_filter_is_opt_in_and_applies_to_the_copied_video(tmp_path, monkeypatch, value, on):
    monkeypatch.setenv("RESV_LOG_DIR", str(tmp_path))
    monkeypatch.delenv("RESV_DUMP_EXTRA", raising=False)
    if value is not None:
        monkeypatch.setenv("RESV_DUMP_EXTRA", value)
    monkeypatch.setattr(sys, "argv", ["reservoarr", "http://offline/unit-test"])
    spec = importlib.util.spec_from_file_location("resv_dump_extra", str(RESERVOIR_PATH))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    cmd = mod.FFMPEG_CMD
    after_video = cmd[cmd.index("-c:v"):cmd.index("-c:a")]
    assert after_video == ["-c:v", "copy"] + (["-bsf:v", "dump_extra=freq=keyframe"] if on else [])
    assert cmd.count("-bsf:v") == on
