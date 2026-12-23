"""connect_and_stream against a local fake signaling server (issue #32)."""
import asyncio
import base64
import json
import logging
import re

import aioice.ice
import websockets
from aiortc import RTCConfiguration, RTCPeerConnection, RTCSessionDescription

import webrtc_client

VIEWER = "1234567"
CAMERA = "cam0"


def _run(monkeypatch, *, attempts, hang_up):
    """Run `attempts` sessions; return (messages per attempt, leftover task names)."""
    monkeypatch.setattr(webrtc_client, "ANSWER_TIMEOUT", 0.5)
    monkeypatch.setattr(
        webrtc_client, "_make_ice_config", lambda ticket: RTCConfiguration(iceServers=[])
    )
    seen = []

    async def camera(ws, *_):
        got = []
        seen.append(got)
        await ws.send(json.dumps({"messageType": "PEER_IN", "senderClientId": CAMERA}))
        async for raw in ws:
            got.append(json.loads(raw))
            if hang_up:
                await ws.send(json.dumps({"messageType": "PEER_OUT"}))

    async def go():
        async with websockets.serve(camera, "127.0.0.1", 0) as server:
            port = next(iter(server.sockets)).getsockname()[1]
            ticket = {
                "signalServer": f"ws://127.0.0.1:{port}",
                "groupId": "g",
                "role": "viewer",
                "id": VIEWER,
            }
            before = asyncio.all_tasks()
            for _ in range(attempts):
                await asyncio.wait_for(
                    webrtc_client.connect_and_stream(ticket, "rtsp://unused", serial_number=CAMERA),
                    15,
                )
                await asyncio.sleep(0.05)
            return [
                t.get_coro().__qualname__
                for t in asyncio.all_tasks() - before
                if "watchdog" in t.get_coro().__qualname__
            ]

    leftover = asyncio.run(go())
    return seen, leftover


def test_each_attempt_uses_a_new_session_id(monkeypatch, caplog):
    with caplog.at_level(logging.WARNING):
        seen, _ = _run(monkeypatch, attempts=2, hang_up=False)

    ids = []
    for msgs in seen:
        assert msgs[0]["messageType"] == "SDP_OFFER"
        assert {m["messageType"] for m in msgs[1:]} == {"ICE_CANDIDATE"}
        assert {m["senderClientId"] for m in msgs} == {VIEWER}
        # The offer and its candidates must agree on the session.
        (session_id,) = {m["sessionId"] for m in msgs}
        assert re.fullmatch(rf"web-{VIEWER}-\d{{13}}", session_id)
        ids.append(session_id)
    assert len(set(ids)) == 2
    # An unanswered offer still times out and ends the attempt.
    assert caplog.text.count("No SDP_ANSWER within") == 2


def test_watchdogs_do_not_outlive_the_session(monkeypatch):
    _, leftover = _run(monkeypatch, attempts=1, hang_up=True)
    assert leftover == []


# --- a real WebRTC peer standing in for the camera ------------------------


async def _camera_peer(offer_sdp, *, candidates=True):
    """Answer an offer like the camera does. Returns (peer, base64 answer)."""
    peer = RTCPeerConnection(RTCConfiguration(iceServers=[]))
    await peer.setRemoteDescription(RTCSessionDescription(sdp=offer_sdp, type="offer"))
    await peer.setLocalDescription(await peer.createAnswer())
    sdp = peer.localDescription.sdp
    if not candidates:  # never reachable, so ICE can't finish
        sdp = "\r\n".join(
            line
            for line in sdp.splitlines()
            if not line.startswith(("a=candidate", "a=end-of-candidates"))
        ) + "\r\n"
    return peer, base64.b64encode(json.dumps({"sdp": sdp, "type": "answer"}).encode()).decode()


def _run_with_camera(monkeypatch, *, candidates=True, after_connect=None):
    """One session against a peer; returns its SessionReport."""
    async def no_forwarding(*a, **kw):
        return None

    monkeypatch.setattr(webrtc_client, "forward_video", no_forwarding)
    monkeypatch.setattr(webrtc_client, "CONNECT_TIMEOUT", 1)
    monkeypatch.setattr(
        webrtc_client, "_make_ice_config", lambda ticket: RTCConfiguration(iceServers=[])
    )

    async def go():
        peers = []

        async def camera(ws, *_):
            await ws.send(json.dumps({"messageType": "PEER_IN", "senderClientId": CAMERA}))
            async for raw in ws:
                msg = json.loads(raw)
                if msg["messageType"] != "SDP_OFFER":
                    continue
                offer = json.loads(base64.b64decode(msg["messagePayload"]))["sdp"]
                peer, answer = await _camera_peer(offer, candidates=candidates)
                peers.append(peer)

                @peer.on("connectionstatechange")
                async def _changed(peer=peer):
                    if peer.connectionState == "connected" and after_connect:
                        await asyncio.sleep(0.3)
                        await after_connect(peer)

                await ws.send(json.dumps({"messageType": "SDP_ANSWER", "messagePayload": answer}))

        async with websockets.serve(camera, "127.0.0.1", 0) as server:
            port = next(iter(server.sockets)).getsockname()[1]
            ticket = {
                "signalServer": f"ws://127.0.0.1:{port}",
                "groupId": "g",
                "role": "viewer",
                "id": VIEWER,
            }
            report = await asyncio.wait_for(
                webrtc_client.connect_and_stream(ticket, "rtsp://unused", serial_number=CAMERA), 40
            )
            await asyncio.gather(*(p.close() for p in peers))
            return report

    return asyncio.run(go())


def test_stalled_connection_is_dropped(monkeypatch):
    # Seen live on 2026-12-22: answered, then stuck connecting until a restart.
    report = _run_with_camera(monkeypatch, candidates=False)
    assert report.answer is not None
    assert report.connected is None
    assert "answered but not connected within 1s" in report.end_reason
    assert report.messages["SDP_ANSWER"] == 1


def test_report_says_camera_hung_up(monkeypatch):
    async def hang_up(peer):
        await peer.close()

    report = _run_with_camera(monkeypatch, after_connect=hang_up)
    assert report.connected is not None
    assert "camera hung up" in report.end_reason


def test_report_says_camera_went_silent(monkeypatch):
    monkeypatch.setattr(aioice.ice, "CONSENT_INTERVAL", 0.05)
    monkeypatch.setattr(aioice.ice, "CONSENT_FAILURES", 2)

    async def vanish(peer):
        for protocol in list(peer.sctp.transport.transport._connection._protocols):
            protocol.transport.abort()

    report = _run_with_camera(monkeypatch, after_connect=vanish)
    assert report.connected is not None
    assert "camera went silent" in report.end_reason


def test_report_says_no_answer(monkeypatch):
    seen_reports = []
    real = webrtc_client.connect_and_stream

    async def keep(*a, **kw):
        seen_reports.append(await real(*a, **kw))

    monkeypatch.setattr(webrtc_client, "connect_and_stream", keep)
    _run(monkeypatch, attempts=1, hang_up=False)
    (report,) = seen_reports
    assert report.end_reason == "no answer within 0.5s"
    assert "never connected" in report.describe()
    assert "received after offer: nothing" in report.describe()
    # The line is meant to be shared, so it must not carry ids.
    assert VIEWER not in report.describe() and CAMERA not in report.describe()


def test_another_viewers_answer_ends_the_session_cleanly(monkeypatch, caplog):
    # Seen live on 2026-12-23: the camera drops us when the phone app opens.
    async def no_forwarding(*a, **kw):
        return None

    monkeypatch.setattr(webrtc_client, "forward_video", no_forwarding)
    monkeypatch.setattr(
        webrtc_client, "_make_ice_config", lambda ticket: RTCConfiguration(iceServers=[])
    )

    async def go():
        peers = []

        async def camera(ws, *_):
            await ws.send(json.dumps({"messageType": "PEER_IN", "senderClientId": CAMERA}))
            async for raw in ws:
                msg = json.loads(raw)
                if msg["messageType"] != "SDP_OFFER":
                    continue
                offer = json.loads(base64.b64decode(msg["messagePayload"]))["sdp"]
                ours, answer = await _camera_peer(offer)
                other, foreign = await _camera_peer(offer)
                peers.extend((ours, other))
                await ws.send(json.dumps({"messageType": "SDP_ANSWER", "messagePayload": answer}))
                while ours.connectionState != "connected":
                    await asyncio.sleep(0.05)
                await ws.send(json.dumps({"messageType": "SDP_ANSWER", "messagePayload": foreign}))

        async with websockets.serve(camera, "127.0.0.1", 0) as server:
            port = next(iter(server.sockets)).getsockname()[1]
            ticket = {
                "signalServer": f"ws://127.0.0.1:{port}", "groupId": "g",
                "role": "viewer", "id": VIEWER,
            }
            report = await asyncio.wait_for(
                webrtc_client.connect_and_stream(ticket, "rtsp://unused", serial_number=CAMERA), 40
            )
            await asyncio.gather(*(p.close() for p in peers))
            return report

    with caplog.at_level(logging.WARNING):
        report = asyncio.run(go())
    assert report.connected is not None
    assert report.end_reason == "another viewer took the camera"
    assert "session id missing" in caplog.text
    assert "Signaling error" not in caplog.text


def test_report_says_server_dropped_us_before_the_camera(monkeypatch):
    monkeypatch.setattr(
        webrtc_client, "_make_ice_config", lambda ticket: RTCConfiguration(iceServers=[])
    )

    async def server_drops(ws, *_):
        await asyncio.sleep(0.1)
        ws.transport.abort()  # no close frame, like the real one

    async def go():
        async with websockets.serve(server_drops, "127.0.0.1", 0) as server:
            port = next(iter(server.sockets)).getsockname()[1]
            ticket = {
                "signalServer": f"ws://127.0.0.1:{port}", "groupId": "g",
                "role": "viewer", "id": VIEWER,
            }
            return await asyncio.wait_for(
                webrtc_client.connect_and_stream(ticket, "rtsp://unused", serial_number=CAMERA), 15
            )

    assert asyncio.run(go()).dropped_before_camera


def test_stuck_close_does_not_hang_the_bridge(monkeypatch, caplog):
    real_close = RTCPeerConnection.close

    async def stuck(self):
        await real_close(self)
        await asyncio.Event().wait()

    monkeypatch.setattr(webrtc_client, "CLOSE_TIMEOUT", 0.2)
    monkeypatch.setattr(RTCPeerConnection, "close", stuck)
    with caplog.at_level(logging.WARNING):
        seen, _ = _run(monkeypatch, attempts=1, hang_up=True)
    assert len(seen) == 1
    assert "Closing the connection took over 0.2s" in caplog.text
