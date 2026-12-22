"""connect_and_stream against a local fake signaling server (issue #32)."""
import asyncio
import json
import logging
import re

import websockets
from aiortc import RTCConfiguration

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
