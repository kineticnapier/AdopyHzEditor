from __future__ import annotations

import base64
import logging
import math
import threading
from pathlib import Path
from typing import Any

import numpy as np
import webview
from core.adofai_assets import ensure_adofai_kick
from core.audio_analysis import (
    Spectrogram,
    analysis_profile_options,
    analyze_cqt,
    enhance_spectrogram,
)
from core.note_model import Note, midi_to_hz, note_name
from core.tempo_map import normalize_tempo_map
from i18n import tr
from web.audio import WebAudioPlayer, decode_audio_file
from core.frequency_tracks import FrequencyTrackStore, build_frequency_track_store
from core.vorbis_direct import select_analysis_backend
from core.vorbis_spectrum_store import (
    VorbisSpectrumStore,
    analyze_vorbis_spectrum_store,
)
from web.editing import EditingMixin
from web.io import DEFAULT_EDITOR_SETTINGS, IOMixin
from web.kick_pitch import KickPitchMixin
from web.notes import EditorSnapshot, NoteMixin
from web.track_display import readable_frequency_track_region
from web.track_transcription import TrackTranscriptionMixin


AUDIO_FILE_TYPES = (
    "Audio Files (*.wav;*.mp3;*.ogg;*.flac;*.m4a;*.aac)",
    "All files (*.*)",
)
PROJECT_FILE_TYPES = (
    "AdopyHzEditor Project (*.adopyhz;*.ahe.json)",
    "JSON (*.json)",
    "All files (*.*)",
)
MIDI_FILE_TYPES = ("MIDI Files (*.mid;*.midi)", "All files (*.*)")
ADOF_FILE_TYPES = ("ADOFAI Level (*.adofai)", "All files (*.*)")
LOGGER = logging.getLogger(__name__)


def _clamp(value: float, lo: float, hi: float) -> float:
    parsed = float(value)
    if not math.isfinite(parsed):
        raise ValueError("numeric value must be finite")
    return max(lo, min(hi, parsed))


def _int_clamp(value: Any, lo: int, hi: int) -> int:
    return max(lo, min(hi, int(round(float(value)))))


def _spectrogram_render_settings(settings: dict[str, Any]) -> dict[str, Any]:
    return {
        "contrast": float(settings["contrast"]) / 100.0,
        "gamma": float(settings["gamma"]) / 100.0,
        "per_bin": bool(settings["enhance"]),
        "display_mode": str(settings["displayMode"]),
        "harmonic_mode": str(settings["harmonics"]),
    }


def _spectrogram_render_key(settings: dict[str, Any]) -> tuple[object, ...]:
    render = _spectrogram_render_settings(settings)
    return (
        render["contrast"],
        render["gamma"],
        render["per_bin"],
        render["display_mode"],
        render["harmonic_mode"],
    )


def _pool_absolute_time_columns(
    data: np.ndarray,
    left: int,
    right: int,
    max_columns: int,
) -> tuple[np.ndarray, int, int]:
    """Pool time columns on an absolute column grid, not viewport-local edges."""
    total_columns = int(data.shape[1])
    left = max(0, min(total_columns - 1, int(left)))
    right = max(left + 1, min(total_columns, int(right)))
    limit = max(1, int(max_columns))
    visible = right - left
    if visible <= limit:
        return data[:, left:right], left, right

    # Reserve two columns for possible left/right alignment expansion. This
    # keeps the returned width bounded while the bucket phase remains anchored
    # to absolute CQT column zero for equal zoom levels.
    bucket_target = max(1, limit - 2)
    stride = max(1, int(math.ceil(visible / bucket_target)))
    aligned_left = (left // stride) * stride
    aligned_right = min(
        total_columns,
        int(math.ceil(right / stride)) * stride,
    )
    starts = range(aligned_left, aligned_right, stride)
    pooled = np.empty(
        (data.shape[0], len(starts)),
        dtype=data.dtype,
    )
    for index, a in enumerate(starts):
        b = min(total_columns, a + stride)
        pooled[:, index] = np.max(data[:, a:b], axis=1)
    return pooled, aligned_left, aligned_right



def _same_file(a: str, b: str) -> bool:
    try:
        return Path(a).resolve() == Path(b).resolve()
    except OSError:
        return str(a) == str(b)

class Bridge(KickPitchMixin, TrackTranscriptionMixin, EditingMixin, NoteMixin, IOMixin):
    """Stateful Python backend for the React/TypeScript editor shell.

    pywebview executes exposed API calls in worker threads, so mutable editor
    state is protected by a lock. AudioPlayer has its own internal lock.
    """

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._window = None
        self.player = WebAudioPlayer()
        self.spectrogram: Spectrogram | None = None
        self._spectrogram_render_cache_spec: Spectrogram | None = None
        self._spectrogram_render_cache_key: tuple[object, ...] | None = None
        self._spectrogram_render_cache_u8: np.ndarray | None = None
        self.vorbis_spectrum_store: VorbisSpectrumStore | None = None
        self.frequency_track_store: FrequencyTrackStore | None = None
        self.kick_pitch_result = None
        self.analysis_stats: dict[str, Any] = {}
        self.audio_path: str | None = None
        # The project may intentionally keep a reference to an unavailable
        # audio file so saving does not destroy relink information.
        self.project_audio_reference: str | None = None
        self.project_path: str | None = None
        self.notes: list[Note] = []
        self._undo_stack: list[EditorSnapshot] = []
        self._redo_stack: list[EditorSnapshot] = []
        self._clipboard: list[Note] = []
        self._busy = False
        self._source_generation = 0
        self._analysis_generation = 0
        self._analysis_inflight = 0
        self._status = tr("msg.ready")
        self._dirty = False
        self._saved_checkpoint: tuple[Any, ...] | None = None
        self._allow_window_close = False
        self._window_close_pending = False
        self._preview_asset_lock = threading.Lock()
        self._preview_asset_thread: threading.Thread | None = None

        self.duration = 60.0
        self.midi_min = 12
        self.midi_max = 120
        self.pitch_step = 1.0

        self.settings: dict[str, Any] = dict(DEFAULT_EDITOR_SETTINGS)
        self.view: dict[str, Any] = {
            "mode": "spec",
            "start": 0.0,
            "windowSeconds": 12.0,
            "pitchBottom": 12,
            "visibleNotes": 60,
        }

        self.player.set_virtual_duration(self.duration)
        self._apply_player_settings()
        self._saved_checkpoint = self._document_checkpoint()

    def attach_window(self, window) -> None:
        self._window = window

    def on_window_closing(self, *_args) -> bool:
        """Route dirty window closes through the React unsaved-changes dialog."""
        with self._lock:
            if self._allow_window_close or not self._dirty:
                return True
            if self._window_close_pending:
                return False
            self._window_close_pending = True
            window = self._window
        if window is None:
            with self._lock:
                self._window_close_pending = False
            return False

        # pywebview runs the locking closing event on the native GUI thread.
        # Qt's evaluate_js waits for a result delivered by that same event loop,
        # so calling it inline here can deadlock before React sees the request.
        # Return from the native close callback first, then notify React.
        threading.Thread(
            target=self._dispatch_window_close_request,
            args=(window,),
            name="adopyhz-close-request",
            daemon=True,
        ).start()
        return False

    def _dispatch_window_close_request(self, window) -> None:
        try:
            window.evaluate_js(
                "window.dispatchEvent(new CustomEvent('adopyhz-close-requested'))"
            )
        except Exception:
            # Keep the window open and allow a later close attempt to retry.
            with self._lock:
                self._window_close_pending = False

    def cancel_window_close(self) -> dict[str, bool]:
        """Return to normal editing after the close prompt is cancelled."""
        with self._lock:
            self._window_close_pending = False
            self._allow_window_close = False
        return {"ok": True}

    def close_window(self) -> dict[str, bool]:
        """Close after the frontend has resolved the unsaved-changes prompt."""
        with self._lock:
            self._allow_window_close = True
            self._window_close_pending = False
            window = self._window
        try:
            if window is not None:
                window.destroy()
        except Exception:
            with self._lock:
                self._allow_window_close = False
            raise
        return {"ok": True}

    def _dialog(self, mode, *, file_types, save_filename: str | None = None):
        paths = self._file_dialog(
            mode,
            file_types=file_types,
            allow_multiple=False,
            save_filename=save_filename,
        )
        return str(paths[0]) if paths else None

    def _state_dict(self) -> dict[str, Any]:
        return self.get_state()

    def _prepare_audio_path(
        self,
        path: str,
        *,
        analyze: bool = True,
        settings: dict[str, Any] | None = None,
    ):
        """Perform fallible decoding/analysis without mutating editor state."""
        decoded = decode_audio_file(path)
        spec = analyze_cqt(path, **self._analysis_options(settings)) if analyze else None
        return decoded, spec

    def _prepare_requested_audio_path(
        self,
        path: str,
        *,
        settings: dict[str, Any] | None = None,
    ):
        """Prepare the analysis source requested by project/editor settings.

        Direct-compatible Vorbis sources are decoded but intentionally left in
        an explicit pending state; expensive Spectrum/Track construction remains
        a user-triggered analysis operation. Only unsupported Direct requests
        fall back to CQT.
        """
        source = settings if settings is not None else self.settings
        requested = str(source.get("analysisSource", "cqt"))
        if requested == "vorbis_direct":
            selection = select_analysis_backend(path, "vorbis_direct")
            if selection.selected == "vorbis_direct":
                decoded, _spec = self._prepare_audio_path(
                    path,
                    analyze=False,
                    settings=source,
                )
                return (
                    decoded,
                    None,
                    {
                        "requestedSource": "vorbis_direct",
                        "selectedSource": "vorbis_direct",
                        "pending": True,
                    },
                    "direct_pending",
                )
            decoded, spec = self._prepare_audio_path(
                path,
                settings=source,
            )
            return (
                decoded,
                spec,
                {
                    "requestedSource": "vorbis_direct",
                    "selectedSource": "cqt",
                    "fallbackReason": selection.fallback_reason,
                },
                "fallback",
            )

        decoded, spec = self._prepare_audio_path(
            path,
            settings=source,
        )
        return (
            decoded,
            spec,
            {
                "requestedSource": "cqt",
                "selectedSource": "cqt",
            },
            "cqt",
        )

    def _reserve_source_request(self) -> int:
        with self._lock:
            self._source_generation += 1
            self._analysis_generation += 1
            return self._source_generation

    def _commit_prepared_audio(
        self,
        path: str,
        decoded,
        spec: Spectrogram | None,
        *,
        source_generation: int | None = None,
        analysis_stats: dict[str, Any] | None = None,
        direct_pending: bool = False,
    ) -> bool:
        """Commit a fully prepared audio source while the editor lock is held."""
        if source_generation is not None and source_generation != self._source_generation:
            return False
        if source_generation is None:
            self._source_generation += 1
            self._analysis_generation += 1
        self._set_audio_data(path, decoded)
        if spec is not None:
            self.spectrogram = spec
            self.duration = max(0.001, float(spec.duration))
            self.midi_min = int(spec.midi_min)
            self.midi_max = int(spec.midi_max)
            self.pitch_step = float(spec.pitch_step)
        elif direct_pending:
            self.midi_min, self.midi_max = 0, 127
            self.pitch_step = 1.0
        self._rebase_history_to_current_source(self.duration)
        # Project loading and audio replacement must preserve notes beyond the
        # decoded/analysed audio duration, without retaining an old document's
        # unrelated duration.
        self.duration = max(
            self.duration,
            max((float(note.end) for note in self.notes), default=0.0),
        )
        self.player.set_virtual_duration(self.duration)
        if analysis_stats is not None:
            self.analysis_stats = dict(analysis_stats)
        return True

    def _load_audio_path(self, path: str, *, analyze: bool = True) -> dict[str, Any]:
        request = self._reserve_source_request()
        with self._lock:
            settings_snapshot = dict(self.settings)
        if analyze:
            decoded, spec, stats, kind = self._prepare_requested_audio_path(
                path,
                settings=settings_snapshot,
            )
        else:
            decoded, spec = self._prepare_audio_path(
                path,
                analyze=False,
                settings=settings_snapshot,
            )
            stats = {}
            kind = "decoded"
        with self._lock:
            self._commit_prepared_audio(
                path,
                decoded,
                spec,
                source_generation=request,
                analysis_stats=stats,
                direct_pending=kind == "direct_pending",
            )
        return self.get_state()

    def _normalize_setting(self, key: str, value: Any) -> Any:
        if key in {"volume", "previewVolume", "metronomeVolume"}:
            return _int_clamp(value, 0, 100)
        if key == "speed":
            return _clamp(value, 0.1, 4.0)
        if key in {"previewOctave", "exportOctave"}:
            return _int_clamp(value, -4, 4)
        if key == "exportSemitone":
            return _int_clamp(value, -12, 12)
        if key == "bpm":
            return _clamp(value, 1.0, 10000.0)
        if key == "offsetMs":
            return _clamp(value, -600000.0, 600000.0)
        if key == "tempoMap":
            try:
                return normalize_tempo_map(value)
            except (ValueError, OverflowError) as exc:
                raise ValueError(tr("msg.tempo_invalid")) from exc
        if key == "snapDiv":
            return _int_clamp(value, 1, 64)
        if key == "mutedLayers":
            if not isinstance(value, (list, tuple)):
                raise ValueError("mutedLayers must be a list of layer names")
            names: list[str] = []
            for item in value:
                name = "" if item is None else str(item)
                if name not in names:
                    names.append(name)
            return names[:1024]
        if key == "contrast":
            return _int_clamp(value, 0, 300)
        if key == "gamma":
            return _int_clamp(value, 5, 500)
        if key == "targetAngle":
            return _clamp(value, 0.001, 359.999)
        if key == "analysisSource":
            return "vorbis_direct" if str(value) == "vorbis_direct" else "cqt"
        if key == "spectrumThreshold":
            return _clamp(value, 0.0, 100.0)
        if key == "spectrumOpacity":
            return _int_clamp(value, 0, 100)
        if key == "spectrumLayerMode":
            return str(value) if str(value) in {"raw", "tracks", "both"} else "both"
        if key in {"notePreview", "gridEnabled", "metronomeEnabled", "snapEnabled", "enhance"}:
            return bool(value)
        return str(value)

    # ------------------------------------------------------------------
    # State / serialization
    # ------------------------------------------------------------------
    def ping(self) -> dict[str, Any]:
        return {
            "ok": True,
            "app": "AdopyHzEditor",
            "ui": "React + TypeScript",
            "capabilities": [
                "audio",
                "spectrogram",
                "notes",
                "playback",
                "project",
                "midi",
                "adofai",
                "cursor-peak",
                "vorbis-spectrum-layer",
                "frequency-tracks",
            ],
        }

    def _note_dicts(self) -> list[dict[str, Any]]:
        return [n.to_dict() for n in self.notes]  # to_dict normalizes

    def _analysis_state(self) -> dict[str, Any]:
        direct = self.vorbis_spectrum_store if self.audio_path else None
        if not self.audio_path or (self.spectrogram is None and direct is None):
            return {
                "available": False,
                "source": str(self.settings["analysisSource"]),
                "stats": dict(self.analysis_stats),
                "duration": float(self.duration),
                "midiMin": int(self.midi_min),
                "midiMax": int(self.midi_max),
                "pitchStep": float(self.pitch_step),
            }
        if direct is not None:
            return {
                "available": True,
                "source": "vorbis_direct",
                "stats": dict(self.analysis_stats),
                "duration": float(direct.duration),
                "midiMin": 0,
                "midiMax": 127,
                "pitchStep": 0.0,
            }
        return {
            "available": True,
            "source": "cqt",
            "stats": dict(self.analysis_stats),
            "duration": float(self.spectrogram.duration),
            "midiMin": int(self.spectrogram.midi_min),
            "midiMax": int(self.spectrogram.midi_max),
            "pitchStep": float(self.spectrogram.pitch_step),
        }

    def get_state(self) -> dict[str, Any]:
        with self._lock:
            playback = self.get_playback_state()
            return {
                "settings": dict(self.settings),
                "view": dict(self.view),
                "playback": playback,
                "audio": {
                    "path": self.audio_path,
                    "name": Path(self.audio_path).name if self.audio_path else None,
                    "loaded": bool(self.audio_path),
                },
                "projectPath": self.project_path,
                "notes": self._note_dicts(),
                "analysis": self._analysis_state(),
                "busy": bool(self._busy),
                "status": self._status,
                "dirty": bool(self._dirty),
            }

    def get_settings(self) -> dict[str, Any]:
        with self._lock:
            return dict(self.settings)

    def update_settings(self, changes: dict[str, Any]) -> dict[str, Any]:
        if not isinstance(changes, dict):
            raise TypeError("changes must be an object")
        with self._lock:
            # Validate the entire batch before mutating live settings. A bad
            # later value must not leave earlier settings half-applied.
            normalized = {
                key: self._normalize_setting(key, value)
                for key, value in changes.items()
                if key in self.settings
            }
            # Repeating an existing value (or sending only unknown keys)
            # must not mark an otherwise clean project as modified.
            if not any(self.settings[key] != value for key, value in normalized.items()):
                return dict(self.settings)
            layers_changed = "mutedLayers" in normalized and normalized["mutedLayers"] != self.settings.get("mutedLayers")
            self.settings.update(normalized)
            if layers_changed:
                self._sync_notes_to_player()
            else:
                self._apply_player_settings()
            self._dirty = True
            return dict(self.settings)

    def _prepare_adofai_kick_async(self) -> None:
        if self.player.note_sample is not None:
            return

        with self._preview_asset_lock:
            existing = self._preview_asset_thread
            if existing is not None and existing.is_alive():
                return

            def worker() -> None:
                try:
                    # Keep the cache generation stable until decoding completes.
                    decoded = ensure_adofai_kick(
                        _read_locked=lambda path: decode_audio_file(
                            path, sr=max(1, int(self.player.sr))
                        )
                    )
                    self.player.set_note_sample(decoded.samples)
                    with self._lock:
                        if self.settings.get("previewSound") == "adofai_kick":
                            self._status = tr("msg.kick_prepared")
                except Exception as exc:
                    LOGGER.exception("Failed to prepare ADOFAI kick preview")
                    with self._lock:
                        if self.settings.get("previewSound") == "adofai_kick":
                            self._status = tr("msg.kick_prepare_failed", error=exc)
                finally:
                    with self._preview_asset_lock:
                        self._preview_asset_thread = None

            thread = threading.Thread(
                target=worker,
                name="adopyhz-adofai-kick",
                daemon=True,
            )
            self._preview_asset_thread = thread
            thread.start()

    def _apply_player_settings(self) -> None:
        self.player.set_volume(float(self.settings["volume"]) / 100.0)
        self.player.set_speed(float(self.settings["speed"]))
        preview_sound = str(self.settings["previewSound"])
        self.player.configure_preview(
            enabled=bool(self.settings["notePreview"]),
            volume=float(self.settings["previewVolume"]) / 100.0,
            octave=int(self.settings["previewOctave"]),
            sound=preview_sound,
        )
        if preview_sound == "adofai_kick":
            self._prepare_adofai_kick_async()
        self.player.configure_metronome(
            enabled=bool(self.settings["metronomeEnabled"]),
            bpm=float(self.settings["bpm"]),
            offset_seconds=float(self.settings["offsetMs"]) / 1000.0,
            volume=float(self.settings["metronomeVolume"]) / 100.0,
            tempo_map=self.settings["tempoMap"],
        )

    # ------------------------------------------------------------------
    # View
    # ------------------------------------------------------------------
    def set_view(self, changes: dict[str, Any]) -> dict[str, Any]:
        if not isinstance(changes, dict):
            raise TypeError("changes must be an object")
        with self._lock:
            # Validate the entire viewport update before publishing any field.
            # A later invalid value must not leave mode/time/pitch half-updated.
            next_view = dict(self.view)
            if "mode" in changes and str(changes["mode"]) in {"spec", "notes", "both"}:
                next_view["mode"] = str(changes["mode"])
            if "windowSeconds" in changes:
                next_view["windowSeconds"] = _clamp(changes["windowSeconds"], 0.2, max(0.2, self.duration))
            if "start" in changes:
                max_start = max(0.0, self.duration - float(next_view["windowSeconds"]))
                next_view["start"] = _clamp(changes["start"], 0.0, max_start)
            elif "windowSeconds" in changes:
                max_start = max(0.0, self.duration - float(next_view["windowSeconds"]))
                next_view["start"] = _clamp(next_view["start"], 0.0, max_start)
            if "pitchBottom" in changes:
                next_view["pitchBottom"] = _int_clamp(changes["pitchBottom"], 0, 127)
            if "visibleNotes" in changes:
                next_view["visibleNotes"] = _int_clamp(changes["visibleNotes"], 6, 128)
            next_view["pitchBottom"] = min(
                int(next_view["pitchBottom"]),
                max(0, 128 - int(next_view["visibleNotes"])),
            )
            self.view.update(next_view)
            return dict(self.view)

    def fit_view(self) -> dict[str, Any]:
        with self._lock:
            if self.notes:
                lo = min(n.pitch_bounds[0] for n in self.notes)
                hi = max(n.pitch_bounds[1] for n in self.notes)
                start = min(n.start for n in self.notes)
                end = max(n.end for n in self.notes)
                self.view["start"] = max(0.0, start - 0.25)
                self.view["windowSeconds"] = max(0.2, min(self.duration, end - self.view["start"] + 0.5))
                self.view["start"] = min(
                    self.view["start"],
                    max(0.0, self.duration - self.view["windowSeconds"]),
                )
                self.view["pitchBottom"] = max(0, int(math.floor(lo)) - 2)
                self.view["visibleNotes"] = max(6, min(128, int(math.ceil(hi - self.view["pitchBottom"])) + 3))
            else:
                self.view["start"] = 0.0
                self.view["windowSeconds"] = min(12.0, max(0.2, self.duration))
            # Fit must preserve the same MIDI viewport bounds as set_view().
            # Near MIDI 127, padding can otherwise extend the canvas past 128.
            self.view["pitchBottom"] = min(
                int(self.view["pitchBottom"]),
                max(0, 128 - int(self.view["visibleNotes"])),
            )
            return dict(self.view)

    # ------------------------------------------------------------------
    # Audio / analysis
    # ------------------------------------------------------------------
    def _clear_analysis_state(self) -> None:
        """Drop all analysis products tied to the previously active source."""
        self.spectrogram = None
        self.vorbis_spectrum_store = None
        self.frequency_track_store = None
        self.kick_pitch_result = None
        self.analysis_stats = {}

    def _detach_active_audio(self) -> None:
        """Invalidate the current source and remove all source-derived state."""
        self._source_generation += 1
        self._analysis_generation += 1
        self.audio_path = None
        self._clear_analysis_state()
        self.player.clear_audio()

    def _set_audio_data(self, path: str, decoded) -> None:
        self.audio_path = str(path)
        self.project_audio_reference = str(path)
        self._clear_analysis_state()
        self.player.set_audio(decoded.samples, decoded.sample_rate, path=str(path))
        self.duration = max(0.001, float(decoded.duration))
        self.player.set_virtual_duration(self.duration)
        self.view["start"] = 0.0
        self.view["windowSeconds"] = min(max(0.2, self.view["windowSeconds"]), max(0.2, self.duration))

    def open_audio(self) -> dict[str, Any]:
        paths = self._file_dialog(webview.OPEN_DIALOG, file_types=AUDIO_FILE_TYPES, allow_multiple=False)
        if not paths:
            return self.get_state()
        path = str(paths[0])
        with self._lock:
            previous_audio = self.audio_path
            previous_reference = self.audio_path or self.project_audio_reference
            previous_status = self._status
            was_dirty = self._dirty
            settings_snapshot = dict(self.settings)
        request = self._reserve_source_request()
        with self._lock:
            self._busy = True
            self._status = tr("msg.loading", name=Path(path).name)
        try:
            requested = str(settings_snapshot.get("analysisSource", "cqt"))
            result_kind = "cqt"
            fallback_reason: str | None = None
            if requested == "vorbis_direct":
                selection = select_analysis_backend(path, "vorbis_direct")
                if selection.selected == "vorbis_direct":
                    # Direct analysis is intentionally explicit. Decoding is
                    # still prepared before commit so a failed file open cannot
                    # replace the currently active source.
                    decoded, spec = self._prepare_audio_path(
                        path,
                        analyze=False,
                        settings=settings_snapshot,
                    )
                    result_kind = "direct_pending"
                else:
                    fallback_reason = selection.fallback_reason
                    decoded, spec = self._prepare_audio_path(
                        path,
                        analyze=True,
                        settings=settings_snapshot,
                    )
                    result_kind = "fallback"
            else:
                decoded, spec = self._prepare_audio_path(
                    path,
                    analyze=True,
                    settings=settings_snapshot,
                )

            with self._lock:
                if request != self._source_generation:
                    return self._state_dict()
                if not self._commit_prepared_audio(
                    path,
                    decoded,
                    spec,
                    source_generation=request,
                ):
                    return self._state_dict()
                if result_kind == "direct_pending":
                    self.analysis_stats = {
                        "requestedSource": "vorbis_direct",
                        "selectedSource": "vorbis_direct",
                    }
                    self._status = tr("msg.direct_pending")
                elif result_kind == "fallback":
                    self.analysis_stats = {
                        "requestedSource": "vorbis_direct",
                        "selectedSource": "cqt",
                        "fallbackReason": fallback_reason,
                    }
                    self._status = tr("msg.direct_fallback")
                else:
                    self.analysis_stats = {
                        "requestedSource": requested,
                        "selectedSource": "cqt",
                    }
                    self._status = tr("msg.audio_loaded", name=Path(path).name)
                if previous_reference and not _same_file(previous_reference, path):
                    # A different song is a new document: the next save must not
                    # overwrite the project that belonged to the old audio.
                    self.project_path = None
                self._apply_player_settings()
                self._sync_notes_to_player()
                self._dirty = was_dirty or previous_audio != self.audio_path
                return self._state_dict()
        except Exception:
            # Preparation is deliberately side-effect free. Restore only the
            # transient status for the still-current request and leave all
            # document/audio/history state untouched.
            with self._lock:
                if request == self._source_generation:
                    self._status = previous_status
            raise
        finally:
            with self._lock:
                if request == self._source_generation:
                    self._busy = False

    def _analysis_options(self, settings: dict[str, Any] | None = None) -> dict[str, Any]:
        source = settings if settings is not None else self.settings
        options = analysis_profile_options(str(source["analysisProfile"]))
        resolution = str(source["cqtResolution"])
        bins_per_octave = {
            "100 cents": 12,
            "50 cents": 24,
            "25 cents": 48,
            "12.5 cents": 96,
        }.get(resolution)  # anything else (also old "41/53 EDO") = profile default
        if bins_per_octave is not None:
            options["cqt_bins_per_octave"] = bins_per_octave
            options["fold_to_semitone"] = False
        return options

    def _analyze_current_audio(self, *, explicit: bool = False) -> str | None:
        with self._lock:
            if not self.audio_path:
                return None
            path = self.audio_path
            requested = str(self.settings.get("analysisSource", "cqt"))
            options = self._analysis_options()
            source_generation = self._source_generation
            self._analysis_generation += 1
            generation = self._analysis_generation
            self._analysis_inflight += 1
            self._busy = True
        try:
            if requested == "vorbis_direct":
                selection = select_analysis_backend(path, "vorbis_direct")
                if selection.selected == "vorbis_direct":
                    if not explicit:
                        with self._lock:
                            if (
                                generation != self._analysis_generation
                                or source_generation != self._source_generation
                                or path != self.audio_path
                            ):
                                return None
                            self.spectrogram = None
                            self.vorbis_spectrum_store = None
                            self.frequency_track_store = None
                            self.analysis_stats = {
                                "requestedSource": "vorbis_direct",
                                "selectedSource": "vorbis_direct",
                            }
                            self._status = tr("msg.direct_pending")
                        return "direct_pending"
                    store = analyze_vorbis_spectrum_store(path)
                    track_store = build_frequency_track_store(store)
                    stats = store.stats.to_dict()
                    stats.update(track_store.stats.to_dict())
                    stats.update(
                        requestedSource="vorbis_direct",
                        selectedSource="vorbis_direct",
                    )
                    with self._lock:
                        if (
                            generation != self._analysis_generation
                            or source_generation != self._source_generation
                            or path != self.audio_path
                        ):
                            return None
                        self.spectrogram = None
                        self.vorbis_spectrum_store = store
                        self.frequency_track_store = track_store
                        self.analysis_stats = stats
                        self.duration = max(
                            0.001,
                            float(store.duration),
                            max((float(note.end) for note in self.notes), default=0.0),
                        )
                        self.player.set_virtual_duration(self.duration)
                        self.midi_min, self.midi_max = 0, 127
                        self.pitch_step = 1.0
                        self._rebase_history_to_current_source(float(store.duration))
                        self.view["mode"] = "both" if self.notes else "spec"
                        self._status = tr(
                            "msg.direct_stats",
                            bins=stats["storedBins"],
                            tracks=stats["totalTrackCount"],
                            blocks=stats["blocksProcessed"],
                            seconds=f"{stats['analysisSeconds']:.2f}",
                        )
                    LOGGER.info("Vorbis Direct analysis stats: %s", stats)
                    return "vorbis_direct"

                LOGGER.info(
                    "Vorbis Direct fallback: %s",
                    selection.fallback_reason,
                )

            spec = analyze_cqt(path, **options)
            with self._lock:
                if (
                    generation != self._analysis_generation
                    or source_generation != self._source_generation
                    or path != self.audio_path
                ):
                    return
                self.spectrogram = spec
                self.vorbis_spectrum_store = None
                self.frequency_track_store = None
                self.analysis_stats = {
                    "requestedSource": requested,
                    "selectedSource": "cqt",
                }
                if requested == "vorbis_direct":
                    self.analysis_stats["fallbackReason"] = (
                        selection.fallback_reason
                    )
                self.duration = max(
                    0.001,
                    float(spec.duration),
                    max((float(note.end) for note in self.notes), default=0.0),
                )
                self.midi_min = int(spec.midi_min)
                self.midi_max = int(spec.midi_max)
                self.pitch_step = float(spec.pitch_step)
                self._rebase_history_to_current_source(float(spec.duration))
                self.player.set_virtual_duration(self.duration)
                self._status = (
                    tr("msg.direct_fallback")
                    if requested == "vorbis_direct"
                    else tr("msg.analysis_ready")
                )
            return "fallback" if requested == "vorbis_direct" else "cqt"
        finally:
            with self._lock:
                self._analysis_inflight = max(0, self._analysis_inflight - 1)
                self._busy = self._analysis_inflight > 0

    def reanalyze_audio(self) -> dict[str, Any]:
        if not self.audio_path:
            with self._lock:
                self._status = tr("msg.open_audio_first")
            return self.get_state()
        self._analyze_current_audio(explicit=True)
        return self.get_state()

    def get_spectrum_region(
        self,
        start_time: float,
        end_time: float,
        minimum_midi: float,
        maximum_midi: float,
        pixel_width: int,
        pixel_height: int,
        threshold: float | None = None,
    ) -> dict[str, Any]:
        """Return only the max-pooled Vorbis cells needed by one viewport."""
        with self._lock:
            store = self.vorbis_spectrum_store if self.audio_path else None
            gate = (
                float(self.settings["spectrumThreshold"]) / 100.0
                if threshold is None
                else _clamp(threshold, 0.0, 100.0) / 100.0
            )
        if store is None:
            return {"available": False}

        region = store.query_region(
            start_time,
            end_time,
            minimum_midi,
            maximum_midi,
            pixel_width,
            pixel_height,
            gate,
        )
        query_stats = {
            "viewportReturnedElements": region.returned_elements,
            "viewportQuerySeconds": region.query_seconds,
            "viewportAggregationLevel": region.aggregation_level,
        }
        with self._lock:
            self.analysis_stats.update(query_stats)
        LOGGER.debug("Vorbis spectrum viewport stats: %s", query_stats)
        return {
            "available": True,
            "data": base64.b64encode(region.packed_cells).decode("ascii"),
            "recordCount": region.returned_elements,
            "timeBuckets": region.time_buckets,
            "pitchBuckets": region.pitch_buckets,
            "startTime": max(0.0, float(start_time)),
            "endTime": min(store.duration, float(end_time)),
            "minMidi": max(0.0, float(minimum_midi)),
            "maxMidi": min(127.0, float(maximum_midi)),
            "threshold": gate,
            "aggregationLevel": region.aggregation_level,
            "querySeconds": region.query_seconds,
        }

    def get_frequency_track_region(
        self,
        start_time: float,
        end_time: float,
        minimum_midi: float,
        maximum_midi: float,
        pixel_width: int,
        pixel_height: int,
    ) -> dict[str, Any]:
        """Return a bounded set of prebuilt frequency-track segments."""
        del pixel_height  # Reserved for future pitch-aware LOD.
        with self._lock:
            store = self.frequency_track_store if self.audio_path else None
        if store is None:
            return {"available": False}

        max_points = max(4_000, min(30_000, int(pixel_width) * 24))
        region = readable_frequency_track_region(
            store,
            start_time,
            end_time,
            minimum_midi,
            maximum_midi,
            max_points=max_points,
        )
        query_stats = {
            "viewportReturnedTracks": region.returned_tracks,
            "viewportReturnedTrackPoints": region.returned_points,
            "viewportTrackDecimationLevel": region.decimation_level,
            "viewportTrackQuerySeconds": region.query_seconds,
        }
        with self._lock:
            self.analysis_stats.update(query_stats)
        LOGGER.debug("Frequency track viewport stats: %s", query_stats)
        return {
            "available": True,
            "data": base64.b64encode(region.packed_points).decode("ascii"),
            "trackCount": region.returned_tracks,
            "pointCount": region.returned_points,
            "startTime": max(0.0, float(start_time)),
            "endTime": min(float(end_time), float(self.duration)),
            "minMidi": max(0.0, float(minimum_midi)),
            "maxMidi": min(127.0, float(maximum_midi)),
            "decimationLevel": region.decimation_level,
            "querySeconds": region.query_seconds,
        }

    def get_cursor_peak(self, seconds: float, midi: float, search_range: float = 5.0) -> dict[str, Any]:
        """Return the strongest CQT bin near the cursor, matching the legacy editor helper."""
        with self._lock:
            spec = self.spectrogram
            if spec is None or spec.db.size == 0 or len(spec.frame_times) == 0:
                return {"available": False}

            t = _clamp(seconds, 0.0, float(spec.duration))
            cursor_midi = float(midi)
            if not math.isfinite(cursor_midi):
                return {"available": False}
            cursor_nearest = int(math.floor(cursor_midi + 0.5))
            cursor_fields = {
                "cursorMidi": cursor_midi,
                "cursorHz": midi_to_hz(cursor_midi),
                "cursorName": note_name(cursor_nearest),
                "cursorCents": (cursor_midi - cursor_nearest) * 100.0,
            }
            if not float(spec.midi_min) <= cursor_midi <= float(spec.midi_max):
                return {
                    "available": True,
                    "peakAvailable": False,
                    "time": t,
                    **cursor_fields,
                }
            idx = int(np.searchsorted(spec.frame_times, t, side="left"))
            idx = max(0, min(idx, spec.db.shape[1] - 1))

            pitch_step = max(1e-9, float(getattr(spec, "pitch_step", 1.0) or 1.0))
            center_row = int(round((cursor_midi - float(spec.midi_min)) / pitch_step))
            radius_rows = max(1, int(math.ceil(max(0.0, float(search_range)) / pitch_step)))
            lo = max(0, center_row - radius_rows)
            hi = min(spec.db.shape[0] - 1, center_row + radius_rows)
            rows = np.arange(lo, hi + 1, dtype=np.int32)
            if rows.size == 0:
                return {"available": False}

            values = spec.db[rows, idx]
            local_index = int(np.argmax(values))
            best_row = int(rows[local_index])
            peak_midi = float(spec.midi_min) + best_row * pitch_step
            peak_db = float(values[local_index])
            nearest = int(math.floor(peak_midi + 0.5))
            cents = (peak_midi - nearest) * 100.0
            return {
                "available": True,
                "peakAvailable": True,
                "time": t,
                **cursor_fields,
                "peakMidi": peak_midi,
                "peakHz": midi_to_hz(peak_midi),
                "peakName": note_name(nearest),
                "peakCents": cents,
                "peakDb": peak_db,
            }

    def get_spectrogram(
        self,
        max_columns: int = 1600,
        start: float | None = None,
        end: float | None = None,
        min_midi: float | None = None,
        max_midi: float | None = None,
    ) -> dict[str, Any]:
        # Enhancement/threshold statistics must be stable for one source and
        # setting set. Build one full-song uint8 render and only slice/pool that
        # immutable result for viewport requests (#129). The heavy work remains
        # outside the shared Bridge lock (#141).
        with self._lock:
            spec = self.spectrogram
            if spec is None:
                return {"available": False}
            render_settings = _spectrogram_render_settings(self.settings)
            render_key = _spectrogram_render_key(self.settings)
            if (
                self._spectrogram_render_cache_spec is spec
                and self._spectrogram_render_cache_key == render_key
                and self._spectrogram_render_cache_u8 is not None
            ):
                full_u8 = self._spectrogram_render_cache_u8
            else:
                full_u8 = None

        if full_u8 is None:
            enhanced = enhance_spectrogram(
                np.asarray(spec.db, dtype=np.float32),
                **render_settings,
            )
            full_u8 = np.rint(
                np.clip(enhanced, 0.0, 1.0) * 255.0
            ).astype(np.uint8)
            full_u8.setflags(write=False)
            with self._lock:
                if (
                    self.spectrogram is not spec
                    or _spectrogram_render_key(self.settings) != render_key
                ):
                    return {"available": False, "stale": True}
                self._spectrogram_render_cache_spec = spec
                self._spectrogram_render_cache_key = render_key
                self._spectrogram_render_cache_u8 = full_u8

        total_cols = int(full_u8.shape[1])
        window_start = 0.0
        window_end = float(spec.duration)
        left = 0
        right = total_cols
        if start is not None or end is not None:
            window_start = _clamp(0.0 if start is None else start, 0.0, spec.duration)
            window_end = _clamp(spec.duration if end is None else end, window_start, spec.duration)
            left = max(0, min(total_cols - 1, int(np.searchsorted(spec.frame_times, window_start, side="left"))))
            right = max(left + 1, min(total_cols, int(np.searchsorted(spec.frame_times, window_end, side="right"))))

        row_start = 0
        row_end = int(full_u8.shape[0])
        if min_midi is not None or max_midi is not None:
            requested_min = float(spec.midi_min if min_midi is None else min_midi)
            requested_max = float(spec.midi_max if max_midi is None else max_midi)
            if requested_max < requested_min:
                requested_min, requested_max = requested_max, requested_min
            step = max(1e-9, float(spec.pitch_step))
            row_start = max(0, min(row_end - 1, int(math.floor((requested_min - spec.midi_min) / step))))
            row_end = max(row_start + 1, min(row_end, int(math.ceil((requested_max - spec.midi_min) / step)) + 1))

        max_columns = max(64, min(4096, int(max_columns)))
        u8, _aligned_left, _aligned_right = _pool_absolute_time_columns(
            full_u8[row_start:row_end, :],
            left,
            right,
            max_columns,
        )
        encoded = base64.b64encode(u8.tobytes(order="C")).decode("ascii")

        with self._lock:
            if (
                self.spectrogram is not spec
                or _spectrogram_render_key(self.settings) != render_key
            ):
                return {"available": False, "stale": True}
        return {
            "available": True,
            "rows": int(u8.shape[0]),
            "cols": int(u8.shape[1]),
            "data": encoded,
            "duration": float(spec.duration),
            "start": window_start,
            "end": window_end,
            "midiMin": float(spec.midi_min) + row_start * float(spec.pitch_step),
            "midiMax": float(spec.midi_min) + (row_end - 1) * float(spec.pitch_step),
            "pitchStep": float(spec.pitch_step),
        }

    # ------------------------------------------------------------------
    # Playback
    # ------------------------------------------------------------------
    def get_playback_state(self) -> dict[str, Any]:
        state = self.player.snapshot()
        return {
            "time": float(state.position),
            "duration": float(max(self.duration, state.duration, 0.001)),
            "playing": bool(state.playing),
            "available": bool(self.player.available and (state.audio_loaded or self.duration > 0)),
            "error": state.error,
        }

    def toggle_playback(self) -> dict[str, Any]:
        self.player.toggle()
        return self.get_playback_state()

    def stop_playback(self) -> dict[str, Any]:
        self.player.stop(reset=True)
        return self.get_playback_state()

    def seek_to(self, seconds: float) -> dict[str, Any]:
        self.player.seek(_clamp(seconds, 0.0, self.duration))
        return self.get_playback_state()

    def seek_relative(self, seconds: float) -> dict[str, Any]:
        current = self.player.snapshot().position
        return self.seek_to(current + float(seconds))

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------
    def _file_dialog(self, mode, *, file_types, allow_multiple: bool = False, save_filename: str | None = None):
        if self._window is None:
            return []
        result = self._window.create_file_dialog(
            mode,
            allow_multiple=allow_multiple,
            file_types=file_types,
            save_filename=save_filename,
        )
        if result is None:
            return []
        if isinstance(result, str):
            return [result]
        return list(result)
