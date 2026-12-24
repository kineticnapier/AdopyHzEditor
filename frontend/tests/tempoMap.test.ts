import assert from "node:assert/strict";
import test from "node:test";
import { TempoMap, tempoChangeLabels } from "../src/editor/tempoMap.ts";

// Same fixture as tests/test_tempo_map.py.
const segments = [
  { time: 0.25, bpm: 120 },
  { time: 1.375, bpm: 240 },
  { time: 2.125, bpm: 60 },
];

test("continuous beat positions, snapping and grid lines match Python", () => {
  const tempo = new TempoMap(segments, 175, 0);
  for (const [time, beat] of [[0, -0.5], [0.25, 0], [1.25, 2], [1.375, 2.25], [2.125, 5.25], [3.875, 7]]) {
    assert.equal(tempo.beatAt(time), beat);
    assert.equal(tempo.timeAt(beat), time);
  }
  assert.equal(tempo.snap(1.374, 2), 1.25);
  assert.equal(tempo.snap(1.375, 2), 1.4375);
  assert.equal(tempo.snap(1.376, 2), 1.4375);
  assert.equal(tempo.snap(1.375, 4), 1.375);
  assert.deepEqual(tempo.gridLines(0.9, 1.65, 2).map(({ index, time }) => [index, time]), [
    [2, 0.75], [3, 1], [4, 1.25], [5, 1.4375], [6, 1.5625], [7, 1.6875],
  ]);
});

test("long grids stay bounded and single segments match legacy settings", () => {
  const dense = new TempoMap([{ time: 0, bpm: 9999 }, { time: 10, bpm: 10000 }], 175, 0);
  const grid = dense.gridLines(0, 36000, 64);
  assert.ok(grid.length > 1000 && grid.length <= 2000);
  assert.deepEqual(grid[0], { index: 0, time: 0 });
  const legacy = new TempoMap([], 120, 250);
  const single = new TempoMap(segments.slice(0, 1), 175, 0);
  assert.deepEqual(single.gridLines(0, 7, 2), legacy.gridLines(0, 7, 2));
  assert.equal(single.snap(0.375, 2), legacy.snap(0.375, 2));
});

test("tempo changes say what the BPM was and what it becomes", () => {
  const rows = [{ time: 0, bpm: 150 }, { time: 1, bpm: 200 }, { time: 2, bpm: 200 }, { time: 3, bpm: 187.50004 }];
  assert.deepEqual(tempoChangeLabels(rows), [
    { time: 0, text: "150 BPM" },
    { time: 1, text: "150 → 200 BPM" },
    { time: 2, text: "200 BPM" },
    { time: 3, text: "200 → 187.5 BPM" },
  ]);
});
