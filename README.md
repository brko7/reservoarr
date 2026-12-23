# reservoarr

[![ci](https://github.com/brko7/reservoarr/actions/workflows/ci.yml/badge.svg)](https://github.com/brko7/reservoarr/actions/workflows/ci.yml)
[![release](https://img.shields.io/github/v/release/brko7/reservoarr?display_name=tag&sort=semver)](https://github.com/brko7/reservoarr/releases/latest)
[![license: MIT](https://img.shields.io/github/license/brko7/reservoarr)](LICENSE)
[![python: 3.11+](https://img.shields.io/badge/python-3.11+-blue.svg)](https://www.python.org/downloads/)

A delay-buffer **stream profile for [Dispatcharr](https://github.com/Dispatcharr/Dispatcharr)** that absorbs IPTV CDN gaps so Plex Live TV stops dying.

```
upstream HTTP  ──►  RAM reservoir  ──►  paced release  ──►  ffmpeg remux  ──►  Dispatcharr  ──►  Plex
(urllib, eager  (≤256MB,             (sleeps in content     (video copy,
 fetch,          ~30s target          time, off the          audio → AC3/AAC)
 auto-reconnect) cushion)             PCR clock)
```

Plex Live TV's tuner gives up after ~15s of input starvation. IPTV CDNs commonly deliver TS in short bursts with prime-time gaps that exceed this, plus corrupt packets with garbage DTS, mid-stream EOFs, and per-connection corrupt-loops. `reservoarr.py` sits between the CDN and Plex, eagerly drains the upstream into a RAM reservoir, and releases it to ffmpeg in realtime, paced on the stream's own PCR clock — so playback runs ~30s behind live and gaps shorter than the cushion are invisible to Plex.

Single-file, **stdlib-only at runtime** (Python ≥3.11). Spawns ffmpeg as a subprocess. Logs telemetry to a configurable log dir.

## Is this for you?

- You run **Dispatcharr** in front of an IPTV provider whose CDN has prime-time gaps, mid-stream EOFs, or occasional corrupt packets.
- You watch through **Plex Live TV** (or any consumer that gives up after ~15s of silence).
- Symptoms: channels die mid-stream, won't tune on first try, A/V desync after a reconnect, or short black-frame stutters.

If your provider streams cleanly and Plex stays happy, you don't need this.

## Install

### Option 1 — Dispatcharr plugin (recommended)

1. **Install** the plugin: Dispatcharr → Plugins → **Find Plugins** → search `reservoarr` → Install.
2. **Open** the plugin settings (Plugins → reservoarr). If it says "This plugin has no configurable settings", see [Troubleshooting](#troubleshooting).
3. **(Optional)** tick **"Set as default Stream Profile"** if you want every channel to use it without per-channel assignment. Leave off if you only want it on a subset of channels.
4. Click **Generate Stream Profile**. A profile named `reservoarr` appears in Settings → Stream Profiles.
5. **Refresh** the Dispatcharr browser tab (the profile picker is cached client-side).

If you didn't set it as default in step 3, assign it per-channel: Channels → Edit → **Stream Profile** → `reservoarr`.

That's it. Now [tune a channel](#first-channel-tune) to confirm it's working.

> Tuning (cushion size, watchdog thresholds, log directory, audio language, etc.) uses `RESV_*` variables, but **not as container environment variables** — Dispatcharr starts its workers through `su -`, which clears them, so a variable set on the container (Docker, Unraid) is ignored. Put them in a stream profile: command `/usr/bin/env`, parameters `RESV_X=value /data/reservoarr/reservoarr.py {streamUrl} {userAgent}`. Create a separate profile for it; **Generate Stream Profile** resets the one it made. Defaults fit most providers, so override only with evidence. Full steps and the variable list: [docs/TUNABLES.md](docs/TUNABLES.md#where-settings-go).

### Option 2 — Vendored copy + manual Stream Profile

1. Put `reservoarr.py` inside the Dispatcharr container's mounted `/data` volume (e.g. `/data/scripts/reservoarr.py`). Make it executable (`chmod +x`).
2. In Dispatcharr → Settings → Stream Profiles, add:

   | Field | Value |
   |---|---|
   | **Name** | `delay-buffer` |
   | **Command** | `/data/scripts/reservoarr.py` |
   | **Parameters** | `{streamUrl} {userAgent}` |
   | **Active** | yes |

3. Set it as the instance-wide default (Settings → Stream Settings → Default Stream Profile) or per-channel under Channels → Edit → Stream Profile.

Every channel start spawns a fresh process — no container restart needed when you update the script.

### Option 3 — Pinned release via Ansible (for IaC)

The pattern below — `get_url` of a tagged release with a sha256 checksum, Renovate-tracked — keeps deployments reproducible.

```yaml
# defaults/main.yml
# renovate: datasource=github-releases depName=brko7/reservoarr
reservoarr_version: "X.Y.Z"   # latest from the releases page
reservoarr_sha256: <fill from release body>
```

```yaml
# tasks/dispatcharr.yml
- name: Deploy delay-buffer reservoarr script
  ansible.builtin.get_url:
    url: "https://github.com/brko7/reservoarr/releases/download/v{{ reservoarr_version }}/reservoarr.py"
    dest: "{{ appdata_dir }}/dispatcharr/data/scripts/reservoarr.py"
    checksum: "sha256:{{ reservoarr_sha256 }}"
    mode: "0755"
```

The Stream Profile DB row can be created idempotently via Dispatcharr's `manage.py shell`:

```python
from core.models import StreamProfile, CoreSettings
desired = {"command": "/data/scripts/reservoarr.py",
           "parameters": "{streamUrl} {userAgent}", "is_active": True}
p, _ = StreamProfile.objects.get_or_create(name="delay-buffer", defaults=desired)
for k, v in desired.items():
    setattr(p, k, v)
p.save()
CoreSettings._update_group("stream_settings", "Stream Settings",
                          {"default_stream_profile": p.id})
```

## First channel tune

After installing, **start a channel in Plex Live TV** (or your client of choice) and tail the telemetry log:

```bash
# Inside the Dispatcharr container (or on the host, against the bind-mount path):
tail -F /data/scripts/logs/delaybuf.log | grep "cushion="
```

You should see one stats line per active stream every 15 seconds. The shape is:

```
2026-06-21T10:03:33+0000 [500004175] cushion=27s(pcr) buf=15.5MB out=4.66Mbps in=4.96Mbps crate=4.80Mbps in_total=1843MB reconnects=0 ccerr=0 pcrrej=0 disc=0 sync=0 pcr_back=0 vholes=0% aholes=0% dry=0.0s maxgap=0.2s owed=0.0s drift=+0.0s
```

**Healthy after ~60s:**
- `cushion=` reaches `~25–30s(pcr)` and oscillates within ±6s of that, on a CDN that front-loads that much plus the 5s headstart (see [Cushion never reaches the target](#cushion-never-reaches-the-target)). The `(pcr)` suffix means the cushion is measured off the PCR clock (good); `(byte)` is a degraded fallback.
- `ccerr`, `pcrrej`, `disc`, `sync`, `pcr_back` flat at zero.
- `reconnects=0` unless your provider is one of the unreliable ones.
- `out=` ≈ `crate=` on average over several minutes while the cushion is at or under the target; above it `out` runs over while the controller bleeds the surplus. On a channel whose bitrate varies, single lines swing over and under `crate`: `out` follows the content, `crate` is a 90s average. Held 3–5% under for minutes, see [Micro-stutters](#micro-stutters-every-so-often-the-log-looks-healthy).

If something looks off, see [Troubleshooting](#troubleshooting) below. Full telemetry schema in [docs/TELEMETRY.md](docs/TELEMETRY.md).

For end-to-end smoke testing of a specific channel from the command line, see `tools/smoke_channel.sh`.

## Troubleshooting

These are the failure modes real users have hit. Each lists what to check first.

### "This plugin has no configurable settings"

The plugin is enabled but failed to load (older Dispatcharr versions show no Settings button instead). Up to 6.10.1 that happens whenever it can't install `reservoarr.py` in `/data/reservoarr/` ([discussion #69](https://github.com/brko7/reservoarr/discussions/69)). Update: newer versions install it in more cases, and where they can't, the plugin page says what is wrong and how to fix it.

If you can't update, or a newer version shows this too, the reason is in Dispatcharr's log (replace `dispatcharr` with your container's name):

```sh
docker logs dispatcharr 2>&1 | grep -A 30 "Failed to load plugin"
```

1. **`Permission denied` or `Operation not permitted` on `/data/reservoarr`.** The folder or the script may belong to another user. This gives both to the owner of `/data/plugins`, normally the user Dispatcharr runs as. Then reload the plugin.

   ```sh
   docker exec -u root dispatcharr sh -c 'mkdir -p /data/reservoarr && chown -R --reference=/data/plugins /data/reservoarr'
   ```

2. **Still `Operation not permitted` after that.** The storage refuses `chmod` even to the owner: a ZFS dataset with restricted ACLs (TrueNAS), or a network share. Versions after 6.10.1 don't need `chmod`. On older ones only a change on the storage side helps.
3. **Anything else:** open an issue with the traceback.

### "Stream still dies on prime-time gaps"

The cushion is your only protection against starvation gaps. If it's too small for your CDN's worst gaps, the stream still dies — `reservoarr` only buys time, not infinity.

1. Tail the log while the failure happens. Note what `cushion=` was reading just before the death.
2. If cushion was already low (<10s) when the gap hit: **raise `RESV_TARGET_S`** above your observed worst gap. Each +10s of target ≈ +6–8 MB RAM at typical HD bitrates. Bump `RESV_MAX_BYTES` proportionally. A higher target keeps more of what the CDN front-loads; if `cushion=` already sat under the target, see the next entry.
3. If cushion was healthy (~30s) and you saw a single very long gap (>30s): the CDN is broken or rate-limited. Increase target *and* check provider status — no buffer can hide a sustained content stoppage.

### "A provider outage freezes the channel"

Since 6.7.0, once the cushion is gone and nothing has arrived for 5s, the process exits and Dispatcharr acts on it: the same URL once, then after its 8s startup timeout the next stream on the channel. So give channels a backup stream from another provider if you can. In the log: `upstream down and reservoir dry`. No setting to change.

With no backup stream, the next process waits for the provider to come back. A stream URL gets this fast exit once every 31 minutes, because Dispatcharr ends a channel with nowhere to go after three exits; another outage in that time freezes for as long as it lasts, and Dispatcharr's health monitor acts after 20-25s, as before ([docs/TUNABLES.md](docs/TUNABLES.md)).

### "Dispatcharr's Buffer Budget drains and the channel switches, while the log looks healthy"

Dispatcharr 0.35.0 and later have "Advanced stream analysis" (Settings → Proxy, on by default; dev builds before that called it "Experimental ingest buffer detection"). It takes every second the stream falls behind realtime off the channel's Buffer Budget (New Client Buffer, 6s by default), marks the channel buffering after a second at 0, and switches to the next stream after Buffering Timeout.

1. **Before 6.10.0, every dry spell over 2s.** When the provider stalled for longer than the cushion, the reservoir ran dry, and the provider's catch-up burst then refilled the cushion instead of reaching the player. `cushion=` looked healthy again while the player, and the budget, stayed that many seconds behind for good, until the channel switched ([discussion #46](https://github.com/brko7/reservoarr/discussions/46)). Look for `dry=` above `0.0s` on the lines around a drop; the cushion has often refilled by the next line. Update: 6.10.0 pays those seconds back (`owed=` on the stats line, [docs/TELEMETRY.md](docs/TELEMETRY.md)). 6.12.2 also keeps them when the reservoir runs dry again in the middle of paying them back, where 6.10.0 to 6.12.1 gave them up for the rest of the tune.
2. **`RESV_FLOOR` under `1.0`.** The floor feeds the stream below realtime on purpose, which drains the budget: at `0.97`, all 6s in about 200s, and the channel switches with nothing wrong with the stream ([discussion #84](https://github.com/brko7/reservoarr/discussions/84)). Remove it.
3. **6.6.0 to 6.10.0, on channels with large keyframes.** The release ran 1–5% slower than realtime all the time, so the budget trickled down at a steady rate, all 6s in about 10 minutes at 1%, with `dry=0.0s` and `owed=0.0s` on every line and the cushion slowly growing ([discussion #46](https://github.com/brko7/reservoarr/discussions/46)). Update: 6.10.1 releases at realtime whatever the size of the keyframes.
4. If none of these fits, please open an issue with the stats lines around a drop and Dispatcharr's `channel_buffering` event. `drift=` (6.10.1) is the field to look at: if it holds, the time is lost after reservoarr; if it falls steadily, [docs/TELEMETRY.md](docs/TELEMETRY.md) says when that means reservoarr is too slow.

### "Cushion never reaches the target"

`cushion=` plateaus at 5–15s and won't climb. Three common causes:

1. **Source is bitrate-degraded.** Compare `crate=` (PCR content rate) to your channel's nominal rate. If `crate` is well under (e.g. a "5 Mbps" HD channel showing `crate=2 Mbps`), the CDN is throttling and the front-load burst doesn't contain 30s of content. **Nothing to fix in reservoarr; talk to your provider.**
2. **Cushion is stuck on `(byte)` source.** The PCR clock never locked. Check `pcrrej=`; if it's climbing every window, the stream's PCR samples are unparseable. Try `tools/parsecheck.py` on a captured upstream to confirm.
3. **The CDN front-loads less than the target.** Since 6.5.0 reservoarr never feeds the player below realtime (`RESV_FLOOR=1.0`), so the cushion holds what the CDN front-loads, minus the `RESV_HEADSTART_S` (5s) that goes straight to the player, and what its catch-up bursts bring after a gap (after one that ran the reservoir dry, minus what the player is paid back): a CDN that front-loads 10s leaves 5s. **On Dispatcharr 0.35.0 or later leave it at that.** `RESV_FLOOR=0.97` builds the rest by feeding Plex ~3% under realtime until the target is reached, and "Advanced stream analysis" (on by default) switches the channel to its next stream after about 200s of that. On older versions, or with that setting off, the deficit comes out of the client's buffer, so read the next entry first.

### "Micro-stutters every so often, the log looks healthy"

The picture freezes for a moment every so often, the player's own buffer reads near empty, and `delaybuf.log` looks healthy, every error counter at zero. Three causes, all fixed:

- **Before 6.6.0, on every channel whose bitrate varies.** The release ran at `crate`, a 90s average, so content denser than the average reached the player slower than realtime, and lighter content faster. Ordinary swings cost a player a few seconds of buffer at a time; when a drop in bitrate ends, the player gets as little as 40% of realtime for up to a minute. In the log, `crate` slides steadily for 90s with `vholes=0%`, the cushion falls to 0 while it does, and once the bitrate comes back `buf` grows faster than `cushion` while `out` stays near the low `crate` ([discussion #46](https://github.com/brko7/reservoarr/discussions/46)). No setting fixes it: update.
- **From 6.6.0 to 6.10.0, on channels with large keyframes.** Each keyframe was held back longer than it plays for, and the stream ran 1–5% slower than realtime for good: a small player buffer runs empty every few minutes while the cushion slowly grows. No setting fixes it: update to 6.10.1.
- **Fed below realtime to bank cushion.** Compare `out=` with `crate=` over several minutes: if `out` stays 3–5% under `crate` (e.g. `out=8.10Mbps crate=8.47Mbps`), reservoarr is feeding the player slower than realtime to bank cushion, and every second it banks comes out of the player's buffer ([discussion #46](https://github.com/brko7/reservoarr/discussions/46)). Before 6.5.0 it always did this after the first 45s while the cushion was under `RESV_TARGET_S`: a client with a small live buffer (Channels, TiviMate) stutters until the cushion reaches the target, and again after every gap that drains it.

For the last one:

1. On 6.5.0 or later: remove `RESV_FLOOR` from the profile, or set it to `1.0`.
2. On an older release: update, or add `RESV_GRACE_S=inf` to the profile parameters (see [where settings go](docs/TUNABLES.md#where-settings-go)), which keeps the floor at `1.0` for the whole stream. The pacer of those releases still runs 1–4% under realtime, depending on the bitrate (~2% at 8 Mbps); 6.5.0 fixes that too.

Lowering `RESV_TARGET_S` also stops it, but releases everything above the new target at up to 1.15×, so reservoarr keeps only that much.

If none of these fits, check delivery from upstream. Since 6.7.0 the stats line has `dry=` and `maxgap=`: on the window with the freeze, values above healthy mean the data did not arrive; both flat means the release or something downstream ([docs/TELEMETRY.md](docs/TELEMETRY.md)).

### "The player drops frames or judders, the log looks healthy"

Motion is slightly jerky from soon after the start and the player counts dropped frames, while `drift=` stays around `+0.0s`, `dry=` is `0.0s` and the error counters are zero. The same channel is smooth on Dispatcharr's own ffmpeg profile.

Before 6.11.0, on tunes where ffmpeg found the video headers (SPS/PPS) right at the start, reservoarr put an extra copy of them ahead of every keyframe, in a place the H.264 and HEVC standards don't allow. iMPlayer drops frames on that ([discussion #46](https://github.com/brko7/reservoarr/discussions/46)). Update to 6.11.0, and leave `RESV_DUMP_EXTRA` out of the profile. If it still judders, [open an issue](https://github.com/brko7/reservoarr/issues) with the first minute of `delaybuf.log` from that tune and the name of the player.

### "ccerr or sync errors keep climbing"

CC (continuity counter) errors mean the packets don't follow on from each other. Some sources have a low baseline (1–2 per stats window). A steady climb, with `would-fire: TS corruption detected` lines, has three causes, and the lines around it tell them apart:

1. **`upstream is repeating itself` (6.13.0):** the provider is not sending the channel, but a short clip on a loop. See the next entry.
2. **`pcr backward jump` lines, `pcr_back` climbing by one each time:** the provider sends a stretch of the channel twice. Every jump adds about 5 `ccerr` and 26 `pcrrej`, viewers see a scene again, and the cushion grows. The packets are fine and nothing downstream can fix the feed; it usually passes. Use a backup stream if it doesn't.
3. **Neither:** packets are missing or damaged on the way to you, which shows as blocks, frozen pictures or audio dropouts. If it follows one `edge=`, `RESV_TS_RECONNECT=1` makes reservoarr reconnect and drop the buffer when it lasts (see [where settings go](docs/TUNABLES.md#where-settings-go); container variables are ignored). It is off by default because in causes 1 and 2 that throws away the cushion for nothing.

### "The channel plays the provider's notice (offline, too many connections)"

Many providers answer for a channel that is down, or over your connection limit, with a short clip on repeat. It is a valid stream, so neither reservoarr nor Dispatcharr sees an outage, and the channel does not switch to its backup. Since 6.13.0 `delaybuf.log` says so once it has seen the clip start three times, about 40s for a 10s clip: `upstream is repeating itself`. Older versions log `corrupt-loop detected` with the same `dts` every time, and `would-fire` lines, instead.

Check that you are not over the provider's connection limit (another player, a recording, a probe), then switch the stream by hand. The line only reports; reservoarr can't ask Dispatcharr for the next stream.

### "Audio and video drift out of sync"

The 2026-06-16 alignment bug (latent since v5, fixed in v6.2.1) was the cause of every prior AV-desync report in this codebase. If you're on v6.2.1 or later and still see it:

1. Check the log for `Packet corrupt (stream = N, dts = M)` lines (these are ffmpeg-stderr relayed). A loop of *same* `dts` 3× in 120s triggers the corrupt-loop detector — the script will reconnect and flush.
2. If it's *different* dts each time, the source is genuinely emitting damaged frames; the `#5` detector (log-only by default) catches this class and would-fire on it. Arm it as above.
3. If you see neither: please [open an issue](https://github.com/brko7/reservoarr/issues) with the relevant `delaybuf.log` excerpt — pre-v6.2.1 contamination is now ruled out and a new AV-desync class would be worth investigating.

### "Plex says 'no signal' / channel won't tune on first try"

Plex's tuner times out after ~15s of input starvation. The prefill phase exists to push the first bytes within that window.

1. Check the log for `prefill done: NMB in Ns` after a channel start. The `Ns` is wall-clock time to first frame. If it's >5s, your provider is slow to send the first bytes.
2. **Do not** raise `RESV_PREFILL_MAX_S` past 5s — Plex's hard ceiling is ~15s and Dispatcharr's connection timeout sits around 10s.
3. If your provider's first-bytes latency is consistently bad, this is a provider-side problem; no wrapper buffer can fix it.

### "Stream never starts, `buf=0.0MB`, `reconnects` keeps climbing"

Look for `upstream sent an HLS playlist, not a live TS` in `delaybuf.log` (6.3.9+; older versions just reconnect about once a second). The stream URL Dispatcharr hands reservoarr is an HLS playlist (`.m3u8`), and reservoarr needs a raw MPEG-TS URL. Use the provider's `.ts` / `/live/<user>/<pass>/<id>.ts` form for that stream, or give HLS-only streams a different stream profile (e.g. Dispatcharr's built-in ffmpeg profile). `an HTML page` / `an XML document` instead means the edge answered with an error page: check the URL and credentials.

### "Dispatcharr shows no resolution, codec or fps"

Dispatcharr reads them from what ffmpeg prints at the start, and reservoarr hides that by default, so the channel list has no stats to show. From 6.12.0 on you can turn it on: create a stream profile with command `/usr/bin/env` and parameters

```
RESV_STREAM_INFO=1 RESV_START_AT_KEYFRAME=1 /data/reservoarr/reservoarr.py {streamUrl} {userAgent}
```

The stats fill in the next time a channel is played; on a 4K or high-bitrate channel, fps or audio can take a few tunes. What the two settings do and cost: [docs/TUNABLES.md](docs/TUNABLES.md).

### Telemetry file isn't appearing

Check `RESV_LOG_DIR` (defaults to `/data/scripts/logs/`). The script `os.makedirs`'s it at startup; if it can't (permission denied, read-only mount), the run continues but logs only to stderr (which Dispatcharr's transcode logger captures separately). Confirm the directory exists and is writable by the container's PUID.

### Still stuck?

Open a [Discussion](https://github.com/brko7/reservoarr/discussions) with:
- `delaybuf.log` excerpt around the event (15 min before/after)
- Your profile's command and parameters, including any `RESV_*` settings (or "defaults" if none)
- Whether restarting the channel resolved it

## How it works

Pacing happens in the wrapper, not in ffmpeg. The reservoir fetches upstream bytes eagerly while a controller releases them to ffmpeg in **content time**: each slice takes as long as the media it carries plays for, read off the stream's PCRs on either side of it, so a channel whose bitrate varies, or whose keyframes are many times the size of its other frames, still reaches the player in realtime. The controller holds a ~30s cushion. The CDN's per-connection front-load burst banks the cushion; gaps shorter than the cushion drain it without the player ever noticing. A longer gap runs the reservoir dry, and the player falls behind by that much; when the CDN then sends its backlog, those seconds go to the player first, at 1.5× and only out of the cushion above 3s, and the rest refills the cushion (6.10.0).

Why pace here and not with `ffmpeg -re`: the provider's streams carry occasional corrupt packets with garbage DTS values, and `-re` sleeps on them (observed 25s output freeze with a full reservoir). The PCR clock reservoarr paces on is filtered: a garbage sample is rejected by a plausibility window and the chain re-anchors, and a step from one PCR to the next counts for at most 0.25s more than its bytes take at the average content rate, so one that slips through costs about a quarter of a second, not a 25s sleep.

Three watchdogs ride alongside (and if ffmpeg dies on its own, the stream ends so Dispatcharr can retry):

- **Corrupt-loop** (ffmpeg-stderr-side, default armed): same `dts` reported 3× → reconnect + flush.
- **Stall** (#4, default armed): no ingest progress for `RESV_STALL_S` → cut the silent connection and reconnect WITHOUT flushing.
- **TS corruption** (#5, default log-only): sustained CC/sync errors while bytes flow → reconnect + flush, when `RESV_TS_RECONNECT=1`.

When an outage outlasts the cushion, the process exits (`RESV_DRY_EXIT_S`, once per URL per 31 minutes) so Dispatcharr retries or fails over at once. A process still waiting for its first byte stays.

Deeper reading:

- [docs/INVARIANTS.md](docs/INVARIANTS.md) — the rules anyone editing the script must respect, with the production failure each one is earned by.
- [docs/TUNABLES.md](docs/TUNABLES.md) — env-var reference, when to bump what.
- [docs/TELEMETRY.md](docs/TELEMETRY.md) — log-line schema, lifecycle events, what healthy looks like.
- [CHANGELOG.md](CHANGELOG.md) — incident history per release; the design rationale lives here.

## Dev pipeline

```bash
just venv       # one-time: create .venv with pytest + ruff + pytest-xdist
just fixture    # generate the fixtures/*.ts the tests use (~20s)
just test       # unit tests (under a minute)
just e2e        # synthetic end-to-end (~10 min with xdist -n auto; tests run 25-125s each)
just all        # lint + unit + e2e
```

- **Unit tests**: `TsParser` (PCR extraction, wrap-aware delta, backward-jump detection, CC continuity, sync recovery, content rate vs ffprobe truth on the fixture), pacing controller math, reconnect-precedence state machine, #5 detector rule replay against the real 2026-06-14 incident signature, and TS-packet alignment regression coverage (v6.2.1 fix).
- **End-to-end tests**: spawn `tools/cdn_sim.py` as a real HTTP server and `reservoarr.py` as a real subprocess, with the system ffmpeg. Asserts cushion build, PCR clock lock, 12s stall absorbed, >25s stall trips the watchdog without flushing, forced EOF reconnects cleanly, CC corruption logs `would-fire:` with zero false positives.
- **CI**: GitHub Actions runs lint + version-sync on every push/PR, plus unit + e2e whenever code changes — provider-independent (synthetic fixture only).

See [CONTRIBUTING.md](CONTRIBUTING.md) before opening a PR, and [docs/RELEASING.md](docs/RELEASING.md) for how releases are cut.

## Tools

| Path | Purpose |
|---|---|
| `tools/cdn_sim.py` | HTTP server that replays a TS file with the IPTorrents-IPTV delivery shape: front-load burst, stall windows, forced EOF, CC-field corruption injection, or a provider's looping notice (`--clip`). |
| `tools/make_synth_ts.sh` | Generates the deterministic synthetic MPEG-TS fixture (testsrc2 + sine → H.264 + AC3 with PCR). Used by CI. |
| `tools/make_vbr_ts.sh`, `tools/make_keyframe_ts.sh` | Generate the fixtures synth.ts cannot stand in for: a bitrate that drops and comes back, and keyframes of ~1.6s of the stream's bytes. Used by CI. |
| `tools/make_corrupt_ts.py` | Standalone CC-corruption generator (alternative to cdn_sim's in-band injection). |
| `tools/parsecheck.py` | Feeds a captured TS file through `TsParser` and compares the PCR-derived duration/rate to ffprobe truth. Useful for validating real CDN captures. |
| `tools/smoke_channel.sh` | Manual ops: tune a Dispatcharr channel end-to-end through the proxy and dump the reservoir telemetry. Parameterized via env (`HOST`, `CONTAINER`, `PROXY_BASE`, `LOG_PATH`) — not CI-runnable. |
| `tools/build_zip.sh` | Single source of truth for the reproducible plugin-zip recipe. Called by `release.yml` and by CI's reproducibility check. |
| `tools/check_versions.py` | Version-sync gate: asserts `pyproject.toml` ↔ `plugin/plugin.json` ↔ `plugin/plugin.py` parity and a matching `CHANGELOG.md` section. Runs in `just lint` and CI. |

## Support & community

- **Bugs / feature requests** → [Issues](https://github.com/brko7/reservoarr/issues) (use the templates — they ask for the telemetry excerpts that make triage fast).
- **Questions, setup help, tuning** → [Discussions](https://github.com/brko7/reservoarr/discussions).
- **Security or Code-of-Conduct concerns** → [private advisory flow](https://github.com/brko7/reservoarr/security/advisories/new). See [SECURITY.md](SECURITY.md) and [CODE_OF_CONDUCT.md](CODE_OF_CONDUCT.md).

## Security

`reservoarr.py` runs inside the Dispatcharr container with whatever privileges that container has. It fetches the upstream URL Dispatcharr hands it, pipes bytes through ffmpeg, and writes a log file — nothing else. No credentials, no database access, no outbound traffic beyond the configured upstream. See [SECURITY.md](SECURITY.md) for the full threat model.

## License

MIT. See [LICENSE](LICENSE).
