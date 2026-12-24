# How it works

The Birdfy / Netvue cloud API uses a custom auth scheme reverse-engineered from the `my.birdfy.com` web app JavaScript bundles. There are two WebRTC paths depending on device type.

## Stream pipeline (the one-glance view)

The bridge's whole job is **WebRTC in, RTSP out, no re-encode**. Bytes flow camera → aiortc's RTP receive path → an ffmpeg `-c copy` passthrough → MediaMTX → any RTSP client. The boxes below name the actual functions doing the work.

```mermaid
flowchart LR
    cam["Birdfy camera<br/>(WebRTC master)"]
    subgraph aiortc["aiortc receive path (patched)"]
        jb["Jitter buffer<br/>(widened to 2048)"]
        nack["Periodic re-NACK<br/>attach_periodic_renack()"]
        decode["H264 decoder<br/>(stubbed no-op)"]
    end
    subgraph fwd["_rtp_forwarder.forward_video()"]
        tap["Tap jitter buffer<br/>_wrap_jitter_buffer()"]
        gate["Wait for SPS+PPS+IDR<br/>skip headerless frames"]
        prepend["Prepend cached<br/>SPS/PPS to each IDR"]
    end
    ff["ffmpeg -c copy<br/>MPEG-TS in, camera RTP timestamps<br/>(+ PCMU audio, gaps filled, -c:a copy)"]
    mtx["MediaMTX<br/>RTSP :8554/birdfy"]
    client["Frigate / go2rtc /<br/>VLC / Home Assistant"]

    cam -->|H264 RTP / FU-A| jb
    nack -.->|re-request lost packets| cam
    jb --> nack
    jb -.->|never used| decode
    jb -->|assembled Annex B frame| tap
    tap --> gate --> prepend --> ff
    ff -->|RTSP push| mtx --> client
```

The dashed edges are the load-bearing oddities: the decoder is bypassed (it can't decode this camera's bitstream), and the re-NACK loop feeds *back* to the camera to recover dropped keyframe-head fragments. See [RTP receive-path quirks](#rtp-receive-path-quirks) for why each exists.

## Session lifecycle (connect / backoff / mode)

`main()` runs one camera session per loop iteration. A healthy session runs for many minutes; it ends when the camera sleeps, stops answering ICE keepalives (the bridge notices within ~30 s and reconnects), or starts a new session. The camera may re-send its SDP answer mid-session; the bridge ignores a repeat with the same ICE credentials. An answer with other credentials is a copy of the camera's answer to another viewer, such as the phone app. The camera feeds one viewer at a time, so the bridge has lost it at that point. It waits `BIRDFY_YIELD_SECONDS` (default 120) before reconnecting, because reconnecting takes the camera from the other viewer. This is the control flow around each `run_once()`:

```mermaid
flowchart TD
    start([main loop iteration]) --> mode{mqtt.get_mode}
    mode -->|off| pause["pause: optional state poll,<br/>then sleep"] --> start
    mode -->|auto / always_on| auth["login_or_resume()<br/>(reuse cached token)"]
    auth --> pick["_pick_device()<br/>DEVICE_ID or first device"]
    pick --> ticket["get_addx_ticket()<br/>select_single_device()"]
    ticket --> online{online == 0?}
    online -->|yes| offline["DeviceOfflineError<br/>→ skip handshake"] --> capwait["sleep at 5-min cap"] --> start
    online -->|no / unknown| stream["connect_and_stream()<br/>WebRTC → RTSP"]
    stream --> race{stream ends<br/>or mode→off?}
    race -->|mode→off mid-session| teardown["cancel stream<br/>stop_live()"] --> start
    race -->|stream ended| dur{connected and<br/>lasted ≥ 60s?}
    dur -->|yes: real session| reset["reset backoff ladder<br/>reconnect in 2s"] --> start
    dur -->|no: short/failed| ladder["online: 2→10→30→60s, then 300s after 15 min<br/>otherwise: 2→10→30→60→120→300s"] --> start
```

The 60-second bar distinguishes a real stream from a failed handshake, and the backoff ladder stops an offline camera from being polled every 2s (which would burn battery waking it). See [Operations](operations.md) and [The three modes](home-assistant.md#the-three-modes).

## Addx WebRTC path (`onAddx: true`)

1. **Auth**: `POST https://localweb.nvts.co/v1/users/login/v2`
   - Body: `{username, password: md5(password), locale: "EN"}`
   - Headers: `x-nvs-ucid: 513774810c`, `x-nvs-udid: <uuid>` (no Bearer token)
   - Response: `{token, userID, region, localEndpoint, ...}`

2. **Device list**: `GET {localEndpoint}/v1/devices/v3`
   - Headers: NVS signature chain (HMAC-SHA256, see [`birdfy_api.py::_nvs_sign`](../birdfy_api.py))
   - Response: `{devices: [{serialNumber, name, onAddx, addxSn, groupId, region, ...}]}`

3. **Addx ticket**: `GET https://api2.nvts.co/addx/token/v2` → `POST {endpoint}device/getWebrtcTicket`
   - Response ticket: `{signalServer, groupId, role, id, traceId, time, sign, iceServer:[...], signalPingInterval}`

4. **WebSocket URL** (from ticket):
   ```
   {ticket.signalServer}/{ticket.groupId}/{ticket.role}/{ticket.id}
   ?traceId={ticket.traceId}&time={ticket.time}&sign={ticket.sign}&name=a4x
   ```

5. **WebRTC negotiation** over WebSocket:
   - We (viewer) send `SDP_OFFER` — camera (master) sends `SDP_ANSWER`
   - Message format: `{messageType, recipientClientId, senderClientId, sessionId, messagePayload: base64(json({sdp, type})), viewerType: "netvue_web_sdk", mode: "vicoo"}`
   - ICE candidates use same format with `messagePayload: base64(json(candidate))`
   - Heartbeat: re-send last cached ICE candidate every `ticket.signalPingInterval` seconds

6. **Video** received as H264 via aiortc. We do **not** decode/re-encode: aiortc's
   libavcodec H264 decoder can't decode this camera's bitstream, and Frigate
   re-encodes anyway. Instead we tap aiortc's jitter buffer between depayload and
   decode, pull the reassembled Annex B frames, and pipe them to an
   `ffmpeg -c copy -f rtsp` passthrough (see [`_rtp_forwarder.py`](../_rtp_forwarder.py)).
   No decode, no re-encode. Because we never use the decoder's output, aiortc's
   video decoder is replaced with a no-op (see `BIRDFY_STUB_VIDEO_DECODE`) — this
   stops the noisy `H264Decoder() failed to decode` warnings the libavcodec
   decoder emits on this bitstream, which got louder after the `av` bump. See
   [RTP receive-path quirks](#rtp-receive-path-quirks) for the keyframe-recovery
   and timestamp fixes that make this reliable.

## KVS WebRTC path (`onAddx: false` — not yet implemented)

Some newer / outdoor Netvue cameras use AWS Kinesis Video Streams WebRTC:
- `POST {localEndpoint}/devices/{serialNumber}/play` with `provider: "KVS_WEBRTC"`
- Returns AWS credentials + channel ARN
- Requires `boto3` or the KVS WebRTC JavaScript SDK

## NVS Signature algorithm

```python
import hmac, hashlib

def nvs_sign(token, ucid, udid, userid, timestamp):
    s = hmac.new(("nvs1" + token).encode(), ucid.encode(), hashlib.sha256).hexdigest()
    s = hmac.new(s.encode(), udid.encode(), hashlib.sha256).hexdigest()
    s = hmac.new(s.encode(), userid.encode(), hashlib.sha256).hexdigest()
    s = hmac.new(s.encode(), timestamp.encode(), hashlib.sha256).hexdigest()
    return hmac.new(s.encode(), b"nvs1_request", hashlib.sha256).hexdigest()
```

Required headers for all authenticated API calls:
```
x-nvs-ucid:      513774810c
x-nvs-udid:      <any stable UUID>
x-nvs-userid:    <userID from login>
x-nvs-time:      <unix timestamp milliseconds as string>
x-nvs-signature: <nvs_sign(token, ucid, udid, userid, time)>
x-nvs-version:   {"signature":2}
```

## SDP / ICE / DTLS quirks

The camera's WebRTC stack rejects several things aiortc emits by default. See [`_sdp_patches.py`](../_sdp_patches.py) and [`_aioice_patches.py`](../_aioice_patches.py) for the rewrites and runtime patches — each one is necessary and load-bearing; do not "clean them up" without consulting the pcap evidence referenced in the comments.

## RTP receive-path quirks

Two more load-bearing fixes live in [`_aiortc_media_patches.py`](../_aiortc_media_patches.py) and [`_rtp_forwarder.py`](../_rtp_forwarder.py); both were confirmed against captured logs.

### Keyframe corruption (garbage frames with no start code)

The camera's keyframes are large (~25–160 KB, roughly 50–300 RTP packets of FU-A fragments, depending on the scene). aiortc's video jitter buffer defaults to `capacity=128`, so one keyframe nearly fills it; any reorder or a not-yet-recovered lost packet evicts the **head** of the keyframe (the FU-A start fragment carrying the NAL header + Annex B start code), and the surviving fragments reassemble into headerless garbage that nothing can decode. aiortc also NACKs a missing packet only **once** and only tracks gaps within `RTP_HISTORY_SIZE=128`.

`_aiortc_media_patches.py` fixes this by (1) widening the video jitter buffer (128 → 2048), (2) widening the NACK tracking window (128 → 1024), and (3) adding a **periodic re-NACK** loop per video receiver that re-requests still-missing sequence numbers until they arrive — which is what actually recovers a dropped keyframe-head fragment. All four parameters are env-tunable (see [Configuration](configuration.md)). It also logs the camera's advertised RTCP feedback (whether `nack` is supported), every re-NACK, and a per-session corruption tally for debugging.

### Stream timestamps (latency, drops, A/V sync)

The frames we tap carry no container timing of their own, so the bridge has to tell ffmpeg when each one belongs. Approaches tried and rejected:

- **Arrival wall-clock on raw packets.** NACK-recovered/reordered frames arrive out of order, so DTS went backwards (`Non-monotonous DTS`) and the stream looked like ~30 fps to Frigate — its fps-cap watchdog killed the reader, tearing down the RTSP session, breaking ffmpeg's pipe, dropping the MediaMTX path, and cascading into `404 Not Found` on Frigate's restart.
- **`-use_wallclock_as_timestamps`.** It stamps video PTS at *absolute epoch* (~1.7 billion seconds in 90 kHz units) while audio starts at ~0; the origin gap made downstream readers find no usable video stream and crash-loop. The video PTS origin **must** be ~0 to match audio.
- **A fixed frame rate via `setts`** (`setts=pts=N*K:dts=N*K`, `K = 90000/BIRDFY_FRAME_RATE`), the approach used before 0.2.0. It works only while `BIRDFY_FRAME_RATE` matches what the camera really sends, and the camera's rate changes (8.6 fps when measured in June 2026, about 9.2 fps in December). When the camera sent faster than the fixed rate, ffmpeg (paced against the real-time audio) fell behind: the bridge queue and ffmpeg's input queue filled, ~7% of frames were dropped and the feed ran about 2 minutes behind live. It remains available as `BIRDFY_VIDEO_TIMESTAMPS=cfr`.

Current approach (`_rtp_forwarder.py`, `BIRDFY_VIDEO_TIMESTAMPS=camera`): each frame is muxed to ffmpeg as **MPEG-TS stamped with the camera's own RTP timestamp**, starting at 0. MPEG-TS uses the same 90 kHz clock as RTP, so the camera's timing passes through unchanged and video flows at whatever rate the camera actually sends. The 32-bit RTP clock is unwrapped (it wraps every ~13 h), and a jump of more than 5 s or a step backwards is treated as a discontinuity (one nominal frame step) rather than a jump.

Two audio fixes keep audio from holding video back:

- **Interleave cap.** ffmpeg's muxer waits for every stream before writing, by default for up to 10 s. The camera's audio arrives unevenly, which left video 4–13 s behind; `BIRDFY_MAX_INTERLEAVE_MS` (default 500) caps that wait.
- **Audio gap fill.** ffmpeg times the raw PCMU input by counting samples, and audio has no retransmission, so every lost packet put audio further behind real time and ffmpeg slowed video to match (~6 s of creep per hour). The PCMU RTP timestamp counts samples, so the gap between packets is exactly the number of missing samples; the bridge prepends that much G.711 silence. Gaps over 10 s are treated as discontinuities and not filled.

Result in soak tests: about 1–2 s behind live, flat over many hours, no dropped frames.

> Downstream, point Frigate at the bridge per [Pointing Frigate at the bridge](frigate.md): hardware-decode the full-res stream rather than re-encoding a go2rtc detect substream, which avoids reintroducing the same fps-cap teardown on the substream hop.
