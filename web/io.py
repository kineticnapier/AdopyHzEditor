from __future__ import annotations

import json
import math
from datetime import datetime
from pathlib import Path
from typing import Any

import webview

from exporters.adofai import build_adofai_level
from exporters.adofai_append import load_adofai_text
from exporters.midi import export_midi
from importers.adofai_tempo import read_adofai_tempo
from importers.midi import cleanup_imported_midi_notes, import_midi
from core.note_model import Note
from core.project_io import load_project, save_project
from i18n import tr


def _backup_if_other_song(target: Path, audio_reference: str | None) -> None:
    """Keep a copy before a save would replace a project made for another song."""
    if not target.is_file():
        return
    try:
        saved = json.loads(target.read_text(encoding="utf-8")).get("audio_path")
    except (OSError, ValueError, AttributeError):
        return
    if not saved or not audio_reference or Path(str(saved)).name == Path(audio_reference).name:
        return
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    target.with_name(f"{target.name}.{stamp}.bak").write_bytes(target.read_bytes())

AUDIO_FILE_TYPES = ("音声ファイル (*.wav;*.mp3;*.ogg;*.flac;*.m4a;*.aac)", "すべてのファイル (*.*)")
PROJECT_FILE_TYPES = ("AdopyHzEditorプロジェクト (*.adopyhz;*.ahe.json)", "JSON (*.json)", "すべてのファイル (*.*)")
MIDI_FILE_TYPES = ("MIDIファイル (*.mid;*.midi)", "すべてのファイル (*.*)")
ADOF_FILE_TYPES = ("ADOFAI譜面 (*.adofai)", "すべてのファイル (*.*)")


# One canonical settings baseline is used both for a fresh Bridge and when
# restoring an older project that omits newer keys. Missing project fields must
# never inherit values from the previously-open document.
DEFAULT_EDITOR_SETTINGS: dict[str, Any] = {
    "volume": 85,
    "speed": 1.0,
    "notePreview": True,
    "previewVolume": 20,
    "previewOctave": 0,
    "previewSound": "sine",
    "exportOctave": 0,
    "exportSemitone": 0,
    "gridEnabled": False,
    "metronomeEnabled": False,
    "bpm": 175.0,
    "offsetMs": 0.0,
    "tempoMap": [],
    "metronomeVolume": 35,
    "snapEnabled": False,
    "snapDiv": 1,
    "contrast": 115,
    "gamma": 75,
    "enhance": True,
    "displayMode": "wavetone",
    "harmonics": "off",
    "colormap": "magma",
    "analysisProfile": "Normal",
    "cqtResolution": "profile default",
    "analysisSource": "cqt",
    "spectrumThreshold": 2.0,
    "spectrumOpacity": 70,
    "spectrumLayerMode": "both",
    "curveShape": "ease",
    "curveInterpolation": "bezier_pitch",
    "targetAngle": 165.0,
    # Layers switched off: excluded from playback and export.  "" = notes
    # without a layer.
    "mutedLayers": [],
}


# Keep the on-disk key, Web UI setting key, and saved value type together so
# adding a setting cannot update the save path without also updating restore.
PROJECT_SETTING_FIELDS: tuple[tuple[str, str, type], ...] = (
    ("grid_bpm", "bpm", float),
    ("grid_offset_ms", "offsetMs", float),
    ("tempo_map", "tempoMap", list),
    ("grid_enabled", "gridEnabled", bool),
    ("metronome_enabled", "metronomeEnabled", bool),
    ("metronome_volume", "metronomeVolume", int),
    ("snap_enabled", "snapEnabled", bool),
    ("snap_div", "snapDiv", int),
    ("preview_octave", "previewOctave", int),
    ("export_octave", "exportOctave", int),
    ("export_semitone", "exportSemitone", int),
    ("note_volume", "previewVolume", int),
    ("note_sound_enabled", "notePreview", bool),
    ("note_instrument", "previewSound", str),
    ("song_volume", "volume", int),
    ("playback_speed", "speed", float),
    ("analysis_profile", "analysisProfile", str),
    ("cqt_resolution", "cqtResolution", str),
    ("analysis_source", "analysisSource", str),
    ("spectrum_threshold", "spectrumThreshold", float),
    ("spectrum_opacity", "spectrumOpacity", int),
    ("spectrum_layer_mode", "spectrumLayerMode", str),
    ("display_mode", "displayMode", str),
    ("cmap", "colormap", str),
    ("contrast", "contrast", int),
    ("gamma", "gamma", int),
    ("enhance", "enhance", bool),
    ("harmonics", "harmonics", str),
    ("curve_shape", "curveShape", str),
    ("curve_interpolation", "curveInterpolation", str),
    ("target_angle", "targetAngle", float),
    ("muted_layers", "mutedLayers", list),
)

# Older desktop projects used this name before preview_octave was introduced.
PROJECT_SETTING_ALIASES = {"note_octave": "previewOctave"}


def _midi_tempo_map(result: Any) -> list[dict[str, float]] | None:
    if getattr(result, "explicit_tempo_event_count", 0):
        return result.tempo_map()
    return None


class IOMixin:
    def _normalized_project_settings(self, data: dict[str, Any]) -> dict[str, Any]:
        settings = dict(DEFAULT_EDITOR_SETTINGS)
        for project_key, setting_key, _value_type in PROJECT_SETTING_FIELDS:
            if project_key in data and setting_key in settings:
                settings[setting_key] = self._normalize_setting(setting_key, data[project_key])
        canonical_keys_present = {
            setting_key
            for project_key, setting_key, _value_type in PROJECT_SETTING_FIELDS
            if project_key in data
        }
        for project_key, setting_key in PROJECT_SETTING_ALIASES.items():
            # A legacy alias fills a missing setting; it must not override a
            # newer canonical field when both occur in the same project.
            if project_key in data and setting_key in settings and setting_key not in canonical_keys_present:
                settings[setting_key] = self._normalize_setting(setting_key, data[project_key])
        return settings

    def _project_settings(self) -> dict[str, Any]:
        s = self.settings
        saved = {project_key: value_type(s[setting_key]) for project_key, setting_key, value_type in PROJECT_SETTING_FIELDS}
        saved["tempo_map"] = [[row["time"], row["bpm"]] for row in s["tempoMap"]]
        saved["web_ui"] = True
        # Workspace bounds are document metadata rather than user preferences.
        # Keeping them in the existing settings object preserves project-format
        # compatibility while allowing blank workspaces to round-trip exactly.
        saved["workspace_duration"] = float(self.duration)
        saved["workspace_midi_min"] = int(self.midi_min)
        saved["workspace_midi_max"] = int(self.midi_max)
        return saved

    def _apply_project_settings(self, data: dict[str, Any]) -> None:
        self.settings = self._normalized_project_settings(data)
        self._apply_player_settings()

    def _save_project_path(self, path: str) -> dict[str, Any]:
        if not Path(path).suffix:path+=".adopyhz"
        with self._lock:
            # Keep an unresolved project audio reference until the user relinks
            # or explicitly creates a derived audio-less workspace.
            audio_reference = self.audio_path or self.project_audio_reference
            _backup_if_other_song(Path(path), audio_reference)
            save_project(path,audio_path=audio_reference,notes=self.notes,settings=self._project_settings());self.project_path=str(Path(path).resolve());self._saved_checkpoint=self._document_checkpoint();self._dirty=False;self._status=tr("msg.saved", name=Path(path).name);state=self._state_dict()
        self._remember_last_project(path)
        return state

    def save_project_dialog(self) -> dict[str, Any]:
        """Save in place when possible; ask for a path only for new projects."""
        with self._lock:
            path = self.project_path
        if path:
            return self._save_project_path(path)
        return self.save_project_as_dialog()

    def save_project_as_dialog(self) -> dict[str, Any]:
        with self._lock:
            filename = Path(self.project_path).name if self.project_path else "project.adopyhz"
        path=self._dialog(webview.FileDialog.SAVE,file_types=PROJECT_FILE_TYPES,save_filename=filename)
        if not path:return self.get_state()
        return self._save_project_path(path)

    def load_project_dialog(self) -> dict[str, Any]:
        path=self._dialog(webview.FileDialog.OPEN,file_types=PROJECT_FILE_TYPES)
        if not path:return self.get_state()
        return self._load_project_path(path)

    def _remember_last_project(self, path: str) -> None:
        """環境設定 keeps the last project to reopen it; the core bridge does not."""

    def _load_project_path(self, path: str) -> dict[str, Any]:
        audio_path,notes,settings=load_project(path)
        prepared_notes=[n.normalized() for n in notes]
        # Reject non-finite values before replacing the document or clearing
        # Undo/Redo. Note.normalized() preserves NaN/Infinity from JSON.
        for note in prepared_notes:
            for value in (
                note.start, note.end, note.midi, note.midi_end,
                note.ctrl1_midi, note.ctrl2_midi, note.target_angle,
            ):
                if value is not None and not math.isfinite(float(value)):
                    raise ValueError("project note contains a non-finite numeric value")
        prepared_settings=self._normalized_project_settings(settings)
        prepared_audio=None
        # Validate audio-less workspace metadata before replacing the current
        # document or clearing its Undo/Redo history. Corrupt numeric fields in
        # an imported project must not leave the previous project half-loaded.
        workspace_bounds: tuple[float, int, int] | None = None
        if not (audio_path and Path(audio_path).exists()):
            note_end = max((n.end for n in prepared_notes), default=0.0)
            saved_duration = settings.get("workspace_duration")
            if saved_duration is None:
                workspace_duration = max(60.0, note_end)
            else:
                parsed_duration = float(saved_duration)
                if not math.isfinite(parsed_duration):
                    raise ValueError("workspace_duration must be finite")
                workspace_duration = max(1.0, parsed_duration, note_end)
            saved_midi_min = settings.get("workspace_midi_min")
            saved_midi_max = settings.get("workspace_midi_max")
            if saved_midi_min is None or saved_midi_max is None:
                workspace_midi_min, workspace_midi_max = 12, 120
            else:
                workspace_midi_min = max(0, min(127, int(saved_midi_min)))
                workspace_midi_max = max(0, min(127, int(saved_midi_max)))
                if workspace_midi_max <= workspace_midi_min:
                    workspace_midi_max = min(127, workspace_midi_min + 1)
                    if workspace_midi_max <= workspace_midi_min:
                        workspace_midi_min = max(0, workspace_midi_max - 1)
            workspace_bounds = (workspace_duration, workspace_midi_min, workspace_midi_max)

        source_request=self._reserve_source_request()
        if audio_path and Path(audio_path).exists():
            with self._lock:self._busy=True
            try:
                # Respect the project's requested analysis source while keeping
                # project replacement transactional. Supported Direct sources
                # are restored as explicit-analysis pending rather than silently
                # building CQT; unsupported sources alone fall back to CQT.
                prepared_audio=self._prepare_requested_audio_path(
                    audio_path,
                    settings=prepared_settings,
                )
            finally:
                with self._lock:self._busy=False


        with self._lock:
            if source_request != self._source_generation:
                return self._state_dict()
            self.notes=prepared_notes
            self._undo_stack.clear();self._redo_stack.clear()
            self.settings=prepared_settings
            self.project_path=str(Path(path).resolve())
            self.project_audio_reference=str(audio_path) if audio_path else None
            self._dirty=False
            self._status=tr("msg.loaded", name=Path(path).name)
            if prepared_audio is not None and audio_path:
                decoded,spec,analysis_stats,analysis_kind=prepared_audio
                self._commit_prepared_audio(
                    audio_path,
                    decoded,
                    spec,
                    source_generation=source_request,
                    analysis_stats=analysis_stats,
                    direct_pending=analysis_kind=="direct_pending",
                )
                self._apply_player_settings()
                self._sync_notes_to_player()
                if analysis_kind=="direct_pending":
                    self._status=tr("msg.loaded_with_audio_pending", name=Path(path).name)
                elif analysis_kind=="fallback":
                    self._status=tr("msg.loaded_with_audio_fallback", name=Path(path).name)
                else:
                    self._status=tr("msg.loaded_with_audio", name=Path(path).name)
            else:
                self._detach_active_audio()
                assert workspace_bounds is not None
                self.duration, self.midi_min, self.midi_max = workspace_bounds
                self.pitch_step=1.0;self.player.clear_audio();self._apply_player_settings();self._sync_notes_to_player()
                if audio_path:
                    self._status=tr("msg.audio_missing", name=Path(path).name)
                else:
                    self._status=tr("msg.loaded_notes", name=Path(path).name)
            self._saved_checkpoint=self._document_checkpoint();self._dirty=False
        self._remember_last_project(path)
        return self.get_state()

    def relink_project_audio_dialog(self) -> dict[str, Any]:
        with self._lock:
            if not self.project_path:
                self._status=tr("msg.load_project_first")
                return self._state_dict()

        path=self._dialog(webview.FileDialog.OPEN,file_types=AUDIO_FILE_TYPES)
        if not path:return self.get_state()
        source=str(Path(path).resolve())

        with self._lock:self._busy=True
        try:
            self._load_audio_path(source,analyze=True)
            with self._lock:
                # Rebuild preview notes because the audio sample rate may have changed.
                self._sync_notes_to_player();self._dirty=True
                suffix = (
                    tr("msg.direct_pending_suffix")
                    if bool(self.analysis_stats.get("pending"))
                    else ""
                )
                self._status=tr("msg.relinked", name=Path(source).name, suffix=suffix)
        finally:
            with self._lock:self._busy=False
        return self.get_state()

    def _shifted_export_notes(self) -> list[Note]:
        semitones=int(self.settings["exportOctave"])*12+int(self.settings["exportSemitone"]);return[n.with_pitch_offset(semitones) for n in self._active_notes()]

    def import_midi_dialog(self) -> dict[str, Any]:
        path=self._dialog(webview.FileDialog.OPEN,file_types=MIDI_FILE_TYPES)
        if not path:return self.get_state()
        result = import_midi(path)
        return self._apply_imported_midi_notes(result.notes, _midi_tempo_map(result))

    def pick_adofai_tempo_dialog(self) -> dict[str, Any] | None:
        path = self._dialog(webview.FileDialog.OPEN, file_types=ADOF_FILE_TYPES)
        if not path:
            return None
        try:
            segments = read_adofai_tempo(load_adofai_text(Path(path).read_text(encoding="utf-8-sig")))
        except (OSError, TypeError, ValueError, OverflowError, KeyError, AttributeError) as exc:
            raise ValueError(tr("msg.tempo_chart_failed")) from exc
        return {"tempoMap": segments, "status": tr("msg.tempo_chart_loaded", count=len(segments))}

    def pick_midi_tracks_dialog(self) -> dict[str, Any]:
        """Choose a MIDI file and describe its tracks without importing yet.

        The chosen path stays in the backend; ``import_midi_tracks`` imports
        from it, so the UI never passes a file path back.
        """
        path = self._dialog(webview.FileDialog.OPEN, file_types=MIDI_FILE_TYPES)
        if not path:
            return {"cancelled": True}
        result = import_midi(path)
        self._pending_midi_path = str(path)
        tracks = [
            {
                "index": int(info.index),
                "name": info.label or info.name or f"Track {info.index + 1}",
                "channels": [int(c) + 1 for c in info.channels],
                "noteCount": int(info.note_count),
                "lowest": info.lowest,
                "highest": info.highest,
                "drums": bool(info.looks_like_drums),
            }
            for info in result.tracks
            if info.note_count > 0
        ]
        return {"cancelled": False, "fileName": Path(path).name, "tracks": tracks}

    def import_midi_tracks(self, track_indices: list[int], merge_duplicates: bool = False) -> dict[str, Any]:
        """Import only the chosen tracks of the file picked by ``pick_midi_tracks_dialog``.

        Every note keeps its track name as its layer, so layers can be switched
        on and off later.  ``merge_duplicates`` instead merges the same pitch
        sounding on several layers at once into one note right away (the merged
        note keeps the first note's layer); export merges duplicates among the
        active layers anyway.
        """
        path = getattr(self, "_pending_midi_path", None)
        if not path:
            raise ValueError(tr("msg.no_midi_file"))
        indices: set[int] = set()
        for value in track_indices or []:
            if isinstance(value, bool) or not isinstance(value, (int, float)) or float(value) != int(value):
                raise ValueError(tr("msg.bad_track_index"))
            indices.add(int(value))
        if not indices:
            with self._lock:
                self._status = tr("msg.no_tracks_chosen")
                return self._state_dict()
        result = import_midi(path, track_indices=indices)
        self._pending_midi_path = None
        notes = result.notes
        merged = 0
        if merge_duplicates:
            # Only merge same-pitch overlaps; keep short and quiet notes.
            notes, cleanup = cleanup_imported_midi_notes(
                notes, same_pitch_overlap_mode="merge", min_duration_seconds=0.0, min_velocity=0,
            )
            merged = int(cleanup.merged_notes)
        state = self._apply_imported_midi_notes(notes, _midi_tempo_map(result))
        if merged:
            with self._lock:
                self._status += tr("msg.midi_merged_suffix", count=merged)
                state["status"] = self._status
        return state

    def _apply_imported_midi_notes(
        self, imported: list[Any], tempo_map: list[dict[str, float]] | None = None
    ) -> dict[str, Any]:
        with self._lock:
            # An empty MIDI import must not create an Undo step, erase Redo,
            # or mark an otherwise unchanged project as modified.
            if not imported:
                self._status = tr("msg.midi_no_notes")
                return self._state_dict()
            # Prepare and validate every incoming note before modifying history
            # or the document. A malformed later note must not leave a partial
            # import or erase Redo.
            prepared = [note.normalized() for note in imported]
            # Reject malformed MIDI notes before touching Undo/Redo or the document.
            # Sorting NaN timestamps does not raise, so explicit checks are needed.
            for note in prepared:
                for value in (
                    note.start, note.end, note.midi, note.midi_end,
                    note.ctrl1_midi, note.ctrl2_midi, note.target_angle,
                ):
                    if value is not None and not math.isfinite(float(value)):
                        raise ValueError("MIDI import contains a non-finite note value")
            merged_notes = sorted(
                [*self.notes, *prepared],
                key=lambda n: (n.start, n.midi, n.end),
            )
            new_duration = max(self.duration, max(note.end for note in prepared))
            tempo = {}
            if tempo_map:
                segments = self._normalize_setting("tempoMap", tempo_map)
                # Keep the previous single-BPM display precision for the fallback.
                tempo = {"tempoMap": segments, "bpm": round(segments[0]["bpm"], 3), "offsetMs": 0.0}
            self._push_undo()
            self.notes = merged_notes
            self.duration = new_duration
            self._dirty = True
            tempo_changed = any(self.settings.get(k) != v for k, v in tempo.items())
            self.settings.update(tempo)
            self._sync_notes_to_player()
            self._status = tr("msg.midi_imported", count=len(prepared))
            if tempo_changed:
                self._status += tr("msg.tempo_midi_suffix", count=len(tempo_map))
            return self._state_dict()

    def export_midi_dialog(self) -> dict[str, Any]:
        path=self._dialog(webview.FileDialog.SAVE,file_types=MIDI_FILE_TYPES,save_filename="notes.mid")
        if not path:return {"ok":False,"status":tr("msg.cancelled")}
        if Path(path).suffix.lower() not in {".mid",".midi"}:path+=".mid"
        with self._lock:notes=self._shifted_export_notes();bpm=float(self.settings["bpm"])
        export_midi(notes,path,bpm=bpm)
        with self._lock:self._status=tr("msg.midi_exported", name=Path(path).name)
        return {"ok":True,"path":str(path),"status":self._status}

    def export_adofai_dialog(self) -> dict[str, Any]:
        path=self._dialog(webview.FileDialog.SAVE,file_types=ADOF_FILE_TYPES,save_filename="level.adofai")
        if not path:return {"ok":False,"status":tr("msg.cancelled")}
        if Path(path).suffix.lower()!=".adofai":path+=".adofai"
        with self._lock:notes=self._shifted_export_notes();song_filename=Path(self.audio_path).name if self.audio_path else None;offset_ms=float(self.settings["offsetMs"])
        level,stats=build_adofai_level(notes,method="rabbit_zip",song_filename=song_filename,song_offset_ms=offset_ms)
        Path(path).write_text(json.dumps(level,ensure_ascii=False,indent=2),encoding="utf-8")
        with self._lock:self._status=tr("msg.adofai_exported", name=Path(path).name, tiles=stats.get("tiles_total", 0))
        return {"ok":True,"path":str(path),"stats":stats,"status":self._status}
