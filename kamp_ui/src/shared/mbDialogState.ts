/**
 * The MusicBrainz dialog's decisions (KAMP-844), as pure functions: which rows
 * exist, which ones a bulk choice may set, what the filter hides, what the
 * keys do. The component only renders these and holds state. No React and no
 * renderer imports: this runs under `node --test` with native type stripping,
 * so the input shapes are structural minimums the renderer's types satisfy.
 */

import { albumFieldComparison, artistDiffers, doubtsPair, pairTracks } from './mbCompare.ts'
import type { AlbumFieldId, Choice, MBTrackApply, Selection, TrackChoices } from './mbCompare.ts'

/** The modal's choices: album fields by name, the tracks' by local track id. */
export type DialogSelection = { album: Selection } & TrackChoices
export type SelGroup = keyof DialogSelection

export type BulkState = 'local' | 'mb' | 'mixed' | 'none'

export type DialogRow = {
  /** Stable and unique: React key and harness hook. */
  id: string
  section: 'album' | 'tracks'
  kind: 'field' | 'sub' | 'unmatched' | 'more'
  /** Where the row's choice lives. Absent on every read-only row. */
  sel?: { group: SelGroup; key: string }
  /** The local track id a track row belongs to, for the diffs-only filter. */
  track?: number
  label: string
  a11yName: string
  local: string
  mb: string
  differs: boolean
  /**
   * Counted in "N differ", set by a bulk choice, and written by Apply when MB
   * is chosen: it differs AND MusicBrainz has a value to write.
   */
  applicable: boolean
  /** A number difference that may mean a wrong pairing. Always shown. */
  loud: boolean
  /** MusicBrainz-only information (nothing local to compare). Always shown. */
  info: boolean
  /** Each local value with its track count, when the album is split. */
  breakdown: Array<{ value: string; count: number }>
}

export type DialogRows = {
  album: DialogRow[]
  tracks: DialogRow[]
  moreAlbum: DialogRow[]
  moreTracks: DialogRow[]
}

type LocalTrackLike = {
  id: number
  disc_number: number
  track_number: number
  title: string
  artist: string
  album: string
  album_artist: string
  release_date: string
  label: string
}

type AlbumValuesLike = {
  title: string
  album_artist: string
  release_date: string
  label: string
}

type ReleaseLike = AlbumValuesLike & {
  release_group_mbid: string
  original_date: string
  total_discs: number
  tracks: Array<{
    disc_number: number
    track_number: number
    title: string
    artist: string
    total_tracks: number
  }>
}

// Lives here, not in the component: react-refresh rejects a component file
// that also exports constants.
export const ALBUM_FIELDS: readonly AlbumFieldId[] = [
  'title',
  'album_artist',
  'release_date',
  'label'
]

export const ALBUM_FIELD_LABELS: Record<AlbumFieldId, string> = {
  title: 'Album',
  album_artist: 'Artist',
  release_date: 'Release Date',
  label: 'Label'
}

// Names for assistive tech: "Artist" alone would be ambiguous between the
// album artist and a track's artist.
export const ALBUM_FIELD_A11Y_NAMES: Record<AlbumFieldId, string> = {
  title: 'Album title',
  album_artist: 'Album artist',
  release_date: 'Release date',
  label: 'Label'
}

export const SPLIT_TEXT = 'differs across tracks'
export const NOT_STORED = 'not stored'

export function trackLabel(t: { disc_number: number; track_number: number }): string {
  // 0 is the library's "no number".
  if (t.track_number < 1) return '–'
  return `${t.disc_number > 1 ? `${t.disc_number}-` : ''}${t.track_number}`
}

/** A number as text; 0 is none. */
const numberText = (n: number): string => (n > 0 ? String(n) : '')

// The library stores 0 for "no disc number"; it is disc 1 for counting.
const discOf = (d: number): number => (d > 0 ? d : 1)

const row = (
  r: Omit<DialogRow, 'loud' | 'info' | 'breakdown'> & Partial<DialogRow>
): DialogRow => ({
  loud: false,
  info: false,
  breakdown: [],
  ...r
})

/**
 * Every row the dialog can show. Album rows compare all local tracks with the
 * hydrated release once it exists (Apply writes the release's values, not the
 * search result's), and with the shallow candidate until then. Track and More
 * rows need the release's track list, so they are empty before hydration.
 * More rows are read-only: what Apply doesn't write, and numbers that agree.
 */
export function buildRows(input: {
  localTracks: LocalTrackLike[]
  candidate: AlbumValuesLike
  release?: ReleaseLike
  /** The album's current release group, when the lookup pinned one. */
  currentReleaseGroup?: string
}): DialogRows {
  const { localTracks, candidate, release, currentReleaseGroup } = input
  const source = release ?? candidate
  const album = ALBUM_FIELDS.map((field) => {
    const mb = source[field]
    const c = albumFieldComparison(localTracks, field, mb)
    return row({
      id: `album:${field}`,
      section: 'album',
      kind: 'field',
      sel: { group: 'album', key: field },
      label: ALBUM_FIELD_LABELS[field],
      a11yName: ALBUM_FIELD_A11Y_NAMES[field],
      local: c.uniform ? c.local : SPLIT_TEXT,
      mb,
      differs: c.differs,
      applicable: c.differs && mb !== '',
      breakdown: c.breakdown
    })
  })
  if (!release) return { album, tracks: [], moreAlbum: [], moreTracks: [] }

  const tracks: DialogRow[] = []
  const moreTracks: DialogRow[] = []
  const pairs = pairTracks(release, localTracks)
  for (const local of localTracks) {
    const key = String(local.id)
    const label = trackLabel(local)
    const name = local.track_number > 0 ? `Track ${label}` : `Track “${local.title}”`
    const m = pairs.get(local.id)
    if (!m) {
      tracks.push(
        row({
          id: `track:${local.id}:unmatched`,
          section: 'tracks',
          kind: 'unmatched',
          track: local.id,
          label,
          a11yName: name,
          local: local.title,
          mb: '',
          differs: false,
          applicable: false
        })
      )
      continue
    }
    const titleDiffers = local.title !== m.mb.title
    tracks.push(
      row({
        id: `track:${local.id}:title`,
        section: 'tracks',
        kind: 'field',
        sel: { group: 'tracks', key },
        track: local.id,
        label,
        a11yName: `${name} title`,
        local: local.title,
        mb: m.mb.title,
        differs: titleDiffers,
        applicable: titleDiffers && m.mb.title !== ''
      })
    )
    // The rows below exist only where MB has another value, so there is always
    // one to apply.
    const sub = (
      field: string,
      group: SelGroup,
      label: string,
      values: [local: string, mb: string],
      loud = false
    ): void => {
      tracks.push(
        row({
          id: `track:${local.id}:${field}`,
          section: 'tracks',
          kind: 'sub',
          sel: { group, key },
          track: local.id,
          label,
          a11yName: `${name} ${label}`,
          local: values[0],
          mb: values[1],
          differs: true,
          applicable: true,
          loud
        })
      )
    }
    const { mb } = m
    if (mb.track_number !== local.track_number) {
      const values = [local, mb].map((t) => numberText(t.track_number))
      sub('number', 'trackNumbers', 'track number', [values[0], values[1]])
    }
    if (mb.disc_number !== local.disc_number) {
      // Loud when the disc fallback found the pair: it may be the wrong track.
      const values = [local, mb].map((t) => numberText(t.disc_number))
      sub('disc', 'trackDiscs', 'disc number', [values[0], values[1]], doubtsPair(local, m))
    } else {
      moreTracks.push(
        row({
          id: `more:${local.id}:disc`,
          section: 'tracks',
          kind: 'more',
          track: local.id,
          label: `${label} disc`,
          a11yName: `${name} disc number`,
          local: numberText(local.disc_number),
          mb: numberText(mb.disc_number),
          differs: false,
          applicable: false
        })
      )
    }
    if (artistDiffers(mb, local)) {
      sub('artist', 'trackArtists', 'artist', [local.artist, mb.artist])
    }
  }

  // Per-disc track totals: the library's count on each disc against MB's.
  const discs = new Set<number>([
    ...localTracks.map((t) => discOf(t.disc_number)),
    ...release.tracks.map((t) => t.disc_number)
  ])
  for (const d of [...discs].sort((a, b) => a - b)) {
    const localCount = localTracks.filter((t) => discOf(t.disc_number) === d).length
    const onDisc = release.tracks.filter((t) => t.disc_number === d)
    const mbTotal = onDisc.find((t) => t.total_tracks > 0)?.total_tracks ?? onDisc.length
    moreTracks.push(
      row({
        id: `more:disc${d}:total`,
        section: 'tracks',
        kind: 'more',
        label: `Disc ${d} total`,
        a11yName: `Disc ${d} track count`,
        local: `${localCount} in library`,
        mb: String(mbTotal),
        differs: localCount !== mbTotal,
        applicable: false
      })
    )
  }

  const localDiscs = new Set(localTracks.map((t) => discOf(t.disc_number))).size
  const moreAlbum: DialogRow[] = [
    row({
      id: 'more:album:discs',
      section: 'album',
      kind: 'more',
      label: 'Discs',
      a11yName: 'Disc count',
      local: `${localDiscs} in library`,
      mb: release.total_discs > 0 ? String(release.total_discs) : '',
      differs: release.total_discs > 0 && localDiscs !== release.total_discs,
      applicable: false
    }),
    // The library keeps no original date (P1 in the PR): MB-only information.
    row({
      id: 'more:album:original_date',
      section: 'album',
      kind: 'more',
      label: 'Original date',
      a11yName: 'Original release date',
      local: NOT_STORED,
      mb: release.original_date,
      differs: false,
      info: release.original_date !== '',
      applicable: false
    }),
    currentReleaseGroup
      ? row({
          id: 'more:album:release_group',
          section: 'album',
          kind: 'more',
          label: 'Release group',
          a11yName: 'Release group, compared with the current release',
          local: currentReleaseGroup,
          mb: release.release_group_mbid,
          differs: currentReleaseGroup !== release.release_group_mbid,
          applicable: false
        })
      : row({
          id: 'more:album:release_group',
          section: 'album',
          kind: 'more',
          label: 'Release group',
          a11yName: 'Release group',
          local: NOT_STORED,
          mb: release.release_group_mbid,
          differs: false,
          info: release.release_group_mbid !== '',
          applicable: false
        })
  ]
  return { album, tracks, moreAlbum, moreTracks }
}

export function choiceOf(r: DialogRow, sel: DialogSelection): Choice {
  return r.sel ? (sel[r.sel.group][r.sel.key] ?? 'local') : 'local'
}

/** "N differ": the rows a bulk choice would set. */
export function countDiffering(rows: DialogRow[]): number {
  return rows.filter((r) => r.applicable).length
}

export function differLabel(count: number, hydrated: boolean): string {
  return hydrated ? `${count} differ` : 'Loading…'
}

/** What a bulk control shows: derived from the rows, never stored. */
export function bulkState(rows: DialogRow[], sel: DialogSelection): BulkState {
  const choices = rows.filter((r) => r.applicable).map((r) => choiceOf(r, sel))
  if (choices.length === 0) return 'none'
  if (choices.every((c) => c === 'mb')) return 'mb'
  if (choices.every((c) => c === 'local')) return 'local'
  return 'mixed'
}

/**
 * Set every applicable row in *rows* to *choice*. Agreeing, empty-MB,
 * unmatched and read-only rows keep whatever they had. A new object: the
 * input is never mutated.
 */
export function applyAll<S extends DialogSelection>(rows: DialogRow[], sel: S, choice: Choice): S {
  const next: S = {
    ...sel,
    album: { ...sel.album },
    tracks: { ...sel.tracks },
    trackArtists: { ...sel.trackArtists },
    trackDiscs: { ...sel.trackDiscs },
    trackNumbers: { ...sel.trackNumbers }
  }
  for (const r of rows) {
    if (r.applicable && r.sel) next[r.sel.group][r.sel.key] = choice
  }
  return next
}

/** What Apply gets: every paired track with its MB track and its choices. */
export function chosenTracks<M extends ReleaseLike['tracks'][number]>(
  release: { tracks: M[] },
  localTracks: readonly LocalTrackLike[],
  sel: TrackChoices
): MBTrackApply<M>[] {
  return [...pairTracks(release, localTracks)].map(([localId, { mb }]) => ({
    localId,
    mb,
    title: sel.tracks[localId] ?? 'local',
    artist: sel.trackArtists[localId] ?? 'local',
    disc: sel.trackDiscs[localId] ?? 'local',
    number: sel.trackNumbers[localId] ?? 'local'
  }))
}

/**
 * The track rows to show. Diffs-only hides each track whose rows all agree,
 * and counts them for "N tracks match, hidden". Unmatched tracks are always
 * shown: they keep their local value, which the user should see.
 */
export function visibleTrackRows(
  rows: DialogRow[],
  diffsOnly: boolean
): { rows: DialogRow[]; hiddenTracks: number } {
  if (!diffsOnly) return { rows, hiddenTracks: 0 }
  const shown = new Set<number>()
  const all = new Set<number>()
  for (const r of rows) {
    if (r.track === undefined) continue
    all.add(r.track)
    if (r.differs || r.loud || r.kind === 'unmatched') shown.add(r.track)
  }
  return {
    rows: rows.filter((r) => r.track === undefined || shown.has(r.track)),
    hiddenTracks: all.size - shown.size
  }
}

/** More rows to show: agreeing ones hide under diffs-only; loud and info never do. */
export function visibleMoreRows(rows: DialogRow[], diffsOnly: boolean): DialogRow[] {
  return diffsOnly ? rows.filter((r) => r.differs || r.loud || r.info) : rows
}

export function moreFieldsSummary(rows: DialogRow[]): { differs: number; loud: boolean } {
  return { differs: rows.filter((r) => r.differs).length, loud: rows.some((r) => r.loud) }
}

/**
 * Open while something differs, unless the user toggled it. Derived, not
 * stored: hydration brings the data after the candidate-change reset ran.
 */
export function moreExpanded(override: boolean | null, summary: { differs: number }): boolean {
  return override ?? summary.differs > 0
}

export function trackCountMismatch(
  localTracks: unknown[],
  release: { tracks: unknown[] } | undefined
): { local: number; mb: number } | null {
  if (!release || localTracks.length === release.tracks.length) return null
  return { local: localTracks.length, mb: release.tracks.length }
}

export type DialogAction = 'close' | 'prev' | 'next' | 'all-local' | 'all-mb' | 'apply'

export type KeyLike = {
  key: string
  metaKey?: boolean
  ctrlKey?: boolean
  altKey?: boolean
}

export type KeyContext = {
  /** Focus is on the dialog container itself, not on a control inside it. */
  onContainer: boolean
  applyEnabled: boolean
  /** False until the release is hydrated (bulk controls wait for the tracks). */
  bulkEnabled: boolean
  index: number
  count: number
}

/**
 * What a key does in the dialog, or null. The dialog stops EVERY key from
 * reaching App whatever this returns (Space would toggle playback under it);
 * it prevents the default only when this returns an action, so Space and
 * Enter still activate a focused button. Enter applies only from the dialog
 * container: on a control it activates that control. M does nothing: Mixed
 * is a state, not a choice.
 */
export function dialogKeyAction(e: KeyLike, ctx: KeyContext): DialogAction | null {
  if (e.key === 'Escape') return 'close'
  if (e.metaKey || e.ctrlKey || e.altKey) return null
  switch (e.key) {
    case 'ArrowLeft':
      return ctx.index > 0 ? 'prev' : null
    case 'ArrowRight':
      return ctx.index < ctx.count - 1 ? 'next' : null
    case 'a':
    case 'A':
      return ctx.bulkEnabled ? 'all-mb' : null
    case 'l':
    case 'L':
      return ctx.bulkEnabled ? 'all-local' : null
    case 'Enter':
      return ctx.onContainer && ctx.applyEnabled ? 'apply' : null
    default:
      return null
  }
}

/**
 * Focus trap: the index Tab should wrap to, or null to let the browser move
 * focus. *current* is the focused control's index among *count* focusable
 * controls, -1 for the dialog container (or anything outside it).
 */
export function trapFocus(current: number, count: number, shift: boolean): number | null {
  if (count === 0) return null
  if (shift) return current <= 0 ? count - 1 : null
  return current === -1 || current === count - 1 ? 0 : null
}
