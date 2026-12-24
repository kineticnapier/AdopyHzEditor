export type TempoSegment = { time: number; bpm: number };

export const MAX_TEMPO_SEGMENTS = 4096;

function segmentIndex(starts: readonly number[], position: number): number {
  let low = 0;
  let high = starts.length;
  while (low < high) {
    const mid = Math.floor((low + high) / 2);
    if (starts[mid] <= position) low = mid + 1;
    else high = mid;
  }
  return Math.max(0, low - 1);
}

function boundedBeatRange(from: number, to: number, span: number, maxLines: number) {
  const empty = { first: 0, last: -1, stride: 1, count: 0 };
  const cap = Math.floor(maxLines);
  const first = Math.floor(from);
  const last = Math.ceil(to);
  const total = last - first + 1;
  if (!Number.isSafeInteger(cap) || cap <= 0 || !Number.isSafeInteger(first) ||
      !Number.isSafeInteger(last) || !Number.isSafeInteger(total) || total <= 0) return empty;
  // Align to beat zero so panning does not shift the decimated grid.
  const stride = Math.max(1, Math.ceil((Math.ceil(span) + 2) / cap));
  if (!Number.isSafeInteger(stride)) return empty;
  const aligned = Math.ceil(first / stride) * stride;
  if (!Number.isSafeInteger(aligned) || aligned > last) return empty;
  return { first: aligned, last, stride, count: Math.min(cap, Math.floor((last - aligned) / stride) + 1) };
}

/** Bound the original constant-tempo grid in viewport coordinates. */
export function boundedGridRange(start: number, windowSeconds: number, beat: number, offset: number, maxLines = 2000) {
  if (!Number.isFinite(beat) || beat <= 0 || windowSeconds <= 0) {
    return { first: 0, last: -1, stride: 1, count: 0 };
  }
  return boundedBeatRange((start - offset) / beat, (start + windowSeconds - offset) / beat, windowSeconds / beat, maxLines);
}

const bpmText = (bpm: number) => String(Number(bpm.toFixed(3)));

/** Text for each tempo change: the first row's BPM, then "old → new BPM". */
export function tempoChangeLabels(segments: readonly TempoSegment[]): { time: number; text: string }[] {
  return segments.map(({ time, bpm }, i) => {
    const next = bpmText(bpm);
    const previous = i > 0 ? bpmText(segments[i - 1].bpm) : next;
    return { time, text: previous === next ? `${next} BPM` : `${previous} → ${next} BPM` };
  });
}

export class TempoMap {
  readonly times: readonly number[];
  private readonly beats: number[];
  private readonly periods: number[];

  constructor(segments: readonly TempoSegment[] | undefined, bpm: number, offsetMs: number) {
    const rows = segments?.length ? segments : [{ time: offsetMs / 1000, bpm }];
    this.times = rows.map((row) => row.time);
    this.periods = rows.map((row) => 60 / row.bpm);
    this.beats = [0];
    for (let i = 1; i < rows.length; i += 1) {
      this.beats.push(this.beats[i - 1] + (this.times[i] - this.times[i - 1]) / this.periods[i - 1]);
    }
  }

  beatAt(time: number): number {
    const i = segmentIndex(this.times, time);
    return this.beats[i] + (time - this.times[i]) / this.periods[i];
  }

  timeAt(beat: number): number {
    const i = segmentIndex(this.beats, beat);
    return this.times[i] + (beat - this.beats[i]) * this.periods[i];
  }

  snap(time: number, div: number): number {
    if (this.times.length === 1) {
      const step = this.periods[0] / div;
      const index = Math.round((time - this.times[0]) / step);
      return Number.isSafeInteger(index) ? this.times[0] + index * step : time;
    }
    const index = Math.round(this.beatAt(time) * div);
    return Number.isSafeInteger(index) ? this.timeAt(index / div) : time;
  }

  gridLines(start: number, end: number, div = 1, maxLines = 2000): { index: number; time: number }[] {
    const low = this.beatAt(start) * div;
    const high = this.beatAt(end) * div;
    if (end < start || div <= 0) return [];
    const span = this.times.length === 1 ? (end - start) / this.periods[0] * div : high - low;
    const { first, stride, count } = boundedBeatRange(low, high, span, maxLines);
    return Array.from({ length: count }, (_, i) => {
      const index = first + i * stride;
      return { index, time: this.timeAt(index / div) };
    });
  }
}
