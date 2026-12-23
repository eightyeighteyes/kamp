// KAMP-838: Re-check tags. The shapes the daemon's preview and apply routes
// return (kamp_core/recheck.py `to_json`, shared with `kamp recheck`), and
// the pure decisions RecheckModal makes about them. Kept out of the
// component so `node --test` covers them without a renderer.

export type AlbumKey = { album_artist: string; album: string }

export type RecheckChange = { field: string; old: string; new: string }
export type RecheckNotChanged = { field: string; reason: string }
export type RecheckFile = {
  path: string // POSIX, relative to the unit's root
  changes: RecheckChange[]
  not_changed: RecheckNotChanged[]
}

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
}

export type RecheckResult = RecheckPlan & {
  status: 'applied' | 'skipped' | 'stale'
  written: { path: string; fields: string[] }[]
  failed: { path: string; error: string }[]
  skipped: { path: string; reason: string }[]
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

/** Apply only does something when nothing refused the album and a change exists. */
export function applyAllowed(plan: RecheckPlan): boolean {
  return plan.skip === null && plan.change_count > 0
}

const FIELD_LABELS: Record<string, string> = {
  album: 'Album',
  album_artist: 'Album artist',
  date: 'Year',
  track_number: 'Track',
  track_total: 'Track total',
  disc_number: 'Disc',
  disc_total: 'Disc total',
  compilation: 'Compilation'
}

export function fieldLabel(field: string): string {
  return FIELD_LABELS[field] ?? field
}

const sameKey = (a: AlbumKey, b: AlbumKey): boolean =>
  a.album_artist.toLowerCase() === b.album_artist.toLowerCase() &&
  a.album.toLowerCase() === b.album.toLowerCase()

/**
 * The album the open page should switch to after a repair that renamed the
 * album (a stripped "(Disc 1)", a joined album artist), or null to stay put.
 * Null too while the rescan has not listed it yet: switching early would
 * open an album with no tracks. The DB key is NOCASE, so the match is too.
 */
export function followAlbum<T extends AlbumKey>(
  open: AlbumKey,
  after: AlbumKey | null,
  albums: readonly T[]
): T | null {
  if (!after || sameKey(open, after)) return null
  return albums.find((a) => sameKey(a, after)) ?? null
}

const files = (n: number): string => `${n} ${n === 1 ? 'file' : 'files'}`

export function resultSummary(result: RecheckResult): string {
  const parts = [`Updated ${files(result.written.length)}.`]
  if (result.skipped.length) parts.push(`${result.skipped.length} left alone.`)
  if (result.failed.length) parts.push(`${result.failed.length} could not be written.`)
  return parts.join(' ')
}
