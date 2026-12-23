"""Retry delays, host-sleep warning and the shareable log lines (issue #32)."""
import asyncio
import logging

import pytest

from _session_report import TAKEN_OVER, SessionReport, fmt_duration
from birdfy_api import device_info_line
from tests.test_main_flow import (  # imports main with dummy credentials
    _ModeMqtt,
    _patch_common,
    _SpyMqtt,
    main,
)


def test_online_camera_is_retried_quickly_then_backs_off():
    in_window = [main._retry_delay(n, 100, True) for n in range(8)]
    assert in_window == [2, 10, 30, 60, 60, 60, 60, 60]
    assert main._retry_delay(20, main.ONLINE_RETRY_WINDOW, True) == 300


def test_other_failures_keep_the_old_schedule():
    assert [main._retry_delay(n, 9999, False) for n in range(7)] == [2, 10, 30, 60, 120, 300, 300]


def _drive_main(monkeypatch, *, reports, seconds_per_attempt):
    """Run main() over `reports` on a fake clock; return the delays it slept."""
    clock = [1000.0]
    monkeypatch.setattr(main, "MqttControl", lambda cfg: _ModeMqtt("always_on"))
    monkeypatch.setattr(main, "MqttConfig", lambda: object())
    monkeypatch.setattr(main.time, "monotonic", lambda: clock[0])
    todo, sleeps = list(reports), []

    async def fake_run_once(mqtt):
        report = todo.pop(0)
        clock[0] += seconds_per_attempt
        if isinstance(report, Exception):
            raise report
        return report

    async def no_watch():
        return None

    async def fake_sleep(delay):
        sleeps.append(delay)
        clock[0] += delay
        if not todo:
            raise asyncio.CancelledError

    monkeypatch.setattr(main, "run_once", fake_run_once)
    monkeypatch.setattr(main, "_host_sleep_watch", no_watch)
    monkeypatch.setattr(main.asyncio, "sleep", fake_sleep)
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(main.main())
    return sleeps


def _failed():
    return SessionReport(started=0.0, online=1, end_reason="no answer within 12s", ended=1.0)


def test_main_holds_at_a_minute_for_15_minutes(monkeypatch):
    sleeps = _drive_main(
        monkeypatch, reports=[_failed() for _ in range(20)], seconds_per_attempt=20
    )
    assert sleeps[:5] == [2, 10, 30, 60, 60]
    first_cap = sleeps.index(300)
    waited = sum(sleeps[:first_cap]) + 20 * (first_cap + 1)
    assert 900 <= waited < 1000
    assert set(sleeps[first_cap:]) == {300}


def test_slow_failed_attempt_does_not_reset_the_schedule(monkeypatch):
    # 65s spent failing is not a 65s stream.
    sleeps = _drive_main(
        monkeypatch, reports=[_failed() for _ in range(4)], seconds_per_attempt=65
    )
    assert sleeps == [2, 10, 30, 60]


def test_time_offline_does_not_use_up_the_online_window(monkeypatch):
    offline = main.DeviceOfflineError({"online": 0})
    sleeps = _drive_main(
        monkeypatch,
        reports=[_failed(), offline, offline, offline, offline, _failed()],
        seconds_per_attempt=5,
    )
    assert sleeps == [2, 300, 300, 300, 300, 10]


def test_main_logs_one_summary_per_attempt(monkeypatch, caplog):
    good = SessionReport(
        started=0.0, online=1, connected=1.0, last_video=6650.0, ended=6653.0,
        end_reason="camera went silent",
    )
    with caplog.at_level(logging.INFO):
        _drive_main(monkeypatch, reports=[good, _failed()], seconds_per_attempt=90)
    lines = [r.getMessage() for r in caplog.records if "Attempt summary" in r.getMessage()]
    assert len(lines) == 2
    assert "streamed 1h50m" in lines[0] and "last video 3.0s before the end" in lines[0]
    assert "no answer within 12s" in lines[1] and "previous stream: 1h50m" in lines[1]


def test_host_sleep_is_reported(monkeypatch, caplog):
    wall = [5000.0]
    monkeypatch.setattr(main.time, "time", lambda: wall[0])
    monkeypatch.setattr(main.time, "monotonic", lambda: 100.0)
    steps = [0.5, 7200, None]  # normal jitter, a 2h sleep, stop

    async def fake_sleep(delay):
        step = steps.pop(0)
        if step is None:
            raise asyncio.CancelledError
        wall[0] += step

    monkeypatch.setattr(main.asyncio, "sleep", fake_sleep)
    with caplog.at_level(logging.WARNING), pytest.raises(asyncio.CancelledError):
        asyncio.run(main._host_sleep_watch())
    warnings = [r.getMessage() for r in caplog.records if "Clock jumped" in r.getMessage()]
    assert len(warnings) == 1 and "2h00m" in warnings[0]


def test_device_info_line():
    assert device_info_line({"firmwareId": "1.6.2", "wifiPowerLevel": 0, "serialNumber": "S"}) == (
        "firmware=1.6.2 wifiPowerLevel=0"
    )
    assert device_info_line(None) == "firmware=unknown wifiPowerLevel=unknown"


def test_fmt_duration():
    assert [fmt_duration(s) for s in (12, 754, 7554)] == ["12s", "12m34s", "2h05m"]


def _dropped(online=1):
    return SessionReport(
        started=0.0, online=online, signaling=1.0, ended=3.0,
        end_reason="signaling dropped (no close frame received or sent)",
    )


def test_signaling_drop_gets_one_quick_retry(monkeypatch):
    # Wedge from #32: unanswered offers, then a drop on every later attempt.
    sleeps = _drive_main(
        monkeypatch,
        reports=[_failed() for _ in range(4)] + [_dropped() for _ in range(4)],
        seconds_per_attempt=5,
    )
    assert sleeps == [2, 10, 30, 60, 2, 60, 2, 60]


def test_quick_retry_still_applies_after_the_online_window(monkeypatch):
    sleeps = _drive_main(
        monkeypatch, reports=[_failed()] + [_dropped() for _ in range(40)], seconds_per_attempt=5
    )
    assert sleeps[-4:] == [2, 300, 2, 300]


def test_no_quick_retry_unless_the_cloud_says_online(monkeypatch):
    sleeps = _drive_main(
        monkeypatch, reports=[_dropped(online=None) for _ in range(3)], seconds_per_attempt=5
    )
    assert sleeps == [2, 10, 30]


def test_drop_after_the_camera_showed_up_is_an_ordinary_failure():
    report = _dropped()
    assert report.dropped_before_camera
    report.peer_in = 2.0
    assert not report.dropped_before_camera
    assert not _failed().dropped_before_camera


def _taken_over():
    return SessionReport(
        started=0.0, online=1, connected=1.0, ended=30.0, end_reason=TAKEN_OVER
    )


def test_bridge_leaves_the_camera_to_another_viewer(monkeypatch):
    # Reconnecting at once froze the phone app. Also not counted as a failure.
    sleeps = _drive_main(
        monkeypatch,
        reports=[_failed(), _failed(), _taken_over(), _failed(), _taken_over()],
        seconds_per_attempt=30,
    )
    assert sleeps == [2, 10, 120, 2, 120]


@pytest.mark.parametrize("report, stops", [(_taken_over(), 0), (_failed(), 1)])
def test_stoplive_is_skipped_after_a_takeover(monkeypatch, report, stops):
    calls = []

    async def fake_connect(**kw):
        return report

    async def fake_stop(ticket):
        calls.append(ticket)

    _patch_common(monkeypatch, state={"online": 1})
    monkeypatch.setattr(main, "connect_and_stream", fake_connect)
    monkeypatch.setattr(main, "stop_live", fake_stop)
    assert asyncio.run(main.run_once(_SpyMqtt())) is report
    assert len(calls) == stops
