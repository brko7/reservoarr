# Telemetry

`{RESV_LOG_DIR}/delaybuf.log` (self-rotates at 10 MB, keeps one `.1`; checked at stream start and every ~512 log lines while running). One stats line every 15s per active stream — also while the reservoir is empty (6.4.0; before, an outage that drained it went silent) — plus lifecycle events.

## Stats line

```
2026-06-14T10:03:33+0200 [500004175] cushion=27s(pcr) buf=15.5MB out=4.66Mbps in=4.96Mbps crate=4.80Mbps in_total=1843MB reconnects=0 ccerr=0 pcrrej=0 disc=0 sync=0 pcr_back=0 vholes=0% aholes=0% dry=0.0s maxgap=0.2s owed=0.0s
```

| Field | Meaning |
|---|---|
| `cushion=Ns(pcr)` | Seconds of media buffered ahead of the player. `(pcr)` = measured off the PCR clock (good); `(byte)` = fallback while PCR is unlocked. |
| `buf=…MB` | Reservoir size in bytes. |
| `out=…Mbps` | Output byte rate to ffmpeg. |
| `in=…Mbps` | Byte rate ingested from upstream. It is also the pacing reference while PCR is unlocked, so a replay dropped by `RESV_REPLAY_SKIP` is not counted. |
| `crate=…Mbps` | PCR-derived content rate: the bytes per second of content over the last ~90s of content. The pacer charges each slice its byte-rate time at this rate and trues it up to the content time it carries at every PCR (6.6.0; before, it paced on this rate alone). A steady slide over 90s with `vholes=0%` is the channel's own bitrate changing, not the feed slowing down. |
| `in_total=…MB` | Lifetime bytes ingested. Bytes dropped by `RESV_REPLAY_SKIP`, and the partial packets dropped at a connection seam, are not counted. |
| `reconnects=N` | Upstream reconnects this session. |
| `ccerr/pcrrej/disc/sync` | TS continuity-counter errors / rejected PCR samples (garbage timestamps) / spec-legal discontinuities / sync losses. Healthy = flat zero. |
| `pcr_back=N` | Backward PCR jumps > 0.5s (CDN overlap-replay signal — provider re-served N seconds of content). Each event also emits a `pcr backward jump: -Xs (last=… cur=…)` log line. Log-only; pacing is unchanged. Healthy = flat zero. |
| `vholes=N%` `aholes=N%` | Share of the window's content that the video, and the sound, is missing: for each the gaps longer than 0.5s between consecutive timestamps (DTS for video when present, else PTS), over the span those timestamps cover since the previous line. The PIDs come from the PAT and PMT (audio: MPEG audio, AAC, AC-3, E-AC-3, or private data with an AC-3, E-AC-3 or AAC descriptor). A track that sends nothing in the window while the other one covers at least 5s of content reads `100`; a shorter sliver, as around a reconnect, does not count. The PAT and PMT are put back together when a section spans packets, sections not yet current are ignored, and a track that a complete PMT no longer lists is dropped; a PES header split over two packets is read whole. A reconnect seam, a discontinuity flag (on the PCR PID or either track, it excuses the next timestamp of both tracks) and a jump of 10s or more are not counted. A source that arrives at full rate but drops whole segments shows up here and nowhere else: `in` matches `crate` because the PCR jumps with the content. Measured on the input, so `RESV_AUDIO_FILL_GAPS` does not hide it. Healthy = flat zero; `0` also while a track has no timestamps yet. |
| `dry=…s` | 6.7.0: how long the reservoir sat empty in this window, with the release having nothing to send. Only spells of at least 0.5s and over twice one read's time at the channel's bitrate count (see `maxgap`), since a channel with no cushion is empty between two reads however healthy it is. Healthy = `0.0s`. |
| `maxgap=…s` | 6.7.0: the longest wait between two upstream reads in this window. A wait still going is reported at its length so far, so one long gap shows in several lines, growing. Reconnects fall inside it. Each read returns once it has 94KB, so the healthy value is about one read's time: 0.2s at 4 Mbps, 0.75s at 1 Mbps. |
| `owed=…s` | 6.10.0: seconds the release is behind its own pace and still owes the player, when the line is written. It falls behind while the reservoir is dry (`dry`) and while a write to ffmpeg blocks (a stalled host or downstream). Up to 2s behind goes out as fast as data comes in. Further behind, all of it is paid back at 1.5× the content rate, only while the cushion is above 3s and 15s of it at most; what is still owed 120s after the release last fell behind is dropped, and so is the debt when the release falls more than 2s behind again while paying it back (the `payback:` lines below). Before 6.10.0 anything over 2s was written off: the provider's catch-up burst refilled the cushion instead, and the player, and with it Dispatcharr's Buffer Budget, stayed that far behind for good ([discussion #46](https://github.com/brko7/reservoarr/discussions/46)). A dry spell still going is counted once the release resumes. Healthy = `0.0s`, or a few tenths on a channel with almost no cushion; after a `dry` spell, back to it within a line or two when the provider sends its backlog. Staying above 0 means it came back without one. |

To place a freeze the player showed: find its time on the same stream. `dry` or `maxgap` above their healthy values in that window means delivery from upstream; both flat means the release or something downstream. The 15s `out`, `in` and `crate` averages cannot show a sub-second hole.

## Lifecycle events

Same file, free-form lines:

| Event | When |
|---|---|
| `upstream connected edge=<host>` | Each successful upstream HTTP connect. Includes the CDN edge `host[:port]` so you can correlate problems with a specific edge; any `user:password@` in the URL is left out (6.4.0). |
| `upstream EOF` | Upstream closed the connection cleanly. Not logged when a forced reconnect cut the connection. |
| `upstream connection ended: dropped AB before its first TS packet and BB of an unfinished last packet` | 6.4.0: the connection started (A) or ended (B) mid-packet. Those bytes are kept out of the reservoir, so the writes to ffmpeg stay on the 188-byte grid across the seam. File only. Seen on every reconnect means the edge cuts connections mid-packet; harmless either way. |
| `upstream connection: no TS sync in its first NKB; passing it on unaligned` | The connection's first chunk holds no MPEG-TS at all; it goes to ffmpeg as before 6.4.0, padded with `0xFF` to the next packet boundary when the connection ends, and ffmpeg's own error follows. Set `RESV_REJECT_MP4=1` if it is a provider's MP4 clip. |
| `upstream error <type>: <msg>; retry in Ns` | Upstream read/connect failed; exponential backoff active. |
| `upstream down and reservoir dry (no data Ns); exiting so Dispatcharr can reconnect or fail over` | 6.7.0: everything this process had was released and nothing has arrived for `RESV_DRY_EXIT_S`. Dispatcharr retries the same URL at once, then moves on to the next stream. |
| `upstream down and reservoir dry (no data Ns); staying, at most one exit per stream URL every 31 min (last exit Ns ago)` | 6.7.0: the same condition, but this URL already had its exit, or `marker not writable` in the brackets when `RESV_LOG_DIR` cannot hold the marker. The process keeps retrying, and Dispatcharr's health monitor acts after 20-25s. Once per outage. |
| `payback: release Xs behind its pace (reservoir dry or a write blocked); Ys owed, paid back at 1.5x from the cushion above 3s` | 6.10.0: the release fell more than 2s behind, and Y seconds are now owed to the player (at most 15), paid back as the `owed` field describes. With `dry=0.0s` on the stats line of that window, the release itself stalled (a write to ffmpeg that blocked, or the host): look there before the provider. On a channel under ~800 kbps `dry` leaves out spells this short, so check `maxgap` too. |
| `payback: dropped Xs; the release fell Ys behind again while paying back` | 6.10.0: the reservoir ran dry, or a write blocked, while a debt was being paid back. On a feed that arrives in bursts with no cushion between them, the payback drains each burst and runs the reservoir dry before the next; it is not booked again, so this happens once. A second stall in the middle of a payback is given up the same way. |
| `payback: dropped Xs still owed 120s after the release fell behind; not enough cushion above 3s to pay it from` | 6.10.0: the provider came back without a catch-up burst, or with too small a one, and the cushion stayed at or near 3s, so the X seconds are given up. By then the player has rebuffered, or Dispatcharr has acted. |
| `output timestamps start on the wall clock (offset Xs)` | 6.7.0, once per process with no `RESV_TS_CHANNEL`: `RESV_TS_WALLCLOCK` is on, and this is the offset handed to ffmpeg. |
| `upstream stalled (no data Ns) - reconnecting, buffer kept` | #4 watchdog: no byte has arrived from upstream for `RESV_STALL_S`; reconnect WITHOUT flushing. Since 6.4.0 a silent connection is cut at once; before, the reconnect waited for the 30s socket timeout. A connect that hangs before the first byte still waits out urlopen's 30s. A replay being dropped by `RESV_REPLAY_SKIP` counts as arriving, so a slow replay never trips it; a full reservoir (`RESV_MAX_BYTES`, reading paused on purpose) is not a stall. |
| `corrupt-loop detected in stream (dts=N x3) - forcing upstream reconnect + buffer flush` | ffmpeg-stderr-side detector: same `dts` reported 3× in 120s. |
| `TS corruption detected (...)` | #5 ingest-side detector, ARMED (`RESV_TS_RECONNECT=1`). |
| `would-fire: TS corruption detected (...)` | #5 ingest-side detector, log-only (`RESV_TS_RECONNECT=0` — default). |
| `decode monitor on (log-only)` | `RESV_DECODE_MONITOR=1`: the analyzer ffmpeg started for this tune. File only. `decode monitor: analyzer did not start (...); off for this tune` if it could not. |
| `would-fire: decoded picture corruption (N bursts in Xs; last: <decoder line>; reconnects=N ccerr=N sync=N); RESV_DECODE_MONITOR is log-only` | `RESV_DECODE_MONITOR=1`: the decoded copy of the released video hit 3 error bursts within 60s. The counts are the totals for the tune, as on the stats line. A reconnect seam or a flush breaks the decode too: `reconnects`/`ccerr`/`sync` that moved since the previous stats line point there; all flat with `in` at full rate means the damage is inside the picture, not in the TS. File only. |
| `decode monitor: N decoder error lines this window` | `RESV_DECODE_MONITOR=1`: right after a stats line whose window had any, the raw count of decoder error lines, including the ones the would-fire rule ignores (tune-in grace, after a drop). The evidence to check a threshold against. File only. |
| `decode monitor: analyzer exited on its own (rc=N; last: <line>); off for this tune` | `RESV_DECODE_MONITOR=1`: the analyzer ffmpeg ended mid-tune, e.g. `Stream map '0:v:0' matches no streams` on a channel with no video. The copy stops; the stream is not affected. File only. |
| `decode monitor: errors=N would-fire=N dropped=N` | `RESV_DECODE_MONITOR=1`, on exit: decoder error lines counted, would-fire lines, and copy chunks dropped because the analyzer fell behind (a steady count means the host is short of CPU for it). Chunks after the analyzer exited are not counted as dropped. File only. |
| `pcr backward jump: -Xs (last=A cur=B)` | Upstream PCR went backward by more than 0.5s — usually a CDN serving overlapping content. Log-only signal; pacing unchanged. The corresponding telemetry-line counter is `pcr_back=N`. With `RESV_REPLAY_SKIP=1` a replay after a plain reconnect is dropped before the parser sees it, so it no longer shows up here. |
| `ts timeline: channel <id> starts at Xs (output offset Ys)` | `RESV_TS_CHANNEL` set: the absolute point the output timeline resumes from, and the 33-bit offset handed to ffmpeg. Consecutive processes of one channel should show X a few seconds past where the previous one ended. |
| `ts timeline: ignored N output PTS more than 30s ahead of the wall clock` | On exit, `RESV_TS_CHANNEL` set: N PES timestamps landed too far ahead of the expected position to be real and were left out of the saved timeline. Occasional ones are corrupt headers; a steady count means the output timeline itself runs ahead. |
| `replay after reconnect: skipped Xs (YMB) already delivered` | `RESV_REPLAY_SKIP=1`: the new connection started X seconds behind where the old one ended; those Y MB were dropped up to the last PCR before the seam, and the stream resumes on the first packet past it. |
| `replay after reconnect: <reason>; passing through` | `RESV_REPLAY_SKIP=1`, but the seam could not be placed, so everything held since the reconnect is released, as with `=0`. `<reason>` is one of `Ns back is beyond RESV_REPLAY_MAX_S`, `discontinuity flag`, `PCR not advancing through the replay`, `lost TS sync`, `no TS sync within the hold limit`, `no PCR within the hold limit`, `replay does not fit in the reservoir`, `reservoir running low`, `connection ended before the seam`. A connection that lands ahead of the seam passes through without a line. |
| `flushed reservoir after corrupt-loop reconnect` | Confirms the buffer was emptied (poisoned content discarded). Emitted after any flush-requesting reconnect — the corrupt-loop detector or an armed #5 firing. |
| `ffmpeg: <line>` | ffmpeg's stderr, relayed line-by-line (this is what the `grep -v "ffmpeg:"` recipes strip). |
| `stream consumer gone (<Type>); shutting down` | Dispatcharr closed our stdout (viewer stopped the channel); clean exit follows. |
| `prefill done: NMB in Ns, releasing stream to ffmpeg` | Once-per-stream startup line. |
| `starting at the first video keyframe: dropped NMB ahead of it, Ns into the tune` | `RESV_START_AT_KEYFRAME=1`, once per process: the release starts at the first keyframe, behind the last PAT and PMT; N MB that came before it were dropped. |
| `no video keyframe Ns into the tune; releasing from the start` | `RESV_START_AT_KEYFRAME=1`, but no video packet with `random_access_indicator` and an SPS arrived 6s into the tune (or the fetcher ended first): the release starts where the prefill ends, as with the tunable off. |
| `no data before the fetcher gave up (Ns); exiting without ffmpeg` | `RESV_GIVEUP_TRIES` fired before any byte arrived: the process ends here, without the prefill wait and without ffmpeg, so Dispatcharr counts the failed attempt at once. |
| `upstream sent an MP4 file, not a live TS; counted as an attempt without data` | `RESV_REJECT_MP4=1` and the edge answered with an MP4 file: nothing was ingested from this connection. With `RESV_GIVEUP_TRIES` set, `giving up` follows. |
| `upstream sent an HLS playlist, not a live TS; counted as an attempt without data` (or `an HTML page` / `an XML document`) | Always on (6.3.9): the edge answered with something ffmpeg can never play as live TS — typically the stream URL is an `.m3u8` playlist or the edge returned an error page. Nothing was ingested; the backoff keeps growing. With `RESV_GIVEUP_TRIES` set, `giving up` follows. For an HLS playlist the line adds `(reservoarr needs a raw MPEG-TS URL, see README)`. |
| `ffmpeg exited on its own (rc=N); shutting down` | 6.4.0: ffmpeg ended without being asked to (OOM kill, crash, or its output pipe closed under it); the process ends so Dispatcharr can retry or fail over. `rc=-9` is a SIGKILL. Before, with the reservoir empty, nothing noticed and the channel sat on dead air. |
| `stream wrapper exit (ffmpeg rc=N)` | Final line on shutdown. |

## What healthy looks like

After the first ~60s of a stream:

- `cushion=` should reach `~25–30s(pcr)` and hold there, on a CDN that front-loads that much plus the 5s headstart; one that front-loads less leaves it lower (README, "Cushion never reaches the target"). `(byte)` is OK during the first 15s; if it stays `(byte)` for minutes the PCR clock never locked — check `pcrrej`.
- `out=` ≈ `crate=` on average over several minutes while the cushion is at or under the target. Since 6.6.0 `out` follows the content, so on a channel whose bitrate varies a single line can sit well over or under `crate`: over while the bitrate runs above its 90s average, under while it runs below. On a constant-bitrate channel they match within a percent or two. Over several minutes, `out` higher than `crate` means the controller is bleeding the cushion (transient OK after reconnect; sustained = misconfigured), and `out` held a few percent under means the player is fed below realtime to bank cushion, which a client with a small live buffer shows as stutters: ~3% with `RESV_FLOOR=0.97` since 6.5.0, and 3–5% on every release before it while the cushion was under the target after the first 45s (the 0.97 floor plus the pacer's lost oversleep). Releases before 6.6.0 also fed a channel below realtime while its bitrate ran above the average, with `out` matching `crate`: there, a cushion that falls to 0 while `crate` slides over 90s is followed by the player starving when the bitrate comes back.
- `owed=0.0s`. After a window with `dry` above 0 it can show the seconds being paid back, at `out` up to 1.5× `crate`, gone within a line or two (6.10.0).
- `ccerr`, `pcrrej`, `disc`, `sync`, `pcr_back` flat at 0. Any non-zero is a corruption signal worth investigating. `pcr_back` specifically points at CDN overlap-replay (some edges send the same N seconds twice); the player perceives this as a "rewind".
- `reconnects=0` for the first hour or so unless your provider is one of the unreliable ones; an occasional reconnect is fine, a reconnect every few minutes is not.

## Reading the log in production

```bash
# Last 60 lines, ffmpeg noise stripped:
tail -60 /data/scripts/logs/delaybuf.log | grep -v "ffmpeg:"

# Live stats for the active stream:
tail -F /data/scripts/logs/delaybuf.log | grep "cushion="
```

For ops-level smoke-testing through a running Dispatcharr instance, see `tools/smoke_channel.sh`.
