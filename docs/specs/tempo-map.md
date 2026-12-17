# Tempo map (BPM changes) — spec for implementation

Branch: `feat/tempo-map` (from `main`). Do not merge or push to `main`.

## Why

Users chart songs whose tempo changes (first target: "TremENDous (coal remix)",
an accelerating intro then many changes). Hz export itself is time-based and
already works; what breaks is everything that assumes **one** BPM:

| Feature | Where | Today |
|---|---|---|
| Grid lines drawn on the canvas | `frontend/src/editor/EditorCanvas.tsx` (`boundedGridRange`), `frontend/src/editor/editorMath.ts` | one `bpm` + `offsetMs` |
| Snap while drawing/moving notes | `web/notes.py` (~l.134, 202, 548), `web/editing.py` | `60 / bpm / snapDiv`, `offsetMs` |
| Quantize (Q) | `web/notes.py` (~l.406) | same |
| Metronome | `web/backend.py` `_apply_player_settings` → `core/audio_player.py` `set_metronome(bpm, offset_sec)` | same |
| ADOFAI export grid origin (beat-synced ratio polyrhythm) | `web/adofai.py` ~l.268 (`offsetMs`) | same |
| MIDI import | `web/io.py` `_midi_tempo_bpm`, `_apply_imported_midi_notes` | uses only the first tempo |
| Project file | `web/io.py` `PROJECT_SETTING_FIELDS` (`grid_bpm`, `grid_offset_ms`) | single value |

## Data model

A tempo map is an ordered list of segments:

```json
"tempoMap": [
  {"time": 0.0,    "bpm": 191.3333},
  {"time": 4.808,  "bpm": 300.0},
  {"time": 30.408, "bpm": 320.0}
]
```

- `time` = seconds in the song where the segment starts (the first one is the
  grid origin and replaces `offsetMs`). `bpm` > 0.
- Beat positions are continuous across segments: beat index at time `t` =
  beats up to the segment start + `(t - seg.time) * seg.bpm / 60`.
- Empty or missing map = current behaviour (`bpm` + `offsetMs`). Keep `bpm` /
  `offsetMs` working: a one-segment map must behave exactly like today.
- Put the math in one Python module (e.g. `core/tempo_map.py`) and one TS module
  (e.g. `frontend/src/editor/tempoMap.ts`): `beat_at(t)`, `time_at(beat)`,
  `snap(t, div)` (nearest `1/div` beat, respecting segment boundaries),
  `grid_lines(t0, t1, div)` (bounded count, like `boundedGridRange`).
  Everything listed in the table above calls these instead of `60 / bpm`.

## Persistence

- New project key `tempo_map` (list of `[time, bpm]`) in `PROJECT_SETTING_FIELDS`
  with type `list`; settings key `tempoMap`. Old projects without it load as today.
- Validate on load and in `update_settings`: sorted by time, finite, bpm in
  1–10000, at most 4096 segments; reject the whole batch on any bad value
  (same pattern as `_normalize_setting`).

## UI (Settings panel → グリッド / スナップ)

- Under BPM / オフセット: a compact segment list (開始秒, BPM) with
  「＋ 再生位置に追加」, delete per row. When the list has rows, the single
  BPM / オフセット inputs are hidden (the first row is the origin).
- 「ADOFAI譜面から読み込む…」: pick a `.adofai`, read its tempo (see below),
  show the result in the list for the user to edit. Do not change notes.
- All new strings go through `frontend/src/i18n/ja.ts` / `en.ts` (keys under
  `panel.tempo_*`), backend messages through `locales/*.json` `msg.*`.
- Grid lines: draw a stronger line at each segment start.

## Reading tempo from an ADOFAI chart

Use the existing tile-timing simulation `exporters/adofai_kps.tile_travel_seconds`
(follows SetSpeed Bpm/Multiplier, Twirl, Pause, midspins; ADOFAI floor
numbering: `angleData[k]` is floor k+1). Song time of floor `f` =
`start(f) - start(1) + settings.offset / 1000`.

Chart speed is often a multiple of the musical tempo (players double/halve,
use 90°/60° angles). So:

- Take `settings.bpm` and every `SetSpeed` with `speedType == "Bpm"`; for
  `Multiplier` keep the running value but **do not** create a segment
  (multipliers are rhythm patterns, not tempo).
- Fold each BPM into the range 120–240 by doubling/halving, then merge
  consecutive segments whose folded BPM is equal (±0.01).
- Show the folded list; the user corrects it. This is a starting point, not
  ground truth.

Reference data from `F:\create map\TremENDous (coal remix) REMAKE\level.adofai`
(read-only; do not modify the user's files). `settings.bpm` 286.9999,
`offset` 0. Bpm-type SetSpeed with song times computed as above
(raw chart BPM, before folding):

```
floor 22   4.181 s  191.3333      floor 6474  204.405 s  280
floor 23   4.808 s  300           floor 6506  207.833 s  2160
floor 162 30.408 s  320           floor 8159  241.611 s  2080
floor 174 31.908 s  350           floor 8237  243.457 s  480
floor 186 33.280 s  370           floor 8405  251.457 s  480
floor 200 34.577 s  400           floor 8582  259.457 s  1040
floor 214 35.777 s  460           floor 8636  261.303 s  1120
floor 4231 128.647 s 1720         floor 8690  263.018 s  1200
floor 4457 130.879 s 1600         floor 8744  264.618 s  1280
floor 4663 133.279 s 3040         floor 8798  266.118 s  2720
floor 4829 135.806 s 720          floor 8884  267.530 s  1440
floor 4877 138.472 s 680          floor 8938  268.863 s  3040
floor 4925 141.296 s 1320         floor 9021  270.126 s  3280
floor 5024 144.205 s 2560         floor 9107  271.297 s  3520
floor 6448 201.205 s 300          floor 9171  272.388 s  3760
                                  floor 9235  273.409 s  500
floor 13346 381.889 s 2080 / 13407 383.735 s 2160 / 13468 385.513 s 2240 / 13529 387.227 s 2280
```

The project there is `project.adopyhz` (0 notes, audio
`Tremendous_Coal_Remix.wav`, `grid_bpm` 175). Use copies under the scratch
folder for manual checks.

## MIDI import

Build the tempo map from all MIDI tempo events (`importers/midi.py`
`MidiImportResult.tempo_events`, convert ticks → seconds with the same
function the importer uses for note times) instead of only the first one.

## Tests (required)

Python (`tests/test_tempo_map.py`):
- beat/time round trip across segments; snap at and around a boundary;
  grid line count is bounded for a long song at high BPM.
- one-segment map gives identical snap / quantize / metronome positions to
  the current `bpm` + `offsetMs` path.
- project save → load keeps the map; old project without the key loads.
- invalid maps (unsorted, NaN, bpm 0) are rejected without partial changes.
- ADOFAI reader on a small synthetic level (Bpm + Multiplier events) gives
  the expected folded segments.
- MIDI with two tempo events produces two segments at the right seconds.

Frontend (`frontend/tests/tempoMap.test.ts`): `beat_at` / `time_at` / grid
lines match the Python module on the same fixtures.

Run before committing: `.venv\Scripts\python.exe scripts\ci_unittest_runner.py`
and in `frontend`: `npm test`, `npx tsc --noEmit -p .`, `npm run build`.

## Out of scope

- Time signatures (assume 4 beats per bar for bar lines).
- Changing how Hz export computes tiles (it is time-based already).
- Editing the user's charts or audio.

## Done when

- A tempo map can be entered by hand or read from the chart above, saved in
  the project, and grid / snap / quantize / metronome follow it.
- All existing tests pass, new tests cover the points above.
- Commits on `feat/tempo-map` only; nothing pushed.
