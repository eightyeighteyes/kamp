import { test } from 'node:test'
import assert from 'node:assert/strict'
import {
  EMPTY_ENTRY,
  canPick,
  landChanged,
  landFailure,
  landItem,
  landPartial,
  landPick,
  landProblem,
  landRefusal,
  refreshPlan,
  retryPlan,
  startAccept,
  startGet,
  startPick
} from './reviewEntry.ts'
import type { ReviewEntry } from './reviewEntry.ts'
import type { ReviewCandidate, ReviewItem } from './reviewView.ts'

const candidate = (mbid: string, stored = true): ReviewCandidate => ({
  mbid,
  title: mbid,
  artist: '',
  track_count: 1,
  year: '',
  label: '',
  country: '',
  score: null,
  evidence: null,
  stored
})

const item = (selected: string, over: Partial<ReviewItem> = {}): ReviewItem => ({
  id: 1,
  album_artist: 'A',
  album: 'B',
  outcome: 'hold',
  reasons: [
    { code: 'low_confidence_match', text: 'Low-confidence match' },
    { code: 'year_conflict', text: 'Tracks disagree on year' }
  ],
  primary_reason: 'low_confidence_match',
  confidence: 0.5,
  track_count: 1,
  differing_fields: 1,
  art_track_id: 1,
  status: 'open',
  resolution: null,
  dropped_reason: null,
  tracks: [
    {
      id: 1,
      title: 'T',
      artist: '',
      album_artist: '',
      album: '',
      genre: '',
      label: '',
      release_date: '',
      mb_release_id: '',
      mb_recording_id: '',
      track_number: 1,
      disc_number: 1
    }
  ],
  candidates: [candidate('a'), candidate('b'), candidate('c', false)],
  selected_mbid: selected,
  proposal: { release_mbid: selected, token: selected, empty: false, tracks: [] },
  proposal_token: selected,
  changes: [],
  not_undoable: [],
  last_apply: null,
  last_undo: null,
  musicbrainz: { available: true, retry_after: 0 },
  ...over
})

const loaded = (): ReviewEntry => landItem(startGet(EMPTY_ENTRY, 1), 1, item('a'), 100)
const pickedStored = (): ReviewEntry => landPick(startPick(loaded(), 2, 'b'), 2, item('b'), 101)
const pickedFetched = (): ReviewEntry => landPick(startPick(loaded(), 2, 'c'), 2, item('c'), 101)

test('a first load shows the default release and no pick', () => {
  const e = loaded()
  assert.equal(e.item?.selected_mbid, 'a')
  assert.equal(e.picked, null)
  assert.equal(e.loading, false)
  assert.deepEqual(refreshPlan(e), { kind: 'get' })
})

test('a late reply for an earlier request on the same review is ignored', () => {
  // GET sent, then a pick; the pick answers first and the GET must not undo it.
  const waiting = startPick(startGet(loaded(), 5), 6, 'b')
  const after = landItem(landPick(waiting, 6, item('b'), 102), 5, item('a'), 103)
  assert.equal(after.item?.selected_mbid, 'b')
  assert.equal(landRefusal(after, 5, 'c', { retryAfter: 60, item: null }, 104), after)
  assert.equal(landFailure(after, 5), after)
})

test('a refresh re-applies a stored pick, which needs no MusicBrainz request', () => {
  assert.deepEqual(refreshPlan(pickedStored()), { kind: 'pick', mbid: 'b' })
})

test('a refresh never starts a MusicBrainz fetch: an unstored pick is only re-read', () => {
  assert.deepEqual(refreshPlan(pickedFetched()), { kind: 'get' })
})

test('a re-read keeps an unstored pick on screen while the album is unchanged', () => {
  const e = landItem(
    startGet(pickedFetched(), 3),
    3,
    item('a', { musicbrainz: { available: false, retry_after: 30 } }),
    200
  )
  assert.equal(e.item?.selected_mbid, 'c')
  assert.equal(e.picked, 'c')
  // The cooldown the read reported still lands.
  assert.deepEqual(e.item?.musicbrainz, { available: false, retry_after: 30 })
  assert.equal(e.receivedAt, 200)
})

test('a re-read of a changed album drops an unstored pick and says so', () => {
  const fresh = item('a')
  fresh.tracks[0] = { ...fresh.tracks[0], title: 'Edited elsewhere' }
  const e = landItem(startGet(pickedFetched(), 3), 3, fresh, 200)
  assert.equal(e.item?.selected_mbid, 'a')
  assert.equal(e.picked, null)
  assert.match(e.note, /changed/)
})

test('a refresh during a pick waits for it instead of overtaking it', () => {
  const picking = startPick(loaded(), 2, 'b')
  assert.deepEqual(refreshPlan(picking), { kind: 'wait' })
})

test('a refused pick keeps the shown difference and changes only the MusicBrainz state', () => {
  const picking = startPick(loaded(), 2, 'c')
  assert.equal(picking.picking, 'c')
  // The 503 carries an item with no release: it must not blank the pane.
  const bare = item('', {
    candidates: [],
    reasons: [{ code: 'year_conflict', text: 'Tracks disagree on year' }],
    musicbrainz: { available: false, retry_after: 60 }
  })
  const e = landRefusal(picking, 2, 'c', { retryAfter: 60, item: bare }, 150)
  assert.equal(e.item?.selected_mbid, 'a')
  assert.equal(e.item?.proposal_token, 'a')
  assert.equal(e.item?.candidates.length, 3)
  assert.deepEqual(e.item?.musicbrainz, { available: false, retry_after: 60 })
  assert.deepEqual(
    e.item?.reasons.map((r) => r.code),
    ['year_conflict']
  )
  assert.equal(e.picking, null)
  assert.equal(e.picked, null)
  assert.equal(e.refused, 'c')
  assert.equal(e.receivedAt, 150)
})

test('retry asks again for the release MusicBrainz refused, else re-reads', () => {
  const refused = landRefusal(
    startPick(loaded(), 2, 'c'),
    2,
    'c',
    { retryAfter: 60, item: null },
    150
  )
  assert.deepEqual(retryPlan(refused), { kind: 'pick', mbid: 'c' })
  assert.deepEqual(retryPlan(loaded()), { kind: 'get' })
  // A refusal the user moved on from is not retried.
  const movedOn = landPick(startPick(refused, 3, 'b'), 3, item('b'), 160)
  assert.deepEqual(retryPlan(movedOn), { kind: 'pick', mbid: 'b' })
})

test('while MusicBrainz is limited only stored releases can be picked', () => {
  const limited = landRefusal(
    startPick(loaded(), 2, 'c'),
    2,
    'c',
    { retryAfter: 60, item: null },
    150
  )
  assert.equal(canPick(limited, candidate('b'), 59), true)
  assert.equal(canPick(limited, candidate('c', false), 59), false)
  // The cooldown ran out.
  assert.equal(canPick(limited, candidate('c', false), 0), true)
})

test('one MusicBrainz fetch at a time, and a stored pick is not blocked by it', () => {
  const picking = startPick(loaded(), 2, 'c')
  assert.equal(canPick(picking, candidate('d', false), 0), false)
  assert.equal(canPick(picking, candidate('b'), 0), true)
})

test('a failed re-read keeps what is shown; a failed first load shows the failure', () => {
  const kept = landFailure(startGet(loaded(), 4), 4)
  assert.equal(kept.item?.selected_mbid, 'a')
  assert.equal(kept.failed, true)
  const first = landFailure(startGet(EMPTY_ENTRY, 1), 1)
  assert.equal(first.item, null)
  assert.equal(first.failed, true)
  assert.equal(landItem(startGet(kept, 5), 5, item('a'), 1).failed, false)
})

// ---------------------------------------------------------------- accept (KAMP-847)

test('a read from before an accept can’t land over its reply', () => {
  const reading = startGet(loaded(), 5)
  const accepting = startAccept(reading, 6)
  assert.equal(accepting.loading, false)
  assert.equal(landItem(accepting, 5, item('b'), 300), accepting)
  assert.equal(landPartial(accepting, 6, item('b'), 300).item?.selected_mbid, 'b')
})

test('a partial accept shows the item it came back with, on the release that was written', () => {
  // The reply's default is the accepted release, a fetched one included, so
  // a retry sends that token and release and no other.
  const e = landPartial(startAccept(pickedFetched(), 6), 6, item('c'), 300)
  assert.equal(e.item?.selected_mbid, 'c')
  assert.equal(e.picked, null)
  assert.equal(e.problem, '')
  assert.deepEqual(refreshPlan(e), { kind: 'get' })
})

test('a refused proposal brings the new differences and says why, on the same release', () => {
  const accepting = startAccept(pickedStored(), 6)
  const e = landChanged(accepting, 6, item('b', { differing_fields: 3 }), 'Check them again.', 300)
  assert.equal(e.item?.differing_fields, 3)
  assert.equal(e.picked, 'b')
  assert.equal(e.problem, 'Check them again.')
  // The refresh that follows every library change must not wipe the reason.
  assert.equal(landItem(startGet(e, 7), 7, item('b'), 301).problem, 'Check them again.')
})

test('any other refusal keeps what is shown; the next try or pick clears it', () => {
  const e = landProblem(startAccept(loaded(), 6), 6, 'Scan, then try again.')
  assert.equal(e.item?.selected_mbid, 'a')
  assert.equal(e.problem, 'Scan, then try again.')
  assert.equal(startAccept(e, 7).problem, '')
  assert.equal(startPick(e, 7, 'b').problem, '')
})
