# reservoarr — Dispatcharr delay-buffer dev pipeline.
#
# Quick start:
#   just venv       # create .venv with dev deps
#   just fixture    # generate the fixtures/*.ts the tests use (~20s)
#   just test       # unit tests (fast, no ffmpeg)
#   just e2e        # synthetic end-to-end (needs ffmpeg + fixture)
#   just all        # lint + unit + e2e

set shell := ["bash", "-cu"]

# Path to Python in the local venv (created by `just venv`).
py := ".venv/bin/python3"
pip := ".venv/bin/pip"
pytest := ".venv/bin/pytest"
ruff := ".venv/bin/ruff"

# Locate ffmpeg/ffprobe (homebrew on macOS, apt on Linux/CI).
ffmpeg_bin := `command -v ffmpeg || true`
ffprobe_bin := `command -v ffprobe || true`

default: all

# Create local dev venv with pytest + ruff.
venv:
    @test -d .venv || python3 -m venv .venv
    @{{pip}} install --quiet --upgrade pip
    @{{pip}} install --quiet --editable '.[dev]'
    @echo "venv ready: $({{py}} --version)"

# Sanity-check the script compiles.
syntax:
    @{{py}} -m py_compile reservoarr.py
    @{{py}} -m py_compile tools/cdn_sim.py
    @{{py}} -m py_compile tools/parsecheck.py
    @{{py}} -m py_compile tools/make_corrupt_ts.py
    @{{py}} -m py_compile tools/make_pcr_move_ts.py
    @echo "syntax OK"

# Assert pyproject.toml, plugin/plugin.json, plugin/plugin.py all carry the
# same version string, and CHANGELOG.md has a matching ## [X.Y.Z] section
# (auto-tag.yml uses it as the tag body). The plugin's upgrade gate
# (plugin.py: packaged > local) only fires if plugin.py's `version` was
# bumped — drift breaks the install path for users upgrading the zip.
# Earned by the 6.2.0/6.2.1 drift.
version-check:
    @{{py}} tools/check_versions.py

# Bump the release version across pyproject.toml + plugin/plugin.json +
# plugin/plugin.py and scaffold a CHANGELOG section, then verify sync.
# Usage: just bump 6.3.3   — then fill in the CHANGELOG prose and open the PR.
bump version:
    @{{py}} tools/bump_version.py {{version}}
    @{{py}} tools/check_versions.py

lint: venv syntax version-check
    @{{ruff}} check .

# Generate the deterministic synthetic TS fixture (180s, ~54MB, H.264 + AC3, with PCR)
# the VBR one (145s, ~50MB, 3 -> 1 -> 3 Mbps) and the large-keyframe one (120s, ~27MB).
# Provider-independent — CI uses this, not a captured stream.
fixture:
    @test -n "{{ffmpeg_bin}}" || (echo "ERROR: ffmpeg not found in PATH"; exit 1)
    @mkdir -p fixtures
    @bash tools/make_synth_ts.sh fixtures/synth.ts
    @bash tools/make_vbr_ts.sh fixtures/vbr.ts
    @bash tools/make_keyframe_ts.sh fixtures/keyframes.ts

# Unit tests only (no ffmpeg, no subprocesses).
test: venv
    @{{pytest}} tests/unit -v

# End-to-end tests (ffmpeg + cdn_sim subprocess). Generates fixture if missing.
# Runs in parallel (pytest-xdist) — each test takes ~75s wall-clock at the
# simulated CDN rate; parallel keeps total time to one slowest test.
e2e: venv fixture
    @test -n "{{ffmpeg_bin}}" || (echo "ERROR: ffmpeg not found in PATH"; exit 1)
    @RESV_FFMPEG_BIN="{{ffmpeg_bin}}" FFPROBE_BIN="{{ffprobe_bin}}" {{pytest}} tests/e2e -v -m e2e -n auto

all: lint test e2e
    @echo "all green"

# Clean transient artifacts (keeps .venv).
clean:
    @rm -rf fixtures/*.ts fixtures/*.log .pytest_cache .ruff_cache
    @find . -name __pycache__ -type d -exec rm -rf {} + 2>/dev/null || true
    @echo "cleaned"
