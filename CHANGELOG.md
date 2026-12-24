# Changelog

All notable changes to this project will be documented in this file.

The format is loosely based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

## [0.3.0] — 2026-12-24

The bridge now recovers on its own when the camera drops the connection, and shares
the camera with the phone app instead of fighting it.

### Fixed
- Every connection attempt now sends a new `sessionId`, like the browser. It was
  the fixed viewer id, so all offers looked like the same session. Related to #32,
  but not shown to fix it: the camera can still leave an offer unanswered.
- The answer and PEER_IN timers stop with their session instead of logging a false
  "No SDP_ANSWER" during the next one.
- A connection that stalls after the camera answers is dropped after 20 s. It used to
  wait forever, until something restarted the container.
- The camera feeds one viewer at a time. When another one, such as the phone app, takes
  it, the bridge now logs that and waits 2 minutes before taking it back
  (`BIRDFY_YIELD_SECONDS`). It used to fail with an `InvalidStateError` traceback and
  reconnect at once, which froze the app.
- If the signaling server drops a connection before the camera shows up, the bridge
  retries once after 2 s. It used to wait up to 5 minutes, and was then dropped the
  same way again (#32).
- Closing a connection can take at most 10 s, so a stuck close can't hang the bridge.

### Changed
- The image and CI use Python 3.15 (was 3.12), with websockets 17 and av 19.
- When the cloud says the camera is online but it won't connect, the bridge retries at
  least every 60 s for 15 minutes before backing off to 5 minutes (#32). Offline
  cameras still wait 5 minutes.
- `compose.yaml` now uses the published image `ghcr.io/jezewjme/birdfy-bridge:latest`
  instead of building from source (swap in `build: .` to build locally).
- Docs brought up to date with 0.2.0: camera-clock timestamps, latency, audio gap
  fill, one bridge per account, MQTT settings in `.env.example`.

### Added
- Clearer INFO logging, with no account details in it: one summary line per attempt
  (why it ended, how far it got, what the camera sent), how long `stoplive` took and
  its result, camera firmware and Wi-Fi level, and a warning if the host was asleep.

## [0.2.0] — 2026-12-13

Everything merged since 0.1.0, now in a published image (`:latest` had stayed on
0.1.0, see #23).

### Added
- **Home Assistant control and sensors over MQTT** (optional, `MQTT_HOST`).
  Auto-discovered device with a **Mode** select (`always_on` / `auto` / `off`)
  and battery, online, awake and charging sensors. See
  [docs/home-assistant.md](docs/home-assistant.md).
- **Modes.** `auto` respects the camera's sleep/offline windows instead of
  churning reconnects; `off` pauses streaming. `BIRDFY_MODE` seeds the first
  boot.
- **Offline back-off.** Before each session the bridge reads the camera's state
  and, if it is offline or asleep, skips the WebRTC handshake and backs off.
- **Sensor polling** in `off` mode (`BIRDFY_OFF_POLL_SECONDS`,
  `BIRDFY_OFF_POLL_INITIAL_SECONDS`) and during live sessions
  (`BIRDFY_SESSION_STATE_POLL_SECONDS`), so HA sensors don't go stale.
- `BIRDFY_STUB_VIDEO_DECODE` (default on): skip aiortc's H264 decoder, which the
  `-c copy` passthrough never uses.
- `BIRDFY_FORWARD_QUEUE`: depth of the frame queue between the receiver and
  ffmpeg.
- Docs split into configuration, Frigate, Home Assistant, operations and
  protocol pages.

### Fixed
- **The stream no longer falls minutes behind live.** Video used a fixed
  `BIRDFY_FRAME_RATE` (8.6). When the camera sent faster (about 9.2 fps in
  December), ffmpeg's input and the bridge's queue filled: the feed ran about
  2 minutes behind and ~7% of frames were dropped. Video is now stamped with the
  camera's own RTP clock (`BIRDFY_VIDEO_TIMESTAMPS=camera`, the default) and
  follows whatever rate the camera sends. `BIRDFY_VIDEO_TIMESTAMPS=cfr` restores
  the old behaviour. ffmpeg also no longer holds video back for up to 10 s
  waiting for the camera's unevenly arriving audio (`BIRDFY_MAX_INTERLEAVE_MS`,
  default 500 ms), and lost audio packets are filled with silence so the audio
  clock can't fall behind and slowly drag video with it (it crept ~6 s/hour).
  Live: about 1-2 s behind real time with no drift, down from about 2 minutes.
- **Works with aiortc 1.17 and aioice 0.13+** (#24, thanks @MichaelCook). A fresh
  build pulled versions whose internal API changed, and the first RTP packet or
  ICE datagram crashed the session. The patches now pass arguments through and
  accept both the old and new shapes. aiortc/aioice are pinned to the versions
  verified against a live camera.
- **FIR keyframe requests silently failed** on aiortc 1.17 (`_send_rtcp` now
  takes a list).
- **A dead session no longer hangs.** When the WebRTC connection fails or closes
  the bridge reconnects at once, instead of waiting for the next signaling
  message (minutes) or a healthcheck restart.
- The PLI/FIR keyframe nudger no longer keeps running after its session ends.
- A repeated SDP answer for the current session is ignored instead of tearing
  the stream down; an answer for a different session is logged with both ICE
  ufrags (usually a second viewer on the same account).
- websockets 14+ (`additional_headers`) supported alongside the old name.


### Changed (timestamps)
- **Reduced A/V drift by recalibrating `BIRDFY_FRAME_RATE` to the measured rate.**
  Video is stamped at a fixed `FRAME_RATE` CFR (origin-0 `setts`) while audio rides
  its true 8 kHz sample clock; any mismatch drifts the two apart over a long
  session. `BIRDFY_FRAME_RATE` is now a **float** with default **`8.6`** (the
  measured delivered rate: 30000 frames / ~3483 s ≈ 8.61 fps), down from `9`, and
  the `setts` tick is `round(90000/FRAME_RATE)` so fractional rates map to the
  nearest whole 90 kHz tick (8.6 → 10465). This brings drift to the autoBitrate
  wobble floor; eliminating it entirely would require re-encoding the audio
  (`aresample=async`), a deliberate non-goal to keep the audio path pure `-c:a copy`.
- Documented why video can't use `-use_wallclock_as_timestamps` to share the
  audio's real clock: it stamps video PTS at absolute epoch while audio starts at
  0, and the billion-second origin gap makes Frigate's reader find no video stream
  and crash-loop (observed live, reverted). Video stays on origin-0 `setts`.

### Added (persistence)
- **Mode persists across container restarts.** The chosen mode (`always_on` /
  `auto` / `off`) is written to `BIRDFY_STATE_DIR/.birdfy_mode` (the same persisted
  volume as the auth token) and restored at boot, so a restart no longer reverts to
  the `BIRDFY_MODE` env default. The persisted file is the source of truth; the env
  only seeds the first-ever boot (delete the file to let a changed `BIRDFY_MODE`
  apply again). Works even when MQTT is disabled.

### Fixed (healthcheck)
- **Container restart loop in `off` mode.** In `off` mode the bridge
  intentionally never publishes, so the healthcheck's publish check expired its
  grace window and reported UNHEALTHY, making Docker restart a healthy container.
  The bridge now touches an off-mode sentinel (`BIRDFY_OFF_SENTINEL`, default
  `/tmp/birdfy_mode_off`) that the healthcheck honors as HEALTHY, and clears it on
  any non-off iteration so a genuinely stuck stream can still go unhealthy.

### Changed
- MediaMTX `logLevel` lowered from `info` to `warn` to drop the per-reconnect
  "no stream is available on path 'birdfy'" / reader open-close churn that
  Frigate generates while the camera is between sessions or off. Set back to
  `info` for the full per-session RTSP trace.

## [0.1.0] — 2026-06-10

Initial public release. The bridge had been running continuously against a
real Birdfy Feeder Bamboo for several weeks before publication.

### What works
- Addx WebRTC path for `onAddx: true` devices (Birdfy Feeder Bamboo confirmed).
- Reverse-engineered Netvue `x-nvs-*` signed-header auth (login → device list →
  addx ticket → WebSocket signaling → SDP offer / answer + trickle ICE → H264).
- **Token caching and refresh**: auth tokens are cached to disk (created `0600`),
  and when a cached token is rejected the bridge tries a `refreshToken`-based
  renewal (`birdfy_api.refresh_token`) before falling back to a full login —
  avoiding Netvue's "new device logged in" email on token expiry. The refresh
  endpoint shape is unverified from captures, so it is best-effort (tries a few
  plausible URLs) with the full login as backstop. Disable with
  `NVS_NO_TOKEN_REFRESH=1`.
- **RTP passthrough**: H264 RTP frames are forwarded to ffmpeg without
  transiting aiortc's decoder (`_rtp_forwarder.py`), with SPS/PPS caching,
  keyframe-gated ffmpeg startup, and PLI/FIR keyframe nudging.
- **aiortc media patches** (`_aiortc_media_patches.py`): jitter-buffer widening,
  longer NACK history, and re-NACK on keyframe loss — fixes the garbage
  keyframes caused by aiortc's 128-packet jitter-buffer eviction.
- **Audio**: the camera's PCMU (G.711 µ-law, 8 kHz mono) audio track is muxed
  into the RTSP output via a second ffmpeg input with `-c:a copy` (no
  re-encode). POSIX-only (uses `pass_fds`); degrades to video-only elsewhere.
  Disable with `BIRDFY_AUDIO=0`.
- Camera-compat SDP rewrites (sctpmap injection, sha-384/512 fingerprint strip).
- Runtime aioice monkey-patches for camera STUN quirks (stale ufrag, single-shot
  nomination, DTLS gating).
- Stepped reconnect backoff (2 s → 5 min cap, resets after any stable session).
- Docker image with bundled MediaMTX (version pinned via the `MEDIAMTX_VERSION`
  build arg), s6-overlay supervision, a publish-aware container healthcheck,
  and multi-arch build (amd64 + arm64).
- Unit-test suite (NVS signature, SDP patches, RTP forwarder) — no network
  required.

### Not yet implemented
- KVS WebRTC path for `onAddx: false` devices.

[Unreleased]: https://github.com/jezewjme/birdfy-bridge/compare/v0.3.0...HEAD
[0.3.0]: https://github.com/jezewjme/birdfy-bridge/compare/v0.2.0...v0.3.0
[0.2.0]: https://github.com/jezewjme/birdfy-bridge/compare/v0.1.0...v0.2.0
[0.1.0]: https://github.com/jezewjme/birdfy-bridge/releases/tag/v0.1.0
