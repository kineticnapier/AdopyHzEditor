from __future__ import annotations

import json
from pathlib import Path
import struct
import tempfile
import unittest
from unittest.mock import patch

import numpy as np

from core.note_model import Note
from core.project_io import load_project, save_project
from core.tempo_map import TempoMap
from importers.adofai_tempo import read_adofai_tempo
from web_ui import Bridge


# Same fixture as frontend/tests/tempoMap.test.ts.
SEGMENTS = [
    {"time": 0.25, "bpm": 120},
    {"time": 1.375, "bpm": 240},
    {"time": 2.125, "bpm": 60},
]


class TempoMapTests(unittest.TestCase):
    def test_continuous_beat_coordinates_and_snap_at_boundary(self):
        tempo = TempoMap(SEGMENTS)
        for time, beat in ((0, -0.5), (0.25, 0), (1.25, 2), (1.375, 2.25), (2.125, 5.25), (3.875, 7)):
            self.assertAlmostEqual(tempo.beat_at(time), beat)
            self.assertAlmostEqual(tempo.time_at(beat), time)
            self.assertAlmostEqual(tempo.time_at(tempo.beat_at(time)), time)
        self.assertEqual(tempo.snap(1.374, 2), 1.25)
        self.assertEqual(tempo.snap(1.375, 2), 1.4375)
        self.assertEqual(tempo.snap(1.376, 2), 1.4375)
        self.assertEqual(tempo.snap(1.375, 4), 1.375)
        self.assertEqual(tempo.grid_lines(0.9, 1.65, 2), [
            (2, 0.75), (3, 1), (4, 1.25), (5, 1.4375), (6, 1.5625), (7, 1.6875),
        ])

    def test_long_grid_is_bounded(self):
        tempo = TempoMap([{"time": 0, "bpm": 9999}, {"time": 10, "bpm": 10000}])
        lines = tempo.grid_lines(0, 36000, 64)
        self.assertGreater(len(lines), 1000)
        self.assertLessEqual(len(lines), 2000)
        self.assertEqual(lines[0], (0, 0))
        self.assertLessEqual(tempo.beat_at(lines[-1][1]), tempo.beat_at(36001))

    def test_one_segment_matches_legacy_snap_quantize_and_metronome(self):
        legacy, mapped = Bridge(), Bridge()
        legacy.update_settings({"bpm": 231.5, "offsetMs": 125})
        mapped.update_settings({"tempoMap": [{"time": 0.125, "bpm": 231.5}]})
        for bridge in (legacy, mapped):
            bridge.update_settings({"snapEnabled": True, "snapDiv": 7, "metronomeEnabled": True})
            bridge.notes = [Note(0.46, 1.4, 60), Note(2.0, 2.001, 62)]
        for time in (0, 0.1, 0.125, 0.142, 0.87, 2.5):
            self.assertEqual(legacy._snap_time(time), mapped._snap_time(time))
        self.assertEqual(legacy.quantize_notes([0, 1])["notes"], mapped.quantize_notes([0, 1])["notes"])
        positions = np.arange(44100, dtype=float)
        mixes = []
        for bridge in (legacy, mapped):
            mix = np.zeros((len(positions), 1), dtype=np.float32)
            bridge.player._mix_metronome(mix, positions)
            mixes.append(mix)
        self.assertTrue(np.any(mixes[0]))
        np.testing.assert_array_equal(*mixes)

    def test_editor_and_metronome_use_map_after_a_change(self):
        bridge = Bridge()
        bridge.update_settings({
            "tempoMap": SEGMENTS, "snapEnabled": True, "snapDiv": 2, "metronomeEnabled": True,
        })
        note = bridge.add_note(1.374, 1.376, 60)["notes"][0]
        self.assertEqual((note["start"], note["end"]), (1.25, 1.4375))
        bridge.notes = [Note(1.374, 1.376, 60)]
        note = bridge.quantize_notes([0])["notes"][0]
        self.assertEqual((note["start"], note["end"]), (1.25, 1.4375))
        player = bridge.player
        player.sr = 8000
        positions = np.arange(3 * player.sr, dtype=float)
        mix = np.zeros((len(positions), 1), dtype=np.float32)
        with patch.object(player, "_click_wave", return_value=np.ones((1, 1), dtype=np.float32)):
            player._mix_metronome(mix, positions)
        self.assertEqual(np.flatnonzero(mix).tolist(), [2000, 6000, 10000, 12500, 14500, 16500, 23000])

    def test_project_round_trip_and_loading_old_project_clears_map(self):
        bridge = Bridge()
        bridge.update_settings({"tempoMap": SEGMENTS})
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "tempo.adopyhz"
            bridge._save_project_path(str(path))
            self.assertEqual(load_project(path)[2]["tempo_map"], [[row["time"], row["bpm"]] for row in SEGMENTS])
            old_path = Path(tmp) / "old.adopyhz"
            save_project(old_path, audio_path=None, notes=[], settings={"grid_bpm": 120, "grid_offset_ms": 250})
            self.assertEqual(bridge._load_project_path(str(old_path))["settings"]["tempoMap"], [])
            self.assertEqual(TempoMap.from_settings(bridge.settings).beat_at(0.75), 1)
            self.assertEqual(bridge._load_project_path(str(path))["settings"]["tempoMap"], SEGMENTS)

    def test_invalid_maps_reject_entire_settings_batch_and_project_load(self):
        bridge = Bridge()
        bridge.update_settings({"tempoMap": SEGMENTS})
        baseline = bridge.get_state()
        bad_maps = (
            [[1, 120], [0, 120]], [[0, 120], [0, 121]], [[float("nan"), 120]],
            [[0, 0]], [[0, 10001]], [[0, float("inf")]], [[False, 120]], None,
            [[i, 120] for i in range(4097)],
        )
        with tempfile.TemporaryDirectory() as tmp:
            project = Path(tmp) / "bad.adopyhz"
            for value in bad_maps:
                with self.subTest(first=str(value)[:80]):
                    with self.assertRaises(ValueError):
                        bridge.update_settings({"volume": 12, "tempoMap": value})
                    save_project(project, audio_path=None, notes=[], settings={"tempo_map": value, "song_volume": 12})
                    with self.assertRaises(ValueError):
                        bridge._load_project_path(str(project))
                    self.assertEqual(bridge.get_state(), baseline)

    def test_adofai_absolute_events_fold_and_multipliers_only_affect_travel(self):
        level = {
            "settings": {"bpm": 300, "offset": 125},
            "angleData": [0, 0, 0, 0, 0],
            "actions": [
                {"floor": 1, "eventType": "SetSpeed", "speedType": "Multiplier", "bpmMultiplier": 2},
                {"floor": 2, "eventType": "SetSpeed", "speedType": "Bpm", "beatsPerMinute": 150},
                {"floor": 3, "eventType": "SetSpeed", "speedType": "Bpm", "beatsPerMinute": 400},
                {"floor": 5, "eventType": "SetSpeed", "speedType": "Bpm", "beatsPerMinute": 180},
            ],
        }
        rows = read_adofai_tempo(level)
        self.assertEqual([row["bpm"] for row in rows], [150, 200, 180])
        np.testing.assert_allclose([row["time"] for row in rows], [0.125, 0.625, 0.925])
        bridge = Bridge()
        bridge.notes = [Note(0.5, 1.0, 60)]
        baseline = bridge.get_state()
        with tempfile.TemporaryDirectory() as tmp:
            chart = Path(tmp) / "level.adofai"
            chart.write_text(json.dumps(level), encoding="utf-8-sig")
            with patch.object(bridge, "_dialog", return_value=str(chart)):
                self.assertEqual(bridge.pick_adofai_tempo_dialog()["tempoMap"], rows)
        self.assertEqual(bridge.get_state(), baseline)

    def test_midi_dialogs_install_tempos_at_note_time_coordinates(self):
        midi_events = bytes.fromhex(
            "00 ff 51 03 07 a1 20 "  # 120 BPM at tick 0.
            "83 60 ff 51 03 03 d0 90 "  # 240 BPM at tick 480.
            "00 90 3c 64 83 60 80 3c 00 00 ff 2f 00"
        )
        midi = b"MThd" + struct.pack(">IHHH", 6, 0, 1, 480)
        midi += b"MTrk" + struct.pack(">I", len(midi_events)) + midi_events
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "tempo.mid"
            path.write_bytes(midi)
            for selected_tracks in (False, True):
                with self.subTest(selected_tracks=selected_tracks):
                    bridge = Bridge()
                    with patch.object(bridge, "_dialog", return_value=str(path)):
                        if selected_tracks:
                            picked = bridge.pick_midi_tracks_dialog()
                            state = bridge.import_midi_tracks([picked["tracks"][0]["index"]])
                        else:
                            state = bridge.import_midi_dialog()
                    self.assertEqual(state["settings"]["tempoMap"], [
                        {"time": 0.0, "bpm": 120.0}, {"time": 0.5, "bpm": 240.0},
                    ])
                    note = state["notes"][0]
                    self.assertEqual((note["start"], note["end"]), (0.5, 0.75))
