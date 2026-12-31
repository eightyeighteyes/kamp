// KAMP-846: one open review's requests. Two things can ask about the same
// review at once (the user picking a release, and a background refresh when the
// library changes), and MusicBrainz can refuse a pick. These pure transitions
// decide what each reply may change; the store only sends the requests.
//
// Rules:
// - Every request takes a new sequence number and only the latest one's reply
//   lands, so a slow read can't undo a newer pick.
// - A picked release stays picked. A plain read answers with the default
//   release, so a refresh has to pick again, and only when that costs no
//   MusicBrainz request (KAMP-808: never ask from anything but a click).
// - A refused pick changes the MusicBrainz state and nothing else: its item
//   has no release, and would blank a difference the user can still read.

import type { ReviewCandidate, ReviewItem } from './reviewView.ts'

export type ReviewEntry = {
  seq: number
  item: ReviewItem | null
  loading: boolean
  /** The last request failed (not a MusicBrainz refusal). */
  failed: boolean
  /** The release a click is waiting for, up to 20 s when it must be fetched. */
  picking: string | null
  /** The release the user chose; null shows the best match. */
  picked: string | null
  /** The release MusicBrainz refused, for the retry button. */
  refused: string | null
  /** A refresh was asked for during a pick, and still has to run. */
  queued: boolean
  note: string
  /** Why the last action on this album did not go through (KAMP-847). */
  problem: string
  /** When the MusicBrainz state arrived (Unix seconds), for its countdown. */
  receivedAt: number
}

export const EMPTY_ENTRY: ReviewEntry = {
  seq: 0,
  item: null,
  loading: false,
  failed: false,
  picking: null,
  picked: null,
  refused: null,
  queued: false,
  note: '',
  problem: '',
  receivedAt: 0
}

export const ALBUM_CHANGED_NOTE = 'This album changed, so the best match is shown again.'

const isStored = (item: ReviewItem, mbid: string): boolean =>
  item.candidates.some((c) => c.mbid === mbid && c.stored)

export type RequestPlan = { kind: 'get' } | { kind: 'pick'; mbid: string } | { kind: 'wait' }

/** What a background refresh may send. */
export function refreshPlan(e: ReviewEntry): RequestPlan {
  if (e.picking !== null) return { kind: 'wait' }
  if (e.picked !== null && e.item && isStored(e.item, e.picked)) {
    return { kind: 'pick', mbid: e.picked }
  }
  return { kind: 'get' }
}

/** What the retry button sends. It is a click, so it may ask MusicBrainz. */
export function retryPlan(e: ReviewEntry): RequestPlan {
  return e.refused !== null ? { kind: 'pick', mbid: e.refused } : refreshPlan(e)
}

/** A background request: what is on screen stays. */
export const startGet = (e: ReviewEntry, seq: number): ReviewEntry => ({
  ...e,
  seq,
  loading: true
})

export const startPick = (e: ReviewEntry, seq: number, mbid: string): ReviewEntry => ({
  ...e,
  seq,
  picking: mbid,
  failed: false,
  note: '',
  problem: ''
})

const settled = { loading: false, failed: false, picking: null, refused: null, queued: false }

/** A plain read's reply: the review with its default release. */
export function landItem(e: ReviewEntry, seq: number, item: ReviewItem, now: number): ReviewEntry {
  if (seq !== e.seq) return e
  const next = { ...e, ...settled, refused: e.refused, receivedAt: now }
  if (item.musicbrainz.available) next.refused = null
  if (e.picked === null || e.item === null) return { ...next, item }
  // A release that was fetched for the user. Showing the default instead
  // would silently undo their choice, so keep it for as long as it is still
  // a difference against the album as it is now.
  if (JSON.stringify(item.tracks) === JSON.stringify(e.item.tracks)) {
    return {
      ...next,
      item: {
        ...e.item,
        reasons: item.reasons,
        status: item.status,
        musicbrainz: item.musicbrainz,
        check: item.check
      }
    }
  }
  return { ...next, item, picked: null, note: ALBUM_CHANGED_NOTE }
}

/** A pick's reply, the user's or a refresh's. */
export function landPick(e: ReviewEntry, seq: number, item: ReviewItem, now: number): ReviewEntry {
  if (seq !== e.seq) return e
  return { ...e, ...settled, item, picked: e.picking ?? e.picked, receivedAt: now }
}

/** 503: MusicBrainz is limited or offline. */
export function landRefusal(
  e: ReviewEntry,
  seq: number,
  mbid: string,
  refusal: { retryAfter: number; item: ReviewItem | null },
  now: number
): ReviewEntry {
  if (seq !== e.seq) return e
  return {
    ...e,
    ...settled,
    refused: mbid,
    receivedAt: now,
    item: e.item && {
      ...e.item,
      // Local-only: MusicBrainz's own reasons can't be checked again now.
      reasons: refusal.item?.reasons ?? e.item.reasons,
      musicbrainz: { available: false, retry_after: refusal.retryAfter }
    }
  }
}

export function landFailure(e: ReviewEntry, seq: number): ReviewEntry {
  if (seq !== e.seq) return e
  return { ...e, ...settled, refused: e.refused, failed: true }
}

// ---------------------------------------------------------------- accept (KAMP-847)
// An accept takes a sequence number too: a read sent before it describes the
// album before the write, and must not land over the reply.

export const startAccept = (e: ReviewEntry, seq: number): ReviewEntry => ({
  ...e,
  seq,
  loading: false,
  queued: false,
  note: '',
  problem: ''
})

/** Some tracks failed. The item's default release is the one that was written,
 * so nothing is picked any more and a retry stays on it. */
export function landPartial(
  e: ReviewEntry,
  seq: number,
  item: ReviewItem,
  now: number
): ReviewEntry {
  if (seq !== e.seq) return e
  return { ...e, ...settled, item, picked: null, receivedAt: now }
}

/** Nothing was written: *item* is the new difference for the same release. */
export function landChanged(
  e: ReviewEntry,
  seq: number,
  item: ReviewItem,
  problem: string,
  now: number
): ReviewEntry {
  if (seq !== e.seq) return e
  return { ...e, ...settled, item, problem, receivedAt: now }
}

export const landProblem = (e: ReviewEntry, seq: number, problem: string): ReviewEntry =>
  seq !== e.seq ? e : { ...e, ...settled, refused: e.refused, problem }

/**
 * Whether *c* can be chosen now. A stored release always can. One that must be
 * fetched waits for the running fetch (the daemon takes one at a time) and for
 * the cooldown, of which *cooldownLeft* seconds remain.
 */
export function canPick(e: ReviewEntry, c: ReviewCandidate, cooldownLeft: number): boolean {
  if (c.stored) return true
  if (e.picking !== null) return false
  const mb = e.item?.musicbrainz
  return !mb || mb.available || cooldownLeft <= 0
}
