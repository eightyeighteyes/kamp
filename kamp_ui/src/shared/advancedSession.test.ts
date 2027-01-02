import { test } from 'node:test'
import assert from 'node:assert/strict'
import { CLOSED_ADVANCED, createAdvancedSession } from './advancedSession.ts'
import type { AdvancedSession, AdvancedState } from './advancedSession.ts'
import { isDirty, rowMessage } from './advancedEdit.ts'
import type { BatchEdit, BatchReply, GridTrack } from './advancedEdit.ts'

const ALBUM = { album_artist: 'Artist', album: 'Album', track_id: null }

const track = (id: number, over: Partial<GridTrack> = {}): GridTrack => ({
  id,
  title: `Song ${id}`,
  artist: 'Artist',
  track_number: id,
  disc_number: 1,
  sources: [{ kind: 'file', uri: `/music/${id}.mp3` }],
  file_version: `v${id}`,
  track_total: null,
  disc_total: null,
  pending_title: null,
  mb_recording_id: '',
  release_date: '',
  original_date: '',
  mb_release_id: '',
  mb_release_group_id: '',
  mb_artist_ids: '',
  compilation: false,
  sort_artist: '',
  sort_album_artist: '',
  sort_album: '',
  sort_title: '',
  composer: '',
  isrc: '',
  catalog_number: '',
  ...over
})

const written = (t: GridTrack): BatchReply => ({
  summary: '1 of 1 written',
  deferred: 0,
  results: [
    {
      track_id: t.id,
      status: 'written',
      written_fields: ['track_number'],
      reason: null,
      field: null,
      message: null,
      track: t
    }
  ]
})

type Held<T> = { resolve: (v: T) => void; reject: (e: Error) => void }

/** A session over requests the test answers by hand, in any order. */
function setup(): {
  session: AdvancedSession
  state: () => AdvancedState
  reads: Held<GridTrack[]>[]
  saves: (Held<BatchReply> & { edits: BatchEdit[] })[]
  told: string[]
  saved: (BatchReply | null)[]
} {
  let state: AdvancedState = CLOSED_ADVANCED
  const reads: Held<GridTrack[]>[] = []
  const saves: (Held<BatchReply> & { edits: BatchEdit[] })[] = []
  const told: string[] = []
  const saved: (BatchReply | null)[] = []
  const session = createAdvancedSession({
    get: () => state,
    set: (change) => {
      state = { ...state, ...change(state) }
    },
    api: {
      getTracks: () => new Promise((resolve, reject) => reads.push({ resolve, reject })),
      batchTags: (edits) => new Promise((resolve, reject) => saves.push({ resolve, reject, edits }))
    },
    tell: (text) => told.push(text),
    onSaved: (reply) => saved.push(reply)
  })
  return { session, state: () => state, reads, saves, told, saved }
}
const settle = (): Promise<void> => new Promise((r) => setImmediate(r))

async function opened(tracks = [track(1), track(2)]): Promise<ReturnType<typeof setup>> {
  const s = setup()
  void s.session.open(ALBUM)
  s.reads[0].resolve(tracks)
  await settle()
  return s
}

test('it opens with the album’s tracks, and closes without asking when nothing is pending', async () => {
  const s = setup()
  void s.session.open(ALBUM)
  assert.deepEqual(s.state().album, ALBUM)
  assert.equal(s.state().draft, null)
  s.reads[0].resolve([track(1)])
  await settle()
  assert.equal(s.state().draft?.rows.length, 1)
  s.session.close()
  assert.equal(s.state().album, null)
  assert.equal(s.state().asking, false)
})

test('a failed first read closes it again and says so', async () => {
  const s = setup()
  void s.session.open(ALBUM)
  s.reads[0].reject(new Error('down'))
  await settle()
  assert.equal(s.state().album, null)
  assert.equal(s.told.length, 1)
})

test('with edits pending, leaving asks; keeping them runs nothing', async () => {
  const s = await opened()
  s.session.stage(1, 'track_number', '7')
  const ran: string[] = []
  s.session.guard(() => ran.push('album'))
  s.session.guard(() => ran.push('artist'))
  assert.equal(s.state().asking, true)
  assert.equal(ran.length, 0)
  s.session.keep()
  assert.equal(s.state().asking, false)
  assert.ok(s.state().draft && isDirty(s.state().draft!))
  s.session.guard(() => ran.push('later'))
  s.session.discard()
  assert.deepEqual(ran, ['later'])
})

// The breadcrumb and Needs Review's Edit make two calls in a row.
test('Discard runs everything that waited, in order, on a clean session', async () => {
  const s = await opened()
  s.session.stage(1, 'track_number', '7')
  const ran: [string, boolean][] = []
  s.session.guard(() => ran.push(['album', s.state().draft !== null]))
  s.session.guard(() => ran.push(['artist', s.state().draft !== null]))
  s.session.discard()
  assert.deepEqual(ran, [
    ['album', false],
    ['artist', false]
  ])
  assert.equal(s.state().asking, false)
})

test('with nothing pending, leaving runs at once', async () => {
  const s = await opened()
  let ran = 0
  s.session.guard(() => ran++)
  assert.equal(ran, 1)
  assert.equal(s.state().album, null)
  assert.equal(s.state().asking, false)
})

test('a save sends one request, tells the app, and reads the rows again', async () => {
  const s = await opened()
  s.session.stage(1, 'track_number', '7')
  void s.session.save()
  void s.session.save()
  assert.equal(s.saves.length, 1)
  assert.equal(s.state().draft?.saving, true)
  // Nothing can be staged into a request that has gone.
  s.session.stage(2, 'track_number', '8')
  const now = track(1, { track_number: 7, file_version: 'v1b' })
  s.saves[0].resolve(written(now))
  await settle()
  assert.equal(s.state().draft && isDirty(s.state().draft!), false)
  assert.equal(s.saved.length, 1)
  assert.equal(s.reads.length, 2)
})

test('the change notice that overtakes the reply does not clear the edits', async () => {
  const s = await opened()
  s.session.stage(1, 'track_number', '7')
  void s.session.save()
  void s.session.reload()
  const now = track(1, { track_number: 7, file_version: 'v1b' })
  s.reads[1].resolve([now, track(2)])
  await settle()
  assert.ok(s.state().draft && isDirty(s.state().draft!))
  s.saves[0].resolve(written(now))
  await settle()
  assert.equal(s.state().draft && isDirty(s.state().draft!), false)
})

test('a read asked for before the reply can’t put the old version back', async () => {
  const s = await opened()
  s.session.stage(1, 'track_number', '7')
  void s.session.save()
  void s.session.reload()
  s.saves[0].resolve(written(track(1, { track_number: 7, file_version: 'v1b' })))
  await settle()
  s.reads[1].resolve([track(1), track(2)])
  await settle()
  assert.equal(s.state().draft?.rows.find((r) => r.id === 1)?.version, 'v1b')
})

test('a request that failed reads the files again, and a write that landed is done', async () => {
  const s = await opened()
  s.session.stage(1, 'track_number', '7')
  s.session.stage(2, 'track_number', '8')
  void s.session.save()
  s.saves[0].reject(new Error('down'))
  await settle()
  assert.ok(s.state().draft?.banner?.error)
  assert.deepEqual(s.saved, [null])
  s.reads[1].resolve([track(1, { track_number: 7, file_version: 'v1b' }), track(2)])
  await settle()
  const { draft } = s.state()
  assert.deepEqual(Object.keys(draft?.edits ?? {}), ['2'])
})

test('a reload keeps a pending row’s version until Kamp’s own write has moved it', async () => {
  const s = await opened()
  s.session.stage(1, 'track_number', '7')
  void s.session.reload()
  s.reads[1].resolve([track(1, { file_version: 'v1x' }), track(2)])
  await settle()
  assert.equal(s.state().draft?.rows[0].version, 'v1')
  s.session.release(1)
  void s.session.reload()
  s.reads[2].resolve([track(1, { file_version: 'v1y' }), track(2)])
  await settle()
  assert.equal(s.state().draft?.rows[0].version, 'v1y')
})

test('a save that leaves something pending leaves the question open', async () => {
  const s = await opened()
  s.session.stage(1, 'track_number', '7')
  void s.session.save()
  let left = 0
  s.session.guard(() => left++)
  assert.equal(s.state().asking, true)
  s.saves[0].resolve({
    summary: '0 of 1 written',
    deferred: 0,
    results: [
      {
        track_id: 1,
        status: 'failed',
        written_fields: [],
        reason: 'write_failed',
        field: null,
        message: 'The disk is full',
        track: track(1)
      }
    ]
  })
  await settle()
  assert.equal(left, 0)
  assert.equal(s.state().asking, true)
  assert.equal(rowMessage(s.state().draft!, 1), 'The disk is full')
})

test('a save that leaves nothing pending answers the question by itself', async () => {
  const s = await opened()
  s.session.stage(1, 'track_number', '7')
  void s.session.save()
  let left = 0
  s.session.guard(() => left++)
  s.saves[0].resolve(written(track(1, { track_number: 7, file_version: 'v1b' })))
  await settle()
  assert.equal(left, 1)
  assert.equal(s.state().asking, false)
})

test('a reply for a session that was left changes nothing in the next one', async () => {
  const s = await opened()
  s.session.stage(1, 'track_number', '7')
  void s.session.save()
  s.session.close()
  s.session.discard()
  assert.equal(s.state().album, null)
  void s.session.open({ ...ALBUM, album: 'Other' })
  s.reads[1].resolve([track(5)])
  await settle()
  s.saves[0].resolve(written(track(1)))
  await settle()
  assert.deepEqual(
    s.state().draft?.rows.map((r) => r.id),
    [5]
  )
  assert.equal(s.state().draft?.banner, null)
  // The files were written all the same, so the app still hears of it.
  assert.equal(s.saved.length, 1)
})

test('an album renamed under it is followed, edits and all', async () => {
  const s = await opened()
  s.session.stage(1, 'track_number', '7')
  s.session.follow({ ...ALBUM, album: 'New name' })
  assert.equal(s.state().album?.album, 'New name')
  assert.ok(s.state().draft && isDirty(s.state().draft!))
})

test('an album that reads back empty keeps the rows it has', async () => {
  const s = await opened()
  void s.session.reload()
  s.reads[1].resolve([])
  await settle()
  assert.equal(s.state().draft?.rows.length, 2)
})
