// Pure rules behind the Wishlist view (KAMP-807), kept here so node --test can
// check them without a renderer.

// The identity a wishlist row is known by. The wishlist holds single tracks as
// well as albums, and their numeric ids share a space (KAMP-666), so the id alone
// can name two different rows. React keys and the open item both use this pair.
export type WishlistIdentity = { tralbum_id: string; tralbum_type: string }

export const wishlistKey = (item: WishlistIdentity): string =>
  `${item.tralbum_type}:${item.tralbum_id}`

export const sameWishlistItem = (a: WishlistIdentity, b: WishlistIdentity): boolean =>
  a.tralbum_id === b.tralbum_id && a.tralbum_type === b.tralbum_type

export type WishlistPaneState = 'loading' | 'not-loaded' | 'empty' | 'items'

// Rows win over the walk stamp. A walk that hits a rate limit part-way writes
// the rows it got without stamping walked_at (KAMP-666), so "never walked" with
// rows present is a normal, renderable wishlist. Only no rows AND no stamp is
// "not loaded yet": the walk runs after a Bandcamp sync and can be skipped by a
// cooldown, so that state must not promise a fetch is under way.
export function wishlistPaneState(s: {
  loaded: boolean
  itemCount: number
  walkedAt: number | null
}): WishlistPaneState {
  if (!s.loaded) return 'loading'
  if (s.itemCount > 0) return 'items'
  return s.walkedAt === null ? 'not-loaded' : 'empty'
}

// A day: the walk runs after every Bandcamp sync (at each launch, or on the
// poll interval) with a one-hour TTL, so a wishlist a day old means syncs are
// not running rather than ordinary lag.
export const STALE_AFTER_SECONDS = 24 * 60 * 60

// walkedAt and now are Unix seconds. Never stale without a stamp: that case is
// "not loaded yet" or a partial walk, neither of which a date can describe.
export const isWishlistStale = (walkedAt: number | null, now: number): boolean =>
  walkedAt !== null && now - walkedAt > STALE_AFTER_SECONDS

// The words for a track the album page can't play (KAMP-808), or null for a
// playable one. The daemon sends the status; the renderer writes the words. An
// unknown status reads as unplayable: a newer daemon's new reason must never
// make a track look playable.
export function trackStatusLabel(status: string): string | null {
  if (status === 'playable') return null
  if (status === 'unreleased') return 'Not released yet'
  // KAMP-814: the free plays Bandcamp allows are used up.
  if (status === 'capped') return 'Free plays used — buy to keep listening'
  return 'Not streamable'
}

// KAMP-814: the current track's streaming limit, from the player state.
export type StreamingLimit = {
  limit: number
  plays: number
  capped: boolean
  tralbum_id: string
  tralbum_type: string
}

// Bandcamp's own rule (KAMP-805): nudge when STARTING the play that reaches
// the limit (plays + 1 >= limit), and let it play. 'capped' only shows for a
// track already past it, which the daemon refuses to start.
export function streamingNudge(s: StreamingLimit | null | undefined): 'last' | 'capped' | null {
  if (!s || s.limit <= 0) return null
  if (s.capped) return 'capped'
  return s.plays + 1 >= s.limit ? 'last' : null
}

// Seconds until a rate-limited album page may be asked again. Measured from
// when the refusal arrived (Unix seconds), rounded up so it never reads 0
// while the cooldown still has a moment left.
export function retrySecondsLeft(retryAfter: number, receivedAt: number, now: number): number {
  return Math.max(0, Math.ceil(retryAfter - (now - receivedAt)))
}

// "N days ago" for the stale note. Whole units, rounded down, so a wishlist is
// never described as older than it is.
export function formatWishlistAge(seconds: number): string {
  const days = Math.floor(seconds / 86_400)
  if (days >= 2) return `${days} days ago`
  if (days === 1) return 'yesterday'
  const hours = Math.floor(seconds / 3_600)
  if (hours >= 2) return `${hours} hours ago`
  return hours === 1 ? 'an hour ago' : 'just now'
}
