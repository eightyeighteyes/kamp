// KAMP-851: which of the advanced grid's columns are shown. Twenty columns are
// too many to read at once, so they come in groups that are switched on and off,
// and the choice is kept on this computer.

import { FIELD, GRID_FIELDS } from './advancedEdit.ts'
import type { Draft, FieldGroup, GridField } from './advancedEdit.ts'

/** Title and artist say which track a row is, so they have no toggle. */
export type ColumnGroup = Exclude<FieldGroup, 'names'>

export const COLUMN_GROUPS: readonly { key: ColumnGroup; label: string }[] = [
  { key: 'numbering', label: 'Numbering' },
  { key: 'dates', label: 'Dates' },
  { key: 'identity', label: 'Identity' },
  { key: 'flags', label: 'Flags' },
  { key: 'sort', label: 'Sort' },
  { key: 'classical', label: 'Classical' }
]
export const DEFAULT_GROUPS: readonly ColumnGroup[] = ['numbering']
export const GROUPS_KEY = 'kamp:advanced-groups'

const isGroup = (value: unknown): value is ColumnGroup => COLUMN_GROUPS.some((g) => g.key === value)

/** The stored choice, or the default for anything that isn't one. */
export function parseGroups(raw: string | null): readonly ColumnGroup[] {
  try {
    const value: unknown = JSON.parse(raw ?? '')
    return Array.isArray(value) && value.every(isGroup) ? value : DEFAULT_GROUPS
  } catch {
    return DEFAULT_GROUPS
  }
}

// *storage* is asked for inside the try: reading the property can throw too.

export function loadGroups(storage: () => Storage = () => localStorage): readonly ColumnGroup[] {
  try {
    return parseGroups(storage().getItem(GROUPS_KEY))
  } catch {
    return DEFAULT_GROUPS
  }
}

export function saveGroups(
  groups: readonly ColumnGroup[],
  storage: () => Storage = () => localStorage
): void {
  try {
    storage().setItem(GROUPS_KEY, JSON.stringify(groups))
  } catch {
    // The columns are still shown; only the next opening forgets.
  }
}

export const toggleGroup = (
  groups: readonly ColumnGroup[],
  group: ColumnGroup
): readonly ColumnGroup[] =>
  groups.includes(group) ? groups.filter((g) => g !== group) : [...groups, group]

export const visibleFields = (groups: readonly ColumnGroup[]): readonly GridField[] =>
  GRID_FIELDS.filter((f) => {
    const { group } = FIELD[f]
    return group === 'names' || groups.includes(group)
  })

/** Pending changes in a group's columns, to show on the toggle of a hidden one. */
export const changesInGroup = (draft: Draft, group: ColumnGroup): number =>
  Object.values(draft.edits)
    .flatMap((edits) => Object.keys(edits))
    .filter((f) => FIELD[f as GridField].group === group).length
