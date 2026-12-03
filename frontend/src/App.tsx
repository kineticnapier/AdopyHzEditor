import { useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState } from "react";
import AdoFAIExportDialog from "./dialogs/AdoFAIExportDialogJa";
import AppMenus from "./components/AppMenus";
import EditorCanvas, {
  type TrackHoverInfo,
  type TrackSelectionState,
} from "./editor/EditorCanvas";
import HelpDialog from "./dialogs/HelpDialog";
import SettingsPanel from "./settings/SettingsPanel";
import { acceptSettingsPatch } from "./settings/settingsChange";
import { settingsResponseIsCurrent } from "./settings/settingsResponseFreshness";
import {
  BlankWorkspaceDialog,
  MidiTrackDialog,
  UpdateDialog,
  PreferencesDialog,
} from "./dialogs/ToolDialogs";
import { useDialogAccessibility } from "./dialogs/useDialogAccessibility";
import Timeline from "./editor/Timeline";
import { clampTimeViewChange } from "./editor/timelineNavigation";
import { clampPitchViewChange, hasEffectiveViewChange } from "./editor/pitchViewport";
import TopToolbar from "./components/TopToolbar";
import { playbackToggleEnabled } from "./components/playbackStatusMessage";
import { shouldFetchCqtSpectrum } from "./editor/cqtFetchPolicy";
import useEditorShortcuts from "./editor/useEditorShortcuts";
import {
  DirectSpectrumRegionCache,
  followViewportStart,
  nextPrefetchStart,
  spectrumLayersForMode,
  spectrumRegion,
  spectrumRegionKey,
} from "./editor/directSpectrum";
import type { TrackSelectionRange } from "./editor/trackSelection";
import type { KickPitchPick } from "./settings/kickPitchModel";
import { resolveTrackLookup } from "./editor/trackLookup";
import { midiLabel, midiToHz } from "./editor/musicMath";
import { retainValidSelection, selectionAfterMutation } from "./editor/selectionValidity";
import { formatCursorPeakLabel } from "./editor/cursorStatus";
import { formatTrackHoverReadout } from "./editor/trackHoverReadout";
import { shouldShowCanvasEmptyHint } from "./editor/emptyState";
import { runMidiExport } from "./editor/midiExport";
import "./dialogs.css";
import {
  getBackendApi,
  type AppState,
  type BackendApi,
  type DirectSpectrumPayload,
  type EditorSettings,
  type FrequencyTrackPayload,
  type KickPitchPayload,
  type MidiTrackPick,
  type MidiTrackSummary,
  type NoteDto,
  type NoteMutationResult,
  type PlaybackState,
  type SpectrogramPayload,
  type ViewState,
} from "./api/bridge";
import {
  AsyncActionGuard,
  createSingleFlightPoll,
  enqueueAppliedTask,
  enqueueRecoverableViewTask,
  enqueueStateTaskAfterSettings,
  LatestRequestGate,
  SerialTaskQueue,
  runWithErrorFeedback,
} from "./api/requestCoordinator";
import type { ToolBackendApi } from "./api/toolsBridge";
import { setLanguage, t, useLanguage } from "./i18n/index.ts";

const defaultSettings: EditorSettings = {
  volume: 85,
  speed: 1,
  notePreview: true,
  previewVolume: 20,
  previewOctave: 0,
  previewSound: "sine",
  exportOctave: 0,
  exportSemitone: 0,
  gridEnabled: false,
  metronomeEnabled: false,
  bpm: 175,
  offsetMs: 0,
  tempoMap: [],
  metronomeVolume: 35,
  snapEnabled: false,
  snapDiv: 1,
  contrast: 115,
  gamma: 75,
  enhance: true,
  displayMode: "wavetone",
  harmonics: "off",
  colormap: "magma",
  analysisProfile: "Normal",
  cqtResolution: "profile default",
  analysisSource: "cqt",
  spectrumThreshold: 2,
  spectrumOpacity: 70,
  spectrumLayerMode: "both",
  curveShape: "ease",
  curveInterpolation: "bezier_pitch",
  targetAngle: 165,
  mutedLayers: [],
};
const defaultView: ViewState = {
  mode: "spec",
  start: 0,
  windowSeconds: 12,
  pitchBottom: 12,
  visibleNotes: 60,
};
const defaultPlayback: PlaybackState = {
  time: 0,
  duration: 60,
  playing: false,
  available: false,
  error: null,
};
type ToolDialog = "blank" | "update" | "preferences" | null;
type PendingDestructiveAction = {
  label: string;
  run(): void | Promise<void>;
  cancel?(): void | Promise<void>;
};

function UnsavedChangesDialog({
  label,
  saving,
  onSave,
  onDiscard,
  onCancel,
}: {
  label: string;
  saving: boolean;
  onSave(): void;
  onDiscard(): void;
  onCancel(): void;
}) {
  const { dialogRef, titleId } = useDialogAccessibility(onCancel);
  return (
    <div className="modal-backdrop">
      <section
        ref={dialogRef}
        tabIndex={-1}
        className="modal-window"
        role="dialog"
        aria-modal="true"
        aria-labelledby={titleId}
      >
        <header className="modal-title">
          <strong id={titleId}>{t("unsaved.title")}</strong>
        </header>
        <div className="dialog-body export-dialog-body">
          <div className="info-card">{t("unsaved.question", { label })}</div>
        </div>
        <div className="dialog-footer">
          <button className="primary" disabled={saving} onClick={onSave}>
            {saving ? t("unsaved.saving") : t("dialog.save")}
          </button>
          <button disabled={saving} onClick={onDiscard}>
            {t("unsaved.discard")}
          </button>
          <button disabled={saving} onClick={onCancel}>
            {t("dialog.cancel")}
          </button>
        </div>
      </section>
    </div>
  );
}

export default function App() {
  useLanguage();
  const [api, setApi] = useState<BackendApi | null>(null),
    [connected, setConnected] = useState(false),
    [settings, setSettings] = useState(defaultSettings),
    [view, setView] = useState(defaultView),
    [playback, setPlayback] = useState(defaultPlayback),
    [notes, setNotes] = useState<NoteDto[]>([]),
    [selected, setSelected] = useState<number[]>([]),
    [spectrum, setSpectrum] = useState<SpectrogramPayload | null>(null),
    [directSpectrum, setDirectSpectrum] =
      useState<DirectSpectrumPayload | null>(null),
    [frequencyTracks, setFrequencyTracks] =
      useState<FrequencyTrackPayload | null>(null),
    [analysisAvailable, setAnalysisAvailable] = useState(false),
    [analysisSource, setAnalysisSource] = useState("cqt"),
    [analysisRevision, setAnalysisRevision] = useState(0),
    [viewportSize, setViewportSize] = useState({ width: 800, height: 500 }),
    [audioName, setAudioName] = useState<string | null>(null),
    [projectPath, setProjectPath] = useState<string | null>(null),
    [dirty, setDirty] = useState(false),
    [busy, setBusy] = useState(false),
    [status, setStatus] = useState("");
  const [adoExportOpen, setAdoExportOpen] = useState(false),
    [adoExportSelectedOnly,setAdoExportSelectedOnly]=useState(false),
    [helpSection, setHelpSection] = useState<string | null>(null),
    [toolDialog, setToolDialog] = useState<ToolDialog>(null),
    [midiTrackPick, setMidiTrackPick] = useState<{ fileName: string; tracks: MidiTrackSummary[] } | null>(null),
    [followPlayback, setFollowPlayback] = useState(true);
  const [panelOpen, setPanelOpen] = useState(true),
    [trackSelection, setTrackSelection] = useState<TrackSelectionState>({
      ids: [],
      range: null,
      useRange: false,
    }),
    [hoveredTrack, setHoveredTrack] = useState<TrackHoverInfo | null>(null);
  const [kickPitch, setKickPitch] = useState<KickPitchPayload | null>(null),
    [kickPitchSelected, setKickPitchSelected] = useState<number[]>([]);
  const [kickPitchPicking, setKickPitchPicking] = useState(false),
    [kickPitchPick, setKickPitchPick] = useState<KickPitchPick | null>(null);
  const pickKickPitchRegion = useCallback((range: TrackSelectionRange) => {
    setKickPitchPicking(false);
    setKickPitchPick((previous) => ({ range, seq: (previous?.seq ?? 0) + 1 }));
  }, []);
  const kickPitchAudioPath = useRef<string | null>(null);
  const [cursorReadout, setCursorReadout] = useState<{
    time: number;
    midi: number;
    peak?: string;
  } | null>(null);
  const [pendingDestructive, setPendingDestructive] =
    useState<PendingDestructiveAction | null>(null);
  const peakRequest = useRef(new LatestRequestGate());
  const spectrumRequests = useRef(new LatestRequestGate());
  const settingsRequests = useRef(new LatestRequestGate());
  // Keep the requested values in sync even when multiple edits precede a React render.
  const settingsSnapshotRef = useRef(settings);
  const pendingSettings = useRef<Partial<EditorSettings>>({});
  const settingsFlush = useRef<Promise<void> | null>(null);
  const stateTransitionPending = useRef(0);
  const mutationQueue = useRef(new SerialTaskQueue());
  const viewQueue = useRef(new SerialTaskQueue());
  const viewRequests = useRef(new LatestRequestGate());
  const playbackRequests = useRef(new LatestRequestGate());
  const trackSelectionRequests = useRef(new LatestRequestGate());
  const destructiveSelection = useRef(new AsyncActionGuard());
  // Updated synchronously when backend notes are applied, before React renders.
  const latestNotes = useRef(notes);
  const latestView = useRef(view);
  const documentGeneration = useRef(0);
  const analysisIdentity = useRef("");
  const pendingSaveGuard = useRef(new AsyncActionGuard());
  const [savingPending, setSavingPending] = useState(false);
  const spectrumRequest = useRef(0);
  const desiredSpectrumKey = useRef("");
  const trackRequest = useRef(0);
  const desiredTrackKey = useRef("");
  const spectrumLoader = useMemo(
    () =>
      api
        ? new DirectSpectrumRegionCache((region) =>
            api.get_spectrum_region(
              region.startTime,
              region.endTime,
              region.minMidi,
              region.maxMidi,
              region.pixelWidth,
              region.pixelHeight,
              region.threshold,
            ),
          )
        : null,
    [api],
  );
  const trackLoader = useMemo(
    () =>
      api
        ? new DirectSpectrumRegionCache<FrequencyTrackPayload>((region) =>
            api.get_frequency_track_region(
              region.startTime,
              region.endTime,
              region.minMidi,
              region.maxMidi,
              region.pixelWidth,
              region.pixelHeight,
            ),
          )
        : null,
    [api],
  );
  const spectrumLayers = spectrumLayersForMode(settings.spectrumLayerMode);
  const visibleSpectrum =
    analysisAvailable && analysisSource !== "vorbis_direct" ? spectrum : null;
  const visibleDirectSpectrum =
    analysisAvailable &&
    analysisSource === "vorbis_direct" &&
    spectrumLayers.raw
      ? directSpectrum
      : null;
  const visibleFrequencyTracks =
    analysisAvailable &&
    analysisSource === "vorbis_direct" &&
    spectrumLayers.tracks
      ? frequencyTracks
      : null;
  const toolsApi = api as ToolBackendApi | null;

  // Keep the view current between input events, before React commits a render.
  function applyViewState(next: ViewState) {
    latestView.current = next;
    setView(next);
  }
  function applyViewChanges(changes: Partial<ViewState>) {
    applyViewState({ ...latestView.current, ...changes });
  }

  function applyState(state: AppState) {
    documentGeneration.current += 1;
    peakRequest.current.invalidate();
    setCursorReadout(null);
    // Ignore playback replies issued for the previous document.
    playbackRequests.current.invalidate();
    trackSelectionRequests.current.invalidate();
    const identity = `${state.audio.path ?? ""}\0${state.analysis.source ?? "cqt"}\0${state.analysis.available}`;
    if (identity !== analysisIdentity.current) {
      analysisIdentity.current = identity;
      setAnalysisRevision((v) => v + 1);
    }
    settingsSnapshotRef.current = state.settings;
    setSettings(state.settings);
    applyViewState(state.view);
    setPlayback(state.playback);
    latestNotes.current = state.notes;
    setNotes(state.notes);
    setSelected((old) => retainValidSelection(old, state.notes.length));
    setTrackSelection({ ids: [], range: null, useRange: false });
    setHoveredTrack(null);
    setAnalysisAvailable(state.analysis.available);
    setAnalysisSource(state.analysis.source ?? "cqt");
    setAudioName(state.audio.name);
    if (state.audio.path !== kickPitchAudioPath.current) {
      // Analysis results belong to one source; the backend drops them too.
      kickPitchAudioPath.current = state.audio.path;
      setKickPitch(null);
      setKickPitchSelected([]);
    }
    setProjectPath(state.projectPath);
    setDirty(state.dirty);
    setBusy(state.busy);
    setStatus(state.status || "");
  }
  async function refreshSpectrum(
    backend = api,
    range: Pick<
      ViewState,
      "start" | "windowSeconds" | "pitchBottom" | "visibleNotes"
    > = view,
  ) {
    if (!backend) return;
    const request = spectrumRequests.current.issue();
    setSpectrum(null);
    const columns = Math.max(
      256,
      Math.min(
        4096,
        Math.ceil(window.innerWidth * (window.devicePixelRatio || 1)),
      ),
    );
    try {
      const payload = await backend.get_spectrogram(
        columns,
        range.start,
        range.start + range.windowSeconds,
        range.pitchBottom - 0.5,
        range.pitchBottom + range.visibleNotes - 0.5,
      );
      if (spectrumRequests.current.isCurrent(request))
        setSpectrum(payload.available ? payload : null);
    } catch (e) {
      if (spectrumRequests.current.isCurrent(request)) {
        setSpectrum(null);
        setStatus(t("status.spectrum_failed", { error: String(e) }));
      }
    }
  }

  /** 環境設定: new-project defaults, reopening the last project, update check. */
  async function applyStartupPreferences(backend: ToolBackendApi, isActive: () => boolean) {
    if (typeof backend.apply_startup_preferences !== "function") return;
    try {
      const startup = await backend.apply_startup_preferences();
      if (!isActive()) return;
      setLanguage(startup.language);
      applyState(startup.state);
      if (startup.reopened && shouldFetchCqtSpectrum(startup.state.analysis.available, startup.state.analysis.source, startup.state.view.mode))
        await refreshSpectrum(backend, startup.state.view);
      if (startup.checkUpdates) {
        const update = await backend.check_for_update();
        if (isActive() && update.ok && update.newer) setToolDialog("update");
      }
    } catch (e) {
      if (isActive()) setStatus(t("status.prefs_failed", { error: String(e) }));
    }
  }

  useEffect(() => {
    let active = true;
    void (async () => {
      while (active) {
        const backend = await getBackendApi();
        if (!active) return;
        if (!backend) {
          await new Promise((resolve) => window.setTimeout(resolve, 500));
          continue;
        }
        try {
          const ping = await backend.ping();
          if (!active) return;
          if (!ping.ok) throw new Error(t("status.backend_not_ready"));
          // Do not expose an API to controls or polling before the initial
          // state is loaded. A failed get_state must leave the UI disconnected.
          const state = await backend.get_state();
          if (!active) return;
          applyState(state);
          setApi(backend);
          setConnected(ping.ok);
          if (shouldFetchCqtSpectrum(state.analysis.available, state.analysis.source, state.view.mode))
            await refreshSpectrum(backend, state.view);
          void applyStartupPreferences(backend as ToolBackendApi, () => active);
          return;
        } catch (e) {
          if (!active) return;
          setConnected(false);
          setStatus(t("status.backend_retry", { error: String(e) }));
          await new Promise((resolve) => window.setTimeout(resolve, 500));
        }
      }
    })();
    return () => {
      active = false;
    };
  }, []);
  useEffect(() => {
    if (!api) return;
    let active = true;
    // A slow bridge call must not be superseded by the next timer tick:
    // otherwise every response can be discarded when latency exceeds 50 ms.
    const pollPlayback = createSingleFlightPoll(async () => {
      const generation = documentGeneration.current;
      const request = playbackRequests.current.issue();
      const next = await api.get_playback_state();
      if (active && generation === documentGeneration.current &&
          playbackRequests.current.isCurrent(request))
        setPlayback(next);
    });
    const id = window.setInterval(
      () => { void pollPlayback(); },
      playback.playing ? 50 : 500,
    );
    return () => {
      active = false;
      window.clearInterval(id);
    };
  }, [api, playback.playing]);
  // CQT requests are debounced by 140 ms below. Invalidate old responses
  // immediately when their view or analysis inputs change; otherwise a slow
  // response can repaint stale spectrum data (or report an obsolete error)
  // before the replacement request is even issued.
  useLayoutEffect(() => {
    spectrumRequests.current.invalidate();
  }, [
    api,
    analysisAvailable,
    analysisSource,
    settings.contrast,
    settings.gamma,
    settings.enhance,
    settings.displayMode,
    settings.harmonics,
    view.mode,
    view.start,
    view.windowSeconds,
    view.pitchBottom,
    view.visibleNotes,
  ]);
  useEffect(() => {
    if (!api || !shouldFetchCqtSpectrum(analysisAvailable, analysisSource, view.mode)) {
      setSpectrum(null);
      return;
    }
    const id = window.setTimeout(() => void refreshSpectrum(api, view), 140);
    return () => window.clearTimeout(id);
  }, [
    api,
    analysisAvailable,
    analysisSource,
    settings.contrast,
    settings.gamma,
    settings.enhance,
    settings.displayMode,
    settings.harmonics,
    view.mode,
    view.start,
    view.windowSeconds,
    view.pitchBottom,
    view.visibleNotes,
  ]);
  useLayoutEffect(() => {
    spectrumLoader?.invalidate();
    spectrumRequest.current += 1;
  }, [
    spectrumLoader,
    analysisAvailable,
    analysisSource,
    analysisRevision,
    settings.spectrumThreshold,
    view.windowSeconds,
    view.pitchBottom,
    view.visibleNotes,
    viewportSize.width,
    viewportSize.height,
  ]);
  useLayoutEffect(() => {
    const request = ++spectrumRequest.current;
    if (
      !spectrumLoader ||
      !analysisAvailable ||
      analysisSource !== "vorbis_direct" ||
      view.mode === "notes" ||
      !spectrumLayers.raw
    ) {
      desiredSpectrumKey.current = "";
      setDirectSpectrum(null);
      return;
    }
    const region = spectrumRegion(
        view,
        viewportSize,
        settings.spectrumThreshold,
      ),
      key = spectrumRegionKey(region);
    desiredSpectrumKey.current = key;
    const prefetch = () => {
      if (!followPlayback || !playback.playing) return;
      const next = nextPrefetchStart(
        view.start,
        view.windowSeconds,
        playback.duration,
      );
      if (next !== null)
        spectrumLoader.prefetch(
          spectrumRegion(view, viewportSize, settings.spectrumThreshold, next),
        );
    };
    const cached = spectrumLoader.peek(region);
    if (cached) {
      setDirectSpectrum(cached.available ? cached : null);
      prefetch();
      return;
    }
    setDirectSpectrum(null);
    void spectrumLoader
      .load(region)
      .then((payload) => {
        if (
          request !== spectrumRequest.current ||
          key !== desiredSpectrumKey.current ||
          !payload
        )
          return;
        setDirectSpectrum(payload.available ? payload : null);
        prefetch();
      })
      .catch((e) => {
        if (request === spectrumRequest.current) setStatus(String(e));
      });
  }, [
    spectrumLoader,
    analysisAvailable,
    analysisSource,
    analysisRevision,
    spectrumLayers.raw,
    settings.spectrumThreshold,
    view.mode,
    view.start,
    view.windowSeconds,
    view.pitchBottom,
    view.visibleNotes,
    viewportSize.width,
    viewportSize.height,
    followPlayback,
    playback.playing,
    playback.duration,
  ]);
  useLayoutEffect(() => {
    trackLoader?.invalidate();
    trackRequest.current += 1;
  }, [
    trackLoader,
    analysisAvailable,
    analysisSource,
    analysisRevision,
    view.windowSeconds,
    view.pitchBottom,
    view.visibleNotes,
    viewportSize.width,
    viewportSize.height,
  ]);
  useLayoutEffect(() => {
    const request = ++trackRequest.current;
    if (
      !trackLoader ||
      !analysisAvailable ||
      analysisSource !== "vorbis_direct" ||
      view.mode === "notes" ||
      !spectrumLayers.tracks
    ) {
      desiredTrackKey.current = "";
      setFrequencyTracks(null);
      return;
    }
    const region = spectrumRegion(view, viewportSize, 0),
      key = spectrumRegionKey(region);
    desiredTrackKey.current = key;
    const prefetch = () => {
      if (!followPlayback || !playback.playing) return;
      const next = nextPrefetchStart(
        view.start,
        view.windowSeconds,
        playback.duration,
      );
      if (next !== null)
        trackLoader.prefetch(spectrumRegion(view, viewportSize, 0, next));
    };
    const cached = trackLoader.peek(region);
    if (cached) {
      setFrequencyTracks(cached.available ? cached : null);
      prefetch();
      return;
    }
    setFrequencyTracks(null);
    void trackLoader
      .load(region)
      .then((payload) => {
        if (
          request !== trackRequest.current ||
          key !== desiredTrackKey.current ||
          !payload
        )
          return;
        setFrequencyTracks(payload.available ? payload : null);
        prefetch();
      })
      .catch((e) => {
        if (request === trackRequest.current) setStatus(String(e));
      });
  }, [
    trackLoader,
    analysisAvailable,
    analysisSource,
    analysisRevision,
    spectrumLayers.tracks,
    view.mode,
    view.start,
    view.windowSeconds,
    view.pitchBottom,
    view.visibleNotes,
    viewportSize.width,
    viewportSize.height,
    followPlayback,
    playback.playing,
    playback.duration,
  ]);
  useEffect(() => {
    if (stateTransitionPending.current > 0 || !followPlayback || !playback.playing || view.windowSeconds <= 0) return;
    const next = followViewportStart(
      view.start,
      view.windowSeconds,
      playback.time,
      playback.duration,
    );
    if (next !== null) {
      applyViewChanges({ start: next });
      // Follow updates must share the manual viewport queue and failure recovery.
      // Otherwise an in-flight follow write can overtake a user's pan/zoom.
      if (api && stateTransitionPending.current === 0)
        void applyViewAction(() => api.set_view({ start: next }), t("status.follow"));
    }
  }, [
    api,
    followPlayback,
    playback.duration,
    playback.playing,
    playback.time,
    view.start,
    view.windowSeconds,
  ]);

  async function patch(changes: Partial<EditorSettings>) {
    // Settings remain visible while the initial backend connection is loading.
    // Never mark an unsent edit dirty or queue it without a usable API.
    if (!api || !connected) {
      setStatus(t("status.settings_wait_backend"));
      return;
    }
    if (stateTransitionPending.current > 0) {
      setStatus(t("status.settings_busy"));
      return;
    }
    // The backend also treats unchanged batches as no-ops. Do not create a
    // false local dirty flag or send an unnecessary request for those batches.
    const previousSettings = settingsSnapshotRef.current;
    if (!acceptSettingsPatch(settingsSnapshotRef, changes)) return;
    const sourceChanged =
      changes.analysisSource !== undefined &&
      changes.analysisSource !== previousSettings.analysisSource;
    if (sourceChanged) {
      peakRequest.current.invalidate();
      setCursorReadout(null);
      trackSelectionRequests.current.invalidate();
      setAnalysisAvailable(false);
      setSpectrum(null);
      setDirectSpectrum(null);
      setFrequencyTracks(null);
      setTrackSelection({ ids: [], range: null, useRange: false });
      setHoveredTrack(null);
    }
    setSettings((v) => ({ ...v, ...changes }));
    setDirty(true);
    pendingSettings.current = { ...pendingSettings.current, ...changes };
    await flushPendingSettings();
  }
  async function flushPendingSettings() {
    if (!api) return;
    if (settingsFlush.current) return settingsFlush.current;
    settingsFlush.current = (async () => {
      while (Object.keys(pendingSettings.current).length) {
        const batch = pendingSettings.current;
        pendingSettings.current = {};
        const request = settingsRequests.current.issue();
        const requestGeneration = documentGeneration.current;
        const isCurrent = () =>
          settingsResponseIsCurrent(
            settingsRequests.current.isCurrent(request),
            Object.keys(pendingSettings.current).length > 0,
            requestGeneration,
            documentGeneration.current,
          );
        try {
          const normalized = await api.update_settings(batch);
          if (isCurrent()) {
            settingsSnapshotRef.current = normalized;
            setSettings(normalized);
          }
        } catch (e) {
          // A newer edit or document may have arrived while the request failed.
          if (isCurrent()) {
            setStatus(t("status.settings_failed", { error: String(e) }));
            try {
              const recovered = (await api.get_state()).settings;
              // Recheck after awaiting recovery: do not overwrite edits made meanwhile.
              if (isCurrent()) {
                settingsSnapshotRef.current = recovered;
                setSettings(recovered);
              }
            } catch {
              /* Keep the visible value and the dirty warning. */
            }
          }
        }
      }
    })().finally(() => {
      settingsFlush.current = null;
    });
    return settingsFlush.current;
  }
  async function applyViewAction(
    action: () => Promise<ViewState>,
    label: string,
  ) {
    if (!api || stateTransitionPending.current > 0) return;
    const request = viewRequests.current.issue();
    const generation = documentGeneration.current;
    const isCurrent = () =>
      viewRequests.current.isCurrent(request) &&
      generation === documentGeneration.current;
    await enqueueRecoverableViewTask(
      viewQueue.current,
      action,
      isCurrent,
      applyViewState,
      async (error) => {
        setStatus(t("status.action_failed", { label, error: String(error) }));
        try {
          // Read the backend's actual view, not the optimistic local value.
          const state = await viewQueue.current.enqueue(() => api.get_state());
          if (isCurrent()) applyViewState(state.view);
        } catch (recoveryError) {
          if (isCurrent())
            setStatus(t("status.view_recover_failed", { error: String(recoveryError) }));
        }
      },
    );
  }
  async function updateView(changes: Partial<ViewState>) {
    if (stateTransitionPending.current > 0) {
      setStatus(t("status.view_busy"));
      return;
    }
    // Match Bridge.set_view time and MIDI bounds before optimistic rendering.
    const currentView = latestView.current;
    const pitchNormalized = clampPitchViewChange(currentView, changes);
    const normalized = clampTimeViewChange(currentView, pitchNormalized, playback.duration);
    // A clamped or repeated input must not cancel follow or enqueue set_view.
    if (!hasEffectiveViewChange(currentView, normalized)) return;
    if (Object.keys(normalized).some((key) => key !== "mode"))
      setFollowPlayback(false);
    if (normalized.mode === "notes") {
      trackSelectionRequests.current.invalidate();
      setTrackSelection({ ids: [], range: null, useRange: false });
      setHoveredTrack(null);
    }
    applyViewChanges(normalized);
    if (api) await applyViewAction(() => api.set_view(normalized), t("status.view_change"));
  }
  async function fitView() {
    if (stateTransitionPending.current > 0) {
      setStatus(t("status.view_busy"));
      return;
    }
    setFollowPlayback(false);
    if (api) await applyViewAction(() => api.fit_view(), t("status.fit"));
  }
  async function performStateAction(
    action: () => Promise<AppState>,
    clearSelection = false,
  ): Promise<AppState> {
    if (!api) throw new Error(t("status.not_connected"));
    stateTransitionPending.current += 1;
    // A pending CQT peak belongs to the previous document or analysis state.
    peakRequest.current.invalidate();
    setCursorReadout(null);
    // Invalidate pending viewport writes before reserving the document queue.
    viewRequests.current.invalidate();
    setBusy(true);
    spectrumRequests.current.invalidate();
    spectrumRequest.current += 1;
    trackRequest.current += 1;
    try {
      // Keep the backend action and applyState inside the edit queue.
      // Edits queued after a document switch are rejected by generation.
      // A prior viewport write must finish before a new document is loaded.
      const guardedAction = async () => {
        await viewQueue.current.enqueue(async () => undefined);
        return action();
      };
      const state = await enqueueStateTaskAfterSettings(
        mutationQueue.current,
        flushPendingSettings,
        guardedAction,
        (next) => {
          applyState(next);
          if (clearSelection) setSelected([]);
        },
      );
      if (shouldFetchCqtSpectrum(state.analysis.available, state.analysis.source, state.view.mode))
        await refreshSpectrum(api, state.view);
      else setSpectrum(null);
      if (!state.analysis.available) {
        setDirectSpectrum(null);
        setFrequencyTracks(null);
      }
      return state;
    } finally {
      stateTransitionPending.current -= 1;
      setBusy(stateTransitionPending.current > 0);
    }
  }
  async function importMidi(): Promise<void> {
    if (!api) return;
    let picked: MidiTrackPick;
    try {
      picked = await api.pick_midi_tracks_dialog();
    } catch (e) {
      setStatus(String(e));
      return;
    }
    if (picked.cancelled) return;
    if (picked.tracks.length === 0) {
      setStatus(t("status.midi_no_notes"));
      return;
    }
    if (picked.tracks.length === 1) {
      await runStateAction(() => api.import_midi_tracks([picked.tracks[0].index]), true);
      return;
    }
    setMidiTrackPick({ fileName: picked.fileName, tracks: picked.tracks });
  }
  async function importAdoFAITempo(): Promise<void> {
    if (!api || !connected || stateTransitionPending.current > 0) return;
    const generation = documentGeneration.current;
    const isCurrent = () => generation === documentGeneration.current && stateTransitionPending.current === 0;
    try {
      const picked = await api.pick_adofai_tempo_dialog();
      if (!picked || !isCurrent()) return;
      setStatus(picked.status);
      await patch({ tempoMap: picked.tempoMap });
    } catch (error) {
      if (isCurrent()) setStatus(String(error));
    }
  }
  async function runStateAction(
    action: () => Promise<AppState>,
    clearSelection = false,
  ): Promise<void> {
    try {
      await performStateAction(action, clearSelection);
    } catch (e) {
      setStatus(String(e));
    }
  }
  function requestDestructive(
    label: string,
    run: () => void | Promise<void>,
    cancel?: () => void | Promise<void>,
  ) {
    if (dirty) setPendingDestructive({ label, run, cancel });
    else void run();
  }
  async function cancelPendingDestructive(status?: string) {
    const pending = pendingDestructive;
    setPendingDestructive(null);
    try {
      await pending?.cancel?.();
    } catch (e) {
      setStatus(String(e));
      return;
    }
    if (status) setStatus(status);
  }
  async function saveThenContinue() {
    await pendingSaveGuard.current.run(async () => {
      const pending = pendingDestructive;
      if (!api || !pending) return;
      stateTransitionPending.current += 1;
      viewRequests.current.invalidate();
      setSavingPending(true);
      setBusy(true);
      let state: AppState | undefined;
      try {
        // Reserve the edit queue before waiting for settings and viewport writes.
        state = await enqueueStateTaskAfterSettings(
          mutationQueue.current,
          flushPendingSettings,
          async () => {
            await viewQueue.current.enqueue(async () => undefined);
            return api.save_project_dialog();
          },
          applyState,
        );
      } catch (e) {
        setStatus(String(e));
      } finally {
        stateTransitionPending.current -= 1;
        setBusy(stateTransitionPending.current > 0);
        setSavingPending(false);
      }
      if (!state) return;
      if (state.dirty) {
        await cancelPendingDestructive(
          t("status.save_cancelled"),
        );
        return;
      }
      setPendingDestructive(null);
      try {
        await pending.run();
      } catch (e) {
        setStatus(String(e));
      }
    });
  }
  async function discardThenContinue() {
    if (pendingSaveGuard.current.isRunning) return;
    const pending = pendingDestructive;
    if (!pending) return;
    setPendingDestructive(null);
    stateTransitionPending.current += 1;
    try {
      await flushPendingSettings();
      await pending.run();
    } catch (e) {
      setStatus(String(e));
    } finally {
      stateTransitionPending.current -= 1;
    }
  }
  function applyMutation(
    result: NoteMutationResult,
    selection?: number[],
    markDirty = true,
  ) {
    latestNotes.current = result.notes;
    setNotes(result.notes);
    setStatus(result.status);
    if (result.dirty !== undefined) setDirty(result.dirty);
    else if (markDirty && result.changed !== false) setDirty(true);
    setSelected((old) =>
      selectionAfterMutation(old, selection, result.notes.length, result.changed),
    );
  }
  async function queuedMutation(
    call: () => Promise<NoteMutationResult>,
    selection: (result: NoteMutationResult) => number[] | undefined,
    markDirty: (result: NoteMutationResult) => boolean = () => true,
    requireFreshNotes = false,
  ) {
    const generation = documentGeneration.current;
    const snapshot = notes;
    // A queued edit may refer to indices from a render preceding another edit.
    // Check both before the backend call and after its response.
    const isCurrent = () =>
      generation === documentGeneration.current &&
      (!requireFreshNotes || latestNotes.current === snapshot);
    return runWithErrorFeedback(
      () => enqueueAppliedTask(
        mutationQueue.current,
        call,
        (result) => applyMutation(result, selection(result), markDirty(result)),
        isCurrent,
      ),
      () => undefined,
      (message) => {
        if (generation === documentGeneration.current) setStatus(t("status.edit_failed", { error: message }));
      },
    );
  }
  async function queuedSelectionMutation(
    call: () => Promise<NoteMutationResult>,
    selection: (result: NoteMutationResult) => number[] | undefined,
    markDirty: (result: NoteMutationResult) => boolean = () => true,
  ) {
    return queuedMutation(call, selection, markDirty, true);
  }
  function queueExternalMutation(
    call: () => Promise<NoteMutationResult>,
    selection: (result: NoteMutationResult) => number[] | undefined = () => undefined,
  ) {
    return queuedSelectionMutation(call, selection);
  }
  async function addNote(
    start: number,
    end: number,
    midi: number,
    kind: "note" | "curve",
    endMidi: number,
  ) {
    if (api)
      await queuedMutation(
        () => api.add_note(start, end, midi, kind, endMidi),
        (r) => (r.index === undefined ? [] : [r.index]),
      );
  }
  async function moveNotes(indices: number[], dx: number, dy: number) {
    if (api && indices.length)
      await queuedSelectionMutation(
        () => api.move_notes(indices, dx, dy),
        () => indices,
      );
  }
  async function duplicateMove(indices: number[], dx: number, dy: number) {
    if (api && indices.length)
      await queuedSelectionMutation(
        () => api.duplicate_notes_shifted(indices, dx, dy),
        (r) => r.indices ?? [],
      );
  }
  async function resizeNotes(
    indices: number[],
    edge: "start" | "end",
    delta: number,
  ) {
    if (api && indices.length)
      await queuedSelectionMutation(
        () => api.resize_notes(indices, edge, delta),
        () => indices,
      );
  }
  async function deleteNotes(indices = selected) {
    if (!api || !indices.length) return;
    // Even disjoint index sets become stale after an earlier deletion shifts notes.
    // Do not queue another delete until the first request has settled.
    await destructiveSelection.current.run(async () => {
      await queuedSelectionMutation(
        () => api.delete_notes(indices),
        () => [],
      );
    });
  }
  async function cutRange(indices: number[], start: number, end: number) {
    if (api && indices.length)
      await destructiveSelection.current.run(async () => {
        await queuedSelectionMutation(
          () => api.cut_notes_range(indices, start, end),
          (r) => r.indices ?? [],
          (r) => r.changed !== false,
        );
      });
  }
  async function duplicate() {
    if (api && selected.length)
      await queuedSelectionMutation(
        () => api.duplicate_notes(selected),
        (r) => r.indices ?? [],
      );
  }
  async function quantize() {
    if (api && selected.length)
      await queuedSelectionMutation(
        () => api.quantize_notes(selected),
        () => selected,
      );
  }
  async function splitSelected() {
    if (api && selected.length)
      await queuedSelectionMutation(
        () => api.split_notes(selected, playback.time),
        (r) => (r.indices?.length ? r.indices : selected),
      );
  }
  async function copySelected() {
    // Empty selection must not occupy the edit queue or report a stale no-op.
    if (api && selected.length) {
      const generation = documentGeneration.current;
      const snapshot = notes;
      await runWithErrorFeedback(
        () => enqueueAppliedTask(
          mutationQueue.current,
          () => api.copy_notes(selected),
          (result) => setStatus(result.status),
          () => generation === documentGeneration.current && latestNotes.current === snapshot,
        ),
        () => undefined,
        (message) => { if (generation === documentGeneration.current) setStatus(t("status.copy_failed", { error: message })); },
      );
    }
  }
  async function cutSelected() {
    // An empty cut must not reserve the destructive-action guard: a later
    // valid Delete/Cut could otherwise be dropped while this no-op is queued.
    if (api && selected.length)
      await destructiveSelection.current.run(async () => {
        await queuedSelectionMutation(
          () => api.cut_notes(selected),
          () => [],
          (r) => r.changed !== false,
        );
      });
  }
  async function pasteAtPlayback() {
    if (api)
      await queuedMutation(
        () => api.paste_notes(playback.time),
        (r) => r.indices ?? [],
        (r) => r.changed !== false,
      );
  }
  async function applyTargetAngle() {
    // No selected notes: avoid a needless backend call and status overwrite.
    if (api && selected.length)
      await queuedSelectionMutation(
        () => api.apply_target_angle(selected, settings.targetAngle),
        () => selected,
        (r) => r.changed !== false,
      );
  }
  // Playback commands mutate backend state and must not overtake document loads.
  async function queuedPlaybackAction(call: () => Promise<PlaybackState>) {
    const generation = documentGeneration.current;
    await runWithErrorFeedback(
      () => enqueueAppliedTask(
        mutationQueue.current,
        async () => {
          const request = playbackRequests.current.issue();
          return { request, next: await call() };
        },
        ({ request, next }) => {
          if (playbackRequests.current.isCurrent(request)) setPlayback(next);
        },
        () => generation === documentGeneration.current,
      ),
      () => undefined,
      (message) => { if (generation === documentGeneration.current) setStatus(t("status.playback_failed", { error: message })); },
    );
  }
  async function seekTo(t: number) {
    if (api) await queuedPlaybackAction(() => api.seek_to(t));
    else setPlayback((p) => ({ ...p, time: t }));
  }
  async function togglePlayback() {
    // The Space shortcut must honor the same availability as the Play button.
    if (api && playbackToggleEnabled(connected, playback))
      await queuedPlaybackAction(() => api.toggle_playback());
  }
  async function stopPlayback() {
    if (api) await queuedPlaybackAction(() => api.stop_playback());
  }
  async function seekRelative(s: number) {
    if (api) await queuedPlaybackAction(() => api.seek_relative(s));
  }
  async function mode(v: ViewState["mode"]) {
    await updateView({ mode: v });
  }
  async function undo() {
    if (api)
      await queuedMutation(
        () => api.undo(),
        () => [],
        (r) => r.changed !== false,
      );
  }
  async function redo() {
    if (api)
      await queuedMutation(
        () => api.redo(),
        () => [],
        (r) => r.changed !== false,
      );
  }
  async function cursorMoved(time: number, midi: number) {
    // Issue before the early return: moving into a non-CQT view also
    // invalidates any pending response from the previous cursor position.
    const request = peakRequest.current.issue();
    const generation = documentGeneration.current;
    setCursorReadout({ time, midi });
    if (!api || !analysisAvailable || analysisSource === "vorbis_direct" ||
        stateTransitionPending.current > 0)
      return;
    try {
      const peak = await api.get_cursor_peak(time, midi, 5);
      if (!peakRequest.current.isCurrent(request) ||
          generation !== documentGeneration.current ||
          stateTransitionPending.current > 0) return;
      const label = formatCursorPeakLabel(peak);
      if (label !== null)
        setCursorReadout({ time: peak.time ?? time, midi, peak: label });
    } catch {
      /* Cursor diagnostics must not interrupt editing. */
    }
  }
  // A newer Note selection must supersede any pending asynchronous Track range.
  // Otherwise a slow range lookup can erase a later Ctrl+A or canvas selection.
  function changeNoteSelection(indices: number[]) {
    trackSelectionRequests.current.invalidate();
    setSelected(indices);
  }
  function changeTrackSelection(selection: TrackSelectionState) {
    // Inspector edits must supersede an in-flight canvas range lookup too.
    trackSelectionRequests.current.invalidate();
    setTrackSelection(selection);
    if (selection.ids.length) setPanelOpen(true);
  }
  async function findTracks(range: TrackSelectionRange): Promise<number[] | null> {
    if (!api || stateTransitionPending.current > 0) return null;
    const generation = documentGeneration.current;
    const request = trackSelectionRequests.current.issue();
    const isCurrent = () =>
      generation === documentGeneration.current &&
      stateTransitionPending.current === 0 &&
      trackSelectionRequests.current.isCurrent(request);
    return resolveTrackLookup(
      () => api.find_frequency_tracks(
        range.startTime,
        range.endTime,
        range.minMidi,
        range.maxMidi,
      ),
      isCurrent,
      setStatus,
    );
  }
  async function convertTracks(
    trackIds: number[],
    conversionMode: "fixed" | "curve",
    range: TrackSelectionRange | null,
  ) {
    if (!api || !trackIds.length) return;
    setBusy(true);
    try {
      await queuedMutation(
        () => api.create_notes_from_tracks(
          trackIds,
          conversionMode,
          range?.startTime ?? null,
          range?.endTime ?? null,
        ),
        (result) => result.indices ?? [],
        (result) => result.changed !== false,
      );
    } catch (e) {
      setStatus(String(e));
    } finally {
      setBusy(false);
    }
  }
  async function convertSelectedTracks(conversionMode: "fixed" | "curve") {
    await convertTracks(
      trackSelection.ids,
      conversionMode,
      trackSelection.useRange ? trackSelection.range : null,
    );
  }
  function exportMidi(selectedOnly = false) {
    if (!api) return;
    const generation = documentGeneration.current;
    const snapshot = notes;
    // Capture the selection at invocation time, not when earlier edits finish.
    const selectedAtRequest = [...selected];
    const action =
      selectedOnly && toolsApi
        ? () => toolsApi.export_selected_midi_dialog(selectedAtRequest)
        : () => api.export_midi_dialog();
    // Exports read the current backend document. Keep them in the same order
    // as edits and document replacements, and drop stale queued exports.
    void enqueueAppliedTask(
      mutationQueue.current,
      () => runMidiExport(action, (message) => {
        if (generation === documentGeneration.current) setStatus(message);
      }),
      () => undefined,
      () => generation === documentGeneration.current &&
        (!selectedOnly || latestNotes.current === snapshot),
    );
  }

  const stateAction = (fn: () => Promise<AppState>) => void runStateAction(fn),
    nudgeSeconds = settings.snapEnabled
      ? 60 / Math.max(1, settings.bpm) / Math.max(1, settings.snapDiv)
      : 0.01;
  const openAudioSafely = () =>
    api &&
    requestDestructive(t("unsaved.open_audio"), () =>
      runStateAction(() => api.open_audio()),
    );
  const loadProjectSafely = () =>
    api &&
    requestDestructive(t("unsaved.load_project"), () =>
      runStateAction(() => api.load_project_dialog(), true),
    );
  useEffect(() => {
    if (!api) return;
    const requested = () =>
      setPendingDestructive({
        label: t("unsaved.close_window"),
        run: async () => {
          await api.close_window();
        },
        cancel: async () => {
          await api.cancel_window_close();
        },
      });
    window.addEventListener("adopyhz-close-requested", requested);
    return () =>
      window.removeEventListener("adopyhz-close-requested", requested);
  }, [api]);
  useEditorShortcuts({
    disabled: Boolean(
      adoExportOpen || helpSection || toolDialog || pendingDestructive,
    ),
    api,
    notes,
    selected,
    playbackTime: playback.time,
    view,
    nudgeSeconds,
    openAudio: openAudioSafely,
    saveProject: () => api && stateAction(() => api.save_project_dialog()),
    saveProjectAs: () => api && stateAction(() => api.save_project_as_dialog()),
    loadProject: loadProjectSafely,
    importMidi: () => api && void importMidi(),
    exportMidi: () => exportMidi(),
    openAdoExport: () => {setAdoExportSelectedOnly(false);setAdoExportOpen(true)},
    openHelp: () => setHelpSection("quick_start"),
    setStatus,
    undo: () => void undo(),
    redo: () => void redo(),
    duplicate: () => void duplicate(),
    quantize: () => void quantize(),
    select: changeNoteSelection,
    clearTracks: () => changeTrackSelection({ ids: [], range: null, useRange: false }),
    copy: () => void copySelected(),
    cut: () => void cutSelected(),
    paste: () => void pasteAtPlayback(),
    applyTargetAngle: () => void applyTargetAngle(),
    move: (i, dx, dy) => void moveNotes(i, dx, dy),
    stop: () => void stopPlayback(),
    play: () => void togglePlayback(),
    deleteSelected: () => void deleteNotes(),
    mode: (v) => void mode(v),
    seek: (d) => void seekRelative(d),
    seekTo: (t) => void seekTo(t),
    updateView: (c) => void updateView(c),
  });

  const menus = toolsApi ? (
    <AppMenus
      hasSelection={selected.length > 0}
      hasProject={Boolean(projectPath)}
      onOpenAudio={openAudioSafely}
      onLoadProject={loadProjectSafely}
      onSaveProject={() => api && stateAction(() => api.save_project_dialog())}
      onSaveProjectAs={() =>
        api && stateAction(() => api.save_project_as_dialog())
      }
      onImportMidi={() => api && void importMidi()}
      onExportMidi={() => exportMidi()}
      onExportAdo={() => {setAdoExportSelectedOnly(false);setAdoExportOpen(true)}}
      onBlankWorkspace={() =>
        requestDestructive(t("unsaved.blank_workspace"), () =>
          setToolDialog("blank"),
        )
      }
      onLoadNotesOnly={() =>
        requestDestructive(t("unsaved.load_notes_only"), () =>
          runStateAction(() => toolsApi.load_project_notes_only_dialog(), true),
        )
      }
      onMergeProject={() =>
        void runStateAction(() => toolsApi.merge_project_notes_dialog(), true)
      }
      onRelinkProjectAudio={() =>
        api && stateAction(() => api.relink_project_audio_dialog())
      }
      onExportSelectedMidi={() => exportMidi(true)}
      onExportSelectedAdo={() => {
        setAdoExportSelectedOnly(true);setAdoExportOpen(true);
        setStatus(t("status.selected_export_hint"));
      }}
      onUndo={() => void undo()}
      onRedo={() => void redo()}
      onDuplicate={() => void duplicate()}
      onQuantize={() => void quantize()}
      onMoveOctave={(semitones) => void moveNotes(selected, 0, semitones)}
      onSplit={() => void splitSelected()}
      onReanalyze={() => stateAction(() => toolsApi.reanalyze_audio())}
      onUpdates={() => setToolDialog("update")}
      onPreferences={() => setToolDialog("preferences")}
      onHelp={() => setHelpSection("quick_start")}
    />
  ) : null;

  return (
    <div className="app">
      <TopToolbar
        connected={connected}
        audioName={audioName}
        hasPlayableContent={audioName !== null || notes.length > 0}
        dirty={dirty}
        playback={playback}
        view={view}
        menus={menus}
        panelOpen={panelOpen}
        onTogglePanel={() => setPanelOpen((value) => !value)}
        onSeek={(t) => void seekTo(t)}
        onStop={() => void stopPlayback()}
        onPlay={() => void togglePlayback()}
        onMode={(v) => void mode(v)}
      />
      <main className={panelOpen ? "workspace" : "workspace panel-collapsed"}>
        <section className="editor">
          <div className="editor-stage">
            <EditorCanvas
              documentGeneration={documentGeneration.current}
              notes={notes}
              selected={selected}
              settings={settings}
              view={view}
              playback={playback}
              spectrum={visibleSpectrum}
              directSpectrum={visibleDirectSpectrum}
              frequencyTracks={visibleFrequencyTracks}
              kickPitch={kickPitch}
              kickPitchSelected={kickPitchSelected}
              kickPitchPicking={kickPitchPicking}
              onKickPitchPicked={pickKickPitchRegion}
              trackSelection={trackSelection}
              onViewportSize={setViewportSize}
              onSelect={changeNoteSelection}
              onAdd={addNote}
              onMove={moveNotes}
              onDuplicateMove={duplicateMove}
              onResize={resizeNotes}
              onDelete={deleteNotes}
              onCutRange={cutRange}
              onSeek={seekTo}
              onView={updateView}
              onCursorMove={(time, midi) => void cursorMoved(time, midi)}
              onTrackHover={setHoveredTrack}
              onTrackSelectionChange={changeTrackSelection}
              onFindTracks={findTracks}
            />
            {shouldShowCanvasEmptyHint(audioName, notes.length) && (
              <div className="canvas-empty" aria-hidden="true">
                <strong>{t("frame.empty_title")}</strong>
                <span>
                  {t("frame.empty_drag")}{" "}
                  <kbd>Ctrl+O</kbd>
                </span>
                <small>{t("frame.empty_blank")}</small>
              </div>
            )}
          </div>
          <div className="canvas-readout" aria-live="off">
            {/* Off the Canvas there is nothing to read; leave the band empty. */}
            {cursorReadout && (
              <>
                <span>{`${cursorReadout.time.toFixed(3)} s`}</span>
                <span>{`MIDI ${cursorReadout.midi.toFixed(2)}`}</span>
                <span>
                  {`${midiLabel(cursorReadout.midi)} · ${midiToHz(cursorReadout.midi).toFixed(2)} Hz`}
                </span>
              </>
            )}
            {hoveredTrack && (
              <strong>{formatTrackHoverReadout(hoveredTrack)}</strong>
            )}
            {!hoveredTrack && cursorReadout?.peak && (
              <strong>{cursorReadout.peak}</strong>
            )}
          </div>
          <Timeline
            view={view}
            playback={playback}
            followPlayback={followPlayback}
            onFollowPlayback={setFollowPlayback}
            onView={(c) => void updateView(c)}
            onFit={() => void fitView()}
          />
        </section>
        {panelOpen && (
          <SettingsPanel
            api={api}
            settings={settings}
            notes={notes}
            selected={selected}
            audioName={audioName}
            busy={busy}
            analysisAvailable={analysisAvailable}
            actualAnalysisSource={analysisSource}
            trackSelection={trackSelection}
            hoveredTrack={hoveredTrack}
            onPatch={patch}
            onStateAction={runStateAction}
            onQueuedMutation={queueExternalMutation}
            onStatus={setStatus}
            onTrackSelectionChange={changeTrackSelection}
            onConvertTracks={convertSelectedTracks}
            viewStart={view.start}
            playbackTime={playback.time}
            onImportTempo={importAdoFAITempo}
            kickPitch={kickPitch}
            kickPitchSelected={kickPitchSelected}
            onKickPitch={(payload, ids) => {
              setKickPitch(payload);
              setKickPitchSelected(ids);
            }}
            onKickPitchSelect={setKickPitchSelected}
            kickPitchPicking={kickPitchPicking}
            kickPitchPick={kickPitchPick}
            onKickPitchPickingChange={setKickPitchPicking}
          />
        )}
      </main>
      <footer className="statusbar" role="status" aria-live="polite">
        <span>{busy ? t("dialog.processing") : status || t("frame.ready")}</span>
        <span>
          {projectPath ? projectPath.split(/[\\/]/).pop() : t("frame.no_project")}{" "}
          · {t("frame.note_count", { count: notes.length })}
        </span>
      </footer>
      {adoExportOpen && api && (
        <AdoFAIExportDialog
          api={api}
          selected={selected}
          documentGeneration={documentGeneration.current}
          defaultSelectedOnly={adoExportSelectedOnly}
          onClose={() => setAdoExportOpen(false)}
          onStatus={setStatus}
          onHelp={(s) => {
            setAdoExportOpen(false);
            setHelpSection(s ?? "adofai_export");
          }}
        />
      )}{" "}
      {helpSection && api && (
        <HelpDialog
          api={api}
          initialSection={helpSection}
          onClose={() => setHelpSection(null)}
        />
      )}{" "}
      {toolDialog === "blank" && toolsApi && (
        <BlankWorkspaceDialog
          api={toolsApi}
          onClose={() => setToolDialog(null)}
          onStatus={setStatus}
          onApply={async (options) => {
            await performStateAction(() => toolsApi.apply_blank_workspace(options));
          }}
        />
      )}{" "}
      {midiTrackPick && api && (
        <MidiTrackDialog
          fileName={midiTrackPick.fileName}
          tracks={midiTrackPick.tracks}
          onClose={() => setMidiTrackPick(null)}
          onImport={(indices) => {
            setMidiTrackPick(null);
            void runStateAction(() => api.import_midi_tracks(indices), true);
          }}
        />
      )}{" "}
      {toolDialog === "preferences" && toolsApi && (
        <PreferencesDialog
          api={toolsApi}
          settings={settings}
          onClose={() => setToolDialog(null)}
          onStatus={setStatus}
        />
      )}
      {toolDialog === "update" && toolsApi && (
        <UpdateDialog
          api={toolsApi}
          onClose={() => setToolDialog(null)}
          onStatus={setStatus}
        />
      )}
      {pendingDestructive && (
        <UnsavedChangesDialog
          label={pendingDestructive.label}
          saving={savingPending}
          onSave={() => void saveThenContinue()}
          onDiscard={() => void discardThenContinue()}
          onCancel={() => {
            if (!pendingSaveGuard.current.isRunning)
              void cancelPendingDestructive();
          }}
        />
      )}
    </div>
  );
}
