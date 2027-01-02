import { test } from 'node:test'
import assert from 'node:assert/strict'
import {
  DEFAULT_GROUPS,
  GROUPS_KEY,
  changesInGroup,
  loadGroups,
  parseGroups,
  saveGroups,
  toggleGroup,
  visibleFields
} from './advancedColumns.ts'
import { openDraft, stage } from './advancedEdit.ts'
import type { GridTrack } from './advancedEdit.ts'

const memory = (held: Record<string, string> = {}): Storage =>
  ({
    getItem: (k: string) => held[k] ?? null,
    setItem: (k: string, v: string) => {
      held[k] = v
    }
  }) as Storage
const broken = (): Storage =>
  ({
    getItem: () => {
      throw new Error('denied')
    },
    setItem: () => {
      throw new Error('full')
    }
  }) as unknown as Storage

test('only Numbering is shown until asked; title and artist always are', () => {
  assert.deepEqual(DEFAULT_GROUPS, ['numbering'])
  assert.deepEqual(visibleFields(DEFAULT_GROUPS), [
    'disc_number',
    'disc_total',
    'track_number',
    'track_total',
    'title',
    'artist'
  ])
  assert.deepEqual(visibleFields([]), ['title', 'artist'])
  // Column order is the table's, whatever order the groups were switched on in.
  assert.deepEqual(visibleFields(['classical', 'dates']), [
    'title',
    'artist',
    'release_date',
    'original_date',
    'composer',
    'isrc',
    'catalog_number'
  ])
})

test('a stored value that isn’t a list of groups is ignored', () => {
  assert.deepEqual(parseGroups('["dates","sort"]'), ['dates', 'sort'])
  assert.deepEqual(parseGroups('[]'), [])
  for (const junk of [
    null,
    '',
    'nonsense',
    '{"a":1}',
    '"dates"',
    '[1]',
    '["dates","bogus"]',
    'null'
  ])
    assert.deepEqual(parseGroups(junk), DEFAULT_GROUPS, String(junk))
})

test('the choice is kept under kamp:advanced-groups', () => {
  const held: Record<string, string> = {}
  saveGroups(['dates'], () => memory(held))
  assert.equal(held[GROUPS_KEY], '["dates"]')
  assert.equal(GROUPS_KEY, 'kamp:advanced-groups')
  assert.deepEqual(
    loadGroups(() => memory(held)),
    ['dates']
  )
})

test('storage that throws, on reading or writing, costs only the memory of it', () => {
  assert.deepEqual(loadGroups(broken), DEFAULT_GROUPS)
  assert.doesNotThrow(() => saveGroups(['dates'], broken))
  const denied = (): Storage => {
    throw new Error('no storage at all')
  }
  assert.deepEqual(loadGroups(denied), DEFAULT_GROUPS)
  assert.doesNotThrow(() => saveGroups(['dates'], denied))
})

test('a toggle adds a group or takes it away', () => {
  assert.deepEqual(toggleGroup(['numbering'], 'dates'), ['numbering', 'dates'])
  assert.deepEqual(toggleGroup(['numbering', 'dates'], 'numbering'), ['dates'])
})

test('a group counts the changes in its own columns', () => {
  const track = { id: 1, title: 'A', artist: 'B', track_number: 1, disc_number: 1 }
  let d = openDraft([
    { ...track, sources: [{ kind: 'file', uri: '/a.mp3' }], file_version: 'v' } as GridTrack
  ])
  d = stage(d, [
    { id: 1, field: 'composer', value: 'Bach' },
    { id: 1, field: 'isrc', value: 'X' },
    { id: 1, field: 'title', value: 'C' }
  ])
  assert.equal(changesInGroup(d, 'classical'), 2)
  assert.equal(changesInGroup(d, 'dates'), 0)
})
