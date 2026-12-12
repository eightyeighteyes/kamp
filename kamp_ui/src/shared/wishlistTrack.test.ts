import { test } from 'node:test'
import assert from 'node:assert/strict'
import {
  bandcampLinkFor,
  decodeWishlistDrag,
  encodeWishlistDrag,
  hasLibraryAlbum,
  parseWishlistUri,
  trackArtPath,
  wishlistGroupKey,
  wishlistRefOf
} from './wishlistTrack.ts'

test('parses the canonical URI and the slash forms Path() produces', () => {
  const want = { tralbum_type: 'a', tralbum_id: '55', position: 3 }
  assert.deepEqual(parseWishlistUri('bandcamp://wishlist/a55/3'), want)
  assert.deepEqual(parseWishlistUri('bandcamp:/wishlist/a55/3'), want)
  assert.deepEqual(parseWishlistUri('bandcamp:\\wishlist\\a55\\3'), want)
  assert.deepEqual(parseWishlistUri('bandcamp://wishlist/t9/1')?.tralbum_type, 't')
})

test('anything else is not a wishlist URI', () => {
  for (const uri of [
    'bandcamp://123/1', // a collection stream
    'bandcamp://wishlist/x55/1', // unknown type
    'bandcamp://wishlist/a55/0', // positions are 1-based
    'bandcamp://wishlist/a55/1/extra',
    'bandcamp://wishlist/a5x/1',
    '/music/wishlist/a55/1', // a local file named like one
    'https://wishlist/a55/1'
  ]) {
    assert.equal(parseWishlistUri(uri), null, uri)
  }
})

test('the ref comes from whichever source carries it', () => {
  const t = { sources: [{ uri: '/music/x.mp3' }, { uri: 'bandcamp://wishlist/a55/2' }] }
  assert.equal(wishlistRefOf(t)?.position, 2)
  assert.equal(wishlistRefOf({ sources: [] }), null)
  assert.equal(wishlistRefOf({}), null)
})

test('a release groups by type and id, not id alone', () => {
  const a = wishlistGroupKey({ sources: [{ uri: 'bandcamp://wishlist/a55/1' }] })
  assert.equal(a, wishlistGroupKey({ sources: [{ uri: 'bandcamp://wishlist/a55/7' }] }))
  assert.notEqual(a, wishlistGroupKey({ sources: [{ uri: 'bandcamp://wishlist/t55/1' }] }))
  assert.equal(wishlistGroupKey({ sources: [{ uri: 'bandcamp://55/1' }] }), null)
})

const base = {
  id: 9,
  album_artist: 'The Band',
  album: 'The Record',
  canonical_album_artist: null,
  canonical_album: null
}

test('a wishlist track takes its release cover, never the tag key', () => {
  // A library album with the same names must not be what Now Playing shows.
  const path = trackArtPath({
    ...base,
    album_id: null,
    sources: [{ uri: 'bandcamp://wishlist/a55/2' }]
  })
  assert.equal(path, '/api/v1/wishlist/art?tralbum_id=55&tralbum_type=a')
})

test('an untagged track is addressed by id, a library track by its album row', () => {
  assert.match(trackArtPath({ ...base, album: '', album_id: null }), /&track_id=9$/)
  const lib = trackArtPath({
    ...base,
    album_id: 4,
    canonical_album_artist: 'Band',
    canonical_album: 'Renamed'
  })
  assert.equal(lib, '/api/v1/album-art?album_artist=Band&album=Renamed')
})

test('a release and a single track survive the drag round trip', () => {
  const release = { tralbum_id: '55', tralbum_type: 'a' }
  assert.deepEqual(decodeWishlistDrag(encodeWishlistDrag(release)), release)
  const one = { tralbum_id: '55', tralbum_type: 't', position: 1 }
  assert.deepEqual(decodeWishlistDrag(encodeWishlistDrag(one)), one)
})

test('a malformed or hostile drop decodes to nothing', () => {
  for (const raw of [
    'not json',
    'null',
    '[]',
    '{"tralbum_id":55,"tralbum_type":"a"}', // id must be a string of digits
    '{"tralbum_id":"5/../5","tralbum_type":"a"}',
    '{"tralbum_id":"55","tralbum_type":"x"}',
    '{"tralbum_id":"55","tralbum_type":"a","position":0}',
    '{"tralbum_id":"55","tralbum_type":"a","position":1.5}',
    '{"tralbum_id":"55","tralbum_type":"a","position":"1"}'
  ]) {
    assert.equal(decodeWishlistDrag(raw), null, raw)
  }
})

test('only a track with an album row has a library album', () => {
  assert.equal(hasLibraryAlbum({ album_id: 4 }), true)
  assert.equal(hasLibraryAlbum({ album_id: null }), false)
})

// KAMP-828: the "Copy Bandcamp link" target.
const wished = [
  {
    tralbum_id: '55',
    tralbum_type: 'a',
    item_title: 'The Record',
    item_url: 'https://music.example.com/album/the-record'
  },
  {
    tralbum_id: '55',
    tralbum_type: 't',
    item_title: 'A Single',
    item_url: 'https://b.bandcamp.com/track/s'
  }
]
const libraryAlbum = { album: 'Owned', album_url: 'https://b.bandcamp.com/album/owned' }

test("a library track links to its album's Bandcamp page", () => {
  const t = { sources: [{ uri: 'bandcamp://9088/1' }] }
  assert.deepEqual(bandcampLinkFor(t, libraryAlbum, wished), {
    url: 'https://b.bandcamp.com/album/owned',
    name: 'Owned'
  })
  assert.equal(bandcampLinkFor(t, { album: 'Ripped', album_url: null }, wished), null)
  assert.equal(bandcampLinkFor(t, undefined, wished), null)
})

test("a wishlist track links to its release's page, named by the release", () => {
  const t = { sources: [{ uri: 'bandcamp://wishlist/a55/2' }] }
  assert.deepEqual(bandcampLinkFor(t, undefined, wished), {
    url: 'https://music.example.com/album/the-record',
    name: 'The Record'
  })
  // The pair, not the id: an album and a single share an id space.
  const single = { sources: [{ uri: 'bandcamp://wishlist/t55/1' }] }
  assert.equal(bandcampLinkFor(single, undefined, wished)?.name, 'A Single')
})

test('a wishlist track never borrows a library album (KAMP-809)', () => {
  const t = { sources: [{ uri: 'bandcamp://wishlist/a55/2' }] }
  assert.equal(bandcampLinkFor(t, libraryAlbum, wished)?.name, 'The Record')
})

test('a retired wishlist track, no longer on the wishlist, has no link', () => {
  const t = { sources: [{ uri: 'bandcamp://wishlist/a77/1' }] }
  assert.equal(bandcampLinkFor(t, libraryAlbum, wished), null)
  const blank = [{ tralbum_id: '77', tralbum_type: 'a', item_title: 'X', item_url: '' }]
  assert.equal(bandcampLinkFor(t, undefined, blank), null)
})
