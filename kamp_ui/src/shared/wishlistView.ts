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

// KAMP-819: the Wishlist grid's sorts, the Library's minus Release Date (the
// wishlist stores none).
export const WISHLIST_SORTS = [
  'artist',
  'album',
  'date_added',
  'last_played',
  'most_played'
] as const
export type WishlistSort = (typeof WISHLIST_SORTS)[number]
export type SortDir = 'asc' | 'desc'

export type SortableWishlistItem = WishlistIdentity & {
  band_name: string
  item_title: string
  added_at: number | null
  play_count?: number
  last_played_at?: number | null
}

// The value each sort reads, or null when the row has none. A null always
// sorts after every value, in either direction: an undated or never-played
// record is "unknown", not "oldest" or "least".
function sortValue(item: SortableWishlistItem, order: WishlistSort): string | number | null {
  switch (order) {
    case 'artist':
      return item.band_name.toLocaleLowerCase()
    case 'album':
      return item.item_title.toLocaleLowerCase()
    case 'date_added':
      return item.added_at
    case 'last_played':
      return item.last_played_at ?? null
    case 'most_played':
      return item.play_count ? item.play_count : null
  }
}

// Sort a copy of *items*. Ties break on the (type, id) key, so cards don't
// shuffle between snapshots.
export function sortWishlist<T extends SortableWishlistItem>(
  items: readonly T[],
  order: WishlistSort,
  dir: SortDir
): T[] {
  const sign = dir === 'asc' ? 1 : -1
  return [...items].sort((a, b) => {
    const va = sortValue(a, order)
    const vb = sortValue(b, order)
    if (va === null || vb === null) {
      if (va !== vb) return va === null ? 1 : -1
    } else if (va !== vb) {
      const cmp = typeof va === 'string' ? va.localeCompare(vb as string) : va - (vb as number)
      return sign * cmp
    }
    return wishlistKey(a).localeCompare(wishlistKey(b))
  })
}

// The saved choice, checked rather than trusted (KAMP-770/795): an older or
// newer build may have written something this one doesn't know.
export const DEFAULT_WISHLIST_SORT: { order: WishlistSort; dir: SortDir } = {
  order: 'date_added',
  dir: 'desc'
}

export function parseWishlistSort(raw: string | null): { order: WishlistSort; dir: SortDir } {
  try {
    const v = JSON.parse(raw ?? '') as { order?: unknown; dir?: unknown }
    const order = WISHLIST_SORTS.find((s) => s === v.order)
    const dir = v.dir === 'asc' || v.dir === 'desc' ? v.dir : null
    if (order && dir) return { order, dir }
  } catch {
    // fall through to the default
  }
  return DEFAULT_WISHLIST_SORT
}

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
// the limit (plays + 1 >= limit), and let it play. 'capped' is a track already
// at it: the daemon refuses to start it, and stops on it under repeat single
// (KAMP-820), so the player says why the music stopped.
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
