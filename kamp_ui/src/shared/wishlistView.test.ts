import { test } from 'node:test'
import assert from 'node:assert/strict'
import {
  DEFAULT_WISHLIST_SORT,
  STALE_AFTER_SECONDS,
  formatWishlistAge,
  parseWishlistSort,
  sortWishlist,
  retrySecondsLeft,
  trackStatusLabel,
  streamingNudge,
  isWishlistStale,
  sameWishlistItem,
  wishlistKey,
  wishlistPaneState
} from './wishlistView.ts'
import type { StreamingLimit } from './wishlistView.ts'

const item = (
  tralbum_id: string,
  tralbum_type = 'a'
): { tralbum_id: string; tralbum_type: string } => ({
  tralbum_id,
  tralbum_type
})

test('identity is the (id, type) pair: a track and an album can share a numeric id', () => {
  assert.notEqual(wishlistKey(item('42', 'a')), wishlistKey(item('42', 't')))
  assert.equal(wishlistKey(item('42', 'a')), wishlistKey(item('42', 'a')))
  assert.equal(sameWishlistItem(item('42', 'a'), item('42', 't')), false)
  assert.equal(sameWishlistItem(item('42', 't'), item('42', 't')), true)
})

test('before the first load the pane is loading, whatever else is known', () => {
  assert.equal(wishlistPaneState({ loaded: false, itemCount: 0, walkedAt: null }), 'loading')
  assert.equal(wishlistPaneState({ loaded: false, itemCount: 5, walkedAt: 1 }), 'loading')
})

test('rows always render as a grid, even when no walk was ever stamped (a partial walk)', () => {
  assert.equal(wishlistPaneState({ loaded: true, itemCount: 3, walkedAt: null }), 'items')
  assert.equal(wishlistPaneState({ loaded: true, itemCount: 3, walkedAt: 100 }), 'items')
})

test('no rows and never walked is "not loaded yet", not "empty"', () => {
  assert.equal(wishlistPaneState({ loaded: true, itemCount: 0, walkedAt: null }), 'not-loaded')
})

test('no rows after a complete walk is genuinely empty', () => {
  assert.equal(wishlistPaneState({ loaded: true, itemCount: 0, walkedAt: 100 }), 'empty')
})

test('stale only once a stamped walk is older than the threshold', () => {
  const now = 1_000_000
  assert.equal(isWishlistStale(null, now), false)
  assert.equal(isWishlistStale(now - STALE_AFTER_SECONDS + 1, now), false)
  assert.equal(isWishlistStale(now - STALE_AFTER_SECONDS - 1, now), true)
})

test('the age reads in whole units, rounded down', () => {
  assert.equal(formatWishlistAge(3 * 86_400), '3 days ago')
  assert.equal(formatWishlistAge(2 * 86_400 + 5), '2 days ago')
  assert.equal(formatWishlistAge(86_400 + 60), 'yesterday')
  assert.equal(formatWishlistAge(5 * 3_600), '5 hours ago')
  assert.equal(formatWishlistAge(3_600), 'an hour ago')
  assert.equal(formatWishlistAge(59), 'just now')
})

test('a playable track has no label; the two unplayable kinds read differently', () => {
  assert.equal(trackStatusLabel('playable'), null)
  assert.equal(trackStatusLabel('unreleased'), 'Not released yet')
  assert.equal(trackStatusLabel('not_streamable'), 'Not streamable')
  assert.match(trackStatusLabel('capped') ?? '', /buy/)
  // An unknown status from a newer daemon reads as unplayable, not playable.
  assert.equal(trackStatusLabel('something_new'), 'Not streamable')
})

// KAMP-819: sorting the grid.
const rec = (
  id: string,
  over: Partial<{
    band_name: string
    item_title: string
    added_at: number | null
    play_count: number
    last_played_at: number | null
  }> = {}
): {
  tralbum_id: string
  tralbum_type: string
  band_name: string
  item_title: string
  added_at: number | null
  play_count: number
  last_played_at: number | null
} => ({
  tralbum_id: id,
  tralbum_type: 'a',
  band_name: `Band ${id}`,
  item_title: `Title ${id}`,
  added_at: Number(id),
  play_count: 0,
  last_played_at: null,
  ...over
})
const ids = (xs: { tralbum_id: string }[]): string[] => xs.map((x) => x.tralbum_id)

test('artist and album sort case-insensitively, both ways', () => {
  const xs = [
    rec('1', { band_name: 'beta' }),
    rec('2', { band_name: 'Alpha' }),
    rec('3', { band_name: 'Gamma' })
  ]
  assert.deepEqual(ids(sortWishlist(xs, 'artist', 'asc')), ['2', '1', '3'])
  assert.deepEqual(ids(sortWishlist(xs, 'artist', 'desc')), ['3', '1', '2'])
})

test('date added puts undated records last in either direction', () => {
  const xs = [rec('1'), rec('2', { added_at: null }), rec('3')]
  assert.deepEqual(ids(sortWishlist(xs, 'date_added', 'desc')), ['3', '1', '2'])
  assert.deepEqual(ids(sortWishlist(xs, 'date_added', 'asc')), ['1', '3', '2'])
})

test('never-played records sort after played ones, both ways', () => {
  const xs = [
    rec('1', { play_count: 2, last_played_at: 50 }),
    rec('2'),
    rec('3', { play_count: 5, last_played_at: 10 })
  ]
  assert.deepEqual(ids(sortWishlist(xs, 'most_played', 'desc')), ['3', '1', '2'])
  assert.deepEqual(ids(sortWishlist(xs, 'most_played', 'asc')), ['1', '3', '2'])
  assert.deepEqual(ids(sortWishlist(xs, 'last_played', 'desc')), ['1', '3', '2'])
})

test('ties keep a stable order, and the input is not mutated', () => {
  const xs = [rec('2', { band_name: 'X' }), rec('1', { band_name: 'X' })]
  assert.deepEqual(ids(sortWishlist(xs, 'artist', 'asc')), ['1', '2'])
  assert.deepEqual(ids(sortWishlist(xs, 'artist', 'desc')), ['1', '2'])
  assert.deepEqual(ids(xs), ['2', '1'])
})

test('a saved sort is checked, and anything unknown falls back', () => {
  assert.deepEqual(parseWishlistSort('{"order":"artist","dir":"asc"}'), {
    order: 'artist',
    dir: 'asc'
  })
  for (const raw of [
    null,
    '',
    'junk',
    '{"order":"release_date","dir":"asc"}',
    '{"order":"artist","dir":"up"}'
  ]) {
    assert.deepEqual(parseWishlistSort(raw), DEFAULT_WISHLIST_SORT, String(raw))
  }
})

test('the nudge comes on the play that reaches the limit, not before (KAMP-814)', () => {
  const s = (plays: number, limit = 3, capped = false): StreamingLimit => ({
    limit,
    plays,
    capped,
    tralbum_id: '1',
    tralbum_type: 'a'
  })
  assert.equal(streamingNudge(s(0)), null)
  assert.equal(streamingNudge(s(1)), null)
  assert.equal(streamingNudge(s(2)), 'last') // starting play 3 of 3
  assert.equal(streamingNudge(s(3, 3, true)), 'capped')
  assert.equal(streamingNudge(s(0, 1)), 'last') // a limit of one: the first play
  assert.equal(streamingNudge(null), null)
  assert.equal(streamingNudge(s(9, 0)), null) // limits off
})

test('the retry countdown runs from when the refusal arrived, never below zero', () => {
  assert.equal(retrySecondsLeft(60, 1000, 1000), 60)
  assert.equal(retrySecondsLeft(60, 1000, 1030.4), 30)
  assert.equal(retrySecondsLeft(60, 1000, 2000), 0)
  // Rounded up, so it never says 0 while the cooldown still has a moment left.
  assert.equal(retrySecondsLeft(60, 1000, 1059.5), 1)
})
