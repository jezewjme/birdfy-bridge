"""Camera-clock video timestamps (BIRDFY_VIDEO_TIMESTAMPS=camera, the default).

Video frames are muxed to ffmpeg as MPEG-TS stamped with the camera's own 90 kHz
RTP timestamp (origin 0), so ffmpeg consumes them at the camera's real rate
instead of a fixed BIRDFY_FRAME_RATE that can fall behind and back up.
"""
import io

import pytest

pytest.importorskip("aiortc", reason="_rtp_forwarder imports aiortc at module load")
av = pytest.importorskip("av")

import _rtp_forwarder as rf  # noqa: E402

WRAP = 1 << 32


def test_clock_starts_at_zero_and_follows_rtp():
    c = rf._VideoClock(nominal_step=10000)
    assert c.next(5000) == 0
    assert c.next(5000 + 9783) == 9783
    assert c.next(5000 + 2 * 9783) == 2 * 9783


def test_clock_unwraps_32bit_rtp():
    c = rf._VideoClock(nominal_step=10000)
    c.next(WRAP - 4000)
    assert c.next(5783) == 9783  # crossed the wrap: +9783, not -4.29e9


def test_clock_is_strictly_increasing_on_repeated_timestamp():
    c = rf._VideoClock(nominal_step=10000)
    c.next(100)
    assert c.next(100) == 1


def test_clock_treats_big_jumps_and_backwards_steps_as_discontinuity():
    c = rf._VideoClock(nominal_step=10000)
    c.next(1_000_000)
    assert c.next(1_000_000 + rf.MAX_RTP_STEP + 1) == 10000  # forward jump
    assert c.next(500) == 20000  # backwards (huge unsigned step)
    assert c.discontinuities == 2
    assert c.next(500 + 9000) == 29000  # then follows the new clock


def test_clock_without_timestamp_uses_nominal_step():
    c = rf._VideoClock(nominal_step=10465)
    assert c.next(None) == 0
    assert c.next(None) == 10465


def test_camera_mode_ffmpeg_reads_mpegts_and_has_no_setts(monkeypatch):
    seen = {}

    class _FakePopen:
        def __init__(self, cmd, **kw):
            seen["cmd"] = cmd
            self.stdin = None

    monkeypatch.setattr(rf, "VIDEO_TIMESTAMPS", "camera")
    monkeypatch.setattr(rf.subprocess, "Popen", _FakePopen)
    rf._start_ffmpeg("rtsp://localhost:8554/birdfy")
    cmd = seen["cmd"]
    video_in = cmd.index("pipe:0")
    assert cmd[cmd.index("-f") + 1] == "mpegts" and cmd.index("-f") < video_in
    assert "-bsf:v" not in cmd and "-r" not in cmd
    assert cmd[cmd.index("-c:v") + 1] == "copy"


def test_ts_writer_round_trips_camera_timestamps():
    # Build real H264 access units, mux them with camera-style timestamps
    # (~9.2 fps, crossing the RTP wrap), and read the timestamps back.
    enc = av.CodecContext.create("libx264", "w")
    enc.width, enc.height, enc.pix_fmt = 64, 64, "yuv420p"
    enc.time_base = __import__("fractions").Fraction(1, 10)
    enc.options = {"bframes": "0", "annexb": "1"}
    pkts = []
    for i in range(12):
        f = av.VideoFrame(64, 64, "yuv420p")
        for plane in f.planes:
            plane.update(bytes([i * 7 % 256]) * plane.buffer_size)
        f.pts = i
        pkts += [bytes(p) for p in enc.encode(f)]
    pkts += [bytes(p) for p in enc.encode(None)]
    buf = io.BytesIO()
    w = rf._TsVideoWriter(buf)
    rtp = WRAP - 3 * 9783
    for i, data in enumerate(pkts):
        w.write(data, (rtp + i * 9783) % WRAP, i == 0)
    w.close()
    buf.seek(0)
    got = [p.pts for p in av.open(buf, format="mpegts").demux(video=0) if p.size]
    assert len(got) == len(pkts)
    steps = {b - a for a, b in zip(got, got[1:], strict=False)}
    assert steps == {9783}  # camera spacing preserved across the 32-bit wrap


def test_audio_interleave_wait_is_capped(monkeypatch):
    seen = {}

    class _FakePopen:
        def __init__(self, cmd, **kw):
            seen["cmd"] = cmd
            self.stdin = None

    monkeypatch.setattr(rf.subprocess, "Popen", _FakePopen)
    monkeypatch.setattr(rf, "MAX_INTERLEAVE_MS", 500)
    rf._start_ffmpeg("rtsp://localhost:8554/birdfy", audio_read_fd=10)
    cmd = seen["cmd"]
    assert cmd[cmd.index("-max_interleave_delta") + 1] == "500000"
    rf._start_ffmpeg("rtsp://localhost:8554/birdfy")  # video-only: nothing to wait for
    assert "-max_interleave_delta" not in seen["cmd"]


def test_audio_gap_filler_fills_lost_packets_with_silence():
    f = rf._AudioGapFiller(sample_fmt="mulaw", channels=1, sample_rate=8000)
    pkt = b"\x10" * 160  # 20 ms of PCMU
    assert f.fill(pkt, 1000) == pkt
    assert f.fill(pkt, 1160) == pkt  # contiguous: nothing added
    out = f.fill(pkt, 1160 + 3 * 160)  # two packets (320 samples) missing
    assert out == b"\xff" * 320 + pkt
    assert (f.gaps, f.filled_samples) == (1, 320)


def test_audio_gap_filler_handles_wrap_and_discontinuity():
    f = rf._AudioGapFiller(sample_fmt="mulaw", channels=1, sample_rate=8000)
    pkt = b"\x10" * 160
    f.fill(pkt, (1 << 32) - 160)
    assert f.fill(pkt, 0) == pkt  # wraps cleanly
    assert f.fill(pkt, 8000 * 60) == pkt  # 60 s jump: discontinuity, no fill
    assert f.discontinuities == 1 and f.filled_samples == 0
    assert f.fill(pkt, 100) == pkt  # backwards: discontinuity too
    assert f.discontinuities == 2


def test_audio_gap_filler_leaves_unknown_formats_and_missing_ts_alone():
    f = rf._AudioGapFiller(sample_fmt="s16le", channels=1, sample_rate=8000)
    f.fill(b"\x00" * 320, 0)
    assert f.fill(b"\x00" * 320, 1000) == b"\x00" * 320
    g = rf._AudioGapFiller(sample_fmt="mulaw")
    g.fill(b"\x10" * 160, None)
    assert g.fill(b"\x10" * 160, None) == b"\x10" * 160
