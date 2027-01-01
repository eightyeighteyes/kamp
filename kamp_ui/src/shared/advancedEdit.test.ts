import { test } from 'node:test'
import assert from 'node:assert/strict'
import {
  applyNumbering,
  bannerText,
  buildEdits,
  cancelNumbering,
  cellKeyAction,
  changeCount,
  changesText,
  columnValue,
  discardEdits,
  failSave,
  gridKeyAction,
  isChanged,
  isDirty,
  numberingPreview,
  openDraft,
  openNumbering,
  problemAt,
  rebase,
  redo,
  revert,
  rowMessage,
  saveBlock,
  setForAll,
  setNumberingPerDisc,
  settleSave,
  stage,
  startSave,
  undo,
  valueAt
} from './advancedEdit.ts'
import type { BatchResult, Draft, GridField, GridTrack } from './advancedEdit.ts'

const track = (id: number, over: Partial<GridTrack> = {}): GridTrack => ({
  id,
  title: `Song ${id}`,
  artist: 'Artist',
  track_number: id,
  disc_number: 1,
  sources: [{ kind: 'file', uri: `/music/Album/0${id} - Song ${id}.mp3` }],
  file_version: `v${id}`,
  track_total: null,
  disc_total: null,
  pending_title: null,
  ...over
})
const streamed = (id: number, over: Partial<GridTrack> = {}): GridTrack =>
  track(id, {
    sources: [{ kind: 'stream', uri: `bandcamp://9/${id}` }],
    file_version: null,
    ...over
  })
/** Four tracks with no numbers, handed over in an order that isn't the files'. */
const bare = (): GridTrack[] =>
  [10, 2, 1, 3].map((n) =>
    track(n, {
      track_number: 0,
      title: `Bare ${n}`,
      sources: [{ kind: 'file', uri: `/music/Bare/Bare ${n}.mp3` }]
    })
  )

const set1 = (d: Draft, id: number, field: GridField, value: string): Draft =>
  stage(d, [{ id, field, value }])
const column = (d: Draft, field: GridField): string[] => d.rows.map((r) => valueAt(d, r, field))

const result = (
  t: GridTrack,
  status: BatchResult['status'],
  written: string[],
  over: Partial<BatchResult> = {}
): BatchResult => ({
  track_id: t.id,
  status,
  written_fields: written,
  reason: null,
  field: null,
  message: null,
  track: t,
  ...over
})

// ---------------------------------------------------------------- staging

test('a draft opens clean, with a blank for a number the file does not have', () => {
  const d = openDraft([track(1), track(2, { track_number: 0 })])
  assert.equal(isDirty(d), false)
  assert.deepEqual(column(d, 'track_number'), ['', '1'])
  assert.equal(changesText(d), 'No changes')
})

test('a staged value is a change, and the original put back is none', () => {
  const d = openDraft([track(1), track(2)])
  const edited = set1(d, 1, 'track_number', '7')
  assert.equal(valueAt(edited, edited.rows[0], 'track_number'), '7')
  assert.ok(isChanged(edited, 1, 'track_number'))
  assert.equal(changeCount(edited), 1)
  assert.equal(changesText(edited), '1 change')
  assert.equal(changesText(set1(edited, 2, 'artist', 'Guest')), '2 changes')
  assert.equal(isDirty(set1(edited, 1, 'track_number', '1')), false)
  // Spaces and leading zeros are not a change, because neither would be written.
  assert.equal(isDirty(set1(d, 1, 'track_number', ' 01 ')), false)
  assert.equal(isDirty(set1(d, 1, 'title', ' Song 1 ')), false)
})

test('staging what is already there adds no undo step', () => {
  const d = set1(openDraft([track(1)]), 1, 'title', 'New')
  assert.equal(set1(d, 1, 'title', 'New'), d)
  assert.equal(d.past.length, 1)
})

test('undo and redo walk the staged steps, and a new edit ends the redo', () => {
  let d = openDraft([track(1), track(2)])
  d = set1(d, 1, 'track_number', '7')
  d = set1(d, 2, 'track_number', '8')
  d = undo(d)
  assert.deepEqual(column(d, 'track_number'), ['7', '2'])
  d = undo(d)
  assert.equal(isDirty(d), false)
  assert.equal(undo(d), d)
  d = redo(redo(d))
  assert.deepEqual(column(d, 'track_number'), ['7', '8'])
  assert.equal(redo(d), d)
  d = set1(undo(d), 1, 'title', 'New')
  assert.equal(redo(d), d)
})

test('revert puts one cell back, and undo brings the edit back', () => {
  let d = set1(openDraft([track(1)]), 1, 'title', 'New')
  d = set1(d, 1, 'artist', 'Guest')
  d = revert(d, 1, 'title')
  assert.deepEqual([isChanged(d, 1, 'title'), isChanged(d, 1, 'artist')], [false, true])
  assert.ok(isChanged(undo(d), 1, 'title'))
})

test('Discard drops every edit as one step that undo takes back', () => {
  let d = set1(openDraft([track(1), track(2)]), 1, 'title', 'New')
  d = discardEdits(set1(d, 2, 'title', 'Other'))
  assert.equal(isDirty(d), false)
  assert.equal(changeCount(undo(d)), 2)
})

// ---------------------------------------------------------------- bulk

test('a column shows its common value, or that its values are mixed', () => {
  const d = openDraft([track(1), track(2, { artist: 'Guest' })])
  assert.deepEqual(columnValue(d, 'disc_number'), { value: '1', mixed: false })
  assert.deepEqual(columnValue(d, 'artist'), { value: '', mixed: true })
  // Staged values count: this is what a save would leave behind.
  const same = set1(d, 2, 'artist', 'Artist')
  assert.deepEqual(columnValue(same, 'artist'), { value: 'Artist', mixed: false })
})

test('Set for all fills every row that can be edited, as one undo step', () => {
  const missing = track(3, { file_version: null })
  const d = openDraft([track(1, { artist: 'Guest' }), track(2), missing, streamed(4)])
  const all = setForAll(d, 'artist', 'Everyone')
  assert.deepEqual(column(all, 'artist'), ['Everyone', 'Everyone', 'Artist', 'Artist'])
  assert.deepEqual(columnValue(all, 'artist'), { value: 'Everyone', mixed: false })
  assert.equal(all.past.length, 1)
  assert.equal(isDirty(undo(all)), false)
})

test('a row that can’t be edited says why and takes no edit', () => {
  const d = openDraft([streamed(1), track(2, { file_version: null })])
  assert.match(d.rows[0].locked ?? '', /streaming/i)
  assert.match(d.rows[1].locked ?? '', /missing/i)
  assert.equal(set1(d, 1, 'title', 'New'), d)
})

// ---------------------------------------------------------------- row order

test('unnumbered tracks are in file-name order, 2 before 10', () => {
  const d = openDraft(bare())
  assert.deepEqual(
    d.rows.map((r) => r.id),
    [1, 2, 3, 10]
  )
})

test('numbered tracks are in disc and number order, whatever their files are called', () => {
  const d = openDraft([
    track(1, { disc_number: 2, track_number: 1 }),
    track(2, { track_number: 9 }),
    track(3, { track_number: 4 })
  ])
  assert.deepEqual(
    d.rows.map((r) => r.id),
    [3, 2, 1]
  )
})

test('an edit never moves its row', () => {
  let d = set1(openDraft([track(1), track(2)]), 1, 'track_number', '9')
  d = rebase(d, [track(2), track(1)])
  assert.deepEqual(
    d.rows.map((r) => r.id),
    [1, 2]
  )
})

// ---------------------------------------------------------------- auto-number

test('auto-number previews numbers from row order and stages nothing until applied', () => {
  const d = openNumbering(openDraft(bare()))
  assert.deepEqual(numberingPreview(d), { 1: '1', 2: '2', 3: '3', 10: '4' })
  assert.equal(isDirty(d), false)
  const cancelled = cancelNumbering(d)
  assert.equal(cancelled.numbering, null)
  assert.equal(isDirty(cancelled), false)
  const applied = applyNumbering(d)
  assert.equal(applied.numbering, null)
  assert.deepEqual(column(applied, 'track_number'), ['1', '2', '3', '4'])
  assert.equal(applied.past.length, 1)
  assert.equal(isDirty(undo(applied)), false)
})

test('numbering starts again on each disc when there is more than one', () => {
  const discs = [1, 1, 2, 2].map((disc, i) =>
    track(i + 1, { disc_number: disc, track_number: 20 + i })
  )
  const d = openNumbering(openDraft(discs))
  assert.equal(d.numbering?.perDisc, true)
  assert.deepEqual(Object.values(numberingPreview(d)), ['1', '2', '1', '2'])
  const through = setNumberingPerDisc(d, false)
  assert.deepEqual(Object.values(numberingPreview(through)), ['1', '2', '3', '4'])
  assert.equal(openNumbering(openDraft(bare())).numbering?.perDisc, false)
})

test('numbering goes by the disc numbers as edited, not as they are in the files', () => {
  let d = openDraft(bare())
  d = stage(d, [
    { id: 3, field: 'disc_number', value: '2' },
    { id: 10, field: 'disc_number', value: '2' }
  ])
  d = openNumbering(d)
  assert.equal(d.numbering?.perDisc, true)
  assert.deepEqual(numberingPreview(d), { 1: '1', 2: '2', 3: '1', 10: '2' })
})

test('a row that can’t be edited keeps its number but takes up its place', () => {
  const d = openNumbering(openDraft([track(1), streamed(2), track(3)]))
  assert.deepEqual(numberingPreview(d), { 1: '1', 3: '3' })
})

// ---------------------------------------------------------------- validation

test('a number must be whole, from 1 to 65535, and can’t be taken away', () => {
  const d = openDraft([track(1), track(2, { track_number: 0 })])
  const at = (value: string): string | null =>
    problemAt(set1(d, 1, 'track_number', value), 1, 'track_number')
  for (const bad of ['x', '1.5', '-1', '0', '65536', '3/9'])
    assert.match(at(bad) ?? '', /1 to 65535/)
  assert.match(at('') ?? '', /number/i)
  assert.equal(at('65535'), null)
  // An untouched blank is how the file is, not a mistake.
  assert.equal(problemAt(d, 2, 'track_number'), null)
  assert.equal(saveBlock(set1(d, 1, 'title', 'New')), null)
})

test('a number past the file’s own total says what the file says', () => {
  const d = openDraft([track(1, { track_total: 5, disc_total: 1 })])
  assert.equal(problemAt(set1(d, 1, 'track_number', '5'), 1, 'track_number'), null)
  assert.equal(
    problemAt(set1(d, 1, 'track_number', '9'), 1, 'track_number'),
    'This file says 5 tracks. Totals can’t be edited yet.'
  )
  assert.equal(
    problemAt(set1(d, 1, 'disc_number', '2'), 1, 'disc_number'),
    'This file says 1 disc. Totals can’t be edited yet.'
  )
})

test('a title can’t be empty; an artist can', () => {
  const d = openDraft([track(1)])
  assert.match(problemAt(set1(d, 1, 'title', '  '), 1, 'title') ?? '', /title/i)
  assert.equal(problemAt(set1(d, 1, 'artist', ''), 1, 'artist'), null)
})

test('Save says why it is off', () => {
  const d = openDraft([track(1)])
  assert.match(saveBlock(d) ?? '', /no changes/i)
  assert.match(saveBlock(set1(d, 1, 'track_number', 'x')) ?? '', /marked/i)
  const ok = set1(d, 1, 'track_number', '2')
  assert.equal(saveBlock(ok), null)
  assert.match(saveBlock(startSave(ok)) ?? '', /saving/i)
  assert.match(saveBlock(openNumbering(ok)) ?? '', /number/i)
})

// ---------------------------------------------------------------- save

test('a save sends the changed fields of the changed rows, numbers as numbers', () => {
  let d = openDraft([track(1), track(2), track(3)])
  d = set1(d, 1, 'track_number', '7')
  d = set1(d, 3, 'title', ' New ')
  d = set1(d, 3, 'disc_number', '02')
  assert.deepEqual(buildEdits(d), [
    { track_id: 1, file_version: 'v1', fields: { track_number: 7 } },
    { track_id: 3, file_version: 'v3', fields: { disc_number: 2, title: 'New' } }
  ])
})

test('written rows are clean with what the file has now, and the history is gone', () => {
  let d = set1(openDraft([track(1), track(2)]), 1, 'track_number', '7')
  const now = track(1, { track_number: 7, file_version: 'v1b' })
  d = settleSave(startSave(d), {
    summary: '1 of 1 written',
    deferred: 0,
    results: [result(now, 'written', ['track_number'])]
  })
  assert.equal(isDirty(d), false)
  assert.equal(d.saving, false)
  assert.deepEqual([d.past, d.future], [[], []])
  assert.equal(d.banner?.text, '1 of 1 written')
  // With nothing pending, the rows take their new order.
  assert.deepEqual(
    d.rows.map((r) => [r.id, r.version]),
    [
      [2, 'v2'],
      [1, 'v1b']
    ]
  )
})

test('a failed row keeps its edit and says why; the others are written', () => {
  let d = set1(openDraft([track(1), track(2)]), 1, 'track_number', '7')
  d = set1(d, 2, 'track_number', '8')
  d = settleSave(startSave(d), {
    summary: '1 of 2 written',
    deferred: 0,
    results: [
      result(track(1, { track_number: 7, file_version: 'v1b' }), 'written', ['track_number']),
      result(track(2), 'failed', [], {
        reason: 'write_failed',
        field: 'track_number',
        message: 'The disk is full'
      })
    ]
  })
  assert.deepEqual(
    [1, 2].map((id) => isChanged(d, id, 'track_number')),
    [false, true]
  )
  assert.equal(problemAt(d, 2, 'track_number'), 'The disk is full')
  // The server's word on the last try never stops the next one.
  assert.equal(saveBlock(d), null)
  assert.equal(problemAt(set1(d, 2, 'track_number', '9'), 2, 'track_number'), null)
  // And the failed row stays where the user left it.
  assert.deepEqual(
    d.rows.map((r) => r.id),
    [1, 2]
  )
})

test('a failure of no one field is shown on the row', () => {
  let d = set1(openDraft([track(1)]), 1, 'title', 'New')
  d = settleSave(startSave(d), {
    summary: '0 of 1 written',
    deferred: 0,
    results: [
      result(track(1), 'failed', [], { reason: 'file_missing', message: 'The file is gone' })
    ]
  })
  assert.equal(rowMessage(d, 1), 'The file is gone')
  assert.equal(problemAt(d, 1, 'title'), null)
})

// B1: numbers are written before titles, so a taken name leaves a changed file.
test('a row written in part retries with the file’s new version and what is left', () => {
  let d = set1(openDraft([track(1)]), 1, 'track_number', '7')
  d = set1(d, 1, 'title', 'Taken')
  d = settleSave(startSave(d), {
    summary: '0 of 1 written',
    deferred: 0,
    results: [
      result(track(1, { track_number: 7, file_version: 'v1b' }), 'failed', ['track_number'], {
        reason: 'target_exists',
        field: 'title',
        message: 'A file with that name exists'
      })
    ]
  })
  assert.equal(isChanged(d, 1, 'track_number'), false)
  assert.equal(valueAt(d, d.rows[0], 'track_number'), '7')
  assert.equal(problemAt(d, 1, 'title'), 'A file with that name exists')
  assert.deepEqual(buildEdits(set1(d, 1, 'title', 'Free')), [
    { track_id: 1, file_version: 'v1b', fields: { title: 'Free' } }
  ])
})

test('a stale row shows the file’s values behind the edit, and can be sent again', () => {
  let d = set1(openDraft([track(1)]), 1, 'track_number', '7')
  const outside = track(1, { track_number: 3, title: 'Renamed', file_version: 'v1x' })
  d = settleSave(startSave(d), {
    summary: '0 of 1 written',
    deferred: 0,
    results: [
      result(outside, 'failed', [], {
        reason: 'stale_file',
        message: 'The file changed since it was read'
      })
    ]
  })
  assert.equal(d.rows[0].original.track_number, '3')
  assert.equal(valueAt(d, d.rows[0], 'title'), 'Renamed')
  assert.match(rowMessage(d, 1) ?? '', /check the values/i)
  assert.equal(buildEdits(d)[0].file_version, 'v1x')
  // An edit the file already holds is no longer one.
  const same = settleSave(startSave(set1(openDraft([track(1)]), 1, 'track_number', '3')), {
    summary: '0 of 1 written',
    deferred: 0,
    results: [result(outside, 'failed', [], { reason: 'stale_file', message: 'x' })]
  })
  assert.equal(isDirty(same), false)
  assert.equal(rowMessage(same, 1), null)
})

// M2: the library learns a playing track's new title only when the rename runs.
test('a deferred title is what the row shows, and the old one can be typed back', () => {
  let d = set1(openDraft([track(1), track(2)]), 1, 'title', 'Renamed')
  d = settleSave(startSave(d), {
    summary: '0 of 1 written',
    deferred: 1,
    results: [result(track(1, { pending_title: 'Renamed' }), 'deferred', ['title'])]
  })
  assert.equal(isDirty(d), false)
  assert.equal(valueAt(d, d.rows[0], 'title'), 'Renamed')
  assert.equal(d.banner?.text, '0 of 1 written. 1 more when playback ends.')
  const back = set1(d, 1, 'title', 'Song 1')
  assert.deepEqual(buildEdits(back)[0].fields, { title: 'Song 1' })
  // Opened again before the track ends, it still shows what is coming.
  const reopened = openDraft([track(1, { pending_title: 'Renamed' })])
  assert.equal(valueAt(reopened, reopened.rows[0], 'title'), 'Renamed')
})

test('a request that failed keeps every edit and says so', () => {
  let d = set1(openDraft([track(1)]), 1, 'track_number', '7')
  d = failSave(startSave(d))
  assert.equal(d.saving, false)
  assert.ok(isChanged(d, 1, 'track_number'))
  assert.equal(d.banner?.error, true)
  assert.match(d.banner?.text ?? '', /check the values/i)
})

test('the banner counts what waits for playback to end', () => {
  assert.equal(bannerText('4 of 4 written', 0), '4 of 4 written')
  assert.equal(bannerText('3 of 4 written', 1), '3 of 4 written. 1 more when playback ends.')
})

// ---------------------------------------------------------------- reload

test('a reload refreshes a clean row and leaves a pending one as it was opened', () => {
  let d = set1(openDraft([track(1), track(2)]), 1, 'track_number', '7')
  const fresh = [
    track(1, { title: 'Outside', file_version: 'v1x' }),
    track(2, { title: 'Outside 2', file_version: 'v2x' })
  ]
  d = rebase(d, fresh)
  assert.ok(isChanged(d, 1, 'track_number'))
  assert.deepEqual(
    d.rows.map((r) => [r.version, r.original.title]),
    [
      ['v1', 'Song 1'],
      ['v2x', 'Outside 2']
    ]
  )
})

test('a reload takes the new version of a row whose change was Kamp’s own', () => {
  let d = set1(openDraft([track(1)]), 1, 'track_number', '7')
  d = rebase(d, [track(1, { file_version: 'v1b' })], new Set([1]))
  assert.equal(d.rows[0].version, 'v1b')
  assert.ok(isChanged(d, 1, 'track_number'))
  // And an edit the file has meanwhile is done.
  d = rebase(d, [track(1, { track_number: 7, file_version: 'v1c' })], new Set([1]))
  assert.equal(isDirty(d), false)
})

test('a reload drops the edits of a track that left, and adds one that came', () => {
  let d = set1(openDraft([track(1), track(2)]), 1, 'title', 'New')
  d = set1(d, 2, 'title', 'Other')
  d = rebase(d, [track(2), track(3)])
  assert.deepEqual(
    d.rows.map((r) => r.id),
    [2, 3]
  )
  assert.equal(changeCount(d), 1)
  assert.equal(changeCount(undo(d)), 0)
})

test('a reload during a save keeps the edits that are being sent', () => {
  let d = startSave(set1(openDraft([track(1)]), 1, 'track_number', '7'))
  d = rebase(d, [track(1, { track_number: 7, file_version: 'v1b' })])
  assert.ok(isChanged(d, 1, 'track_number'))
  assert.equal(d.saving, true)
})

// ---------------------------------------------------------------- keys

const key = (k: string, mods: Partial<Parameters<typeof cellKeyAction>[0]> = {}): never =>
  ({
    key: k,
    shiftKey: false,
    ctrlKey: false,
    metaKey: false,
    altKey: false,
    ...mods
  }) as never
const idle = { typing: false, changed: false }

test('Tab and Enter move between cells', () => {
  assert.equal(cellKeyAction(key('Tab'), idle), 'next')
  assert.equal(cellKeyAction(key('Tab', { shiftKey: true }), idle), 'prev')
  assert.equal(cellKeyAction(key('Enter'), idle), 'down')
  assert.equal(cellKeyAction(key('Enter', { shiftKey: true }), idle), 'up')
  // Enter that picks an IME candidate is not ours.
  assert.equal(cellKeyAction(key('Enter', { isComposing: true }), idle), null)
  // Ctrl+Tab cycles Kamp's own tabs.
  assert.equal(cellKeyAction(key('Tab', { ctrlKey: true }), idle), null)
})

test('Escape puts back a changed cell, and leaves an unchanged one', () => {
  assert.equal(cellKeyAction(key('Escape'), { typing: true, changed: false }), 'revert')
  assert.equal(cellKeyAction(key('Escape'), { typing: false, changed: true }), 'revert')
  assert.equal(cellKeyAction(key('Escape'), idle), 'leave')
})

test('while a cell holds typing, undo is the browser’s own', () => {
  for (const mod of [{ ctrlKey: true }, { metaKey: true }]) {
    assert.equal(cellKeyAction(key('z', mod), idle), 'undo')
    assert.equal(cellKeyAction(key('Z', { ...mod, shiftKey: true }), idle), 'redo')
    assert.equal(cellKeyAction(key('z', mod), { typing: true, changed: true }), null)
    assert.equal(
      cellKeyAction(key('Z', { ...mod, shiftKey: true }), { typing: true, changed: true }),
      null
    )
  }
  assert.equal(cellKeyAction(key('y', { ctrlKey: true }), idle), 'redo')
  assert.equal(cellKeyAction(key('z'), idle), null)
  assert.equal(cellKeyAction(key('z', { ctrlKey: true, altKey: true }), idle), null)
})

test('outside the cells, Escape exits, and a button keeps the keys that press or move', () => {
  assert.equal(gridKeyAction(key('Escape'), false), 'exit')
  assert.equal(gridKeyAction(key('z', { ctrlKey: true }), true), 'undo')
  for (const k of [' ', 'Enter', 'ArrowLeft', 'ArrowRight', 'ArrowUp', 'ArrowDown']) {
    assert.equal(gridKeyAction(key(k), true), 'own', k)
    assert.equal(gridKeyAction(key(k), false), null, k)
  }
  assert.equal(gridKeyAction(key('q'), true), null)
})
