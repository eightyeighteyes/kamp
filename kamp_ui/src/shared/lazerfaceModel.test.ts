// Run with `npm test` (node --test; Node >= 23.6 strips TypeScript natively).
import { test } from 'node:test'
import assert from 'node:assert/strict'
import {
  ANGLE_INDICES,
  BEAMS,
  CALM_ANGLE_RATE,
  CALM_POS_RATE,
  COLOUR_CYCLE_S,
  COLOUR_PHASES,
  LayoutMorph,
  MAX_ANGLE_RATE,
  MAX_POS_RATE,
  MAX_SIZE_RATE,
  MORPH_S,
  ORIGIN_MARGIN,
  PERIOD_RANGE_S,
  POSITION_INDICES,
  SIZE_INDICES,
  STATE,
  colourPos,
  createLazerfaceState,
  cycleSample,
  elementState,
  layoutSeed,
  lazerfaceUniforms,
  makeLayout,
  stillFrame
} from './lazerfaceModel.ts'
import type { LazerfaceFrame } from './lazerfaceModel.ts'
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

test('beams fan inward and upward from the bottom corners', () => {
  for (let seed = 0; seed < 200; seed++) {
    const s = elementState(makeLayout(seed), seed * 13.7)
    const half = BEAMS / 2
    let leanLeft = 0
    let leanRight = 0
    for (let j = 0; j < BEAMS; j++) {
      const a = s[STATE.BEAMS + j]
      // Always pointing up into the pane, never down off the bottom edge.
      assert.ok(Math.sin(a) > 0.05, `seed ${seed} beam ${j} angle ${a}`)
      if (j < half) leanLeft += Math.cos(a)
      else leanRight += Math.cos(a)
    }
    // The left fan leans right into the pane and the right fan leans left.
    assert.ok(leanLeft > 0 && leanRight < 0, `seed ${seed}`)
    const x0 = s[STATE.ORIGINS]
    const x1 = s[STATE.ORIGINS + 2]
    assert.ok(x0 < 0.25 && x1 > 0.75, `origins ${x0}, ${x1}`)
    assert.ok(s[STATE.ORIGINS + 1] < 0.2 && s[STATE.ORIGINS + 3] < 0.2)
  }
})

/** How far a uv point lies outside the unit pane (0 or less: inside or on it). */
function outside(x: number, y: number): number {
  return Math.max(-x, x - 1, -y, y - 1)
}

function originsOffscreen(s: Float64Array, label: string): void {
  for (let f = 0; f < 2; f++) {
    const x = s[STATE.ORIGINS + f * 2]
    const y = s[STATE.ORIGINS + f * 2 + 1]
    assert.ok(outside(x, y) >= ORIGIN_MARGIN - 1e-12, `${label} fan ${f} origin (${x}, ${y})`)
  }
}

test('fan origins are always off the pane, by at least ORIGIN_MARGIN', () => {
  assert.ok(ORIGIN_MARGIN >= 0.1, 'far enough that the convergence point is never seen')
  for (let seed = 0; seed < 500; seed++) {
    const layout = makeLayout(seed)
    for (let i = 0; i < 100; i++) originsOffscreen(elementState(layout, i * 37.1), `seed ${seed}`)
  }
  originsOffscreen(stillFrame(), 'still frame')
})

test('fan origins stay off the pane through a re-seed morph', () => {
  for (let seed = 0; seed < 100; seed++) {
    const m = new LayoutMorph(seed)
    let t = 10 + seed
    m.retarget(seed + 5000, t, true)
    for (let i = 0; i < Math.ceil(MORPH_S / DT) + 2; i++) {
      m.tick(DT)
      t += DT
      originsOffscreen(m.state(t), `seed ${seed} morph frame ${i}`)
    }
  }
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

test('with the origins off the pane, every beam still crosses it, at any aspect', () => {
  for (let seed = 0; seed < 200; seed++) {
    const layout = makeLayout(seed)
    for (let i = 0; i < 40; i++) {
      const s = elementState(layout, i * 15.3)
      for (const aspect of [1, 16 / 9, 2, 2.5]) {
        for (let j = 0; j < BEAMS; j++) {
          const a = s[STATE.BEAMS + j]
          assert.ok(Math.sin(a) > 0, 'beams fan upward')
          const f = j < BEAMS / 2 ? 0 : 1
          const ox = s[STATE.ORIGINS + f * 2] * aspect
          const oy = s[STATE.ORIGINS + f * 2 + 1]
          assert.ok(
            rayHitsPane(ox, oy, Math.cos(a), Math.sin(a), aspect),
            `seed ${seed} t=${i * 15.3} aspect ${aspect} beam ${j} angle ${a}`
          )
        }
      }
    }
  }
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
      most = Math.max(
        most,
        Math.abs(elementState(layout, t)[STATE.BEAMS + j] - a[STATE.BEAMS + j])
      )
    }
    moved = Math.min(moved, most)
  }
  assert.ok(moved > 0.08, `the stillest beam moved only ${moved} rad`)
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

// --- frames and uniforms --------------------------------------------------------------------

function frame(over: Partial<LazerfaceFrame>): LazerfaceFrame {
  return { atRest: false, still: false, dt: DT, elapsed: 10, trackChanges: 0, ...over }
}

test('the still frame is the same whatever the clock, the seed or the track', () => {
  const a = lazerfaceUniforms(
    createLazerfaceState(1),
    frame({ atRest: true, still: true, elapsed: 37 })
  )
  const b = lazerfaceUniforms(
    createLazerfaceState(2),
    frame({ atRest: true, still: true, elapsed: 500, trackChanges: 9 })
  )
  assert.deepEqual(a, b)
  assert.deepEqual(stillFrame(), stillFrame())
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
  assert.ok(Math.abs(u.origins[0] - expected[STATE.ORIGINS]) < 1e-6)
})

test('a track change while stopped lands before the pane is seen again', () => {
  const s = createLazerfaceState(1)
  lazerfaceUniforms(s, frame({ elapsed: 10 }))
  lazerfaceUniforms(s, frame({ elapsed: 10, still: true, dt: 0, trackChanges: 1 }))
  const u = lazerfaceUniforms(s, frame({ elapsed: 10 + DT, trackChanges: 1 }))
  const expected = elementState(makeLayout(layoutSeed(1, 1)), 10 + DT)
  assert.ok(Math.abs(u.origins[0] - expected[STATE.ORIGINS]) < 1e-6)
})

test('uniforms are always finite', () => {
  const s = createLazerfaceState(3)
  let t = 0
  for (let i = 0; i < 400; i++) {
    t += i % 50 === 0 ? 0.5 : DT
    const u = lazerfaceUniforms(
      s,
      frame({ elapsed: t, trackChanges: Math.floor(i / 70) })
    )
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
