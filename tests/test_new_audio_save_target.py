from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import numpy as np

from core.note_model import Note
from web_ui import Bridge


def _open(bridge: Bridge, audio: str) -> dict:
    decoded = SimpleNamespace(samples=np.zeros((32, 2), dtype=np.float32), sample_rate=44100, duration=32 / 44100)
    spec = SimpleNamespace(duration=decoded.duration, midi_min=12, midi_max=120, pitch_step=1.0)
    with (
        mock.patch.object(bridge, "_file_dialog", return_value=[audio]),
        mock.patch.object(bridge, "_prepare_audio_path", return_value=(decoded, spec)),
    ):
        return bridge.open_audio()


class NewAudioSaveTargetTests(unittest.TestCase):
    def test_opening_another_song_forgets_the_project_file(self):
        bridge = Bridge()
        bridge.project_path = str(Path("old/project.adopyhz").resolve())
        bridge.project_audio_reference = "old/encountered.ogg"
        bridge.audio_path = "old/encountered.ogg"
        state = _open(bridge, "new/hammer.ogg")
        self.assertIsNone(bridge.project_path)
        self.assertIsNone(state["projectPath"])

    def test_reopening_the_same_song_keeps_the_project_file(self):
        bridge = Bridge()
        bridge.project_path = str(Path("old/project.adopyhz").resolve())
        bridge.audio_path = "old/encountered.ogg"
        _open(bridge, "old/encountered.ogg")
        self.assertIsNotNone(bridge.project_path)

    def test_audio_for_a_project_without_audio_keeps_the_project_file(self):
        bridge = Bridge()
        bridge.project_path = str(Path("old/project.adopyhz").resolve())
        _open(bridge, "new/hammer.ogg")
        self.assertIsNotNone(bridge.project_path)

    def test_saving_over_another_songs_project_keeps_a_backup(self):
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "project.adopyhz"
            target.write_text(json.dumps({"audio_path": "encountered.ogg", "notes": []}), encoding="utf-8")
            original = target.read_bytes()
            bridge = Bridge()
            bridge.audio_path = str(Path(tmp) / "hammer.ogg")
            bridge.notes = [Note(0.0, 1.0, 69.0).normalized()]
            with mock.patch.object(bridge, "_remember_last_project"):
                bridge._save_project_path(str(target))
            backups = list(Path(tmp).glob("project.adopyhz.*.bak"))
            self.assertEqual(len(backups), 1)
            self.assertEqual(backups[0].read_bytes(), original)

    def test_saving_the_same_song_writes_no_backup(self):
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "project.adopyhz"
            target.write_text(json.dumps({"audio_path": "song.ogg", "notes": []}), encoding="utf-8")
            bridge = Bridge()
            bridge.audio_path = str(Path(tmp) / "song.ogg")
            with mock.patch.object(bridge, "_remember_last_project"):
                bridge._save_project_path(str(target))
            self.assertEqual(list(Path(tmp).glob("*.bak")), [])


if __name__ == "__main__":
    unittest.main()
