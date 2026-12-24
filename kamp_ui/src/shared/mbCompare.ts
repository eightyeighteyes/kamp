/**
 * Pure comparison logic for the MusicBrainz dialog (and the screens that will
 * reuse its diff components). No React, no imports from the renderer: this runs
 * under `node --test` with native type stripping, so the shapes below are
 * structural minimums that the renderer's `Track`, `MusicBrainzTrack` and
 * `MusicBrainzCandidate` satisfy.
 */

export type Choice = 'local' | 'mb'

/** Per-field or per-track choice, keyed by field id or `trackKey`. */
export type Selection = Record<string, Choice>

/**
 * The Local / MB pair for SegmentedChoice. Each accessible name contains the
 * visible text (WCAG 2.5.3 label-in-name).
 */
export const CHOICE_OPTIONS: readonly [
  { value: 'local'; label: string; ariaLabel: string },
  { value: 'mb'; label: string; ariaLabel: string }
] = [
  { value: 'local', label: 'Local', ariaLabel: 'Local: use local value' },
  { value: 'mb', label: 'MB', ariaLabel: 'MB: use MusicBrainz value' }
]

export type AlbumFieldId = 'title' | 'album_artist' | 'release_date' | 'label'

type LocalTrackLike = {
  disc_number: number
  track_number: number
  title: string
  artist: string
}

type MBTrackLike = {
  disc_number: number
  track_number: number
  title: string
  artist: string
}

type LocalAlbumLike = {
  album: string
  album_artist: string
  release_date: string
  label: string
}

type CandidateLike = {
  title: string
  album_artist: string
  release_date: string
  label: string
}

export function trackKey(disc: number, num: number): string {
  return `${disc}-${num}`
}

/**
 * The MB track that matches a local track, and how far the match had to move
 * between discs: 0 for an exact match, +1 or -1 for the disc fallback
 * (disc=0 vs disc=1 is common). The one matcher: `findMBTrack` is its `mb`,
 * so the dialog, Apply and anything that reuses them can never pair tracks
 * differently. A shift is shown loudly (KAMP-844): it may be a wrong pair.
 */
export function matchMBTrack<M extends MBTrackLike>(
  release: { tracks: M[] },
  local: { disc_number: number; track_number: number }
): { mb: M; discShift: number } | undefined {
  for (const shift of [0, 1, -1]) {
    const mb = release.tracks.find(
      (t) => t.disc_number === local.disc_number + shift && t.track_number === local.track_number
    )
    if (mb) return { mb, discShift: shift }
  }
  return undefined
}

// Look up the MB track that matches a local track, with disc-normalisation
// fallback (disc=0 vs disc=1 mismatch is common).
export function findMBTrack<M extends MBTrackLike>(
  release: { tracks: M[] },
  local: { disc_number: number; track_number: number }
): M | undefined {
  return matchMBTrack(release, local)?.mb
}

// MB must actually have a credit, and it must differ from what we hold.
export function artistDiffers(mb: { artist: string }, local: { artist: string }): boolean {
  return !!mb.artist && mb.artist !== local.artist
}

const LOCAL_ALBUM_FIELD: Record<AlbumFieldId, keyof LocalAlbumLike> = {
  title: 'album',
  album_artist: 'album_artist',
  release_date: 'release_date',
  label: 'label'
}

export type AlbumFieldComparison = {
  /** The one local value when every track agrees, else ''. */
  local: string
  uniform: boolean
  /** Split across tracks, or uniform and unlike MB's value. */
  differs: boolean
  /** Each local value with its track count, most common first; [] when uniform. */
  breakdown: Array<{ value: string; count: number }>
}

/**
 * Compare an album field across EVERY local track (KAMP-844). Reading only
 * the first track hid a split album: one track dated 2023 among four dated
 * 2024 looked like agreement. A split counts as differing even when MB agrees
 * with most tracks, because choosing MB is what makes them agree.
 */
export function albumFieldComparison(
  localTracks: LocalAlbumLike[],
  field: AlbumFieldId,
  mbValue: string
): AlbumFieldComparison {
  const counts = new Map<string, number>()
  for (const t of localTracks) {
    const v = t[LOCAL_ALBUM_FIELD[field]]
    counts.set(v, (counts.get(v) ?? 0) + 1)
  }
  if (counts.size <= 1) {
    const local = counts.size === 1 ? [...counts.keys()][0] : ''
    return { local, uniform: true, differs: local !== mbValue, breakdown: [] }
  }
  const breakdown = [...counts.entries()]
    .map(([value, count]) => ({ value, count }))
    .sort((a, b) => b.count - a.count || a.value.localeCompare(b.value))
  return { local: '', uniform: false, differs: true, breakdown }
}

// Album-level defaults come from the shallow candidate, so they're available
// before hydration and survive the shallow -> hydrated swap untouched. MB is
// the default only where it differs AND has a value: an empty MB value is
// nothing to apply (KAMP-844).
export function defaultAlbumSelection(
  candidate: CandidateLike,
  localTracks: LocalAlbumLike[]
): Record<AlbumFieldId, Choice> {
  const pick = (field: AlbumFieldId): Choice =>
    candidate[field] !== '' && albumFieldComparison(localTracks, field, candidate[field]).differs
      ? 'mb'
      : 'local'
  return {
    title: pick('title'),
    album_artist: pick('album_artist'),
    release_date: pick('release_date'),
    label: pick('label')
  }
}

export function defaultTrackSelection(
  release: { tracks: MBTrackLike[] },
  localTracks: LocalTrackLike[]
): Selection {
  const tracks: Selection = {}
  for (const local of localTracks) {
    const mb = findMBTrack(release, local)
    if (!mb) continue
    // An empty MB title would patch the title to '' on Apply: keep local.
    tracks[trackKey(local.disc_number, local.track_number)] =
      mb.title !== '' && mb.title !== local.title ? 'mb' : 'local'
  }
  return tracks
}

// An artist row only exists where MB and local disagree, so its default is
// always 'mb' — there is nothing to choose on rows that already agree.
export function defaultTrackArtistSelection(
  release: { tracks: MBTrackLike[] },
  localTracks: LocalTrackLike[]
): Selection {
  const artists: Selection = {}
  for (const local of localTracks) {
    const mb = findMBTrack(release, local)
    if (!mb || !artistDiffers(mb, local)) continue
    artists[trackKey(local.disc_number, local.track_number)] = 'mb'
  }
  return artists
}

export function isDiff(local: string, mb: string): boolean {
  return local !== mb
}

// The local value is shown struck through only when MB's different value is the
// one that will be applied.
export function isOverridden(choice: Choice, differs: boolean): boolean {
  return choice === 'mb' && differs
}

// Accessible name for a diff row: what the field is, both values, and which
// one the user has picked.
export function describeDiff(name: string, local: string, mb: string, choice: Choice): string {
  const shownLocal = local || 'empty'
  const shownMb = mb === local ? 'same' : mb || 'empty'
  const using = choice === 'mb' ? 'MusicBrainz' : 'local'
  return `${name}: local ${shownLocal}, MusicBrainz ${shownMb}, using ${using}`
}

// Accessible name for a row with no choice (KAMP-844's number and info rows):
// both values and what the row is, never "using ...", which it can't do.
export function describeReadOnly(name: string, local: string, mb: string, note: string): string {
  const shownMb = mb === local ? 'same' : mb || 'empty'
  return `${name}: local ${local || 'empty'}, MusicBrainz ${shownMb}, ${note}`
}
