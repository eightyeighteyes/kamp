import { test } from 'node:test'
import assert from 'node:assert/strict'
import {
  STALE_AFTER_SECONDS,
  formatWishlistAge,
  retrySecondsLeft,
  trackStatusLabel,
  isWishlistStale,
  sameWishlistItem,
  wishlistKey,
  wishlistPaneState
} from './wishlistView.ts'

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
  // An unknown status from a newer daemon reads as unplayable, not playable.
  assert.equal(trackStatusLabel('something_new'), 'Not streamable')
})

test('the retry countdown runs from when the refusal arrived, never below zero', () => {
  assert.equal(retrySecondsLeft(60, 1000, 1000), 60)
  assert.equal(retrySecondsLeft(60, 1000, 1030.4), 30)
  assert.equal(retrySecondsLeft(60, 1000, 2000), 0)
  // Rounded up, so it never says 0 while the cooldown still has a moment left.
  assert.equal(retrySecondsLeft(60, 1000, 1059.5), 1)
})
