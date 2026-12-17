from __future__ import annotations

import csv
import filecmp
import io
import json
import math
import os
import shutil
import tempfile
import webbrowser
from dataclasses import replace
from pathlib import Path
from typing import Any

import webview

from core.atomic_io import atomic_write_text
from core.tempo_map import TempoMap
from importers.midi import cleanup_imported_midi_notes
from exporters.adofai import (
    build_adofai_debug_rows,
    build_tile_preview_points,
)
from web.gap_bridge import build_adofai_level_with_gap_bridges as build_adofai_level
from exporters.adofai_append import AppendError, append_level, append_rotation, load_adofai_text
from exporters.adofai_kps import HUMAN_KPS_LIMIT, kps_report, kps_warning
from app_metadata import APP_VERSION, GITHUB_RELEASES_URL
from i18n import tr


ADOF_FILE_TYPES = ("ADOFAI Level (*.adofai)", "All files (*.*)")

_HELP_SECTIONS: list[tuple[str, str, str]] = [
    ("quick_start", "help.quick_start.title", "help.quick_start.body"),
    ("controls", "help.controls.title", "help.controls.body"),
    ("adofai_export", "help.adofai_export.title", "help.adofai_export.body"),
    ("pitch_export", "help.pitch_export.title", "help.pitch_export.body"),
    ("curve_glide", "help.curve_glide.title", "help.curve_glide.body"),
    ("kick_pitch", "help.kick_pitch.title", "help.kick_pitch.body"),
    ("troubleshooting", "help.troubleshooting.title", "help.troubleshooting.body"),
    ("about", "help.about.title", "help.about.body"),
]

_RABBIT_KEYCOUNT_EPS = 1e-9


def _same_file_or_content(source: Path, target: Path) -> bool:
    if source == target:
        return True
    if not target.is_file():
        return False
    try:
        if source.samefile(target):
            return True
    except OSError:
        pass
    try:
        if source.stat().st_size != target.stat().st_size:
            return False
        return filecmp.cmp(source, target, shallow=False)
    except OSError:
        return False


def _available_song_target(target: Path) -> Path:
    index = 2
    while True:
        candidate = target.with_name(f"{target.stem} ({index}){target.suffix}")
        if not candidate.exists():
            return candidate
        index += 1


def _copy_song_atomic(source: Path, target: Path) -> None:
    temp_path: Path | None = None
    try:
        with source.open("rb") as source_file, tempfile.NamedTemporaryFile(
            mode="w+b",
            dir=target.parent,
            prefix=f".{target.name}.",
            suffix=".tmp",
            delete=False,
        ) as temp_file:
            temp_path = Path(temp_file.name)
            shutil.copyfileobj(source_file, temp_file)
            temp_file.flush()
            os.fsync(temp_file.fileno())
        shutil.copystat(source, temp_path)
        os.replace(temp_path, target)
    finally:
        if temp_path is not None:
            try:
                temp_path.unlink(missing_ok=True)
            except OSError:
                pass


def _as_float(value: Any, default: float, lo: float | None = None, hi: float | None = None) -> float:
    try:
        result = float(value)
    except (TypeError, ValueError, OverflowError):
        result = float(default)
    if not math.isfinite(result):
        result = float(default)
    if lo is not None:
        result = max(float(lo), result)
    if hi is not None:
        result = min(float(hi), result)
    return result


def _as_int(value: Any, default: int, lo: int | None = None, hi: int | None = None) -> int:
    try:
        result = int(round(float(value)))
    except (TypeError, ValueError, OverflowError):
        result = int(default)
    if lo is not None:
        result = max(int(lo), result)
    if hi is not None:
        result = min(int(hi), result)
    return result


def _choice(value: Any, allowed: set[str], default: str) -> str:
    text = str(value)
    return text if text in allowed else default


def _stabilize_rabbit_zip_cycle_boundaries(notes: list[Any]) -> list[Any]:
    """Keep near-integer fixed-note cycle counts from creating a bogus final tile.

    Rabbit ZIP currently computes the whole-cycle count with ``floor(keycount + EPS)``
    while its fractional remainder uses ``floor(keycount)``. A value such as
    21.9999999998 can therefore become both 22 whole tiles and an almost-1.0
    fractional tile. Work on export copies only and snap such values just above
    the integer so both calculations agree; the tiny residual stays well below
    the exporter's 1e-6 final-tile threshold.
    """
    stabilized: list[Any] = []
    for note in notes:
        n = note.normalized()
        if n.is_curve or n.duration <= 0:
            stabilized.append(n)
            continue

        freq = float(n.freq)
        if freq <= 0:
            stabilized.append(n)
            continue

        keycount = freq * float(n.duration)
        nearest = int(round(keycount))
        if nearest > 0 and abs(keycount - nearest) <= _RABBIT_KEYCOUNT_EPS:
            safe_keycount = float(nearest) + 2.0 * _RABBIT_KEYCOUNT_EPS
            n = replace(n, end=float(n.start) + safe_keycount / freq).normalized()
        stabilized.append(n)
    return stabilized


def beat_synced_output_bpm(song_bpm: float, cycle_angle: float, beats_per_cycle: float) -> float:
    """Output BPM that makes one ratio-polyrhythm cycle last beats_per_cycle song beats."""
    return float(cycle_angle) * float(song_bpm) / (180.0 * max(1e-9, float(beats_per_cycle)))


class AdoFAIMixin:
    """Advanced ADOFAI export and help APIs used by the web UI."""

    def get_adofai_export_defaults(
        self, selected_indices: list[int] | None = None, selected_only: bool = False
    ) -> dict[str, Any]:
        with self._lock:
            # The manual offset displayed by the dialog must match the mode
            # used to open it. A regular full export ignores the selection;
            # an explicit selected-only export starts at its first note.
            selected = self._valid_export_indices(selected_indices)
            all_notes = [n.normalized() for n in self.notes]
            selected_notes = [all_notes[i] for i in selected] if selected else all_notes
            # Offsets follow what will actually be exported: active layers only.
            muted = set(self.settings.get("mutedLayers") or ())
            if muted:
                active_all = [n for n in all_notes if (n.layer or "") not in muted]
                active_selected = [n for n in selected_notes if (n.layer or "") not in muted]
                all_notes = active_all or all_notes
                selected_notes = active_selected or selected_notes
            full_offset = min((n.start for n in all_notes), default=0.0) * 1000.0
            selected_offset = min((n.start for n in selected_notes), default=0.0) * 1000.0
            auto_offset = selected_offset if selected_only and selected else full_offset
            bpm = float(self.settings.get("bpm", 175.0))
            has_song = bool(self.audio_path)
        return {
            "method": "rabbit_zip",
            "angleOnlyBpm": max(1000.0, bpm * 10.0),
            "harmonyMode": "fifth +7",
            "harmonyCustomSemitone": 7.0,
            "harmonyEpsilonMs": 0.001,
            "harmonyTuning": "equal temperament",
            "harmonyRootMode": "minimax cents",
            "harmonyTimingMode": "angle-only",
            "harmonyVisualMode": "round 45°",
            "harmonyVisualStep": 45.0,
            "harmonyPolyCycleAngle": 720.0,
            "harmonyPolyCycleMode": "auto",
            "harmonyPolyChordSource": "overlap",
            "harmonyPolyMaxDenominator": 24,
            "harmonyPolyRatioOctaveMode": "octave-folded",
            "harmonyPolyCycleTiming": "pitch",
            "mergeDuplicateNotes": True,
            "harmonyPolyLegatoMs": 50.0,
            "harmonyPolyMergeOctaves": True,
            "harmonyPolyMaxVoices": 3,
            "harmonyPolyMaxRootCycles": 12,
            "harmonyPolyBeatsPerCycle": 1.0,
            "projectBpm": bpm,
            "xMode": "floor",
            "fixedX": 8.0,
            "targetBpm": max(1000.0, bpm * 10.0),
            "trackVisual": "normal",
            "visualPathMode": "raw",
            "visualPathAngle": 90.0,
            "visualPositionMode": "off",
            "visualPositionX": 0.0,
            "visualPositionY": 0.0,
            "finalAngleMode": "scaled",
            "finalCustomAngle": 180.0,
            "finalCardinalStep": 90.0,
            "chainContiguous": True,
            "useProjectSong": has_song,
            "copyProjectSong": has_song,
            "songConflictAction": "cancel",
            "songOffsetAuto": True,
            "songOffsetMs": round(auto_offset, 3),
            # Keep both automatic offsets available when the dialog changes scope.
            "fullSongOffsetMs": round(full_offset, 3),
            "selectedSongOffsetMs": round(selected_offset, 3),
            "selectedOnly": bool(selected_only and selected),
            # Append the tiles to the end of an existing chart (the default)
            # instead of writing a new one.
            "appendToChart": True,
        }

    def _valid_export_indices(self, indices: list[int] | None) -> list[int]:
        if not indices:
            return []
        # Export selection must obey the same exact-index rules as editing.
        # int(0.5), int(True), and int("1") would target a different note.
        return self._valid_indices(indices)

    def _prepare_adofai_export(
        self,
        raw_options: dict[str, Any] | None,
        selected_indices: list[int] | None,
    ) -> tuple[list[Any], dict[str, Any], dict[str, Any]]:
        raw = dict(raw_options or {})
        with self._lock:
            selected = self._valid_export_indices(selected_indices)
            selected_only = bool(raw.get("selectedOnly", False))
            if selected_only and not selected:
                # Never turn an explicitly selected-only export into a full export.
                raise ValueError(tr("msg.no_selected_notes"))
            muted = set(self.settings.get("mutedLayers") or ())
            source = [self.notes[i] for i in selected] if selected_only else list(self.notes)
            # Switched-off layers are never exported.
            source = [n for n in source if (n.layer or "") not in muted]
            semitones = int(self.settings.get("exportOctave", 0)) * 12 + int(self.settings.get("exportSemitone", 0))
            notes = [n.with_pitch_offset(semitones) for n in source]
            audio_path = self.audio_path
            default_bpm = float(self.settings.get("bpm", 175.0))
            grid_offset_seconds = TempoMap.from_settings(self.settings).origin

        if not notes:
            raise ValueError("No notes to export")

        auto_offset_ms = min((n.normalized().start for n in source), default=0.0) * 1000.0
        use_song = bool(raw.get("useProjectSong", bool(audio_path))) and bool(audio_path)
        copy_song = bool(raw.get("copyProjectSong", True)) and use_song
        auto_song_offset = bool(raw.get("songOffsetAuto", True))
        song_offset_ms = auto_offset_ms if auto_song_offset else _as_float(raw.get("songOffsetMs"), auto_offset_ms, -3600000.0, 3600000.0)

        opts = {
            "method": _choice(raw.get("method"), {"rabbit_zip", "angle_only", "harmony"}, "rabbit_zip"),
            # Angle Compression tile counts are freq x duration, so the base BPM
            # cancels out; the dialog no longer asks for it.
            "base_bpm": default_bpm,
            "angle_only_bpm": _as_float(raw.get("angleOnlyBpm"), max(1000.0, default_bpm * 10.0), 1.0, 999999.0),
            "harmony_mode": _choice(raw.get("harmonyMode"), {"off", "octave +12", "fifth +7", "major third +4", "minor third +3", "lower octave -12", "major triad", "minor triad", "sus4", "dominant 7", "custom"}, "fifth +7"),
            "harmony_custom_semitone": _as_float(raw.get("harmonyCustomSemitone"), 7.0, -48.0, 48.0),
            "harmony_epsilon_ms": _as_float(raw.get("harmonyEpsilonMs"), 0.001, 0.000001, 10.0),
            "harmony_tuning": _choice(raw.get("harmonyTuning"), {"equal temperament", "just intonation"}, "equal temperament"),
            "harmony_root_mode": _choice(raw.get("harmonyRootMode"), {"fixed root", "least squares Hz", "least squares cents", "minimax cents"}, "minimax cents"),
            "harmony_timing_mode": _choice(raw.get("harmonyTimingMode"), {"setspeed", "angle-only", "ratio-polyrhythm"}, "angle-only"),
            "harmony_visual_mode": _choice(raw.get("harmonyVisualMode"), {"raw", "round 45°", "round 90°", "custom step"}, "round 45°"),
            "harmony_visual_step": _as_float(raw.get("harmonyVisualStep"), 45.0, 1.0, 180.0),
            "harmony_poly_cycle_angle": _as_float(raw.get("harmonyPolyCycleAngle"), 720.0, 1.0, 100000.0),
            "harmony_poly_cycle_mode": _choice(raw.get("harmonyPolyCycleMode"), {"auto", "fixed"}, "auto"),
            "harmony_poly_chord_source": _choice(raw.get("harmonyPolyChordSource"), {"overlap", "preset"}, "overlap"),
            "harmony_poly_pseudo_angle": 30.0,
            "harmony_poly_max_denominator": _as_int(raw.get("harmonyPolyMaxDenominator"), 24, 1, 256),
            "harmony_poly_ratio_octave_mode": _choice(raw.get("harmonyPolyRatioOctaveMode"), {"octave-folded", "absolute"}, "octave-folded"),
            "harmony_poly_grid_origin_seconds": None,
            "harmony_poly_pitch_timing": False,
            "harmony_poly_legato_ms": _as_float(raw.get("harmonyPolyLegatoMs"), 50.0, 0.0, 1000.0),
            "harmony_poly_merge_octaves": bool(raw.get("harmonyPolyMergeOctaves", True)),
            "harmony_poly_max_voices": _as_int(raw.get("harmonyPolyMaxVoices"), 3, 0, 16),
            "harmony_poly_max_root_cycles": _as_int(raw.get("harmonyPolyMaxRootCycles"), 12, 0, 1024),
            "rabbit_x_mode": _choice(raw.get("xMode"), {"floor", "lowest_floor", "round", "ceil", "fixed", "target_bpm"}, "floor"),
            "rabbit_fixed_x": _as_float(raw.get("fixedX"), 8.0, 0.000001, 100000.0),
            "rabbit_target_bpm": _as_float(raw.get("targetBpm"), max(1000.0, default_bpm * 10.0), 1.0, 999999.0),
            # Tile counts are not capped (0 = unlimited); only the preview limits drawing.
            "max_tiles": 0,
            "max_tiles_per_note": 0,
            "track_visual": _choice(raw.get("trackVisual"), {"normal", "faint", "very faint", "hidden"}, "normal"),
            "visual_path_mode": _choice(
                raw.get("visualPathMode"),
                {"raw", "upward", "upward avoid", "auto route twirl", "twirl upward"},
                "raw",
            ),
            "visual_path_angle": _as_float(raw.get("visualPathAngle"), 90.0, 0.0, 359.999),
            "visual_position_mode": _choice(raw.get("visualPositionMode"), {"off", "note step"}, "off"),
            "visual_position_x": _as_float(raw.get("visualPositionX"), 0.0, -100000.0, 100000.0),
            "visual_position_y": _as_float(raw.get("visualPositionY"), 0.0, -100000.0, 100000.0),
            "phase_continuous_glide": True,
            "chain_contiguous": bool(raw.get("chainContiguous", True)),
            "final_angle_mode": _choice(raw.get("finalAngleMode"), {"scaled", "cardinal", "horizontal", "custom"}, "scaled"),
            "final_custom_angle": _as_float(raw.get("finalCustomAngle"), 180.0, 0.001, 359.999),
            "final_cardinal_step": _as_float(raw.get("finalCardinalStep"), 90.0, 1.0, 180.0),
            "song_filename": Path(audio_path).name if use_song and audio_path else None,
            "song_offset_ms": float(song_offset_ms) if use_song else None,
        }
        if bool(raw.get("mergeDuplicateNotes", True)):
            # The same pitch on several active layers at once (a lead and its
            # doubling layer) would generate that frequency twice.
            notes, _cleanup = cleanup_imported_midi_notes(
                notes, same_pitch_overlap_mode="merge", min_duration_seconds=0.0, min_velocity=0,
            )
        if opts["method"] == "rabbit_zip":
            notes = _stabilize_rabbit_zip_cycle_boundaries(notes)
        cycle_timing = _choice(raw.get("harmonyPolyCycleTiming"), {"pitch", "beat", "manual"}, "pitch")
        if opts["method"] == "harmony" and opts["harmony_timing_mode"] == "ratio-polyrhythm":
            if cycle_timing == "pitch":
                # Cycle length from the notes' pitch: every voice hits at its
                # own frequency, so the chord sounds at pitch.
                opts["harmony_poly_pitch_timing"] = True
            elif cycle_timing == "beat":
                # Beat sync: one cycle lasts a set number of song beats and
                # every cycle sits on the project's beat grid (BPM + offset).
                # The output BPM follows: cycle seconds = cycle angle / (3 x BPM).
                beats_per_cycle = _as_float(raw.get("harmonyPolyBeatsPerCycle"), 1.0, 1.0 / 64.0, 64.0)
                opts["angle_only_bpm"] = beat_synced_output_bpm(
                    default_bpm, opts["harmony_poly_cycle_angle"], beats_per_cycle
                )
                opts["harmony_poly_grid_origin_seconds"] = grid_offset_seconds

        workflow = {
            "copySong": copy_song,
            "songSourcePath": audio_path if use_song else None,
            "songConflictAction": _choice(raw.get("songConflictAction"), {"cancel", "rename", "overwrite"}, "cancel"),
            "songOffsetAuto": auto_song_offset,
            "selectedOnly": selected_only,
        }
        return notes, opts, workflow

    def preview_adofai_tiles(self, options: dict[str, Any], selected_indices: list[int] | None = None) -> dict[str, Any]:
        notes, build_opts, _workflow = self._prepare_adofai_export(options, selected_indices)
        max_preview_tiles = 5000
        debug_rows = build_adofai_debug_rows(notes, **build_opts)
        estimated_total = sum(int(row.get("tiles_est", 0) or 0) for row in debug_rows)
        preview_opts = dict(build_opts)
        preview_opts["max_tiles"] = min(max_preview_tiles, int(build_opts.get("max_tiles", max_preview_tiles) or max_preview_tiles))
        level, stats = build_adofai_level(notes, **preview_opts)
        points = build_tile_preview_points(level.get("angleData", []), max_preview_tiles=max_preview_tiles)
        payload = [{"x": float(x), "y": float(y), "angle": float(angle)} for x, y, angle in points]
        total = max(estimated_total, int(stats.get("floors_total", max(0, len(payload) - 1)) or 0))
        return {
            "points": payload,
            "stats": stats,
            "shownTiles": max(0, len(payload) - 1),
            "totalTiles": total,
            "limited": total > max(0, len(payload) - 1),
        }

    def preview_adofai_debug(self, options: dict[str, Any], selected_indices: list[int] | None = None) -> dict[str, Any]:
        notes, build_opts, _workflow = self._prepare_adofai_export(options, selected_indices)
        rows = build_adofai_debug_rows(notes, **build_opts)
        total_tiles = sum(int(row.get("tiles_est", 0) or 0) for row in rows)
        summary = {
            "rows": len(rows),
            "estimatedTiles": total_tiles,
            "targetAngleUsed": sum(1 for row in rows if row.get("target_angle_used")),
            "targetAngleIgnored": sum(1 for row in rows if row.get("target_angle_ignored")),
            "finalVisualCorrections": sum(1 for row in rows if row.get("final_visual_used")),
            "warnings": sum(1 for row in rows if row.get("warning")),
        }
        max_rows = 5000
        return {"rows": rows[:max_rows], "summary": summary, "limited": len(rows) > max_rows}

    def export_adofai_advanced(self, options: dict[str, Any], selected_indices: list[int] | None = None) -> dict[str, Any]:
        if bool((options or {}).get("appendToChart", False)):
            return self._append_adofai_export(options, selected_indices)
        notes, build_opts, workflow = self._prepare_adofai_export(options, selected_indices)
        path = self._dialog(webview.FileDialog.SAVE, file_types=ADOF_FILE_TYPES, save_filename="level.adofai")
        if not path:
            return {"ok": False, "status": "Cancelled"}
        if Path(path).suffix.lower() != ".adofai":
            path += ".adofai"

        copied_song: str | None = None
        copy_required = False
        copy_target: Path | None = None
        source = workflow.get("songSourcePath")
        if workflow.get("copySong") and source:
            source_path = Path(str(source)).resolve()
            if not source_path.is_file():
                return {"ok": False, "status": tr("msg.audio_not_found", path=source_path)}
            copy_target = Path(path).resolve().parent / source_path.name
            if _same_file_or_content(source_path, copy_target):
                copy_required = False
            elif copy_target.exists():
                conflict_action = str(workflow.get("songConflictAction", "cancel"))
                if conflict_action == "rename":
                    copy_target = _available_song_target(copy_target)
                    copy_required = True
                elif conflict_action == "overwrite":
                    copy_required = True
                else:
                    return {
                        "ok": False,
                        "conflict": True,
                        "status": tr("msg.audio_copy_conflict", name=copy_target.name),
                    }
            else:
                copy_required = True
            build_opts["song_filename"] = copy_target.name
            copied_song = str(copy_target)

        level, stats = build_adofai_level(notes, **build_opts)
        if copy_required and source and copy_target is not None:
            try:
                _copy_song_atomic(Path(str(source)).resolve(), copy_target)
            except OSError as exc:
                return {
                    "ok": False,
                    "path": str(path),
                    "status": tr("msg.audio_copy_failed", error=exc),
                }

        # Do not replace an existing chart until every fallible preparation
        # step, including the optional song copy, has succeeded.
        atomic_write_text(
            path,
            json.dumps(level, ensure_ascii=False, separators=(",", ":")),
            encoding="utf-8",
        )

        kps = kps_report(level, limit=self._kps_limit())
        status = f"Exported {Path(path).name} ({stats.get('tiles_total', 0)} tiles)"
        warning = kps_warning(kps)
        if warning:
            status += "。" + warning
        with self._lock:
            self._status = status
        return {
            "ok": True,
            "path": str(path),
            "copiedSong": copied_song,
            "stats": stats,
            "kps": kps,
            "kpsWarning": warning,
            "status": status,
        }

    def _append_adofai_export(self, options: dict[str, Any], selected_indices: list[int] | None) -> dict[str, Any]:
        """Append the generated tiles to the end of a chart the user picks.

        The chart keeps its settings (song, offset, BPM) and events; a copy of
        the original is kept as ``<name>.adofai.bak`` before it is replaced.
        """
        notes, build_opts, _workflow = self._prepare_adofai_export(options, selected_indices)
        path = self._dialog(webview.FileDialog.OPEN, file_types=ADOF_FILE_TYPES)
        if not path:
            return {"ok": False, "status": "Cancelled"}
        target = Path(path)
        try:
            original = target.read_bytes()
            base = load_adofai_text(original.decode("utf-8-sig"))
        except (OSError, UnicodeDecodeError) as exc:
            return {"ok": False, "status": tr("msg.chart_unreadable", error=exc)}
        except AppendError as exc:
            return {"ok": False, "status": str(exc)}
        # The existing chart's song and offset stay; the generated part only
        # contributes tiles and events.
        build_opts["song_filename"] = None
        build_opts["song_offset_ms"] = None
        try:
            generated, stats = build_adofai_level(notes, **build_opts, horizontal_heading_offset=append_rotation(base))
            merged, info = append_level(base, generated)
        except AppendError as exc:
            return {"ok": False, "status": str(exc)}
        backup = target.with_name(target.name + ".bak")
        try:
            backup.write_bytes(original)
            atomic_write_text(
                str(target),
                json.dumps(merged, ensure_ascii=False, separators=(",", ":")),
                encoding="utf-8",
            )
        except OSError as exc:
            return {"ok": False, "path": str(target), "status": tr("msg.append_failed", error=exc)}
        status = tr("msg.appended", name=target.name, tiles=info["addedFloors"], backup=backup.name)
        if info["warnings"]:
            status += "。" + " ".join(info["warnings"])
        # Only the appended part is checked; floors and times are the merged chart's.
        kps = kps_report(merged, limit=self._kps_limit(), first_floor=info["jointFloor"])
        warning = kps_warning(kps)
        if warning:
            status += "。" + warning
        with self._lock:
            self._status = status
        return {
            "ok": True,
            "path": str(target),
            "backupPath": str(backup),
            "appended": True,
            "stats": {**stats, "tiles_total": info["addedFloors"]},
            "warnings": info["warnings"],
            "kps": kps,
            "kpsWarning": warning,
            "status": status,
        }

    def debug_rows_as_text(self, rows: list[dict[str, Any]], fmt: str = "tsv") -> str:
        if not rows:
            return ""
        columns = list(rows[0].keys())
        if fmt == "csv":
            buffer = io.StringIO()
            writer = csv.writer(buffer)
            writer.writerow(columns)
            for row in rows:
                writer.writerow([row.get(key, "") for key in columns])
            return buffer.getvalue()
        lines = ["\t".join(columns)]
        lines.extend("\t".join(str(row.get(key, "")) for key in columns) for row in rows)
        return "\n".join(lines)

    def _kps_limit(self) -> float:
        """KPS above which the export warns; 環境設定 overrides it."""
        return HUMAN_KPS_LIMIT

    def get_help_sections(self) -> dict[str, Any]:
        sections = []
        for section_id, title_key, body_key in _HELP_SECTIONS:
            sections.append({
                "id": section_id,
                "title": tr(title_key),
                "body": tr(body_key, version=APP_VERSION, releases_url=GITHUB_RELEASES_URL),
            })
        return {"header": tr("help.header"), "sections": sections, "releasesUrl": GITHUB_RELEASES_URL}

    def open_releases_page(self) -> dict[str, Any]:
        ok = bool(webbrowser.open(GITHUB_RELEASES_URL))
        return {"ok": ok, "url": GITHUB_RELEASES_URL}
