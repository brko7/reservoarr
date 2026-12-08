#!/usr/bin/env bash
# Generate the large-keyframe fixture for the e2e suite: 720p25 at ~1.8 Mbps
# with a keyframe every 10s, each ~1.6s of the stream's bytes.
#
# Why: a keyframe is many times the size of the frames around it, and from 6.6.0
# to 6.10.0 the pacer charged it more time than it plays for (discussion #46).
# synth.ts and vbr.ts have ~30KB keyframes, testsrc2 being easy to code, and
# cannot show it; the noise and ipratio are what make these big. Over 1s of bytes
# the old pacer did not correct at all, so they are kept well clear of that: near
# it, what 6.10.0 loses depends on the x264 build. Serve this one with
# `cdn_sim.py --pcr`: at a fixed byte rate its keyframes would arrive late.
#
# Usage: make_keyframe_ts.sh <out.ts>
set -euo pipefail

OUT=${1:?usage: make_keyframe_ts.sh <out.ts>}

ffmpeg -hide_banner -loglevel error -y \
    -fflags +bitexact \
    -f lavfi -i "testsrc2=size=1280x720:rate=25,noise=alls=14" \
    -f lavfi -i "sine=frequency=440:sample_rate=48000" \
    -t 120 \
    -c:v libx264 -preset veryfast -b:v 1500k -maxrate 2000k -bufsize 6000k \
    -x264-params ipratio=2.5 -g 250 -pix_fmt yuv420p \
    -c:a ac3 -b:a 192k -f mpegts "$OUT"

echo "fixture: $OUT  size=$(wc -c <"$OUT" | tr -d ' ')B  120s, a keyframe every 10s"
