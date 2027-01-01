import { test } from 'node:test'
import assert from 'node:assert/strict'
import { settleFor } from './reviewSettle.ts'

test('a new accept settles the card: about 4px and a fade of no more than 120ms', () => {
  const settle = settleFor(2, 3, false)
  assert.ok(settle)
  assert.deepEqual(settle.frames, [
    { opacity: 0.4, transform: 'translateX(4px)' },
    { opacity: 1, transform: 'none' }
  ])
  assert.ok(settle.ms <= 120)
})

test('nothing plays on mount, however often the effect runs, or with no new accept', () => {
  // StrictMode runs a mount's effects twice with the same count.
  assert.equal(settleFor(0, 0, false), null)
  assert.equal(settleFor(5, 5, false), null)
})

test('reduced motion swaps at once', () => {
  assert.equal(settleFor(2, 3, true), null)
})
