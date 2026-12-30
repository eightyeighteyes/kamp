// KAMP-867: the pure model behind "Lazerface", a Now Playing background in the
// style of a laser-portrait photo backdrop: two fans of crisp beams from the
// bottom corners, a slowly turning grid, a starburst and a few geometric shards on
// a dark field. Framework-free so `node --test` covers it; the shader in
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
import { stripX } from './sideStrips.ts'

const TAU = Math.PI * 2

// --- tunables (see TUNING.md) ----------------------------------------------------
export const FANS = 2
export const BEAMS_PER_FAN = 7
export const BEAMS = FANS * BEAMS_PER_FAN
export const SHARDS = 5
/** Rays in the starburst. An integer, so the shader's angular repeat has no seam. */
export const BURST_RAYS = 18
/** Every sweep and drift period is drawn from this range: slow, and never in step. */
export const PERIOD_RANGE_S: [number, number] = [60, 150]
/** Seconds for one element to cycle through all five palette slots. */
export const COLOUR_CYCLE_S = 40
/** Seconds a re-seed takes to ease from the old layout to the new one. */
export const MORPH_S = 3

// Bounds the tests hold the motion to (rad/s, uv units/s, pane heights/s).
/** Natural motion, outside a morph: beams sweep, they don't swing. */
export const CALM_ANGLE_RATE = 0.05
export const CALM_POS_RATE = 0.02
/** Including a morph. smoothstep peaks at 1.5x the mean rate over MORPH_S. */
export const MAX_ANGLE_RATE = 1.2
export const MAX_POS_RATE = 0.6
export const MAX_SIZE_RATE = 0.05

/**
 * Polygon sides per shard slot: 3, 4, 5, 3, 4. Fixed per slot, not seeded, because
 * a side count can't be eased. The shader derives the same values as
 * 3 + mod(i, 3), so keep the two in step.
 */
export const SHARD_SIDES: readonly number[] = Array.from({ length: SHARDS }, (_, i) => 3 + (i % 3))

/**
 * Where each element starts in the colour cycle: fan 0, fan 1, grid, starburst,
 * then the shards. Fixed, not seeded, so a re-seed moves the layout but never
 * makes a colour jump; a new album's colours arrive through the base's crossfade.
 */
export const COLOUR_PHASES: readonly number[] = [0, 0.5, 0.25, 0.75, 0.1, 0.3, 0.55, 0.7, 0.9]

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

interface Shard {
  sideU: number
  u: number
  y: number
  size: number
  rot: number
  driftX: Wave
  driftY: Wave
  spin: Wave
}

export interface Layout {
  fans: Fan[]
  grid: { angle: number; turn: Wave; cell: number; slideX: Wave; slideY: Wave }
  burst: { sideU: number; u: number; y: number; rot: number; turn: Wave; drift: Wave }
  shards: Shard[]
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
  // mirror, applied in elementState. The ranges keep every beam pointing up into
  // the pane: the lowest is about 0.11 rad above the horizon.
  const fans: Fan[] = []
  for (let f = 0; f < FANS; f++) {
    const spread = range(0.2 * Math.PI, 0.34 * Math.PI)
    const beams: Fan['beams'] = []
    for (let j = 0; j < BEAMS_PER_FAN; j++) {
      beams.push({
        offset: spread * (j / (BEAMS_PER_FAN - 1) - 0.5) + range(-0.02, 0.02),
        sweep: wave(0.08, 0.16)
      })
    }
    fans.push({
      x: range(-0.02, 0.16),
      y: range(-0.04, 0.12),
      centre: range(0.28 * Math.PI, 0.42 * Math.PI),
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

  const burst = {
    sideU: rng(),
    u: rng(),
    y: range(0.55, 0.85),
    // Rays repeat every TAU / BURST_RAYS, so a larger base angle would only ease further.
    rot: range(0, TAU / BURST_RAYS),
    turn: wave(0.05, 0.15),
    drift: wave(0.005, 0.02)
  }

  const shards: Shard[] = []
  for (let i = 0; i < SHARDS; i++) {
    shards.push({
      sideU: rng(),
      u: rng(),
      y: range(0.12, 0.88),
      size: range(0.035, 0.075),
      // A polygon repeats every TAU / sides; half of that is enough variety.
      rot: range(0, Math.PI / SHARD_SIDES[i]),
      driftX: wave(0.008, 0.02),
      driftY: wave(0.012, 0.03),
      spin: wave(0.15, 0.4)
    })
  }

  return { fans, grid, burst, shards }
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
 *   BURST   x, y (uv), rotation (rad)
 *   SHARDS  x, y (uv), size (pane heights), rotation (rad), per shard
 */
export const STATE = {
  BEAMS: 0,
  ORIGINS: BEAMS,
  GRID: BEAMS + FANS * 2,
  BURST: BEAMS + FANS * 2 + 4,
  SHARDS: BEAMS + FANS * 2 + 4 + 3,
  LEN: BEAMS + FANS * 2 + 4 + 3 + SHARDS * 4
} as const

const shardIdx = (k: number): number[] =>
  Array.from({ length: SHARDS }, (_, i) => STATE.SHARDS + i * 4 + k)

export const ANGLE_INDICES: readonly number[] = [
  ...Array.from({ length: BEAMS }, (_, j) => STATE.BEAMS + j),
  STATE.GRID,
  STATE.BURST + 2,
  ...shardIdx(3)
]
export const POSITION_INDICES: readonly number[] = [
  ...Array.from({ length: FANS * 2 }, (_, i) => STATE.ORIGINS + i),
  STATE.GRID + 2,
  STATE.GRID + 3,
  STATE.BURST,
  STATE.BURST + 1,
  ...shardIdx(0),
  ...shardIdx(1)
]
export const SIZE_INDICES: readonly number[] = [STATE.GRID + 1, ...shardIdx(2)]

function at(w: Wave, t: number): number {
  // float64 modulo first, so the angle stays exact after hours.
  const r = ((t % w.period) + w.period) % w.period
  return w.amp * Math.sin((TAU * r) / w.period + w.phase)
}

/**
 * Where the art leaves room: the side strips while it is shown, the whole pane
 * when it is hidden, eased by artShown (0..1) so a toggle glides.
 */
function placeX(sideU: number, u: number, artShown: number): number {
  return lerp(lerp(0.1, 0.9, u), stripX(sideU, u), artShown)
}

/** Every element's position and angle at time t (seconds). */
export function elementState(layout: Layout, t: number, artShown: number): Float64Array {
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

  const b = layout.burst
  s[STATE.BURST] = placeX(b.sideU, b.u, artShown) + at(b.drift, t)
  s[STATE.BURST + 1] = b.y + at(b.drift, t + b.drift.period / 4)
  s[STATE.BURST + 2] = b.rot + at(b.turn, t)

  layout.shards.forEach((sh, i) => {
    const o = STATE.SHARDS + i * 4
    s[o] = placeX(sh.sideU, sh.u, artShown) + at(sh.driftX, t)
    s[o + 1] = sh.y + at(sh.driftY, t)
    s[o + 2] = sh.size
    s[o + 3] = sh.rot + at(sh.spin, t)
  })
  return s
}

/** The designed rest frame for reduced motion: a fixed layout at a fixed time. */
export function stillFrame(artShown: number): Float64Array {
  return elementState(makeLayout(STILL_SEED), STILL_T, artShown)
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

  retarget(seed: number, t: number, artShown: number, animate: boolean): void {
    this.from = animate ? this.state(t, artShown) : null
    this.to = makeLayout(seed)
    this.age = 0
  }

  tick(dt: number): void {
    if (!this.from) return
    this.age += clampDt(dt, LayoutMorph.MAX_DT)
    if (this.age >= MORPH_S) this.from = null
  }

  state(t: number, artShown: number): Float64Array {
    const target = elementState(this.to, t, artShown)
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
  artShown: number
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
  /** x, y, rotation. */
  burst: Float32Array
  /** x, y, size, rotation per shard. */
  shards: Float32Array
  /** Cycle positions: fan 0, fan 1, grid, starburst. */
  colours: Float32Array
  /** Cycle position per shard. */
  shardColours: Float32Array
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
    s = stillFrame(frame.artShown)
    t = STILL_T
  } else {
    if (frame.trackChanges !== state.lastChanges) {
      state.lastChanges = frame.trackChanges
      const seed = layoutSeed(state.salt, frame.trackChanges)
      state.morph.retarget(seed, frame.elapsed, frame.artShown, !frame.still)
    }
    if (!frame.still) state.morph.tick(frame.dt)
    s = state.morph.state(frame.elapsed, frame.artShown)
    t = frame.elapsed
  }

  const beamDirs = new Float32Array(BEAMS * 2)
  for (let j = 0; j < BEAMS; j++) {
    beamDirs[j * 2] = Math.cos(s[STATE.BEAMS + j])
    beamDirs[j * 2 + 1] = Math.sin(s[STATE.BEAMS + j])
  }
  const colours = new Float32Array(4)
  for (let k = 0; k < 4; k++) colours[k] = colourPos(t, COLOUR_PHASES[k])
  const shardColours = new Float32Array(SHARDS)
  for (let i = 0; i < SHARDS; i++) shardColours[i] = colourPos(t, COLOUR_PHASES[4 + i])

  return {
    beamDirs,
    origins: Float32Array.from(s.subarray(STATE.ORIGINS, STATE.ORIGINS + FANS * 2)),
    grid: Float32Array.from(s.subarray(STATE.GRID, STATE.GRID + 4)),
    burst: Float32Array.from(s.subarray(STATE.BURST, STATE.BURST + 3)),
    shards: Float32Array.from(s.subarray(STATE.SHARDS, STATE.SHARDS + SHARDS * 4)),
    colours,
    shardColours
  }
}
