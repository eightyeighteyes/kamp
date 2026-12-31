import { test } from 'node:test'
import assert from 'node:assert/strict'
import {
  albumLabel,
  appliedRows,
  artistLabel,
  badgeText,
  candidateFacts,
  candidateIndex,
  candidateTitle,
  confidencePercent,
  detailRows,
  flattenGroups,
  keptSummary,
  matchingFields,
  optionLabel,
  reasonDetail,
  reviewPaneState,
  selectionAfter,
  stepSelection,
  failedTracks,
  unplacedTracks
} from './reviewView.ts'
import type {
  ReviewCandidate,
  ReviewItem,
  ReviewRow,
  ReviewTrack,
  ReviewTrackProposal
} from './reviewView.ts'

const row = (id: number, over: Partial<ReviewRow> = {}): ReviewRow => ({
  id,
  album_artist: 'Artist',
  album: `Album ${id}`,
  outcome: 'fix_and_flag',
  reasons: [{ code: 'low_confidence_match', text: 'Low-confidence match' }],
  primary_reason: 'low_confidence_match',
  confidence: 0.62,
  track_count: 4,
  differing_fields: 3,
  art_track_id: 11,
  status: 'open',
  resolution: null,
  dropped_reason: null,
  ...over
})

const track = (id: number, over: Partial<ReviewTrack> = {}): ReviewTrack => ({
  id,
  title: `Song ${id}`,
  artist: 'Artist',
  album_artist: 'Artist',
  album: 'Album',
  genre: '',
  label: '',
  release_date: '2001',
  mb_release_id: '',
  mb_recording_id: '',
  track_number: id,
  disc_number: 1,
  ...over
})

const proposed = (
  trackId: number,
  changes: Record<string, [string | number | null, string | number | null]> = {},
  over: Partial<ReviewTrackProposal> = {}
): ReviewTrackProposal => ({
  track_id: trackId,
  placed: true,
  changes: Object.entries(changes).map(([field, [current, next]]) => ({
    field,
    current,
    proposed: next
  })),
  kept: [],
  matches: [],
  ...over
})

const candidate = (mbid: string, over: Partial<ReviewCandidate> = {}): ReviewCandidate => ({
  mbid,
  title: 'Album',
  artist: 'Artist',
  track_count: 4,
  year: '2001',
  label: 'Label',
  country: 'GB',
  score: 40,
  evidence: 0.62,
  stored: true,
  ...over
})

const item = (over: Partial<ReviewItem> = {}): ReviewItem => ({
  ...row(1),
  tracks: [track(1), track(2), track(3), track(4)],
  candidates: [candidate('a')],
  selected_mbid: 'a',
  proposal: {
    release_mbid: 'a',
    token: 't',
    empty: false,
    tracks: [proposed(1), proposed(2), proposed(3), proposed(4)]
  },
  proposal_token: 't',
  changes: [],
  not_undoable: [],
  last_apply: null,
  last_undo: null,
  musicbrainz: { available: true, retry_after: 0 },
  ...over
})

const withTracks = (tracks: ReviewTrackProposal[], over: Partial<ReviewItem> = {}): ReviewItem =>
  item({ proposal: { release_mbid: 'a', token: 't', empty: false, tracks }, ...over })

// ---------------------------------------------------------------- the list

test('the visible order is the server order, group by group, never re-sorted', () => {
  const groups = [
    { reason: 'no_match_found', text: 'No match found', items: [row(9), row(2)] },
    { reason: 'year_conflict', text: 'Tracks disagree on year', items: [row(5)] }
  ]
  assert.deepEqual(
    flattenGroups(groups).map((r) => r.id),
    [9, 2, 5]
  )
})

test('next and previous stop at the ends of the list', () => {
  const ids = [9, 2, 5]
  assert.equal(stepSelection(ids, 9, 1), 2)
  assert.equal(stepSelection(ids, 5, 1), 5)
  assert.equal(stepSelection(ids, 9, -1), 9)
  assert.equal(stepSelection(ids, null, 1), 9)
  assert.equal(stepSelection([], null, 1), null)
})

test('the selection stays while its row is listed, wherever it moved to', () => {
  assert.equal(selectionAfter([1, 2, 3], [3, 2, 1], 2), 2)
})

test('a removed row hands the selection to the row that took its place', () => {
  assert.equal(selectionAfter([1, 2, 3], [1, 3], 2), 3)
  // The last row has no successor, so the one before it.
  assert.equal(selectionAfter([1, 2, 3], [1, 2], 3), 2)
  // Its neighbour left too.
  assert.equal(selectionAfter([1, 2, 3, 4], [1, 4], 2), 4)
})

test('nothing selected takes the first row, and an empty list selects nothing', () => {
  assert.equal(selectionAfter([], [7, 8], null), 7)
  assert.equal(selectionAfter([1, 2], [7, 8], 1), 7)
  assert.equal(selectionAfter([1], [], 1), null)
})

test('confidence rounds down, so 100% is only an exact match', () => {
  assert.equal(confidencePercent(0.999), 99)
  assert.equal(confidencePercent(1), 100)
  // 0.29 * 100 is 28.999999999999996 in floating point.
  assert.equal(confidencePercent(0.29), 29)
  assert.equal(confidencePercent(0), 0)
  assert.equal(confidencePercent(null), null)
})

test('a blank artist or album still has a readable name', () => {
  assert.equal(artistLabel({ album_artist: '  ' }), 'Unknown artist')
  assert.equal(albumLabel({ album: '' }), 'Untitled album')
  assert.equal(albumLabel({ album: 'Druqs' }), 'Druqs')
})

test('a row reads out its album, every reason, confidence and difference count', () => {
  const label = optionLabel(
    row(1, {
      album: '',
      reasons: [
        { code: 'no_match_found', text: 'No match found' },
        { code: 'year_conflict', text: 'Tracks disagree on year' }
      ],
      confidence: null,
      differing_fields: 1
    })
  )
  assert.equal(
    label,
    'Artist, Untitled album. No match found, Tracks disagree on year. No match to score. 1 field differs.'
  )
  assert.match(optionLabel(row(2, { differing_fields: 0 })), /Confidence 62%\. No fields differ\.$/)
})

test('the badge hides at zero and caps, so a big library cannot widen the tab', () => {
  assert.equal(badgeText(0), '')
  assert.equal(badgeText(7), '7')
  assert.equal(badgeText(999), '999')
  assert.equal(badgeText(1000), '999+')
})

test('the pane shows rows it already has over a failed refresh', () => {
  const base = { loaded: true, failed: false, rowCount: 2 }
  assert.equal(reviewPaneState(base), 'rows')
  assert.equal(reviewPaneState({ ...base, failed: true }), 'rows')
  assert.equal(reviewPaneState({ ...base, rowCount: 0 }), 'empty')
  assert.equal(reviewPaneState({ loaded: false, failed: true, rowCount: 0 }), 'failed')
  assert.equal(reviewPaneState({ loaded: false, failed: false, rowCount: 0 }), 'loading')
  // Loaded once, now failing with nothing to show: never "nothing to review".
  assert.equal(reviewPaneState({ loaded: true, failed: true, rowCount: 0 }), 'failed')
})

test('every known reason explains itself, and an unknown one adds nothing', () => {
  for (const code of [
    'no_track_numbers',
    'year_conflict',
    'low_confidence_match',
    'no_match_found',
    'several_close_matches',
    'missing_artist_or_album',
    'incomplete_tracklist',
    'unknown_tracks_present',
    'album_search_only',
    'lookup_failed',
    'lookup_refused',
    'user_edit_kept'
  ]) {
    assert.ok(reasonDetail(code).length > 20, code)
  }
  assert.equal(reasonDetail('something_newer'), '')
})

// ---------------------------------------------------------------- detail rows

test('a change every track shares is one album-wide row', () => {
  const rows = detailRows(
    withTracks([1, 2, 3, 4].map((id) => proposed(id, { release_date: ['2001', '1999-05-01'] })))
  )
  assert.equal(rows.length, 1)
  assert.equal(rows[0].label, 'Date')
  assert.equal(rows[0].current, '2001')
  assert.equal(rows[0].proposed, '1999-05-01')
  assert.equal(rows[0].scope, '')
})

test('a change on one track of four names the track, never reads as album-wide', () => {
  const rows = detailRows(
    withTracks([
      proposed(1),
      proposed(2),
      proposed(3, { release_date: ['2003', '2001'] }),
      proposed(4)
    ])
  )
  assert.equal(rows.length, 1)
  assert.equal(rows[0].scope, 'Track 3')
  assert.match(rows[0].a11yName, /Track 3/)
})

test('a change some tracks share says how many of how many', () => {
  const rows = detailRows(
    withTracks([
      proposed(1, { album: ['Albm', 'Album'] }),
      proposed(2, { album: ['Albm', 'Album'] }),
      proposed(3, { album: ['Albm', 'Album'] }),
      proposed(4)
    ])
  )
  assert.deepEqual(
    rows.map((r) => [r.label, r.scope]),
    [['Album', '3 of 4 tracks']]
  )
})

test('different values for one field are separate rows, in track order', () => {
  const rows = detailRows(
    withTracks([
      proposed(1),
      proposed(2, { title: ['Two', 'Second'] }),
      proposed(3, { title: ['Three', 'Third'] }),
      proposed(4)
    ])
  )
  assert.deepEqual(
    rows.map((r) => [r.scope, r.current, r.proposed]),
    [
      ['Track 2', 'Two', 'Second'],
      ['Track 3', 'Three', 'Third']
    ]
  )
})

test('tracks are listed in album order, whatever order they were indexed in', () => {
  // Ids follow the scan, which reads files in no particular order.
  const tracks = [
    track(1, { track_number: 0, title: 'Loose' }),
    track(2, { track_number: 3 }),
    track(3, { track_number: 1, disc_number: 2 }),
    track(4, { track_number: 2 })
  ]
  const changed = tracks.map((t) => proposed(t.id, { title: [`t${t.id}`, `T${t.id}`] }))
  const expected = ['Disc 1, track 2', 'Disc 1, track 3', 'Disc 2, track 1', '“Loose”']
  assert.deepEqual(
    detailRows(withTracks(changed, { tracks })).map((r) => r.scope),
    expected
  )
  const unplaced = changed.map((t) => ({ ...t, placed: false }))
  assert.deepEqual(unplacedTracks(withTracks(unplaced, { tracks })), expected)
})

test('on a multi-disc album a track is named with its disc', () => {
  const tracks = [track(1), track(2, { disc_number: 2, track_number: 1 })]
  const rows = detailRows(
    withTracks([proposed(1), proposed(2, { title: ['A', 'B'] })], { tracks, track_count: 2 })
  )
  assert.equal(rows[0].scope, 'Disc 2, track 1')
})

test('a track with no number is named by its title', () => {
  const tracks = [track(1), track(2, { track_number: 0, title: 'Loose' })]
  const rows = detailRows(
    withTracks([proposed(1), proposed(2, { artist: ['A', 'B'] })], { tracks, track_count: 2 })
  )
  assert.equal(rows[0].scope, '“Loose”')
})

test('the MusicBrainz IDs are one row and never a raw UUID', () => {
  const uuid = '11111111-1111-4111-8111-111111111111'
  const rows = detailRows(
    withTracks(
      [1, 2, 3, 4].map((id) =>
        proposed(id, { mb_release_id: ['', uuid], mb_recording_id: ['', `${uuid}${id}`] })
      )
    )
  )
  assert.equal(rows.length, 1)
  assert.equal(rows[0].label, 'MusicBrainz IDs')
  assert.equal(rows[0].current, '')
  assert.equal(rows[0].proposed, 'IDs for this release')
  assert.equal(rows[0].scope, '')
  assert.ok(!JSON.stringify(rows).includes(uuid))
})

test('IDs that replace others say so, and count only the tracks that change', () => {
  const rows = detailRows(
    withTracks([
      proposed(1, { mb_recording_id: ['old', 'new'] }),
      proposed(2, { mb_release_id: ['', 'new'] }),
      proposed(3),
      proposed(4)
    ])
  )
  assert.equal(rows[0].current, 'Other IDs')
  assert.equal(rows[0].scope, '2 of 4 tracks')
})

test('album fields come before track fields, IDs last', () => {
  const rows = detailRows(
    withTracks([
      proposed(1, {
        mb_release_id: ['', 'x'],
        title: ['a', 'b'],
        album: ['c', 'd'],
        track_number: [0, 1]
      })
    ])
  )
  assert.deepEqual(
    rows.map((r) => r.label),
    ['Album', 'Track number', 'Title', 'MusicBrainz IDs']
  )
})

test('a missing number is blank, not zero', () => {
  const rows = detailRows(withTracks([proposed(1, { track_number: [0, 1] })]))
  assert.equal(rows[0].current, '')
  assert.equal(rows[0].proposed, '1')
})

test('row ids are unique, so React and the harness can key on them', () => {
  const rows = detailRows(
    withTracks([
      proposed(1, { title: ['a', 'b'], artist: ['x', 'y'] }),
      proposed(2, { title: ['c', 'd'], artist: ['x', 'y'] })
    ])
  )
  assert.equal(new Set(rows.map((r) => r.id)).size, rows.length)
})

// ---------------------------------------------------------------- matching fields

test('a field that differs or was kept on any track does not count as matching', () => {
  const fields = matchingFields(
    withTracks([
      proposed(1, { title: ['a', 'b'] }, { matches: ['album', 'release_date'] }),
      proposed(2, {}, { matches: ['title', 'album', 'artist'], kept: ['release_date'] })
    ])
  )
  assert.deepEqual(
    fields.map((f) => f.label),
    ['Album', 'Artist']
  )
})

test('matching IDs count once, and not at all when either one differs', () => {
  const both = { matches: ['mb_release_id', 'mb_recording_id'] }
  assert.deepEqual(
    matchingFields(withTracks([proposed(1, {}, both)])).map((f) => [f.label, f.value]),
    [['MusicBrainz IDs', 'Same release']]
  )
  assert.deepEqual(
    matchingFields(
      withTracks([proposed(1, { mb_recording_id: ['', 'x'] }, { matches: ['mb_release_id'] })])
    ),
    []
  )
})

test('a matching field shows its value, or that it varies by track', () => {
  const fields = matchingFields(
    withTracks([
      proposed(1, {}, { matches: ['album', 'title'] }),
      proposed(2, {}, { matches: ['album', 'title'] })
    ])
  )
  assert.deepEqual(
    fields.map((f) => [f.label, f.value]),
    [
      ['Album', 'Album'],
      ['Title', 'varies by track']
    ]
  )
})

// ---------------------------------------------------------------- the rest of the detail

test('kept edits name the field and how many tracks', () => {
  assert.deepEqual(
    keptSummary(
      withTracks([
        proposed(1, {}, { kept: ['title', 'mb_release_id', 'mb_recording_id'] }),
        proposed(2, {}, { kept: ['title'] }),
        proposed(3),
        proposed(4)
      ])
    ),
    ['Title (2 of 4 tracks)', 'MusicBrainz IDs (1 of 4 tracks)']
  )
  assert.deepEqual(
    keptSummary(withTracks([1, 2, 3, 4].map((id) => proposed(id, {}, { kept: ['album'] })))),
    ['Album']
  )
})

test('tracks with no place on the release are listed only when there is a release', () => {
  const tracks = [proposed(1), proposed(2, {}, { placed: false }), proposed(3), proposed(4)]
  assert.deepEqual(unplacedTracks(withTracks(tracks)), ['Track 2'])
  const none = item({
    selected_mbid: '',
    proposal: { release_mbid: '', token: 't', empty: true, tracks }
  })
  assert.deepEqual(unplacedTracks(none), [])
})

test('what Kamp changed uses the same grouping, without undone changes', () => {
  const change = (
    id: number,
    field: string,
    undoable = true
  ): {
    track_id: number
    field: string
    previous: string
    new: string
    undoable: boolean
  } => ({ track_id: id, field, previous: '2003', new: '2001', undoable })
  const rows = appliedRows(
    item({
      changes: [
        change(1, 'release_date'),
        change(2, 'release_date'),
        change(3, 'release_date'),
        change(4, 'release_date'),
        change(4, 'title', false)
      ]
    })
  )
  assert.deepEqual(
    rows.map((r) => [r.label, r.scope, r.current, r.proposed]),
    [['Date', '', '2003', '2001']]
  )
})

// ---------------------------------------------------------------- candidates

test('a candidate names itself, and an unloaded one says what it is', () => {
  assert.equal(candidateTitle(candidate('a')), 'Album')
  assert.equal(candidateTitle(candidate('b', { title: '' })), 'Another close match')
})

test('a candidate lists only the facts it has', () => {
  assert.deepEqual(candidateFacts(candidate('a')), ['2001', 'GB', 'Label', '4 tracks'])
  assert.deepEqual(
    candidateFacts(candidate('b', { year: '', country: '', label: '', track_count: 1 })),
    ['1 track']
  )
  assert.deepEqual(
    candidateFacts(candidate('c', { year: '', country: '', label: '', track_count: 0 })),
    []
  )
})

test('the viewed candidate is the one the shown difference belongs to', () => {
  const two = item({ candidates: [candidate('a'), candidate('b')], selected_mbid: 'b' })
  assert.equal(candidateIndex(two), 1)
  assert.equal(candidateIndex(item({ selected_mbid: '' })), -1)
})

test('the tracks an accept could not write are named in album order, with the count tried', () => {
  const result = (track_id: number, status: string, message = ''): object => ({
    track_id,
    status,
    message
  })
  const partial = item({
    tracks: [track(9, { track_number: 1 }), track(2), track(3, { track_number: 3 })],
    last_apply: [
      result(3, 'failed', 'Writing the file failed.'),
      result(2, 'written'),
      result(9, 'failed', 'The file is gone.')
    ] as ReviewItem['last_apply']
  })
  assert.deepEqual(failedTracks(partial), {
    total: 3,
    failed: [
      { id: 9, name: 'Track 1', message: 'The file is gone.' },
      { id: 3, name: 'Track 3', message: 'Writing the file failed.' }
    ]
  })
  assert.deepEqual(failedTracks(item()), { total: 0, failed: [] })
})
