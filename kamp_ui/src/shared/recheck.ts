// KAMP-838: Re-check tags. The shapes the daemon's preview and apply routes
// return (kamp_core/recheck.py `to_json`, shared with `kamp recheck`), and
// the pure decisions RecheckModal and the store make about them: what the
// dialog says (KAMP-884) and when the open page follows a rename. Kept out of
// the component so `node --test` covers them without a renderer.

export type AlbumKey = { album_artist: string; album: string }

export type RecheckValue = string | number | boolean | null
export type RecheckChange = {
  field: string
  old: RecheckValue
  new: RecheckValue
  source?: 'local' | 'musicbrainz'
  /** The user set the value Apply would overwrite. */
  user?: boolean
}
export type RecheckNotChanged = { field: string; reason: string }
export type RecheckFile = {
  path: string // POSIX, relative to the unit's root
  changes: RecheckChange[]
  not_changed: RecheckNotChanged[]
}

export type RecheckOutcome = 'auto_fix' | 'fix_and_flag' | 'hold'

export type RecheckPlan = {
  root: string
  albums: AlbumKey[]
  skip: string | null
  skip_reason: string | null
  files: RecheckFile[]
  file_count: number
  change_count: number
  refused: { code: string; field: string | null; reason: string }[]
  album_after: AlbumKey | null
  token: string
  // KAMP-863: how it was decided. Absent from a plan made without evidence.
  outcome?: RecheckOutcome
  reasons?: { code: string; text: string }[]
  release?: {
    mbid: string
    title: string
    album_artist: string
    date: string
    source: string
  } | null
  /** The outcome asks for a review; see review_dismissed. */
  creates_review?: boolean
  /** KAMP-884: the user dismissed this album and Apply would not change that. */
  review_dismissed?: boolean
  musicbrainz?: { available: boolean; retry_after: number }
}

export type RecheckResult = RecheckPlan & {
  status: 'applied' | 'skipped' | 'stale'
  written: { path: string; fields: string[] }[]
  failed: { path: string; error: string }[]
  skipped: { path: string; reason: string }[]
  /** KAMP-884: what became of the review the outcome asked for, if it did. */
  review?: 'open' | 'dismissed' | 'not_saved'
}

export type RecheckGroup = { folder: string; files: (RecheckFile & { name: string })[] }

function splitPath(path: string): [string, string] {
  const cut = path.lastIndexOf('/')
  return cut < 0 ? ['', path] : [path.slice(0, cut), path.slice(cut + 1)]
}

/** Files grouped by folder: the album folder ('') first, then by path. */
export function groupByFolder(files: RecheckFile[]): RecheckGroup[] {
  const groups = new Map<string, RecheckGroup>()
  for (const file of [...files].sort((a, b) => a.path.localeCompare(b.path))) {
    const [folder, name] = splitPath(file.path)
    const group = groups.get(folder) ?? { folder, files: [] }
    group.files.push({ ...file, name })
    groups.set(folder, group)
  }
  return [...groups.values()].sort((a, b) =>
    a.folder === '' ? -1 : b.folder === '' ? 1 : a.folder.localeCompare(b.folder)
  )
}

/** Whether Apply would put the album in Needs Review. */
const flags = (plan: RecheckPlan): boolean =>
  plan.creates_review === true && plan.review_dismissed !== true

/**
 * Apply does something when nothing refused the album and it either changes a
 * file or records a review. A held "no match" has nothing to write, and its
 * review exists only once Apply ran (KAMP-863).
 */
export function applyAllowed(plan: RecheckPlan): boolean {
  return plan.skip === null && (plan.change_count > 0 || flags(plan))
}

const FIELD_LABELS: Record<string, string> = {
  title: 'Title',
  artist: 'Artist',
  album: 'Album',
  album_artist: 'Album artist',
  label: 'Label',
  genre: 'Genre',
  date: 'Year',
  track_number: 'Track',
  track_total: 'Track total',
  disc_number: 'Disc',
  disc_total: 'Disc total',
  compilation: 'Compilation',
  release_mbid: 'MusicBrainz release ID',
  recording_mbid: 'MusicBrainz recording ID'
}

export function fieldLabel(field: string): string {
  return FIELD_LABELS[field] ?? field
}

/** A tag value in words. Track number 0 means "none", as it does in the library. */
export function changeValue(value: RecheckValue): string {
  if (typeof value === 'boolean') return value ? 'yes' : 'no'
  return value ? String(value) : '(empty)'
}

const count = (n: number, one: string): string => `${n} ${one}${n === 1 ? '' : 's'}`

// ---------------------------------------------------------------- the preview

const hasReason = (plan: RecheckPlan, code: string): boolean =>
  (plan.reasons ?? []).some((r) => r.code === code)

// "Not sure enough" is only true of an album MusicBrainz answered about.
function holdReason(plan: RecheckPlan): string {
  if (plan.musicbrainz?.available === false || hasReason(plan, 'lookup_failed')) {
    return 'This album wasn’t checked against MusicBrainz.'
  }
  if (hasReason(plan, 'lookup_refused')) {
    return 'MusicBrainz refused Kamp’s request about this album.'
  }
  if (!plan.release || hasReason(plan, 'no_match_found')) {
    return 'MusicBrainz has no release that looks like these files.'
  }
  return 'Kamp isn’t sure enough to use MusicBrainz.'
}

/** What Re-check decided, in words; null for a plan made without evidence. */
export function outcomeBanner(plan: RecheckPlan): string | null {
  if (plan.skip !== null || !plan.outcome) return null
  if (plan.outcome === 'auto_fix') return 'Kamp is confident about this match.'
  const writes = plan.change_count > 0
  if (plan.outcome === 'fix_and_flag') {
    return writes && flags(plan)
      ? 'Apply fixes what it can and adds this album to Needs Review.'
      : 'Kamp found something to check on this album.'
  }
  if (!writes) return holdReason(plan)
  const then = flags(plan) ? ' and adds this album to Needs Review' : ''
  return `${holdReason(plan)} Apply makes only the fixes from your own files${then}.`
}

/** "3 changes in 2 of 12 files.", or what Apply is for when there are none. */
export function changeLine(plan: RecheckPlan): string | null {
  if (plan.skip !== null) return null
  if (plan.change_count === 0 && flags(plan)) {
    return 'Nothing to write. Apply adds this album to Needs Review.'
  }
  const changed = plan.files.filter((f) => f.changes.length > 0).length
  const line =
    plan.change_count > 0
      ? `${count(plan.change_count, 'change')} in ${changed} of ${count(plan.file_count, 'file')}.`
      : `Nothing to change in ${count(plan.file_count, 'file')}.`
  return plan.review_dismissed
    ? `${line} You dismissed this album in Needs Review, and it stays dismissed.`
    : line
}

/** The release the plan is about: the match, or for a hold only the closest. */
export function releaseLine(plan: RecheckPlan): string | null {
  const release = plan.release
  if (plan.skip !== null || !release) return null
  const by = release.album_artist ? ` by ${release.album_artist}` : ''
  const year = release.date ? ` (${release.date.slice(0, 4)})` : ''
  const lead = plan.outcome === 'hold' ? 'Closest release' : 'Matched'
  return `${lead}: ${release.title}${by}${year}`
}

/** Said next to Apply; its number is the number of "(you edited this)" marks. */
export function overwriteLine(plan: RecheckPlan): string | null {
  const edited = plan.files.flatMap((f) => f.changes).filter((c) => c.user).length
  return edited > 0 ? `Apply will overwrite ${count(edited, 'field')} you edited.` : null
}

/** When to offer "Check again" with a countdown. */
export const musicBrainzDown = (plan: RecheckPlan): boolean =>
  plan.skip === null && plan.musicbrainz?.available === false

export const MUSICBRAINZ_DOWN = 'Kamp can’t ask MusicBrainz right now.'

// ---------------------------------------------------------------- the dialog

export type RecheckView =
  | { phase: 'loading' }
  | { phase: 'preview' | 'applying'; plan: RecheckPlan }
  | { phase: 'done'; result: RecheckResult }
  | { phase: 'error'; message: string }

/** Reading files is quick; a preview still running after this asked MusicBrainz. */
export const SLOW_PREVIEW_MS = 2000

export const loadingText = (slow: boolean): string =>
  slow ? 'Asking MusicBrainz…' : 'Reading the album’s files…'

export const skipText = (reason: string): string => `Kamp will leave this album alone: ${reason}`

/** What the dialog's one live region says; the visible lines are not live. */
export function statusText(view: RecheckView, slow: boolean): string {
  switch (view.phase) {
    case 'loading':
      return loadingText(slow)
    case 'applying':
      return 'Applying…'
    case 'done':
      return resultSummary(view.result)
    case 'error':
      return view.message
    case 'preview': {
      const { plan } = view
      if (plan.skip_reason) return skipText(plan.skip_reason)
      return [
        musicBrainzDown(plan) ? MUSICBRAINZ_DOWN : null,
        outcomeBanner(plan),
        changeLine(plan),
        overwriteLine(plan)
      ]
        .filter(Boolean)
        .join(' ')
    }
  }
}

const REVIEW_RESULT = {
  open: 'Added to Needs Review.',
  dismissed: 'It stays dismissed in Needs Review.',
  not_saved: 'Kamp could not add it to Needs Review.'
}

export function resultSummary(result: RecheckResult): string {
  if (result.status === 'skipped') {
    return result.skip_reason ? skipText(result.skip_reason) : 'Kamp left this album alone.'
  }
  const parts: string[] = []
  if (result.written.length + result.skipped.length + result.failed.length > 0) {
    parts.push(`Updated ${count(result.written.length, 'file')}.`)
  }
  if (result.skipped.length) parts.push(`${result.skipped.length} left alone.`)
  if (result.failed.length) parts.push(`${result.failed.length} could not be written.`)
  if (result.review) parts.push(REVIEW_RESULT[result.review])
  return parts.join(' ') || 'Nothing was written.'
}

/** A refusal's words: FastAPI's `detail` is a string or our `{ code, message }`. */
export function errorMessage(detail: unknown, fallback: string): string {
  if (typeof detail === 'string' && detail) return detail
  const message = (detail as { message?: unknown } | null | undefined)?.message
  return typeof message === 'string' && message ? message : fallback
}

// ---------------------------------------------------------------- following a rename

const sameKey = (a: AlbumKey, b: AlbumKey): boolean =>
  a.album_artist.toLowerCase() === b.album_artist.toLowerCase() &&
  a.album.toLowerCase() === b.album.toLowerCase()

/** A renaming Apply, recorded before it is sent; *done* once it answered. */
export type RenameFollow = { from: AlbumKey; to: AlbumKey; done: boolean }

/** The follow for an Apply on *from*; null when it leaves the album its name.
 * The DB key is NOCASE, so a change of case alone is no rename. */
export function renameFollow(from: AlbumKey, to: AlbumKey | null): RenameFollow | null {
  if (!to || sameKey(from, to)) return null
  return { from, to, done: false }
}

export const isFollowTarget = (follow: RenameFollow | null, album: AlbumKey): boolean =>
  follow !== null && sameKey(follow.to, album)

export type RenameStep<T> = { step: 'normal' } | { step: 'keep' } | { step: 'swap'; album: T }

/**
 * What a reload of the open page should do while an Apply renames its album (a
 * stripped "(Disc 1)", a joined album artist). A reload can land before Apply
 * answers, when the old name has no tracks left: `keep` the page as it is.
 *
 * The new name being listed is not enough to move. It may be another album the
 * user already has, listed all along, so move only once the old one is gone or
 * Apply is done.
 */
export function renameStep<T extends AlbumKey>(
  open: AlbumKey,
  follow: RenameFollow | null,
  albums: readonly T[]
): RenameStep<T> {
  if (!follow || !sameKey(open, follow.from)) return { step: 'normal' }
  const target = albums.find((a) => sameKey(a, follow.to))
  const oldListed = albums.some((a) => sameKey(a, follow.from))
  if (target && (follow.done || !oldListed)) return { step: 'swap', album: target }
  return oldListed ? { step: 'normal' } : { step: 'keep' }
}

type OpenAlbum = AlbumKey & { track_id?: number | null }

/**
 * Whether tracks asked for while *asked* was open may still be shown. Reloads
 * overlap, so a reply can arrive after the page moved on; and while an album is
 * being renamed its old name answers with no tracks, which is not news.
 */
export function mayShowTracks(
  asked: OpenAlbum,
  open: OpenAlbum | null,
  follow: RenameFollow | null,
  trackCount: number
): boolean {
  if (
    !open ||
    open.album_artist !== asked.album_artist ||
    open.album !== asked.album ||
    (open.track_id ?? null) !== (asked.track_id ?? null)
  ) {
    return false
  }
  return trackCount > 0 || follow === null || !sameKey(open, follow.from)
}
