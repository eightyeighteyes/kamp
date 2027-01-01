/**
 * Pure comparison logic for the MusicBrainz dialog (and the screens that will
 * reuse its diff components). No React, no imports from the renderer: this runs
 * under `node --test` with native type stripping, so the shapes below are
 * structural minimums that the renderer's `Track`, `MusicBrainzTrack` and
 * `MusicBrainzCandidate` satisfy.
 */

export type Choice = 'local' | 'mb'

/** Per-field or per-track choice, keyed by field id or local track id. */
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
  id: number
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

/** An MB track, and how many discs away from the local track it was found. */
export type MBPair<M> = { mb: M; discShift: number }

/**
 * Which MB track each local track is, by local track id. The one matcher: the
 * rows, the defaults and Apply all read it, so they can't pair differently.
 *
 * By number first, on the same disc or one either side (disc 0 against disc 1
 * is common). A shift is shown loudly (KAMP-844): it may be a wrong pair. Then
 * a track with no number is paired by its exact title, when that title is the
 * only one of its kind on both sides and nothing else has its MB track
 * (KAMP-849). That pair has no shift: the title found it, not the disc.
 */
export function pairTracks<M extends MBTrackLike>(
  release: { tracks: M[] },
  localTracks: readonly LocalTrackLike[]
): Map<number, MBPair<M>> {
  const pairs = new Map<number, MBPair<M>>()
  const taken = new Set<M>()
  const pair = (local: LocalTrackLike, mb: M, discShift: number): void => {
    pairs.set(local.id, { mb, discShift })
    taken.add(mb)
  }
  for (const local of localTracks) {
    for (const shift of [0, 1, -1]) {
      const mb = release.tracks.find(
        (t) => t.disc_number === local.disc_number + shift && t.track_number === local.track_number
      )
      if (!mb) continue
      pair(local, mb, shift)
      break
    }
  }
  for (const local of localTracks) {
    if (local.track_number > 0 || local.title === '' || pairs.has(local.id)) continue
    const named = release.tracks.filter((t) => t.title === local.title)
    const alone = localTracks.filter((t) => t.title === local.title).length === 1
    if (alone && named.length === 1 && !taken.has(named[0])) pair(local, named[0], 0)
  }
  return pairs
}

/** True when a disc shift casts doubt on the pair: both sides have a disc. */
export const doubtsPair = (local: { disc_number: number }, pair: { discShift: number }): boolean =>
  pair.discShift !== 0 && local.disc_number > 0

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

export type TrackChoices = {
  tracks: Selection
  trackArtists: Selection
  trackDiscs: Selection
  trackNumbers: Selection
}

/** Nothing chosen yet: a release's tracks arrive after the dialog opens. */
export const NO_TRACK_CHOICES: TrackChoices = {
  tracks: {},
  trackArtists: {},
  trackDiscs: {},
  trackNumbers: {}
}

/**
 * MB where it differs and has a value: an empty title would be written as ''.
 * Only the title row is always there; the others exist where the two disagree.
 * A disc that casts doubt on the pair stays local until the user says so.
 */
export function defaultTrackChoices(
  release: { tracks: MBTrackLike[] },
  localTracks: readonly LocalTrackLike[]
): TrackChoices {
  const out: TrackChoices = { tracks: {}, trackArtists: {}, trackDiscs: {}, trackNumbers: {} }
  const pairs = pairTracks(release, localTracks)
  for (const local of localTracks) {
    const pair = pairs.get(local.id)
    if (!pair) continue
    const { mb } = pair
    out.tracks[local.id] = mb.title !== '' && mb.title !== local.title ? 'mb' : 'local'
    if (artistDiffers(mb, local)) out.trackArtists[local.id] = 'mb'
    if (mb.track_number !== local.track_number) out.trackNumbers[local.id] = 'mb'
    if (mb.disc_number !== local.disc_number) {
      out.trackDiscs[local.id] = doubtsPair(local, pair) ? 'local' : 'mb'
    }
  }
  return out
}

/**
 * One local track's MB track and what was chosen for it. The pair is made once
 * and travels with the choices: Apply used to derive its own, and silently
 * skipped the tracks of a disc-shifted album (KAMP-583).
 */
export type MBTrackApply<M> = {
  localId: number
  mb: M
  title: Choice
  artist: Choice
  disc: Choice
  number: Choice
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
