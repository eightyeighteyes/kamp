import { test } from 'node:test'
import assert from 'node:assert/strict'
import { formatQueueRemaining, queueRemaining } from './queueRemaining.ts'

const t = (id: number, duration: number): { id: number; duration: number } => ({ id, duration })
const idle = { trackId: null, position: 0, duration: 0 }
const fmt = (s: number): string => `${s}s`

test('nothing playing: the whole list remains', () => {
  const r = queueRemaining([t(1, 100), t(2, 200), t(3, 50)], -1, idle)
  assert.deepEqual(r, { seconds: 350, unknown: 0 })
})

test('mid-queue: the unplayed part of the current track plus everything after it', () => {
  const r = queueRemaining([t(1, 100), t(2, 200), t(3, 50)], 1, {
    trackId: 2,
    position: 30,
    duration: 200
  })
  assert.deepEqual(r, { seconds: 170 + 50, unknown: 0 })
})

test('played tracks are not counted', () => {
  const r = queueRemaining([t(1, 1000), t(2, 200)], 1, { trackId: 2, position: 0, duration: 200 })
  assert.equal(r.seconds, 200)
})

test('the live duration wins over the tag duration when the player is on the queue track', () => {
  const r = queueRemaining([t(1, 100)], 0, { trackId: 1, position: 10, duration: 120 })
  assert.equal(r.seconds, 110)
})

test('while the queue lags the player, the queue track counts in full', () => {
  // On auto-advance the player already reports track 3 at 2s, while the
  // queue still says position 1 (track 2). Mixing them would subtract the new
  // track's elapsed time from the old one's length.
  const r = queueRemaining([t(1, 100), t(2, 200), t(3, 50)], 1, {
    trackId: 3,
    position: 2,
    duration: 50
  })
  assert.equal(r.seconds, 250)
})

test('a live duration of 0 falls back to the track duration', () => {
  const r = queueRemaining([t(1, 100), t(2, 40)], 0, { trackId: 1, position: 25, duration: 0 })
  assert.equal(r.seconds, 75 + 40)
})

test('elapsed beyond the duration clamps the current track to zero', () => {
  const r = queueRemaining([t(1, 100), t(2, 40)], 0, { trackId: 1, position: 130, duration: 100 })
  assert.equal(r.seconds, 40)
})

test('unknown durations are counted, not summed', () => {
  const r = queueRemaining([t(1, 100), t(2, 0), t(3, 60)], -1, idle)
  assert.deepEqual(r, { seconds: 160, unknown: 1 })
})

test('an unknown current track is unknown even while it plays', () => {
  const r = queueRemaining([t(1, 0), t(2, 60)], 0, { trackId: 1, position: 5, duration: 0 })
  assert.deepEqual(r, { seconds: 60, unknown: 1 })
})

test('an empty queue has nothing remaining', () => {
  assert.deepEqual(queueRemaining([], -1, idle), { seconds: 0, unknown: 0 })
})

test('a position past the end has nothing remaining', () => {
  assert.deepEqual(queueRemaining([t(1, 100)], 1, idle), { seconds: 0, unknown: 0 })
})

test('the label carries a plus when some durations are unknown', () => {
  assert.equal(formatQueueRemaining({ seconds: 90, unknown: 0 }, fmt), '90s remaining')
  assert.equal(formatQueueRemaining({ seconds: 90, unknown: 2 }, fmt), '90s+ remaining')
})

test('nothing measurable hides the label', () => {
  assert.equal(formatQueueRemaining({ seconds: 0, unknown: 0 }, fmt), null)
  assert.equal(formatQueueRemaining({ seconds: 0, unknown: 3 }, fmt), null)
  // Under a second rounds down to "0s" in the formatter, which reads as done.
  assert.equal(formatQueueRemaining({ seconds: 0.4, unknown: 0 }, fmt), null)
})
