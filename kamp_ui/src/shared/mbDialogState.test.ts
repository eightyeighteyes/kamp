import { test } from 'node:test'
import assert from 'node:assert/strict'
import {
  applyAll,
  buildRows,
  bulkState,
  choiceOf,
  countDiffering,
  dialogKeyAction,
  differLabel,
  moreExpanded,
  moreFieldsSummary,
  trackCountMismatch,
  trapFocus,
  visibleMoreRows,
  visibleTrackRows
} from './mbDialogState.ts'
import type { DialogRow, DialogSelection } from './mbDialogState.ts'

// The harness fixture's shape (KAMP-844): five local tracks on disc 1, one of
// them dated 2023; MB has track 1 the same, 2-3 renamed, track 4 on disc 2
// and no track 5.
const local = (
  n: number,
  over: Partial<ReturnType<typeof base>> = {}
): ReturnType<typeof base> => ({
  ...base(n),
  ...over
})
function base(n: number): {
  id: number
  disc_number: number
  track_number: number
  title: string
  artist: string
  album: string
  album_artist: string
  release_date: string
  label: string
} {
  return {
    id: n,
    disc_number: 1,
    track_number: n,
    title: `MBAlbum ${n}`,
    artist: 'Harness',
    album: 'MBAlbum',
    album_artist: 'Harness',
    release_date: '2024',
    label: ''
  }
}
const LOCALS = [local(1), local(2), local(3), local(4), local(5, { release_date: '2023' })]

const mbt = (
  disc: number,
  num: number,
  title: string,
  total: number,
  artist = ''
): {
  disc_number: number
  track_number: number
  title: string
  artist: string
  total_tracks: number
} => ({
  disc_number: disc,
  track_number: num,
  title,
  artist,
  total_tracks: total
})

const RELEASE = {
  title: 'MBAlbum',
  album_artist: 'Harness',
  release_date: '2024',
  label: 'Stub Label',
  release_group_mbid: 'rg-1',
  original_date: '1999-01-01',
  total_discs: 2,
  tracks: [
    mbt(1, 1, 'MBAlbum 1', 3),
    mbt(1, 2, 'Renamed Two', 3),
    mbt(1, 3, 'Renamed Three', 3, 'Guest'),
    mbt(2, 4, 'MBAlbum 4', 1)
  ]
}
const CANDIDATE = {
  title: 'MBAlbum',
  album_artist: 'Harness',
  release_date: '2024',
  label: 'Shallow Label',
  release_group_mbid: 'rg-1',
  is_current: false
}

const rows = buildRows({ localTracks: LOCALS, candidate: CANDIDATE, release: RELEASE })
const byId = (rs: DialogRow[], id: string): DialogRow => {
  const r = rs.find((x) => x.id === id)
  assert.ok(r, `no row ${id}`)
  return r
}

const emptySel = (): DialogSelection => ({ album: {}, tracks: {}, trackArtists: {} })

test('album rows compare the hydrated release, not the shallow candidate', () => {
  assert.equal(byId(rows.album, 'album:label').mb, 'Stub Label')
  const pre = buildRows({ localTracks: LOCALS, candidate: CANDIDATE })
  assert.equal(byId(pre.album, 'album:label').mb, 'Shallow Label')
  assert.deepEqual(pre.tracks, [])
})

test('a split release date reads "differs across tracks" with a breakdown and is applicable', () => {
  const date = byId(rows.album, 'album:release_date')
  assert.equal(date.local, 'differs across tracks')
  assert.equal(date.differs, true)
  assert.equal(date.applicable, true)
  assert.deepEqual(date.breakdown, [
    { value: '2024', count: 4 },
    { value: '2023', count: 1 }
  ])
})

test('agreeing album rows are not applicable; differing ones with an MB value are', () => {
  assert.equal(byId(rows.album, 'album:title').applicable, false)
  assert.equal(byId(rows.album, 'album:label').applicable, true)
})

test('a row whose MB value is empty is not applicable, even though it differs', () => {
  const r = buildRows({
    localTracks: [local(1, { label: 'Mine' })],
    candidate: { ...CANDIDATE, label: '' }
  })
  const label = byId(r.album, 'album:label')
  assert.equal(label.differs, true)
  assert.equal(label.applicable, false)
  const t = buildRows({
    localTracks: [local(1)],
    candidate: CANDIDATE,
    release: { ...RELEASE, tracks: [mbt(1, 1, '', 1)] }
  })
  assert.equal(byId(t.tracks, 'track:1:title').applicable, false)
})

test('track rows: renamed titles and the guest artist are applicable, the same title is not', () => {
  assert.equal(byId(rows.tracks, 'track:1:title').applicable, false)
  assert.equal(byId(rows.tracks, 'track:2:title').applicable, true)
  assert.equal(byId(rows.tracks, 'track:3:title').applicable, true)
  const artist = byId(rows.tracks, 'track:3:artist')
  assert.equal(artist.kind, 'sub')
  assert.equal(artist.applicable, true)
  assert.equal(
    rows.tracks.some((r) => r.id === 'track:1:artist'),
    false
  )
})

test('an unmatched track is a row of its own, never counted', () => {
  const u = byId(rows.tracks, 'track:5:unmatched')
  assert.equal(u.kind, 'unmatched')
  assert.equal(u.applicable, false)
  assert.equal(u.sel, undefined)
})

test('the disc shift of track 4 is a loud, read-only More row; matching numbers are not', () => {
  const shift = byId(rows.moreTracks, 'more:4:disc')
  assert.equal(shift.loud, true)
  assert.equal(shift.differs, true)
  assert.equal(shift.applicable, false)
  assert.equal(shift.sel, undefined)
  assert.equal(byId(rows.moreTracks, 'more:1:disc').differs, false)
})

test('a disc shift from an unset local disc (0) differs but is not loud', () => {
  const r = buildRows({
    localTracks: [local(1, { disc_number: 0 })],
    candidate: CANDIDATE,
    release: { ...RELEASE, total_discs: 1, tracks: [mbt(1, 1, 'MBAlbum 1', 1)] }
  })
  const d = byId(r.moreTracks, 'more:1:disc')
  assert.equal(d.differs, true)
  assert.equal(d.loud, false)
})

test('per-disc totals compare the library count with MusicBrainz', () => {
  const d1 = byId(rows.moreTracks, 'more:disc1:total')
  assert.equal(d1.local, '5 in library')
  assert.equal(d1.mb, '3')
  assert.equal(d1.differs, true)
  const d2 = byId(rows.moreTracks, 'more:disc2:total')
  assert.equal(d2.local, '0 in library')
  assert.equal(d2.differs, true)
})

test('album More rows: disc count differs, original date and release group are MB-only info', () => {
  const discs = byId(rows.moreAlbum, 'more:album:discs')
  assert.equal(discs.local, '1 in library')
  assert.equal(discs.mb, '2')
  assert.equal(discs.differs, true)
  const orig = byId(rows.moreAlbum, 'more:album:original_date')
  assert.equal(orig.local, 'not stored')
  assert.equal(orig.differs, false)
  assert.equal(orig.info, true)
  const rg = byId(rows.moreAlbum, 'more:album:release_group')
  assert.equal(rg.info, true)
  assert.equal(rg.differs, false)
})

test('release group compares with the current release when there is one', () => {
  const r = buildRows({
    localTracks: LOCALS,
    candidate: CANDIDATE,
    release: RELEASE,
    currentReleaseGroup: 'rg-old'
  })
  const rg = byId(r.moreAlbum, 'more:album:release_group')
  assert.equal(rg.local, 'rg-old')
  assert.equal(rg.differs, true)
  assert.equal(rg.info, false)
})

test('every More row is read-only', () => {
  for (const r of [...rows.moreAlbum, ...rows.moreTracks]) {
    assert.equal(r.applicable, false, r.id)
    assert.equal(r.sel, undefined, r.id)
  }
})

test('countDiffering counts applicable rows only', () => {
  // album: date, label; tracks: 2, 3 titles and 3's artist.
  assert.equal(countDiffering([...rows.album, ...rows.tracks]), 5)
  assert.equal(countDiffering(rows.album), 2)
  assert.equal(countDiffering([...rows.moreAlbum, ...rows.moreTracks]), 0)
})

test('bulkState: none, all mb, all local, mixed', () => {
  const all = [...rows.album, ...rows.tracks]
  assert.equal(
    bulkState(
      rows.album.filter((r) => !r.applicable),
      emptySel()
    ),
    'none'
  )
  assert.equal(bulkState(all, applyAll(all, emptySel(), 'mb')), 'mb')
  assert.equal(bulkState(all, emptySel()), 'local')
  const mixed = applyAll(all, emptySel(), 'mb')
  mixed.tracks['1-2'] = 'local'
  assert.equal(bulkState(all, mixed), 'mixed')
})

test('applyAll sets every applicable row and touches nothing else', () => {
  const all = [...rows.album, ...rows.tracks]
  const sel = emptySel()
  sel.album.title = 'local'
  sel.tracks['1-1'] = 'local'
  const next = applyAll(all, sel, 'mb')
  assert.notEqual(next, sel)
  assert.deepEqual(next.album, { title: 'local', release_date: 'mb', label: 'mb' })
  assert.deepEqual(next.tracks, { '1-1': 'local', '1-2': 'mb', '1-3': 'mb' })
  assert.deepEqual(next.trackArtists, { '1-3': 'mb' })
  // The input is not mutated.
  assert.deepEqual(sel.tracks, { '1-1': 'local' })
})

test('a section-scoped applyAll leaves the other section alone', () => {
  const start = applyAll([...rows.album, ...rows.tracks], emptySel(), 'local')
  const next = applyAll(rows.tracks, start, 'mb')
  assert.deepEqual(next.album, start.album)
  assert.equal(choiceOf(byId(rows.tracks, 'track:2:title'), next), 'mb')
  assert.equal(choiceOf(byId(rows.album, 'album:label'), next), 'local')
})

test('choiceOf defaults to local, and a read-only row is always local', () => {
  assert.equal(choiceOf(byId(rows.tracks, 'track:2:title'), emptySel()), 'local')
  assert.equal(choiceOf(byId(rows.moreTracks, 'more:4:disc'), emptySel()), 'local')
})

test('diffs-only hides agreeing tracks and counts them; unmatched stays shown', () => {
  const on = visibleTrackRows(rows.tracks, true)
  // Tracks 1 and 4 agree on their titles (4's disc shift is a More row).
  assert.equal(on.hiddenTracks, 2)
  assert.ok(on.rows.some((r) => r.id === 'track:5:unmatched'))
  assert.ok(!on.rows.some((r) => r.id === 'track:1:title'))
  const off = visibleTrackRows(rows.tracks, false)
  assert.equal(off.hiddenTracks, 0)
  assert.equal(off.rows.length, rows.tracks.length)
})

test('track 4 agrees on its title, so diffs-only hides it with track 1', () => {
  const on = visibleTrackRows(rows.tracks, true)
  assert.ok(!on.rows.some((r) => r.id === 'track:4:title'))
})

test('More rows: agreeing hidden under diffs-only, loud and info always shown', () => {
  const shown = visibleMoreRows([...rows.moreAlbum, ...rows.moreTracks], true).map((r) => r.id)
  assert.ok(shown.includes('more:4:disc'))
  assert.ok(shown.includes('more:album:original_date'))
  assert.ok(!shown.includes('more:1:disc'))
  assert.equal(visibleMoreRows(rows.moreTracks, false).length, rows.moreTracks.length)
})

test('moreFieldsSummary counts differing rows and drives the auto-expand', () => {
  const s = moreFieldsSummary(rows.moreTracks)
  assert.equal(s.differs, 3) // track 4's disc, disc 1 total, disc 2 total
  assert.equal(moreExpanded(null, s), true)
  assert.equal(moreExpanded(false, s), false)
  assert.equal(moreExpanded(null, moreFieldsSummary([])), false)
})

test('trackCountMismatch', () => {
  assert.deepEqual(trackCountMismatch(LOCALS, RELEASE), { local: 5, mb: 4 })
  assert.equal(trackCountMismatch(LOCALS.slice(0, 4), RELEASE), null)
  assert.equal(trackCountMismatch(LOCALS, undefined), null)
})

test('differLabel says loading until the release is hydrated', () => {
  assert.equal(differLabel(5, true), '5 differ')
  assert.equal(differLabel(0, false), 'Loading…')
})

const ctx = { onContainer: false, applyEnabled: true, bulkEnabled: true, index: 0, count: 2 }

test('dialogKeyAction: arrows switch candidates and clamp at the ends', () => {
  assert.equal(dialogKeyAction({ key: 'ArrowRight' }, ctx), 'next')
  assert.equal(dialogKeyAction({ key: 'ArrowLeft' }, ctx), null)
  assert.equal(dialogKeyAction({ key: 'ArrowLeft' }, { ...ctx, index: 1 }), 'prev')
  assert.equal(dialogKeyAction({ key: 'ArrowRight' }, { ...ctx, index: 1 }), null)
})

test('dialogKeyAction: A is all MusicBrainz, L all local, M nothing (Mixed is read-only)', () => {
  assert.equal(dialogKeyAction({ key: 'a' }, ctx), 'all-mb')
  assert.equal(dialogKeyAction({ key: 'L' }, ctx), 'all-local')
  assert.equal(dialogKeyAction({ key: 'm' }, ctx), null)
})

test('dialogKeyAction: bulk keys do nothing before hydration', () => {
  assert.equal(dialogKeyAction({ key: 'a' }, { ...ctx, bulkEnabled: false }), null)
  assert.equal(dialogKeyAction({ key: 'l' }, { ...ctx, bulkEnabled: false }), null)
})

test('dialogKeyAction: modifiers are left alone (Cmd+A, Ctrl+L)', () => {
  assert.equal(dialogKeyAction({ key: 'a', metaKey: true }, ctx), null)
  assert.equal(dialogKeyAction({ key: 'l', ctrlKey: true }, ctx), null)
  assert.equal(dialogKeyAction({ key: 'ArrowRight', altKey: true }, ctx), null)
})

test('dialogKeyAction: Enter applies only from the dialog itself, and only when Apply is enabled', () => {
  assert.equal(dialogKeyAction({ key: 'Enter' }, ctx), null) // a focused control activates itself
  assert.equal(dialogKeyAction({ key: 'Enter' }, { ...ctx, onContainer: true }), 'apply')
  assert.equal(
    dialogKeyAction({ key: 'Enter' }, { ...ctx, onContainer: true, applyEnabled: false }),
    null
  )
})

test('dialogKeyAction: Escape closes; Space, Q, C and ? are no actions (the dialog only stops them)', () => {
  assert.equal(dialogKeyAction({ key: 'Escape' }, ctx), 'close')
  for (const key of [' ', 'q', 'c', '?', 'Tab'])
    assert.equal(dialogKeyAction({ key }, ctx), null, key)
})

test('trapFocus wraps at both ends and leaves the middle to the browser', () => {
  assert.equal(trapFocus(4, 5, false), 0)
  assert.equal(trapFocus(0, 5, true), 4)
  assert.equal(trapFocus(-1, 5, true), 4) // from the dialog container
  assert.equal(trapFocus(-1, 5, false), 0)
  assert.equal(trapFocus(2, 5, false), null)
  assert.equal(trapFocus(2, 5, true), null)
  assert.equal(trapFocus(-1, 0, false), null)
})
