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

// Look up the MB track that matches a local track, with disc-normalisation
// fallback (disc=0 vs disc=1 mismatch is common).
export function findMBTrack<M extends MBTrackLike>(
  release: { tracks: M[] },
  local: { disc_number: number; track_number: number }
): M | undefined {
  const byKey = (d: number, n: number): M | undefined =>
    release.tracks.find((t) => t.disc_number === d && t.track_number === n)
  return (
    byKey(local.disc_number, local.track_number) ??
    byKey(local.disc_number + 1, local.track_number) ??
    byKey(local.disc_number - 1, local.track_number)
  )
}

// MB must actually have a credit, and it must differ from what we hold.
export function artistDiffers(mb: { artist: string }, local: { artist: string }): boolean {
  return !!mb.artist && mb.artist !== local.artist
}

// Album-level defaults come from the shallow candidate, so they're available
// before hydration and survive the shallow -> hydrated swap untouched.
export function defaultAlbumSelection(
  candidate: CandidateLike,
  localTracks: LocalAlbumLike[]
): Record<AlbumFieldId, Choice> {
  return {
    title: candidate.title !== localTracks[0]?.album ? 'mb' : 'local',
    album_artist: candidate.album_artist !== localTracks[0]?.album_artist ? 'mb' : 'local',
    release_date: candidate.release_date !== localTracks[0]?.release_date ? 'mb' : 'local',
    label: candidate.label !== localTracks[0]?.label ? 'mb' : 'local'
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
    tracks[trackKey(local.disc_number, local.track_number)] =
      mb.title !== local.title ? 'mb' : 'local'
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
