// Run with `npm test` (node --test; Node >= 23.6 strips TypeScript natively).
import { test } from 'node:test'
import assert from 'node:assert/strict'
import {
  ANGLE_INDICES,
  BEAMS,
  BEAMS_PER_FAN,
  CALM_ANGLE_RATE,
  CALM_POS_RATE,
  COLOUR_CYCLE_S,
  COLOUR_PHASES,
  LayoutMorph,
  MAX_ANGLE_RATE,
  MAX_POS_RATE,
  MAX_SIZE_RATE,
  MORPH_S,
  ORIGIN_ARC_HALF,
  ORIGIN_MARGIN,
  PERIOD_RANGE_S,
  POSITION_INDICES,
  PULSE_FRONT,
  PULSE_HIT,
  PULSE_LIFE_S,
  PULSE_REARM_S,
  PULSE_RISE_S,
  PULSE_SPEED,
  PULSE_TAIL,
  PulseTracker,
  SIZE_INDICES,
  STATE,
  beamAngles,
  colourPos,
  createLazerfaceState,
  crossingAlong,
  cycleSample,
  elementState,
  layoutSeed,
  lazerfaceUniforms,
  makeLayout,
  originPane,
  pulseIntensity,
  stillFrame
} from './lazerfaceModel.ts'
import type { LazerfaceFrame, PulsePointer, Vec2 } from './lazerfaceModel.ts'
import { PALETTE_SLOTS } from './paletteUniforms.ts'

const DT = 1 / 30

function maxDiff(a: Float64Array, b: Float64Array, idx: readonly number[]): number {
  let m = 0
  for (const i of idx) m = Math.max(m, Math.abs(a[i] - b[i]))
  return m
}

function allIndices(): number[] {
  return Array.from({ length: STATE.LEN }, (_, i) => i)
}

// --- layout ------------------------------------------------------------------------

test('the same seed always gives the same layout', () => {
  assert.deepEqual(makeLayout(1234), makeLayout(1234))
  const a = elementState(makeLayout(99), 17.5)
  const b = elementState(makeLayout(99), 17.5)
  assert.deepEqual(a, b)
})

test('different seeds give different layouts', () => {
  const a = elementState(makeLayout(1), 10)
  const b = elementState(makeLayout(2), 10)
  assert.ok(maxDiff(a, b, allIndices()) > 0.05)
})

test('the state vector covers every element exactly once', () => {
  const kinds = [...ANGLE_INDICES, ...POSITION_INDICES, ...SIZE_INDICES].sort((x, y) => x - y)
  assert.deepEqual(kinds, allIndices())
  // Beams, origins and the grid only: no shards, no starburst.
  assert.equal(STATE.LEN, STATE.GRID + 4)
  assert.equal(STATE.ORIGINS, BEAMS)
  assert.equal(COLOUR_PHASES.length, 3)
})

test('a new track change value gives a new layout; the same value the same one', () => {
  assert.equal(layoutSeed(7, 3), layoutSeed(7, 3))
  assert.notEqual(layoutSeed(7, 3), layoutSeed(7, 4))
  assert.notEqual(layoutSeed(7, 3), layoutSeed(8, 3))
})

/** Aspects the origin and crossing tests sweep: tall-ish through ultrawide. */
const ASPECTS = [0.75, 1, 16 / 9, 2, 2.5, 3.5]

/** Distance (pane heights) from a point to the pane [0, aspect] x [0, 1]; 0 if inside. */
function distToPane(p: Vec2, aspect: number): number {
  return Math.hypot(Math.max(0, -p.x, p.x - aspect), Math.max(0, -p.y, p.y - 1))
}

function originsOffscreen(s: Float64Array, aspect: number, label: string): void {
  for (let f = 0; f < 2; f++) {
    const p = originPane(s, f, aspect)
    assert.ok(
      distToPane(p, aspect) >= ORIGIN_MARGIN - 1e-12,
      `${label} aspect ${aspect} fan ${f} origin (${p.x}, ${p.y})`
    )
  }
}

test('fan origins are always off the pane, by at least ORIGIN_MARGIN, at every aspect', () => {
  assert.ok(ORIGIN_MARGIN >= 0.1, 'far enough that the convergence point is never seen')
  for (let seed = 0; seed < 300; seed++) {
    const layout = makeLayout(seed)
    for (let i = 0; i < 60; i++) {
      const s = elementState(layout, i * 37.1)
      for (const aspect of ASPECTS) originsOffscreen(s, aspect, `seed ${seed}`)
    }
  }
  for (const aspect of ASPECTS) originsOffscreen(stillFrame(), aspect, 'still frame')
})

test('fan origins stay off the pane through a re-seed morph', () => {
  for (let seed = 0; seed < 100; seed++) {
    const m = new LayoutMorph(seed)
    let t = 10 + seed
    m.retarget(seed + 5000, t, true)
    for (let i = 0; i < Math.ceil(MORPH_S / DT) + 2; i++) {
      m.tick(DT)
      t += DT
      for (const aspect of [1, 16 / 9, 3.5]) {
        originsOffscreen(m.state(t), aspect, `seed ${seed} morph frame ${i}`)
      }
    }
  }
})

/** An origin's angle about the pane centre, measured from its side's outward direction (up +). */
function arcAngle(p: Vec2, aspect: number, f: number): number {
  const dx = p.x - aspect / 2
  return Math.atan2(p.y - 0.5, f === 0 ? -dx : dx)
}

test('each fan sits on its own side, within the 120 degree arc, at all times', () => {
  assert.ok(Math.abs(ORIGIN_ARC_HALF - Math.PI / 3) < 1e-12, 'the arc is 120 degrees')
  for (let seed = 0; seed < 300; seed++) {
    const layout = makeLayout(seed)
    for (let i = 0; i < 60; i++) {
      const s = elementState(layout, i * 53.3)
      for (const aspect of [0.75, 16 / 9, 3.5]) {
        for (let f = 0; f < 2; f++) {
          const p = originPane(s, f, aspect)
          // Left fan on the left, right fan on the right: on its own half of the pane
          // (at 60 degrees on a wide pane it is above the pane's side, not beyond it).
          assert.ok(f === 0 ? p.x < aspect / 2 : p.x > aspect / 2, `seed ${seed} fan ${f} x ${p.x}`)
          const a = arcAngle(p, aspect, f)
          assert.ok(Math.abs(a) <= ORIGIN_ARC_HALF + 1e-9, `seed ${seed} fan ${f} angle ${a}`)
        }
      }
    }
  }
})

test('the right fan mirrors the left: same arc angle, mirrored about the pane centre line', () => {
  const s = new Float64Array(STATE.LEN)
  s.set([0.5, 0.2, 0.5, 0.2], STATE.ORIGINS)
  for (const aspect of [1, 2.5]) {
    const l = originPane(s, 0, aspect)
    const r = originPane(s, 1, aspect)
    assert.ok(Math.abs(l.x + r.x - aspect) < 1e-12 && Math.abs(l.y - r.y) < 1e-12)
    assert.ok(l.x < 0 && r.x > aspect && l.y > 0.5, 'up-left and up-right for a positive angle')
  }
  s.set([-0.5, 0.2, -0.5, 0.2], STATE.ORIGINS)
  assert.ok(
    originPane(s, 0, 1).y < 0.5 && originPane(s, 1, 1).y < 0.5,
    'negative is the lower half'
  )
})

test('origins are spread along the arc, not clustered at the lower corners', () => {
  const seeds = 500
  const angles: number[][] = [[], []]
  for (let seed = 0; seed < seeds; seed++) {
    const s = elementState(makeLayout(seed), 0)
    for (let f = 0; f < 2; f++) angles[f].push(s[STATE.ORIGINS + f * 2])
  }
  for (const list of angles) {
    assert.ok(Math.min(...list) < -0.85 * ORIGIN_ARC_HALF, `lowest ${Math.min(...list)}`)
    assert.ok(Math.max(...list) > 0.85 * ORIGIN_ARC_HALF, `highest ${Math.max(...list)}`)
    // Away from the lowest sixth of the arc, i.e. not in the corner.
    const awayFromCorner = list.filter((a) => a > -ORIGIN_ARC_HALF + ORIGIN_ARC_HALF / 3)
    assert.ok(awayFromCorner.length / seeds > 0.7, `away from the corner: ${awayFromCorner.length}`)
    const upper = list.filter((a) => a > 0).length / seeds
    assert.ok(upper > 0.35 && upper < 0.65, `share in the upper half: ${upper}`)
    // Every sixth of the arc is used.
    for (let k = 0; k < 6; k++) {
      const lo = -ORIGIN_ARC_HALF + (k * ORIGIN_ARC_HALF) / 3
      const n = list.filter((a) => a >= lo && a < lo + ORIGIN_ARC_HALF / 3).length
      assert.ok(n > seeds / 20, `sixth ${k} holds only ${n}`)
    }
  }
})

test('the two fans of a layout are drawn independently', () => {
  let same = 0
  for (let seed = 0; seed < 200; seed++) {
    const s = elementState(makeLayout(seed), 0)
    if (Math.abs(s[STATE.ORIGINS] - s[STATE.ORIGINS + 2]) < 0.05) same++
  }
  assert.ok(same < 40, `${same} of 200 layouts have both fans at the same arc angle`)
})

test('the origin drifts slowly along the arc, and still moves', () => {
  const layout = makeLayout(11)
  const a = elementState(layout, 0)
  let most = 0
  for (let t = 0; t <= 300; t++) {
    most = Math.max(most, Math.abs(elementState(layout, t)[STATE.ORIGINS] - a[STATE.ORIGINS]))
  }
  assert.ok(most > 0.03, `the origin drifted only ${most} rad in five minutes`)
})

/** Does the ray from `o` along `d` (pane-height space) touch the pane [0, aspect] x [0, 1]? */
function rayHitsPane(ox: number, oy: number, dx: number, dy: number, aspect: number): boolean {
  let lo = 0
  let hi = Infinity
  for (const [o, d, max] of [
    [ox, dx, aspect],
    [oy, dy, 1]
  ]) {
    if (Math.abs(d) < 1e-12) {
      if (o < 0 || o > max) return false
      continue
    }
    const a = (0 - o) / d
    const b = (max - o) / d
    lo = Math.max(lo, Math.min(a, b))
    hi = Math.min(hi, Math.max(a, b))
  }
  return lo <= hi
}

test('rayHitsPane: positive and negative controls', () => {
  assert.ok(rayHitsPane(0.5, -0.2, 0, 1, 1), 'straight up through the middle')
  assert.ok(!rayHitsPane(-0.1, -0.2, -0.6, 0.8, 1), 'up and away from the pane')
  assert.ok(!rayHitsPane(0.1, -0.3, 0.995, 0.1, 1), 'too shallow: passes under the far corner')
  assert.ok(rayHitsPane(0.1, -0.3, 0.995, 0.1, 4), 'the same ray reaches a wide pane')
})

test('with the origins on the sides, every beam still crosses the pane, at any aspect', () => {
  for (let seed = 0; seed < 200; seed++) {
    const layout = makeLayout(seed)
    for (let i = 0; i < 40; i++) {
      const s = elementState(layout, i * 15.3)
      for (const aspect of ASPECTS) {
        const angles = beamAngles(s, aspect)
        for (let j = 0; j < BEAMS; j++) {
          const f = j < BEAMS_PER_FAN ? 0 : 1
          const o = originPane(s, f, aspect)
          const a = angles[j]
          assert.ok(
            rayHitsPane(o.x, o.y, Math.cos(a), Math.sin(a), aspect),
            `seed ${seed} t=${i * 15.3} aspect ${aspect} beam ${j} angle ${a}`
          )
        }
      }
    }
  }
})

test('the right fan is the left fan mirrored about the pane centre line', () => {
  const s = new Float64Array(STATE.LEN)
  for (let j = 0; j < BEAMS_PER_FAN; j++) {
    s[STATE.BEAMS + j] = s[STATE.BEAMS + BEAMS_PER_FAN + j] = -0.8 + 0.3 * j
  }
  s.set([0.4, 0.2, 0.4, 0.2], STATE.ORIGINS)
  for (const aspect of [1, 16 / 9, 3.5]) {
    const a = beamAngles(s, aspect)
    for (let j = 0; j < BEAMS_PER_FAN; j++) {
      // Compared as directions: the angles may differ by a whole turn.
      const r = a[BEAMS_PER_FAN + j]
      assert.ok(
        Math.abs(Math.cos(r) + Math.cos(a[j])) < 1e-12 &&
          Math.abs(Math.sin(r) - Math.sin(a[j])) < 1e-12,
        `aspect ${aspect} beam ${j}`
      )
    }
  }
})

test('beams point back across the pane: left fan leans right, right fan leans left', () => {
  for (let seed = 0; seed < 200; seed++) {
    const s = elementState(makeLayout(seed), seed * 13.7)
    for (const aspect of [1, 16 / 9, 3.5]) {
      const angles = beamAngles(s, aspect)
      for (let j = 0; j < BEAMS; j++) {
        const lean = Math.cos(angles[j])
        assert.ok(j < BEAMS_PER_FAN ? lean > 0 : lean < 0, `seed ${seed} beam ${j}`)
      }
    }
  }
})

test('the fans keep real variety: a fan spans a good part of the pane as seen from its origin', () => {
  // Fan width in rad at 16:9, averaged over seeds: not a hair-thin bundle.
  let total = 0
  for (let seed = 0; seed < 100; seed++) {
    const a = Array.from(beamAngles(elementState(makeLayout(seed), 0), 16 / 9)).slice(
      0,
      BEAMS_PER_FAN
    )
    total += Math.max(...a) - Math.min(...a)
  }
  assert.ok(total / 100 > 0.3, `mean fan width ${total / 100} rad`)
})

test('motion is slow: every period is at least two minutes', () => {
  assert.ok(PERIOD_RANGE_S[0] >= 120)
  for (let seed = 0; seed < 200; seed++) {
    const l = makeLayout(seed)
    const periods = [
      ...l.fans.flatMap((fan) => fan.beams.map((b) => b.sweep.period)),
      l.grid.turn.period,
      l.grid.slideX.period,
      l.grid.slideY.period
    ]
    for (const p of periods) assert.ok(p >= 120 && p <= PERIOD_RANGE_S[1], `seed ${seed} ${p}`)
  }
})

test('across many seeds, ten minutes of motion stays under the calm bound', () => {
  assert.ok(CALM_ANGLE_RATE <= 0.025 && CALM_POS_RATE <= 0.01, 'half the first build')
  for (let seed = 0; seed < 200; seed++) {
    const layout = makeLayout(seed)
    let prev = elementState(layout, 0)
    for (let t = 1; t <= 600; t += 1) {
      const s = elementState(layout, t)
      assert.ok(maxDiff(prev, s, ANGLE_INDICES) <= CALM_ANGLE_RATE + 1e-12, `seed ${seed} t=${t}`)
      assert.ok(maxDiff(prev, s, POSITION_INDICES) <= CALM_POS_RATE + 1e-12, `seed ${seed} t=${t}`)
      prev = s
    }
  }
})

test('motion is continuous and calm: no element moves faster than the calm bound', () => {
  for (const seed of [1, 2, 3, 4, 5]) {
    const layout = makeLayout(seed)
    let prev = elementState(layout, 0)
    for (let t = DT; t < 600; t += DT) {
      const s = elementState(layout, t)
      assert.ok(maxDiff(prev, s, ANGLE_INDICES) <= CALM_ANGLE_RATE * DT + 1e-12, `t=${t}`)
      assert.ok(maxDiff(prev, s, POSITION_INDICES) <= CALM_POS_RATE * DT + 1e-12, `t=${t}`)
      prev = s
    }
  }
})

test('beams do sweep: over a few minutes every beam moves visibly', () => {
  const layout = makeLayout(11)
  const a = elementState(layout, 0)
  let moved = Infinity
  for (let j = 0; j < BEAMS; j++) {
    let most = 0
    for (let t = 0; t < 300; t += 1) {
      most = Math.max(most, Math.abs(elementState(layout, t)[STATE.BEAMS + j] - a[STATE.BEAMS + j]))
    }
    moved = Math.min(moved, most)
  }
  // In window fractions (about 0.4 rad at 16:9 for a whole window).
  assert.ok(moved > 0.2, `the stillest beam moved only ${moved} of its window`)
})

test('the motion stays accurate after ten hours (float64 on the CPU)', () => {
  const layout = makeLayout(8)
  const t = 36000
  const a = elementState(layout, t)
  const b = elementState(layout, t + DT)
  assert.ok(maxDiff(a, b, ANGLE_INDICES) <= CALM_ANGLE_RATE * DT + 1e-9)
})

// --- palette cycling ------------------------------------------------------------------

const RED = { r: 255, g: 0, b: 0 }
const GREEN = { r: 0, g: 255, b: 0 }
const BLUE = { r: 0, g: 0, b: 255 }
const WHITE = { r: 255, g: 255, b: 255 }
const BLACK = { r: 0, g: 0, b: 0 }
const FIVE = [RED, GREEN, BLUE, WHITE, BLACK]

function close(
  a: { r: number; g: number; b: number },
  b: { r: number; g: number; b: number }
): boolean {
  return Math.abs(a.r - b.r) < 1e-9 && Math.abs(a.g - b.g) < 1e-9 && Math.abs(a.b - b.b) < 1e-9
}

test('cycleSample returns the slot colour exactly at whole positions', () => {
  FIVE.forEach((c, i) => {
    assert.ok(
      close(cycleSample(FIVE, i), { r: c.r / 255, g: c.g / 255, b: c.b / 255 }),
      `slot ${i}`
    )
  })
})

test('cycleSample blends neighbours in between', () => {
  const mid = cycleSample(FIVE, 0.5)
  assert.ok(Math.abs(mid.r - 0.5) < 1e-9 && Math.abs(mid.g - 0.5) < 1e-9 && mid.b === 0)
})

test('cycleSample eases between slots with smoothstep, as the shader does', () => {
  // A quarter of the way from red to green: smoothstep(0.25) = 0.15625, where a
  // linear blend would give 0.25. The colour lingers near each slot.
  const q = cycleSample(FIVE, 0.25)
  assert.ok(Math.abs(q.g - 0.15625) < 1e-9, `g=${q.g}`)
  assert.ok(Math.abs(q.r - 0.84375) < 1e-9, `r=${q.r}`)
})

test('cycleSample wraps from the last slot back to the first', () => {
  const nearEnd = cycleSample(FIVE, 4.5) // black to red
  assert.ok(Math.abs(nearEnd.r - 0.5) < 1e-9 && nearEnd.g === 0)
  assert.ok(close(cycleSample(FIVE, 5), cycleSample(FIVE, 0)))
  assert.ok(close(cycleSample(FIVE, -1), cycleSample(FIVE, 4)))
})

test('cycleSample is continuous everywhere, the wrap included', () => {
  const step = 0.001
  let prev = cycleSample(FIVE, -0.5)
  for (let p = -0.5 + step; p < 6; p += step) {
    const c = cycleSample(FIVE, p)
    const d = Math.max(Math.abs(c.r - prev.r), Math.abs(c.g - prev.g), Math.abs(c.b - prev.b))
    // smoothstep's steepest slope is 1.5 per slot.
    assert.ok(d <= 1.5 * step + 1e-9, `jump of ${d} at ${p}`)
    prev = c
  }
})

test('cycleSample never returns NaN, whatever the palette', () => {
  for (const pal of [[], [RED], [RED, GREEN, BLUE]]) {
    for (let p = -3; p < 8; p += 0.37) {
      const c = cycleSample(pal, p)
      assert.ok([c.r, c.g, c.b].every(Number.isFinite), `palette of ${pal.length} at ${p}`)
    }
  }
  const c = cycleSample(FIVE, NaN)
  assert.ok([c.r, c.g, c.b].every(Number.isFinite))
})

test('a one-colour palette holds that colour rather than cycling to grey', () => {
  for (let p = 0; p < 5; p += 0.25) assert.ok(close(cycleSample([BLUE], p), { r: 0, g: 0, b: 1 }))
})

test('colour position advances at a constant, slow rate and never steps', () => {
  const rate = PALETTE_SLOTS / COLOUR_CYCLE_S
  assert.ok(rate <= 0.2, `${rate} slots per second is too fast to read as a drift`)
  for (const phase of COLOUR_PHASES) {
    let prev = colourPos(0, phase)
    for (let t = DT; t < 200; t += DT) {
      const p = colourPos(t, phase)
      assert.ok(p >= 0 && p < PALETTE_SLOTS)
      // Distance on the cycle, so the wrap from 5 to 0 counts as a small step.
      const raw = Math.abs(p - prev)
      const d = Math.min(raw, PALETTE_SLOTS - raw)
      assert.ok(Math.abs(d - rate * DT) < 1e-6, `step ${d} at t=${t}`)
      prev = p
    }
  }
})

test('elements start at different points of the cycle', () => {
  const positions = COLOUR_PHASES.map((p) => colourPos(0, p))
  assert.equal(new Set(positions.map((p) => p.toFixed(3))).size, positions.length)
})

// --- re-seed morph -----------------------------------------------------------------------

test('a retarget while running eases to the new layout instead of popping', () => {
  const m = new LayoutMorph(1)
  const t0 = 50
  const before = m.state(t0)
  m.retarget(2, t0, true)
  assert.ok(maxDiff(before, m.state(t0), allIndices()) < 1e-12, 'no jump at the retarget')
  let prev = m.state(t0)
  let t = t0
  for (let i = 0; i < Math.ceil(MORPH_S / DT) + 10; i++) {
    m.tick(DT)
    t += DT
    const s = m.state(t)
    assert.ok(maxDiff(prev, s, ANGLE_INDICES) <= MAX_ANGLE_RATE * DT, `angle step at ${i}`)
    assert.ok(maxDiff(prev, s, POSITION_INDICES) <= MAX_POS_RATE * DT, `position step at ${i}`)
    assert.ok(maxDiff(prev, s, SIZE_INDICES) <= MAX_SIZE_RATE * DT, `size step at ${i}`)
    prev = s
  }
  assert.ok(m.settled)
  assert.ok(maxDiff(m.state(t), elementState(makeLayout(2), t), allIndices()) < 1e-12)
})

test('the morph bound holds across many seeds and frame rates', () => {
  for (let seed = 0; seed < 60; seed++) {
    for (const dt of [1 / 60, 1 / 15, 0.1, 0.5]) {
      const m = new LayoutMorph(seed)
      let t = 10 + seed
      m.retarget(seed + 1000, t, true)
      let prev = m.state(t)
      for (let i = 0; i < 80; i++) {
        m.tick(dt)
        t += dt
        const s = m.state(t)
        // A long frame is clamped, so the eased blend never moves more than MAX_DT allows.
        const step = Math.min(dt, LayoutMorph.MAX_DT)
        const slack = dt - step // natural motion still runs at the real dt
        assert.ok(
          maxDiff(prev, s, ANGLE_INDICES) <= MAX_ANGLE_RATE * step + CALM_ANGLE_RATE * slack + 1e-9
        )
        prev = s
      }
    }
  }
})

test('the morph eases in and out: its first and last frames barely move', () => {
  const t = 20
  const from = elementState(makeLayout(3), t)
  const to = elementState(makeLayout(4), t)
  const span = maxDiff(from, to, ANGLE_INDICES)
  const m = new LayoutMorph(3)
  m.retarget(4, t, true)
  // Hold t still so only the blend moves.
  m.tick(DT)
  const first = maxDiff(from, m.state(t), ANGLE_INDICES)
  assert.ok(first < 0.01 * span, `first frame moved ${first} of ${span}`)
  const m2 = new LayoutMorph(3)
  m2.retarget(4, t, true)
  // Ticks are clamped to MAX_DT, so walk there a frame at a time.
  for (let i = 0; i < Math.round(MORPH_S / DT) - 1; i++) m2.tick(DT)
  assert.ok(!m2.settled, 'still on the last frame of the morph')
  const last = maxDiff(to, m2.state(t), ANGLE_INDICES)
  assert.ok(last < 0.01 * span, `last frame left ${last} of ${span}`)
})

test('a skip mid-morph starts from the current blend, with no jump', () => {
  const m = new LayoutMorph(1)
  let t = 30
  m.retarget(2, t, true)
  for (let i = 0; i < Math.round(MORPH_S / 2 / DT); i++) {
    m.tick(DT)
    t += DT
  }
  const mid = m.state(t)
  // Halfway: visibly neither the old nor the new layout.
  assert.ok(maxDiff(mid, elementState(makeLayout(2), t), allIndices()) > 0.01)
  m.retarget(3, t, true)
  assert.ok(maxDiff(mid, m.state(t), allIndices()) < 1e-12, 'no jump at the skip')
  let prev = m.state(t)
  for (let i = 0; i < Math.ceil(MORPH_S / DT) + 5; i++) {
    m.tick(DT)
    t += DT
    const s = m.state(t)
    assert.ok(maxDiff(prev, s, ANGLE_INDICES) <= MAX_ANGLE_RATE * DT)
    prev = s
  }
  assert.ok(maxDiff(m.state(t), elementState(makeLayout(3), t), allIndices()) < 1e-12)
})

test('a retarget while stopped lands directly (KAMP-779)', () => {
  const m = new LayoutMorph(1)
  m.retarget(2, 40, false)
  assert.ok(m.settled)
  assert.ok(maxDiff(m.state(40), elementState(makeLayout(2), 40), allIndices()) < 1e-12)
})

// --- cursor pulses ------------------------------------------------------------------------

const ASPECT = 16 / 9

/** A pane-height point back to the base's pointer coordinates (-1..1, DOM y-down). */
function toDom(q: Vec2, aspect = ASPECT): Vec2 {
  return { x: (2 * q.x) / aspect - 1, y: 1 - 2 * q.y }
}

/** Beam j's origin and unit direction in pane-height space, as the shader draws it. */
function beam(s: Float64Array, j: number, aspect = ASPECT): { o: Vec2; d: Vec2 } {
  const f = j < BEAMS_PER_FAN ? 0 : 1
  const a = beamAngles(s, aspect)[j]
  return { o: originPane(s, f, aspect), d: { x: Math.cos(a), y: Math.sin(a) } }
}

/** A point `along` beam j from its origin, `side` pane heights off it (left of travel). */
function onBeam(s: Float64Array, j: number, along: number, side: number): Vec2 {
  const { o, d } = beam(s, j)
  return { x: o.x + along * d.x - side * d.y, y: o.y + along * d.y + side * d.x }
}

/**
 * A hand-made state with well separated beams: each fan's beams at window
 * fractions -0.75 + 0.25 j, origins 0.3 rad up each side. Real layouts let beams cross.
 */
function synthState(): Float64Array {
  const s = new Float64Array(STATE.LEN)
  for (let j = 0; j < BEAMS_PER_FAN; j++) {
    s[STATE.BEAMS + j] = -0.75 + 0.25 * j
    s[STATE.BEAMS + BEAMS_PER_FAN + j] = -0.75 + 0.25 * j
  }
  s.set([0.3, 0.2, 0.3, 0.2], STATE.ORIGINS)
  s[STATE.GRID + 1] = 0.1
  return s
}

function ptr(q: Vec2, epoch = 1, active = 1): PulsePointer {
  return { at: toDom(q), epoch, active }
}

/** Beams with a live pulse in a uniform array. */
function lit(p: Float32Array): number[] {
  const out: number[] = []
  for (let j = 0; j < BEAMS; j++) if (p[j * 2 + 1] > 0) out.push(j)
  return out
}

const O = { x: 0, y: 0 }
const UP = { x: 0, y: 1 }

test('crossingAlong: a stroke across a beam returns where along it the crossing is', () => {
  const a = crossingAlong({ x: -0.1, y: 0.4 }, { x: 0.1, y: 0.6 }, O, UP)
  assert.ok(a !== null && Math.abs(a - 0.5) < 1e-12, `${a}`)
})

test('crossingAlong: no hit for a miss, behind the origin, or a stroke that stops short', () => {
  assert.equal(crossingAlong({ x: 0.1, y: 0.5 }, { x: 0.3, y: 0.5 }, O, UP), null, 'miss')
  assert.equal(crossingAlong({ x: -0.1, y: -0.5 }, { x: 0.1, y: -0.5 }, O, UP), null, 'behind')
  assert.equal(crossingAlong({ x: -0.3, y: 0.5 }, { x: -0.05, y: 0.5 }, O, UP), null, 'short')
})

test('crossingAlong: a fast flick across a thin beam still hits (swept, not sampled)', () => {
  // Neither end is anywhere near the beam: only the swept test can see it.
  const a = crossingAlong({ x: -2, y: 0.4 }, { x: 2, y: 0.6 }, O, UP)
  assert.ok(a !== null && Math.abs(a - 0.5) < 1e-12, `${a}`)
})

test('crossingAlong: moving within the hit radius hits; a stationary cursor never does', () => {
  const near = PULSE_HIT / 2
  const a = crossingAlong({ x: near, y: 0.4 }, { x: near, y: 0.5 }, O, UP)
  assert.ok(a !== null && Math.abs(a - 0.5) < 1e-12, `${a}`)
  assert.equal(crossingAlong({ x: near, y: 0.5 }, { x: near, y: 0.5 }, O, UP), null)
  assert.equal(crossingAlong({ x: 0, y: 0.5 }, { x: 0, y: 0.5 }, O, UP), null, 'even dead on it')
})

test('pulseIntensity: nothing before birth, ahead of the head, or behind the start', () => {
  assert.equal(pulseIntensity(0.5, 0, 0.5), 0)
  assert.equal(pulseIntensity(0.5, -0.1, 0.5), 0)
  const head = 0.5 + PULSE_SPEED * 0.6
  assert.equal(pulseIntensity(0.5, 0.6, head + PULSE_FRONT + 1e-9), 0)
  assert.equal(pulseIntensity(0.5, 0.6, head + 1), 0)
  // Outward only: never toward the origin from where the cursor crossed.
  for (let k = 0.01; k < PULSE_LIFE_S; k += 0.05) {
    assert.equal(pulseIntensity(0.5, k, 0.5 - PULSE_FRONT), 0, `age ${k}`)
    assert.equal(pulseIntensity(0.5, k, 0.1), 0, `age ${k}`)
  }
})

test('pulseIntensity: the head travels outward at PULSE_SPEED and is the brightest point', () => {
  for (const k of [0.2, 0.5, 1, 1.5]) {
    const head = 0.3 + PULSE_SPEED * k
    const peak = pulseIntensity(0.3, k, head)
    assert.ok(peak > 0, `age ${k}`)
    for (let x = 0; x < 3; x += 0.005) {
      assert.ok(pulseIntensity(0.3, k, x) <= peak + 1e-12, `age ${k} along ${x}`)
    }
    // Just past the front there is nothing; just behind the head it is still lit.
    assert.equal(pulseIntensity(0.3, k, head + PULSE_FRONT + 1e-9), 0)
    assert.ok(pulseIntensity(0.3, k, head - 0.01) > 0.5 * peak)
  }
})

test('pulseIntensity: the tail falls off behind the head', () => {
  const k = 1
  const head = PULSE_SPEED * k
  let prev = pulseIntensity(0, k, head)
  for (let b = 0.01; b <= PULSE_TAIL; b += 0.01) {
    const v = pulseIntensity(0, k, head - b)
    assert.ok(v < prev, `behind ${b}`)
    prev = v
  }
  assert.equal(pulseIntensity(0, k, head - PULSE_TAIL - 1e-9), 0)
})

test('pulseIntensity: fades with age and lands exactly on 0 at PULSE_LIFE_S', () => {
  let prev = Infinity
  for (let k = PULSE_RISE_S; k < PULSE_LIFE_S; k += 0.01) {
    const v = pulseIntensity(0.2, k, 0.2 + PULSE_SPEED * k)
    assert.ok(v <= prev, `age ${k}`)
    prev = v
  }
  assert.equal(pulseIntensity(0.2, PULSE_LIFE_S, 0.2 + PULSE_SPEED * PULSE_LIFE_S), 0)
  assert.equal(pulseIntensity(0.2, PULSE_LIFE_S + 1, 0.2 + PULSE_SPEED * (PULSE_LIFE_S + 1)), 0)
  // The rise: brightening over the first PULSE_RISE_S, not a pop.
  const at = (k: number): number => pulseIntensity(0.2, k, 0.2 + PULSE_SPEED * k)
  assert.ok(at(PULSE_RISE_S / 4) < at(PULSE_RISE_S / 2) && at(PULSE_RISE_S / 2) < at(PULSE_RISE_S))
  // It really fades, and is all but gone before the end: no pop-off at PULSE_LIFE_S.
  assert.ok(at(PULSE_LIFE_S / 2) < 0.5 * at(PULSE_RISE_S), `half life ${at(PULSE_LIFE_S / 2)}`)
  assert.ok(at(PULSE_LIFE_S - 0.01) < 0.02, `last moment ${at(PULSE_LIFE_S - 0.01)}`)
})

test('pulseIntensity: always within 0..1 and finite', () => {
  let seed = 1
  const rnd = (): number => ((seed = (seed * 16807) % 2147483647) / 2147483647) * 6 - 2
  for (let i = 0; i < 20000; i++) {
    const v = pulseIntensity(rnd(), rnd(), rnd())
    assert.ok(Number.isFinite(v) && v >= 0 && v <= 1, `${v}`)
  }
})

// The tracker returns Float32 uniforms, hence 1e-6 rather than 1e-12.

test('PulseTracker: a stroke across one beam lights exactly that beam, from the cursor', () => {
  const s = synthState()
  const t = new PulseTracker()
  t.update(s, ASPECT, ptr(onBeam(s, 3, 0.6, -0.02)), DT)
  const out = t.update(s, ASPECT, ptr(onBeam(s, 3, 0.6, 0.02)), DT)
  assert.deepEqual(lit(out), [3])
  assert.ok(Math.abs(out[6] - 0.6) < 1e-6, `start ${out[6]}`)
  assert.ok(Math.abs(out[7] - DT) < 1e-6, `age ${out[7]}`)
})

test('PulseTracker: a sweep across three neighbouring beams lights all three', () => {
  const s = synthState()
  const { o } = beam(s, 0)
  const angles = beamAngles(s, ASPECT)
  const at = (a: number): Vec2 => ({ x: o.x + 0.5 * Math.cos(a), y: o.y + 0.5 * Math.sin(a) })
  const t = new PulseTracker()
  t.update(s, ASPECT, ptr(at(angles[2] - 0.04)), DT)
  const out = t.update(s, ASPECT, ptr(at(angles[4] + 0.04)), DT)
  // Fan 0 only: the right fan's rays, extended, cross this stroke too.
  assert.deepEqual(
    lit(out).filter((j) => j < BEAMS_PER_FAN),
    [2, 3, 4]
  )
})

test('PulseTracker: a re-cross within PULSE_REARM_S is ignored; after it, it restarts', () => {
  const s = synthState()
  const t = new PulseTracker()
  const a = onBeam(s, 3, 0.6, -0.02)
  t.update(s, ASPECT, ptr(a), DT)
  t.update(s, ASPECT, ptr(onBeam(s, 3, 0.6, 0.02)), DT)
  let out = t.update(s, ASPECT, ptr(a), DT)
  assert.ok(Math.abs(out[7] - 2 * DT) < 1e-6, 'the first pulse carries on, not restarted')
  let waited = 2 * DT
  while (waited < PULSE_REARM_S) {
    t.update(s, ASPECT, ptr(a), DT)
    waited += DT
  }
  t.update(s, ASPECT, ptr(onBeam(s, 3, 0.9, -0.02)), DT)
  out = t.update(s, ASPECT, ptr(onBeam(s, 3, 0.9, 0.02)), DT)
  assert.ok(Math.abs(out[6] - 0.9) < 1e-6, `restarted from the new crossing: ${out[6]}`)
  assert.ok(Math.abs(out[7] - DT) < 1e-6, `age ${out[7]}`)
})

test('PulseTracker: a pulse goes off at PULSE_LIFE_S', () => {
  const s = synthState()
  const t = new PulseTracker()
  const b = onBeam(s, 3, 0.6, 0.02)
  t.update(s, ASPECT, ptr(onBeam(s, 3, 0.6, -0.02)), DT)
  let out = t.update(s, ASPECT, ptr(b), DT)
  let last = 0
  for (let i = 0; i < 200 && out[7] > 0; i++) {
    last = out[7]
    out = t.update(s, ASPECT, ptr(b), DT)
  }
  assert.deepEqual(lit(out), [])
  assert.ok(last < PULSE_LIFE_S && last + DT >= PULSE_LIFE_S - 1e-6, `last live age ${last}`)
})

test('PulseTracker: never joins a stale exit point to a new entry (epoch gate)', () => {
  const s = synthState()
  const a = onBeam(s, 3, 0.6, -0.02)
  const b = onBeam(s, 3, 0.6, 0.02)
  const t = new PulseTracker()
  t.update(s, ASPECT, ptr(a, 1), DT)
  assert.deepEqual(lit(t.update(s, ASPECT, ptr(b, 2), DT)), [], 'left at a, re-entered at b')
  const control = new PulseTracker()
  control.update(s, ASPECT, ptr(a, 1), DT)
  assert.deepEqual(lit(control.update(s, ASPECT, ptr(b, 1), DT)), [3], 'positive control')
})

test('PulseTracker: no hits while the cursor is away', () => {
  const s = synthState()
  const t = new PulseTracker()
  t.update(s, ASPECT, ptr(onBeam(s, 3, 0.6, -0.02), 1, 0), DT)
  assert.deepEqual(lit(t.update(s, ASPECT, ptr(onBeam(s, 3, 0.6, 0.02), 1, 0), DT)), [])
})

test('PulseTracker: a long frame is clamped, so a pulse is not skipped past', () => {
  const s = synthState()
  const t = new PulseTracker()
  const b = onBeam(s, 3, 0.6, 0.02)
  t.update(s, ASPECT, ptr(onBeam(s, 3, 0.6, -0.02)), DT)
  t.update(s, ASPECT, ptr(b), DT)
  const out = t.update(s, ASPECT, ptr(b), 5)
  assert.ok(Math.abs(out[7] - (DT + PulseTracker.MAX_DT)) < 1e-6, `age ${out[7]}`)
})

test('PulseTracker: clear() drops every pulse', () => {
  const s = synthState()
  const t = new PulseTracker()
  const b = onBeam(s, 3, 0.6, 0.02)
  t.update(s, ASPECT, ptr(onBeam(s, 3, 0.6, -0.02)), DT)
  assert.deepEqual(lit(t.update(s, ASPECT, ptr(b), DT)), [3])
  t.clear()
  assert.deepEqual(lit(t.update(s, ASPECT, ptr(b), DT)), [])
})

// --- frames and uniforms --------------------------------------------------------------------

function frame(over: Partial<LazerfaceFrame>): LazerfaceFrame {
  return {
    atRest: false,
    still: false,
    resumed: false,
    dt: DT,
    elapsed: 10,
    trackChanges: 0,
    pointerAt: { x: 0, y: 0 },
    pointerEpoch: 1,
    pointerActive: 0,
    aspect: ASPECT,
    ...over
  }
}

/**
 * Two cursor positions (DOM -1..1) either side of a real beam of the opening
 * layout for `salt` at time t: a stroke from `a` to `b` crosses beam j at `along`.
 */
function strokeAcross(salt: number, t: number, j: number, along: number): [Vec2, Vec2] {
  const s = elementState(makeLayout(layoutSeed(salt, 0)), t)
  return [toDom(onBeam(s, j, along, -0.02)), toDom(onBeam(s, j, along, 0.02))]
}

function allOff(p: Float32Array): boolean {
  return p.every((v) => v === 0)
}

test('the still frame is the same whatever the clock, the seed, the track or the cursor', () => {
  const a = lazerfaceUniforms(
    createLazerfaceState(1),
    frame({ atRest: true, still: true, elapsed: 37 })
  )
  // Stroke across a beam of the still frame itself, then hold, so a pulse the
  // rest frame let through would have a frame to show on (mutation pass).
  const rest = stillFrame()
  const p0 = toDom(onBeam(rest, 3, 0.8, -0.02))
  const p1 = toDom(onBeam(rest, 3, 0.8, 0.02))
  const st = createLazerfaceState(2)
  for (const at of [p0, p1, p1]) {
    const b = lazerfaceUniforms(
      st,
      frame({
        atRest: true,
        still: true,
        elapsed: 500,
        trackChanges: 9,
        pointerAt: at,
        pointerActive: 1
      })
    )
    assert.ok(allOff(b.pulses), 'reduced motion ignores the cursor')
    assert.deepEqual(a, b)
  }
  assert.deepEqual(stillFrame(), stillFrame())
})

test('a cursor stroke across a beam starts a pulse on it', () => {
  const s = createLazerfaceState(1)
  const [p0, p1] = strokeAcross(1, 10, 3, 0.8)
  lazerfaceUniforms(s, frame({ pointerAt: p0, pointerActive: 1 }))
  const u = lazerfaceUniforms(s, frame({ pointerAt: p1, pointerActive: 1 }))
  assert.equal(u.pulses.length, BEAMS * 2)
  assert.ok(u.pulses[3 * 2 + 1] > 0, 'beam 3 is lit')
  assert.ok(Math.abs(u.pulses[3 * 2] - 0.8) < 1e-4, `starts at the cursor: ${u.pulses[6]}`)
  for (const arr of Object.values(u)) for (const v of arr) assert.ok(Number.isFinite(v))
  for (let j = 0; j < BEAMS; j++) {
    assert.ok(Math.abs(Math.hypot(u.beamDirs[j * 2], u.beamDirs[j * 2 + 1]) - 1) < 1e-6)
  }
})

test('a paused repaint neither spawns nor advances pulses', () => {
  const s = createLazerfaceState(1)
  const [p0, p1] = strokeAcross(1, 10, 3, 0.8)
  lazerfaceUniforms(s, frame({ pointerAt: p0, pointerActive: 1 }))
  const still = lazerfaceUniforms(s, frame({ still: true, dt: 0, pointerAt: p1, pointerActive: 1 }))
  assert.ok(allOff(still.pulses), 'no spawn on a still frame')

  const s2 = createLazerfaceState(1)
  lazerfaceUniforms(s2, frame({ pointerAt: p0, pointerActive: 1 }))
  const live = lazerfaceUniforms(s2, frame({ pointerAt: p1, pointerActive: 1 }))
  const repaint = lazerfaceUniforms(s2, frame({ still: true, dt: 0.5, pointerAt: p0 }))
  assert.deepEqual(repaint.pulses, live.pulses, 'a live pulse holds still')
})

test('a re-seed clears every pulse', () => {
  const s = createLazerfaceState(1)
  const [p0, p1] = strokeAcross(1, 10, 3, 0.8)
  lazerfaceUniforms(s, frame({ pointerAt: p0, pointerActive: 1 }))
  const lit = lazerfaceUniforms(s, frame({ pointerAt: p1, pointerActive: 1 }))
  assert.ok(!allOff(lit.pulses), 'positive control: a pulse was live')
  const u = lazerfaceUniforms(s, frame({ trackChanges: 1, pointerAt: p1, pointerActive: 1 }))
  assert.ok(allOff(u.pulses))
})

test('the first frame after a resume drops pulses from before the stop', () => {
  const s = createLazerfaceState(1)
  const [p0, p1] = strokeAcross(1, 10, 3, 0.8)
  lazerfaceUniforms(s, frame({ pointerAt: p0, pointerActive: 1 }))
  const lit = lazerfaceUniforms(s, frame({ pointerAt: p1, pointerActive: 1 }))
  assert.ok(!allOff(lit.pulses), 'positive control: a pulse was live')
  const u = lazerfaceUniforms(s, frame({ resumed: true, pointerAt: p1, pointerActive: 1 }))
  assert.ok(allOff(u.pulses))
})

test('running frames do move with the clock', () => {
  const s = createLazerfaceState(1)
  const a = lazerfaceUniforms(s, frame({ elapsed: 10 }))
  const b = lazerfaceUniforms(s, frame({ elapsed: 40 }))
  assert.notDeepEqual(a, b)
})

test('a track change re-seeds the layout through the morph', () => {
  const s = createLazerfaceState(1)
  lazerfaceUniforms(s, frame({ elapsed: 10, trackChanges: 0 }))
  const before = lazerfaceUniforms(s, frame({ elapsed: 10, dt: 0, trackChanges: 0 }))
  const at = lazerfaceUniforms(s, frame({ elapsed: 10, dt: 0, trackChanges: 1 }))
  assert.deepEqual(at.beamDirs, before.beamDirs, 'no pop on the change frame')
  let u = at
  let t = 10
  for (let i = 0; i < Math.ceil(MORPH_S / DT) + 2; i++) {
    t += DT
    u = lazerfaceUniforms(s, frame({ elapsed: t, trackChanges: 1 }))
  }
  const expected = elementState(makeLayout(layoutSeed(1, 1)), t)
  assert.ok(Math.abs(u.origins[0] - originPane(expected, 0, ASPECT).x / ASPECT) < 1e-6)
  assert.ok(Math.abs(u.origins[1] - originPane(expected, 0, ASPECT).y) < 1e-6)
})

test('a track change while stopped lands before the pane is seen again', () => {
  const s = createLazerfaceState(1)
  lazerfaceUniforms(s, frame({ elapsed: 10 }))
  lazerfaceUniforms(s, frame({ elapsed: 10, still: true, dt: 0, trackChanges: 1 }))
  const u = lazerfaceUniforms(s, frame({ elapsed: 10 + DT, trackChanges: 1 }))
  const expected = elementState(makeLayout(layoutSeed(1, 1)), 10 + DT)
  assert.ok(Math.abs(u.origins[0] - originPane(expected, 0, ASPECT).x / ASPECT) < 1e-6)
  assert.ok(Math.abs(u.origins[1] - originPane(expected, 0, ASPECT).y) < 1e-6)
})

test('uniforms are always finite', () => {
  const s = createLazerfaceState(3)
  let t = 0
  for (let i = 0; i < 400; i++) {
    t += i % 50 === 0 ? 0.5 : DT
    const u = lazerfaceUniforms(s, frame({ elapsed: t, trackChanges: Math.floor(i / 70) }))
    for (const arr of Object.values(u)) {
      for (const v of arr) assert.ok(Number.isFinite(v))
    }
  }
})

test('beam directions are unit vectors', () => {
  const u = lazerfaceUniforms(createLazerfaceState(1), frame({}))
  for (let j = 0; j < BEAMS; j++) {
    assert.ok(Math.abs(Math.hypot(u.beamDirs[j * 2], u.beamDirs[j * 2 + 1]) - 1) < 1e-6)
  }
})
