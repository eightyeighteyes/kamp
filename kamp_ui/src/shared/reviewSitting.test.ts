import { test } from 'node:test'
import assert from 'node:assert/strict'
import { sittingView } from './reviewSitting.ts'
import type { SittingState } from './reviewSitting.ts'
import type { Filing } from './reviewSession.ts'
import type { ReviewGroup, ReviewRow } from './reviewView.ts'

const rows = (ids: number[]): ReviewGroup[] =>
  ids.length === 0
    ? []
    : [{ reason: 'year_conflict', text: 'Year', items: ids.map((id) => ({ id }) as ReviewRow) }]

/** *fixed* and *kept* albums sorted, ids from 1000 so none is listed. */
const sorted = (fixed: number, kept: number): Record<number, Filing> =>
  Object.fromEntries(
    Array.from({ length: fixed + kept }, (_, i) => [1000 + i, i < fixed ? 'fixed' : 'kept'])
  )

const state = (change: Partial<SittingState> = {}): SittingState => ({
  filter: 'open',
  loaded: true,
  failed: false,
  away: false,
  groups: [],
  skipped: [],
  sorted: sorted(1, 0),
  busy: {},
  ...change
})
/** With *n* skipped albums still listed. */
const skipping = (n: number, change: Partial<SittingState> = {}): SittingState => {
  const ids = Array.from({ length: n }, (_, i) => i + 1)
  return state({ groups: rows(ids), skipped: ids, ...change })
}

// ---------------------------------------------------------------- the words

test('the line and the receipt for a list that is done', () => {
  assert.deepEqual(sittingView(state({ sorted: sorted(87, 25) })).receipt, {
    title: 'That’s the lot. Nothing left to sort.',
    tally: 'Sorted 112 albums: 87 fixed, 25 kept as they were.'
  })
})

test('skipped albums are part of the count, and the line says they are left', () => {
  assert.deepEqual(sittingView(skipping(6, { sorted: sorted(87, 19) })).receipt, {
    title: 'That’s the lot, apart from what you skipped.',
    tally: 'Sorted 112 albums: 87 fixed, 19 kept as they were, 6 skipped.'
  })
})

test('one of anything reads as one, and a part with none is left out', () => {
  const tally = (s: SittingState): string | undefined => sittingView(s).receipt?.tally
  assert.equal(tally(state()), 'Sorted 1 album: 1 fixed.')
  assert.equal(tally(state({ sorted: sorted(0, 1) })), 'Sorted 1 album: 1 kept as it was.')
  assert.equal(tally(state({ sorted: sorted(0, 2) })), 'Sorted 2 albums: 2 kept as they were.')
  assert.equal(tally(skipping(1)), 'Sorted 2 albums: 1 fixed, 1 skipped.')
})

test('the parts add up to the number sorted, with no exclamation or percentage', () => {
  for (let fixed = 0; fixed < 3; fixed++) {
    for (let kept = 0; kept < 3; kept++) {
      for (let skipped = 0; skipped < 3; skipped++) {
        if (fixed + kept === 0) continue
        const receipt = sittingView(skipping(skipped, { sorted: sorted(fixed, kept) })).receipt
        assert.ok(receipt)
        const [n, ...parts] = (receipt.tally.match(/\d+/g) ?? []).map(Number)
        assert.equal(
          parts.reduce((a, b) => a + b, 0),
          n
        )
        assert.equal(n, fixed + kept + skipped)
        assert.doesNotMatch(`${receipt.title} ${receipt.tally}`, /[!%]/)
      }
    }
  }
})

// ---------------------------------------------------------------- when it is said

test('no receipt unless the open list has answered and is done', () => {
  const none: Partial<SittingState>[] = [
    { loaded: false },
    { failed: true },
    { away: true },
    { filter: 'dismissed' },
    { sorted: {} },
    { groups: rows([1]) }
  ]
  for (const change of none) {
    assert.equal(sittingView(state(change)).receipt, null, JSON.stringify(change))
  }
  // Only skipped albums, with nothing sorted: the sitting did nothing.
  assert.equal(sittingView(skipping(2, { sorted: {} })).receipt, null)
})

test('an empty list stays quiet while it can’t yet say why', () => {
  const pending = (change: Partial<SittingState>): boolean => sittingView(state(change)).pending
  // A write whose album the list has already lost.
  assert.equal(pending({ sorted: {}, busy: { 7: 'writing' } }), true)
  // Just come back, before the list has been read.
  assert.equal(pending({ away: true }), true)
  assert.equal(pending({}), false)
  assert.equal(pending({ sorted: {}, away: true }), false)
  // A failed load has its own message.
  assert.equal(pending({ failed: true, away: true }), false)
  assert.equal(pending({ filter: 'dismissed', busy: { 7: 'writing' }, sorted: {} }), false)
  assert.equal(pending({ groups: rows([1]), busy: { 7: 'writing' }, sorted: {} }), false)
  // Nothing is claimed either while that write is out.
  assert.equal(sittingView(state({ busy: { 7: 'writing' } })).receipt, null)
})

// ---------------------------------------------------------------- how many are left

test('the count is what is listed, out of that and what was filed', () => {
  const ids = Array.from({ length: 34 }, (_, i) => i + 1)
  const s = state({ groups: rows(ids), sorted: sorted(60, 18) })
  assert.deepEqual(sittingView(s).count, { text: '34 of 112 left', fraction: 78 / 112 })
})

test('a newly flagged album raises the total', () => {
  const s = state({ groups: rows([1]), sorted: sorted(1, 0) })
  assert.equal(sittingView(s).count?.text, '1 of 2 left')
  assert.equal(sittingView({ ...s, groups: rows([1, 2]) }).count?.text, '2 of 3 left')
})

test('skipped albums are still left, and before any filing the rule is empty', () => {
  assert.equal(sittingView(skipping(2)).count?.text, '2 of 3 left')
  const fresh = state({ groups: rows([1, 2]), sorted: {} })
  assert.deepEqual(sittingView(fresh).count, { text: '2 of 2 left', fraction: 0 })
})

test('no count while loading, after a failed load, on Dismissed or with none left', () => {
  const none: Partial<SittingState>[] = [
    { loaded: false },
    { failed: true },
    { filter: 'dismissed' },
    { groups: [] }
  ]
  for (const change of none) {
    const s = state({ groups: rows([1]), ...change })
    assert.equal(sittingView(s).count, null, JSON.stringify(change))
  }
})
