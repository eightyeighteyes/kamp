import { test } from 'node:test'
import assert from 'node:assert/strict'
import {
  albumFieldComparison,
  artistDiffers,
  defaultAlbumSelection,
  defaultTrackArtistSelection,
  defaultTrackSelection,
  describeDiff,
  describeReadOnly,
  findMBTrack,
  isDiff,
  isOverridden,
  matchMBTrack,
  trackKey
} from './mbCompare.ts'

const mbTrack = (
  disc: number,
  num: number,
  title = 'T',
  artist = ''
): { disc_number: number; track_number: number; title: string; artist: string } => ({
  disc_number: disc,
  track_number: num,
  title,
  artist
})
const localTrack = (
  disc: number,
  num: number,
  title = 'T',
  artist = ''
): {
  id: number
  disc_number: number
  track_number: number
  title: string
  artist: string
  album: string
  album_artist: string
  release_date: string
  label: string
} => ({
  id: disc * 100 + num,
  disc_number: disc,
  track_number: num,
  title,
  artist,
  album: 'Local Album',
  album_artist: 'Local Artist',
  release_date: '2001',
  label: 'Local Label'
})

test('trackKey joins disc and track', () => {
  assert.equal(trackKey(2, 5), '2-5')
})

test('findMBTrack prefers the exact disc', () => {
  const release = { tracks: [mbTrack(1, 1, 'a'), mbTrack(2, 1, 'b')] }
  assert.equal(findMBTrack(release, localTrack(2, 1))?.title, 'b')
})

test('findMBTrack falls back to disc + 1 (local disc 0, MB disc 1)', () => {
  const release = { tracks: [mbTrack(1, 3, 'x')] }
  assert.equal(findMBTrack(release, localTrack(0, 3))?.title, 'x')
})

test('findMBTrack falls back to disc - 1', () => {
  const release = { tracks: [mbTrack(1, 3, 'x')] }
  assert.equal(findMBTrack(release, localTrack(2, 3))?.title, 'x')
})

test('findMBTrack misses when no disc within one matches', () => {
  const release = { tracks: [mbTrack(1, 3, 'x')] }
  assert.equal(findMBTrack(release, localTrack(4, 3)), undefined)
  assert.equal(findMBTrack(release, localTrack(1, 9)), undefined)
})

test('artistDiffers needs an MB credit that differs', () => {
  assert.equal(artistDiffers(mbTrack(1, 1, 'T', ''), localTrack(1, 1, 'T', 'A')), false)
  assert.equal(artistDiffers(mbTrack(1, 1, 'T', 'A'), localTrack(1, 1, 'T', 'A')), false)
  assert.equal(artistDiffers(mbTrack(1, 1, 'T', 'B'), localTrack(1, 1, 'T', 'A')), true)
})

const candidate = {
  title: 'Local Album',
  album_artist: 'Other Artist',
  release_date: '2001',
  label: ''
}

test('defaultAlbumSelection picks mb only where the field differs and MB has a value', () => {
  // KAMP-844: the label differs, but MB's is empty, so there is nothing to
  // apply (handleMBApply skips an empty MB label anyway): it stays local.
  assert.deepEqual(defaultAlbumSelection(candidate, [localTrack(1, 1)]), {
    title: 'local',
    album_artist: 'mb',
    release_date: 'local',
    label: 'local'
  })
})

test('defaultAlbumSelection compares every local track, not just the first', () => {
  const split = [localTrack(1, 1), localTrack(1, 2), { ...localTrack(1, 3), release_date: '2000' }]
  assert.equal(defaultAlbumSelection(candidate, split).release_date, 'mb')
})

// ---------------------------------------------------------------- KAMP-844

test('matchMBTrack reports the disc shift of the fallback, and findMBTrack is its mb', () => {
  const release = { tracks: [mbTrack(1, 1, 'a'), mbTrack(2, 4, 'd')] }
  assert.deepEqual(matchMBTrack(release, localTrack(1, 1)), { mb: release.tracks[0], discShift: 0 })
  assert.deepEqual(matchMBTrack(release, localTrack(1, 4)), { mb: release.tracks[1], discShift: 1 })
  assert.deepEqual(matchMBTrack(release, localTrack(2, 1)), {
    mb: release.tracks[0],
    discShift: -1
  })
  assert.equal(matchMBTrack(release, localTrack(1, 9)), undefined)
  for (const local of [localTrack(1, 1), localTrack(1, 4), localTrack(2, 1), localTrack(1, 9)]) {
    assert.equal(findMBTrack(release, local), matchMBTrack(release, local)?.mb)
  }
})

test('albumFieldComparison on a uniform album', () => {
  const c = albumFieldComparison([localTrack(1, 1), localTrack(1, 2)], 'release_date', '2001')
  assert.deepEqual(c, { local: '2001', uniform: true, differs: false, breakdown: [] })
})

test('albumFieldComparison on a split album lists every value, most common first', () => {
  const locals = [1, 2, 3, 4].map((n) => ({ ...localTrack(1, n), release_date: '2024' }))
  locals.push({ ...localTrack(1, 5), release_date: '2023' })
  const c = albumFieldComparison(locals, 'release_date', '2024')
  assert.equal(c.uniform, false)
  // Split, so it differs even though MB agrees with four of five tracks.
  assert.equal(c.differs, true)
  assert.equal(c.local, '')
  assert.deepEqual(c.breakdown, [
    { value: '2024', count: 4 },
    { value: '2023', count: 1 }
  ])
})

test('albumFieldComparison with no local tracks compares an empty local value', () => {
  assert.deepEqual(albumFieldComparison([], 'label', 'L'), {
    local: '',
    uniform: true,
    differs: true,
    breakdown: []
  })
})

test('defaultTrackSelection keeps local where MB has no title', () => {
  const release = { tracks: [mbTrack(1, 1, '')] }
  assert.deepEqual(defaultTrackSelection(release, [localTrack(1, 1, 'Kept')]), { '1-1': 'local' })
})

test('describeReadOnly never announces a choice', () => {
  const d = describeReadOnly('Track 4 disc', '1', '2', 'comparison only, not applied')
  assert.equal(d, 'Track 4 disc: local 1, MusicBrainz 2, comparison only, not applied')
  assert.ok(!d.includes('using'))
})

test('defaultAlbumSelection with no local tracks treats every non-empty field as different', () => {
  const sel = defaultAlbumSelection({ ...candidate, label: 'L' }, [])
  assert.deepEqual(sel, {
    title: 'mb',
    album_artist: 'mb',
    release_date: 'mb',
    label: 'mb'
  })
})

test('defaultTrackSelection chooses mb for differing titles and omits unmatched tracks', () => {
  const release = { tracks: [mbTrack(1, 1, 'Same'), mbTrack(1, 2, 'New')] }
  const locals = [localTrack(1, 1, 'Same'), localTrack(1, 2, 'Old'), localTrack(1, 3, 'Orphan')]
  assert.deepEqual(defaultTrackSelection(release, locals), { '1-1': 'local', '1-2': 'mb' })
})

test('defaultTrackArtistSelection only covers differing artists, always mb', () => {
  const release = {
    tracks: [mbTrack(1, 1, 'a', 'X'), mbTrack(1, 2, 'b', 'Y'), mbTrack(1, 3, 'c', '')]
  }
  const locals = [
    localTrack(1, 1, 'a', 'X'),
    localTrack(1, 2, 'b', 'Z'),
    localTrack(1, 3, 'c', 'Q'),
    localTrack(1, 4, 'd', 'Q')
  ]
  assert.deepEqual(defaultTrackArtistSelection(release, locals), { '1-2': 'mb' })
})

test('isDiff compares values exactly', () => {
  assert.equal(isDiff('a', 'a'), false)
  assert.equal(isDiff('a', 'b'), true)
  assert.equal(isDiff('', 'b'), true)
})

test('isOverridden needs both the MB choice and a real difference', () => {
  assert.equal(isOverridden('mb', true), true)
  assert.equal(isOverridden('mb', false), false)
  assert.equal(isOverridden('local', true), false)
})

test('describeDiff names the field, both values and the choice', () => {
  assert.equal(
    describeDiff('Album title', 'X', 'Y', 'mb'),
    'Album title: local X, MusicBrainz Y, using MusicBrainz'
  )
  assert.equal(
    describeDiff('Album title', 'X', 'Y', 'local'),
    'Album title: local X, MusicBrainz Y, using local'
  )
})

test('describeDiff says "empty" for blank values and "same" when they agree', () => {
  assert.equal(
    describeDiff('Label', '', 'Y', 'local'),
    'Label: local empty, MusicBrainz Y, using local'
  )
  assert.equal(
    describeDiff('Label', 'Y', 'Y', 'local'),
    'Label: local Y, MusicBrainz same, using local'
  )
})
