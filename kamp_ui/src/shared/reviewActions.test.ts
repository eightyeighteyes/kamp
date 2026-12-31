import { test } from 'node:test'
import assert from 'node:assert/strict'
import {
  acceptBlock,
  acceptOutcome,
  advance,
  arrange,
  batchText,
  confirmText,
  dropUndo,
  extendRange,
  filedText,
  isHeldPress,
  keyAction,
  latestUndo,
  leftListText,
  markUndoing,
  nextCandidate,
  offerToast,
  expireToast,
  pushUndo,
  rangeTo,
  serialQueue,
  settleUndo,
  undoOutcome,
  undoneText
} from './reviewActions.ts'
import type { KeyContext, ReviewKey, ReviewToasts } from './reviewActions.ts'
import { EMPTY_ENTRY } from './reviewEntry.ts'
import type { ReviewEntry } from './reviewEntry.ts'
import type { ReviewCandidate, ReviewGroup, ReviewItem, ReviewRow } from './reviewView.ts'

const row = (id: number): ReviewRow => ({
  id,
  album_artist: 'Artist',
  album: `Album ${id}`,
  outcome: 'hold',
  reasons: [],
  primary_reason: 'year_conflict',
  confidence: 0.5,
  track_count: 1,
  differing_fields: 1,
  art_track_id: id,
  status: 'open',
  resolution: null,
  dropped_reason: null
})
const group = (reason: string, ...ids: number[]): ReviewGroup => ({
  reason,
  text: reason,
  items: ids.map(row)
})
const shape = (groups: ReviewGroup[]): [string, ...number[]][] =>
  groups.map((g) => [g.reason, ...g.items.map((r) => r.id)])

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
const item = (over: Partial<ReviewItem> = {}): ReviewItem => ({
  ...row(1),
  tracks: [],
  candidates: [candidate('a'), candidate('b'), candidate('c', false)],
  selected_mbid: 'a',
  proposal: { release_mbid: 'a', token: 't', empty: false, tracks: [] },
  proposal_token: 't',
  changes: [],
  not_undoable: [],
  last_apply: null,
  last_undo: null,
  musicbrainz: { available: true, retry_after: 0 },
  ...over
})
const entry = (over: Partial<ReviewEntry> = {}, i: Partial<ReviewItem> = {}): ReviewEntry => ({
  ...EMPTY_ENTRY,
  item: item(i),
  ...over
})
const LIMITED = { musicbrainz: { available: false, retry_after: 30 } }
const EMPTY_PROPOSAL = { proposal: { release_mbid: 'a', token: 't', empty: true, tracks: [] } }
const NO_RELEASE = {
  selected_mbid: '',
  candidates: [],
  proposal: { release_mbid: '', token: 't', empty: true, tracks: [] }
}

// ---------------------------------------------------------------- order

test('skipped albums move to one last group, in the order they were skipped', () => {
  const groups = [group('x', 1, 2), group('y', 3), group('z', 4)]
  assert.deepEqual(shape(arrange(groups, [3, 1])), [
    ['x', 2],
    ['z', 4],
    ['skipped', 3, 1]
  ])
})

test('nothing skipped, or only albums that left, keeps the server order as it is', () => {
  const groups = [group('x', 1, 2)]
  assert.deepEqual(shape(arrange(groups, [])), [['x', 1, 2]])
  assert.deepEqual(shape(arrange(groups, [9])), [['x', 1, 2]])
})

test('after an action the next row down that is not being written takes over', () => {
  assert.equal(advance([1, 2, 3, 4], 2, new Set([3])), 4)
  assert.equal(advance([1, 2, 3], 3, new Set([2])), 1)
  assert.equal(advance([1], 1, new Set()), null)
  assert.equal(advance([1, 2], 1, new Set([2])), null)
})

test('a range grows and shrinks from its anchor', () => {
  const ids = [1, 2, 3, 4]
  const none = { anchor: null, range: [] }
  const two = extendRange(ids, none, 2, 1)
  assert.deepEqual(two, { anchor: 2, range: [2, 3], selected: 3 })
  const three = extendRange(ids, two, 3, 1)
  assert.deepEqual(three, { anchor: 2, range: [2, 3, 4], selected: 4 })
  assert.deepEqual(extendRange(ids, three, 4, -1).range, [2, 3])
  // Back on the anchor there is no range any more.
  assert.deepEqual(extendRange(ids, two, 3, -1), { anchor: null, range: [], selected: 2 })
})

test('a shift-click selects from the anchor in either direction', () => {
  const none = { anchor: null, range: [] }
  assert.deepEqual(rangeTo([1, 2, 3, 4], none, 3, 1), { anchor: 3, range: [1, 2, 3], selected: 1 })
})

// ---------------------------------------------------------------- keys

const press = (key: string, over: Partial<ReviewKey> = {}): ReviewKey => ({
  key,
  metaKey: false,
  ctrlKey: false,
  altKey: false,
  shiftKey: false,
  repeat: false,
  ...over
})
const at = (over: Partial<KeyContext> = {}): KeyContext => ({
  inList: true,
  onControl: false,
  dismissed: false,
  drawerOpen: false,
  hasRange: false,
  ...over
})

test('each key names its action, in either case', () => {
  const actions = Object.fromEntries(
    ['Enter', 'c', 'E', 's', 'D', 'j', 'k', 'ArrowDown', 'ArrowUp', 'r', 'x'].map((k) => [
      k,
      keyAction(press(k), at())
    ])
  )
  assert.deepEqual(actions, {
    Enter: 'accept',
    c: 'next-release',
    E: 'edit',
    s: 'skip',
    D: 'dismiss',
    j: 'down',
    k: 'up',
    ArrowDown: 'down',
    ArrowUp: 'up',
    r: null, // Restore belongs to the Dismissed filter
    x: null
  })
})

test('a held key moves the selection but never acts again', () => {
  const held = { repeat: true }
  assert.equal(keyAction(press('j', held), at()), 'down')
  for (const k of ['c', 'e', 's', 'd']) assert.equal(keyAction(press(k, held), at()), null)
  assert.equal(keyAction(press('z', { ...held, metaKey: true }), at()), null)
  assert.equal(keyAction(press('r', held), at({ dismissed: true })), null)
})

test('a held Enter is blocked, on a button as well, which would click on every repeat', () => {
  assert.equal(keyAction(press('Enter', { repeat: true }), at()), 'block')
  assert.equal(keyAction(press('Enter', { repeat: true }), at({ onControl: true })), 'block')
  assert.equal(isHeldPress(press('Enter', { repeat: true })), true)
  assert.equal(isHeldPress(press(' ', { repeat: true })), true)
  assert.equal(isHeldPress(press('Enter')), false)
  assert.equal(isHeldPress(press('j', { repeat: true })), false)
})

test('Enter on a focused button is the button’s own', () => {
  assert.equal(keyAction(press('Enter'), at({ onControl: true })), null)
  assert.equal(keyAction(press('d'), at({ onControl: true })), 'dismiss')
})

test('Cmd or Ctrl+Z undoes; other shortcuts with a modifier are left alone', () => {
  assert.equal(keyAction(press('z', { metaKey: true }), at()), 'undo')
  assert.equal(keyAction(press('z', { ctrlKey: true }), at({ dismissed: true })), 'undo')
  assert.equal(keyAction(press('z', { metaKey: true, shiftKey: true }), at()), null)
  assert.equal(keyAction(press('c', { metaKey: true }), at()), null)
  assert.equal(keyAction(press('Enter', { altKey: true }), at()), null)
})

test('Shift with an arrow extends the range, in the list only', () => {
  const shift = { shiftKey: true }
  assert.equal(keyAction(press('ArrowDown', shift), at()), 'extend-down')
  assert.equal(keyAction(press('ArrowUp', shift), at()), 'extend-up')
  assert.equal(keyAction(press('ArrowDown', shift), at({ inList: false })), null)
  assert.equal(keyAction(press('ArrowDown'), at({ inList: false })), null)
  // The Dismissed filter has no action for several albums.
  assert.equal(keyAction(press('ArrowDown', shift), at({ dismissed: true })), null)
})

test('the Dismissed filter offers Restore and nothing that files', () => {
  const there = at({ dismissed: true })
  assert.equal(keyAction(press('r'), there), 'restore')
  for (const k of ['Enter', 'c', 'e', 's', 'd']) assert.equal(keyAction(press(k), there), null)
  assert.equal(keyAction(press('j'), there), 'down')
})

test('Escape drops the range first, then closes the drawer, else is not ours', () => {
  assert.equal(keyAction(press('Escape'), at({ hasRange: true, drawerOpen: true })), 'clear-range')
  assert.equal(keyAction(press('Escape'), at({ drawerOpen: true })), 'close-drawer')
  assert.equal(keyAction(press('Escape'), at()), null)
})

// ---------------------------------------------------------------- may it be accepted

test('an album with a release on screen can be accepted', () => {
  assert.equal(acceptBlock(entry(), 0, false), null)
})

test('accept waits for the details, for a pick, and for the album’s own write', () => {
  assert.match(acceptBlock(undefined, 0, false) ?? '', /loading/i)
  assert.match(acceptBlock(EMPTY_ENTRY, 0, false) ?? '', /loading/i)
  assert.match(acceptBlock({ ...EMPTY_ENTRY, failed: true }, 0, false) ?? '', /couldn’t load/i)
  assert.match(acceptBlock(entry({ picking: 'b' }), 0, false) ?? '', /MusicBrainz/)
  assert.match(acceptBlock(entry(), 0, true) ?? '', /writing/)
})

test('an album that moved since it was read is not accepted', () => {
  assert.notEqual(acceptBlock(entry({}, { status: 'stale' }), 0, false), null)
  const check = { ok: false, code: 'files_changed', message: 'Scan, then try again.' }
  assert.equal(acceptBlock(entry({}, { check }), 0, false), 'Scan, then try again.')
})

test('while MusicBrainz is limited its values wait, stored releases included', () => {
  assert.match(acceptBlock(entry({}, LIMITED), 12, false) ?? '', /12s/)
  // Nothing from MusicBrainz would be written.
  assert.equal(acceptBlock(entry({}, { ...LIMITED, ...EMPTY_PROPOSAL }), 12, false), null)
  assert.equal(acceptBlock(entry({}, LIMITED), 0, false), null)
})

test('a held album needs a release; a flagged one can be filed as it is', () => {
  assert.match(
    acceptBlock(entry({}, { ...NO_RELEASE, outcome: 'hold' }), 0, false) ?? '',
    /release/
  )
  assert.equal(acceptBlock(entry({}, { ...NO_RELEASE, outcome: 'fix_and_flag' }), 0, false), null)
})

test('C goes round the releases and passes over one that can’t be looked up now', () => {
  assert.equal(nextCandidate(entry(), 0), 'b')
  assert.equal(nextCandidate(entry({}, { selected_mbid: 'b' }), 0), 'c')
  assert.equal(nextCandidate(entry({}, { selected_mbid: 'b', ...LIMITED }), 12), 'a')
  assert.equal(nextCandidate(entry({}, { selected_mbid: 'c' }), 0), 'a')
  assert.equal(nextCandidate(entry({}, { candidates: [candidate('a')] }), 0), null)
  assert.equal(nextCandidate(EMPTY_ENTRY, 0), null)
})

// ---------------------------------------------------------------- replies

const reply = (status: number, body: object): Parameters<typeof acceptOutcome>[0] => ({
  ok: status === 200,
  status,
  body
})
const result = (id: number, written: string[], failed = false): object => ({
  track_id: id,
  status: failed ? 'failed' : 'written',
  code: failed ? 'write_failed' : null,
  message: '',
  written,
  failed: []
})

test('only a resolved review is filed; the way back depends on what was written', () => {
  const written = acceptOutcome(
    reply(200, { status: 'resolved', results: [result(1, ['album'])], item: item() })
  )
  assert.equal(written.kind, 'filed')
  assert.equal(written.kind === 'filed' && written.wrote, true)
  const nothing = acceptOutcome(reply(200, { status: 'resolved', results: [], item: item() }))
  assert.equal(nothing.kind === 'filed' && nothing.wrote, false)
})

test('anything else that wrote is partial, whatever its failed count says', () => {
  const out = acceptOutcome(
    reply(200, {
      status: 'open',
      results: [result(1, ['album']), result(2, [], true)],
      failed: 1,
      total: 2,
      item: item()
    })
  )
  assert.deepEqual([out.kind, out.kind === 'partial' && out.wrote], ['partial', true])
  // Every track failed: undoing it would have nothing of its own to undo.
  const none = acceptOutcome(
    reply(200, {
      status: 'open',
      results: [result(1, [], true)],
      failed: 1,
      total: 1,
      item: item()
    })
  )
  assert.equal(none.kind === 'partial' && none.wrote, false)
})

test('refusals are told apart by code, not by HTTP status', () => {
  const kind = (status: number, body: object): string => acceptOutcome(reply(status, body)).kind
  const open = item()
  assert.equal(kind(409, { code: 'proposal_changed', message: 'm', item: open }), 'changed')
  assert.equal(kind(409, { code: 'files_changed', message: 'm' }), 'refused')
  assert.equal(
    kind(409, { code: 'review_dropped', message: 'm', item: item({ status: 'stale' }) }),
    'dropped'
  )
  assert.equal(
    kind(409, { code: 'review_not_open', message: 'm', item: item({ status: 'resolved' }) }),
    'dropped'
  )
  assert.equal(kind(404, { detail: 'Review not found' }), 'dropped')
  assert.equal(kind(404, { code: 'release_not_found', message: 'm' }), 'refused')
  assert.equal(kind(503, { code: 'musicbrainz_unavailable', retry_after: 9 }), 'limited')
  // The review store being away has nothing to do with MusicBrainz.
  assert.equal(kind(503, { detail: 'no store' }), 'refused')
})

test('an undo counts the tracks it could not put back', () => {
  const track = (status: string): object => ({ track_id: 1, status })
  const out = undoOutcome(
    reply(200, {
      status: 'open',
      results: [track('restored'), track('already'), track('conflict'), track('failed')],
      item: item()
    })
  )
  assert.deepEqual(out, { kind: 'undone', problems: 2, listed: true })
  assert.deepEqual(undoOutcome(reply(200, { status: 'resolved', results: [] })), {
    kind: 'undone',
    problems: 0,
    listed: false
  })
  const refused = undoOutcome(reply(409, { code: 'files_changed', message: 'Scan first.' }))
  assert.deepEqual(refused, {
    kind: 'refused',
    code: 'files_changed',
    message: 'Scan first.',
    again: true
  })
  // Asking again can never help: it must not stay on top of the stack.
  const over = undoOutcome(reply(409, { code: 'nothing_to_undo', message: 'm' }))
  assert.equal(over.kind === 'refused' && over.again, false)
})

// ---------------------------------------------------------------- the undo stack

test('the latest action is undone first, and a batch is one action', () => {
  let stack = pushUndo([], 1, [7])
  stack = pushUndo(stack, 2, [8, 9])
  assert.deepEqual(latestUndo(stack)?.steps, [
    { id: 8, call: null },
    { id: 9, call: null }
  ])
  stack = markUndoing(stack, 2, true)
  assert.equal(latestUndo(stack)?.key, 1)
  // Refused for now: it is the latest again.
  assert.equal(latestUndo(markUndoing(stack, 2, false))?.key, 2)
  assert.equal(latestUndo(dropUndo(dropUndo(stack, 2), 1)), null)
})

test('an action is on the stack from the key press, and settles when its reply lands', () => {
  let stack = pushUndo([], 1, [8, 9])
  stack = settleUndo(stack, 1, 8, 'undo')
  // Failed without writing: there is nothing to take back for it.
  stack = settleUndo(stack, 1, 9, null)
  assert.deepEqual(stack, [{ key: 1, undoing: false, steps: [{ id: 8, call: 'undo' }] }])
  assert.deepEqual(settleUndo(pushUndo([], 1, [9]), 1, 9, null), [])
})

test('a retry’s undo covers the first try, so one entry is left for both', () => {
  // The API adds up what an album's accepts wrote until they are undone.
  let stack = settleUndo(pushUndo([], 1, [5]), 1, 5, 'undo')
  stack = settleUndo(pushUndo(stack, 2, [5]), 2, 5, 'undo')
  assert.deepEqual(
    stack.map((e) => e.key),
    [2]
  )
  // A retry with nothing left to write: the album still has writes to undo.
  stack = settleUndo(pushUndo(stack, 3, [5]), 3, 5, 'reopen')
  assert.deepEqual(stack, [{ key: 3, undoing: false, steps: [{ id: 5, call: 'undo' }] }])
  // A retry that wrote nothing leaves the first try's undo alone.
  stack = settleUndo(pushUndo(stack, 4, [5]), 4, 5, null)
  assert.deepEqual(
    stack.map((e) => e.key),
    [3]
  )
})

// ---------------------------------------------------------------- toasts

const NO_TOASTS: ReviewToasts = { shown: null, waiting: null }

test('a message never takes an Undo button off the screen', () => {
  const undo = { key: 1, text: 'Filed.', undoKey: 1 }
  const info = { key: 2, text: 'Off the list.', undoKey: null }
  const both = offerToast(offerToast(NO_TOASTS, undo), info)
  assert.deepEqual(both, { shown: undo, waiting: info })
  // Its turn comes when the Undo has had its time.
  assert.deepEqual(expireToast(both, 1), { shown: info, waiting: null })
  // A timer of a toast that is no longer shown does nothing.
  assert.equal(expireToast(both, 99), both)
})

test('a newer Undo replaces an older one and keeps a message for later', () => {
  const info = { key: 2, text: 'Off the list.', undoKey: null }
  const undo = { key: 3, text: 'Filed.', undoKey: 3 }
  assert.deepEqual(offerToast(offerToast(NO_TOASTS, info), undo), { shown: undo, waiting: info })
})

// ---------------------------------------------------------------- words

test('what happened and what is left, in one sentence each', () => {
  assert.equal(filedText('Filed', 33), 'Filed. 33 left.')
  assert.equal(filedText('Skipped', 0), 'Skipped. None left.')
  assert.equal(batchText('Filed', 12, 0), 'Filed 12.')
  assert.equal(batchText('Filed', 10, 2), 'Filed 10. 2 still need you.')
  assert.equal(batchText('Filed', 1, 1), 'Filed 1. 1 still needs you.')
})

test('the confirmation states the count and what is written', () => {
  assert.deepEqual(confirmText('accept', 12), {
    title: 'Accept 12 albums?',
    body: 'Kamp will write the best match’s tags, or the release you chose.',
    confirm: 'Accept 12'
  })
  assert.equal(confirmText('dismiss', 2).title, 'Dismiss 2 albums?')
})

test('albums that left by themselves share one message', () => {
  assert.equal(leftListText(1), 'This album changed, so it’s off the list.')
  assert.equal(leftListText(3), '3 albums changed, so they’re off the list.')
})

test('an undo says what it could not put back', () => {
  assert.equal(undoneText(1, 0), 'Undone. The album is back on the list.')
  assert.equal(undoneText(12, 0), 'Undone. 12 albums are back on the list.')
  assert.equal(undoneText(1, 1), 'Undone, except for 1 track that Kamp couldn’t put back.')
  assert.equal(undoneText(1, 3), 'Undone, except for 3 tracks that Kamp couldn’t put back.')
  assert.equal(undoneText(0, 0), 'Undone. A newer review has this album now.')
})

// ---------------------------------------------------------------- the queue

test('writes run one at a time, in order, and one failing does not stop the next', async () => {
  const log: string[] = []
  const enqueue = serialQueue()
  const job =
    (name: string, fail = false) =>
    async (): Promise<void> => {
      log.push(`${name} starts`)
      await new Promise((r) => setTimeout(r, 1))
      log.push(`${name} ends`)
      if (fail) throw new Error(name)
    }
  await Promise.all([enqueue(job('a', true)), enqueue(job('b'))])
  assert.deepEqual(log, ['a starts', 'a ends', 'b starts', 'b ends'])
})
