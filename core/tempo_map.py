"""Continuous beat coordinates for a piecewise-constant song tempo."""

from __future__ import annotations

from bisect import bisect_right
from collections.abc import Iterator
import math
from typing import Any

MAX_TEMPO_SEGMENTS = 4096
MAX_GRID_LINES = 2000
MAX_GRID_INDEX = 2**53 - 1  # Also exactly representable by TypeScript's number.


def normalize_tempo_map(value: Any) -> list[dict[str, float]]:
    """Validate a settings map or its on-disk list of pairs."""
    if not isinstance(value, list) or len(value) > MAX_TEMPO_SEGMENTS:
        raise ValueError("invalid tempo map length")
    rows: list[dict[str, float]] = []
    previous_time = -math.inf
    previous_period = 0.0
    beats = 0.0
    for row in value:
        if isinstance(row, dict):
            time, bpm = row.get("time"), row.get("bpm")
        elif isinstance(row, list) and len(row) == 2:
            time, bpm = row
        else:
            raise ValueError("invalid tempo segment")
        if type(time) not in (int, float) or type(bpm) not in (int, float):
            raise ValueError("invalid tempo segment numbers")
        time, bpm = float(time), float(bpm)
        if not math.isfinite(time) or time <= previous_time or not 1 <= bpm <= 10000:
            raise ValueError("invalid tempo segment bounds or order")
        if rows:
            next_beat = beats + (time - previous_time) / previous_period
            if not math.isfinite(next_beat) or next_beat <= beats:
                raise ValueError("invalid tempo segment beat position")
            beats = next_beat
        rows.append({"time": time, "bpm": bpm})
        previous_time, previous_period = time, 60.0 / bpm
    return rows


class TempoMap:
    def __init__(
        self, segments: list[dict[str, float]] | None = None, *, bpm: float = 175.0, offset_sec: float = 0.0
    ) -> None:
        rows = segments or [{"time": offset_sec, "bpm": bpm}]
        self.times = tuple(row["time"] for row in rows)
        self.bpms = tuple(row["bpm"] for row in rows)
        self.periods = tuple(60.0 / bpm for bpm in self.bpms)
        beats = [0.0]
        for i in range(1, len(rows)):
            beats.append(beats[-1] + (self.times[i] - self.times[i - 1]) / self.periods[i - 1])
        self.beats = tuple(beats)

    @classmethod
    def from_settings(cls, settings: dict[str, Any]) -> TempoMap:
        return cls(
            settings.get("tempoMap"),
            bpm=float(settings.get("bpm", 175.0)),
            offset_sec=float(settings.get("offsetMs", 0.0)) / 1000.0,
        )

    @property
    def origin(self) -> float:
        return self.times[0]

    def beat_at(self, time: float) -> float:
        i = max(0, bisect_right(self.times, time) - 1)
        return self.beats[i] + (time - self.times[i]) / self.periods[i]

    def time_at(self, beat: float) -> float:
        i = max(0, bisect_right(self.beats, beat) - 1)
        return self.times[i] + (beat - self.beats[i]) * self.periods[i]

    def snap(self, time: float, div: int = 1) -> float:
        if len(self.times) == 1:
            # Preserve the original floating-point operation order at ties.
            step = self.periods[0] / div
            index = (time - self.origin) / step
            return self.origin + math.floor(index + 0.5) * step if abs(index) <= MAX_GRID_INDEX else time
        index = self.beat_at(time) * div
        if abs(index) > MAX_GRID_INDEX:
            return time
        integer = math.floor(index)
        return self.time_at((integer + (index - integer >= 0.5)) / div)

    def shift(self, time: float, subdivisions: int, div: int) -> float:
        """Move by a grid interval, even when that interval crosses a change."""
        if len(self.times) == 1:
            return time + subdivisions * (self.periods[0] / div)
        return self.time_at(self.beat_at(time) + subdivisions / div)

    def _grid_bounds(self, start: float, end: float, div: int) -> tuple[int, int, float] | None:
        low, high = self.beat_at(start) * div, self.beat_at(end) * div
        if (
            end < start or div <= 0
            or not all(math.isfinite(x) and abs(x) <= MAX_GRID_INDEX for x in (low, high))
        ):
            return None
        span = (end - start) / self.periods[0] * div if len(self.times) == 1 else high - low
        return math.floor(low), math.ceil(high), span

    def grid_lines(
        self, start: float, end: float, div: int = 1, *, max_lines: int = MAX_GRID_LINES
    ) -> list[tuple[int, float]]:
        """Return (subdivision index, seconds), padded by adjacent grid lines."""
        bounds = self._grid_bounds(start, end, div)
        if bounds is None or max_lines <= 0:
            return []
        first, last, span = bounds
        # Anchor decimation to beat zero so panning does not shift the grid.
        stride = max(1, math.ceil((math.ceil(span) + 2) / max_lines))
        aligned = -(-first // stride) * stride
        count = min(max_lines, (last - aligned) // stride + 1)
        return [
            (index, self.time_at(index / div))
            for index in range(aligned, aligned + count * stride, stride)
        ]

    def click_samples(self, start_sample: float, end_sample: float, sr: int) -> Iterator[int]:
        """Yield every beat in an audio window at its rounded sample index."""
        bounds = self._grid_bounds((start_sample - 0.5) / sr, (end_sample + 0.5) / sr, 1)
        if bounds is None:
            return
        first, last, _ = bounds
        if len(self.times) == 1:
            # Match the constant-tempo player's sample rounding exactly.
            beat_samples = sr * 60.0 / self.bpms[0]
            if beat_samples > 1:
                origin_sample = self.origin * sr
                for beat in range(first, last + 1):
                    yield round(origin_sample + beat * beat_samples)
        else:
            for beat in range(first, last + 1):
                yield round(self.time_at(beat) * sr)
