// KAMP-773: the identity a Now Playing background can key on, so it can tell a
// skip within an album from a new album. Framework-free so `node --test` covers it.

import { wishlistGroupKey } from './wishlistTrack.ts'

/** The fields of a track that identity needs (a subset of the renderer's Track). */
export interface IdentityTrack {
  id: number
  album_id: number | null
  sources?: ReadonlyArray<{ uri: string }> | null
}

/**
 * A stable album key. Uses the canonical album row, never the display or tag
 * strings (KAMP-633). A wishlist track has no album row but belongs to one
 * release, keyed by it (KAMP-809). Other untagged (missing-album) tracks have
 * no album row; each is its own one-track album, keyed by the track (KAMP-554).
 */
export function albumKeyOf(t: IdentityTrack): string {
  if (t.album_id != null) return `album:${t.album_id}`
  return wishlistGroupKey(t) ?? `track:${t.id}`
}

/** The track's own key. */
export function trackKeyOf(t: IdentityTrack): string {
  return String(t.id)
}
