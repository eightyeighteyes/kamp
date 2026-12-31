/**
 * Zustand store.
 *
 * All player and library state lives here. The renderer is a pure view layer:
 * components read from the store and dispatch actions — they hold no state
 * of their own that belongs in the daemon.
 */

import { create } from 'zustand'
import * as api from './api/client'
import type { RepeatMode } from './api/client'
import type {
  ActiveView,
  Album,
  AlbumTagsCollision,
  ConfigValues,
  CrateItem,
  CrateSnapshot,
  CrateState,
  PreviewState,
  PurchasedPick,
  CriteriaDoc,
  DownloadItem,
  PlayerState,
  Playlist,
  PlaylistTrack,
  GenreBackfillProgress,
  QueueState,
  ScanProgress,
  ScanResult,
  SearchResult,
  Track,
  WishlistItem,
  WishlistSnapshot,
  WishlistTracks
} from './api/client'
import { sameWishlistItem, wishlistKey } from '../../shared/wishlistView'
import type { WishlistIdentity } from '../../shared/wishlistView'
import { wishlistRefOf } from '../../shared/wishlistTrack'
import { flattenGroups, selectionAfter } from '../../shared/reviewView'
import type { ReviewFilter, ReviewGroup } from '../../shared/reviewView'
import {
  EMPTY_ENTRY,
  landFailure,
  landItem,
  landPick,
  landRefusal,
  refreshPlan,
  retryPlan,
  startGet,
  startPick
} from '../../shared/reviewEntry'
import type { RequestPlan, ReviewEntry } from '../../shared/reviewEntry'
import { albumForTrackNav } from './utils/albumFromTrack'
import type { DisplayStyle } from './components/modules/registry'
import { applyTheme } from '../../shared/theme'
import type { ThemeName } from '../../shared/theme'
import {
  LEGACY_GLOW_KEY,
  NOW_PLAYING_ANIMATION_KEY,
  legacyGlowValue,
  resolveNowPlayingAnimation
} from '../../shared/nowPlayingAnimation'
import type { NowPlayingAnimationId, NowPlayingOverrideId } from '../../shared/nowPlayingAnimation'
import {
  HIGHLIGHT_ENABLED_KEY,
  HIGHLIGHT_STYLE_KEY,
  resolveHighlightStyle
} from '../../shared/newArrivalHighlight'
import type { HighlightChoice, HighlightStyle } from '../../shared/newArrivalHighlight'
import type { MagicPlaylistContents, MagicPlaylistSort } from './api/client'
import { jsonEqual } from './utils/jsonEqual'

export type TrackDisplaySize = 'teeny' | 'less-teeny' | 'large-print'

export type MagicPlaylistModuleConfig = {
  playlistId: number | null
  sort: MagicPlaylistSort
  contents: MagicPlaylistContents
  items: number
}
export type PlasmaMode = 'always' | 'sometimes' | 'never'
export type TraceStyle = 'clean' | 'glowy' | 'trippy'
// The Preferences dialog tabs. Shared by the store and PreferencesDialog so the
// two unions can't drift (they previously disagreed on 'tagging').
export type PrefsTab = 'about' | 'general' | 'tagging' | 'services' | 'extensions'

type LibraryState = {
  // False until the first loadLibrary() resolves, so AlbumGrid can distinguish
  // "still loading" from a genuinely empty library and not flash the empty
  // message during the initial fetch (KAMP-615).
  loaded: boolean
  albums: Album[]
  artists: string[]
  genres: string[]
  selectedArtist: string | null
  // Active genre filter (KAMP-550). Mutually exclusive with selectedArtist:
  // picking one clears the other.
  selectedGenre: string | null
  selectedAlbum: Album | null
  tracks: Track[]
  tracksAlbumKey: string | null // "artist\0album" key for the loaded track list
  playlists: Playlist[]
  selectedPlaylist: Playlist | null
  playlistTracks: PlaylistTrack[]
  playlistTracksLoading: boolean
}

type PlayerStore = {
  player: PlayerState
  // Volume to restore when unmuting (KAMP-559). Mirrors the daemon's pre_mute_volume
  // so the optimistic unmute can restore the slider before the next state broadcast.
  preMuteVolume: number
  library: LibraryState
  serverStatus: 'connected' | 'reconnecting' | 'disconnected'
  scanStatus: 'idle' | 'scanning' | 'done' | 'error'
  lastScanResult: ScanResult | null
  scanError: string | null
  scanProgress: ScanProgress | null
  // KAMP-591: library-wide genre backfill progress (null when never started this session).
  genreBackfill: GenreBackfillProgress | null

  leftDb: number | null
  rightDb: number | null
  crestDb: number | null
  peakDb: number | null

  configuredLibraryPath: string | null
  activeView: ActiveView
  // Last view active before the current one, used so Esc in Downloads can return
  // to where the user came from. In-memory only (not persisted to daemon UI state).
  previousView: ActiveView | null
  moduleOrder: string[]
  hiddenModules: string[]
  moduleDisplayStyles: Record<string, DisplayStyle>
  lastPlayedCount: number
  lastPlayedDays: number
  lastPlayedVersion: number
  recentlyAddedCount: number
  recentlyAddedDays: number
  highlightEnabled: boolean
  highlightCutoffSecs: number
  highlightStyle: HighlightStyle
  // KAMP-561/766: which ambient animation plays behind the Now Playing art.
  nowPlayingAnimation: NowPlayingAnimationId
  // KAMP-780: diagnostics-only background shown instead of nowPlayingAnimation.
  // Ephemeral by design (never written to localStorage).
  nowPlayingOverride: NowPlayingOverrideId | null
  // KAMP-769: whether Now Playing shows the album art over the animation.
  nowPlayingArtVisible: boolean
  // KAMP-544: ephemeral, non-persisted "played this session" echo — album key ->
  // epoch-seconds captured when playback started. Masks the latency between
  // hitting play and the server's last_played_at syncing back into the album list
  // so the new-arrival sparkle vanishes instantly. Not written to localStorage:
  // on restart last_played_at alone governs, and a later content bump (added_at >
  // this timestamp) re-shows the highlight for free.
  playedHighlights: Map<string, number>
  topAlbumsCount: number
  topTracksCount: number
  topArtistsCount: number
  statsTopTracksCount: number
  favoritePlaylistsCount: number
  favoritePlaylistsSortOrder: 'last_played_at' | 'title'
  magicPlaylistConfigs: Record<string, MagicPlaylistModuleConfig>
  magicPlaylistVersion: number
  flashTrackId: number | null
  baseKampEditMode: boolean
  stereoRackTrackSize: TrackDisplaySize
  stereoRackPlasmaMode: PlasmaMode
  stereoRackTraceStyle: TraceStyle
  albumEditMode: boolean
  albumMetaExpanded: boolean
  albumRenameProgress: { done: number; total: number } | null
  sortOrder:
    'album_artist' | 'album' | 'date_added' | 'last_played' | 'most_played' | 'release_date'
  sortDir: 'asc' | 'desc'
  libraryFilter: string[]
  searchQuery: string
  searchResults: SearchResult | null
  queueVisible: boolean
  collectionPanelVisible: boolean
  collectionPanelSnapshot: boolean | null // saved visibility before entering Now Playing
  queue: QueueState | null
  albumGroupingActive: boolean
  downloadingAlbumIds: Set<string>
  queuedAlbumIds: Set<string>
  // KAMP-436: byte-progress percent (0–100) per downloading album, keyed by
  // sale_item_id. Absent entry → progress unknown → card shows the pulse.
  downloadProgress: Map<string, number>
  // KAMP-562: albums currently in the post-download pipeline (Extracting→Moving),
  // keyed by sale_item_id. Drives the pulsing tag badge until the rescan flips
  // the album to local.
  taggingAlbumIds: Set<string>
  // KAMP-568: full download-queue snapshot (Now Downloading / Queued / Failed) for
  // the Downloads view. Loaded once via GET /api/v1/downloads and kept live by the
  // `download.queue` WS event. Distinct from the per-album KAMP-436 sets above,
  // which decorate the library grid.
  downloadQueue: DownloadItem[]
  // KAMP-639: Unix timestamp the queue is waiting out a Bandcamp rate limit
  // until; 0 when running. A paused queue otherwise looks identical to a hung
  // one -- every row still reads 'queued' while nothing happens.
  downloadPausedUntil: number
  // KAMP-571: batch-anchored aggregate for the global download bar. Tracks the
  // ids seen active in the current download batch, the running total, how many
  // have completed (left the queue, not failed), and `floor` — the monotonic
  // displayed percent (0–99), ratcheted on every snapshot and byte-progress tick.
  // Null when the queue is idle (bar hidden). Maintained in setDownloadQueue (done/
  // total) and setAlbumProgress (live floor); the bar just renders `floor`.
  downloadBatch: { seenIds: string[]; total: number; done: number; floor: number } | null
  // KAMP-650: the current Discovery Crate. Seeded by loadCrate() on every WS
  // (re)connect and kept live by the `discovery.crate` event. Null until the
  // first snapshot arrives, which the view renders as "not dug yet" rather than
  // as an error.
  crate: CrateSnapshot | null
  // Whether a dig THIS window started is still in flight, and so whether the
  // record on the deck should be faded out when it lands (KAMP-693). Not derived
  // from the crate state, which cannot tell a dig this client asked for from one
  // it merely heard about.
  crateStopArmed: boolean
  // KAMP-651: preview transport state. Daemon-owned — it survives a renderer
  // reload, so this is seeded from GET .../preview/state on every WS connect
  // and kept live by the `discovery.preview` event, never invented locally.
  preview: PreviewState | null
  // KAMP-807: the Bandcamp wishlist. Seeded by loadWishlist() on every WS
  // (re)connect and kept live by the `wishlist.items` event. `loaded` tells the
  // view "not fetched yet" from "fetched and empty". `selected` is the open album
  // page, by its (tralbum_id, tralbum_type) pair, or null for the grid.
  wishlist: {
    items: WishlistItem[]
    walkedAt: number | null
    loaded: boolean
    selected: WishlistIdentity | null
    // When the current snapshot arrived (Unix seconds, 0 before any). The stale
    // note measures from at least this, because the view's minute tick can be
    // older than a walk that just landed.
    receivedAt: number
  }
  // KAMP-808: album-page track lists by wishlistKey. `data` is the daemon's
  // answer (which may itself be a refusal, e.g. rate_limited), `failed` a
  // request that didn't get one (network error, or the item left the
  // wishlist), and `receivedAt` when the answer landed, for the retry countdown.
  wishlistTracks: Record<
    string,
    { loading: boolean; data: WishlistTracks | null; failed: boolean; receivedAt: number }
  >
  // KAMP-846: the Needs Review view. `openCount` is the tab badge, always
  // current and independent of the filter; the list and the open item load
  // only while the view is showing, because each list read works out every
  // review's difference and an item read can mark its review stale.
  reviews: {
    filter: ReviewFilter
    groups: ReviewGroup[]
    loaded: boolean
    failed: boolean
    // When the list last arrived (Unix seconds, 0 before any): "last checked".
    receivedAt: number
    openCount: number
    selectedId: number | null
    // Narrow window only: the detail is a drawer over the list.
    drawerOpen: boolean
    entries: Record<number, ReviewEntry>
  }
  flashToast: string | null
  // KAMP-571: tone for the current flashToast; 'error' renders the red variant.
  flashToastTone: 'error' | null
  styleRailVisible: boolean
  selectedTheme: ThemeName

  // Actions
  setAudioLevel: (leftDb: number, rightDb: number, crestDb: number, peakDb: number) => void
  setServerStatus: (status: 'connected' | 'reconnecting' | 'disconnected') => void
  toggleQueuePanel: () => void
  toggleCollectionPanel: () => void
  loadQueue: () => Promise<void>
  setSearchQuery: (q: string) => void
  setSortOrder: (
    sort: 'album_artist' | 'album' | 'date_added' | 'last_played' | 'most_played' | 'release_date'
  ) => Promise<void>
  setSortDir: (dir: 'asc' | 'desc') => Promise<void>
  setLibraryFilter: (filters: string[]) => void
  setActiveView: (view: ActiveView) => Promise<void>
  setModuleOrder: (ids: string[]) => void
  hideModule: (id: string) => void
  showModule: (id: string) => void
  setModuleDisplayStyle: (id: string, style: DisplayStyle) => void
  setLastPlayedCount: (n: number) => void
  setLastPlayedDays: (n: number) => void
  bumpLastPlayedVersion: () => void
  markAlbumDownloading: (saleItemId: string) => void
  clearAlbumDownloading: (saleItemId: string) => void
  markAlbumQueued: (saleItemId: string) => void
  clearAlbumQueued: (saleItemId: string) => void
  setAlbumProgress: (saleItemId: string, progress: number) => void
  clearAlbumProgress: (saleItemId: string) => void
  markAlbumTagging: (saleItemId: string) => void
  clearAlbumTagging: (saleItemId: string) => void
  removeDownload: (saleItemId: string) => Promise<void>
  // KAMP-568: download-queue snapshot (Downloads view)
  loadDownloads: () => Promise<void>
  setDownloadQueue: (items: DownloadItem[], pausedUntil?: number) => void
  // KAMP-570: Downloads-view interactions (optimistic; the download.queue WS
  // snapshot reconciles, or loadDownloads() reverts on API failure).
  reorderDownloadQueue: (orderedQueuedIds: string[]) => Promise<void>
  retryDownload: (providerItemId: string) => Promise<void>
  cancelDownload: (providerItemId: string) => Promise<void>
  // KAMP-650: the Crate
  loadCrate: () => Promise<void>
  setCrate: (snapshot: CrateSnapshot) => void
  newCrate: () => Promise<void>
  copyCrateItemUrl: (item: CrateItem) => Promise<void>
  // KAMP-653: the wishlist write. Ids currently in flight, so the button can be
  // disabled per card rather than per view — focus can move with , and . while a
  // request is out, and a single boolean would disable the wrong card.
  crateWishlistPending: number[]
  // The last failure, as a clerk-voice line, or null. Cleared on the next
  // attempt and when the focused record changes.
  crateWishlistError: string | null
  clearCrateWishlistError: () => void
  // Never optimistic: the daemon writes to Bandcamp first and records the event
  // only on a confirmed success, so the heart arrives on the crate snapshot that
  // follows rather than from here.
  toggleCrateWishlist: (item: CrateItem) => Promise<void>
  // KAMP-654: a sync found crate picks the user has bought. Batched, because
  // attribution runs once per sync and can turn up several at once.
  celebrateCratePurchases: (items: PurchasedPick[]) => void
  // KAMP-846: Needs Review. refreshReviews is the one to call when anything may
  // have changed: it always updates the badge, and the list and the open item
  // when the view is showing.
  refreshReviews: () => Promise<void>
  loadReviews: () => Promise<void>
  setReviewFilter: (filter: ReviewFilter) => void
  selectReview: (id: number, openDrawer: boolean) => void
  closeReviewDrawer: () => void
  // Read the item again, keeping a picked release. Never asks MusicBrainz.
  refreshReview: (id: number) => Promise<void>
  // From a click only: a release Kamp doesn't hold costs one MusicBrainz request.
  pickReview: (id: number, mbid: string) => Promise<void>
  retryReview: (id: number) => Promise<void>
  // KAMP-807: the Wishlist view.
  loadWishlist: () => Promise<void>
  setWishlist: (snapshot: WishlistSnapshot) => void
  // Forget every row. For an account change: the daemon drops the old account's
  // rows without publishing, so the view must not keep showing them.
  resetWishlist: () => void
  openWishlistItem: (item: WishlistIdentity) => void
  closeWishlistItem: () => void
  // Fetch an album page's track list. Reuses an answer already held unless
  // `retry` asks again; a request already out is shared, never duplicated.
  loadWishlistTracks: (item: WishlistIdentity, retry?: boolean) => Promise<void>
  // KAMP-809: Go to Album for a wishlist track. Clears search and switches to
  // the Wishlist view with the release open; a toast if it has left the wishlist.
  openWishlistRelease: (item: WishlistIdentity) => void
  // Go to Album from any track menu: its library album, or for a wishlist
  // track its wishlist page. One action, so the track and queue menus agree.
  goToTrackAlbum: (track: Track) => void
  // KAMP-809: the streamable tracks of a wishlist release, given rows first,
  // in page order; only the one at `position` when given. Empty after a
  // refusal or with nothing streamable, with a toast saying which.
  wishlistPlayable: (
    item: WishlistIdentity,
    position?: number
  ) => Promise<{ id: number; position: number }[]>
  // KAMP-809: put a wishlist release (or, with `position`, one of its tracks)
  // on the main queue. 'play' replaces the queue, starting at `fromPosition`;
  // 'insert' places it at queue index `index`, as a drop does.
  queueWishlist: (
    item: WishlistIdentity,
    mode: 'play' | 'next' | 'queue' | 'insert',
    opts?: { fromPosition?: number; position?: number; index?: number }
  ) => Promise<void>
  // KAMP-811: remove a release from the Bandcamp wishlist and Kamp. Resolves
  // true on success; a refusal shows a toast and resolves false. The prompt
  // about playlist entries is the caller's (useWishlistRemove).
  removeWishlistItem: (item: WishlistIdentity) => Promise<boolean>
  // KAMP-809: one wishlist track as a full Track, for the track context menu.
  wishlistTrack: (item: WishlistIdentity, position: number) => Promise<Track | null>
  // KAMP-651: preview transport. Every action returns the authoritative state,
  // so none of these guess locally.
  loadPreview: () => Promise<void>
  setPreview: (state: PreviewState) => void
  previewPlay: (itemId: number, trackNum?: number) => Promise<void>
  previewAction: (
    action: 'pause' | 'resume' | 'toggle' | 'stop' | 'next' | 'prev',
    opts?: { fade?: boolean }
  ) => Promise<void>
  previewSeek: (position: number) => Promise<void>
  showFlashToast: (msg: string, tone?: 'error') => void
  setRecentlyAddedCount: (n: number) => void
  setRecentlyAddedDays: (n: number) => void
  setNewArrivalHighlight: (choice: HighlightChoice) => void
  setNowPlayingAnimation: (id: NowPlayingAnimationId) => void
  setNowPlayingOverride: (id: NowPlayingOverrideId | null) => void
  setNowPlayingArtVisible: (visible: boolean) => void
  markHighlightPlayed: (album: Album) => void
  setTopAlbumsCount: (n: number) => void
  setTopTracksCount: (n: number) => void
  setTopArtistsCount: (n: number) => void
  setStatsTopTracksCount: (n: number) => void
  setFavoritePlaylistsCount: (n: number) => void
  setFavoritePlaylistsSortOrder: (order: 'last_played_at' | 'title') => void
  setMagicPlaylistConfig: (moduleId: string, config: MagicPlaylistModuleConfig) => void
  bumpMagicPlaylistVersion: () => void
  setFlashTrackId: (id: number) => void
  insertArtistAt: (artistName: string, idx: number) => Promise<void>
  toggleBaseKampEditMode: () => void
  toggleStyleRail: () => void
  setTheme: (name: ThemeName) => void
  setStereoRackTrackSize: (v: TrackDisplaySize) => void
  setStereoRackPlasmaMode: (v: PlasmaMode) => void
  setStereoRackTraceStyle: (v: TraceStyle) => void
  setAlbumEditMode: (mode: boolean) => void
  setAlbumMetaExpanded: (expanded: boolean) => void
  patchAlbumMeta: (
    albumArtist: string,
    album: string,
    opts: {
      genre?: string
      genres?: string[]
      label?: string
      release_date?: string
      mb_release_id?: string
    }
  ) => Promise<void>
  loadLibrary: () => Promise<void>
  loadUiState: () => Promise<void>
  selectArtist: (artist: string | null) => void
  selectGenre: (genre: string | null) => void
  openGenreFilter: (genre: string) => void
  removeGenre: (name: string) => Promise<void>
  mergeGenre: (source: string, target: string) => Promise<void>
  renameGenre: (oldName: string, newName: string) => Promise<void>
  selectAlbum: (album: Album | null) => Promise<void>
  loadTracks: (albumArtist: string, album: string, trackId?: number | null) => Promise<void>
  playPlaylist: (playlistId: number, startIndex?: number) => Promise<void>
  playFiles: (trackIds: number[], startIndex?: number) => Promise<void>
  recordPlaylistPlayed: (playlistId: number) => Promise<void>
  loadPlaylists: () => Promise<void>
  createPlaylist: (title: string) => Promise<Playlist>
  createMagicPlaylist: (title: string, criteria: CriteriaDoc) => Promise<Playlist>
  updateMagicPlaylistCriteria: (id: number, criteria: CriteriaDoc) => Promise<Playlist>
  selectPlaylist: (playlist: Playlist | null) => Promise<void>
  // Navigate to a playlist from anywhere: clears search, switches to the
  // Playlists view and opens it (KAMP-795).
  openPlaylist: (playlist: Playlist) => Promise<void>
  loadPlaylistTracks: (playlistId: number) => Promise<void>
  addTrackToPlaylist: (playlistId: number, trackId: number) => Promise<void>
  addAlbumToPlaylist: (playlistId: number, albumArtist: string, album: string) => Promise<void>
  removeTrackFromPlaylist: (playlistId: number, playlistTrackId: number) => Promise<void>
  reorderPlaylistTracks: (playlistId: number, trackIds: number[]) => Promise<void>
  setPlaylistFavorite: (playlistId: number, favorite: boolean) => Promise<void>
  renamePlaylist: (playlistId: number, title: string) => Promise<void>
  deletePlaylist: (playlistId: number) => Promise<void>
  patchOpenPlaylist: (playlist: Playlist) => void
  playAlbum: (
    albumArtist: string,
    album: string,
    trackIndex?: number,
    trackId?: number | null
  ) => Promise<void>
  playTrack: (
    albumArtist: string,
    album: string,
    trackIndex: number,
    trackId?: number | null
  ) => Promise<void>
  togglePlayPause: () => Promise<void>
  // An ambiguous transport press — the spacebar or an arrow key (KAMP-736).
  // Unlike the four above, this does not assume the main player is the subject:
  // the daemon decides which of the two engines the user meant.
  pressTransport: (action: 'play' | 'pause' | 'toggle' | 'next' | 'prev') => Promise<void>
  stop: () => Promise<void>
  next: () => Promise<void>
  prev: () => Promise<void>
  seek: (position: number) => Promise<void>
  setVolume: (volume: number) => Promise<void>
  setMuted: (muted: boolean) => Promise<void>
  setAlbumGroupingActive: (active: boolean) => void
  setShuffle: (shuffle: boolean) => Promise<void>
  setRepeat: () => Promise<void>
  addAlbumToQueue: (albumArtist: string, album: string, trackId?: number | null) => Promise<void>
  playAlbumNext: (albumArtist: string, album: string, trackId?: number | null) => Promise<void>
  insertAlbumAt: (
    albumArtist: string,
    album: string,
    index: number,
    trackId?: number | null
  ) => Promise<void>
  addToQueue: (ref: api.TrackRef) => Promise<void>
  insertIntoQueue: (ref: api.TrackRef, index: number) => Promise<void>
  playNext: (ref: api.TrackRef) => Promise<void>
  moveQueueTrack: (fromIndex: number, toIndex: number) => Promise<void>
  reorderQueue: (order: number[]) => Promise<void>
  skipToQueueTrack: (position: number) => Promise<void>
  clearQueue: () => Promise<void>
  clearRemainingQueue: (position: number) => Promise<void>
  removeFromQueue: (indices: number[]) => Promise<void>
  setFavorite: (track: Track, favorite: boolean) => Promise<void>
  setFavorites: (tracks: Track[], favorite: boolean) => Promise<void>
  setAlbumFavorite: (albumArtist: string, album: string, favorite: boolean) => Promise<void>
  patchTrackTitle: (
    trackId: number,
    title: string,
    overwrite?: boolean
  ) => Promise<api.TrackTagsCollision | null>
  patchTrackDisplay: (trackId: number, fields: api.TrackDisplayFields) => Promise<void>
  patchTrackArtist: (trackId: number, artist: string) => Promise<void>
  patchAlbumTags: (
    albumArtist: string,
    album: string,
    opts: { album?: string; album_artist?: string; overwrite?: boolean; skip_conflicts?: boolean }
  ) => Promise<AlbumTagsCollision | null>
  patchAlbumDisplay: (
    albumArtist: string,
    album: string,
    displayAlbum: string | null,
    displayAlbumArtist: string | null
  ) => Promise<void>
  deferredOps: Record<number, number> // track_id → op_id
  clearDeferredOp: (trackId: number) => void
  setAlbumRenameProgress: (progress: { done: number; total: number } | null) => void
  refreshOpenAlbum: () => Promise<void>
  patchOpenAlbum: (album: Album) => void
  scanLibrary: () => Promise<void>
  startGenreBackfill: () => Promise<void>
  cancelGenreBackfill: () => Promise<void>
  refreshGenreBackfill: () => Promise<void>
  setLibraryPath: (path: string) => Promise<void>
  setWatchFolderPath: (path: string) => Promise<void>
  applyServerState: (state: PlayerState) => void

  // Preferences
  configValues: ConfigValues | null
  prefsOpen: boolean
  prefsInitialTab: PrefsTab
  loadConfig: () => Promise<void>
  setConfigValue: (key: string, value: string) => Promise<void>
  openPrefs: (tab?: PrefsTab) => void
  closePrefs: () => void

  // Update notification
  updateAvailable: { version: string; notes: string } | null
  setUpdateAvailable: (data: { version: string; notes: string } | null) => void
}

const initialPlayer: PlayerState = {
  playing: false,
  position: 0,
  duration: 0,
  volume: 100,
  muted: false,
  current_track: null,
  next_track: null,
  buffering: false
}

// Cache key for an album's track list. A missing-album card (track_id set) keys
// on its unique track id so two no-album tracks with the same title don't collide;
// a real album keys on (album_artist, album). (KAMP-554)
const _albumTracksKey = (albumArtist: string, album: string, trackId: number | null): string =>
  trackId != null ? `id:${trackId}` : `${albumArtist}\0${album}`

// KAMP-614: debounce the search request so a burst of keystrokes fires ONE
// backend call after the user pauses, not one per letter. Each /api/v1/search
// runs a whole-library album aggregate that collapses under concurrency (8
// concurrent calls measured at ~21s), so the fan-out — not any single call —
// was the ~12s bug. The input text still updates synchronously; only the
// network call is deferred. _searchAbort cancels a superseded in-flight request.
// States a dig can end in — the client half of the daemon's _TERMINAL_STATES
// (KAMP-693). Every one of them has to disarm the pending fade-and-stop, not
// just `ready`: a flag left armed after a failed dig would fire on some
// unrelated crate arriving later.
const CRATE_TERMINAL_STATES = new Set<CrateState>(['ready', 'empty', 'error', 'paused', 'idle'])

const SEARCH_DEBOUNCE_MS = 250
let _searchTimer: ReturnType<typeof setTimeout> | null = null
let _searchAbort: AbortController | null = null

// KAMP-811: the words for a refused removal. The daemon sends the reason.
const wishlistRemoveError = (reason: string): string => {
  switch (reason) {
    case 'rate_limited':
      return 'Bandcamp asked Kamp to slow down — try again in a moment'
    case 'needs_login':
      return 'Sign in to Bandcamp again to change your wishlist'
    case 'not_connected':
      return 'Sign in to Bandcamp to change your wishlist'
    default:
      return 'Bandcamp didn’t take that change — try again'
  }
}

// KAMP-653: the daemon answers a failed wishlist write with a machine reason and
// no prose — it does not write brand voice. This is where the reason becomes the
// clerk's line. Every one of them ends somewhere the user can still act, because
// Copy link is always available beside the button.
const wishlistErrorLine = (err: unknown, adding: boolean): string => {
  const reason = err instanceof Error ? err.message : ''
  switch (reason) {
    case 'rate_limited':
      return 'Bandcamp asked us to slow down — try that again shortly.'
    case 'needs_login':
      return 'Bandcamp signed us out. Reconnect in Settings and try again.'
    case 'not_connected':
      return "We're not connected to Bandcamp right now."
    case 'unsupported':
      return "This one can't be wishlisted from here — the link still works."
    default:
      // Includes 'rejected' and anything a future provider invents. Deliberately
      // does not claim to know why: the honest version of "Bandcamp said no".
      return adding
        ? "Couldn't reach Bandcamp — here's the link instead."
        : "Couldn't reach Bandcamp to take that back off."
  }
}

// KAMP-571: raw aggregate percent for the global download bar — completed items
// plus the currently-downloading item's byte-fraction, over the batch total.
// downloadProgress is keyed by sale_item_id (== provider_item_id for bandcamp);
// `?? 0` guards a downloading item with no progress entry yet (avoids NaN).
const _downloadBarRaw = (
  items: DownloadItem[],
  done: number,
  total: number,
  progress: Map<string, number>
): number => {
  if (total <= 0) return 0
  let inFlight = 0
  for (const i of items) {
    if (i.status === 'downloading') inFlight += (progress.get(i.provider_item_id) ?? 0) / 100
  }
  return ((done + inFlight) / total) * 100
}

// Ratchet the displayed floor up toward `raw`, capped at 99 so the bar never sits
// at a full-width "stall" during the last item's post-download tag/rescan tail (it
// hides when the batch drains instead). The floor keeps the fill monotonic — a
// mid-batch append grows `total` and would otherwise rewind it.
const _ratchetFloor = (prevFloor: number, raw: number): number =>
  Math.min(99, Math.max(prevFloor, raw))

// KAMP-821: the daemon refuses to start a track that can't play now (a capped
// wishlist track, a pre-order) and changes nothing. That's an answer, not a
// failure: say so, and return true. Any other error still throws.
async function refusedIfUnavailable(
  get: () => PlayerStore,
  start: () => Promise<unknown>
): Promise<boolean> {
  try {
    await start()
    return false
  } catch (err) {
    if (!api.isUnavailable(err)) throw err
    get().showFlashToast('That track can’t be played right now')
    return true
  }
}

// KAMP-846: request numbers, so an overtaken reply is recognised. Not state:
// nothing renders from them.
const reviewSeq = { count: 0, list: 0, item: 0 }

// Send one review item request and land its reply. What each reply may change
// is decided in shared/reviewEntry.ts. *fromClick* marks a pick the user is
// waiting for; a refresh that re-applies a pick is silent.
async function sendReview(id: number, plan: RequestPlan, fromClick: boolean): Promise<void> {
  const patch = (change: (e: ReviewEntry) => ReviewEntry): void =>
    useStore.setState((s) => ({
      reviews: {
        ...s.reviews,
        entries: {
          ...s.reviews.entries,
          [id]: change(s.reviews.entries[id] ?? EMPTY_ENTRY)
        }
      }
    }))
  if (plan.kind === 'wait') {
    patch((e) => ({ ...e, queued: true }))
    return
  }
  const seq = ++reviewSeq.item
  const landed = (change: (e: ReviewEntry) => ReviewEntry): void => {
    // Gone from the list meanwhile: there is nothing to show the reply in.
    const held = useStore.getState().reviews.entries[id]
    if (held === undefined || held.seq !== seq) return
    patch(change)
    // The library changed while the pick was out, so its answer may be old.
    if (held.queued) void useStore.getState().refreshReview(id)
  }
  const now = (): number => Date.now() / 1000
  if (plan.kind === 'get') {
    patch((e) => startGet(e, seq))
    try {
      const item = await api.getReview(id)
      landed((e) => landItem(e, seq, item, now()))
    } catch {
      landed((e) => landFailure(e, seq))
    }
    return
  }
  const { mbid } = plan
  patch((e) => (fromClick ? startPick(e, seq, mbid) : startGet(e, seq)))
  try {
    const reply = await api.pickReviewRelease(id, mbid)
    landed((e) =>
      reply.kind === 'item'
        ? landPick(e, seq, reply.item, now())
        : landRefusal(e, seq, mbid, reply, now())
    )
  } catch {
    landed((e) => landFailure(e, seq))
  }
}

export const useStore = create<PlayerStore>((set, get) => ({
  player: initialPlayer,
  preMuteVolume: 100,
  library: {
    loaded: false,
    albums: [],
    artists: [],
    genres: [],
    selectedArtist: null,
    selectedGenre: null,
    selectedAlbum: null,
    tracks: [],
    tracksAlbumKey: null,
    playlists: [],
    selectedPlaylist: null,
    playlistTracks: [],
    playlistTracksLoading: false
  },
  serverStatus: 'reconnecting',
  scanStatus: 'idle',
  lastScanResult: null,
  scanError: null,
  scanProgress: null,
  genreBackfill: null,
  leftDb: null,
  rightDb: null,
  crestDb: null,
  peakDb: null,
  configuredLibraryPath: null,
  activeView: 'library',
  previousView: null,
  moduleOrder: (() => {
    const saved = localStorage.getItem('kamp:module-order')
    return saved
      ? (JSON.parse(saved) as string[])
      : ['kamp.stereo-rack', 'kamp.new-arrivals', 'kamp.last-played']
  })(),
  hiddenModules: (() => {
    const saved = localStorage.getItem('kamp:hidden-modules')
    return saved ? (JSON.parse(saved) as string[]) : []
  })(),
  moduleDisplayStyles: (() => {
    const saved = localStorage.getItem('kamp:module-display-styles')
    return saved ? (JSON.parse(saved) as Record<string, DisplayStyle>) : {}
  })(),
  lastPlayedCount: (() => {
    const saved = localStorage.getItem('kamp:last-played-count')
    return saved ? parseInt(saved) : 10
  })(),
  lastPlayedDays: (() => {
    const saved = localStorage.getItem('kamp:last-played-days')
    return saved ? parseInt(saved) : 30
  })(),
  lastPlayedVersion: 0,
  recentlyAddedCount: (() => {
    const saved = localStorage.getItem('kamp:recently-added-count')
    return saved ? parseInt(saved) : 10
  })(),
  recentlyAddedDays: (() => {
    const saved = localStorage.getItem('kamp:recently-added-days')
    return saved ? parseInt(saved) : 30
  })(),
  highlightEnabled: localStorage.getItem(HIGHLIGHT_ENABLED_KEY) !== 'false',
  nowPlayingAnimation: resolveNowPlayingAnimation(
    localStorage.getItem(NOW_PLAYING_ANIMATION_KEY),
    localStorage.getItem(LEGACY_GLOW_KEY)
  ),
  nowPlayingOverride: null,
  // Only an explicit 'false' hides the art, so an unset key keeps the default.
  nowPlayingArtVisible: localStorage.getItem('kamp:nowplaying-art-visible') !== 'false',
  highlightCutoffSecs: Date.now() / 1000 - 5 * 86400,
  highlightStyle: resolveHighlightStyle(localStorage.getItem(HIGHLIGHT_STYLE_KEY)),
  playedHighlights: new Map<string, number>(),
  topAlbumsCount: (() => {
    const saved = localStorage.getItem('kamp:top-albums-count')
    return saved ? parseInt(saved) : 10
  })(),
  topTracksCount: (() => {
    const saved = localStorage.getItem('kamp:top-tracks-count')
    return saved ? parseInt(saved) : 10
  })(),
  topArtistsCount: (() => {
    const saved = localStorage.getItem('kamp:top-artists-count')
    return saved ? parseInt(saved) : 10
  })(),
  statsTopTracksCount: (() => {
    const saved = localStorage.getItem('kamp:stats-top-tracks-count')
    return saved ? parseInt(saved) : 3
  })(),
  favoritePlaylistsCount: (() => {
    const saved = localStorage.getItem('kamp:fav-playlists-count')
    return saved ? parseInt(saved) : 10
  })(),
  favoritePlaylistsSortOrder:
    (localStorage.getItem('kamp:fav-playlists-sort') as 'last_played_at' | 'title' | null) ??
    'last_played_at',
  magicPlaylistConfigs: (() => {
    try {
      const saved = localStorage.getItem('kamp:magic-playlist-configs')
      return saved ? (JSON.parse(saved) as Record<string, MagicPlaylistModuleConfig>) : {}
    } catch {
      return {}
    }
  })(),
  magicPlaylistVersion: 0,
  flashTrackId: null,
  baseKampEditMode: false,
  stereoRackTrackSize:
    (localStorage.getItem('stereo-rack:track-size') as TrackDisplaySize) ?? 'teeny',
  stereoRackPlasmaMode:
    (localStorage.getItem('stereo-rack:plasma-mode') as PlasmaMode) ?? 'sometimes',
  stereoRackTraceStyle: (localStorage.getItem('stereo-rack:trace-style') as TraceStyle) ?? 'glowy',
  albumEditMode: false,
  albumMetaExpanded: localStorage.getItem('kamp:meta-expanded') === 'true',
  albumRenameProgress: null,
  sortOrder: 'album_artist',
  sortDir: 'asc',
  libraryFilter: [],
  searchQuery: '',
  searchResults: null,
  queueVisible: false,
  // Client-only persistence — no backend endpoint needed for this toggle.
  collectionPanelVisible: localStorage.getItem('kamp:collection-panel-visible') !== 'false',
  collectionPanelSnapshot: null,
  queue: null,
  albumGroupingActive: localStorage.getItem('kamp:album-view') === 'true',
  downloadingAlbumIds: new Set<string>(),
  queuedAlbumIds: new Set<string>(),
  downloadProgress: new Map<string, number>(),
  taggingAlbumIds: new Set<string>(),
  downloadQueue: [],
  downloadPausedUntil: 0,
  downloadBatch: null,
  crate: null,
  crateStopArmed: false,
  crateWishlistPending: [],
  crateWishlistError: null,
  preview: null,
  wishlist: { items: [], walkedAt: null, loaded: false, selected: null, receivedAt: 0 },
  wishlistTracks: {},
  reviews: {
    filter: 'open',
    groups: [],
    loaded: false,
    failed: false,
    receivedAt: 0,
    openCount: 0,
    selectedId: null,
    drawerOpen: false,
    entries: {}
  },
  flashToast: null,
  flashToastTone: null,
  styleRailVisible: false,
  selectedTheme: (localStorage.getItem('kamp:selected-theme') as ThemeName | null) ?? 'kamp',
  configValues: null,
  prefsOpen: false,
  prefsInitialTab: 'about',
  updateAvailable: null,
  deferredOps: {},

  setAudioLevel: (leftDb, rightDb, crestDb, peakDb) => set({ leftDb, rightDb, crestDb, peakDb }),

  setServerStatus: (status) => set({ serverStatus: status }),

  toggleQueuePanel: () => {
    const next = !get().queueVisible
    set({ queueVisible: next })
    void api.setQueuePanelApi(next)
  },

  toggleCollectionPanel: () => {
    const next = !get().collectionPanelVisible
    set({ collectionPanelVisible: next })
    localStorage.setItem('kamp:collection-panel-visible', String(next))
  },

  loadQueue: async () => {
    try {
      const queue = await api.getQueue()
      set({ queue })
    } catch {
      // Best-effort — stale or empty queue is fine.
    }
  },

  setSortOrder: async (sort) => {
    // Reset direction to the natural default for the new sort key so the
    // results make intuitive sense (e.g. "Date Added" → newest first).
    const naturalDir: 'asc' | 'desc' = [
      'date_added',
      'last_played',
      'most_played',
      'release_date'
    ].includes(sort)
      ? 'desc'
      : 'asc'
    set({ sortOrder: sort, sortDir: naturalDir })
    // Re-run the active search under the new sort (debounced, fire-and-forget)
    // before the library reload, so the visible results don't wait on it.
    const q = get().searchQuery
    if (q.trim()) get().setSearchQuery(q)
    await get().loadLibrary()
    try {
      await api.setSortOrderApi(sort, naturalDir)
    } catch {
      // Best-effort — preference is already applied locally.
    }
  },

  setSortDir: async (dir) => {
    set({ sortDir: dir })
    // KAMP-518: the search results follow the direction too, not just the grid.
    const q = get().searchQuery
    if (q.trim()) get().setSearchQuery(q)
    await get().loadLibrary()
    try {
      await api.setSortOrderApi(get().sortOrder, dir)
    } catch {
      // Best-effort.
    }
  },

  setLibraryFilter: (filters) => {
    set({ libraryFilter: filters })
  },

  setSearchQuery: (q) => {
    // Update the text synchronously so the controlled input stays responsive;
    // the network call is debounced separately (KAMP-614).
    set({ searchQuery: q })
    // Any pending call is now stale — cancel the timer and abort the in-flight
    // request regardless of whether the new query is empty or not.
    if (_searchTimer !== null) {
      clearTimeout(_searchTimer)
      _searchTimer = null
    }
    _searchAbort?.abort()
    _searchAbort = null
    if (!q.trim()) {
      // Empty query clears immediately — no delayed empty search.
      set({ searchResults: null })
      return
    }
    _searchTimer = setTimeout(() => {
      _searchTimer = null
      const controller = new AbortController()
      _searchAbort = controller
      // Read the sort at fire time so a toggle during the debounce still lands.
      const { sortOrder, sortDir } = get()
      api
        .search(q, sortOrder, sortDir, controller.signal)
        .then((results) => {
          // Latest-wins: apply only if neither the query nor the sort changed
          // since we fired — an abort can land after the response has settled.
          const s = get()
          if (s.searchQuery === q && s.sortOrder === sortOrder && s.sortDir === sortDir)
            set({ searchResults: results })
        })
        .catch(() => {
          // Ignore AbortError (superseded request) and transient errors —
          // stale results are better than a broken UI.
        })
    }, SEARCH_DEBOUNCE_MS)
  },

  setActiveView: async (view) => {
    const { collectionPanelVisible, collectionPanelSnapshot, activeView } = get()
    // Remember where we came from so Esc in Downloads can return there.
    // Only advance on an actual change, so a no-op re-selection doesn't lose it.
    if (view !== activeView) set({ previousView: activeView })
    if (view === 'library') {
      // Restore the collection panel to its pre-non-library state.
      const restored = collectionPanelSnapshot ?? collectionPanelVisible
      set({ activeView: view, collectionPanelSnapshot: null, collectionPanelVisible: restored })
      localStorage.setItem('kamp:collection-panel-visible', String(restored))
    } else {
      // Hide the collection panel (only relevant in Library) on any non-library view.
      // Preserve any existing snapshot so round-trips through multiple non-library views
      // (e.g. now-playing → home → library) still restore the original user preference.
      // Persist false so a restart outside the library doesn't reopen the panel.
      const snapshot = collectionPanelSnapshot ?? collectionPanelVisible
      set({ activeView: view, collectionPanelSnapshot: snapshot, collectionPanelVisible: false })
      localStorage.setItem('kamp:collection-panel-visible', 'false')
    }
    try {
      await api.setActiveViewApi(view)
    } catch {
      // Best-effort — view is already updated locally; daemon will sync on next connect.
    }
  },

  setModuleOrder: (ids) => {
    localStorage.setItem('kamp:module-order', JSON.stringify(ids))
    set({ moduleOrder: ids })
  },

  hideModule: (id) => {
    const next = [...get().hiddenModules, id]
    localStorage.setItem('kamp:hidden-modules', JSON.stringify(next))
    set({ hiddenModules: next })
  },

  showModule: (id) => {
    const { hiddenModules, moduleOrder } = get()
    const nextHidden = hiddenModules.filter((h) => h !== id)
    // Always place the re-added module at the bottom
    const nextOrder = [...moduleOrder.filter((oid) => oid !== id), id]
    localStorage.setItem('kamp:hidden-modules', JSON.stringify(nextHidden))
    localStorage.setItem('kamp:module-order', JSON.stringify(nextOrder))
    set({ hiddenModules: nextHidden, moduleOrder: nextOrder })
  },

  setModuleDisplayStyle: (id, style) => {
    const next = { ...get().moduleDisplayStyles, [id]: style }
    localStorage.setItem('kamp:module-display-styles', JSON.stringify(next))
    set({ moduleDisplayStyles: next })
  },

  setLastPlayedCount: (n) => {
    localStorage.setItem('kamp:last-played-count', String(n))
    set({ lastPlayedCount: n })
  },

  setLastPlayedDays: (n) => {
    localStorage.setItem('kamp:last-played-days', String(n))
    set({ lastPlayedDays: n })
  },

  bumpLastPlayedVersion: () => set((s) => ({ lastPlayedVersion: s.lastPlayedVersion + 1 })),
  markAlbumDownloading: (saleItemId) =>
    set((s) => ({ downloadingAlbumIds: new Set([...s.downloadingAlbumIds, saleItemId]) })),
  clearAlbumDownloading: (saleItemId) =>
    set((s) => {
      const next = new Set(s.downloadingAlbumIds)
      next.delete(saleItemId)
      // KAMP-436: intentionally do NOT drop downloadProgress here. The reveal
      // must stay at 100% through the post-download tag/rescan window (while the
      // card is still blurred) so it doesn't flash back to full blur. The card
      // clears the entry itself via clearAlbumProgress once its blur resolves.
      return { downloadingAlbumIds: next }
    }),
  setAlbumProgress: (saleItemId, progress) =>
    set((s) => {
      const next = new Map(s.downloadProgress)
      next.set(saleItemId, progress)
      // KAMP-571: ratchet the global download bar's floor with the new byte tick.
      const b = s.downloadBatch
      if (b == null) return { downloadProgress: next }
      const floor = _ratchetFloor(b.floor, _downloadBarRaw(s.downloadQueue, b.done, b.total, next))
      return {
        downloadProgress: next,
        downloadBatch: floor === b.floor ? b : { ...b, floor }
      }
    }),
  clearAlbumProgress: (saleItemId) =>
    set((s) => {
      // No-op (return the same state ref) when absent, so repeated calls from a
      // card effect don't churn a new Map / re-render.
      if (!s.downloadProgress.has(saleItemId)) return s
      const next = new Map(s.downloadProgress)
      next.delete(saleItemId)
      return { downloadProgress: next }
    }),
  markAlbumQueued: (saleItemId) =>
    set((s) => ({ queuedAlbumIds: new Set([...s.queuedAlbumIds, saleItemId]) })),
  clearAlbumQueued: (saleItemId) =>
    set((s) => {
      const next = new Set(s.queuedAlbumIds)
      next.delete(saleItemId)
      return { queuedAlbumIds: next }
    }),
  markAlbumTagging: (saleItemId) =>
    set((s) => ({ taggingAlbumIds: new Set([...s.taggingAlbumIds, saleItemId]) })),
  clearAlbumTagging: (saleItemId) =>
    set((s) => {
      // No-op (same state ref) when absent so the card's !isRemote cleanup effect
      // doesn't churn a new Set / re-render (KAMP-562).
      if (!s.taggingAlbumIds.has(saleItemId)) return s
      const next = new Set(s.taggingAlbumIds)
      next.delete(saleItemId)
      return { taggingAlbumIds: next }
    }),
  removeDownload: async (saleItemId) => {
    try {
      await api.removeDownload(saleItemId)
    } catch (err) {
      const msg = err instanceof Error ? err.message : 'Could not remove download'
      get().showFlashToast(msg)
    }
  },
  // KAMP-568: seed the Downloads view from the REST snapshot; live updates then
  // arrive via the `download.queue` WS event (setDownloadQueue).
  loadDownloads: async () => {
    try {
      const { items, paused_until } = await api.getDownloads()
      // route through the batch-tracking setter
      get().setDownloadQueue(items, paused_until ?? 0)
    } catch {
      // best-effort; the WS snapshot will populate on the next transition
    }
  },
  setDownloadQueue: (items, pausedUntil = 0) =>
    set((s) => {
      // KAMP-571: fold the snapshot into the batch-anchored aggregate. A batch is
      // "everything in flight until the queue drains". When nothing is active the
      // batch resets (bar hides). Otherwise every newly-seen active id extends the
      // total; `done` = seen ids that have left the queue without failing.
      const active = items.filter((i) => i.status === 'downloading' || i.status === 'queued')
      if (active.length === 0)
        return { downloadQueue: items, downloadBatch: null, downloadPausedUntil: pausedUntil }

      const prev = s.downloadBatch
      const seenIds = prev ? prev.seenIds.slice() : []
      const seen = new Set(seenIds)
      for (const i of active) {
        if (!seen.has(i.provider_item_id)) {
          seen.add(i.provider_item_id)
          seenIds.push(i.provider_item_id)
        }
      }
      const activeSet = new Set(active.map((i) => i.provider_item_id))
      const failedSet = new Set(
        items.filter((i) => i.status === 'failed').map((i) => i.provider_item_id)
      )
      // A completed item has left the queue: seen, but no longer active and not
      // failed. (Snapshot-only counting can't tell a user-cancelled item from a
      // completed one, so a mid-batch cancel nudges `done` forward by one — never
      // backward, and cancelling the last active item empties the batch entirely.)
      let done = 0
      for (const id of seenIds) if (!activeSet.has(id) && !failedSet.has(id)) done++
      const total = seenIds.length

      const raw = _downloadBarRaw(items, done, total, s.downloadProgress)
      const floor = _ratchetFloor(prev?.floor ?? 0, raw)

      // Reuse the prior object when nothing changed to avoid a re-render per
      // snapshot (seenIds only grows, so a length match means an id match).
      const batch =
        prev &&
        prev.total === total &&
        prev.done === done &&
        prev.floor === floor &&
        prev.seenIds.length === seenIds.length
          ? prev
          : { seenIds, total, done, floor }
      return { downloadQueue: items, downloadBatch: batch, downloadPausedUntil: pausedUntil }
    }),
  // KAMP-570: reorder the queued items. Optimistically rebuild the queue as
  // [downloading, ...reordered queued, failed] (the snapshot's section order),
  // then persist. The download.queue WS snapshot reconciles on success; a failed
  // call reverts via loadDownloads(). Only 'queued' items are reorderable.
  reorderDownloadQueue: async (orderedQueuedIds) => {
    set((s) => {
      const byId = new Map(s.downloadQueue.map((i) => [i.provider_item_id, i]))
      const downloading = s.downloadQueue.filter((i) => i.status === 'downloading')
      const failed = s.downloadQueue.filter((i) => i.status === 'failed')
      const queued = orderedQueuedIds
        .map((id) => byId.get(id))
        .filter((i): i is DownloadItem => i != null)
      return { downloadQueue: [...downloading, ...queued, ...failed] }
    })
    try {
      await api.reorderDownloads(orderedQueuedIds)
    } catch (err) {
      const msg = err instanceof Error ? err.message : 'Could not reorder downloads'
      get().showFlashToast(msg)
      void get().loadDownloads() // revert to authoritative state
    }
  },
  // KAMP-570: retry a failed download — re-queue at the end. Optimistically flip
  // the item to 'queued' in place (it sits after the other queued items in the
  // array, so it renders at the end of the Queued section).
  retryDownload: async (providerItemId) => {
    set((s) => ({
      downloadQueue: s.downloadQueue.map((i) =>
        i.provider_item_id === providerItemId
          ? { ...i, status: 'queued' as const, error_text: null }
          : i
      )
    }))
    try {
      await api.retryDownload(providerItemId)
    } catch (err) {
      const msg = err instanceof Error ? err.message : 'Could not retry download'
      get().showFlashToast(msg)
      void get().loadDownloads()
    }
  },
  // KAMP-570: cancel a queued/failed item — remove it from the queue. Distinct
  // from removeDownload (which reverts a completed download to streaming).
  cancelDownload: async (providerItemId) => {
    set((s) => ({
      downloadQueue: s.downloadQueue.filter((i) => i.provider_item_id !== providerItemId)
    }))
    try {
      await api.cancelDownload(providerItemId)
    } catch (err) {
      const msg = err instanceof Error ? err.message : 'Could not cancel download'
      get().showFlashToast(msg)
      void get().loadDownloads()
    }
  },
  // ---------------------------------------------------------------------------
  // Needs Review (KAMP-846)
  // ---------------------------------------------------------------------------
  refreshReviews: async () => {
    const seq = ++reviewSeq.count
    void api
      .getReviewCount()
      .then(({ open }) => {
        if (seq === reviewSeq.count) set((s) => ({ reviews: { ...s.reviews, openCount: open } }))
      })
      .catch(() => undefined) // Best-effort: the next change asks again.
    if (get().activeView !== 'review') return
    const before = get().reviews.selectedId
    await get().loadReviews()
    // A selection the new list moved is loaded by the view, like any other.
    const { selectedId } = get().reviews
    if (selectedId !== null && selectedId === before) void get().refreshReview(selectedId)
  },
  loadReviews: async () => {
    const { filter } = get().reviews
    const seq = ++reviewSeq.list
    try {
      const { groups } = await api.getReviews(filter)
      if (seq !== reviewSeq.list) return
      set((s) => {
        const ids = flattenGroups(groups).map((r) => r.id)
        const selectedId = selectionAfter(
          flattenGroups(s.reviews.groups).map((r) => r.id),
          ids,
          s.reviews.selectedId
        )
        const listed = new Set(ids)
        return {
          reviews: {
            ...s.reviews,
            groups,
            loaded: true,
            failed: false,
            receivedAt: Date.now() / 1000,
            selectedId,
            drawerOpen: s.reviews.drawerOpen && selectedId !== null,
            // Items that left the list are not kept, or a long session holds
            // every review it ever showed.
            entries: Object.fromEntries(
              Object.entries(s.reviews.entries).filter(([id]) => listed.has(Number(id)))
            )
          }
        }
      })
    } catch {
      if (seq !== reviewSeq.list) return
      set((s) => ({ reviews: { ...s.reviews, failed: true } }))
    }
  },
  setReviewFilter: (filter) => {
    if (filter === get().reviews.filter) return
    set((s) => ({
      reviews: {
        ...s.reviews,
        filter,
        groups: [],
        loaded: false,
        failed: false,
        selectedId: null,
        drawerOpen: false
      }
    }))
    void get().loadReviews()
  },
  selectReview: (id, openDrawer) =>
    set((s) => ({
      reviews: { ...s.reviews, selectedId: id, drawerOpen: openDrawer || s.reviews.drawerOpen }
    })),
  closeReviewDrawer: () => set((s) => ({ reviews: { ...s.reviews, drawerOpen: false } })),
  refreshReview: async (id) => {
    await sendReview(id, refreshPlan(get().reviews.entries[id] ?? EMPTY_ENTRY), false)
  },
  pickReview: async (id, mbid) => {
    await sendReview(id, { kind: 'pick', mbid }, true)
  },
  retryReview: async (id) => {
    await sendReview(id, retryPlan(get().reviews.entries[id] ?? EMPTY_ENTRY), true)
  },
  // ---------------------------------------------------------------------------
  // Wishlist (KAMP-807)
  // ---------------------------------------------------------------------------
  loadWishlist: async () => {
    try {
      get().setWishlist(await api.getWishlist())
    } catch {
      // Best-effort, like loadCrate: the next `wishlist.items` push fills it in.
      // Mark it loaded anyway, or the pane would say "loading" forever.
      set((s) => ({ wishlist: { ...s.wishlist, loaded: true } }))
    }
  },
  // The REST snapshot and the WS push carry the same shape, so both land here.
  // An open album page that the new snapshot no longer contains (removed, or
  // bought and so filtered out) closes back to the grid instead of showing a
  // page for a row that is gone.
  setWishlist: (snapshot) => {
    set((s) => {
      const selected = s.wishlist.selected
      const stillThere =
        selected !== null && snapshot.items.some((i) => sameWishlistItem(i, selected))
      return {
        wishlist: {
          items: snapshot.items,
          walkedAt: snapshot.walked_at,
          loaded: true,
          selected: stillThere ? selected : null,
          receivedAt: Date.now() / 1000
        }
      }
    })
  },
  resetWishlist: () =>
    set({
      wishlist: { items: [], walkedAt: null, loaded: false, selected: null, receivedAt: 0 },
      // Another account's track lists are not this one's.
      wishlistTracks: {}
    }),
  openWishlistItem: (item) =>
    set((s) => ({
      wishlist: {
        ...s.wishlist,
        selected: { tralbum_id: item.tralbum_id, tralbum_type: item.tralbum_type }
      }
    })),
  closeWishlistItem: () => set((s) => ({ wishlist: { ...s.wishlist, selected: null } })),
  loadWishlistTracks: async (item, retry = false) => {
    const key = wishlistKey(item)
    const held = get().wishlistTracks[key]
    // One request per item at a time: StrictMode mounts twice, and a reopen
    // can race the first fetch, against the endpoint that limits hardest.
    if (held?.loading) return
    // An answer already held is reused (the daemon caches too). A refusal is
    // only asked again on an explicit retry, so a reopen doesn't hammer.
    if (held && !retry && (held.data || held.failed)) return
    const patch = (entry: PlayerStore['wishlistTracks'][string]): void =>
      set((s) => ({ wishlistTracks: { ...s.wishlistTracks, [key]: entry } }))
    patch({ loading: true, data: held?.data ?? null, failed: false, receivedAt: 0 })
    try {
      const data = await api.getWishlistTracks(item.tralbum_id, item.tralbum_type)
      patch({ loading: false, data, failed: false, receivedAt: Date.now() / 1000 })
    } catch {
      // A 404 (removed or bought) closes the page through the next wishlist
      // snapshot; anything else shows the failed state with a retry.
      patch({ loading: false, data: null, failed: true, receivedAt: Date.now() / 1000 })
    }
  },
  openWishlistRelease: (item) => {
    if (!get().wishlist.items.some((i) => sameWishlistItem(i, item))) {
      // Bought, or removed: the page would open on nothing.
      get().showFlashToast('That record is no longer on your wishlist')
      return
    }
    void get().setSearchQuery('') // search overlays every pane (KAMP-795)
    void get().setActiveView('wishlist')
    get().openWishlistItem(item)
  },
  goToTrackAlbum: (track) => {
    const ref = wishlistRefOf(track)
    if (ref) {
      get().openWishlistRelease(ref)
      return
    }
    // KAMP-633: resolve by CANONICAL album identity (album_id), not the mutable
    // tag, or a renamed album lands on a blank page. KAMP-555: clear search so
    // the library view is visible.
    const found = albumForTrackNav(track, get().library.albums)
    void get().setSearchQuery('')
    void get().setActiveView('library')
    void get().selectAlbum(found)
  },
  wishlistPlayable: async (item, position) => {
    let res: api.MaterializedWishlist
    try {
      res = await api.materializeWishlist(item.tralbum_id, item.tralbum_type)
    } catch {
      // A 404 too: the release left the wishlist since this was shown.
      get().showFlashToast('Couldn’t reach Bandcamp for this record')
      return []
    }
    if (res.status !== 'ok') {
      get().showFlashToast(
        res.status === 'rate_limited'
          ? 'Bandcamp asked Kamp to slow down — try again in a moment'
          : 'Couldn’t load this record from Bandcamp'
      )
      return []
    }
    // The server drops unavailable tracks too; filtering here keeps a start
    // index pointing at the row that was clicked.
    const playable = res.tracks.filter(
      (t) => t.status === 'playable' && (position === undefined || t.position === position)
    )
    if (playable.length === 0) {
      get().showFlashToast(
        position === undefined
          ? 'None of these tracks can be streamed'
          : 'That track can’t be streamed'
      )
    }
    return playable.map((t) => ({ id: t.id, position: t.position }))
  },
  queueWishlist: async (item, mode, opts = {}) => {
    const playable = await get().wishlistPlayable(item, opts.position)
    if (playable.length === 0) return
    const ids = playable.map((t) => t.id)
    if (mode === 'play') {
      const from = opts.fromPosition
      const start = from === undefined ? 0 : playable.findIndex((t) => t.position === from)
      await api.playFiles(ids, Math.max(0, start))
    } else if (mode === 'next') {
      await api.playTracksNext(ids)
    } else if (mode === 'insert' && opts.index !== undefined) {
      await api.insertTracksAt(ids, opts.index)
    } else {
      await api.addTracksToQueue(ids)
    }
    // The queue endpoints push nothing; reload like the library album actions.
    void get().loadQueue()
  },
  removeWishlistItem: async (item) => {
    try {
      await api.removeWishlist(item.tralbum_id, item.tralbum_type)
    } catch (err) {
      const reason = err instanceof Error ? err.message : ''
      if (reason === 'not_found') {
        // Already gone (bought, or removed elsewhere): refresh, nothing to say.
        void get().loadWishlist()
        return true
      }
      get().showFlashToast(wishlistRemoveError(reason))
      return false
    }
    // The wishlist.items push removes the card and closes an open page.
    get().showFlashToast('Taken off your wishlist')
    return true
  },
  wishlistTrack: async (item, position) => {
    const [one] = await get().wishlistPlayable(item, position)
    if (!one) return null
    // The same lookup a missing-album card uses: by id, the full TrackOut.
    const [track] = await api.getTracksForAlbum('', '', one.id)
    return track ?? null
  },
  // ---------------------------------------------------------------------------
  // Crate (KAMP-650)
  // ---------------------------------------------------------------------------
  loadCrate: async () => {
    try {
      set({ crate: await api.getCrate() })
    } catch {
      // Best-effort, like loadDownloads: the WS snapshot populates on the next
      // transition, and a crate that never loads renders as "not dug yet".
    }
  },
  // The WS entry point for a crate, and the only one (KAMP-693). `loadCrate`
  // deliberately bypasses it with a direct set: that is the REST/reconnect path,
  // and a reconnect re-delivering a `ready` snapshot must not read as a dig
  // finishing. Same for a crate restored at launch.
  setCrate: (snapshot) => {
    // Fade the record out once the dig is DONE, not when it starts (KAMP-693).
    // A dig is 15-30 seconds and the point is that you keep listening through it;
    // the stop belongs at the moment the new crate is on the counter.
    //
    // Armed by this client's own dig and disarmed here, so it can only ever fire
    // for a build this window started. Without that a reconnect, a second window,
    // or a crate restored on launch would silently stop a preview the user had
    // deliberately put on — a worse bug than the one being fixed.
    if (get().crateStopArmed && CRATE_TERMINAL_STATES.has(snapshot.state)) {
      set({ crateStopArmed: false })
      // `ready` only. A 409, an error or an empty dig never replaced anything, so
      // there is nothing to move on FROM — taking the record away would be a
      // consolation prize for a dig that failed.
      if (snapshot.state === 'ready' && get().preview?.state !== 'idle') {
        void get().previewAction('stop', { fade: true })
      }
    }
    set({ crate: snapshot })
  },
  newCrate: async () => {
    try {
      // Armed BEFORE the request, not after. The build's terminal publish can
      // reach us before this promise resolves, and arming afterwards would then
      // miss it — the record would simply play on with the new crate in front of
      // it. Disarmed in the catch below, so a refused dig arms nothing.
      set({ crateStopArmed: true })
      await api.newCrate()
      // Clear the old records once the dig is ACCEPTED (KAMP-672).
      //
      // The daemon stopped serving the previous crate mid-build in KAMP-693, so
      // this is no longer the fix for that — it covers the window between the
      // POST resolving and the daemon's own `building` snapshot arriving, which
      // is short but is the difference between the crate going now and going a
      // moment after the click.
      //
      // AFTER the await, never before: a 409 ("a crate is already building") is a
      // real outcome, and clearing optimistically would empty the crate the user
      // is still reading for a request we lost. `state` is left alone so the
      // daemon's own 'building' stays authoritative; only the stale rows go.
      const crate = get().crate
      if (crate) set({ crate: { ...crate, items: [] } })
    } catch (err) {
      set({ crateStopArmed: false })
      const msg = err instanceof Error ? err.message : 'Could not dig a crate'
      get().showFlashToast(msg)
    }
  },
  copyCrateItemUrl: async (item) => {
    try {
      await navigator.clipboard.writeText(item.item_url)
      get().showFlashToast('Link copied.')
      // Recorded as engagement; deliberately does not change the item's state.
      void api.crateItemUrlCopied(item.id).catch(() => {})
    } catch {
      get().showFlashToast('Could not copy the link', 'error')
    }
  },
  celebrateCratePurchases: (items) => {
    if (items.length === 0) return
    // One toast, never one per item: showFlashToast is a single slot with its
    // own 5s timer, so three would show one and silently discard two — and each
    // new timer would clear the previous message early. Naming the album is the
    // whole charm of this, so a single purchase still gets named.
    const msg =
      items.length === 1
        ? `Good ear. You took home a crate pick — ${items[0].title}.`
        : `Good ear. ${items.length} crate picks came home.`
    get().showFlashToast(msg)
  },
  clearCrateWishlistError: () => set({ crateWishlistError: null }),
  toggleCrateWishlist: async (item) => {
    // Guarded by id, not by a boolean: holding W down repeats the key, and
    // focus can move to another record with , or . while a request is out.
    if (get().crateWishlistPending.includes(item.id)) return
    const adding = item.state !== 'wishlisted'
    set((s) => ({
      crateWishlistPending: [...s.crateWishlistPending, item.id],
      crateWishlistError: null
    }))
    try {
      await (adding ? api.wishlistCrateItem(item.id) : api.unwishlistCrateItem(item.id))
      // No local state change on success either. The daemon re-broadcasts the
      // whole crate after a confirmed write, and the heart is drawn from
      // item.state — so the done-state cannot get ahead of Bandcamp even by
      // accident, which is the promise rather than a nicety.
    } catch (err) {
      set({ crateWishlistError: wishlistErrorLine(err, adding) })
    } finally {
      set((s) => ({
        crateWishlistPending: s.crateWishlistPending.filter((id) => id !== item.id)
      }))
    }
  },
  // --- Preview (KAMP-651) ---------------------------------------------------
  loadPreview: async () => {
    try {
      set({ preview: await api.getPreviewState() })
    } catch {
      // Best-effort; the discovery.preview event repopulates on the next
      // transition, and a null preview simply renders no mini-player.
    }
  },
  setPreview: (state) => set({ preview: state }),
  previewPlay: async (itemId, trackNum) => {
    try {
      set({ preview: await api.previewPlay(itemId, trackNum) })
    } catch (err) {
      const msg = err instanceof Error ? err.message : 'Could not start the preview'
      get().showFlashToast(msg, 'error')
    }
  },
  previewAction: async (action, opts) => {
    try {
      set({ preview: await api.previewAction(action, opts) })
    } catch {
      // A failed transport call leaves the daemon authoritative; re-read rather
      // than showing a state the preview engine does not agree with.
      void get().loadPreview()
    }
  },
  previewSeek: async (position) => {
    try {
      set({ preview: await api.previewSeek(position) })
    } catch {
      void get().loadPreview()
    }
  },
  showFlashToast: (msg, tone) => {
    // KAMP-571: clear both message and tone on expiry, or the next neutral toast
    // would inherit a stale 'error' tone until its own re-render.
    set({ flashToast: msg, flashToastTone: tone ?? null })
    setTimeout(() => set({ flashToast: null, flashToastTone: null }), 5000)
  },

  setRecentlyAddedCount: (n) => {
    localStorage.setItem('kamp:recently-added-count', String(n))
    set({ recentlyAddedCount: n })
  },

  setRecentlyAddedDays: (n) => {
    localStorage.setItem('kamp:recently-added-days', String(n))
    set({ recentlyAddedDays: n })
  },

  setNewArrivalHighlight: (choice) => {
    // 'off' flips only the switch and leaves the style key on a real style, so a
    // downgraded build that re-ticks its checkbox gets a style it can render
    // (see shared/newArrivalHighlight.ts).
    if (choice === 'off') {
      localStorage.setItem(HIGHLIGHT_ENABLED_KEY, 'false')
      set({ highlightEnabled: false })
      return
    }
    localStorage.setItem(HIGHLIGHT_ENABLED_KEY, 'true')
    localStorage.setItem(HIGHLIGHT_STYLE_KEY, choice)
    set({ highlightEnabled: true, highlightStyle: choice })
  },

  setNowPlayingAnimation: (id) => {
    localStorage.setItem(NOW_PLAYING_ANIMATION_KEY, id)
    // Mirror into the legacy key so a downgraded build still honours "None".
    localStorage.setItem(LEGACY_GLOW_KEY, legacyGlowValue(id))
    set({ nowPlayingAnimation: id })
  },

  setNowPlayingOverride: (id) => set({ nowPlayingOverride: id }),

  setNowPlayingArtVisible: (visible) => {
    localStorage.setItem('kamp:nowplaying-art-visible', String(visible))
    set({ nowPlayingArtVisible: visible })
  },

  markHighlightPlayed: (album) => {
    // KAMP-544: record the moment this album started playing so its new-arrival
    // sparkle clears immediately (before last_played_at round-trips from the
    // server). Ephemeral — never persisted. A later sync that adds a track bumps
    // added_at past this timestamp, which re-shows the highlight.
    const key = album.missing_album
      ? String(album.track_id ?? '')
      : `${album.album_artist}::${album.album}`
    const nowSecs = Date.now() / 1000
    const current = get().playedHighlights
    if (current.get(key) === nowSecs) return
    const next = new Map(current)
    next.set(key, nowSecs)
    set({ playedHighlights: next })
  },

  setTopAlbumsCount: (n) => {
    localStorage.setItem('kamp:top-albums-count', String(n))
    set({ topAlbumsCount: n })
  },

  setTopTracksCount: (n) => {
    localStorage.setItem('kamp:top-tracks-count', String(n))
    set({ topTracksCount: n })
  },

  setTopArtistsCount: (n) => {
    localStorage.setItem('kamp:top-artists-count', String(n))
    set({ topArtistsCount: n })
  },

  setStatsTopTracksCount: (n) => {
    localStorage.setItem('kamp:stats-top-tracks-count', String(n))
    set({ statsTopTracksCount: n })
  },

  setFavoritePlaylistsCount: (n) => {
    localStorage.setItem('kamp:fav-playlists-count', String(n))
    set({ favoritePlaylistsCount: n })
  },

  setFavoritePlaylistsSortOrder: (order) => {
    localStorage.setItem('kamp:fav-playlists-sort', order)
    set({ favoritePlaylistsSortOrder: order })
  },

  setMagicPlaylistConfig: (moduleId, config) => {
    const next = { ...get().magicPlaylistConfigs, [moduleId]: config }
    localStorage.setItem('kamp:magic-playlist-configs', JSON.stringify(next))
    set({ magicPlaylistConfigs: next })
  },

  bumpMagicPlaylistVersion: () =>
    set((s) => ({ magicPlaylistVersion: s.magicPlaylistVersion + 1 })),

  insertArtistAt: async (artistName, idx) => {
    const albums = get()
      .library.albums.filter((a) => a.album_artist === artistName)
      .sort((a, b) => (b.play_count_avg ?? 0) - (a.play_count_avg ?? 0))
    let offset = 0
    for (const album of albums) {
      await api.insertAlbumAt(album.album_artist, album.album, idx + offset, album.track_id)
      offset += album.track_count
    }
    void get().loadQueue()
  },

  setFlashTrackId: (id) => {
    set({ flashTrackId: id })
    setTimeout(() => set({ flashTrackId: null }), 2100)
  },

  toggleBaseKampEditMode: () => {
    set({ baseKampEditMode: !get().baseKampEditMode })
  },

  toggleStyleRail: () => {
    set({ styleRailVisible: !get().styleRailVisible })
  },

  setTheme: (name) => {
    localStorage.setItem('kamp:selected-theme', name)
    applyTheme(name, document.documentElement)
    window.api.syncThemeChrome(name)
    set({ selectedTheme: name })
  },

  setStereoRackTrackSize: (v) => {
    localStorage.setItem('stereo-rack:track-size', v)
    set({ stereoRackTrackSize: v })
  },

  setStereoRackPlasmaMode: (v) => {
    localStorage.setItem('stereo-rack:plasma-mode', v)
    set({ stereoRackPlasmaMode: v })
  },

  setStereoRackTraceStyle: (v) => {
    localStorage.setItem('stereo-rack:trace-style', v)
    set({ stereoRackTraceStyle: v })
  },

  setAlbumEditMode: (mode) => {
    // Auto-expand the liner notes panel when entering edit mode so the
    // editable fields are always visible without a separate interaction.
    if (mode && !get().albumMetaExpanded) {
      localStorage.setItem('kamp:meta-expanded', 'true')
      set({ albumEditMode: mode, albumMetaExpanded: true })
    } else {
      set({ albumEditMode: mode })
    }
  },

  setAlbumMetaExpanded: (expanded) => {
    localStorage.setItem('kamp:meta-expanded', String(expanded))
    set({ albumMetaExpanded: expanded })
  },

  loadUiState: async () => {
    try {
      const ui = await api.getUiState()
      set({
        // The daemon stores whatever a build wrote, and a newer build may have
        // written a view this one lacks. Unknown would match no pane and leave
        // the main area empty, so fall back to Library (KAMP-795).
        activeView: api.isActiveView(ui.active_view) ? ui.active_view : 'library',
        sortOrder: ui.sort_order,
        sortDir: ui.sort_dir ?? 'asc',
        queueVisible: ui.queue_panel_open
      })
    } catch {
      // Server unreachable — keep default.
    }
  },

  applyServerState: (state) => {
    const prev = get().player
    // KAMP-684: this snapshot arrives ~4x/sec whether or not anything moved —
    // client.ts pings on a fixed interval and the server answers
    // unconditionally — and JSON.parse mints fresh objects every time.
    // Installing them verbatim re-rendered every `s.player` and
    // `s.player.current_track` subscriber at 4 Hz forever, which is O(albums):
    // AlbumGrid is unvirtualized and LibraryView stays mounted behind
    // `display: none`. Reusing the previous objects wherever the incoming ones
    // are field-equal makes Object.is do that work once, here, instead of a
    // dozen components each having to select defensively.
    const next: PlayerState = {
      ...state,
      current_track: jsonEqual(prev.current_track, state.current_track)
        ? prev.current_track
        : state.current_track,
      next_track: jsonEqual(prev.next_track, state.next_track) ? prev.next_track : state.next_track
    }
    // Hold the whole snapshot too, not just the tracks. At idle the scalars are
    // static as well, so keeping `prev` wholesale is what also stops the three
    // components that subscribe to the entire slice (TransportBar,
    // NowPlayingView, StereoRackModule). While playing, `position` moves every
    // tick and they update exactly as before.
    const moved =
      next.current_track !== prev.current_track ||
      next.next_track !== prev.next_track ||
      next.playing !== prev.playing ||
      next.position !== prev.position ||
      next.duration !== prev.duration ||
      next.volume !== prev.volume ||
      next.muted !== prev.muted ||
      next.buffering !== prev.buffering
    if (moved) set({ player: next })
    // When the track changes (e.g. auto-advance at end-of-track), the queue
    // position has moved server-side — reload so the panel stays in sync.
    if (state.current_track?.id !== prev.current_track?.id) {
      void get().loadQueue()
    }
  },

  loadLibrary: async () => {
    try {
      const sort = get().sortOrder
      const dir = get().sortDir
      const [albums, artists, genres, playlists] = await Promise.all([
        api.getAlbums(sort, dir),
        api.getArtists(),
        api.getGenres(),
        api.getPlaylists()
      ])
      set((s) => {
        // Refresh selectedAlbum so metadata changes (source, sale_item_id, etc.)
        // are visible immediately without needing to navigate away and back.
        const { selectedAlbum } = s.library
        const refreshedSelectedAlbum = selectedAlbum
          ? (albums.find(
              (a) =>
                a.album_artist === selectedAlbum.album_artist &&
                a.album === selectedAlbum.album &&
                a.track_id === selectedAlbum.track_id
            ) ?? selectedAlbum)
          : null
        return {
          library: {
            ...s.library,
            // Set only on success — loadLibrary also runs at mount before the
            // WS connects (that attempt usually fails); flipping loaded on
            // failure would let the empty message flash. The WS-connect retry
            // sets it true once the fetch actually resolves (KAMP-615).
            loaded: true,
            albums,
            artists,
            genres,
            playlists,
            selectedAlbum: refreshedSelectedAlbum
          },
          serverStatus: 'connected'
        }
      })
    } catch {
      // During initial startup or mid-session reconnect the server may not be
      // ready yet — the WebSocket retry loop owns recovery. Only signal
      // 'disconnected' if we were actually connected when the fetch failed.
      if (get().serverStatus !== 'reconnecting') {
        set({ serverStatus: 'disconnected' })
      }
    }
  },

  refreshOpenAlbum: async () => {
    // Force-reload the track list for the currently open album, bypassing the
    // key guard in loadTracks. Called after background scans so additions and
    // deletions are reflected immediately without the user having to navigate away.
    const { selectedAlbum } = get().library
    if (!selectedAlbum) return
    try {
      const tracks = await api.getTracksForAlbum(
        selectedAlbum.album_artist,
        selectedAlbum.album,
        selectedAlbum.track_id
      )
      const key = _albumTracksKey(
        selectedAlbum.album_artist,
        selectedAlbum.album,
        selectedAlbum.track_id
      )
      set((s) => ({ library: { ...s.library, tracks, tracksAlbumKey: key } }))
    } catch {
      // Best-effort — stale track list is better than a broken UI.
    }
  },

  patchOpenAlbum: (album) => set((s) => ({ library: { ...s.library, selectedAlbum: album } })),

  // Artist and genre filters are mutually exclusive (KAMP-550): selecting one
  // clears the other so only one filter is ever active.
  selectArtist: (artist) =>
    set((s) => ({
      library: { ...s.library, selectedArtist: artist, selectedGenre: null, selectedAlbum: null }
    })),

  selectGenre: (genre) =>
    set((s) => ({
      library: { ...s.library, selectedGenre: genre, selectedArtist: null, selectedAlbum: null }
    })),

  // KAMP-611: navigate to a genre's filter from a genre pill. Applies the filter
  // (which clears the open album back to the grid) and opens the Collection panel
  // if it's collapsed so the active filter is visible. CollectionPanel flips to
  // the Genres tab off `selectedGenre`.
  openGenreFilter: (genre) => {
    get().selectGenre(genre)
    if (!get().collectionPanelVisible) get().toggleCollectionPanel()
  },

  // KAMP-606: remove a genre from every tagged track (DB + file tags) and the
  // DB. Clears the active filter if it was this genre, then refreshes the
  // library (genre sidebar + album grid) and any open album's chips.
  removeGenre: async (name) => {
    await api.deleteGenre(name)
    if (get().library.selectedGenre === name) get().selectGenre(null)
    await get().loadLibrary()
    await get().refreshOpenAlbum()
  },

  // KAMP-607: merge source into target. The source disappears; the active filter
  // follows it to the target if it was selected. Refresh library + open album.
  mergeGenre: async (source, target) => {
    await api.mergeGenres(source, target)
    if (get().library.selectedGenre === source) get().selectGenre(target)
    await get().loadLibrary()
    await get().refreshOpenAlbum()
  },

  // KAMP-608: rename a genre everywhere. The active filter follows the rename.
  renameGenre: async (oldName, newName) => {
    await api.renameGenre(oldName, newName)
    if (get().library.selectedGenre === oldName) get().selectGenre(newName)
    await get().loadLibrary()
    await get().refreshOpenAlbum()
  },

  selectAlbum: async (album) => {
    set((s) => ({
      library: { ...s.library, selectedAlbum: album },
      albumEditMode: false
    }))
    if (album) await get().loadTracks(album.album_artist, album.album, album.track_id)
  },

  loadTracks: async (albumArtist, album, trackId = null) => {
    // For a missing-album card, track_id is the unique key so that two no-album
    // tracks with the same title don't share a cache entry.
    const key = _albumTracksKey(albumArtist, album, trackId)
    if (get().library.tracksAlbumKey === key) return
    const tracks = await api.getTracksForAlbum(albumArtist, album, trackId)
    set((s) => ({ library: { ...s.library, tracks, tracksAlbumKey: key } }))
  },

  playPlaylist: async (playlistId, startIndex = 0) => {
    if (!(await refusedIfUnavailable(get, () => api.playPlaylist(playlistId, startIndex)))) {
      void get().loadPlaylists()
    }
    void get().loadQueue()
  },

  playFiles: async (trackIds, startIndex = 0) => {
    await refusedIfUnavailable(get, () => api.playFiles(trackIds, startIndex))
    void get().loadQueue()
  },

  recordPlaylistPlayed: async (playlistId) => {
    await api.recordPlaylistPlayed(playlistId)
    void get().loadPlaylists()
  },

  loadPlaylists: async () => {
    const playlists = await api.getPlaylists()
    set((s) => ({ library: { ...s.library, playlists } }))
  },

  createPlaylist: async (title) => {
    const playlist = await api.createPlaylist(title)
    await get()
      .loadPlaylists()
      .catch(() => undefined)
    return playlist
  },

  createMagicPlaylist: async (title, criteria) => {
    const playlist = await api.createMagicPlaylist(title, criteria)
    await get()
      .loadPlaylists()
      .catch(() => undefined)
    return playlist
  },

  updateMagicPlaylistCriteria: async (id, criteria) => {
    const playlist = await api.updateMagicPlaylistCriteria(id, criteria)
    await get()
      .loadPlaylists()
      .catch(() => undefined)
    if (get().library.selectedPlaylist?.id === id) {
      const fresh = get().library.playlists.find((p) => p.id === id) ?? null
      set((s) => ({ library: { ...s.library, selectedPlaylist: fresh } }))
      void get().loadPlaylistTracks(id)
    }
    return playlist
  },

  selectPlaylist: async (playlist) => {
    set((s) => ({
      library: {
        ...s.library,
        selectedPlaylist: playlist,
        playlistTracks: [],
        playlistTracksLoading: !!playlist
      }
    }))
    if (playlist) await get().loadPlaylistTracks(playlist.id)
  },

  openPlaylist: async (playlist) => {
    // Search overlays every pane, so a playlist opened from a search result (or
    // a context menu inside one) would otherwise stay hidden behind it.
    get().setSearchQuery('')
    void get().setActiveView('playlists')
    await get().selectPlaylist(playlist)
  },

  loadPlaylistTracks: async (playlistId) => {
    const playlistTracks = await api.getPlaylistTracks(playlistId)
    set((s) => ({
      library: {
        ...s.library,
        playlistTracks,
        playlistTracksLoading: false,
        // Keep the playlist card count in sync with the just-evaluated result
        playlists: s.library.playlists.map((p) =>
          p.id === playlistId && p.criteria !== null
            ? { ...p, track_count: playlistTracks.length }
            : p
        )
      }
    }))
  },

  addTrackToPlaylist: async (playlistId, trackId) => {
    await api.addTrackToPlaylist(playlistId, trackId)
    if (get().library.selectedPlaylist?.id === playlistId) {
      await get().loadPlaylistTracks(playlistId)
    }
    await get()
      .loadPlaylists()
      .catch(() => undefined)
  },

  addAlbumToPlaylist: async (playlistId, albumArtist, album) => {
    await api.addAlbumToPlaylist(playlistId, albumArtist, album)
    if (get().library.selectedPlaylist?.id === playlistId) {
      await get().loadPlaylistTracks(playlistId)
    }
    await get()
      .loadPlaylists()
      .catch(() => undefined)
  },

  removeTrackFromPlaylist: async (playlistId, playlistTrackId) => {
    await api.removeTrackFromPlaylist(playlistId, playlistTrackId)
    if (get().library.selectedPlaylist?.id === playlistId) {
      await get().loadPlaylistTracks(playlistId)
    }
    await get()
      .loadPlaylists()
      .catch(() => undefined)
  },

  reorderPlaylistTracks: async (playlistId, trackIds) => {
    // Optimistic update: reorder in-place before awaiting the API call.
    set((s) => {
      const { playlistTracks } = s.library
      const byId = new Map(playlistTracks.map((t) => [t.playlist_track_id, t]))
      const reordered = trackIds
        .map((id, pos) => {
          const t = byId.get(id)
          return t ? { ...t, position: pos } : null
        })
        .filter((t): t is PlaylistTrack => t !== null)
      return { library: { ...s.library, playlistTracks: reordered } }
    })
    await api.reorderPlaylistTracks(playlistId, trackIds)
  },

  setPlaylistFavorite: async (playlistId, favorite) => {
    await api.patchPlaylist(playlistId, { favorite })
    await get().loadPlaylists()
    if (get().library.selectedPlaylist?.id === playlistId) {
      const fresh = get().library.playlists.find((p) => p.id === playlistId) ?? null
      set((s) => ({ library: { ...s.library, selectedPlaylist: fresh } }))
    }
  },

  renamePlaylist: async (playlistId, title) => {
    await api.patchPlaylist(playlistId, { title })
    await get().loadPlaylists()
    if (get().library.selectedPlaylist?.id === playlistId) {
      // Replace selectedPlaylist from the freshly loaded list so updated_at
      // is current — the art URL includes updated_at for cache-busting.
      const fresh = get().library.playlists.find((p) => p.id === playlistId) ?? null
      set((s) => ({ library: { ...s.library, selectedPlaylist: fresh } }))
    }
  },

  deletePlaylist: async (playlistId) => {
    await api.deletePlaylist(playlistId)
    if (get().library.selectedPlaylist?.id === playlistId) {
      set((s) => ({
        library: { ...s.library, selectedPlaylist: null, playlistTracks: [] }
      }))
    }
    await get().loadPlaylists()
  },

  patchOpenPlaylist: (playlist) =>
    set((s) => ({
      library: {
        ...s.library,
        selectedPlaylist: playlist,
        playlists: s.library.playlists.map((p) => (p.id === playlist.id ? playlist : p))
      }
    })),

  playAlbum: async (albumArtist, album, trackIndex = 0, trackId = null) => {
    await api.playAlbum(albumArtist, album, trackIndex, trackId)
    void get().loadQueue()
  },

  playTrack: async (albumArtist, album, trackIndex, trackId = null) => {
    await api.playAlbum(albumArtist, album, trackIndex, trackId)
    void get().loadQueue()
  },

  // The MAIN player's play/pause, and deliberately still decided locally. Its
  // callers are all explicit: the transport bar's own button, and the play
  // affordance on a track row. Pressing play there means "my queue", whatever
  // a Crate preview happens to be doing (KAMP-736).
  togglePlayPause: async () => {
    const { playing } = get().player
    if (playing) {
      await api.pause()
    } else {
      await api.resume()
    }
  },

  // The keyboard's play/pause and skips. Routed to the daemon undecided,
  // because the renderer is the wrong place to answer "which player did they
  // mean" — it was answering from `player.playing` alone, so pressing pause
  // during a crate preview sent `resume` and started the queue underneath it.
  pressTransport: async (action) => {
    await api.transport(action)
    // The main queue's position may have moved; a preview step leaves it alone
    // and this is then a cheap no-op refetch.
    if (action === 'next' || action === 'prev') void get().loadQueue()
  },

  stop: async () => {
    await api.stop()
  },

  next: async () => {
    await api.nextTrack()
    void get().loadQueue()
  },

  prev: async () => {
    await api.prevTrack()
    void get().loadQueue()
  },

  seek: async (position) => {
    await api.seek(position)
  },

  setVolume: async (volume) => {
    await api.setVolume(volume)
    // The daemon clears mute on any explicit volume change (drag-to-unmute,
    // KAMP-559); mirror that optimistically so the icon updates immediately.
    set((s) => ({ player: { ...s.player, volume, muted: false } }))
  },

  setMuted: async (muted) => {
    await api.setMuted(muted)
    // Optimistically mirror the daemon (KAMP-559): mute drops the slider to 0 and
    // remembers the level; unmute restores it. Keeps the icon + slider instant
    // rather than waiting for the next state broadcast.
    set((s) => {
      if (muted) {
        return { preMuteVolume: s.player.volume, player: { ...s.player, muted: true, volume: 0 } }
      }
      return { player: { ...s.player, muted: false, volume: s.preMuteVolume } }
    })
  },

  setAlbumGroupingActive: (active) => {
    localStorage.setItem('kamp:album-view', String(active))
    set({ albumGroupingActive: active })
  },

  setShuffle: async (shuffle) => {
    await api.setShuffle(shuffle, get().albumGroupingActive)
    void get().loadQueue()
  },

  setRepeat: async () => {
    const { queue, albumGroupingActive } = get()
    const current = (queue?.repeat ?? 'off') as RepeatMode
    const modes: RepeatMode[] = albumGroupingActive
      ? ['off', 'queue', 'album', 'single']
      : ['off', 'queue', 'single']
    const idx = modes.indexOf(current)
    const nextMode = modes[(idx === -1 ? 0 : idx + 1) % modes.length]
    await api.setRepeat(nextMode)
    void get().loadQueue()
  },

  addAlbumToQueue: async (albumArtist, album, trackId = null) => {
    await api.addAlbumToQueue(albumArtist, album, trackId)
    void get().loadQueue()
  },

  playAlbumNext: async (albumArtist, album, trackId = null) => {
    await api.playAlbumNext(albumArtist, album, trackId)
    void get().loadQueue()
  },

  insertAlbumAt: async (albumArtist, album, index, trackId = null) => {
    await api.insertAlbumAt(albumArtist, album, index, trackId)
    void get().loadQueue()
  },

  addToQueue: async (ref) => {
    await api.addToQueue(ref)
    void get().loadQueue()
  },

  insertIntoQueue: async (ref, index) => {
    await api.insertIntoQueue(ref, index)
    void get().loadQueue()
  },

  playNext: async (ref) => {
    await api.playNext(ref)
    void get().loadQueue()
  },

  moveQueueTrack: async (fromIndex, toIndex) => {
    await api.moveQueueTrack(fromIndex, toIndex)
    void get().loadQueue()
  },

  reorderQueue: async (order) => {
    await api.reorderQueue(order)
    void get().loadQueue()
  },

  skipToQueueTrack: async (position) => {
    await refusedIfUnavailable(get, () => api.skipToQueueTrack(position))
    void get().loadQueue()
  },

  clearQueue: async () => {
    await api.clearQueue()
    void get().loadQueue()
  },

  clearRemainingQueue: async (position) => {
    await api.clearRemainingQueue(position)
    void get().loadQueue()
  },

  removeFromQueue: async (indices) => {
    await api.removeFromQueue(indices)
    void get().loadQueue()
  },

  setFavorite: async (track, favorite) => {
    try {
      await api.setTrackFavorite(track, favorite)
    } catch (err) {
      if (err instanceof Error && err.message.startsWith('404')) {
        // Track no longer at its expected path — library may have been updated.
        await get().refreshOpenAlbum()
      }
      return
    }
    // Keep the player state in sync if the favorited track is currently playing.
    if (get().player.current_track?.id === track.id) {
      set((s) => ({
        player: {
          ...s.player,
          current_track: s.player.current_track ? { ...s.player.current_track, favorite } : null
        }
      }))
    }
    // Patch any matching tracks in the queue so the indicator updates immediately.
    set((s) => ({
      queue: s.queue
        ? {
            ...s.queue,
            tracks: s.queue.tracks.map((t) => (t.id === track.id ? { ...t, favorite } : t))
          }
        : s.queue
    }))
    // Patch search results so the favorite glyph updates without a re-search.
    set((s) => ({
      searchResults: s.searchResults
        ? {
            ...s.searchResults,
            tracks: s.searchResults.tracks.map((t) => (t.id === track.id ? { ...t, favorite } : t))
          }
        : s.searchResults
    }))
    // Patch the open album track list and the playlist track list in place, keyed
    // on the canonical id — which never diverges between the streaming and
    // downloaded views (KAMP-538 fixes KAMP-532). A favorite never adds or removes
    // a row, so the old refreshOpenAlbum() refetch was both unnecessary and racy:
    // for a freshly-downloaded track it could read back a not-yet-committed value
    // and clobber this optimistic patch (the very reload race KAMP-532 describes).
    set((s) => ({
      library: {
        ...s.library,
        tracks: s.library.tracks.map((t) => (t.id === track.id ? { ...t, favorite } : t)),
        playlistTracks: s.library.playlistTracks.map((t) =>
          t.id === track.id ? { ...t, favorite } : t
        )
      }
    }))
  },

  setFavorites: async (tracks, favorite) => {
    // allSettled so a partial 404 doesn't silently mis-patch state for succeeded tracks
    const results = await Promise.allSettled(tracks.map((t) => api.setTrackFavorite(t, favorite)))
    // KAMP-538: key the patch set directly on the canonical id of each succeeded track.
    const ids = new Set(tracks.filter((_, i) => results[i].status === 'fulfilled').map((t) => t.id))
    if (ids.size === 0) return
    if (get().player.current_track && ids.has(get().player.current_track!.id)) {
      set((s) => ({
        player: {
          ...s.player,
          current_track: s.player.current_track ? { ...s.player.current_track, favorite } : null
        }
      }))
    }
    set((s) => ({
      queue: s.queue
        ? {
            ...s.queue,
            tracks: s.queue.tracks.map((t) => (ids.has(t.id) ? { ...t, favorite } : t))
          }
        : s.queue
    }))
    set((s) => ({
      searchResults: s.searchResults
        ? {
            ...s.searchResults,
            tracks: s.searchResults.tracks.map((t) => (ids.has(t.id) ? { ...t, favorite } : t))
          }
        : s.searchResults
    }))
    set((s) => ({
      library: {
        ...s.library,
        tracks: s.library.tracks.map((t) => (ids.has(t.id) ? { ...t, favorite } : t)),
        playlistTracks: s.library.playlistTracks.map((t) =>
          ids.has(t.id) ? { ...t, favorite } : t
        )
      }
    }))
  },

  patchTrackTitle: async (trackId, title, overwrite = false) => {
    const result = await api.patchTrackTags(trackId, title, overwrite)
    if ('collision' in result) return result
    if ('deferred' in result) {
      set((s) => ({ deferredOps: { ...s.deferredOps, [trackId]: result.op_id } }))
      return null
    }
    await get().refreshOpenAlbum()
    void get().loadQueue()
    return null
  },

  patchTrackDisplay: async (trackId, fields) => {
    const updated = await api.patchTrackDisplay(trackId, fields)
    // Update the track in the open track list without reloading the whole library.
    set((s) => ({
      library: {
        ...s.library,
        tracks: s.library.tracks.map((t) => (t.id === trackId ? updated : t))
      }
    }))
    void get().loadQueue()
  },

  patchTrackArtist: async (trackId, artist) => {
    const result = await api.patchTrackArtist(trackId, artist)
    if ('deferred' in result) {
      // DB already updated server-side; only the file write is pending.
      set((s) => ({ deferredOps: { ...s.deferredOps, [trackId]: result.op_id } }))
      await get().refreshOpenAlbum()
    } else {
      set((s) => ({
        library: {
          ...s.library,
          tracks: s.library.tracks.map((t) => (t.id === trackId ? result : t))
        }
      }))
    }
    void get().loadQueue()
  },

  clearDeferredOp: (trackId) =>
    set((s) => {
      // eslint-disable-next-line @typescript-eslint/no-unused-vars
      const { [trackId]: _removed, ...rest } = s.deferredOps
      return { deferredOps: rest }
    }),

  setAlbumRenameProgress: (progress) => set({ albumRenameProgress: progress }),

  patchAlbumTags: async (albumArtist, album, opts) => {
    let result: Awaited<ReturnType<typeof api.patchAlbumTags>>
    try {
      result = await api.patchAlbumTags(albumArtist, album, opts)
    } catch (err) {
      set({ albumRenameProgress: null })
      throw err
    }
    if ('collision' in result) return result
    if (result.failed.length > 0) {
      console.error('[kamp] album rename: tag write failed for', result.failed)
    }
    if (result.deferred.length > 0) {
      set((s) => {
        const updated = { ...s.deferredOps }
        for (const d of result.deferred) updated[d.track_id] = d.op_id
        return { deferredOps: updated }
      })
    }
    // Clear progress, reload library so sidebar and album card reflect new names.
    set({ albumRenameProgress: null })
    await get().loadLibrary()
    // Refresh the queue so any queued tracks show the updated artist/album name.
    void get().loadQueue()
    // Re-select the open album under its new identity so the track list refreshes.
    const newArtist = opts.album_artist ?? albumArtist
    const newAlbum = opts.album ?? album
    const updatedAlbum = get().library.albums.find(
      (a) => a.album_artist === newArtist && a.album === newAlbum
    )
    if (updatedAlbum) {
      set((s) => ({ library: { ...s.library, selectedAlbum: updatedAlbum } }))
      await get().loadTracks(newArtist, newAlbum)
    }
    return null
  },

  patchAlbumDisplay: async (albumArtist, album, displayAlbum, displayAlbumArtist) => {
    const updated = await api.patchAlbumDisplay(
      albumArtist,
      album,
      displayAlbum,
      displayAlbumArtist
    )
    // Update the album in the library list and selectedAlbum without a full reload.
    set((s) => {
      const albums = s.library.albums.map((a) =>
        a.album_artist === albumArtist && a.album === album ? { ...a, ...updated } : a
      )
      const selectedAlbum =
        s.library.selectedAlbum?.album_artist === albumArtist &&
        s.library.selectedAlbum?.album === album
          ? { ...s.library.selectedAlbum, ...updated }
          : s.library.selectedAlbum
      return { library: { ...s.library, albums, selectedAlbum } }
    })
  },

  patchAlbumMeta: async (albumArtist, album, opts) => {
    const result = await api.patchAlbumMeta(albumArtist, album, opts)
    // Refresh the open track list so genre/label/year values update in the panel.
    const { library } = get()
    if (
      library.selectedAlbum?.album_artist === albumArtist &&
      library.selectedAlbum?.album === album
    ) {
      set((s) => ({
        library: { ...s.library, tracks: result.tracks }
      }))
    }
  },

  setAlbumFavorite: async (albumArtist, album, favorite) => {
    await api.setAlbumFavorite(albumArtist, album, favorite)
    const patchAlbum = (a: api.Album): api.Album =>
      a.album_artist === albumArtist && a.album === album ? { ...a, favorite } : a
    set((s) => ({
      library: {
        ...s.library,
        albums: s.library.albums.map(patchAlbum),
        selectedAlbum:
          s.library.selectedAlbum?.album_artist === albumArtist &&
          s.library.selectedAlbum?.album === album
            ? { ...s.library.selectedAlbum, favorite }
            : s.library.selectedAlbum
      },
      searchResults: s.searchResults
        ? { ...s.searchResults, albums: s.searchResults.albums.map(patchAlbum) }
        : s.searchResults
    }))
  },

  setLibraryPath: async (path) => {
    await api.setLibraryPath(path)
    set({ configuredLibraryPath: path })
  },

  setWatchFolderPath: async (path) => {
    await api.patchConfig('paths.watch_folder', path)
    set((s) => ({
      configValues: s.configValues
        ? { ...s.configValues, 'paths.watch_folder': path }
        : s.configValues
    }))
  },

  loadConfig: async () => {
    try {
      const configValues = await api.getConfig()
      set({
        configValues,
        configuredLibraryPath: (configValues['paths.library'] as string | null) ?? null
      })
    } catch {
      // Best-effort — preferences dialog will show empty fields.
    }
  },

  setConfigValue: async (key, value) => {
    await api.patchConfig(key, value)
    // Coerce the optimistic cache to the type the server would return (booleans
    // and numbers), matching the type loadConfig() populated. Storing the raw
    // string corrupts a bool key — "false" is truthy, so a disabled toggle
    // re-renders as ON when the dialog reopens (loadConfig only runs when the
    // cache is null). Preserve the existing value's type as the source of truth.
    set((s) => {
      if (!s.configValues) return s
      const prev = s.configValues[key as keyof typeof s.configValues]
      const coerced: string | boolean | number =
        typeof prev === 'boolean'
          ? value === 'true'
          : typeof prev === 'number'
            ? Number(value)
            : value
      return { configValues: { ...s.configValues, [key]: coerced } }
    })
  },

  openPrefs: (tab) => set({ prefsOpen: true, prefsInitialTab: tab ?? 'about' }),
  closePrefs: () => set({ prefsOpen: false }),
  setUpdateAvailable: (data) => set({ updateAvailable: data }),

  scanLibrary: async () => {
    set({ scanStatus: 'scanning', scanError: null, scanProgress: null })

    // Poll the server for progress at ~2 Hz while the scan runs.
    const pollInterval = setInterval(async () => {
      try {
        const progress = await api.getScanProgress()
        set({ scanProgress: progress })
      } catch {
        // Ignore transient poll errors — the scan result is what matters.
      }
    }, 500)

    try {
      const result = await api.scanLibrary()
      set({ scanStatus: 'done', lastScanResult: result, scanProgress: null })
      await get().loadLibrary()
    } catch (err) {
      const msg =
        err instanceof Error && err.message.includes('503')
          ? 'Library path not configured. Use the "Choose Library Folder" button.'
          : 'Scan failed. Check the server logs for details.'
      set({ scanStatus: 'error', scanError: msg, scanProgress: null })
    } finally {
      clearInterval(pollInterval)
    }
  },

  // KAMP-591: library-wide genre backfill. The daemon owns the long-running task;
  // the UI kicks it off and polls the GET progress endpoint (~1 Hz) while it runs.
  // Polling — not the websocket — mirrors scanLibrary and keeps the progress
  // read self-contained: it only matters while the preferences dialog is open.
  startGenreBackfill: async () => {
    set({
      genreBackfill: { active: true, done: 0, total: 0, state: 'running' }
    })
    try {
      await api.startGenreBackfill()
    } catch {
      set({ genreBackfill: { active: false, done: 0, total: 0, state: 'error' } })
      return
    }
    void get().refreshGenreBackfill()
  },

  cancelGenreBackfill: async () => {
    try {
      await api.cancelGenreBackfill()
    } catch {
      // best-effort — the poll will reflect the true state
    }
  },

  // One-shot fetch of the current backfill progress. Cadence is owned by the
  // caller (PreferencesDialog polls while open + active) so no interval outlives
  // the dialog — a multi-hour run shouldn't poll forever after prefs is closed.
  refreshGenreBackfill: async () => {
    try {
      set({ genreBackfill: await api.getGenreBackfillProgress() })
    } catch {
      // transient — leave the last known state in place
    }
  }
}))
