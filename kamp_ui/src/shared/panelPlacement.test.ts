// Run with `npm test` (node --test; Node >= 23.6 strips TypeScript natively).
import { test } from 'node:test'
import assert from 'node:assert/strict'
import { placeNewPanel } from './panelPlacement.ts'

// The built-in main-slot order in App.tsx's registration, KAMP-795.
const REGISTRY = [
  'kamp.base-kamp',
  'kamp.library',
  'kamp.playlists',
  'kamp.now-playing',
  'kamp.downloads',
  'kamp.crate'
]
// A main slot saved by a build before Playlists existed.
const SAVED = ['kamp.base-kamp', 'kamp.library', 'kamp.now-playing', 'kamp.downloads', 'kamp.crate']

test('a new built-in lands between its registry neighbours, not at the end', () => {
  assert.deepEqual(placeNewPanel(SAVED, 'kamp.playlists', REGISTRY), [
    'kamp.base-kamp',
    'kamp.library',
    'kamp.playlists',
    'kamp.now-playing',
    'kamp.downloads',
    'kamp.crate'
  ])
})

test('a missing predecessor falls back to the one before it', () => {
  // Crate sits between Home and Now Playing, so "after Home" and "before Now
  // Playing" give different answers: the predecessor search must win.
  const slot = ['kamp.base-kamp', 'kamp.crate', 'kamp.now-playing']
  assert.deepEqual(placeNewPanel(slot, 'kamp.playlists', REGISTRY), [
    'kamp.base-kamp',
    'kamp.playlists',
    'kamp.crate',
    'kamp.now-playing'
  ])
})

test('with no predecessor present it goes before the nearest follower', () => {
  const slot = ['ext.first', 'kamp.now-playing', 'kamp.crate']
  assert.deepEqual(placeNewPanel(slot, 'kamp.playlists', REGISTRY), [
    'ext.first',
    'kamp.playlists',
    'kamp.now-playing',
    'kamp.crate'
  ])
})

test('the saved order is followed, even where the user changed it', () => {
  const slot = ['kamp.crate', 'kamp.library', 'kamp.base-kamp']
  assert.deepEqual(placeNewPanel(slot, 'kamp.playlists', REGISTRY), [
    'kamp.crate',
    'kamp.library',
    'kamp.playlists',
    'kamp.base-kamp'
  ])
})

test('an extension panel is appended', () => {
  assert.deepEqual(placeNewPanel(SAVED, 'ext.groover', REGISTRY), [...SAVED, 'ext.groover'])
})

test('an empty slot gets the panel', () => {
  assert.deepEqual(placeNewPanel([], 'kamp.playlists', REGISTRY), ['kamp.playlists'])
})

test('placing is idempotent and leaves the input untouched', () => {
  const input = [...SAVED]
  const once = placeNewPanel(input, 'kamp.playlists', REGISTRY)
  assert.deepEqual(input, SAVED)
  assert.deepEqual(placeNewPanel(once, 'kamp.playlists', REGISTRY), once)
})
