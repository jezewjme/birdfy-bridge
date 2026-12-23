"""What happened during one connection attempt, for one readable log line.

Filled in by webrtc_client.connect_and_stream() and logged by main(). Holds no
emails, serials or account ids, so the line is safe to share in a bug report.
"""
from __future__ import annotations

import time
from collections import Counter
from dataclasses import dataclass, field

TAKEN_OVER = "another viewer took the camera"


def fmt_duration(seconds: float) -> str:
    """12 -> '12s', 754 -> '12m34s', 7554 -> '2h05m'."""
    s = int(seconds)
    if s < 60:
        return f"{s}s"
    if s < 3600:
        return f"{s // 60}m{s % 60:02d}s"
    return f"{s // 3600}h{s % 3600 // 60:02d}m"


@dataclass
class SessionReport:
    """Times are time.monotonic() values, or None if that step never happened."""

    started: float = field(default_factory=time.monotonic)
    online: int | None = None  # the camera's cloud state just before the attempt
    signaling: float | None = None
    peer_in: float | None = None
    answer: float | None = None
    connected: float | None = None
    last_video: float | None = None
    ended: float | None = None
    end_reason: str | None = None
    # Signaling message types received after our offer went out.
    messages: Counter = field(default_factory=Counter)

    def mark(self, step: str) -> None:
        """Record the first time a step happens."""
        if getattr(self, step) is None:
            setattr(self, step, time.monotonic())

    def saw_video(self) -> None:
        self.last_video = time.monotonic()

    def end(self, reason: str) -> None:
        """Record why the session ended. The first reason wins; the rest is teardown."""
        if self.end_reason is None:
            self.end_reason = reason
            self.ended = time.monotonic()

    @property
    def dropped_before_camera(self) -> bool:
        """The signaling server hung up before the camera showed up."""
        return (
            self.signaling is not None
            and self.peer_in is None
            and self.connected is None
            and (self.end_reason or "").startswith("signaling")
        )

    @property
    def taken_over(self) -> bool:
        """Another viewer, such as the phone app, took the camera from us."""
        return self.end_reason == TAKEN_OVER

    def describe(self) -> str:
        ended = self.ended if self.ended is not None else time.monotonic()
        parts = []
        if self.connected is not None:
            parts.append(f"streamed {fmt_duration(ended - self.connected)}")
        else:
            parts.append("never connected")
        parts.append(f"ended: {self.end_reason or 'unknown'}")
        if self.connected is not None:
            parts.append(
                f"last video {ended - self.last_video:.1f}s before the end"
                if self.last_video is not None
                else "no video received"
            )
        steps = [
            f"{label} {t - self.started:.1f}s"
            for label, t in (
                ("signaling", self.signaling),
                ("camera seen", self.peer_in),
                ("answer", self.answer),
                ("connected", self.connected),
            )
            if t is not None
        ]
        parts.append("steps: " + (", ".join(steps) or "none"))
        got = ", ".join(f"{k} x{n}" for k, n in sorted(self.messages.items()))
        parts.append(f"received after offer: {got or 'nothing'}")
        return " | ".join(parts)
