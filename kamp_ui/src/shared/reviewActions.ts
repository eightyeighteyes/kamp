// KAMP-847: acting on the Needs Review list. The pure rules: what a key does,
// whether an album may be accepted, where the selection goes next, what a reply
// means, and what Undo takes back. The store sends the requests and the
// components draw; `node --test` covers this without either.

import { canPick } from './reviewEntry.ts'
import type { ReviewEntry } from './reviewEntry.ts'
import type { ReviewGroup, ReviewItem } from './reviewView.ts'

// ---------------------------------------------------------------- order

/** The skipped group's key. Not a reason code, so it can't meet a real group. */
export const SKIPPED = 'skipped'

/**
 * The groups as they are shown: albums the user skipped go last, in the order
 * they were skipped. Everything that walks the list (keys, selection, focus)
 * must walk this, not the server's order.
 */
export function arrange(groups: readonly ReviewGroup[], skipped: readonly number[]): ReviewGroup[] {
  const at = new Map(skipped.map((id, i) => [id, i]))
  const last = groups.flatMap((g) => g.items.filter((r) => at.has(r.id)))
  if (last.length === 0) return [...groups]
  const kept = groups
    .map((g) => ({ ...g, items: g.items.filter((r) => !at.has(r.id)) }))
    .filter((g) => g.items.length > 0)
  last.sort((a, b) => (at.get(a.id) ?? 0) - (at.get(b.id) ?? 0))
  return [...kept, { reason: SKIPPED, text: 'Skipped', items: last }]
}

/**
 * Where the selection goes when *current* is acted on: the next row below that
 * isn't being written, else the nearest above, else nowhere.
 */
export function advance(
  ids: readonly number[],
  current: number,
  busy: ReadonlySet<number>
): number | null {
  const at = ids.indexOf(current)
  const free = (id: number): boolean => id !== current && !busy.has(id)
  return ids.slice(at + 1).find(free) ?? ids.slice(0, Math.max(0, at)).findLast(free) ?? null
}

/** Several selected rows. Ids, not ends: a row that arrives between them later
 * was never chosen and must not join a batch. */
export type ReviewRange = { anchor: number | null; range: number[] }
export const NO_RANGE: ReviewRange = { anchor: null, range: [] }

export function rangeTo(
  ids: readonly number[],
  r: ReviewRange,
  selected: number,
  to: number
): ReviewRange & { selected: number } {
  const anchor = r.anchor !== null && ids.includes(r.anchor) ? r.anchor : selected
  const [a, b] = [ids.indexOf(anchor), ids.indexOf(to)].sort((x, y) => x - y)
  if (a === b || a < 0) return { ...NO_RANGE, selected: to }
  return { anchor, range: ids.slice(a, b + 1), selected: to }
}

export function extendRange(
  ids: readonly number[],
  r: ReviewRange,
  selected: number,
  delta: 1 | -1
): ReviewRange & { selected: number } {
  const to = ids[ids.indexOf(selected) + delta]
  return to === undefined ? { ...r, selected } : rangeTo(ids, r, selected, to)
}

// ---------------------------------------------------------------- keys

export type ReviewKey = Pick<
  KeyboardEvent,
  'key' | 'metaKey' | 'ctrlKey' | 'altKey' | 'shiftKey' | 'repeat'
>

export type KeyContext = {
  /** Focus is in the list. */
  inList: boolean
  /** Focus is on a button or another control that has its own Enter. */
  onControl: boolean
  /** The Dismissed filter is on. */
  dismissed: boolean
  drawerOpen: boolean
  hasRange: boolean
}

export type KeyAction =
  | 'down'
  | 'up'
  | 'extend-down'
  | 'extend-up'
  | 'accept'
  | 'next-release'
  | 'edit'
  | 'skip'
  | 'dismiss'
  | 'restore'
  | 'undo'
  | 'clear-range'
  | 'close-drawer'
  /** Prevent the default and do nothing. */
  | 'block'

/**
 * A key still held from an earlier press, that would press a focused button
 * again. Every accept writes files, and each one moves on to the next album, so
 * a held Enter would file a run of them.
 */
export const isHeldPress = (e: Pick<ReviewKey, 'key' | 'repeat'>): boolean =>
  e.repeat && (e.key === 'Enter' || e.key === ' ')

const OPEN_KEYS: Record<string, KeyAction> = {
  enter: 'accept',
  c: 'next-release',
  e: 'edit',
  s: 'skip',
  d: 'dismiss'
}
const DISMISSED_KEYS: Record<string, KeyAction> = { r: 'restore' }

export function keyAction(e: ReviewKey, at: KeyContext): KeyAction | null {
  const key = e.key.toLowerCase()
  if (key === 'enter' && e.repeat) return 'block'
  const command = e.metaKey || e.ctrlKey
  if (command && key === 'z' && !e.altKey && !e.shiftKey) return e.repeat ? null : 'undo'
  if (command || e.altKey) return null
  // Up and Down belong to whatever has focus: in the detail they scroll it.
  const arrow = at.inList && (key === 'arrowdown' ? 'down' : key === 'arrowup' ? 'up' : null)
  if (e.shiftKey) return arrow && !at.dismissed ? `extend-${arrow}` : null
  if (arrow) return arrow
  if (key === 'j') return 'down'
  if (key === 'k') return 'up'
  if (key === 'escape') {
    return at.hasRange ? 'clear-range' : at.drawerOpen ? 'close-drawer' : null
  }
  if (e.repeat || (key === 'enter' && at.onControl)) return null
  return (at.dismissed ? DISMISSED_KEYS : OPEN_KEYS)[key] ?? null
}

// ---------------------------------------------------------------- accept

/**
 * Why the album on screen can't be accepted now, or null when it can. The
 * server would still take a stored release during a cooldown: holding back
 * MusicBrainz's values then is this rule's alone (the ticket's decision).
 */
export function acceptBlock(
  e: ReviewEntry | undefined,
  cooldownLeft: number,
  busy: boolean
): string | null {
  if (busy) return 'Kamp is still writing this album.'
  if (!e?.item) return e?.failed ? 'Kamp couldn’t load this album.' : 'Still loading this album.'
  if (e.picking !== null) return 'Waiting for MusicBrainz.'
  const { item } = e
  if (item.status !== 'open') return 'This album changed since Kamp looked at it.'
  if (item.check && !item.check.ok) {
    return item.check.message ?? 'This album changed since Kamp looked at it.'
  }
  // A flagged album's own fix already landed, so it can be filed as it is.
  if (!item.proposal.release_mbid && item.outcome === 'hold') return 'There’s no release to accept.'
  if (!item.musicbrainz.available && cooldownLeft > 0 && !item.proposal.empty) {
    return `MusicBrainz is unavailable. Try again in ${cooldownLeft}s.`
  }
  return null
}

/** The release C shows next, or null when there is no other to show now. */
export function nextCandidate(e: ReviewEntry, cooldownLeft: number): string | null {
  const item = e.item
  if (!item) return null
  const at = item.candidates.findIndex((c) => c.mbid === item.selected_mbid)
  const others = [...item.candidates.slice(at + 1), ...item.candidates.slice(0, Math.max(0, at))]
  return others.find((c) => canPick(e, c, cooldownLeft))?.mbid ?? null
}

// ---------------------------------------------------------------- replies

type TrackResult = { track_id: number; status: string; written?: string[] }

export type ActionReply = {
  ok: boolean
  status: number
  body: {
    status?: string
    results?: TrackResult[]
    message?: string
    code?: string
    detail?: unknown
    retry_after?: number
    item?: ReviewItem
  }
}

export type AcceptOutcome =
  /** Done: the row leaves. *wrote*: it changed files, so Undo must too. */
  | { kind: 'filed'; wrote: boolean }
  /** Some tracks failed: the row stays, with the item as it is now. */
  | { kind: 'partial'; wrote: boolean; item: ReviewItem }
  /** Nothing was written: the differences are new ones. Never sent again by itself. */
  | { kind: 'changed'; message: string; item: ReviewItem }
  /** The album is no longer under review: the row leaves. */
  | { kind: 'dropped'; message: string }
  | { kind: 'limited'; retryAfter: number }
  | { kind: 'refused'; message: string }

const REFUSED = 'Kamp couldn’t do that. Nothing was changed.'

// By `code`, not HTTP status: a 404 can be a release MusicBrainz doesn't have,
// and a 503 the review store being away.
export function acceptOutcome({ ok, status, body }: ActionReply): AcceptOutcome {
  const { code, item } = body
  const message = body.message || REFUSED
  if (ok) {
    const wrote = (body.results ?? []).some((r) => (r.written ?? []).length > 0)
    if (body.status === 'resolved') return { kind: 'filed', wrote }
    return item ? { kind: 'partial', wrote, item } : { kind: 'refused', message }
  }
  if (code === 'musicbrainz_unavailable') {
    return { kind: 'limited', retryAfter: body.retry_after ?? 0 }
  }
  if (status === 404 && code === undefined) {
    return { kind: 'dropped', message: 'This album is no longer under review.' }
  }
  if (code === 'review_dropped' || (item && item.status !== 'open')) {
    return { kind: 'dropped', message }
  }
  if (status === 409 && item) return { kind: 'changed', message, item }
  return { kind: 'refused', message }
}

export type UndoOutcome =
  | { kind: 'undone'; problems: number; listed: boolean }
  /** *again*: the same undo may work later. */
  | { kind: 'refused'; code: string; message: string; again: boolean }

const MAY_WORK_LATER = new Set([
  'files_changed',
  'accept_in_progress',
  'undo_in_progress',
  'recheck_in_progress'
])

export function undoOutcome({ ok, body }: ActionReply): UndoOutcome {
  if (!ok) {
    const code = body.code ?? ''
    return {
      kind: 'refused',
      code,
      message: body.message || REFUSED,
      again: MAY_WORK_LATER.has(code)
    }
  }
  const back = new Set(['restored', 'already'])
  return {
    kind: 'undone',
    problems: (body.results ?? []).filter((r) => !back.has(r.status)).length,
    listed: body.status === 'open'
  }
}

// ---------------------------------------------------------------- the undo stack

/**
 * How one album's action is taken back. `undo` restores what the accept wrote,
 * `reopen` is for an accept that wrote nothing: asking `undo` for that would be
 * asking to revert something the accept never did.
 */
export type UndoCall = 'undo' | 'reopen' | 'restore' | 'unskip'
/** `call` is null until the action's own reply says which one it is. */
export type UndoStep = { id: number; call: UndoCall | null }
/** One action of the user's; a batch is one. */
export type UndoEntry = { key: number; undoing: boolean; steps: UndoStep[] }

/**
 * Pushed at the key press, before any reply. Otherwise an Undo pressed while
 * the write is still running would take back the action before it.
 */
export const pushUndo = (
  stack: readonly UndoEntry[],
  key: number,
  ids: readonly number[]
): UndoEntry[] => [...stack, { key, undoing: false, steps: ids.map((id) => ({ id, call: null })) }]

export const dropUndo = (stack: readonly UndoEntry[], key: number): UndoEntry[] =>
  stack.filter((e) => e.key !== key)

export const markUndoing = (
  stack: readonly UndoEntry[],
  key: number,
  undoing: boolean
): UndoEntry[] => stack.map((e) => (e.key === key ? { ...e, undoing } : e))

export const latestUndo = (stack: readonly UndoEntry[]): UndoEntry | null =>
  stack.findLast((e) => !e.undoing) ?? null

/**
 * The reply for *id* landed: *call* takes it back, or null when there is
 * nothing to take back. The API adds up what an album's accepts wrote until
 * they are undone together, so a retry's entry replaces the first try's.
 */
export function settleUndo(
  stack: readonly UndoEntry[],
  key: number,
  id: number,
  call: UndoCall | null
): UndoEntry[] {
  const earlier = stack.some(
    (e) => e.key !== key && e.steps.some((s) => s.id === id && s.call === 'undo')
  )
  const settled = call === 'reopen' && earlier ? 'undo' : call
  return stack
    .map((e) => ({
      ...e,
      steps:
        e.key === key
          ? e.steps.flatMap((s) => (s.id !== id ? [s] : settled ? [{ id, call: settled }] : []))
          : e.steps.filter((s) => !(settled === 'undo' && s.id === id && s.call === 'undo'))
    }))
    .filter((e) => e.steps.length > 0)
}

// ---------------------------------------------------------------- toasts

export type ReviewToast = {
  key: number
  text: string
  /** The undo entry its button takes back; null for a plain message. */
  undoKey: number | null
}
export type ReviewToasts = { shown: ReviewToast | null; waiting: ReviewToast | null }

/** A message never replaces an Undo button: it waits until that has expired. */
export function offerToast(t: ReviewToasts, toast: ReviewToast): ReviewToasts {
  const undoShown = t.shown !== null && t.shown.undoKey !== null
  if (toast.undoKey === null) {
    return undoShown ? { ...t, waiting: toast } : { shown: toast, waiting: null }
  }
  return { shown: toast, waiting: undoShown ? t.waiting : t.shown }
}

export const expireToast = (t: ReviewToasts, key: number): ReviewToasts =>
  t.shown?.key === key ? { shown: t.waiting, waiting: null } : t

// ---------------------------------------------------------------- words

const albums = (n: number): string => (n === 1 ? '1 album' : `${n} albums`)

export const filedText = (verb: string, left: number): string =>
  `${verb}. ${left === 0 ? 'None' : left} left.`

export const batchText = (verb: string, filed: number, left: number): string =>
  left === 0
    ? `${verb} ${filed}.`
    : `${verb} ${filed}. ${left} still ${left === 1 ? 'needs' : 'need'} you.`

export type BatchAction = 'accept' | 'dismiss'

export function confirmText(
  action: BatchAction,
  count: number
): { title: string; body: string; confirm: string } {
  const verb = action === 'accept' ? 'Accept' : 'Dismiss'
  return {
    title: `${verb} ${albums(count)}?`,
    body:
      action === 'accept'
        ? 'Kamp will write the best match’s tags, or the release you chose.'
        : 'They leave this list, and their files stay as they are.',
    confirm: `${verb} ${count}`
  }
}

export const leftListText = (n: number): string =>
  n === 1
    ? 'This album changed, so it’s off the list.'
    : `${n} albums changed, so they’re off the list.`

/** *listed* albums came back; *problems* tracks could not be put back. */
export function undoneText(listed: number, problems: number): string {
  if (problems > 0) {
    const tracks = problems === 1 ? '1 track' : `${problems} tracks`
    return `Undone, except for ${tracks} that Kamp couldn’t put back.`
  }
  if (listed === 0) return 'Undone. A newer review has this album now.'
  return listed === 1
    ? 'Undone. The album is back on the list.'
    : `Undone. ${albums(listed)} are back on the list.`
}

// ---------------------------------------------------------------- the queue

/** Runs jobs one at a time in the order given. A job that throws is over; the
 * next one still runs. */
export function serialQueue(): (job: () => Promise<void>) => Promise<void> {
  let tail: Promise<void> = Promise.resolve()
  return (job) => {
    tail = tail.then(job).catch(() => undefined)
    return tail
  }
}
