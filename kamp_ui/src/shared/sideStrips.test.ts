// Run with `npm test` (node --test; Node >= 23.6 strips TypeScript natively).
import { test } from 'node:test'
import assert from 'node:assert/strict'
import { ART_SIDE_STRIPS, stripX } from './sideStrips.ts'

test('sideU below one half picks the left strip, otherwise the right', () => {
  const [left, right] = ART_SIDE_STRIPS
  assert.equal(stripX(0.2, 0), left[0])
  assert.equal(stripX(0.2, 1), left[1])
  assert.equal(stripX(0.7, 0), right[0])
  assert.equal(stripX(0.7, 1), right[1])
})

test('every point stays inside a strip, clear of the art in the middle', () => {
  for (let i = 0; i <= 20; i++) {
    for (const side of [0.1, 0.9]) {
      const x = stripX(side, i / 20)
      assert.ok(
        ART_SIDE_STRIPS.some(([lo, hi]) => x >= lo && x <= hi),
        `x=${x}`
      )
      assert.ok(x < 0.3 || x > 0.7, `x=${x} is not behind the art`)
    }
  }
})
