// KAMP-846: the Needs Review view. The shapes the Review API returns
// (kamp_core/review_api.py) and the pure decisions the view makes about them:
// which row is selected, what a detail row says, what counts as matching. Kept
// out of the components so `node --test` covers them without a renderer.
// What happens when replies arrive late or refused is in reviewEntry.ts.

import { fieldLabel } from './recheck.ts'

export type ReviewReason = { code: string; text: string }

export type ReviewRow = {
  id: number
  album_artist: string
  album: string
  outcome: string
  /** Most severe first. */
  reasons: ReviewReason[]
  primary_reason: string
  /** The best match's score, 0..1; null when nothing matched. */
  confidence: number | null
  track_count: number
  differing_fields: number
  art_track_id: number | null
  status: string
  resolution: string | null
  dropped_reason: string | null
}

export type ReviewGroup = { reason: string; text: string; items: ReviewRow[] }

export type ReviewFilter = 'open' | 'dismissed'

export type ReviewList = { status: string; groups: ReviewGroup[]; total: number }

export type ReviewValue = string | number | null

export type ReviewTrack = {
  id: number
  title: string
  artist: string
  album_artist: string
  album: string
  genre: string
  label: string
  release_date: string
  mb_release_id: string
  mb_recording_id: string
  track_number: number
  disc_number: number
}

export type ReviewCandidate = {
  mbid: string
  title: string
  artist: string
  track_count: number
  year: string
  label: string
  country: string
  score: number | null
  evidence: number | null
  /** False: showing it costs one MusicBrainz request. */
  stored: boolean
}

export type ReviewTrackProposal = {
  track_id: number
  placed: boolean
  changes: { field: string; current: ReviewValue; proposed: ReviewValue }[]
  kept: string[]
  matches: string[]
}

export type ReviewTrackResult = {
  track_id: number
  status: string
  message: string
}

export type ReviewItem = ReviewRow & {
  tracks: ReviewTrack[]
  candidates: ReviewCandidate[]
  selected_mbid: string
  proposal: {
    release_mbid: string
    token: string
    empty: boolean
    tracks: ReviewTrackProposal[]
  }
  proposal_token: string
  changes: {
    track_id: number
    field: string
    previous: ReviewValue
    new: ReviewValue
    undoable: boolean
  }[]
  not_undoable: string[]
  /** What the last accept did, per track; null when none is standing. */
  last_apply: ReviewTrackResult[] | null
  last_undo: unknown
  musicbrainz: { available: boolean; retry_after: number }
  check?: { ok: boolean; code: string | null; message: string | null }
}

// ---------------------------------------------------------------- the list

/** The rows in the order they are drawn. The server's order is the one rule. */
export function flattenGroups(groups: readonly ReviewGroup[]): ReviewRow[] {
  return groups.flatMap((g) => g.items)
}

/** The row *delta* away, stopping at the ends; the first row when none is selected. */
export function stepSelection(
  ids: readonly number[],
  selected: number | null,
  delta: 1 | -1
): number | null {
  if (ids.length === 0) return null
  const at = selected === null ? -1 : ids.indexOf(selected)
  if (at < 0) return ids[0]
  return ids[Math.min(ids.length - 1, Math.max(0, at + delta))]
}

/**
 * What stays selected when the list is replaced. A selected row that left hands
 * over to the next one below it, else the nearest above, so working down the
 * list keeps moving down. Each removal moves it once and picks a listed row, so
 * a detail read that marks its own review stale can't loop.
 */
export function selectionAfter(
  before: readonly number[],
  after: readonly number[],
  selected: number | null
): number | null {
  if (after.length === 0) return null
  if (selected === null) return after[0]
  const listed = new Set(after)
  if (listed.has(selected)) return selected
  const at = before.indexOf(selected)
  if (at < 0) return after[0]
  const next = before.slice(at + 1).find((id) => listed.has(id))
  const previous = before.slice(0, at).findLast((id) => listed.has(id))
  return next ?? previous ?? after[0]
}

/** Whole percent, rounded down: 100% means exact, never "nearly". */
export function confidencePercent(confidence: number | null): number | null {
  if (confidence === null) return null
  if (confidence >= 1) return 100
  // The nudge undoes binary rounding (0.29 * 100 = 28.999…), not real gaps.
  return Math.min(99, Math.max(0, Math.floor(confidence * 100 + 1e-9)))
}

// A review is often about exactly these being blank.
export const artistLabel = (r: { album_artist: string }): string =>
  r.album_artist.trim() || 'Unknown artist'
export const albumLabel = (r: { album: string }): string => r.album.trim() || 'Untitled album'

const count = (n: number, one: string, many: string): string => `${n} ${n === 1 ? one : many}`

export function differText(fields: number): string {
  if (fields === 0) return 'No fields differ'
  return count(fields, 'field differs', 'fields differ')
}

/** A row's accessible name: everything it shows, in reading order. */
export function optionLabel(r: ReviewRow): string {
  const percent = confidencePercent(r.confidence)
  return [
    `${artistLabel(r)}, ${albumLabel(r)}`,
    r.reasons.map((x) => x.text).join(', '),
    percent === null ? 'No match to score' : `Confidence ${percent}%`,
    differText(r.differing_fields)
  ]
    .filter(Boolean)
    .map((part) => `${part}.`)
    .join(' ')
}

export const badgeText = (open: number): string =>
  open <= 0 ? '' : open > 999 ? '999+' : String(open)

export type ReviewPaneState = 'loading' | 'failed' | 'empty' | 'rows'

/**
 * Rows already held win over a failed refresh. With none, a failure is shown as
 * one: "Nothing to review" must only ever come from an answer that said so.
 */
export function reviewPaneState(s: {
  loaded: boolean
  failed: boolean
  rowCount: number
}): ReviewPaneState {
  if (s.rowCount > 0) return 'rows'
  if (s.failed) return 'failed'
  return s.loaded ? 'empty' : 'loading'
}

const REASON_DETAIL: Record<string, string> = {
  no_track_numbers: 'The files have no track numbers, so Kamp can’t tell which track is which.',
  year_conflict: 'The tracks carry more than one year. One album usually has one.',
  low_confidence_match:
    'The closest release on MusicBrainz differs from your files in several ways.',
  no_match_found: 'MusicBrainz has no release that looks like these files.',
  several_close_matches: 'More than one release fits about equally well, often another edition.',
  missing_artist_or_album: 'A track has no album title or album artist, or Kamp had to guess it.',
  incomplete_tracklist: 'The release has tracks that you don’t have files for.',
  unknown_tracks_present: 'Kamp could not read at least one of the files.',
  album_search_only: 'The files gave no other clue, so only the album name was matched.',
  lookup_failed: 'Kamp could not reach MusicBrainz when it checked this album.',
  lookup_refused: 'MusicBrainz turned the request down when Kamp checked this album.',
  user_edit_kept: 'MusicBrainz differs from something you edited, and Kamp left your edit alone.'
}

/** One sentence on what a reason means, or '' for a code this build doesn't know. */
export const reasonDetail = (code: string): string => REASON_DETAIL[code] ?? ''

// ---------------------------------------------------------------- detail rows

// The two MusicBrainz IDs are one thing to a reader ("which release is this"),
// so they are one row and one count, here and in the server's differing_fields.
const MBID = 'mbid'
const fieldKey = (field: string): string =>
  field === 'mb_release_id' || field === 'mb_recording_id' ? MBID : field

const FIELD_ORDER = [
  'album_artist',
  'album',
  'release_date',
  'label',
  'genre',
  'disc_number',
  'track_number',
  'title',
  'artist',
  MBID
]

// The names Re-check has no words for, or uses for something else. The rest
// (album, album artist) are its words, so the two screens agree.
const REVIEW_FIELD_LABELS: Record<string, string> = {
  release_date: 'Date',
  label: 'Label',
  genre: 'Genre',
  title: 'Title',
  artist: 'Artist',
  track_number: 'Track number',
  disc_number: 'Disc number',
  [MBID]: 'MusicBrainz IDs'
}

const reviewFieldLabel = (key: string): string => REVIEW_FIELD_LABELS[key] ?? fieldLabel(key)

const byFieldOrder = (a: string, b: string): number => {
  const at = (key: string): number => {
    const i = FIELD_ORDER.indexOf(key)
    return i < 0 ? FIELD_ORDER.length : i
  }
  return at(a) - at(b) || a.localeCompare(b)
}

/** A blank for null, '' and 0: track number 0 means "none" in the library. */
const shown = (v: ReviewValue): string => (v ? String(v) : '')

export type DetailRow = {
  /** Unique in one list of rows. */
  id: string
  label: string
  /** '' when every track shares the change; else which tracks it is about. */
  scope: string
  a11yName: string
  current: string
  proposed: string
}

function trackName(t: ReviewTrack | undefined, multiDisc: boolean): string {
  if (!t) return 'A removed track'
  if (!t.track_number) return `“${t.title.trim() || 'Untitled'}”`
  return multiDisc && t.disc_number
    ? `Disc ${t.disc_number}, track ${t.track_number}`
    : `Track ${t.track_number}`
}

function namer(item: ReviewItem): (id: number) => string {
  const byId = new Map(item.tracks.map((t) => [t.id, t]))
  const multiDisc = new Set(item.tracks.map((t) => t.disc_number || 1)).size > 1
  return (id) => trackName(byId.get(id), multiDisc)
}

/**
 * *entries* in the order the album plays. The API lists tracks by id, and ids
 * follow the scan, which reads files in no particular order. A track with no
 * number has no place in that order, so it comes last.
 */
function inAlbumOrder<T>(item: ReviewItem, entries: readonly T[], idOf: (entry: T) => number): T[] {
  const place = (t: ReviewTrack): number =>
    t.track_number ? (t.disc_number || 1) * 1e6 + t.track_number : Infinity
  const at = new Map(item.tracks.map((t) => [t.id, place(t)]))
  const placeOf = (entry: T): number => at.get(idOf(entry)) ?? Infinity
  return [...entries].sort((a, b) => {
    const [x, y] = [placeOf(a), placeOf(b)]
    return x === y ? idOf(a) - idOf(b) : x - y
  })
}

type Change = { trackId: number; field: string; from: ReviewValue; to: ReviewValue }

/**
 * One row per field and pair of values. Only a change EVERY track shares may
 * read as album-wide; one track's wrong year must name the track, or the row
 * says something false about the other eleven.
 */
function groupChanges(item: ReviewItem, changes: readonly Change[]): DetailRow[] {
  const total = item.tracks.length
  const name = namer(item)
  const fields = new Map<string, Change[]>()
  for (const c of inAlbumOrder(item, changes, (x) => x.trackId)) {
    const key = fieldKey(c.field)
    fields.set(key, [...(fields.get(key) ?? []), c])
  }
  const rows: DetailRow[] = []
  for (const key of [...fields.keys()].sort(byFieldOrder)) {
    const all = fields.get(key) ?? []
    const groups = new Map<string, { from: string; to: string; ids: Set<number> }>()
    for (const c of all) {
      // IDs have nothing to compare by eye: one group, described in words.
      const from = key === MBID ? '' : shown(c.from)
      const to = key === MBID ? '' : shown(c.to)
      const pair = JSON.stringify([from, to])
      const group = groups.get(pair) ?? { from, to, ids: new Set<number>() }
      group.ids.add(c.trackId)
      groups.set(pair, group)
    }
    for (const { from, to, ids } of groups.values()) {
      const [first] = ids
      const scope =
        ids.size >= total ? '' : ids.size === 1 ? name(first) : `${ids.size} of ${total} tracks`
      const label = reviewFieldLabel(key)
      rows.push({
        id: `${key}:${rows.length}`,
        label,
        scope,
        a11yName: scope ? `${label}, ${scope}` : label,
        current: key === MBID ? (all.some((c) => c.from) ? 'Other IDs' : '') : from,
        proposed: key === MBID ? 'IDs for this release' : to
      })
    }
  }
  return rows
}

/** What the shown release would change. */
export function detailRows(item: ReviewItem): DetailRow[] {
  return groupChanges(
    item,
    item.proposal.tracks.flatMap((t) =>
      t.changes.map((c) => ({
        trackId: t.track_id,
        field: c.field,
        from: c.current,
        to: c.proposed
      }))
    )
  )
}

/** What Kamp already wrote and has not undone. */
export function appliedRows(item: ReviewItem): DetailRow[] {
  return groupChanges(
    item,
    item.changes
      .filter((c) => c.undoable)
      .map((c) => ({ trackId: c.track_id, field: c.field, from: c.previous, to: c.new }))
  )
}

export type MatchingField = { key: string; label: string; value: string }

/**
 * The fields the release agrees with on every track it speaks about. A field
 * that differs, or was kept because the user edited it, on any track is not one.
 */
export function matchingFields(item: ReviewItem): MatchingField[] {
  const matched = new Set<string>()
  const not = new Set<string>()
  for (const t of item.proposal.tracks) {
    for (const f of t.matches) matched.add(fieldKey(f))
    for (const c of t.changes) not.add(fieldKey(c.field))
    for (const f of t.kept) not.add(fieldKey(f))
  }
  return [...matched]
    .filter((key) => !not.has(key))
    .sort(byFieldOrder)
    .map((key) => {
      const value = (): string => {
        if (key === MBID) return 'Same release'
        const values = new Set(item.tracks.map((t) => shown(t[key as keyof ReviewTrack] ?? null)))
        return values.size === 1 ? [...values][0] : 'varies by track'
      }
      return { key, label: reviewFieldLabel(key), value: value() }
    })
}

/** The fields left alone because the user edited them, e.g. "Title (2 of 4 tracks)". */
export function keptSummary(item: ReviewItem): string[] {
  const kept = new Map<string, number>()
  for (const t of item.proposal.tracks) {
    for (const key of new Set(t.kept.map(fieldKey))) kept.set(key, (kept.get(key) ?? 0) + 1)
  }
  const total = item.tracks.length
  return [...kept.keys()].sort(byFieldOrder).map((key) => {
    const n = kept.get(key) ?? 0
    const label = reviewFieldLabel(key)
    return n >= total ? label : `${label} (${n} of ${total} tracks)`
  })
}

/** Tracks the shown release has no place for; [] when there is no release. */
export function unplacedTracks(item: ReviewItem): string[] {
  if (!item.proposal.release_mbid) return []
  const name = namer(item)
  const unplaced = item.proposal.tracks.filter((t) => !t.placed)
  return inAlbumOrder(item, unplaced, (t) => t.track_id).map((t) => name(t.track_id))
}

/**
 * The tracks the last accept could not write (KAMP-847). *total* is the tracks
 * it tried. From the review itself, so it is still there after a restart.
 */
export function failedTracks(item: ReviewItem): {
  total: number
  failed: { id: number; name: string; message: string }[]
} {
  const results = item.last_apply ?? []
  const name = namer(item)
  return {
    total: results.length,
    failed: inAlbumOrder(
      item,
      results.filter((r) => r.status === 'failed'),
      (r) => r.track_id
    ).map((r) => ({ id: r.track_id, name: name(r.track_id), message: r.message }))
  }
}

// ---------------------------------------------------------------- candidates

/** An older review stored only the runner-up's score, so its name is unknown. */
export const candidateTitle = (c: ReviewCandidate): string =>
  c.title.trim() || 'Another close match'

/** What tells editions apart; only the facts the candidate has. */
export function candidateFacts(c: ReviewCandidate): string[] {
  return [
    c.year,
    c.country,
    c.label,
    c.track_count > 0 ? count(c.track_count, 'track', 'tracks') : ''
  ].filter(Boolean)
}

/** Where the release the shown difference belongs to sits in the strip, or -1. */
export const candidateIndex = (item: ReviewItem): number =>
  item.selected_mbid ? item.candidates.findIndex((c) => c.mbid === item.selected_mbid) : -1
