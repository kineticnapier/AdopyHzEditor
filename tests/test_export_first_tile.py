"""The exported chart starts right after the start tile, with speeds on the right tiles.

ADOFAI's angleData leaves out floor 0: angleData[k] is floor k+1, and a
SetSpeed on floor k sets the travel from floor k to k+1.  The exporter used
to begin with an extra straight tile and put every speed change one tile
before the angles it belongs to.  tile_travel_seconds reads a level the way
ADOFAI does, so it shows both.
"""

from __future__ import annotations

import unittest

from core.note_model import Note
from exporters.adofai import build_adofai_level
from exporters.adofai_kps import tile_travel_seconds


def hz(midi: float) -> float:
    return 440.0 * 2 ** ((midi - 69) / 12)


class ExportFirstTileTests(unittest.TestCase):
    def test_first_hz_tile_follows_the_start_tile(self):
        level, _stats = build_adofai_level([Note(0.0, 0.25, 69.0)], method="rabbit_zip")
        rows = tile_travel_seconds(level)
        # Floor 0 -> 1 is the lead-in; floor 1 -> 2 is already the note.
        self.assertAlmostEqual(1.0 / rows[1][2], hz(69.0), delta=hz(69.0) * 0.02)

    def test_speed_changes_with_the_angles_of_the_next_note(self):
        notes = [Note(0.0, 0.2, 69.0), Note(0.2, 0.4, 76.0)]
        level, _stats = build_adofai_level(notes, method="rabbit_zip", final_angle_mode="horizontal")
        rows = tile_travel_seconds(level)
        angles = [0.0] + [float(a) for a in level["angleData"]]
        # The note's horizontal final tile is where the second note's speed starts.
        boundary = next(f for f, _t, s in rows[2:] if abs(1.0 / s - hz(76.0)) / hz(76.0) < 0.02)
        self.assertAlmostEqual(angles[boundary] % 360.0, 0.0, places=6)
        before = next(s for f, _t, s in rows if f == boundary - 2)
        self.assertAlmostEqual(1.0 / before, hz(69.0), delta=hz(69.0) * 0.02)


if __name__ == "__main__":
    unittest.main()
