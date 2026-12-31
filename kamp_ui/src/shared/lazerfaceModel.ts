// KAMP-867: the pure model behind "Lazerface", a Now Playing background in the
// style of a laser-portrait photo backdrop: two fans of crisp beams from the
// bottom corners over a slowly turning grid, on a dark field. Framework-free so `node --test` covers it; the shader in
// components/nowplaying/lazerface/lazerfaceSpec.ts only reads what this returns.
//
// Rules carried over from the other shader backgrounds (KAMP-774/765/781):
//   * every motion is a bounded sinusoid computed here in float64, so the shader
//     never sees a large clock and nothing drifts off the pane;
//   * nothing pops: a track change re-seeds the layout through an eased morph
//     whose rate has a known bound, and a retarget while stopped lands directly;
//   * colours cycle through the palette at a constant, slow rate.
// Node's strip-only TS mode: no parameter properties or enums in this file.

import { lerp, seededRng } from './particleUtil.ts'
import { PALETTE_SLOTS, packPalette } from './paletteUniforms.ts'
import type { Rgb } from './paletteUniforms.ts'
import { clampDt, smoothstep } from './rareSchedule.ts'

const TAU = Math.PI * 2

// --- tunables (see TUNING.md) ----------------------------------------------------
export const FANS = 2
export const BEAMS_PER_FAN = 7
export const BEAMS = FANS * BEAMS_PER_FAN
/**
 * Every sweep and drift period is drawn from this range: slow, and never in step.
 * Doubled from the first build's 60-150 s after review asked for slower motion.
 */
export const PERIOD_RANGE_S: [number, number] = [120, 300]
/** Seconds for one element to cycle through all five palette slots. */
export const COLOUR_CYCLE_S = 40
/** Seconds a re-seed takes to ease from the old layout to the new one. */
export const MORPH_S = 3

// Bounds the tests hold the motion to (rad/s, uv units/s, pane heights/s).
/** Natural motion, outside a morph: beams sweep, they don't swing. */
export const CALM_ANGLE_RATE = 0.025
export const CALM_POS_RATE = 0.01
/** Including a morph. smoothstep peaks at 1.5x the mean rate over MORPH_S. */
export const MAX_ANGLE_RATE = 1.2
export const MAX_POS_RATE = 0.6
export const MAX_SIZE_RATE = 0.05

/**
 * Where each element starts in the colour cycle: fan 0, fan 1, grid. Fixed, not seeded, so a re-seed moves the layout but never
 * makes a colour jump; a new album's colours arrive through the base's crossfade.
 */
export const COLOUR_PHASES: readonly number[] = [0, 0.5, 0.25]

/**
 * How far below the pane (uv, pane heights) every fan origin sits. Off the pane
 * by construction, so a fan's convergence point is never seen: beams enter from
 * the bottom edge as wide beams.
 */
export const ORIGIN_MARGIN = 0.15

// The left fan's origin (the right fan mirrors it): below the pane, near the
// corner. Origins don't move, and a morph blends two points in this box, which
// stays in it.
const ORIGIN_X: [number, number] = [0.04, 0.15]
const ORIGIN_Y: [number, number] = [-0.3, -ORIGIN_MARGIN]
// The left fan's beam angles (rad, CCW from +x). Each beam lies within
// centre +- (spread / 2 + 0.02 jitter + 0.16 sweep), here 0.39..1.69 rad. From
// any origin in the box above that still enters the pane through its bottom edge
// at every aspect >= 1: a beam reaches y = 0 at x = X + |Y| cot(angle), which is
// >= 0 while angle <= pi/2 + atan(0.04 / 0.3) = 1.70, and <= the width while
// angle >= atan(0.3 / 0.85) = 0.34. A test sweeps seeds, times and aspects.
const FAN_CENTRE: [number, number] = [0.3 * Math.PI, 0.36 * Math.PI]
const FAN_SPREAD: [number, number] = [0.18 * Math.PI, 0.24 * Math.PI]

// The rest frame's layout, used for reduced motion.
const STILL_SEED = 867
const STILL_T = 37

// --- layout --------------------------------------------------------------------------

interface Wave {
  amp: number
  period: number
  phase: number
}

interface Fan {
  x: number
  y: number
  centre: number
  /** Per beam: the offset from the fan's centre, then its own sweep. */
  beams: { offset: number; sweep: Wave }[]
}

export interface Layout {
  fans: Fan[]
  grid: { angle: number; turn: Wave; cell: number; slideX: Wave; slideY: Wave }
}

/** A seeded layout: the same seed always gives the same layout. */
export function makeLayout(seed: number): Layout {
  const rng = seededRng(seed)
  const range = (lo: number, hi: number): number => lerp(lo, hi, rng())
  const wave = (lo: number, hi: number): Wave => ({
    amp: range(lo, hi),
    period: range(PERIOD_RANGE_S[0], PERIOD_RANGE_S[1]),
    phase: TAU * rng()
  })

  // Angles are drawn for the left fan (up and to the right); the right fan is its
  // mirror, applied in elementState. See FAN_CENTRE for why every beam crosses
  // the pane from an origin below it.
  const fans: Fan[] = []
  for (let f = 0; f < FANS; f++) {
    const spread = range(FAN_SPREAD[0], FAN_SPREAD[1])
    const beams: Fan['beams'] = []
    for (let j = 0; j < BEAMS_PER_FAN; j++) {
      beams.push({
        offset: spread * (j / (BEAMS_PER_FAN - 1) - 0.5) + range(-0.02, 0.02),
        sweep: wave(0.08, 0.16)
      })
    }
    fans.push({
      x: range(ORIGIN_X[0], ORIGIN_X[1]),
      y: range(ORIGIN_Y[0], ORIGIN_Y[1]),
      centre: range(FAN_CENTRE[0], FAN_CENTRE[1]),
      beams
    })
  }

  const grid = {
    angle: range(-0.3, 0.3),
    turn: wave(0.05, 0.12),
    cell: range(0.07, 0.12),
    slideX: wave(0.01, 0.04),
    slideY: wave(0.01, 0.04)
  }

  return { fans, grid }
}

/** Seed for a mount (`salt`) and its count of track changes. */
export function layoutSeed(salt: number, trackChanges: number): number {
  return (Math.imul(trackChanges + 1, 0x9e3779b1) ^ Math.imul(salt | 0, 0x85ebca6b)) >>> 0
}

// --- element state ---------------------------------------------------------------------

/**
 * Offsets into the flat state vector. Flat so the morph can blend it elementwise
 * and the tests can bound each kind of value:
 *   BEAMS   angle per beam (rad, uv-aspect space, CCW from +x), fan 0 then fan 1
 *   ORIGINS x, y per fan (uv, y up)
 *   GRID    angle (rad), cell (pane heights), slide x, slide y (pane heights)
 */
export const STATE = {
  BEAMS: 0,
  ORIGINS: BEAMS,
  GRID: BEAMS + FANS * 2,
  LEN: BEAMS + FANS * 2 + 4
} as const

export const ANGLE_INDICES: readonly number[] = [
  ...Array.from({ length: BEAMS }, (_, j) => STATE.BEAMS + j),
  STATE.GRID
]
export const POSITION_INDICES: readonly number[] = [
  ...Array.from({ length: FANS * 2 }, (_, i) => STATE.ORIGINS + i),
  STATE.GRID + 2,
  STATE.GRID + 3
]
export const SIZE_INDICES: readonly number[] = [STATE.GRID + 1]

function at(w: Wave, t: number): number {
  // float64 modulo first, so the angle stays exact after hours.
  const r = ((t % w.period) + w.period) % w.period
  return w.amp * Math.sin((TAU * r) / w.period + w.phase)
}

/** Every element's position and angle at time t (seconds). */
export function elementState(layout: Layout, t: number): Float64Array {
  const s = new Float64Array(STATE.LEN)
  layout.fans.forEach((fan, f) => {
    // Each beam sweeps on its own wave. No fan-wide sway: two sinusoids of similar
    // period and opposite phase cancel, and the beam would barely move.
    fan.beams.forEach((b, j) => {
      const left = fan.centre + b.offset + at(b.sweep, t)
      // The right fan mirrors the left one about the vertical.
      s[STATE.BEAMS + f * BEAMS_PER_FAN + j] = f === 0 ? left : Math.PI - left
    })
    s[STATE.ORIGINS + f * 2] = f === 0 ? fan.x : 1 - fan.x
    s[STATE.ORIGINS + f * 2 + 1] = fan.y
  })

  const g = layout.grid
  s[STATE.GRID] = g.angle + at(g.turn, t)
  s[STATE.GRID + 1] = g.cell
  s[STATE.GRID + 2] = at(g.slideX, t)
  s[STATE.GRID + 3] = at(g.slideY, t)

  return s
}

/** The designed rest frame for reduced motion: a fixed layout at a fixed time. */
export function stillFrame(): Float64Array {
  return elementState(makeLayout(STILL_SEED), STILL_T)
}

// --- re-seed morph -----------------------------------------------------------------------

/**
 * Eases the layout from one seed to the next. A retarget snapshots what is on
 * screen now and blends from that, so a skip mid-morph starts from the current
 * blend and never jumps. The snapshot holds still during the morph; the motion it
 * misses is at most CALM_* x MORPH_S, which nobody can see. While stopped
 * (`animate` false) a retarget lands directly, so a change made while the pane was
 * hidden is already in place when it returns (KAMP-779).
 */
export class LayoutMorph {
  static readonly MAX_DT = 0.1

  private to: Layout
  private from: Float64Array | null = null
  private age = 0

  constructor(seed: number) {
    this.to = makeLayout(seed)
  }

  get settled(): boolean {
    return this.from === null
  }

  retarget(seed: number, t: number, animate: boolean): void {
    this.from = animate ? this.state(t) : null
    this.to = makeLayout(seed)
    this.age = 0
  }

  tick(dt: number): void {
    if (!this.from) return
    this.age += clampDt(dt, LayoutMorph.MAX_DT)
    if (this.age >= MORPH_S) this.from = null
  }

  state(t: number): Float64Array {
    const target = elementState(this.to, t)
    const from = this.from
    if (!from) return target
    const k = smoothstep(this.age / MORPH_S)
    for (let i = 0; i < target.length; i++) target[i] = from[i] + (target[i] - from[i]) * k
    return target
  }
}

// --- palette cycling ------------------------------------------------------------------------

/**
 * Where an element is in its colour cycle at time t: 0..PALETTE_SLOTS, moving at
 * a constant PALETTE_SLOTS / COLOUR_CYCLE_S slots per second. The wrap from 5 to 0
 * is seamless because the cycle is.
 */
export function colourPos(t: number, phase: number): number {
  const c = t / COLOUR_CYCLE_S + phase
  return (((c % 1) + 1) % 1) * PALETTE_SLOTS
}

/**
 * The colour at a cycle position, 0..1 channels: the slot colour at whole
 * positions, a smoothstep blend between neighbours in between, wrapping from the
 * last slot to the first. The reference for the shader's cyclePalette(), which
 * reads the same packed slots (an empty palette is neutral grey, a short one
 * repeats), so it can never return NaN.
 */
export function cycleSample(palette: readonly Rgb[], pos: number): Rgb {
  const slots = packPalette([...palette], [])
  const n = PALETTE_SLOTS
  const p0 = Number.isFinite(pos) ? pos : 0
  const p = ((p0 % n) + n) % n
  const i = Math.min(n - 1, Math.floor(p))
  const j = (i + 1) % n
  const f = smoothstep(p - i)
  return {
    r: lerp(slots[i * 3], slots[j * 3], f),
    g: lerp(slots[i * 3 + 1], slots[j * 3 + 1], f),
    b: lerp(slots[i * 3 + 2], slots[j * 3 + 2], f)
  }
}

// --- per-frame uniforms -------------------------------------------------------------------------

/** The slice of the base's FrameInfo the model reads. */
export interface LazerfaceFrame {
  atRest: boolean
  still: boolean
  dt: number
  elapsed: number
  trackChanges: number
}

export interface LazerfaceState {
  morph: LayoutMorph
  lastChanges: number
  salt: number
}

export interface LazerfaceUniforms {
  /** cos, sin per beam. */
  beamDirs: Float32Array
  /** x, y per fan origin (uv). */
  origins: Float32Array
  /** angle, cell, slide x, slide y. */
  grid: Float32Array
  /** Cycle positions: fan 0, fan 1, grid. */
  colours: Float32Array
}

/** Per-mount state. `salt` varies the opening layout between mounts. */
export function createLazerfaceState(salt: number): LazerfaceState {
  return { morph: new LayoutMorph(layoutSeed(salt, 0)), lastChanges: 0, salt }
}

/**
 * Everything the shader needs for one frame. A rest frame ignores the clock, the
 * seed and the track, so reduced motion paints one designed still. Otherwise a new
 * track-change count re-seeds the layout (eased while running, landing directly on
 * a still frame) and the morph advances only on loop frames.
 */
export function lazerfaceUniforms(state: LazerfaceState, frame: LazerfaceFrame): LazerfaceUniforms {
  let s: Float64Array
  let t: number
  if (frame.atRest) {
    s = stillFrame()
    t = STILL_T
  } else {
    if (frame.trackChanges !== state.lastChanges) {
      state.lastChanges = frame.trackChanges
      const seed = layoutSeed(state.salt, frame.trackChanges)
      state.morph.retarget(seed, frame.elapsed, !frame.still)
    }
    if (!frame.still) state.morph.tick(frame.dt)
    s = state.morph.state(frame.elapsed)
    t = frame.elapsed
  }

  const beamDirs = new Float32Array(BEAMS * 2)
  for (let j = 0; j < BEAMS; j++) {
    beamDirs[j * 2] = Math.cos(s[STATE.BEAMS + j])
    beamDirs[j * 2 + 1] = Math.sin(s[STATE.BEAMS + j])
  }
  const colours = new Float32Array(COLOUR_PHASES.length)
  COLOUR_PHASES.forEach((phase, k) => (colours[k] = colourPos(t, phase)))

  return {
    beamDirs,
    origins: Float32Array.from(s.subarray(STATE.ORIGINS, STATE.ORIGINS + FANS * 2)),
    grid: Float32Array.from(s.subarray(STATE.GRID, STATE.GRID + 4)),
    colours
  }
}
