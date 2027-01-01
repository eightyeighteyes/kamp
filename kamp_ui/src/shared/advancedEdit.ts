// KAMP-849: the advanced edit grid's rules. Edits are staged here and written
// together by one batch request. Everything is a pure function over a `Draft`:
// the session (advancedSession.ts) owns the requests and the components draw.
//
// A row keeps the file version and the values it was opened with for as long as
// it has edits. The daemon refuses a version that is no longer the file's, so
// taking a fresh one behind the user's back would hide a change made elsewhere.

/** In the order of the columns, which is also the order of a save's fields. */
export const GRID_FIELDS = ['disc_number', 'track_number', 'title', 'artist'] as const
export type GridField = (typeof GRID_FIELDS)[number]

/** What the grid reads of a track (`GET /tracks?versions=true`). */
export type GridTrack = {
  id: number
  title: string
  artist: string
  track_number: number
  disc_number: number
  sources: { kind: 'file' | 'stream'; uri: string }[]
  file_version?: string | null
  track_total?: number | null
  disc_total?: number | null
  /** A title that waits for playback to let go of the file. */
  pending_title?: string | null
}

export type GridRow = {
  id: number
  version: string | null
  uri: string
  original: Record<GridField, string>
  totals: { track_number: number | null; disc_number: number | null }
  /** Why the row can't be edited, or null when it can. */
  locked: string | null
}

/** Staged text by track and field. Never holds a value equal to the original. */
export type Edits = Record<number, Partial<Record<GridField, string>>>
export type Cell = { id: number; field: GridField; value: string }

export type Draft = {
  rows: GridRow[]
  edits: Edits
  past: Edits[]
  future: Edits[]
  /** What the daemon said about a row at the last save. */
  errors: Record<number, { field: GridField | null; message: string }>
  /** The auto-number strip is open. */
  numbering: { perDisc: boolean } | null
  saving: boolean
  banner: { text: string; error: boolean } | null
}

// ---------------------------------------------------------------- the API's shapes

export type BatchEdit = {
  track_id: number
  file_version: string | null
  fields: Record<string, string | number>
}
export type BatchResult = {
  track_id: number
  status: 'written' | 'deferred' | 'failed'
  written_fields: string[]
  reason: string | null
  field: string | null
  message: string | null
  track: GridTrack | null
}
export type BatchReply = { summary: string; deferred: number; results: BatchResult[] }

// ---------------------------------------------------------------- rows

const isNumber = (field: GridField): field is 'track_number' | 'disc_number' =>
  field === 'track_number' || field === 'disc_number'

/** The text as it would be written, so " 01 " is no change from "1". */
function normal(field: GridField, text: string): string {
  const t = text.trim()
  return isNumber(field) && /^\d+$/.test(t) ? t.replace(/^0+(?=\d)/, '') : t
}

function toRow(t: GridTrack): GridRow {
  const file = t.sources.find((s) => s.kind === 'file')
  const version = t.file_version ?? null
  return {
    id: t.id,
    version,
    uri: (file ?? t.sources[0])?.uri ?? '',
    original: {
      // 0 is the library's "no number".
      disc_number: t.disc_number ? String(t.disc_number) : '',
      track_number: t.track_number ? String(t.track_number) : '',
      title: t.pending_title ?? t.title,
      artist: t.artist
    },
    totals: { track_number: t.track_total ?? null, disc_number: t.disc_total ?? null },
    locked:
      version !== null
        ? null
        : file
          ? 'This track’s file is missing.'
          : 'A streaming track has no file to edit.'
  }
}

const byName = new Intl.Collator(undefined, { numeric: true, sensitivity: 'base' })

/** Disc, number, then file name: the library gives unnumbered tracks no order. */
function inOrder(rows: readonly GridRow[]): GridRow[] {
  const at = (r: GridRow, f: 'disc_number' | 'track_number'): number => Number(r.original[f])
  return [...rows].sort(
    (a, b) =>
      at(a, 'disc_number') - at(b, 'disc_number') ||
      at(a, 'track_number') - at(b, 'track_number') ||
      byName.compare(a.uri, b.uri)
  )
}

/** *edits* without those of a track that left or that say what the row has. */
function prune(edits: Edits, rows: readonly GridRow[]): Edits {
  const out: Edits = {}
  for (const row of rows) {
    const kept = Object.entries(edits[row.id] ?? {}).filter(
      ([f, v]) => v !== row.original[f as GridField]
    )
    if (kept.length > 0) out[row.id] = Object.fromEntries(kept)
  }
  return out
}

/** A draft over new rows or edits. With nothing pending, the rows are sorted. */
function over(draft: Draft, rows: GridRow[], edits: Edits): Draft {
  const left = prune(edits, rows)
  const errors = Object.fromEntries(Object.entries(draft.errors).filter(([id]) => id in left))
  const clean = Object.keys(left).length === 0
  return { ...draft, rows: clean ? inOrder(rows) : rows, edits: left, errors }
}

export const openDraft = (tracks: readonly GridTrack[]): Draft => ({
  rows: inOrder(tracks.map(toRow)),
  edits: {},
  past: [],
  future: [],
  errors: {},
  numbering: null,
  saving: false,
  banner: null
})

/**
 * *draft* over freshly read tracks. A row with edits stays as it was opened,
 * unless it is in *released*: its file was written by Kamp, or the last save
 * may have written it, so the new version is the one to send.
 */
export function rebase(
  draft: Draft,
  tracks: readonly GridTrack[],
  released: ReadonlySet<number> = new Set()
): Draft {
  const fresh = new Map(inOrder(tracks.map(toRow)).map((r) => [r.id, r]))
  const rows: GridRow[] = []
  for (const held of draft.rows) {
    const now = fresh.get(held.id)
    if (!now) continue
    rows.push(held.id in draft.edits && !released.has(held.id) ? held : now)
    fresh.delete(held.id)
  }
  return over(draft, [...rows, ...fresh.values()], draft.edits)
}

// ---------------------------------------------------------------- reading

export const valueAt = (draft: Draft, row: GridRow, field: GridField): string =>
  draft.edits[row.id]?.[field] ?? row.original[field]

export const isChanged = (draft: Draft, id: number, field: GridField): boolean =>
  draft.edits[id]?.[field] !== undefined

export const isDirty = (draft: Draft): boolean => Object.keys(draft.edits).length > 0

export const changeCount = (draft: Draft): number =>
  Object.values(draft.edits).reduce((n, e) => n + Object.keys(e).length, 0)

export function changesText(draft: Draft): string {
  const n = changeCount(draft)
  return n === 0 ? 'No changes' : n === 1 ? '1 change' : `${n} changes`
}

const editable = (draft: Draft): GridRow[] => draft.rows.filter((r) => r.locked === null)

/** What the rows Set for all would fill have in common. */
export function columnValue(draft: Draft, field: GridField): { value: string; mixed: boolean } {
  const values = new Set(editable(draft).map((r) => valueAt(draft, r, field)))
  return values.size > 1
    ? { value: '', mixed: true }
    : { value: [...values][0] ?? '', mixed: false }
}

// ---------------------------------------------------------------- staging

/** One undo step, however many cells it holds. */
export function stage(draft: Draft, cells: readonly Cell[]): Draft {
  if (draft.saving) return draft
  const rows = new Map(editable(draft).map((r) => [r.id, r]))
  const edits: Edits = { ...draft.edits }
  const errors = { ...draft.errors }
  let moved = false
  for (const { id, field, value } of cells) {
    const row = rows.get(id)
    const text = normal(field, value)
    if (!row || text === (edits[id]?.[field] ?? row.original[field])) continue
    moved = true
    edits[id] = { ...edits[id], [field]: text }
    if (errors[id] && (errors[id].field === null || errors[id].field === field)) delete errors[id]
  }
  if (!moved) return draft
  const next = prune(edits, draft.rows)
  return {
    ...draft,
    edits: next,
    errors: Object.fromEntries(Object.entries(errors).filter(([id]) => id in next)),
    past: [...draft.past, draft.edits],
    future: [],
    banner: null
  }
}

export function revert(draft: Draft, id: number, field: GridField): Draft {
  const row = draft.rows.find((r) => r.id === id)
  return row ? stage(draft, [{ id, field, value: row.original[field] }]) : draft
}

export const setForAll = (draft: Draft, field: GridField, value: string): Draft =>
  stage(
    draft,
    draft.rows.map(({ id }) => ({ id, field, value }))
  )

export const discardEdits = (draft: Draft): Draft =>
  isDirty(draft) && !draft.saving
    ? {
        ...draft,
        edits: {},
        errors: {},
        past: [...draft.past, draft.edits],
        future: [],
        banner: null
      }
    : draft

function step(draft: Draft, from: 'past' | 'future', to: 'past' | 'future'): Draft {
  const edits = draft[from].at(-1)
  if (edits === undefined || draft.saving || draft.numbering) return draft
  return {
    ...draft,
    // The rows may have moved on since the step was made.
    edits: prune(edits, draft.rows),
    [from]: draft[from].slice(0, -1),
    [to]: [...draft[to], draft.edits]
  }
}
export const undo = (draft: Draft): Draft => step(draft, 'past', 'future')
export const redo = (draft: Draft): Draft => step(draft, 'future', 'past')

// ---------------------------------------------------------------- auto-number

const discs = (draft: Draft): Set<string> =>
  new Set(draft.rows.map((r) => valueAt(draft, r, 'disc_number')))

export const openNumbering = (draft: Draft): Draft =>
  draft.saving ? draft : { ...draft, numbering: { perDisc: discs(draft).size > 1 } }

export const setNumberingPerDisc = (draft: Draft, perDisc: boolean): Draft => ({
  ...draft,
  numbering: { perDisc }
})

export const cancelNumbering = (draft: Draft): Draft => ({ ...draft, numbering: null })

/**
 * The track numbers Auto-number would stage, by track id. It counts rows as
 * they stand, and by the disc numbers as edited: those are what gets saved. A
 * row that can't be edited takes up a number, so the rest still line up.
 */
export function numberingPreview(draft: Draft): Record<number, string> {
  const counts = new Map<string, number>()
  const out: Record<number, string> = {}
  for (const row of draft.rows) {
    const disc = draft.numbering?.perDisc ? valueAt(draft, row, 'disc_number') : ''
    const n = (counts.get(disc) ?? 0) + 1
    counts.set(disc, n)
    if (row.locked === null) out[row.id] = String(n)
  }
  return out
}

export const applyNumbering = (draft: Draft): Draft =>
  stage(
    cancelNumbering(draft),
    Object.entries(numberingPreview(draft)).map(([id, value]) => ({
      id: Number(id),
      field: 'track_number',
      value
    }))
  )

// ---------------------------------------------------------------- validation

/** The batch's own ceiling: an MP4 file stores 16-bit numbers. */
const MAX_NUMBER = 65535

/** "1 disc", "5 tracks": what a file's own total says. */
export const totalText = (field: 'track_number' | 'disc_number', total: number): string =>
  `${total} ${field === 'track_number' ? 'track' : 'disc'}${total === 1 ? '' : 's'}`

/** What the daemon would refuse about a staged value, or null. */
function invalid(row: GridRow, field: GridField, value: string): string | null {
  if (field === 'title') return value === '' ? 'Enter a title.' : null
  if (!isNumber(field)) return null
  if (value === '') return 'Enter a number. Kamp can’t remove one.'
  const n = Number(value)
  if (!/^\d+$/.test(value) || n < 1 || n > MAX_NUMBER) {
    return `Enter a whole number from 1 to ${MAX_NUMBER}.`
  }
  const total = row.totals[field]
  if (!total || n <= total) return null
  return `This file says ${totalText(field, total)}. Totals can’t be edited yet.`
}

const invalidAt = (draft: Draft, row: GridRow, field: GridField): string | null => {
  const value = draft.edits[row.id]?.[field]
  return value === undefined ? null : invalid(row, field, value)
}

/** The message under a cell: why it can't be saved, or why it wasn't. */
export function problemAt(draft: Draft, id: number, field: GridField): string | null {
  const row = draft.rows.find((r) => r.id === id)
  if (!row) return null
  const error = draft.errors[id]
  return invalidAt(draft, row, field) ?? (error?.field === field ? error.message : null)
}

/** What the last save said about the row as a whole. */
export const rowMessage = (draft: Draft, id: number): string | null => {
  const error = draft.errors[id]
  return error?.field === null ? error.message : null
}

/** Why Save is off, or null. Nothing the daemon said last time is a reason. */
export function saveBlock(draft: Draft): string | null {
  if (draft.saving) return 'Saving…'
  if (draft.numbering) return 'Apply or cancel the numbering first.'
  if (!isDirty(draft)) return 'There are no changes to save.'
  const bad = draft.rows.some((r) => GRID_FIELDS.some((f) => invalidAt(draft, r, f) !== null))
  return bad ? 'Fix the marked cells first.' : null
}

// ---------------------------------------------------------------- save

/** The batch request: changed rows, and only their changed fields. */
export const buildEdits = (draft: Draft): BatchEdit[] =>
  draft.rows.flatMap((row) => {
    const edits = draft.edits[row.id]
    if (!edits) return []
    const fields: BatchEdit['fields'] = {}
    for (const f of GRID_FIELDS) {
      const value = edits[f]
      if (value !== undefined) fields[f] = isNumber(f) ? Number(value) : value
    }
    return [{ track_id: row.id, file_version: row.version, fields }]
  })

export const startSave = (draft: Draft): Draft => ({ ...draft, saving: true, banner: null })

export const bannerText = (summary: string, deferred: number): string =>
  deferred > 0 ? `${summary}. ${deferred} more when playback ends.` : summary

const isGridField = (name: string | null): name is GridField =>
  (GRID_FIELDS as readonly (string | null)[]).includes(name)

/**
 * The batch's answer. Every row takes the track that came with its result, a
 * failed one too: numbers are written before titles, so a row can fail with its
 * file already changed, and a retry with the old version would be refused.
 * What was not written stays pending.
 */
export function settleSave(draft: Draft, reply: BatchReply): Draft {
  const results = new Map(reply.results.map((r) => [r.track_id, r]))
  const edits: Edits = { ...draft.edits }
  const errors: Draft['errors'] = {}
  const rows = draft.rows.map((row) => {
    const r = results.get(row.id)
    if (!r) return row
    if (r.status === 'failed') {
      const done = new Set(r.written_fields)
      edits[row.id] = Object.fromEntries(
        Object.entries(edits[row.id] ?? {}).filter(([f]) => !done.has(f))
      )
      errors[row.id] = {
        field: isGridField(r.field) ? r.field : null,
        message:
          r.reason === 'stale_file'
            ? 'This file changed since you opened it. Check the values, then save again.'
            : (r.message ?? 'Kamp couldn’t write this track.')
      }
    } else {
      delete edits[row.id]
    }
    return r.track ? toRow(r.track) : row
  })
  const failed = reply.results.some((r) => r.status === 'failed')
  return over(
    {
      ...draft,
      saving: false,
      // Undo is for what has not been written yet.
      past: [],
      future: [],
      errors,
      banner: { text: bannerText(reply.summary, reply.deferred), error: failed }
    },
    rows,
    edits
  )
}

/** No answer: the files may have been written or not, so nothing is dropped. */
export const failSave = (draft: Draft): Draft => ({
  ...draft,
  saving: false,
  banner: {
    text: 'Kamp couldn’t confirm the save. Check the values, then save again.',
    error: true
  }
})

// ---------------------------------------------------------------- keys

export type GridKey = Pick<
  KeyboardEvent,
  'key' | 'shiftKey' | 'ctrlKey' | 'metaKey' | 'altKey' | 'isComposing'
>

function undoKey(e: GridKey): 'undo' | 'redo' | null {
  const key = e.key.toLowerCase()
  if (!(e.ctrlKey || e.metaKey) || e.altKey) return null
  if (key === 'z') return e.shiftKey ? 'redo' : 'undo'
  return key === 'y' && e.ctrlKey ? 'redo' : null
}

/**
 * What a key does in a cell. *typing*: the cell holds text that is not staged
 * yet. Undo is then the browser's, one keystroke at a time, or the first Ctrl+Z
 * after a typo would take back an edit in another cell.
 */
export function cellKeyAction(
  e: GridKey,
  at: { typing: boolean; changed: boolean }
): 'next' | 'prev' | 'down' | 'up' | 'revert' | 'leave' | 'undo' | 'redo' | null {
  if (e.isComposing) return null
  const undoing = undoKey(e)
  if (undoing) return at.typing ? null : undoing
  if (e.ctrlKey || e.metaKey || e.altKey) return null
  if (e.key === 'Tab') return e.shiftKey ? 'prev' : 'next'
  if (e.key === 'Enter') return e.shiftKey ? 'up' : 'down'
  if (e.key === 'Escape') return at.typing || at.changed ? 'revert' : 'leave'
  return null
}

/** Keys that press a button or move the player, kept by a focused button. */
const BUTTON_KEYS = new Set([' ', 'Enter', 'ArrowLeft', 'ArrowRight', 'ArrowUp', 'ArrowDown'])

/** What a key does on the grid itself or its buttons. `own`: only stop it. */
export function gridKeyAction(
  e: GridKey,
  onButton: boolean
): 'exit' | 'undo' | 'redo' | 'own' | null {
  const undoing = undoKey(e)
  if (undoing) return undoing
  if (e.ctrlKey || e.metaKey || e.altKey) return null
  if (e.key === 'Escape') return 'exit'
  return onButton && BUTTON_KEYS.has(e.key) ? 'own' : null
}
