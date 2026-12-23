"""Mic vs game peak detector for the streamer's local audio agent.

Input levels are dB (OBS mul converted, or Streamlabs peak). No OBS imports.
"""
from __future__ import annotations

import math
from dataclasses import dataclass

HOLD_SEC = 60.0
CLEAR_SEC = 8.0
MIC_SPEAKING_DB = -40.0
GAME_SILENT_DB = -50.0
GAME_LOUDER_DELTA_DB = 8.0

PROBLEM_GAME_LOUDER = "game_louder"
PROBLEM_GAME_INAUDIBLE = "game_inaudible"
EVENT_RESOLVED = "resolved"
EVENT_STREAM_ENDED = "stream_ended"


def mul_to_db(mul: float) -> float:
    if mul <= 1e-8:
        return -120.0
    return 20.0 * math.log10(mul)


def peak_db_from_mul_channels(levels: object) -> float:
    """OBS InputVolumeMeters: per channel [mag, peak, inputPeak] as mul."""
    peak = 0.0
    if not isinstance(levels, list):
        return -120.0
    for ch in levels:
        if isinstance(ch, (list, tuple)) and len(ch) >= 2:
            try:
                peak = max(peak, float(ch[1]))
            except (TypeError, ValueError):
                continue
        else:
            try:
                peak = max(peak, float(ch))
            except (TypeError, ValueError):
                continue
    return mul_to_db(peak)


def peak_db_from_streamlabs(peak: object) -> float:
    vals: list[float] = []
    if isinstance(peak, list):
        for item in peak:
            try:
                vals.append(float(item))
            except (TypeError, ValueError):
                continue
    else:
        try:
            vals.append(float(peak))  # type: ignore[arg-type]
        except (TypeError, ValueError):
            return -120.0
    if not vals:
        return -120.0
    best = max(vals)
    if best <= -65000:
        return -120.0
    return best


@dataclass
class AudioWatchDetector:
    hold_sec: float = HOLD_SEC
    clear_sec: float = CLEAR_SEC
    problem: str = ""
    _pending: str = ""
    _pending_since: float | None = None
    _clear_since: float | None = None

    def reset(self) -> None:
        self.problem = ""
        self._pending = ""
        self._pending_since = None
        self._clear_since = None

    def feed(
        self,
        now: float,
        *,
        live: bool,
        mic_db: float,
        game_db: float,
        game_muted: bool,
    ) -> str | None:
        """Return an event when state changes, else None."""
        if not live:
            if self.problem:
                self.reset()
            else:
                self._pending = ""
                self._pending_since = None
                self._clear_since = None
            return None

        observed = _observe(mic_db, game_db, game_muted)
        if self.problem:
            if observed == self.problem:
                self._clear_since = None
                return None
            if self._clear_since is None:
                self._clear_since = now
                return None
            if now - self._clear_since >= self.clear_sec:
                self.reset()
                return EVENT_RESOLVED
            return None

        if not observed:
            self._pending = ""
            self._pending_since = None
            return None
        if observed != self._pending:
            self._pending = observed
            self._pending_since = now
            return None
        started = self._pending_since if self._pending_since is not None else now
        if now - started >= self.hold_sec:
            self.problem = observed
            self._pending = ""
            self._pending_since = None
            self._clear_since = None
            return observed
        return None


def _observe(mic_db: float, game_db: float, game_muted: bool) -> str:
    if game_muted or game_db <= GAME_SILENT_DB:
        return PROBLEM_GAME_INAUDIBLE
    if mic_db >= MIC_SPEAKING_DB and (game_db - mic_db) >= GAME_LOUDER_DELTA_DB:
        return PROBLEM_GAME_LOUDER
    return ""
