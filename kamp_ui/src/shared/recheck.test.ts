import { test } from 'node:test'
import assert from 'node:assert/strict'
import {
  applyAllowed,
  fieldLabel,
  followAlbum,
  groupByFolder,
  resultSummary,
  type RecheckPlan,
  type RecheckResult
} from './recheck.ts'

const plan = (over: Partial<RecheckPlan> = {}): RecheckPlan => ({
  root: '/m/A/Album',
  albums: [{ album_artist: 'A', album: 'Album' }],
  skip: null,
  skip_reason: null,
  files: [],
  file_count: 2,
  change_count: 1,
  refused: [],
  album_after: { album_artist: 'A', album: 'Album' },
  token: 't',
  ...over
})

const change = (path: string): RecheckPlan['files'][number] => ({
  path,
  changes: [{ field: 'date', old: '', new: '2024' }],
  not_changed: []
})

test('files group by folder in path order, the album folder first', () => {
  const groups = groupByFolder([
    change('Disc 2/01.mp3'),
    change('02.mp3'),
    change('Disc 1/01.mp3'),
    change('01.mp3')
  ])
  assert.deepEqual(
    groups.map((g) => [g.folder, g.files.map((f) => f.name)]),
    [
      ['', ['01.mp3', '02.mp3']],
      ['Disc 1', ['01.mp3']],
      ['Disc 2', ['01.mp3']]
    ]
  )
})

test('a nested folder keeps its whole relative path as the group name', () => {
  const groups = groupByFolder([change('1987 - Album/CD 1/04.mp3')])
  assert.deepEqual(groups[0], {
    folder: '1987 - Album/CD 1',
    files: [{ ...change('1987 - Album/CD 1/04.mp3'), name: '04.mp3' }]
  })
})

test('Apply needs at least one change and no skip', () => {
  assert.equal(applyAllowed(plan()), true)
  assert.equal(applyAllowed(plan({ change_count: 0 })), false)
  assert.equal(applyAllowed(plan({ skip: 'unknown_album', skip_reason: 'x' })), false)
})

test('field names read as words, unknown ones pass through', () => {
  assert.equal(fieldLabel('date'), 'Year')
  assert.equal(fieldLabel('track_total'), 'Track total')
  assert.equal(fieldLabel('something_new'), 'something_new')
})

const album = (
  album_artist: string,
  albumName: string
): { album_artist: string; album: string } => ({
  album_artist,
  album: albumName
})

test('the page follows a renamed album once the scan has listed it', () => {
  const after = { album_artist: 'A', album: 'Album' }
  const open = album('A', 'Album (Disc 1)')
  assert.equal(followAlbum(open, after, [open]), null, 'not listed yet: wait')
  const target = album('a', 'ALBUM')
  assert.equal(followAlbum(open, after, [open, target]), target, 'matched without case')
})

test('nothing to follow when the key is unchanged or unknown', () => {
  const open = album('A', 'Album')
  assert.equal(followAlbum(open, { album_artist: 'a', album: 'album' }, [open]), null)
  assert.equal(followAlbum(open, null, [open]), null)
})

test('the result line counts written, left alone and failed files', () => {
  const result: RecheckResult = {
    ...plan(),
    status: 'applied',
    written: [
      { path: '01.mp3', fields: ['date'] },
      { path: '02.mp3', fields: ['date'] }
    ],
    failed: [{ path: '03.mp3', error: 'Permission denied' }],
    skipped: [{ path: '04.mp3', reason: 'Playing now' }]
  }
  assert.equal(resultSummary(result), 'Updated 2 files. 1 left alone. 1 could not be written.')
  assert.equal(
    resultSummary({ ...result, written: [result.written[0]], failed: [], skipped: [] }),
    'Updated 1 file.'
  )
})
