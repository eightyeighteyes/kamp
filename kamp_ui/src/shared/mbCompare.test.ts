import { test } from 'node:test'
import assert from 'node:assert/strict'
import {
  albumFieldComparison,
  artistDiffers,
  defaultAlbumSelection,
  defaultTrackChoices,
  describeDiff,
  describeReadOnly,
  isDiff,
  isOverridden,
  pairTracks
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

// ---------------------------------------------------------------- pairing

/** Which MB track each local track got, by local id, and the disc shift. */
const pairs = (
  tracks: ReturnType<typeof mbTrack>[],
  locals: ReturnType<typeof localTrack>[]
): Record<number, [string, number]> =>
  Object.fromEntries(
    [...pairTracks({ tracks }, locals)].map(([id, p]) => [id, [p.mb.title, p.discShift]])
  )

test('pairTracks prefers the exact disc', () => {
  assert.deepEqual(pairs([mbTrack(1, 1, 'a'), mbTrack(2, 1, 'b')], [localTrack(2, 1)]), {
    201: ['b', 0]
  })
})

test('pairTracks falls back one disc each way and reports the shift', () => {
  const release = [mbTrack(1, 3, 'x')]
  assert.deepEqual(pairs(release, [localTrack(0, 3)]), { 3: ['x', 1] })
  assert.deepEqual(pairs(release, [localTrack(2, 3)]), { 203: ['x', -1] })
})

test('pairTracks leaves out a track that no disc within one has', () => {
  assert.deepEqual(pairs([mbTrack(1, 3, 'x')], [localTrack(4, 3), localTrack(1, 9)]), {})
})

/** A local track with no number: every one of them is "disc 1, track 0". */
const unnumbered = (id: number, title: string, disc = 1): ReturnType<typeof localTrack> => ({
  ...localTrack(disc, 0, title),
  id
})

test('an unnumbered track is paired by its exact title', () => {
  const release = [mbTrack(1, 1, 'One'), mbTrack(1, 2, 'Two'), mbTrack(2, 1, 'Three')]
  const locals = [unnumbered(7, 'Two'), unnumbered(8, 'One'), unnumbered(9, 'Three')]
  // The title is the evidence here, so another disc is no sign of a wrong pair.
  assert.deepEqual(pairs(release, locals), { 7: ['Two', 0], 8: ['One', 0], 9: ['Three', 0] })
  assert.deepEqual(pairs(release, [unnumbered(7, 'two')]), {})
})

test('a title that either side has twice pairs nothing', () => {
  const twice = [mbTrack(1, 1, 'Intro'), mbTrack(2, 1, 'Intro')]
  assert.deepEqual(pairs(twice, [unnumbered(7, 'Intro')]), {})
  const once = [mbTrack(1, 1, 'Intro')]
  assert.deepEqual(pairs(once, [unnumbered(7, 'Intro'), unnumbered(8, 'Intro')]), {})
  // A numbered track with the same title counts too.
  assert.deepEqual(pairs(once, [unnumbered(7, 'Intro'), localTrack(1, 5, 'Intro')]), {})
  assert.deepEqual(pairs([mbTrack(1, 1, '')], [unnumbered(7, '')]), {})
})

test('a title match never takes an MB track that a number already has', () => {
  const release = [mbTrack(1, 1, 'One')]
  assert.deepEqual(pairs(release, [localTrack(1, 1, 'Something'), unnumbered(7, 'One')]), {
    101: ['One', 0]
  })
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

test('a track title defaults to local where MB has none', () => {
  const release = { tracks: [mbTrack(1, 1, '')] }
  assert.deepEqual(defaultTrackChoices(release, [localTrack(1, 1, 'Kept')]).tracks, {
    101: 'local'
  })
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

test('differing titles default to mb, and unmatched tracks have no choice', () => {
  const release = { tracks: [mbTrack(1, 1, 'Same'), mbTrack(1, 2, 'New')] }
  const locals = [localTrack(1, 1, 'Same'), localTrack(1, 2, 'Old'), localTrack(1, 3, 'Orphan')]
  assert.deepEqual(defaultTrackChoices(release, locals).tracks, { 101: 'local', 102: 'mb' })
})

test('an artist has a choice only where it differs, and it is always mb', () => {
  const release = {
    tracks: [mbTrack(1, 1, 'a', 'X'), mbTrack(1, 2, 'b', 'Y'), mbTrack(1, 3, 'c', '')]
  }
  const locals = [
    localTrack(1, 1, 'a', 'X'),
    localTrack(1, 2, 'b', 'Z'),
    localTrack(1, 3, 'c', 'Q'),
    localTrack(1, 4, 'd', 'Q')
  ]
  assert.deepEqual(defaultTrackChoices(release, locals).trackArtists, { 102: 'mb' })
})

test('numbers have a choice only where they differ, and a shifted disc stays local', () => {
  const release = {
    tracks: [mbTrack(1, 1, 'One'), mbTrack(2, 4, 'Four'), mbTrack(1, 3, 'x'), mbTrack(2, 9, 'Nine')]
  }
  const locals = [localTrack(1, 1, 'One'), localTrack(1, 4, 'Four'), localTrack(0, 3, 'x')]
  const got = defaultTrackChoices(release, [...locals, unnumbered(7, 'Nine')])
  // 104: the number matched on another disc, which may be another track. 3: no
  // disc to disagree with. 7: paired by its title.
  assert.deepEqual(got.trackDiscs, { 104: 'local', 3: 'mb', 7: 'mb' })
  assert.deepEqual(got.trackNumbers, { 7: 'mb' })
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
