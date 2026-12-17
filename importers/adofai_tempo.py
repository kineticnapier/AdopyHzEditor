from __future__ import annotations

import math
from typing import Any

from core.tempo_map import normalize_tempo_map
from exporters.adofai_kps import tile_travel_seconds


def _fold_bpm(bpm: float) -> float:
    if not math.isfinite(bpm) or bpm <= 0:
        raise ValueError("invalid chart BPM")
    while bpm < 120:
        bpm *= 2
    while bpm > 240:
        bpm /= 2
    return bpm


def read_adofai_tempo(level: dict[str, Any]) -> list[dict[str, float]]:
    """Estimate musical tempo using absolute SetSpeed events and tile timing."""
    settings = level["settings"]
    offset = float(settings.get("offset", 0)) / 1000.0
    initial_bpm = _fold_bpm(float(settings["bpm"]))
    tiles = tile_travel_seconds(level, include_terminal=True)
    starts = {floor: start for floor, start, _ in tiles}
    origin = tiles[1][1] if len(tiles) > 1 else 0.0
    # At the same floor the final BPM event wins, as in the timing simulation.
    events: dict[int, float] = {}
    for action in level.get("actions", []):
        if (
            isinstance(action, dict)
            and action.get("eventType") == "SetSpeed"
            and action.get("speedType", "Bpm") == "Bpm"
        ):
            floor = int(action.get("floor", 0))
            if floor in starts:
                events[floor] = _fold_bpm(float(action["beatsPerMinute"]))
    changes = [(starts[floor] - origin + offset, bpm) for floor, bpm in sorted(events.items())]
    if not math.isfinite(offset) or any(not math.isfinite(time) for time, _ in changes):
        raise ValueError("invalid chart time")
    candidates = {min(offset, changes[0][0]) if changes else offset: initial_bpm}
    candidates.update(changes)
    segments: list[dict[str, float]] = []
    for time, bpm in sorted(candidates.items()):
        if not segments or abs(segments[-1]["bpm"] - bpm) > 0.01:
            segments.append({"time": time, "bpm": bpm})
    return normalize_tempo_map(segments)
