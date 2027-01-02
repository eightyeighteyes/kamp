/**
 * Kamp API client.
 *
 * All fetch() and WebSocket calls live here. Components never touch fetch()
 * directly — this module is the single place to change if the base URL or
 * wire format changes.
 */

import { trackArtPath } from '../../../shared/wishlistTrack'
import type { StreamingLimit } from '../../../shared/wishlistView'
import type { ArtTrack } from '../../../shared/wishlistTrack'
import type { BatchEdit, BatchReply } from '../../../shared/advancedEdit'
import type { RecheckPlan, RecheckResult } from '../../../shared/recheck'
import { errorMessage } from '../../../shared/recheck'
import type { ActionReply } from '../../../shared/reviewActions'
import type { ReviewAction, ReviewPickReply } from '../../../shared/reviewSession'
import type { ReviewFilter, ReviewItem, ReviewList } from '../../../shared/reviewView'

// One way to obtain a track's bytes (KAMP-537). A track has one row per
// delivery — a local file and/or a bandcamp stream.
export type TrackSource = {
  kind: 'file' | 'stream'
  provider: string
  uri: string
  is_available: boolean
  duration: number
}

export type Track = {
  id: number
  title: string
  artist: string
  album_artist: string
  album: string
  release_date: string
  track_number: number
  disc_number: number
  ext: string
  embedded_art: boolean
  mb_release_id: string
  mb_recording_id: string
  genre: string
  label: string
  favorite: boolean
  play_count: number
  source: string
  reachable: boolean
  is_available: boolean
  duration: number
  // KAMP-552: identity is the canonical `id`; the delivery paths/uris live here
  // (there is no more track-level file_path).
  sources: TrackSource[]
  // KAMP-633: canonical album identity from the albums row (via album_id). The
  // sibling `album`/`album_artist` are the track's display-or-tag value — NEVER
  // use them to key album identity (art/nav); use canonical_* for that and
  // display_* for rendering. All null for untagged (missing-album) tracks, which
  // the UI routes through the track id path (KAMP-554).
  album_id: number | null
  canonical_album_artist: string | null
  canonical_album: string | null
  display_album: string | null
  display_album_artist: string | null
  album_art_version: number | null
  // Only filled by a read that asked for `versions`, and by a batch edit's
  // results (KAMP-848/849).
  file_version?: string | null
  pending_title?: string | null
  // Every read has the last scan's totals (KAMP-850); one with a version has the
  // file's own, which a batch edit checks numbers against.
  track_total?: number | null
  disc_total?: number | null
  // KAMP-850's other detail fields. "; " between several artist ids,
  // composers, ISRCs or catalog numbers.
  compilation: boolean
  original_date: string
  mb_release_group_id: string
  mb_artist_ids: string
  composer: string
  sort_artist: string
  sort_album_artist: string
  sort_album: string
  sort_title: string
  isrc: string
  catalog_number: string
}

// The uri a track is reached by: prefer a local file source, else the first
// source (e.g. a bandcamp:// stream), else '' (a synthetic queue-restore stub).
export function trackUri(t: Pick<Track, 'sources'>): string {
  const srcs = t.sources ?? []
  return (srcs.find((s) => s.kind === 'file') ?? srcs[0])?.uri ?? ''
}

// The bandcamp sale_item_id encoded in a track's stream uri (bandcamp://<sid>/<n>),
// or null when the track has no bandcamp source.
export function trackSaleItemId(t: Pick<Track, 'sources'>): string | null {
  const uri = (t.sources ?? []).find((s) => s.uri.startsWith('bandcamp:'))?.uri
  return uri ? (uri.split('bandcamp:')[1]?.replace(/^\/+/, '').split('/')[0] ?? null) : null
}

export type Album = {
  album_artist: string
  album: string
  release_date: string
  track_count: number
  has_art: boolean
  missing_album: boolean
  // Non-null when missing_album=true: the canonical id of the card's single track,
  // used as the unique lookup key instead of (album_artist, album) (KAMP-554).
  track_id: number | null
  // MAX(file_mtime) across the album's tracks; appended to art URLs as ?v=
  // so the browser caches by URL and only re-fetches when files change on disk.
  art_version: number | null
  // MIN(date_added) across the album's tracks — used by the New Arrivals module.
  added_at: number | null
  // MAX(last_played) across the album's tracks — used by the Last Played module.
  last_played_at: number | null
  // SUM(play_count) / COUNT(*) across tracks — used by the Top Albums module.
  play_count_avg: number
  // True when the user has favorited this album (KAMP-293).
  favorite: boolean
  // True when any track in this album is individually favorited (KAMP-294).
  has_favorite_track: boolean
  // 'local' | 'bandcamp' | 'mixed' — derived from constituent track sources.
  source: 'local' | 'bandcamp' | 'mixed'
  // True when any track in this album has source !== 'local'.
  has_remote_tracks: boolean
  // Bandcamp sale_item_id parsed from constituent track file paths; undefined for local albums.
  sale_item_id?: string
  // True when this album is a Bandcamp pre-order (some tracks not yet released).
  is_preorder?: boolean
  // Streamable-track count Bandcamp reports; 0 => no streamable version, so
  // "Remove download" is hidden (it would strand the album) — KAMP-527.
  num_streamable_tracks?: number
  // Bandcamp album page URL — non-empty for Bandcamp albums; used for sharing.
  album_url?: string
  // User-set display overrides for streaming albums (KAMP-467). Undefined means no override.
  display_album?: string
  display_album_artist?: string
  // DISTINCT union of the album's track genres (KAMP-550); backs the library
  // genre filter. Canonical names, sorted NOCASE.
  genres: string[]
}

export type PlayerState = {
  playing: boolean
  position: number
  duration: number
  volume: number
  muted: boolean
  current_track: Track | null
  next_track: Track | null
  buffering: boolean
  // KAMP-814: the current wishlist track's streaming limit, when one applies.
  streaming_limit?: StreamingLimit | null
}

export type ScanResult = {
  added: number
  removed: number
  unchanged: number
  updated: number
}

export type CriteriaField =
  | 'track.favorite'
  | 'album.favorite'
  | 'album.play_count_avg'
  | 'track.play_count'
  | 'track.year'
  | 'track.last_played'
  | 'track.date_added'
  | 'track.genre'
  | 'track.artist'
  | 'track.album_artist'
  | 'track.album'
  | 'track.source'
  | 'in_playlist'

export type CriteriaOperator =
  | 'is'
  | 'is_not'
  | 'gt'
  | 'lt'
  | 'gte'
  | 'lte'
  | 'contains'
  | 'not_contains'
  | 'in_last_days'
  | 'in_last_weeks'
  | 'in_last_months'

export type CriteriaCondition = { field: CriteriaField; op: CriteriaOperator; value: string }
export type CriteriaGroup = {
  match: 'all' | 'any'
  negate: boolean
  conditions: CriteriaCondition[]
}
export type CriteriaDoc = { match: 'all' | 'any'; groups: CriteriaGroup[] }

export type Playlist = {
  id: number
  title: string
  favorite: boolean
  track_count: number
  created_at: number
  updated_at: number
  last_played_at: number | null
  criteria: CriteriaDoc | null
}

export type PlaylistTrack = Track & {
  playlist_track_id: number
  position: number
  last_played: number | null
  date_added: number | null
  // Canonical album identity (album_id, canonical_*, display_*, album_art_version)
  // is inherited from the base Track type (KAMP-633).
}

// Configurable base URL: defaults to localhost but can be overridden via
// environment variable for remote / mobile use cases.
const BASE_URL = import.meta.env.VITE_API_BASE_URL ?? 'http://127.0.0.1:47483'
const WS_BASE = BASE_URL.replace(/^http/, 'ws')

// Re-read on each call so a daemon restart's fresh token is always used.
function _getToken(): string | null {
  return window.api?.getApiToken?.() ?? null
}

function _authHeaders(extra?: Record<string, string>): Record<string, string> {
  const token = _getToken()
  return token ? { 'X-Kamp-Token': token, ...extra } : { ...extra }
}

function _sendPost(path: string, body?: unknown): Promise<Response> {
  return fetch(`${BASE_URL}${path}`, {
    method: 'POST',
    headers:
      body !== undefined ? _authHeaders({ 'Content-Type': 'application/json' }) : _authHeaders(),
    body: body !== undefined ? JSON.stringify(body) : undefined
  })
}

async function post<T>(path: string, body?: unknown): Promise<T> {
  const res = await _sendPost(path, body)
  if (!res.ok) throw new Error(`${res.status} ${res.statusText} — ${path}`)
  return res.json() as Promise<T>
}

// Like post(), but surfaces the server's `detail` the way del()/patch() do.
// post() has ~30 call sites and throws a bare "409 Conflict — <path>", which
// loses the one thing worth telling the user (KAMP-650).
async function postWithDetail<T>(path: string, body?: unknown): Promise<T> {
  const res = await _sendPost(path, body)
  if (!res.ok) {
    let message = `${res.status} ${res.statusText}`
    try {
      const json = (await res.json()) as { detail?: string }
      if (json.detail) message = json.detail
    } catch {
      // JSON parse failed — fall back to the HTTP status message.
    }
    const err = new Error(message) as Error & { status?: number }
    err.status = res.status
    throw err
  }
  return res.json() as Promise<T>
}

// For a route whose refusals carry data the caller shows (KAMP-846: a Review
// API 503 says when MusicBrainz may be asked again). Any answer resolves; only
// a request that got none, or a body that isn't JSON, rejects.
async function postForReply<T>(
  path: string,
  body?: unknown
): Promise<{ ok: boolean; status: number; body: T }> {
  const res = await _sendPost(path, body)
  return { ok: res.ok, status: res.status, body: (await res.json()) as T }
}

async function get<T>(path: string, signal?: AbortSignal): Promise<T> {
  const res = await fetch(`${BASE_URL}${path}`, { headers: _authHeaders(), signal })
  if (!res.ok) throw new Error(`${res.status} ${res.statusText} — ${path}`)
  return res.json() as Promise<T>
}

async function del<T>(path: string): Promise<T> {
  const res = await fetch(`${BASE_URL}${path}`, { method: 'DELETE', headers: _authHeaders() })
  if (!res.ok) {
    let message = `${res.status} ${res.statusText}`
    try {
      const json = (await res.json()) as { detail?: string }
      if (json.detail) message = json.detail
    } catch {
      // JSON parse failed — fall back to the HTTP status message.
    }
    throw new Error(message)
  }
  if (res.status === 204) return undefined as T
  return res.json() as Promise<T>
}

async function patch<T>(path: string, body: unknown): Promise<T> {
  const res = await fetch(`${BASE_URL}${path}`, {
    method: 'PATCH',
    headers: _authHeaders({ 'Content-Type': 'application/json' }),
    body: JSON.stringify(body)
  })
  if (!res.ok) {
    // Prefer the server's detail message over the raw HTTP status text.
    let message = `${res.status} ${res.statusText}`
    try {
      const json = (await res.json()) as { detail?: string }
      if (json.detail) message = json.detail
    } catch {
      // JSON parse failed — fall back to the HTTP status message.
    }
    throw new Error(message)
  }
  return res.json() as Promise<T>
}

async function put<T>(path: string, body: unknown): Promise<T> {
  const res = await fetch(`${BASE_URL}${path}`, {
    method: 'PUT',
    headers: _authHeaders({ 'Content-Type': 'application/json' }),
    body: JSON.stringify(body)
  })
  if (!res.ok) throw new Error(`${res.status} ${res.statusText} — ${path}`)
  return res.json() as Promise<T>
}

// ---------------------------------------------------------------------------
// Library
// ---------------------------------------------------------------------------

export const getAlbums = (sort = 'album_artist', dir = ''): Promise<Album[]> =>
  get(
    `/api/v1/albums?sort=${encodeURIComponent(sort)}${dir ? `&direction=${encodeURIComponent(dir)}` : ''}`
  )

// Top named albums by a denormalized metric (KAMP-615) — powers the Top Albums
// and Last Played home modules without the whole-library albums() scan.
// limit=0 means no cap; since (unix seconds, last_played only) applies a day window.
export const getTopAlbums = (
  metric: 'most_played' | 'last_played',
  limit = 0,
  since = 0
): Promise<Album[]> => get(`/api/v1/albums/top?metric=${metric}&limit=${limit}&since=${since}`)

// Returns the URL for an album's cover art; load it in an <img> src.
// The server returns 404 when no art is embedded — handle with onError.
// Pass trackId for a missing-album card (album tag empty) to resolve the single
// track by its canonical id instead of the (album_artist, album) key (KAMP-554).
// version (MAX file_mtime across the album's tracks) is appended as ?v=
// so the browser caches by URL and only re-fetches when files change on disk.
export const artUrl = (
  albumArtist: string,
  album: string,
  opts: { trackId?: number | null; version?: number | null } = {}
): string => {
  const base = `${BASE_URL}/api/v1/album-art?album_artist=${encodeURIComponent(albumArtist)}&album=${encodeURIComponent(album)}`
  const withId = opts.trackId != null ? `${base}&track_id=${opts.trackId}` : base
  return opts.version != null ? `${withId}&v=${opts.version}` : withId
}

export const playlistArtUrl = (playlistId: number, version?: number): string => {
  const base = `${BASE_URL}/api/v1/playlists/${playlistId}/art`
  return version != null ? `${base}?v=${version}` : base
}

// Returns the URL for a Discovery Crate pick's cover art (KAMP-649).
// The renderer CSP does not allow f4.bcbits.com and /api/v1/album-art only
// serves albums the user owns, so crate art is proxied and cached by the daemon.
// Gate on the crate item's own art_url being non-null before rendering — an item
// with no art 404s here, and ten cards firing doomed requests is avoidable.
// The server returns 404 for a missing or unfetchable cover — handle with onError.
// size is a Bandcamp rendition code: 10 (default) caps the long edge at 1200px
// preserving aspect; 0 is the artist's original upload, which can be several MB.
// Only those two are accepted — the 700px codes square and upscale small covers.
export const crateArtUrl = (itemId: number, size?: 0 | 10): string => {
  const base = `${BASE_URL}/api/v1/discovery/art?item_id=${itemId}`
  return size != null ? `${base}&s=${size}` : base
}

// KAMP-806/807: one Bandcamp wishlist row, newest `added` first. Identity is the
// (tralbum_id, tralbum_type) pair, never the id alone (see shared/wishlistView).
// added_at is `added` parsed to Unix seconds, or null when Bandcamp's string
// would not parse. Releases the user has since bought are already filtered out.
export type WishlistItem = {
  tralbum_id: string
  tralbum_type: string // 'a' album, 't' single track
  band_name: string
  item_title: string
  item_url: string
  item_art_id: string
  added: string
  added_at: number | null
  // A daemon-relative path to the cover proxy, or null with no art id.
  art_url: string | null
  // KAMP-819: listening summed over the release's materialized tracks.
  play_count: number
  last_played_at: number | null
}

// walked_at is the last COMPLETE walk in Unix seconds, or null if there has
// never been one. Rows can exist without it (a partial walk).
export type WishlistSnapshot = { items: WishlistItem[]; walked_at: number | null }

export const getWishlist = (): Promise<WishlistSnapshot> => get('/api/v1/wishlist')

// art_url is relative to the daemon. Prefix it like every other <img> source:
// from the packaged renderer's file:// origin a bare path resolves to
// file:///api/..., and Electron only adds the auth token to daemon requests.
export const wishlistArtUrl = (item: WishlistItem): string | null =>
  item.art_url ? `${BASE_URL}${item.art_url}` : null

// KAMP-808: one wishlist album's track list, fetched when its page opens.
// status per track: 'playable' | 'unreleased' | 'not_streamable'. No stream
// URL ever comes over this route; the daemon keeps those for playback.
export type WishlistTrack = {
  // 1-based page order: the key a row plays from (track_num can repeat).
  position: number
  track_num: number
  title: string
  duration: number
  status: string
}

// status: 'ok' | 'no_link' | 'host_blocked' | 'not_connected' | 'rate_limited'
// | 'unavailable'. retry_after (seconds) is set with 'rate_limited'. buy_url is
// the album's Bandcamp page after the daemon vetted it, or null.
export type WishlistTracks = {
  status: string
  retry_after: number
  reason: string
  buy_url: string | null
  tracks: WishlistTrack[]
}

// Rejects with an Error whose message starts "404" when the item left the
// wishlist (removed, or bought).
export const getWishlistTracks = (
  tralbumId: string,
  tralbumType: string
): Promise<WishlistTracks> =>
  get(
    `/api/v1/wishlist/tracks?tralbum_id=${encodeURIComponent(tralbumId)}` +
      `&tralbum_type=${encodeURIComponent(tralbumType)}`
  )

// KAMP-809: give a wishlist album's tracks real rows, so the existing id-based
// queue endpoints can play them. Same refusal statuses as the track list; the
// tracks come back in page order, unplayable ones included.
export type MaterializedWishlist = {
  status: string
  retry_after: number
  reason: string
  tracks: { id: number; position: number; track_num: number; status: string }[]
}

export const materializeWishlist = (
  tralbumId: string,
  tralbumType: string
): Promise<MaterializedWishlist> =>
  post('/api/v1/wishlist/materialize', { tralbum_id: tralbumId, tralbum_type: tralbumType })

// KAMP-811: take a release off the Bandcamp wishlist, then out of Kamp.
// Rejects with the daemon's machine reason as the message ('rate_limited',
// 'needs_login', 'not_connected', 'not_found', 'rejected', 'unsupported').
export const removeWishlist = (tralbumId: string, tralbumType: string): Promise<{ ok: boolean }> =>
  postWithDetail('/api/v1/wishlist/remove', {
    tralbum_id: tralbumId,
    tralbum_type: tralbumType
  })

// How many of a release's tracks sit in how many playlists, for the prompt
// before a removal (they stay there, unavailable).
export const getWishlistReferences = (
  tralbumId: string,
  tralbumType: string
): Promise<{ tracks: number; playlists: number }> =>
  get(
    `/api/v1/wishlist/references?tralbum_id=${encodeURIComponent(tralbumId)}` +
      `&tralbum_type=${encodeURIComponent(tralbumType)}`
  )

// A track's cover by the shape it has (shared/wishlistTrack): a wishlist
// release's cover, an untagged track by id, else its canonical album.
export const trackArtUrl = (track: ArtTrack): string => `${BASE_URL}${trackArtPath(track)}`

export type Artist = {
  name: string
  play_time: number // total elapsed playback seconds
  top_album: string | null
}

export const getArtists = (): Promise<string[]> => get('/api/v1/artists')

export const getTopArtists = (limit: number): Promise<Artist[]> =>
  get(`/api/v1/artists/top?limit=${limit}`)

export const getTopTracks = (limit: number): Promise<Track[]> =>
  get(`/api/v1/tracks/top?limit=${limit}`)

export type Stats = {
  track_count: number
  album_count: number
  artist_count: number
  total_play_seconds: number
  total_track_plays: number
  albums_played: number
  top_artist_name: string | null
  top_artist_seconds: number | null
  top_tracks: Track[]
}

export const getStats = (topTracks = 3): Promise<Stats> =>
  get(`/api/v1/stats?top_tracks=${topTracks}`)

export type MagicPlaylistContents = 'albums' | 'artists' | 'tracks'
export type MagicPlaylistSort = 'random' | 'last_played' | 'recently_added' | 'most_played'

export const getMagicPlaylistModuleContent = (
  playlistId: number,
  contents: MagicPlaylistContents,
  sort: MagicPlaylistSort,
  limit: number
): Promise<Album[] | Artist[] | PlaylistTrack[]> =>
  get(
    `/api/v1/playlists/${playlistId}/module-content?contents=${contents}&sort=${sort}&limit=${limit}`
  )

export const getTracksForAlbum = (
  albumArtist: string,
  album: string,
  trackId: number | null = null,
  { versions = false }: { versions?: boolean } = {}
): Promise<Track[]> => {
  const base = `/api/v1/tracks?album_artist=${encodeURIComponent(albumArtist)}&album=${encodeURIComponent(album)}`
  return get(
    `${base}${trackId != null ? `&track_id=${trackId}` : ''}${versions ? '&versions=true' : ''}`
  )
}

/** Many tracks' tags in one request, with a result for each (KAMP-848). */
export const batchTags = (tracks: BatchEdit[]): Promise<BatchReply> =>
  postWithDetail('/api/v1/tracks/batch-tags', { tracks })

export type PlaylistSearchResult = Playlist & { source: string }

export type SearchResult = {
  albums: Album[]
  tracks: Track[]
  playlists: PlaylistSearchResult[]
}

export const search = (
  q: string,
  sort = 'album_artist',
  dir = '',
  signal?: AbortSignal
): Promise<SearchResult> =>
  get(
    `/api/v1/search?q=${encodeURIComponent(q)}&sort=${encodeURIComponent(sort)}${dir ? `&direction=${encodeURIComponent(dir)}` : ''}`,
    signal
  )

export type RepeatMode = 'off' | 'queue' | 'album' | 'single'

export type QueueState = {
  tracks: Track[]
  position: number
  shuffle: boolean
  repeat: RepeatMode
}

export const getQueue = (): Promise<QueueState> => get('/api/v1/player/queue')

export const scanLibrary = (): Promise<ScanResult> => post('/api/v1/library/scan')

export const setLibraryPath = (path: string): Promise<{ ok: boolean }> =>
  post('/api/v1/config/library-path', { path })

// Keep in step with ACTIVE_VIEWS in kamp_core/ui_views.py: a view the server
// rejects silently reverts to library on the next relaunch.
const ACTIVE_VIEWS = [
  'home',
  'library',
  'playlists',
  'now-playing',
  'downloads',
  'crate',
  'wishlist',
  'review'
] as const
export type ActiveView = (typeof ACTIVE_VIEWS)[number]

export const isActiveView = (v: string): v is ActiveView =>
  (ACTIVE_VIEWS as readonly string[]).includes(v)

export type UiState = {
  // A plain string: a newer build may have persisted a view this one lacks.
  active_view: string
  sort_order:
    'album_artist' | 'album' | 'date_added' | 'last_played' | 'most_played' | 'release_date'
  sort_dir: 'asc' | 'desc'
  queue_panel_open: boolean
}

export const getUiState = (): Promise<UiState> => get('/api/v1/ui')
export const setActiveViewApi = (view: ActiveView): Promise<{ ok: boolean }> =>
  post('/api/v1/ui/active-view', { view })
export const setSortOrderApi = (
  sortOrder:
    'album_artist' | 'album' | 'date_added' | 'last_played' | 'most_played' | 'release_date',
  sortDir: 'asc' | 'desc'
): Promise<{ ok: boolean }> =>
  post('/api/v1/ui/sort-order', { sort_order: sortOrder, sort_dir: sortDir })
export const setQueuePanelApi = (open: boolean): Promise<{ ok: boolean }> =>
  post('/api/v1/ui/queue-panel', { open })

export type ScanProgress = {
  active: boolean
  current: number
  total: number
  current_file?: string | null
  current_artist?: string | null
  top_artist?: string | null
  num_albums?: number | null
  num_artists?: number | null
}

export const getScanProgress = (): Promise<ScanProgress> => get('/api/v1/library/scan/progress')

// KAMP-591: library-wide genre backfill (re-fetch genres for every album).
export type GenreBackfillProgress = {
  active: boolean
  done: number
  total: number
  state: 'idle' | 'running' | 'done' | 'cancelled' | 'error'
}

export const startGenreBackfill = (): Promise<{ ok: boolean; started: boolean }> =>
  post('/api/v1/genres/backfill')

export const cancelGenreBackfill = (): Promise<{ ok: boolean }> =>
  post('/api/v1/genres/backfill/cancel')

export const getGenreBackfillProgress = (): Promise<GenreBackfillProgress> =>
  get('/api/v1/genres/backfill/progress')

export type ConfigValues = {
  'paths.watch_folder': string | null
  'paths.library': string | null
  'musicbrainz.contact': string | null
  'artwork.min_dimension': number | null
  'artwork.max_bytes': number | null
  'artwork.save_format': string | null
  'tagging.lastfm_genres': boolean | null
  'tagging.bandcamp_genres': boolean | null
  'library.path_template': string | null
  'bandcamp.connected': boolean | null
  'bandcamp.username': string | null
  'bandcamp.ever_connected': boolean | null
  'bandcamp.format': string | null
  'bandcamp.poll_interval_minutes': number | null
  'bandcamp.collection_mode': string | null
  'lastfm.username': string | null
}

export const getConfig = (): Promise<ConfigValues> => get('/api/v1/config')

export const patchConfig = (key: string, value: string): Promise<{ ok: boolean }> =>
  patch('/api/v1/config', { key, value })

export const connectLastfm = (
  username: string,
  password: string
): Promise<{ ok: boolean; username: string }> =>
  // postWithDetail so a 422's message reaches the user (KAMP-750: "couldn't
  // store your Last.fm login securely...") instead of "422 Unprocessable Entity".
  postWithDetail('/api/v1/lastfm/connect', { username, password })

export const disconnectLastfm = (): Promise<{ ok: boolean }> => del('/api/v1/lastfm/connect')

export const getBandcampStatus = (): Promise<{ connected: boolean; username: string | null }> =>
  get('/api/v1/bandcamp/status')

export const disconnectBandcamp = (): Promise<{ ok: boolean }> => del('/api/v1/bandcamp/connect')

export const downloadAlbum = (saleItemId: string): Promise<{ ok: boolean }> =>
  post(`/api/v1/bandcamp/collection/${encodeURIComponent(saleItemId)}/download`)

export const removeDownload = (saleItemId: string): Promise<{ ok: boolean }> =>
  del(`/api/v1/bandcamp/collection/${encodeURIComponent(saleItemId)}/download`)

// ---------------------------------------------------------------------------
// Download queue (KAMP-568) — provider-neutral /api/v1/downloads surface
// ---------------------------------------------------------------------------

// One row of the download queue; mirrors the daemon's download_queue_items()
// (KAMP-564/566). Also the payload shape of the `download.queue` WS snapshot.
export type DownloadItem = {
  provider: string
  provider_item_id: string
  status: 'queued' | 'downloading' | 'failed'
  position: number
  size_bytes: number | null
  size_is_estimate: boolean
  error_text: string | null
  album_name: string | null
  album_artist: string | null
  artwork_ref: string | null
  queued_at: number
}

// paused_until: KAMP-639 rate-limit pause deadline (Unix seconds); absent on an
// older daemon, 0 when the queue is running.
export const getDownloads = (): Promise<{ items: DownloadItem[]; paused_until?: number }> =>
  get('/api/v1/downloads')

export const reorderDownloads = (providerItemIds: string[]): Promise<{ ok: boolean }> =>
  post('/api/v1/downloads/reorder', { provider_item_ids: providerItemIds })

export const retryDownload = (id: string): Promise<{ ok: boolean }> =>
  post(`/api/v1/downloads/${encodeURIComponent(id)}/retry`)

export const cancelDownload = (id: string): Promise<{ ok: boolean }> =>
  del(`/api/v1/downloads/${encodeURIComponent(id)}`)

// ---------------------------------------------------------------------------
// Crate (KAMP-650) — /api/v1/discovery surface
// ---------------------------------------------------------------------------

// One recommended album; mirrors LibraryIndex.crate_items(). Also the item shape
// of the `discovery.crate` WS snapshot.
export type CrateItem = {
  id: number // AUTOINCREMENT and never reused — the key for /items/{id}/* and art
  provider: string
  provider_item_id: string
  item_url: string
  artist: string
  title: string
  art_url: string | null // nullable — gate crateArtUrl() on this being set
  label: string
  release_date: string
  criterion: string // provider-scoped label, e.g. 'also_like'; never shown raw
  why: string // the clerk-card line
  seed: Record<string, unknown> // parsed seed_json; {} when the blob was malformed
  crate_no: number | null
  position: number | null
  // 'dismissed' is legacy-only (KAMP-674 removed pass): nothing writes it any
  // more, but rows on disk from before the removal still report it and must
  // render as ordinary records rather than crash a narrowed union.
  state: 'fresh' | 'previewed' | 'wishlisted' | 'dismissed' | 'purchased'
  first_seen_at: number
}

export type CrateState = 'idle' | 'building' | 'ready' | 'empty' | 'error' | 'paused'

// The whole crate in one payload. `filled`/`short` are authoritative: the daemon
// derives them from the stored rows whenever no build is running, so they are
// still right after a restart (KAMP-650).
export type CrateSnapshot = {
  state: CrateState
  crate_no: number | null
  filled: number
  short: boolean
  // KAMP-661: WHY the crate is short — everything else had already been shown,
  // rather than a budget stop or a rate limit. Unlike `short` this is not
  // re-derived from the stored rows, because nothing on disk records why a build
  // ended; it resets to false on a daemon restart, which is honest rather than
  // restating a guess.
  exhausted: boolean
  paused_until: number // Unix seconds; 0 when running
  // What the gather is looking at RIGHT NOW, in the clerk's voice (KAMP-693) —
  // "Seeing what sits next to Kid A…", "Pulling the Acid King shelf…". Pushed
  // once per seed fetched, so it changes every couple of seconds and is the only
  // thing that moves during the 15-30 seconds a dig takes. Empty except during a
  // dig, and cleared the moment one ends.
  digging: string
  thin: boolean // a library with no listening history yet — chart picks only
  items: CrateItem[]
  // KAMP-655: the digging history, computed on read and carried here so the
  // numbers are live without a second request. The crate-scoped tally that used
  // to sit beside this went with the end-of-crate line it fed (KAMP-699).
  stats: DiggingStats
}

// Deliberately not mutually exclusive: a record you previewed, wishlisted and
// bought counts in all three, because that is the honest account of a dig.
export type DiggingStats = {
  crates: number
  records: number
  previewed: number
  wishlisted: number
  purchased: number
}

export const getCrate = (): Promise<CrateSnapshot> => get('/api/v1/discovery/crate')

// KAMP-655: the digging history. Also on every crate snapshot, so the UI rarely
// needs this — it exists as the reconnect path and so "what does kamp know about
// my digging" has an address of its own.
export const getDiggingHistory = (): Promise<{ stats: DiggingStats }> =>
  get('/api/v1/discovery/stats')

// forgetSeen is a materially different act, not a stronger version of the same
// one: it drops the seen ledger, so records already shown come round again.
export const clearDiggingHistory = (forgetSeen: boolean): Promise<{ ok: boolean }> =>
  del(`/api/v1/discovery/history?forget_seen=${forgetSeen ? 'true' : 'false'}`)

// 409 while a crate is already building — postWithDetail keeps the server's
// message ("a crate is already building") instead of a bare status line.
export const newCrate = (): Promise<{ started: boolean }> =>
  postWithDetail('/api/v1/discovery/crate/new')

export const crateItemUrlCopied = (itemId: number): Promise<{ ok: boolean }> =>
  post(`/api/v1/discovery/items/${itemId}/url-copied`)

// --- Wishlist write (KAMP-653) ---------------------------------------------
// postWithDetail, not post: every failure here carries a machine reason the UI
// turns into the clerk's line, and plain post() would flatten all of them into
// "502 Bad Gateway — /api/v1/...".
//
// The daemon writes to Bandcamp FIRST and records the event only on a confirmed
// success, so the returned state is never optimistic. The rail's heart comes
// from the crate snapshot that follows, not from these responses.
export const wishlistCrateItem = (itemId: number): Promise<{ ok: boolean; wishlisted: boolean }> =>
  postWithDetail(`/api/v1/discovery/items/${itemId}/wishlist`)

export const unwishlistCrateItem = (
  itemId: number
): Promise<{ ok: boolean; wishlisted: boolean }> =>
  postWithDetail(`/api/v1/discovery/items/${itemId}/unwishlist`)

// --- Preview (KAMP-651) ----------------------------------------------------
// Preview runs on a second, isolated mpv so it cannot disturb the queue. It is
// daemon-owned and survives a renderer reload, which is why there is a state
// endpoint as well as an event.

export type PreviewTrack = { track_num: number; title: string; duration: number }

export type PreviewState = {
  state: 'idle' | 'preparing' | 'playing' | 'paused'
  item_id: number | null
  track_num: number | null
  title: string
  // position is a sample, not a stream: the daemon publishes on transitions and
  // the UI interpolates from position_updated_at rather than being told 4x/sec.
  position: number
  position_updated_at: number
  duration: number
  buffering: boolean
  tracks: PreviewTrack[]
  // 'not_found' | 'unavailable' | 'rate_limited' | 'expired' — each wants
  // different words on screen. 'expired' is the one that is not the record's
  // fault: Bandcamp signs stream URLs for about a day, so a record left on the
  // deck overnight has a dead link and a working album behind it (KAMP-673).
  error: string | null
  // The record still ON the deck with nothing playing, because the main
  // transport took the floor (KAMP-678). Set only while `state` is 'idle': it is
  // metadata about the deck, not a state of the engine, which is why the deck is
  // the one thing that reads it and every "is a preview live" check still just
  // reads `state`.
  parked_item_id: number | null
  parked_track_num: number | null
}

// An empty deck, as a value (KAMP-678). The deck's strip renders unconditionally
// so its transport is a visible affordance before anything is on — and so the
// error line has somewhere to live, since every failure publishes state=idle.
// A constant rather than a nullable prop: guarding ~150 lines of strip would put
// a future divergence at every `?.`, and a second component would drift from
// this one the first time the seek bar's CSS changed. Mirrors the daemon's
// _IDLE_STATE, which is also what `preview` is before loadPreview resolves.
export const IDLE_PREVIEW: PreviewState = {
  state: 'idle',
  item_id: null,
  track_num: null,
  title: '',
  position: 0,
  position_updated_at: 0,
  duration: 0,
  buffering: false,
  tracks: [],
  error: null,
  parked_item_id: null,
  parked_track_num: null
}

export const getPreviewState = (): Promise<PreviewState> => get('/api/v1/discovery/preview/state')

export const previewPlay = (itemId: number, trackNum?: number): Promise<PreviewState> =>
  post('/api/v1/discovery/preview/play', { item_id: itemId, track_num: trackNum ?? null })

// `fade` is read by 'stop' alone (KAMP-693): the crate moving on under a playing
// record rings it out, while Escape and the deck's own stop cut, because those
// are answers to "get off" and a fade there is a delay.
export const previewAction = (
  action: 'pause' | 'resume' | 'toggle' | 'stop' | 'next' | 'prev',
  opts?: { fade?: boolean }
): Promise<PreviewState> =>
  post(`/api/v1/discovery/preview/${action}`, opts?.fade ? { fade: true } : undefined)

export const previewSeek = (position: number): Promise<PreviewState> =>
  post('/api/v1/discovery/preview/seek', { position })

// ---------------------------------------------------------------------------
// Player
// ---------------------------------------------------------------------------

export const getPlayerState = (): Promise<PlayerState> => get('/api/v1/player/state')

export const playAlbum = (
  albumArtist: string,
  album: string,
  trackIndex = 0,
  trackId: number | null = null
): Promise<unknown> =>
  post('/api/v1/player/play', {
    album_artist: albumArtist,
    album,
    track_index: trackIndex,
    id: trackId
  })

export const pause = (): Promise<unknown> => post('/api/v1/player/pause')
export const resume = (): Promise<unknown> => post('/api/v1/player/resume')

// An AMBIGUOUS transport press — the spacebar, an arrow key, a media key
// (KAMP-736). These name neither player, so the daemon decides which of the two
// engines they mean; it is the only process that can see both.
//
// Use this for anything the user pressed without aiming at a transport. The
// explicit pause/resume/nextTrack/prevTrack above still address the MAIN player
// and are what the transport bar's own buttons call — pressing play there
// deliberately recovers your queue whatever was last audible.
export const transport = (
  action: 'play' | 'pause' | 'toggle' | 'next' | 'prev'
): Promise<unknown> => post('/api/v1/player/transport', { action })
export const stop = (): Promise<unknown> => post('/api/v1/player/stop')
export const seek = (position: number): Promise<unknown> =>
  post('/api/v1/player/seek', { position })
export const setVolume = (volume: number): Promise<unknown> =>
  post('/api/v1/player/volume', { volume })
export const setMuted = (muted: boolean): Promise<unknown> => post('/api/v1/player/mute', { muted })
export const nextTrack = (): Promise<unknown> => post('/api/v1/player/next')
export const prevTrack = (): Promise<unknown> => post('/api/v1/player/prev')
export const setShuffle = (shuffle: boolean, albumShuffle = false): Promise<unknown> =>
  post('/api/v1/player/shuffle', { shuffle, album_shuffle: albumShuffle })
export const setRepeat = (mode: RepeatMode): Promise<unknown> =>
  post('/api/v1/player/repeat', { mode })
export const addAlbumToQueue = (
  albumArtist: string,
  album: string,
  trackId: number | null = null
): Promise<unknown> =>
  post('/api/v1/player/queue/add-album', { album_artist: albumArtist, album, id: trackId })
export const playAlbumNext = (
  albumArtist: string,
  album: string,
  trackId: number | null = null
): Promise<unknown> =>
  post('/api/v1/player/queue/play-album-next', {
    album_artist: albumArtist,
    album,
    id: trackId
  })
export const insertAlbumAt = (
  albumArtist: string,
  album: string,
  index: number,
  trackId: number | null = null
): Promise<unknown> =>
  post('/api/v1/player/queue/insert-album', {
    album_artist: albumArtist,
    album,
    index,
    id: trackId
  })
// KAMP-809: queue explicit track ids as one album, in the given order (the
// album endpoints' `ids` form). Unavailable tracks are dropped server-side.
export const addTracksToQueue = (ids: number[]): Promise<unknown> =>
  post('/api/v1/player/queue/add-album', { ids })
export const playTracksNext = (ids: number[]): Promise<unknown> =>
  post('/api/v1/player/queue/play-album-next', { ids })
export const insertTracksAt = (ids: number[], index: number): Promise<unknown> =>
  post('/api/v1/player/queue/insert-album', { ids, index })
// KAMP-552: a track is addressed by its canonical id only (the file_path fallback
// is gone). id wins server-side.
export type TrackRef = { id: number }

export const addToQueue = (ref: TrackRef): Promise<unknown> =>
  post('/api/v1/player/queue/add', { id: ref.id })
export const insertIntoQueue = (ref: TrackRef, index: number): Promise<unknown> =>
  post('/api/v1/player/queue/insert', { id: ref.id, index })
export const playNext = (ref: TrackRef): Promise<unknown> =>
  post('/api/v1/player/queue/play-next', { id: ref.id })
export const moveQueueTrack = (fromIndex: number, toIndex: number): Promise<unknown> =>
  post('/api/v1/player/queue/move', { from_index: fromIndex, to_index: toIndex })
export const reorderQueue = (order: number[]): Promise<unknown> =>
  post('/api/v1/player/queue/reorder', { order })
// KAMP-821: refused with 409 "unavailable" when the track can't play now.
export const skipToQueueTrack = (position: number): Promise<unknown> =>
  postWithDetail('/api/v1/player/queue/skip-to', { position })
export const clearQueue = (): Promise<unknown> => post('/api/v1/player/queue/clear', {})
export const clearRemainingQueue = (position: number): Promise<unknown> =>
  post('/api/v1/player/queue/clear-remaining', { position })
export const removeFromQueue = (indices: number[]): Promise<unknown> =>
  post('/api/v1/player/queue/remove', { indices })
export const setTrackFavorite = (track: Track, favorite: boolean): Promise<unknown> =>
  // KAMP-538: identify the track by its canonical id (server is id-preferred).
  post('/api/v1/tracks/favorite', { id: track.id, favorite })

export type TrackTagsCollision = {
  collision: true
  target_path: string
  existing_track_id: number | null
}

export type TrackTagsDeferred = { deferred: true; op_id: number }

export async function patchTrackTags(
  trackId: number,
  title: string,
  overwrite = false
): Promise<Track | TrackTagsCollision | TrackTagsDeferred> {
  const res = await fetch(`${BASE_URL}/api/v1/tracks/${trackId}/tags`, {
    method: 'PATCH',
    headers: _authHeaders({ 'Content-Type': 'application/json' }),
    body: JSON.stringify({ title, overwrite })
  })
  if (res.status === 202) return res.json() as Promise<TrackTagsDeferred>
  if (res.status === 409) {
    const detail = (await res.json()) as {
      detail: { target_path: string; existing_track_id: number | null }
    }
    return { collision: true, ...detail.detail }
  }
  if (!res.ok) {
    let message = `${res.status} ${res.statusText}`
    try {
      const json = (await res.json()) as { detail?: string }
      if (json.detail && typeof json.detail === 'string') message = json.detail
    } catch {
      // ignore
    }
    throw new Error(message)
  }
  return res.json() as Promise<Track>
}
// Partial update (KAMP-582): send ONLY the field being edited — the server
// leaves absent fields untouched, so a display_artist edit can't clear a
// display_title override (or vice versa). Explicit null clears a field.
export type TrackDisplayFields = {
  display_title?: string | null
  display_artist?: string | null
}

export async function patchTrackDisplay(
  trackId: number,
  fields: TrackDisplayFields
): Promise<Track> {
  const res = await fetch(`${BASE_URL}/api/v1/tracks/${trackId}/display`, {
    method: 'PATCH',
    headers: _authHeaders({ 'Content-Type': 'application/json' }),
    body: JSON.stringify(fields)
  })
  if (!res.ok) throw new Error(`${res.status} ${res.statusText}`)
  return res.json() as Promise<Track>
}

export type TrackArtistDeferred = { deferred: true; op_id: number }

export async function patchTrackArtist(
  trackId: number,
  artist: string
): Promise<Track | TrackArtistDeferred> {
  const res = await fetch(`${BASE_URL}/api/v1/tracks/${trackId}/artist`, {
    method: 'PATCH',
    headers: _authHeaders({ 'Content-Type': 'application/json' }),
    body: JSON.stringify({ artist })
  })
  // 202: the track is playing — DB updated, file write deferred to track-end.
  if (res.status === 202) return res.json() as Promise<TrackArtistDeferred>
  if (!res.ok) {
    let message = `${res.status} ${res.statusText}`
    try {
      const json = (await res.json()) as { detail?: string }
      if (json.detail && typeof json.detail === 'string') message = json.detail
    } catch {
      // ignore
    }
    throw new Error(message)
  }
  return res.json() as Promise<Track>
}

export async function patchAlbumDisplay(
  albumArtist: string,
  album: string,
  displayAlbum: string | null,
  displayAlbumArtist: string | null
): Promise<Album> {
  const res = await fetch(`${BASE_URL}/api/v1/albums/display`, {
    method: 'PATCH',
    headers: _authHeaders({ 'Content-Type': 'application/json' }),
    body: JSON.stringify({
      album_artist: albumArtist,
      album,
      display_album: displayAlbum || null,
      display_album_artist: displayAlbumArtist || null
    })
  })
  if (!res.ok) throw new Error(`${res.status} ${res.statusText}`)
  return res.json() as Promise<Album>
}

export const setAlbumFavorite = (
  albumArtist: string,
  album: string,
  favorite: boolean
): Promise<unknown> =>
  post('/api/v1/albums/favorite', { album_artist: albumArtist, album, favorite })

export type AlbumTagsCollision = {
  collision: true
  collision_count: number
  first_path: string
}

export type AlbumTagsResult = {
  moved: Track[]
  deferred: { track_id: number; op_id: number; old_path: string; new_path: string }[]
  skipped: string[]
  failed: { track_id: number; old_path: string; new_path: string; error: string | null }[]
}

export async function patchAlbumTags(
  albumArtist: string,
  album: string,
  opts: { album?: string; album_artist?: string; overwrite?: boolean; skip_conflicts?: boolean }
): Promise<AlbumTagsResult | AlbumTagsCollision> {
  const params = new URLSearchParams({ album_artist: albumArtist, album })
  const res = await fetch(`${BASE_URL}/api/v1/albums/tags?${params}`, {
    method: 'PATCH',
    headers: _authHeaders({ 'Content-Type': 'application/json' }),
    body: JSON.stringify(opts)
  })
  if (res.status === 409) {
    const body = (await res.json()) as {
      detail: { collision_count: number; first_path: string } | string
    }
    // Filesystem collision (overwritable) — detail is an object with collision_count.
    if (typeof body.detail === 'object' && body.detail !== null) {
      return { collision: true, ...body.detail }
    }
    // Non-overridable conflict (e.g. album name already exists in streaming library).
    throw new Error(typeof body.detail === 'string' ? body.detail : '409 Conflict')
  }
  if (!res.ok) {
    let message = `${res.status} ${res.statusText}`
    try {
      const json = (await res.json()) as { detail?: string }
      if (json.detail && typeof json.detail === 'string') message = json.detail
    } catch {
      // ignore
    }
    throw new Error(message)
  }
  return res.json() as Promise<AlbumTagsResult>
}

export type AlbumMetaResult = {
  tracks: Track[]
}

export const patchAlbumMeta = (
  albumArtist: string,
  album: string,
  opts: {
    genre?: string
    // Multi-value genre (KAMP-586): the album's full genre set, applied to every track.
    genres?: string[]
    label?: string
    release_date?: string
    mb_release_id?: string
  }
): Promise<AlbumMetaResult> => {
  const params = new URLSearchParams({ album_artist: albumArtist, album })
  return patch(`/api/v1/albums/meta?${params}`, opts)
}

// Candidate genres for one album from the configured sources (KAMP-605). Read-only:
// the caller merges these into the album's genres and saves via patchAlbumMeta.
export const fetchAlbumGenres = (
  albumArtist: string,
  album: string
): Promise<{ genres: string[] }> => {
  const params = new URLSearchParams({ album_artist: albumArtist, album })
  return get(`/api/v1/albums/genres/fetch?${params}`)
}

// Every distinct genre in the library (KAMP-586), for the edit-panel autocomplete.
export async function getGenres(): Promise<string[]> {
  const res = await fetch(`${BASE_URL}/api/v1/genres`, { headers: _authHeaders() })
  if (!res.ok) throw new Error(`${res.status} ${res.statusText}`)
  return (await res.json()) as string[]
}

// Remove a genre from every tagged track (DB + file tags) and the DB (KAMP-606).
// Query param, not path — genre names can contain '/'.
export const deleteGenre = (name: string): Promise<{ ok: boolean; tracks_updated: number }> =>
  del(`/api/v1/genres?name=${encodeURIComponent(name)}`)

// Merge one genre into another (KAMP-607): retro-retags tracks + persists the
// source->target map. Rejects chains/self-merge (400) and backfill races (409).
export const mergeGenres = (
  source: string,
  target: string
): Promise<{ ok: boolean; tracks_updated: number }> =>
  post('/api/v1/genres/merge', { source, target })

export interface GenreMerge {
  source: string
  target: string
}

export const getGenreMerges = (): Promise<GenreMerge[]> => get('/api/v1/genres/merges')

// Rename a genre everywhere (DB + file tags) — KAMP-608. Renaming onto an
// existing genre folds the two (one-time). Rejects invalid names (400) and
// backfill races (409).
export const renameGenre = (
  old: string,
  next: string
): Promise<{ ok: boolean; tracks_updated: number }> =>
  post('/api/v1/genres/rename', { old, new: next })

// Delete a genre merge rule (KAMP-610) — future-only; already-merged tracks keep
// the target. Query param — names can contain '/'.
export const deleteGenreMerge = (source: string): Promise<{ ok: boolean }> =>
  del(`/api/v1/genres/merge?source=${encodeURIComponent(source)}`)

// Genre allow-list management (KAMP-610).
export interface GenreAllowlist {
  extras: string[]
  defaults: string[]
}

export const getGenreAllowlist = (): Promise<GenreAllowlist> => get('/api/v1/genres/allowlist')

export const addAllowlistEntry = (name: string): Promise<{ ok: boolean; extras: string[] }> =>
  post('/api/v1/genres/allowlist', { name })

export const revertAllowlist = (): Promise<{ ok: boolean }> =>
  post('/api/v1/genres/allowlist/revert')

// ---------------------------------------------------------------------------
// MusicBrainz lookup (KAMP-230, shallow candidates + lazy hydration KAMP-584)
// ---------------------------------------------------------------------------

export type MusicBrainzTrack = {
  track_number: number
  disc_number: number
  title: string
  recording_mbid: string
  // Credited track artist (KAMP-583) — diverges from the album artist on
  // compilations. Empty when MB has no credit for the track.
  artist: string
  // Tracks on this track's disc (KAMP-844). 0 when MB lists no media.
  total_tracks: number
}

// Shallow search candidate — deliberately has no tracks field, so an
// un-hydrated candidate can never be mistaken for a release with zero
// matching tracks. Hydrate via fetchMusicBrainzRelease before applying.
export type MusicBrainzCandidate = {
  mbid: string
  release_group_mbid: string
  title: string
  album_artist: string
  release_date: string
  label: string
  release_type: string
  is_current: boolean
}

export type MusicBrainzRelease = {
  mbid: string
  release_group_mbid: string
  title: string
  album_artist: string
  release_date: string
  label: string
  release_type: string
  tracks: MusicBrainzTrack[]
  // KAMP-844 "More fields": the release group's first release date, and the
  // number of discs.
  original_date: string
  total_discs: number
}

export async function fetchMusicBrainzCandidates(
  albumArtist: string,
  album: string,
  signal: AbortSignal
): Promise<MusicBrainzCandidate[]> {
  const params = new URLSearchParams({ album_artist: albumArtist, album })
  const res = await fetch(`${BASE_URL}/api/v1/albums/musicbrainz?${params}`, {
    headers: _authHeaders(),
    signal
  })
  if (!res.ok) {
    let message = `${res.status} ${res.statusText}`
    try {
      const json = (await res.json()) as { detail?: string }
      if (json.detail && typeof json.detail === 'string') message = json.detail
    } catch {
      // ignore
    }
    throw new Error(message)
  }
  const data = (await res.json()) as { candidates: MusicBrainzCandidate[] }
  return data.candidates
}

// KAMP-838, KAMP-863: Re-check tags. The daemon plans a repair from the
// album's own files and MusicBrainz, and Apply writes that plan. The token
// ties Apply to the files the preview read; a 409 means they changed, or the
// daemon no longer holds the preview.
async function _recheckPost<T>(path: string, init: RequestInit): Promise<T> {
  const res = await fetch(`${BASE_URL}${path}`, {
    method: 'POST',
    ...init,
    headers: _authHeaders(init.body ? { 'Content-Type': 'application/json' } : undefined)
  })
  if (!res.ok) {
    let message = `${res.status} ${res.statusText}`
    try {
      message = errorMessage(((await res.json()) as { detail?: unknown }).detail, message)
    } catch {
      // ignore: keep the status line
    }
    throw new Error(message)
  }
  return (await res.json()) as T
}

export function recheckAlbumPreview(
  albumArtist: string,
  album: string,
  signal?: AbortSignal
): Promise<RecheckPlan> {
  const params = new URLSearchParams({ album_artist: albumArtist, album })
  return _recheckPost(`/api/v1/albums/recheck/preview?${params}`, { signal })
}

export function recheckAlbumApply(
  albumArtist: string,
  album: string,
  token: string
): Promise<RecheckResult> {
  return _recheckPost('/api/v1/albums/recheck/apply', {
    body: JSON.stringify({ album_artist: albumArtist, album, token })
  })
}

export async function fetchMusicBrainzRelease(
  mbid: string,
  signal: AbortSignal
): Promise<MusicBrainzRelease> {
  const res = await fetch(
    `${BASE_URL}/api/v1/albums/musicbrainz/release/${encodeURIComponent(mbid)}`,
    { headers: _authHeaders(), signal }
  )
  if (!res.ok) {
    let message = `${res.status} ${res.statusText}`
    try {
      const json = (await res.json()) as { detail?: string }
      if (json.detail && typeof json.detail === 'string') message = json.detail
    } catch {
      // ignore
    }
    throw new Error(message)
  }
  return (await res.json()) as MusicBrainzRelease
}

export async function patchTrackMeta(trackId: number, mbRecordingId: string): Promise<Track> {
  const res = await fetch(`${BASE_URL}/api/v1/tracks/${trackId}/meta`, {
    method: 'PATCH',
    headers: _authHeaders({ 'Content-Type': 'application/json' }),
    body: JSON.stringify({ mb_recording_id: mbRecordingId })
  })
  if (!res.ok) {
    let message = `${res.status} ${res.statusText}`
    try {
      const json = (await res.json()) as { detail?: string }
      if (json.detail && typeof json.detail === 'string') message = json.detail
    } catch {
      // ignore
    }
    throw new Error(message)
  }
  return res.json() as Promise<Track>
}

// ---------------------------------------------------------------------------
// Needs Review (KAMP-845/846)
// ---------------------------------------------------------------------------

export const getReviews = (status: ReviewFilter): Promise<ReviewList> =>
  get(`/api/v1/reviews?status=${status}`)

export const getReviewCount = (): Promise<{ open: number }> => get('/api/v1/reviews/count')

export const getReview = (id: number): Promise<ReviewItem> => get(`/api/v1/reviews/${id}`)

// Compare against another release; writes nothing. MusicBrainz being limited or
// offline is an answer ('limited'), any other refusal an error.
export async function pickReviewRelease(id: number, mbid: string): Promise<ReviewPickReply> {
  const { ok, status, body } = await postForReply<
    ReviewItem & { code?: string; retry_after?: number; item?: ReviewItem }
  >(`/api/v1/reviews/${id}/pick`, { release_mbid: mbid })
  if (ok) return { kind: 'item', item: body }
  if (status === 503 && body.code === 'musicbrainz_unavailable') {
    return { kind: 'limited', retryAfter: body.retry_after ?? 0, item: body.item ?? null }
  }
  throw new Error(`${status} for a review pick`)
}

// Every action answers with what it did, or a refusal that says why; both are
// for shared/reviewActions.ts to read. Rejects only when there was no answer,
// so the caller knows the write may still have happened (KAMP-847).
export const actOnReview = (
  id: number,
  action: ReviewAction,
  body?: Record<string, unknown>
): Promise<ActionReply> => postForReply(`/api/v1/reviews/${id}/${action}`, body)

// ---------------------------------------------------------------------------
// WebSocket state stream
// ---------------------------------------------------------------------------

export type StateMessage = PlayerState & { type: 'player.state' }
export type TrackChangedMessage = PlayerState & { type: 'track.changed' }
export type LibraryChangedMessage = { type: 'library.changed' }
export type AlbumRenameProgressMessage = {
  type: 'album.rename.progress'
  done: number
  total: number
}
export type DeferredOpCompletedMessage = {
  type: 'deferred_op.completed'
  op_id: number
  track_id: number
}
export type AudioLevelMessage = {
  type: 'audio.level'
  left_db: number
  right_db: number
  crest_db: number
  peak_db: number
}
export type AlbumDownloadMessage = {
  type: 'bandcamp.album-download'
  sale_item_id: string
  // 'failed' is emitted by the queue worker (process_next_download); 'error' by the
  // direct single-album download path. Both signal a failure.
  state: 'queued' | 'downloading' | 'done' | 'error' | 'failed' | 'removed'
  // KAMP-436: byte-progress percent (0–100). Present only on 'downloading'
  // updates when the server knows the total size; absent → keep the pulse.
  progress?: number
}
export type MagicPlaylistUpdatedMessage = {
  type: 'magic_playlist.updated'
  id: number
}
export type PipelineStageMessage = {
  type: 'pipeline.stage'
  stage: string
  // KAMP-562: the album being processed (null for non-download drops). `committed`
  // is true on the terminal empty-stage reset only when the item reached the
  // library, so the UI can tell success (rescan coming) from quarantine.
  sale_item_id?: string | null
  committed?: boolean
  // KAMP-558: human-readable album label for the pipeline indicator tooltip
  // ("" before extraction, and for pre-558 daemons).
  album?: string
}
// KAMP-566/568: full download-queue snapshot for the Downloads view, broadcast
// on every queue transition. `items` is the same shape as GET /api/v1/downloads.
export type DownloadQueueMessage = {
  type: 'download.queue'
  items: DownloadItem[]
  // KAMP-639: Unix timestamp the queue is paused until while it waits out a
  // Bandcamp rate limit; 0 (or absent, on an older daemon) when running.
  // Without this the queue just stops with every row still reading "queued",
  // which is indistinguishable from a hang.
  paused_until?: number
}
// KAMP-650: the whole crate in one snapshot, broadcast on every build transition
// and on every per-item event. Same shape as GET /api/v1/discovery/crate, which
// is the source of truth on mount and reconnect — _broadcast no-ops with no
// client attached, so a client that missed the build has to ask.
export type DiscoveryCrateMessage = { type: 'discovery.crate' } & CrateSnapshot

// KAMP-651: preview transport state. Pushed on transitions, not per frame —
// see PreviewState.position.
export type DiscoveryPreviewMessage = { type: 'discovery.preview' } & PreviewState

// KAMP-654: crate picks the user has since bought, found by a collection sync.
// Batched — attribution runs once per sync and can turn up several at once.
export type PurchasedPick = { id: number; artist: string; title: string }
// Carries artist/title rather than just ids on purpose: the crate snapshot only
// ever rebuilds the LATEST crate, so a pick bought out of an older one has no
// card on screen to read them from.
export type DiscoveryPurchasedMessage = {
  type: 'discovery.purchased'
  items: PurchasedPick[]
}

// KAMP-806: the whole wishlist, pushed after a walk, after each sync and after
// a wishlist write from the Crate. Same shape as GET /api/v1/wishlist.
export type WishlistItemsMessage = { type: 'wishlist.items' } & WishlistSnapshot

export type ServerMessage =
  | WishlistItemsMessage
  | StateMessage
  | TrackChangedMessage
  | LibraryChangedMessage
  | AlbumRenameProgressMessage
  | DeferredOpCompletedMessage
  | AudioLevelMessage
  | AlbumDownloadMessage
  | MagicPlaylistUpdatedMessage
  | PipelineStageMessage
  | DownloadQueueMessage
  | DiscoveryCrateMessage
  | DiscoveryPreviewMessage
  | DiscoveryPurchasedMessage

export async function getDeferredOps(): Promise<{ op_id: number; track_id: number }[]> {
  const res = await fetch(`${BASE_URL}/api/v1/deferred-ops`, {
    headers: _authHeaders()
  })
  if (!res.ok) return []
  return res.json() as Promise<{ op_id: number; track_id: number }[]>
}

// One named handler per server message (KAMP-807). This used to be 15
// positional callbacks, where each new one had to be appended last and a
// misplaced argument would silently bind to the wrong event.
export type StateStreamHandlers = {
  onState: (state: PlayerState) => void
  onClose?: () => void
  onOpen?: () => void
  onLibraryChanged?: () => void
  onAlbumRenameProgress?: (done: number, total: number) => void
  onDeferredOpCompleted?: (trackId: number, opId: number) => void
  onAudioLevel?: (leftDb: number, rightDb: number, crestDb: number, peakDb: number) => void
  onTrackChanged?: () => void
  onAlbumDownload?: (
    saleItemId: string,
    state: 'queued' | 'downloading' | 'done' | 'error' | 'failed' | 'removed',
    progress?: number
  ) => void
  onMagicPlaylistUpdated?: (id: number) => void
  // KAMP-562: per-album pipeline stage. Named distinctly from the preload's
  // global `onPipelineStage` (which drives the nav-bar indicator).
  onAlbumPipelineStage?: (saleItemId: string | null, stage: string, committed: boolean) => void
  // KAMP-568: full download-queue snapshot for the Downloads view.
  onDownloadQueue?: (items: DownloadItem[], pausedUntil: number) => void
  // KAMP-650: full crate snapshot for the Crate view.
  onDiscoveryCrate?: (snapshot: CrateSnapshot) => void
  // KAMP-651: preview transport state.
  onDiscoveryPreview?: (state: PreviewState) => void
  // KAMP-654: crate picks the user has bought, batched per sync.
  onDiscoveryPurchased?: (items: PurchasedPick[]) => void
  // KAMP-807: the whole wishlist snapshot for the Wishlist view.
  onWishlist?: (snapshot: WishlistSnapshot) => void
}

export function connectStateStream({
  onState,
  onClose,
  onOpen,
  onLibraryChanged,
  onAlbumRenameProgress,
  onDeferredOpCompleted,
  onAudioLevel,
  onTrackChanged,
  onAlbumDownload,
  onMagicPlaylistUpdated,
  onAlbumPipelineStage,
  onDownloadQueue,
  onDiscoveryCrate,
  onDiscoveryPreview,
  onDiscoveryPurchased,
  onWishlist
}: StateStreamHandlers): () => void {
  const ws = new WebSocket(`${WS_BASE}/api/v1/ws`)

  ws.onopen = () => onOpen?.()

  ws.onmessage = (event) => {
    try {
      const msg = JSON.parse(event.data as string) as ServerMessage
      if (msg.type === 'player.state') onState(msg)
      else if (msg.type === 'track.changed') onTrackChanged?.()
      else if (msg.type === 'library.changed') onLibraryChanged?.()
      else if (msg.type === 'album.rename.progress') onAlbumRenameProgress?.(msg.done, msg.total)
      else if (msg.type === 'deferred_op.completed')
        onDeferredOpCompleted?.(msg.track_id, msg.op_id)
      else if (msg.type === 'audio.level')
        onAudioLevel?.(msg.left_db, msg.right_db, msg.crest_db, msg.peak_db)
      else if (msg.type === 'bandcamp.album-download')
        onAlbumDownload?.(msg.sale_item_id, msg.state, msg.progress)
      else if (msg.type === 'magic_playlist.updated') onMagicPlaylistUpdated?.(msg.id)
      else if (msg.type === 'pipeline.stage')
        onAlbumPipelineStage?.(msg.sale_item_id ?? null, msg.stage, msg.committed ?? false)
      else if (msg.type === 'download.queue') onDownloadQueue?.(msg.items, msg.paused_until ?? 0)
      // DiscoveryCrateMessage is CrateSnapshot plus `type`, so it satisfies the
      // callback as-is; the discriminator rides along inertly.
      else if (msg.type === 'discovery.crate') onDiscoveryCrate?.(msg)
      else if (msg.type === 'discovery.preview') onDiscoveryPreview?.(msg)
      else if (msg.type === 'discovery.purchased') onDiscoveryPurchased?.(msg.items)
      else if (msg.type === 'wishlist.items')
        onWishlist?.({ items: msg.items, walked_at: msg.walked_at })
    } catch {
      // malformed message — ignore
    }
  }

  // KAMP-684: set once teardown begins, so a close event already in flight
  // cannot reach onClose (which is what schedules a reconnect) and so calling
  // the disposer twice is harmless.
  let disposed = false

  ws.onclose = () => {
    if (disposed) return
    onClose?.()
  }

  // Keep state fresh while playing: poll at ~4 Hz.
  const interval = setInterval(() => {
    if (ws.readyState === WebSocket.OPEN) ws.send('ping')
  }, 250)

  return () => {
    // KAMP-684: teardown has to be silent as well as complete. Closing an OPEN
    // socket fires onclose asynchronously, and that handler is what schedules
    // the reconnect — so disposing a live stream used to spawn a replacement
    // socket and a 250ms interval that nothing held a handle to. Flag first,
    // detach the handler, then close.
    if (disposed) return
    disposed = true
    clearInterval(interval)
    ws.onclose = null
    ws.close()
  }
}

// ---------------------------------------------------------------------------
// iTunes album art search / apply (KAMP-341)
// ---------------------------------------------------------------------------

export type ItunesArtCandidate = {
  title: string
  artist: string
  preview_url: string
  // mzstatic URL with "{size}" placeholder (e.g. replace with "600x600bb")
  artwork_url_template: string
}

export async function searchAlbumArt(
  albumArtist: string,
  album: string,
  signal: AbortSignal
): Promise<ItunesArtCandidate[]> {
  const params = new URLSearchParams({ album_artist: albumArtist, album })
  const res = await fetch(`${BASE_URL}/api/v1/albums/art/search?${params}`, {
    headers: _authHeaders(),
    signal
  })
  if (!res.ok) throw new Error(`art search failed: ${res.status}`)
  const data = await res.json()
  return data.candidates as ItunesArtCandidate[]
}

export async function applyAlbumArt(
  albumArtist: string,
  album: string,
  artworkUrlTemplate: string
): Promise<Album> {
  const res = await fetch(`${BASE_URL}/api/v1/albums/art/apply`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json', ..._authHeaders() },
    body: JSON.stringify({
      album_artist: albumArtist,
      album,
      artwork_url_template: artworkUrlTemplate
    })
  })
  if (!res.ok) {
    const detail = await res.json().catch(() => ({ detail: res.statusText }))
    throw new Error(detail?.detail ?? res.statusText)
  }
  return res.json() as Promise<Album>
}

export async function applyAlbumArtLocal(
  albumArtist: string,
  album: string,
  file: File
): Promise<Album> {
  const form = new FormData()
  form.append('album_artist', albumArtist)
  form.append('album', album)
  form.append('file', file)
  const res = await fetch(`${BASE_URL}/api/v1/albums/art/apply-local`, {
    method: 'POST',
    headers: _authHeaders(),
    body: form
  })
  if (!res.ok) {
    const detail = await res.json().catch(() => ({ detail: res.statusText }))
    throw new Error(detail?.detail ?? res.statusText)
  }
  return res.json() as Promise<Album>
}

// ---------------------------------------------------------------------------
// Playlists (KAMP-441)
// ---------------------------------------------------------------------------

export async function applyPlaylistArtLocal(playlistId: number, file: File): Promise<Playlist> {
  const form = new FormData()
  form.append('file', file)
  const res = await fetch(`${BASE_URL}/api/v1/playlists/${playlistId}/art`, {
    method: 'POST',
    headers: _authHeaders(),
    body: form
  })
  if (!res.ok) {
    const detail = await res.json().catch(() => ({ detail: res.statusText }))
    throw new Error(detail?.detail ?? res.statusText)
  }
  return res.json() as Promise<Playlist>
}

// KAMP-821: both refuse with 409 "unavailable" when the chosen track can't
// play now (a capped wishlist track, a pre-order). See isUnavailable().
export const playPlaylist = (playlistId: number, startIndex = 0): Promise<void> =>
  postWithDetail('/api/v1/player/play-playlist', {
    playlist_id: playlistId,
    start_index: startIndex
  })

export const playFiles = (trackIds: number[], startIndex = 0): Promise<void> =>
  // KAMP-538: play-files by canonical track ids (server accepts `ids`, id-preferred).
  postWithDetail('/api/v1/player/play-files', { ids: trackIds, start_index: startIndex })

/** True for the daemon refusing to start a track that can't play now (KAMP-821). */
export function isUnavailable(err: unknown): boolean {
  return (
    err instanceof Error &&
    (err as Error & { status?: number }).status === 409 &&
    err.message === 'unavailable'
  )
}

export const getPlaylists = (): Promise<Playlist[]> => get('/api/v1/playlists')

export const getPlaylist = (id: number): Promise<Playlist> => get(`/api/v1/playlists/${id}`)

export const createPlaylist = (title: string): Promise<Playlist> =>
  post('/api/v1/playlists', { title })

export const patchPlaylist = (
  id: number,
  updates: { title?: string; favorite?: boolean }
): Promise<Playlist> => patch(`/api/v1/playlists/${id}`, updates)

export const deletePlaylist = (id: number): Promise<void> => del(`/api/v1/playlists/${id}`)

export const getPlaylistTracks = (id: number): Promise<PlaylistTrack[]> =>
  get(`/api/v1/playlists/${id}/tracks`)

export const addTrackToPlaylist = (playlistId: number, trackId: number): Promise<void> =>
  // KAMP-538: add by canonical track id (server is id-preferred).
  post(`/api/v1/playlists/${playlistId}/tracks`, { id: trackId })

export const addAlbumToPlaylist = (id: number, albumArtist: string, album: string): Promise<void> =>
  post(`/api/v1/playlists/${id}/tracks`, { album_artist: albumArtist, album })

export const removeTrackFromPlaylist = (id: number, playlistTrackId: number): Promise<void> =>
  del(`/api/v1/playlists/${id}/tracks/${playlistTrackId}`)

export const reorderPlaylistTracks = (id: number, trackIds: number[]): Promise<void> =>
  put(`/api/v1/playlists/${id}/order`, { track_ids: trackIds })

export const recordPlaylistPlayed = (id: number): Promise<void> =>
  post(`/api/v1/playlists/${id}/played`, {})

export const previewCriteria = (criteria: CriteriaDoc): Promise<{ count: number }> =>
  post('/api/v1/criteria/preview', { criteria })

export const createMagicPlaylist = (title: string, criteria: CriteriaDoc): Promise<Playlist> =>
  post('/api/v1/playlists', { title, criteria })

export const updateMagicPlaylistCriteria = (id: number, criteria: CriteriaDoc): Promise<Playlist> =>
  put(`/api/v1/playlists/${id}/criteria`, { criteria })
