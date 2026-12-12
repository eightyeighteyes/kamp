// KAMP-809: a wishlist track on the main queue. It has a real track row but no
// album row (KAMP-804 model C), so album_id is null while its album tag is set.
// Everything that keys album identity on the tags (art, Now Playing's album,
// queue grouping, Go to Album) has to recognise that shape, or it lands on a
// library album that happens to share the names. Framework-free, so the
// renderer, Electron main and `node --test` all use the same rules.

// The parts of a wishlist track's URI: bandcamp://wishlist/<type><id>/<position>.
export type WishlistTrackRef = { tralbum_type: string; tralbum_id: string; position: number }

// Mirrors kamp_core/wishlist_identity.py's _URI, matched after the scheme.
const WISHLIST_URI = /^wishlist\/([at])(\d+)\/([1-9]\d*)$/

// The ref for a wishlist track URI, else null. Tolerates the slash forms the
// daemon's Path() produces (bandcamp:/ on POSIX, bandcamp:\ on Windows).
export function parseWishlistUri(uri: string): WishlistTrackRef | null {
  if (!uri.startsWith('bandcamp:')) return null
  const rest = uri
    .slice('bandcamp:'.length)
    .replace(/^[/\\]+/, '')
    .replace(/\\/g, '/')
  const m = WISHLIST_URI.exec(rest)
  return m ? { tralbum_type: m[1], tralbum_id: m[2], position: Number(m[3]) } : null
}

type SourcesTrack = { sources?: ReadonlyArray<{ uri: string }> | null }

// The wishlist ref of a track, read from its sources, or null for any other track.
export function wishlistRefOf(t: SourcesTrack): WishlistTrackRef | null {
  for (const s of t.sources ?? []) {
    const ref = parseWishlistUri(s.uri)
    if (ref) return ref
  }
  return null
}

// One key per wishlist release, so a run of its tracks groups as one album.
// The pair, not the id alone: albums and single tracks share an id space.
export function wishlistGroupKey(t: SourcesTrack): string | null {
  const ref = wishlistRefOf(t)
  return ref ? `wishlist:${ref.tralbum_type}${ref.tralbum_id}` : null
}

export interface ArtTrack extends SourcesTrack {
  id: number
  album_id: number | null
  album_artist: string
  album: string
  canonical_album_artist?: string | null
  canonical_album?: string | null
}

// The daemon-relative path of a track's cover. Callers prefix their own origin.
//   - A wishlist track: its release's cover. One URL for the whole release, so
//     a skip within it doesn't refetch or recolour anything.
//   - Any other track with no album row (an untagged file): by its id (KAMP-554).
//   - Otherwise the canonical albums-row key, never the mutable tags (KAMP-633).
export function trackArtPath(t: ArtTrack): string {
  const ref = wishlistRefOf(t)
  if (ref) {
    return (
      `/api/v1/wishlist/art?tralbum_id=${encodeURIComponent(ref.tralbum_id)}` +
      `&tralbum_type=${encodeURIComponent(ref.tralbum_type)}`
    )
  }
  const artist = t.canonical_album_artist ?? t.album_artist
  const album = t.canonical_album ?? t.album
  const base =
    `/api/v1/album-art?album_artist=${encodeURIComponent(artist)}` +
    `&album=${encodeURIComponent(album)}`
  return t.album_id == null ? `${base}&track_id=${t.id}` : base
}

// The drag format for a wishlist release or one of its tracks. The queue panel
// materializes it on drop (its tracks have no rows, or ids, until used).
export const WISHLIST_DRAG_TYPE = 'text/kamp-wishlist'

// `position` set: that one track (1-based page order). Unset: the release.
export type WishlistDrag = { tralbum_id: string; tralbum_type: string; position?: number }

export const encodeWishlistDrag = (d: WishlistDrag): string =>
  JSON.stringify(
    d.position === undefined
      ? { tralbum_id: d.tralbum_id, tralbum_type: d.tralbum_type }
      : { tralbum_id: d.tralbum_id, tralbum_type: d.tralbum_type, position: d.position }
  )

// A drop can come from anywhere, so the payload is checked, not trusted: a
// numeric id, a known type, and a 1-based position if there is one.
export function decodeWishlistDrag(raw: string): WishlistDrag | null {
  let v: unknown
  try {
    v = JSON.parse(raw)
  } catch {
    return null
  }
  if (typeof v !== 'object' || v === null) return null
  const o = v as Record<string, unknown>
  if (typeof o.tralbum_id !== 'string' || !/^\d+$/.test(o.tralbum_id)) return null
  if (o.tralbum_type !== 'a' && o.tralbum_type !== 't') return null
  if (o.position === undefined) return { tralbum_id: o.tralbum_id, tralbum_type: o.tralbum_type }
  if (typeof o.position !== 'number' || !Number.isInteger(o.position) || o.position < 1) return null
  return { tralbum_id: o.tralbum_id, tralbum_type: o.tralbum_type, position: o.position }
}

// True when a track has a library album to match or navigate to. A wishlist or
// untagged track has none, whatever its tags say.
export const hasLibraryAlbum = (t: { album_id: number | null }): boolean => t.album_id != null

export type BandcampLink = { url: string; name: string }
type LinkAlbum = { album: string; album_url?: string | null }
type LinkWishlistItem = {
  tralbum_id: string
  tralbum_type: string
  item_title: string
  item_url: string
}

// KAMP-828: where "Copy Bandcamp link" points for a track, and what the toast
// calls it, or null for no menu.
//   - A wishlist track: its release's own page, from the wishlist row. Never
//     *album* even when one is passed: a library album sharing the names is not
//     this release (KAMP-809). A track whose release has left the wishlist has
//     no row, so no link.
//   - Any other track: its library album's page, if it has one.
// *album* is the caller's library album for the track (already resolved, so
// the renderer's matching rule stays in one place).
export function bandcampLinkFor(
  track: SourcesTrack,
  album: LinkAlbum | undefined,
  wishlist: ReadonlyArray<LinkWishlistItem>
): BandcampLink | null {
  const ref = wishlistRefOf(track)
  if (ref) {
    const item = wishlist.find(
      (i) => i.tralbum_id === ref.tralbum_id && i.tralbum_type === ref.tralbum_type
    )
    return item?.item_url ? { url: item.item_url, name: item.item_title } : null
  }
  return album?.album_url ? { url: album.album_url, name: album.album } : null
}
