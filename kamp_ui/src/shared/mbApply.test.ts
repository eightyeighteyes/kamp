import { test } from 'node:test'
import assert from 'node:assert/strict'
import { applyRelease, buildBatch } from './mbApply.ts'
import type { ApplyApi, ApplyTrack, MBApply } from './mbApply.ts'
import type { Choice, MBTrackApply } from './mbCompare.ts'

const track = (id: number, over: Partial<ApplyTrack> = {}): ApplyTrack => ({
  id,
  title: `Song ${id}`,
  artist: 'Artist',
  track_number: id,
  disc_number: 1,
  sources: [{ kind: 'file', uri: `/music/${id}.mp3` }],
  file_version: `v${id}`,
  track_total: null,
  disc_total: null,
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

type MBTrack = MBApply['tracks'][number]['mb']
const mbTrack = (number: number, over: Partial<MBTrack> = {}): MBTrack => ({
  disc_number: 1,
  track_number: number,
  title: `Song ${number}`,
  artist: 'Artist',
  recording_mbid: '',
  ...over
})

const chosen = (
  localId: number,
  mb: MBTrack,
  over: Partial<Record<'title' | 'artist' | 'disc' | 'number', Choice>> = {}
): MBTrackApply<MBTrack> => ({
  localId,
  mb,
  title: 'local',
  artist: 'local',
  disc: 'local',
  number: 'local',
  ...over
})
const ALL = { title: 'mb', artist: 'mb', disc: 'mb', number: 'mb' } as const

// ---------------------------------------------------------------- the batch

test('the batch has the chosen fields that differ, with the version just read', () => {
  const mb = mbTrack(4, { disc_number: 2, title: 'New', artist: 'Guest' })
  const { edits, leftOut } = buildBatch(
    [chosen(1, mb, ALL), chosen(2, mbTrack(2), ALL), chosen(3, mbTrack(3, { title: 'Other' }))],
    [track(1), track(2), track(3)]
  )
  // 2 agrees, 3 keeps what it has.
  assert.deepEqual(edits, [
    {
      track_id: 1,
      file_version: 'v1',
      fields: { disc_number: 2, track_number: 4, title: 'New', artist: 'Guest' }
    }
  ])
  assert.deepEqual(leftOut, [])
})

test('an empty MusicBrainz value is never written', () => {
  const mb = mbTrack(0, { disc_number: 0, title: '', artist: '' })
  assert.deepEqual(buildBatch([chosen(1, mb, ALL)], [track(1)]).edits, [])
})

test('a number past the file’s own total is left out and named, the rest is written', () => {
  const mb = mbTrack(1, { disc_number: 2, title: 'New' })
  const { edits, leftOut } = buildBatch(
    [chosen(1, mb, ALL), chosen(2, mbTrack(9), { number: 'mb' })],
    [track(1, { disc_total: 1, track_total: 5 }), track(2, { disc_total: 1, track_total: 5 })]
  )
  assert.deepEqual(
    edits.map((e) => [e.track_id, e.fields]),
    [[1, { title: 'New' }]]
  )
  assert.deepEqual(leftOut, [
    { title: 'Song 1', why: 'disc 2, its file says 1 disc' },
    { title: 'Song 2', why: 'track 9, its file says 5 tracks' }
  ])
})

test('a title that waits for playback is the one compared', () => {
  const waiting = track(1, { pending_title: 'New' })
  const mb = mbTrack(1, { title: 'New' })
  assert.deepEqual(buildBatch([chosen(1, mb, ALL)], [waiting]).edits, [])
})

// ---------------------------------------------------------------- the sequence

const payload = (over: Partial<MBApply> = {}): MBApply => ({
  album: { title: 'local', album_artist: 'local', release_date: 'local', label: 'local' },
  tracks: [],
  release: {
    mbid: 'rel-1',
    title: 'New Album',
    album_artist: 'New Artist',
    release_date: '1999',
    label: 'New Label'
  },
  ...over
})
const ALBUM = { album_artist: 'Old Artist', album: 'Old Album', track_id: null }

/** Every call in order; *over* replaces one's answer. */
function recorder(over: Partial<ApplyApi> = {}): { api: ApplyApi; calls: unknown[][] } {
  const calls: unknown[][] = []
  const log =
    <A extends unknown[], R>(name: string, fn: (...args: A) => Promise<R>) =>
    (...args: A): Promise<R> => {
      calls.push([name, ...args])
      return fn(...args)
    }
  const api: ApplyApi = {
    patchMeta: log('meta', over.patchMeta ?? (async () => undefined)),
    rename: log('rename', over.rename ?? (async () => null)),
    getTracks: log('read', over.getTracks ?? (async () => [track(1), track(2)])),
    batchTags: log(
      'batch',
      over.batchTags ??
        (async (edits) => ({
          summary: `${edits.length} of ${edits.length} written`,
          deferred: 0,
          results: []
        }))
    ),
    setRecording: log('recording', over.setRecording ?? (async () => undefined))
  }
  return { api, calls }
}
const names = (calls: unknown[][]): unknown[] => calls.map((c) => c[0])

test('album fields, the rename, a fresh read under the new name, one batch, then recordings', async () => {
  const { api, calls } = recorder()
  const told = await applyRelease(
    ALBUM,
    payload({
      album: { title: 'mb', album_artist: 'mb', release_date: 'mb', label: 'mb' },
      tracks: [
        chosen(1, mbTrack(1, { title: 'A', recording_mbid: 'rec-1' }), ALL),
        chosen(2, mbTrack(2, { title: 'B' }), ALL)
      ]
    }),
    api
  )
  assert.equal(told, null)
  assert.deepEqual(names(calls), ['meta', 'rename', 'read', 'batch', 'recording'])
  assert.deepEqual(calls[0][2], {
    mb_release_id: 'rel-1',
    release_date: '1999',
    label: 'New Label'
  })
  assert.deepEqual(calls[1][2], { album: 'New Album', album_artist: 'New Artist' })
  assert.deepEqual(calls[2][1], { album_artist: 'New Artist', album: 'New Album', track_id: null })
  assert.equal((calls[3][1] as unknown[]).length, 2)
  assert.deepEqual(calls[4].slice(1), [1, 'rec-1'])
})

test('nothing chosen sends the release id and the recordings only', async () => {
  const { api, calls } = recorder()
  await applyRelease(ALBUM, payload({ tracks: [chosen(1, mbTrack(1, { title: 'A' }))] }), api)
  assert.deepEqual(names(calls), ['meta', 'read'])
  assert.deepEqual(calls[0][2], { mb_release_id: 'rel-1' })
})

test('choosing the name the album has is no rename', async () => {
  const { api, calls } = recorder()
  const same = { ...payload().release, title: 'Old Album' }
  const album = { ...payload().album, title: 'mb' as const }
  await applyRelease(ALBUM, payload({ album, release: same }), api)
  assert.ok(!names(calls).includes('rename'))
})

const renaming = (): MBApply =>
  payload({
    album: { ...payload().album, title: 'mb' },
    tracks: [chosen(1, mbTrack(1, { title: 'A' }), ALL)]
  })

test('a rename that met other files reads the old name, writes the tracks and says so', async () => {
  const { api, calls } = recorder({ rename: async () => ({ collision_count: 2 }) })
  const told = await applyRelease(ALBUM, renaming(), api)
  assert.deepEqual(calls[2], ['read', ALBUM])
  assert.ok(names(calls).includes('batch'))
  assert.match(told ?? '', /The album wasn’t renamed: 2 files with those names are already there\./)
})

test('a refused rename goes on under the old name, in the daemon’s words', async () => {
  const { api, calls } = recorder({
    rename: async () => {
      throw new Error('Album name already exists in library')
    }
  })
  const told = await applyRelease(ALBUM, renaming(), api)
  assert.deepEqual(calls[2], ['read', ALBUM])
  assert.ok(names(calls).includes('batch'))
  assert.match(told ?? '', /wasn’t renamed: Album name already exists in library/)
})

test('a track the batch could not write is named with its reason', async () => {
  const result = { written_fields: [], field: null, track: null }
  const { api, calls } = recorder({
    batchTags: async () => ({
      summary: '0 of 2 written',
      deferred: 0,
      results: [
        { ...result, track_id: 1, status: 'failed', reason: 'stale_file', message: 'It changed.' },
        { ...result, track_id: 2, status: 'failed', reason: 'write_failed', message: null }
      ]
    })
  })
  const told = await applyRelease(
    ALBUM,
    payload({
      tracks: [
        chosen(1, mbTrack(1, { title: 'A', recording_mbid: 'rec-1' }), ALL),
        chosen(2, mbTrack(2, { title: 'B' }), ALL)
      ]
    }),
    api
  )
  assert.equal(told, 'Not written: “Song 1” (It changed.), “Song 2” (Kamp couldn’t write it).')
  // The recording says which track it is, not what the user chose.
  assert.ok(names(calls).includes('recording'))
})

test('a long list is cut, and counted', async () => {
  const ids = [1, 2, 3, 4, 5]
  const { api } = recorder({ getTracks: async () => ids.map((i) => track(i, { disc_total: 1 })) })
  const told = await applyRelease(
    ALBUM,
    payload({ tracks: ids.map((i) => chosen(i, mbTrack(i, { disc_number: 2 }), { disc: 'mb' })) }),
    api
  )
  assert.equal(
    told,
    'Not written: “Song 1” (disc 2, its file says 1 disc), “Song 2” (disc 2, its file says 1 disc),' +
      ' “Song 3” (disc 2, its file says 1 disc) and 2 more.'
  )
})

test('no answer from the batch, and a failed read, are each said', async () => {
  const fail = async (): Promise<never> => {
    throw new Error('500')
  }
  const tracks = [chosen(1, mbTrack(1, { title: 'A', recording_mbid: 'rec-1' }), ALL)]
  const batch = recorder({ batchTags: fail })
  assert.match(
    (await applyRelease(ALBUM, payload({ tracks }), batch.api)) ?? '',
    /Kamp couldn’t confirm the changes to the tracks\./
  )
  const read = recorder({ getTracks: fail })
  assert.match(
    (await applyRelease(ALBUM, payload({ tracks }), read.api)) ?? '',
    /Kamp couldn’t read the album’s files, so no track was changed\./
  )
  assert.deepEqual(names(read.calls), ['meta', 'read'])
})

test('failed album fields and recordings are said, and stop nothing', async () => {
  const fail = async (): Promise<never> => {
    throw new Error('500')
  }
  const { api, calls } = recorder({ patchMeta: fail, setRecording: fail })
  const told = await applyRelease(
    ALBUM,
    payload({ tracks: [chosen(1, mbTrack(1, { title: 'A', recording_mbid: 'rec-1' }), ALL)] }),
    api
  )
  assert.deepEqual(names(calls), ['meta', 'read', 'batch', 'recording'])
  assert.equal(
    told,
    'Kamp couldn’t write the album’s release. Kamp couldn’t link 1 track to MusicBrainz.'
  )
})
