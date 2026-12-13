"""Both aiortc/aioice API shapes the runtime patches must fit.

aiortc <= 1.16: JitterBuffer.add(packet) -> (pli_flag, frame-or-None),
                RTCRtpReceiver._send_rtcp(packet)
aiortc >= 1.17: JitterBuffer.add(packet, retransmitted=...) -> (pli_flag, [frames]),
                RTCRtpReceiver._send_rtcp([packets])
aioice <= 0.12: Connection.request_received(message, addr, protocol, raw_data)
aioice >= 0.13: Connection.request_received(message, addr, protocol)
"""
import types

import aioice.ice
from aioice import stun
from aiortc.jitterbuffer import JitterBuffer
from aiortc.rtp import RtpPacket

import _aioice_patches as ap
import _rtp_forwarder as rf
import webrtc_client as wc


class _OldJitterBuffer:
    """aiortc <= 1.16 shape."""

    def __init__(self, results):
        self._results = list(results)
        self.calls = []

    def add(self, packet):
        self.calls.append(packet)
        return False, self._results.pop(0)


class _NewJitterBuffer:
    """aiortc >= 1.17 shape."""

    def __init__(self, results):
        self._results = list(results)
        self.calls = []

    def add(self, packet, retransmitted=False):
        self.calls.append((packet, retransmitted))
        return True, self._results.pop(0)


def _receiver(jb):
    return types.SimpleNamespace(_RTCRtpReceiver__jitter_buffer=jb)


def test_old_shape_single_frame_passthrough():
    jb = _OldJitterBuffer(["F1", None])
    seen = []
    rf._wrap_jitter_buffer(_receiver(jb), seen.append)
    assert jb.add("p1") == (False, "F1")  # caller gets its own shape back
    assert jb.add("p2") == (False, None)
    assert seen == ["F1"]


def test_new_shape_list_and_retransmitted_kwarg():
    jb = _NewJitterBuffer([["F1", "F2"], []])
    seen = []
    rf._wrap_jitter_buffer(_receiver(jb), seen.append)
    assert jb.add("p1", retransmitted=True) == (True, ["F1", "F2"])
    assert jb.add("p2") == (True, [])
    assert jb.calls == [("p1", True), ("p2", False)]  # kwarg forwarded untouched
    assert seen == ["F1", "F2"]


def test_new_shape_tuple_of_frames_is_split():
    jb = _NewJitterBuffer([("F1", "F2")])
    seen = []
    rf._wrap_jitter_buffer(_receiver(jb), seen.append)
    jb.add("p1")
    assert seen == ["F1", "F2"]


def test_add_raises_once_not_retried():
    """A TypeError from inside aiortc must surface, not trigger a second add()."""
    calls = []

    class _Boom:
        def add(self, packet, retransmitted=False):
            calls.append(packet)
            raise TypeError("internal aiortc error")

    jb = _Boom()
    rf._wrap_jitter_buffer(_receiver(jb), lambda f: None)
    try:
        jb.add("p1", retransmitted=False)
    except TypeError:
        pass
    assert calls == ["p1"]


def test_real_jitter_buffer_delivers_frames():
    """Whatever aiortc is installed: the receiver-style call delivers frames."""
    jb = JitterBuffer(capacity=128, is_video=True)
    seen = []
    rf._wrap_jitter_buffer(_receiver(jb), seen.append)
    for seq, ts in enumerate([1000, 1000, 2000, 3000]):
        p = RtpPacket(payload_type=96, sequence_number=seq, timestamp=ts, payload=b"x")
        p._data = p.payload
        jb.add(p)
    assert [f.timestamp for f in seen][:2] == [1000, 2000]


def test_aioice_non_binding_forwards_three_args(monkeypatch):
    got = []
    monkeypatch.setattr(ap, "_orig_request_received", lambda *a: got.append(a))
    msg = types.SimpleNamespace(message_method=stun.Method.ALLOCATE)
    conn = object()
    aioice.ice.Connection.request_received(conn, msg, ("1.2.3.4", 1), "proto")
    assert got == [(conn, msg, ("1.2.3.4", 1), "proto")]


def test_aioice_non_binding_forwards_raw_data(monkeypatch):
    got = []
    monkeypatch.setattr(ap, "_orig_request_received", lambda *a: got.append(a))
    msg = types.SimpleNamespace(message_method=stun.Method.ALLOCATE)
    conn = object()
    aioice.ice.Connection.request_received(conn, msg, ("1.2.3.4", 1), "proto", b"raw")
    assert got == [(conn, msg, ("1.2.3.4", 1), "proto", b"raw")]


def test_rtcp_payload_matches_installed_aiortc(monkeypatch):
    monkeypatch.setattr(wc, "_SEND_RTCP_TAKES_LIST", True)
    assert wc._rtcp_payload("pkt") == ["pkt"]
    monkeypatch.setattr(wc, "_SEND_RTCP_TAKES_LIST", False)
    assert wc._rtcp_payload("pkt") == "pkt"


def _pc(state, remote_sdp):
    remote = types.SimpleNamespace(sdp=remote_sdp) if remote_sdp is not None else None
    return types.SimpleNamespace(signalingState=state, remoteDescription=remote)


_SDP_A = "v=0\r\na=ice-ufrag:abcd\r\na=ice-pwd:x\r\n"
_SDP_B = "v=0\r\na=ice-ufrag:wxyz\r\na=ice-pwd:y\r\n"


def test_repeat_answer_same_ufrag_is_ignored():
    assert wc._is_repeat_answer(_pc("stable", _SDP_A), _SDP_A) is True


def test_first_answer_is_applied():
    assert wc._is_repeat_answer(_pc("have-local-offer", None), _SDP_A) is False


def test_new_session_answer_is_not_ignored():
    assert wc._is_repeat_answer(_pc("stable", _SDP_A), _SDP_B) is False


def test_answer_without_ufrag_is_not_ignored():
    assert wc._is_repeat_answer(_pc("stable", _SDP_A), "v=0\r\n") is False
