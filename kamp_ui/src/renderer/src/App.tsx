import React, { useCallback, useEffect, useLayoutEffect, useRef, useState } from 'react'
import { useStore } from './store'
import { connectStateStream } from './api/client'
import { CollectionPanel } from './components/CollectionPanel'
import { PanelToggleTabs } from './components/PanelToggleTabs'
import { BaseKampView } from './components/BaseKampView'
import { ExtensionPanel } from './components/ExtensionPanel'
import { LibraryView } from './components/LibraryView'
import { PlaylistsView } from './components/PlaylistsView'
import { NowPlayingView } from './components/NowPlayingView'
import { DownloadsView } from './components/DownloadsView'
import { CrateView } from './components/CrateView'
import { WishlistView } from './components/WishlistView'
import { NeedsReviewView } from './components/NeedsReviewView'
import { AdvancedLeave } from './components/AdvancedLeave'
import { ReviewConfirm } from './components/ReviewConfirm'
import { ReviewToast } from './components/ReviewToast'
import { PreferencesDialog } from './components/PreferencesDialog'
import { QueuePanel } from './components/QueuePanel'
import { BandcampButton } from './components/BandcampButton'
import { GlobalDownloadBar } from './components/GlobalDownloadBar'
import { PipelineIndicator } from './components/PipelineIndicator'
import { SearchBar } from './components/SearchBar'
import { SearchView } from './components/SearchView'
import { OnboardingScreen } from './components/OnboardingScreen'
import { SplashScreen } from './components/SplashScreen'
import { TransportBar } from './components/TransportBar'
import { SandboxedExtensionLoader } from './components/SandboxedExtensionLoader'
import { StreamingLimitNudge } from './components/StreamingLimitNudge'
import { ExtensionPermissionPrompt } from './components/ExtensionPermissionPrompt'
import { UpdateBanner } from './components/UpdateBanner'
import { KeyboardShortcutsOverlay } from './components/KeyboardShortcutsOverlay'
import { StyleRail } from './components/StyleRail'
import { DownloadArrowIcon } from './components/TransportIcons'
import { useDiagnosticsProbe } from './components/useDiagnosticsProbe'
import { useGLDevHooks } from './components/nowplaying/webgl/devHooks'
import { useTooltip } from './hooks/useTooltip'
import { TOOLTIPS } from './tooltipStrings'
import { registerBuiltInPanel, usePanelLayout } from './hooks/usePanelLayout'
import { useExtensionState } from './hooks/useExtensionState'
import type { UnifiedPanel } from './hooks/usePanelLayout'
import type { ExtensionInfo } from '../../shared/kampAPI'
import type { ActiveView } from './api/client'
import { badgeText } from '../../shared/reviewView'

// Top-level views that need a Bandcamp account: panel id → active view. With no
// account there is nothing in them, so their tabs leave the strip and the
// Ctrl+Tab ring, and a persisted one falls back to Library (KAMP-650, KAMP-807).
// One table, so a second gated view can't get a different rule than the first.
const BANDCAMP_PANEL_VIEWS: ReadonlyMap<string, ActiveView> = new Map([
  ['kamp.crate', 'crate'],
  ['kamp.wishlist', 'wishlist']
])
const BANDCAMP_VIEWS: ReadonlySet<ActiveView> = new Set(BANDCAMP_PANEL_VIEWS.values())

// How focus was last established: by a click, or by Tab (KAMP-598/685).
//
// Published on the document root so CSS can decide whether a ring paints, rather
// than JavaScript trying to prevent one. That is the whole fix: the previous
// mechanism blurred the focused element inside App's global keydown handler, and
// a keydown handler is reachable — CrateView stops propagation on all seven keys
// it owns, so the blur never ran and the ring appeared. ANY view that claims its
// own keys opted itself out. An attribute cannot be opted out of.
//
// Tracked rather than read off :focus-visible at keydown time, which stays true:
// Chromium promotes the element to :focus-visible while processing the keydown,
// *before* any handler runs, so reading it there always says yes.
//
// Only Tab returns it to 'key', and that is deliberate rather than an omission.
// It is what makes "click a record, then press ," show no ring while "Tab to it"
// does — the question is how focus GOT here, not which device is being used now.
type FocusModality = 'mouse' | 'key'

function setFocusModality(modality: FocusModality): void {
  document.documentElement.dataset.focusModality = modality
}

// ---------------------------------------------------------------------------
// Register built-in panels before the component mounts.
// Each call is idempotent — safe across HMR and React StrictMode re-runs.
// ---------------------------------------------------------------------------
registerBuiltInPanel({
  id: 'kamp.base-kamp',
  title: 'Base Kamp',
  defaultSlot: 'main',
  compatibleSlots: ['main'],
  component: BaseKampView
})
registerBuiltInPanel({
  id: 'kamp.library',
  title: 'Library',
  defaultSlot: 'main',
  compatibleSlots: ['main'],
  component: LibraryView
})
// KAMP-846: right after Library, whose albums it is about. Always listed, even
// with nothing to review; the tab's badge says how many are waiting.
registerBuiltInPanel({
  id: 'kamp.review',
  title: 'Needs Review',
  defaultSlot: 'main',
  compatibleSlots: ['main'],
  component: NeedsReviewView
})
// KAMP-795: registered between Library and Now Playing, which is where it
// shows, both on a fresh install and in an existing saved layout
// (placeNewPanel follows registration order).
registerBuiltInPanel({
  id: 'kamp.playlists',
  title: 'Playlists',
  defaultSlot: 'main',
  compatibleSlots: ['main'],
  component: PlaylistsView
})
registerBuiltInPanel({
  id: 'kamp.now-playing',
  title: 'Now Playing',
  defaultSlot: 'main',
  compatibleSlots: ['main'],
  component: NowPlayingView
})
registerBuiltInPanel({
  id: 'kamp.downloads',
  title: 'Downloads',
  defaultSlot: 'main',
  compatibleSlots: ['main'],
  component: DownloadsView
})
registerBuiltInPanel({
  id: 'kamp.crate',
  // User-facing name (KAMP-643); `discovery` stays the code/API namespace.
  title: 'Crate',
  defaultSlot: 'main',
  compatibleSlots: ['main'],
  component: CrateView
})
// KAMP-807: registered right after Crate, which feeds it, so placeNewPanel
// puts it there in an existing saved layout as well as on a fresh install.
registerBuiltInPanel({
  id: 'kamp.wishlist',
  title: 'Wishlist',
  defaultSlot: 'main',
  compatibleSlots: ['main'],
  component: WishlistView
})
registerBuiltInPanel({
  id: 'kamp.collection',
  title: 'Collection',
  defaultSlot: 'left',
  // KAMP-612: Collection is fixed to the left slot; slots no longer swap.
  compatibleSlots: ['left'],
  component: CollectionPanel
})
registerBuiltInPanel({
  id: 'kamp.queue',
  title: 'Queue',
  defaultSlot: 'right',
  // KAMP-612: Queue is fixed to the right slot; slots no longer swap.
  compatibleSlots: ['right'],
  component: QueuePanel
})
registerBuiltInPanel({
  id: 'kamp.transport',
  title: 'Transport',
  defaultSlot: 'bottom',
  compatibleSlots: ['bottom'],
  component: TransportBar
})

// ---------------------------------------------------------------------------
// SlotPanel: renders a single panel regardless of whether it is a built-in
// React component or an extension DOM renderer.
// ---------------------------------------------------------------------------
function SlotPanel({ panel }: { panel: UnifiedPanel }): React.JSX.Element {
  if (panel.kind === 'builtin') {
    return <panel.component />
  }
  return <ExtensionPanel panel={panel} />
}

export default function App(): React.JSX.Element {
  // KAMP-716: no-op unless the app was started with KAMP_DIAGNOSTICS set.
  useDiagnosticsProbe()
  // KAMP-780: window.__kampGL, same gate.
  useGLDevHooks()

  const loadLibrary = useStore((s) => s.loadLibrary)
  const refreshOpenAlbum = useStore((s) => s.refreshOpenAlbum)
  const setAlbumRenameProgress = useStore((s) => s.setAlbumRenameProgress)
  const clearDeferredOp = useStore((s) => s.clearDeferredOp)
  const loadUiState = useStore((s) => s.loadUiState)
  const loadConfig = useStore((s) => s.loadConfig)
  const applyServerState = useStore((s) => s.applyServerState)
  const setServerStatus = useStore((s) => s.setServerStatus)
  const setAudioLevel = useStore((s) => s.setAudioLevel)
  const bumpLastPlayedVersion = useStore((s) => s.bumpLastPlayedVersion)
  const bumpMagicPlaylistVersion = useStore((s) => s.bumpMagicPlaylistVersion)
  const serverStatus = useStore((s) => s.serverStatus)
  const flashToast = useStore((s) => s.flashToast)
  const flashToastTone = useStore((s) => s.flashToastTone)
  const configuredLibraryPath = useStore((s) => s.configuredLibraryPath)
  const activeView = useStore((s) => s.activeView)
  const setActiveView = useStore((s) => s.setActiveView)
  // KAMP-650/807: gates the Bandcamp views (BANDCAMP_PANEL_VIEWS). Null until
  // loadConfig() resolves — see the ringPanels filter and the force-switch
  // effect below, both of which have to distinguish "not loaded yet" from
  // "disconnected".
  const configValues = useStore((s) => s.configValues)
  const bandcampConnected = configValues?.['bandcamp.connected'] ?? false
  // The keyboard's transport keys go to the daemon undecided (KAMP-736) — see
  // the handler below. Deliberately NOT togglePlayPause/next/prev, which assume
  // the main player is the subject and belong to the transport bar's buttons.
  const pressTransport = useStore((s) => s.pressTransport)
  const searchQuery = useStore((s) => s.searchQuery)
  const setSearchQuery = useStore((s) => s.setSearchQuery)
  const openReviews = useStore((s) => s.reviews.openCount)
  const loadQueue = useStore((s) => s.loadQueue)
  const queueVisible = useStore((s) => s.queueVisible)
  const toggleQueuePanel = useStore((s) => s.toggleQueuePanel)
  const collectionPanelVisible = useStore((s) => s.collectionPanelVisible)
  const toggleCollectionPanel = useStore((s) => s.toggleCollectionPanel)
  const openPrefs = useStore((s) => s.openPrefs)
  const toggleStyleRail = useStore((s) => s.toggleStyleRail)
  const selectArtist = useStore((s) => s.selectArtist)
  const setUpdateAvailable = useStore((s) => s.setUpdateAvailable)

  const layout = usePanelLayout()
  const extState = useExtensionState()

  // Active extension panel id, or null when a built-in view is showing.
  const [showShortcuts, setShowShortcuts] = useState(false)
  const [activeExtPanel, setActiveExtPanel] = useState<string | null>(null)
  const tooltip = useTooltip()
  // All discovered extensions (used by PreferencesDialog for the Extensions tab).
  const [allExtensions, setAllExtensions] = useState<ExtensionInfo[]>([])
  // Phase 2 (community) extensions approved and ready to render in sandboxed iframes.
  const [phase2Extensions, setPhase2Extensions] = useState<ExtensionInfo[]>([])
  // Queue of Phase 2 extensions awaiting permission approval — shown one at a time.
  const [permissionQueue, setPermissionQueue] = useState<ExtensionInfo[]>([])
  // Incrementing counter — bump to re-run extension discovery after install/uninstall.
  const [extensionGeneration, setExtensionGeneration] = useState(0)

  const searchBarRef = useRef<HTMLInputElement>(null)
  const mainContentRef = useRef<HTMLElement>(null)

  // Latest-ref to the view-cycle handler (KAMP-560). The IPC subscription below is
  // registered once, but `cycleView` closes over the current panel list / active
  // view, so it is reassigned each render (after activateMain is defined). The
  // no-op default covers renders that early-return before cycleView exists (e.g.
  // server disconnected); it self-heals once a full render assigns the real one.
  const cycleViewRef = useRef<(direction: 'next' | 'prev') => void>(() => {})

  // Per-view scroll positions — kept current by a scroll listener so we never
  // read a browser-clamped value when the outgoing view's content was taller.
  // Key: active main panel id (built-in view name or extension panel id).
  const viewScrollRef = useRef<Partial<Record<string, number>>>({})

  // Onboarding: required when no library path is configured.
  // Determined once (after the splash clears) so the check is stable.
  const [onboardingRequired, setOnboardingRequired] = useState<boolean | null>(null)
  const [onboardingComplete, setOnboardingComplete] = useState(false)
  const [onboardingTitle, setOnboardingTitle] = useState('Welcome to Kamp')
  const handleOnboardingComplete = useCallback(() => setOnboardingComplete(true), [])

  // Splash: shown while reconnecting, then lingers 1s after connect so the
  // library fetch completes before the app is revealed, then fades out.
  const [splashHiding, setSplashHiding] = useState(false)
  const [splashGone, setSplashGone] = useState(false)
  const splashLingerRef = useRef<ReturnType<typeof setTimeout> | undefined>(undefined)
  const splashFadeRef = useRef<ReturnType<typeof setTimeout> | undefined>(undefined)
  useEffect(() => {
    if (serverStatus !== 'reconnecting') {
      splashLingerRef.current = setTimeout(() => {
        setSplashHiding(true)
        splashFadeRef.current = setTimeout(() => setSplashGone(true), 500)
      }, 1000)
    } else {
      // Reset a mid-fade splash so it stays fully visible while retrying.
      // No-op if splashGone is already true (splash is not in the DOM).
      // eslint-disable-next-line react-hooks/set-state-in-effect
      setSplashHiding(false)
    }
    return () => {
      clearTimeout(splashLingerRef.current)
      clearTimeout(splashFadeRef.current)
    }
  }, [serverStatus])

  // In packaged mode, show a slow-start hint on the splash after 60s of reconnecting
  // so users understand a first-launch antivirus scan is the cause of the delay.
  const [slowStart, setSlowStart] = useState(false)
  const slowStartTimerRef = useRef<ReturnType<typeof setTimeout> | undefined>(undefined)
  useEffect(() => {
    if (serverStatus === 'reconnecting' && window.api.isPackaged) {
      slowStartTimerRef.current = setTimeout(() => setSlowStart(true), 60_000)
    } else {
      clearTimeout(slowStartTimerRef.current)
      // eslint-disable-next-line react-hooks/set-state-in-effect
      setSlowStart(false)
    }
    return () => clearTimeout(slowStartTimerRef.current)
  }, [serverStatus])

  // Subscribe to update notifications pushed from the main process.
  useEffect(
    () => window.api.onUpdateAvailable((data) => setUpdateAvailable(data)),
    [setUpdateAvailable]
  )

  // Determine onboarding requirement once the splash clears (by which time
  // loadConfig has had ~1.5s to complete and configuredLibraryPath is stable).
  // Keyed off library path rather than album count: a returning user with an
  // empty library should not see onboarding again.
  useEffect(() => {
    if (splashGone && onboardingRequired === null) {
      // eslint-disable-next-line react-hooks/set-state-in-effect
      setOnboardingRequired(configuredLibraryPath === null)
    }
  }, [splashGone, configuredLibraryPath, onboardingRequired])

  useEffect(() => {
    loadUiState().then(() => loadLibrary())
    void loadConfig()

    let attempts = 0
    // In packaged mode the daemon is always auto-started; a long startup means
    // Defender is scanning (first launch), not that the server is permanently down.
    // Never give up in packaged mode — retry indefinitely at the 30s cap.
    const MAX_ATTEMPTS = window.api.isPackaged ? Infinity : 8

    // KAMP-684: the stream's lifecycle needs three handles, not one. `dispose`
    // so a reconnect can shut the previous stream's 250ms ping interval down
    // (it used to be dropped on the floor, leaking one timer per reconnect for
    // the life of the process); `retryId` so a pending retry can be cancelled;
    // `torn` so nothing reconnects after the effect has been cleaned up.
    let dispose: (() => void) | null = null
    let retryId: ReturnType<typeof setTimeout> | undefined
    let torn = false

    // KAMP-730: a library.changed costs six fetches (loadLibrary is four,
    // plus the queue, plus refreshOpenAlbum when an album is open). Bursty
    // producers — a stream sync, the startup deferred-op drain, the download
    // worker — used to pay that per item.
    //
    // Leading edge plus trailing, NOT trailing-only: a single change is the
    // common case and must still refresh at once, or every tag edit feels
    // laggy. A burst reloads once at the start and once at the end, so new
    // albums still appear progressively while the middle is dropped.
    const LIBRARY_RELOAD_WINDOW_MS = 300
    let libraryReloadAt = 0
    let libraryReloadTrailing: ReturnType<typeof setTimeout> | undefined

    const reloadLibrary = (): void => {
      libraryReloadAt = Date.now()
      void loadLibrary().then(() => refreshOpenAlbum())
      void loadQueue()
      void useStore.getState().refreshReviews() // KAMP-846
    }

    const onLibraryChanged = (): void => {
      if (torn) return
      const since = Date.now() - libraryReloadAt
      if (since >= LIBRARY_RELOAD_WINDOW_MS) {
        reloadLibrary()
        return
      }
      // Inside the window: coalesce into a single trailing reload so the
      // final state is never the one that got dropped.
      if (libraryReloadTrailing !== undefined) return
      libraryReloadTrailing = setTimeout(() => {
        libraryReloadTrailing = undefined
        if (!torn) reloadLibrary()
      }, LIBRARY_RELOAD_WINDOW_MS - since)
    }

    const connect = (): void => {
      if (torn) return
      // The previous socket is already closed — this is here for its interval.
      dispose?.()
      dispose = connectStateStream({
        onState: applyServerState,
        onClose: () => {
          if (torn) return
          attempts++
          if (attempts >= MAX_ATTEMPTS) {
            setServerStatus('disconnected')
          } else {
            setServerStatus('reconnecting')
            const delay = Math.min(1000 * 2 ** (attempts - 1), 30000)
            retryId = setTimeout(connect, delay)
          }
        },
        onOpen: () => {
          attempts = 0
          setServerStatus('connected')
          void loadUiState().then(() => loadLibrary())
          void loadQueue()
          void loadConfig()
          void useStore.getState().loadDownloads() // KAMP-568: seed Downloads view
          void useStore.getState().loadCrate() // KAMP-650: seed the Crate
          void useStore.getState().loadPreview() // KAMP-651: seed the preview
          void useStore.getState().loadWishlist() // KAMP-807: seed the Wishlist
          void useStore.getState().refreshReviews() // KAMP-846: seed the badge
          // Reconcile pip state in case deferred_op.completed was missed
          // while the WS was disconnected.
          void useStore.getState().loadDeferredOps()
        },
        onLibraryChanged,
        onAlbumRenameProgress: (done, total) => {
          setAlbumRenameProgress(total === done ? null : { done, total })
        },
        onDeferredOpCompleted: (trackId) => {
          clearDeferredOp(trackId)
          void refreshOpenAlbum()
        },
        onAudioLevel: setAudioLevel,
        onTrackChanged: bumpLastPlayedVersion,
        onAlbumDownload: (saleItemId, state, progress) => {
          if (state === 'queued') {
            useStore.getState().clearAlbumDownloading(saleItemId)
            useStore.getState().markAlbumQueued(saleItemId)
          } else if (state === 'downloading') {
            useStore.getState().clearAlbumQueued(saleItemId)
            useStore.getState().markAlbumDownloading(saleItemId)
            // KAMP-436: numeric percent drives the bottom-up art reveal; its
            // absence leaves the card on the indeterminate pulse.
            if (typeof progress === 'number') {
              useStore.getState().setAlbumProgress(saleItemId, progress)
            }
          } else {
            useStore.getState().clearAlbumQueued(saleItemId)
            useStore.getState().clearAlbumDownloading(saleItemId)
            if (state === 'done' || state === 'removed') {
              void useStore.getState().loadLibrary()
              void useStore.getState().refreshOpenAlbum()
            } else if (state === 'error' || state === 'failed') {
              // KAMP-571: surface a failure toast. The queue worker emits 'failed'
              // (e.g. after exhausting 429 back-off retries); the direct download
              // path emits 'error'. The status event can beat the queue snapshot
              // that flips the item to 'failed', so the name/reason lookup is
              // best-effort with a generic fallback.
              const item = useStore
                .getState()
                .downloadQueue.find((i) => i.provider_item_id === saleItemId)
              const name = item?.album_name || 'an album'
              const reason = item?.error_text ? `: ${item.error_text}` : ''
              useStore.getState().showFlashToast(`Download failed — ${name}${reason}`, 'error')
            }
          }
        },
        onMagicPlaylistUpdated: (id) => {
          const { selectedPlaylist } = useStore.getState().library
          if (selectedPlaylist?.id === id) {
            void useStore.getState().loadPlaylistTracks(id)
          }
          bumpMagicPlaylistVersion()
        },
        onAlbumPipelineStage: (saleItemId, stage, committed) => {
          // KAMP-562: per-album pipeline stage → tagging badge. Non-download
          // drops carry no sale_item_id, so there's no card to decorate.
          if (saleItemId == null) return
          if (stage !== '') {
            useStore.getState().markAlbumTagging(saleItemId)
          } else if (!committed) {
            // Quarantine/error: no rescan will flip the album to local, so clear
            // the badge now (reverting to the normal remote badge, no flicker).
            // On success (committed) we hold — the badge unmounts on its own when
            // the rescan flips isRemote, avoiding a flash to the plain badge.
            useStore.getState().clearAlbumTagging(saleItemId)
          }
        },
        // KAMP-568: full download-queue snapshot → Downloads-view store slice.
        // pausedUntil (KAMP-639) rides along so a rate-limit wait is visible
        // rather than looking like a stalled queue.
        onDownloadQueue: (items, pausedUntil) => {
          useStore.getState().setDownloadQueue(items, pausedUntil)
        },
        // KAMP-650: full crate snapshot → the Crate store slice. Fires once per
        // placed record during a build, so the rail fills in as it is dug.
        onDiscoveryCrate: (snapshot) => {
          useStore.getState().setCrate(snapshot)
        },
        // KAMP-651: preview transport state. Daemon-owned, so a reconnect
        // carries whatever is already playing rather than starting from idle.
        onDiscoveryPreview: (state) => {
          useStore.getState().setPreview(state)
        },
        // KAMP-654: crate picks the user bought, found by a collection sync.
        onDiscoveryPurchased: (items) => {
          useStore.getState().celebrateCratePurchases(items)
        },
        // KAMP-807: the whole wishlist, after a walk, a sync or a Crate write.
        onWishlist: (snapshot) => {
          useStore.getState().setWishlist(snapshot)
        }
      })
    }

    connect()
    return () => {
      torn = true
      clearTimeout(retryId)
      // KAMP-730: the coalescing timer is a third handle to tear down, or a
      // pending trailing reload fires into an unmounted tree.
      clearTimeout(libraryReloadTrailing)
      dispose?.()
      dispose = null
    }
  }, []) // eslint-disable-line react-hooks/exhaustive-deps

  // Modality tracking, and BOTH listeners are capture-phase on window for the
  // same reason (KAMP-685): capture on window is the outermost point in the
  // propagation path, so nothing downstream can stopPropagation its way out of
  // being tracked. The old Tab reset was bubble-phase and sat inside the
  // shortcut handler, which is exactly how the Crate escaped it.
  //
  // Capture also fixes a second bug for free. KeyboardShortcutsOverlay is a
  // capture-phase *document* listener that swallows every key including Tab, so
  // modality could not reset while it was open: open the overlay after clicking
  // anything, Tab to its close button, and there was no ring to follow.
  useEffect(() => {
    const onPointerDown = (): void => setFocusModality('mouse')
    const onKeyDownCapture = (e: KeyboardEvent): void => {
      // Tab is the only key that MOVES focus, so it is the only one that makes
      // the focus it lands on keyboard-driven. Every other key is operating
      // whatever the mouse already chose.
      if (e.key === 'Tab') setFocusModality('key')
    }
    window.addEventListener('pointerdown', onPointerDown, true)
    window.addEventListener('keydown', onKeyDownCapture, true)
    return () => {
      window.removeEventListener('pointerdown', onPointerDown, true)
      window.removeEventListener('keydown', onKeyDownCapture, true)
    }
  }, [])

  // Global keyboard shortcuts
  useEffect(() => {
    function onKeyDown(e: KeyboardEvent): void {
      if (e.key === 'k' && (e.metaKey || e.ctrlKey)) {
        e.preventDefault()
        searchBarRef.current?.focus()
        searchBarRef.current?.select()
        return
      }

      if (e.key === ',' && (e.metaKey || e.ctrlKey)) {
        e.preventDefault()
        openPrefs()
        return
      }

      if (e.key === 'Escape' && searchQuery) {
        void setSearchQuery('')
        searchBarRef.current?.blur()
        return
      }

      // Tab is handled by the capture listener above, which tracks modality.
      // Nothing to do here but stay out of its way.
      if (e.key === 'Tab') return

      // SELECT joins INPUT and TEXTAREA (KAMP-685). A focused <select> type-aheads
      // on a printable key, so `q` and `c` would jump its options AND fire the
      // shortcut — neither of which is preventDefaulted below. The blur that used
      // to sit here masked that for mouse users by dropping focus first; it never
      // covered a keyboard user who tabbed to the select, and it is gone now.
      const tag = (e.target as HTMLElement).tagName
      if (tag === 'INPUT' || tag === 'TEXTAREA' || tag === 'SELECT') return

      // No blur here any more (KAMP-685). It was the KAMP-598 ring suppression,
      // and it had two faults: any view stopping propagation never reached it, and
      // it dumped focus to document.body on every shortcut — which loses a screen
      // reader user's place in the document. Modality is published on the root
      // element instead and the ring is decided in CSS, so focus can stay put.
      switch (e.key) {
        case '?':
          setShowShortcuts((prev) => !prev)
          break
        // These three name no transport, so the daemon resolves which player
        // they mean (KAMP-736). They used to assume the main player: with a
        // Crate preview playing and the queue idle, Space sent `resume` and
        // started your own music underneath the record you were listening to,
        // and the arrows skipped the queue while parking the preview.
        //
        // Inside the Crate view none of this is reached — CrateView stops
        // propagation on all of them, and Space there is that view's primary
        // action (KAMP-651).
        case ' ':
          e.preventDefault()
          void pressTransport('toggle')
          break
        case 'ArrowRight':
          e.preventDefault()
          void pressTransport('next')
          break
        case 'ArrowLeft':
          e.preventDefault()
          void pressTransport('prev')
          break
        case 'q':
        case 'Q':
          // Don't intercept Cmd+Q (macOS quit) or Ctrl+Q.
          if (e.metaKey || e.ctrlKey) break
          toggleQueuePanel()
          break
        case 'c':
        case 'C':
          // Collection panel is only relevant in Library.
          if (activeView === 'library') toggleCollectionPanel()
          break
      }
    }
    window.addEventListener('keydown', onKeyDown)
    return () => window.removeEventListener('keydown', onKeyDown)
  }, [
    pressTransport,
    setActiveView,
    activeView,
    searchQuery,
    setSearchQuery,
    toggleQueuePanel,
    toggleCollectionPanel,
    openPrefs
  ])

  useEffect(() => {
    if (!window.api.onOpenPreferences) return
    const cleanup = window.api.onOpenPreferences(openPrefs)
    return cleanup
  }, [openPrefs])

  // Subscribe once to view-cycle events forwarded from the main process; dispatch
  // through the latest-ref so we always run against the current panel list.
  useEffect(() => {
    if (!window.api.onCycleView) return
    return window.api.onCycleView((direction) => cycleViewRef.current(direction))
  }, [])

  // KAMP-650/807: leave a Bandcamp view if Bandcamp gets disconnected while you
  // are in it. Its tab is filtered out of ringPanels when disconnected, and
  // cycleView early-returns when the current view is not a ring member, so
  // without this Ctrl+Tab goes dead. Gated on configValues being loaded: it is
  // null until loadConfig() resolves and `?? false` reads that as disconnected,
  // so an ungated switch would bounce a connected user out on every launch —
  // ui.active_view is persisted, so relaunching into it is normal.
  useEffect(() => {
    if (configValues === null) return
    if (BANDCAMP_VIEWS.has(activeView) && !bandcampConnected) void setActiveView('library')
  }, [configValues, bandcampConnected, activeView, setActiveView])

  // KAMP-807: an account change empties the wishlist. The daemon drops the old
  // account's rows on login and logout without publishing, so without this the
  // view would keep showing the previous account's wishlist until a reload.
  // Skips the first load (null → loaded), which the on-connect seed covers.
  const lastBandcampConnected = useRef<boolean | null>(null)
  useEffect(() => {
    if (configValues === null) return
    const previous = lastBandcampConnected.current
    lastBandcampConnected.current = bandcampConnected
    if (previous === null || previous === bandcampConnected) return
    useStore.getState().resetWishlist()
    if (bandcampConnected) void useStore.getState().loadWishlist()
  }, [configValues, bandcampConnected])

  // Discover and load frontend extensions.
  // extState.disabledIds is captured at mount; re-runs if the disabled set changes
  // so that newly-enabled extensions are loaded immediately.
  const {
    disabledIds,
    approvedIds,
    deniedIds,
    approve,
    deny,
    resetDenied,
    getSettingValue,
    setSettingValue
  } = extState
  useEffect(() => {
    async function loadExtensions(): Promise<void> {
      try {
        const extensions = await window.KampAPI.extensions.getAll()
        setAllExtensions(extensions)

        const phase2Approved: ExtensionInfo[] = []
        const phase2Pending: ExtensionInfo[] = []

        for (const ext of extensions) {
          // Skip extensions the user has explicitly disabled.
          if (disabledIds.has(ext.id)) continue

          if (ext.phase === 2) {
            // Phase 2 (community): route through permission approval.
            if (approvedIds.has(ext.id)) {
              phase2Approved.push(ext)
            } else if (!deniedIds.has(ext.id)) {
              // Not yet decided — queue for the permission prompt.
              phase2Pending.push(ext)
            }
            // denied extensions are silently skipped.
            continue
          }

          // Phase 1: on the allow-list; pass a permission-scoped KampAPI.
          // Each SDK namespace is only present when the extension declared the
          // corresponding permission — undeclared capabilities are simply absent.
          const pset = new Set(ext.permissions)
          const scopedAPI = {
            panels: window.KampAPI.panels,
            extensions: window.KampAPI.extensions,
            ...(pset.has('player.read') ? { player: window.KampAPI.player } : {}),
            ...(pset.has('library.read') ? { library: window.KampAPI.library } : {}),
            ...(pset.has('settings')
              ? {
                  settings: {
                    get: (key: string) => getSettingValue(ext.id, key),
                    set: (key: string, value: unknown) => setSettingValue(ext.id, key, value)
                  }
                }
              : {})
          }
          const blob = new Blob([ext.code], { type: 'text/javascript' })
          const blobUrl = URL.createObjectURL(blob)
          try {
            const mod = await import(/* @vite-ignore */ blobUrl)
            if (typeof mod.register === 'function') {
              mod.register(scopedAPI)
            }
          } catch (err) {
            console.error(`[kamp] failed to load extension "${ext.id}":`, err)
          } finally {
            URL.revokeObjectURL(blobUrl)
          }
        }

        setPhase2Extensions(phase2Approved)
        setPermissionQueue(phase2Pending)
      } catch (err) {
        console.error('[kamp] extension discovery failed:', err)
      }
    }
    void loadExtensions()
  }, [disabledIds, extensionGeneration]) // eslint-disable-line react-hooks/exhaustive-deps

  // Bump the generation counter to re-run extension discovery after install/uninstall.
  // id is provided by the install callback but not needed here — discovery re-runs for all.
  const refreshExtensions = (/* id */): void => setExtensionGeneration((g) => g + 1)

  // After uninstall the panel registry in the preload (which has no unregister API) still
  // holds the removed extension's panel. A renderer reload is the cleanest way to reset it.
  const reloadAfterUninstall = (): void => window.location.reload()

  // Re-queue a previously-denied Phase 2 extension for the permission prompt.
  const handleReviewDenied = (id: string): void => {
    const ext = allExtensions.find((e) => e.id === id)
    if (!ext) return
    resetDenied(id)
    setPermissionQueue((q) => [...q, ext])
  }

  // Permission prompt handlers — advance the queue one extension at a time.
  const handlePermissionApprove = (): void => {
    const ext = permissionQueue[0]
    if (!ext) return
    approve(ext.id)
    setPhase2Extensions((prev) => [...prev, ext])
    setPermissionQueue((q) => q.slice(1))
  }
  const handlePermissionDeny = (): void => {
    const ext = permissionQueue[0]
    if (!ext) return
    deny(ext.id)
    setPermissionQueue((q) => q.slice(1))
  }

  // Track scroll position for the active main panel key (built-in name or ext ID).
  const activeMainKey = activeExtPanel ?? activeView
  useEffect(() => {
    const el = mainContentRef.current
    if (!el) return
    const onScroll = (): void => {
      viewScrollRef.current[activeMainKey] = el.scrollTop
    }
    el.addEventListener('scroll', onScroll, { passive: true })
    return () => el.removeEventListener('scroll', onScroll)
  }, [activeMainKey])

  useLayoutEffect(() => {
    const el = mainContentRef.current
    if (!el) return
    el.scrollTop = viewScrollRef.current[activeMainKey] ?? 0
  }, [activeMainKey])

  // Panels to show as tabs in the main area nav bar.
  const mainPanels = layout.panelsInSlot('main')

  // The view-cycle ring (KAMP-560) is exactly the rendered top-level tabs: main-slot
  // panels minus modal views. Downloads (KAMP-585) is an icon, not a tab, so it is
  // excluded. Single source of truth — used by both the rail render and cycleView.
  // The Bandcamp views (Crate, KAMP-650; Wishlist, KAMP-807) are additionally
  // gated on Bandcamp: with no account there is nothing in them. `configValues`
  // is null until loadConfig() resolves and `?? false` reads that as
  // disconnected, so their tabs appear a beat after launch rather than
  // flickering out — and the force-switch above is gated on the same null so a
  // connected user is never bounced out of one on startup.
  const ringPanels = mainPanels.filter(
    (panel) =>
      panel.id !== 'kamp.downloads' && (!BANDCAMP_PANEL_VIEWS.has(panel.id) || bandcampConnected)
  )

  // Determine whether a given main-slot panel tab is active.
  const isActiveMain = (panel: UnifiedPanel): boolean => {
    if (activeExtPanel) return panel.id === activeExtPanel
    if (panel.kind === 'builtin' && panel.id === 'kamp.base-kamp') return activeView === 'home'
    if (panel.kind === 'builtin' && panel.id === 'kamp.library') return activeView === 'library'
    if (panel.kind === 'builtin' && panel.id === 'kamp.review') return activeView === 'review'
    if (panel.kind === 'builtin' && panel.id === 'kamp.playlists') return activeView === 'playlists'
    if (panel.kind === 'builtin' && panel.id === 'kamp.now-playing')
      return activeView === 'now-playing'
    if (panel.kind === 'builtin' && panel.id === 'kamp.crate') return activeView === 'crate'
    if (panel.kind === 'builtin' && panel.id === 'kamp.wishlist') return activeView === 'wishlist'
    return false
  }

  // Activate a main-slot panel tab. `fromTabClick` is false for Ctrl+Tab cycling.
  const activateMain = (panel: UnifiedPanel, fromTabClick = false): void => {
    // Read before setSearchQuery('') below: a tab under a search isn't "current".
    const wasCurrent = isActiveMain(panel) && !searchQuery
    void setSearchQuery('')
    if (panel.kind === 'builtin' && panel.id === 'kamp.base-kamp') {
      void setActiveView('home')
      setActiveExtPanel(null)
    } else if (panel.kind === 'builtin' && panel.id === 'kamp.library') {
      void setActiveView('library')
      setActiveExtPanel(null)
      const { library, advancedEdit } = useStore.getState()
      const { selectedArtist, selectedAlbum } = library
      // KAMP-849: coming back from another tab shows the advanced grid as it was
      // left. Resetting would ask to discard it each time the user looks away.
      const resume = advancedEdit.album !== null && !wasCurrent
      if ((selectedArtist !== null || selectedAlbum !== null) && !resume) selectArtist(null)
    } else if (panel.kind === 'builtin' && panel.id === 'kamp.review') {
      // Same rule as Playlists: a click on the tab you are already on goes back
      // to the plain list, and Ctrl+Tab cycling past leaves it as it was.
      if (fromTabClick && wasCurrent) {
        useStore.getState().closeReviewDrawer()
        useStore.getState().setReviewFilter('open')
      }
      void setActiveView('review')
      setActiveExtPanel(null)
    } else if (panel.kind === 'builtin' && panel.id === 'kamp.playlists') {
      const { selectPlaylist, loadPlaylists, library } = useStore.getState()
      // Clicking the tab you are already on returns to the grid. Only a click:
      // Ctrl+Tab also lands here, and cycling past must not close the open playlist.
      if (fromTabClick && wasCurrent && library.selectedPlaylist) void selectPlaylist(null)
      void setActiveView('playlists')
      setActiveExtPanel(null)
      void loadPlaylists()
    } else if (panel.kind === 'builtin' && panel.id === 'kamp.now-playing') {
      void setActiveView('now-playing')
      setActiveExtPanel(null)
    } else if (panel.kind === 'builtin' && panel.id === 'kamp.crate') {
      void setActiveView('crate')
      setActiveExtPanel(null)
    } else if (panel.kind === 'builtin' && panel.id === 'kamp.wishlist') {
      // Same rule as Playlists (KAMP-795): a click on the tab you are already
      // on returns to the grid, and Ctrl+Tab cycling past keeps the open album.
      const { wishlist, closeWishlistItem } = useStore.getState()
      if (fromTabClick && wasCurrent && wishlist.selected) closeWishlistItem()
      void setActiveView('wishlist')
      setActiveExtPanel(null)
    } else if (panel.kind === 'extension') {
      setActiveExtPanel(panel.id)
    }
  }

  // Advance one step through the ring (KAMP-560). No-op when the current view is not
  // a ring member (e.g. a modal view like Downloads), matching the tab semantics.
  const cycleView = (direction: 'next' | 'prev'): void => {
    const n = ringPanels.length
    if (n === 0) return
    const cur = ringPanels.findIndex(isActiveMain)
    if (cur < 0) return
    activateMain(ringPanels[(cur + (direction === 'next' ? 1 : -1) + n) % n])
  }
  // Keep the latest-ref current so the once-registered cycle-view IPC subscription
  // always dispatches against the current panel list. Effect form (not a during-
  // render assignment) so the ref is only written after commit. Defined above the
  // early return below so this hook keeps a stable order.
  useEffect(() => {
    cycleViewRef.current = cycleView
  })

  if (serverStatus === 'disconnected') {
    return (
      <>
        <div className="server-offline">
          <div className="server-offline-icon">⏻</div>
          <div className="server-offline-title">kamp server is not running</div>
          <div className="server-offline-hint">
            Start it with <code>kamp server</code>
          </div>
        </div>
        {!splashGone && <SplashScreen hiding={splashHiding} slowStart={slowStart} />}
        <PreferencesDialog
          extensions={allExtensions}
          extState={extState}
          onReviewDenied={handleReviewDenied}
          onInstalled={refreshExtensions}
          onUninstalled={reloadAfterUninstall}
        />
      </>
    )
  }

  const showSetup = onboardingRequired === true && !onboardingComplete

  // Determine what to render in the main content area.
  function renderMainContent(): React.JSX.Element {
    if (showSetup)
      return (
        <OnboardingScreen
          onComplete={handleOnboardingComplete}
          onTitleChange={setOnboardingTitle}
        />
      )
    const extPanel = activeExtPanel ? mainPanels.find((p) => p.id === activeExtPanel) : null
    // Library and NowPlaying are always mounted so <img> elements (and their
    // artLoaded state) survive view switches. The inactive pane is hidden via
    // display:none (.view-pane) and the active one uses display:contents
    // (.view-pane--active) so it has no layout box of its own.
    const isHomePane = !searchQuery && !activeExtPanel && activeView === 'home'
    const isLibraryPane = !searchQuery && !activeExtPanel && activeView === 'library'
    const isReviewPane = !searchQuery && !activeExtPanel && activeView === 'review'
    const isPlaylistsPane = !searchQuery && !activeExtPanel && activeView === 'playlists'
    const isNowPlayingPane = !searchQuery && !activeExtPanel && activeView === 'now-playing'
    const isDownloadsPane = !searchQuery && !activeExtPanel && activeView === 'downloads'
    const isCratePane = !searchQuery && !activeExtPanel && activeView === 'crate'
    const isWishlistPane = !searchQuery && !activeExtPanel && activeView === 'wishlist'
    return (
      <>
        {/* key=panel.id forces a fresh component+DOM node on extension panel
            switch so the previous extension's container is never reused. */}
        {extPanel?.kind === 'extension' && <ExtensionPanel key={extPanel.id} panel={extPanel} />}
        {searchQuery && <SearchView />}
        <div className={isHomePane ? 'view-pane view-pane--active' : 'view-pane'}>
          <BaseKampView />
        </div>
        <div className={isLibraryPane ? 'view-pane view-pane--active' : 'view-pane'}>
          <LibraryView />
        </div>
        <div className={isReviewPane ? 'view-pane view-pane--active' : 'view-pane'}>
          <NeedsReviewView active={isReviewPane} />
        </div>
        <div className={isPlaylistsPane ? 'view-pane view-pane--active' : 'view-pane'}>
          <PlaylistsView />
        </div>
        <div className={isNowPlayingPane ? 'view-pane view-pane--active' : 'view-pane'}>
          <NowPlayingView active={isNowPlayingPane} />
        </div>
        <div className={isDownloadsPane ? 'view-pane view-pane--active' : 'view-pane'}>
          <DownloadsView active={isDownloadsPane} />
        </div>
        <div className={isCratePane ? 'view-pane view-pane--active' : 'view-pane'}>
          <CrateView active={isCratePane} />
        </div>
        <div className={isWishlistPane ? 'view-pane view-pane--active' : 'view-pane'}>
          <WishlistView />
        </div>
      </>
    )
  }

  // Panels for each sidebar/bottom slot (first assigned panel wins).
  // Panel-specific visibility: each panel's toggle is independent of its slot.
  const isPanelVisible = (p: UnifiedPanel | undefined): boolean => {
    if (!p) return false
    if (p.id === 'kamp.queue') return queueVisible
    if (p.id === 'kamp.collection') return activeView === 'library' && collectionPanelVisible
    return true
  }

  const leftPanel = layout.panelsInSlot('left')[0]
  const rightPanel = layout.panelsInSlot('right')[0]
  const bottomPanel = layout.panelsInSlot('bottom')[0]

  return (
    <div className="app">
      {serverStatus === 'reconnecting' && (
        <div className="reconnecting-banner">Reconnecting to server…</div>
      )}
      {showSetup && <div className="onboarding-titlebar">{onboardingTitle}</div>}
      <nav className="view-tabs">
        {/* Left group: built-in view tabs (Downloads is now an icon, see right group). */}
        <div className="view-tabs__group view-tabs__group--left">
          {ringPanels.map((panel) => (
            <button
              key={panel.id}
              className={isActiveMain(panel) && !searchQuery ? 'active' : ''}
              onClick={() => activateMain(panel, true)}
              // The name keeps the visible title first (WCAG 2.5.3).
              aria-label={
                panel.id === 'kamp.review' && openReviews > 0
                  ? `${panel.title}, ${openReviews} waiting`
                  : undefined
              }
            >
              {panel.title}
              {panel.id === 'kamp.review' && openReviews > 0 && (
                <span className="view-tab__badge">{badgeText(openReviews)}</span>
              )}
            </button>
          ))}
        </div>
        <SearchBar ref={searchBarRef} />
        {/* Right group: Downloads icon, status rail, style + preferences buttons. */}
        <div className="view-tabs__group view-tabs__group--right">
          <button
            className={`prefs-btn downloads-btn${
              activeView === 'downloads' && !searchQuery ? ' downloads-btn--active' : ''
            }`}
            onClick={() => {
              void setSearchQuery('')
              void setActiveView('downloads')
              setActiveExtPanel(null)
            }}
            aria-label="Downloads"
            {...tooltip(TOOLTIPS.DOWNLOADS_VIEW)}
          >
            <DownloadArrowIcon size={18} />
          </button>
          <div className="status-rail">
            <PipelineIndicator />
            <BandcampButton />
          </div>
          <button
            className="prefs-btn"
            onClick={() => toggleStyleRail()}
            title="Style Settings"
            aria-label="Style Settings"
          >
            <svg
              xmlns="http://www.w3.org/2000/svg"
              viewBox="0 0 640 640"
              width="1em"
              height="1em"
              fill="currentColor"
              aria-hidden="true"
            >
              <path d="M64 112C64 85.5 85.5 64 112 64L208 64C234.5 64 256 85.5 256 112L256 480C256 533 213 576 160 576C107 576 64 533 64 480L64 112zM304 473.6L304 202.1L352.1 154C370.8 135.3 401.2 135.3 420 154L487.9 221.9C506.6 240.6 506.6 271 487.9 289.8L304 473.6zM269.5 576L461.5 384L528.1 384C554.6 384 576.1 405.5 576.1 432L576.1 528C576.1 554.5 554.6 576 528.1 576L269.6 576zM144 128C135.2 128 128 135.2 128 144L128 176C128 184.8 135.2 192 144 192L176 192C184.8 192 192 184.8 192 176L192 144C192 135.2 184.8 128 176 128L144 128zM128 272L128 304C128 312.8 135.2 320 144 320L176 320C184.8 320 192 312.8 192 304L192 272C192 263.2 184.8 256 176 256L144 256C135.2 256 128 263.2 128 272zM160 504C173.3 504 184 493.3 184 480C184 466.7 173.3 456 160 456C146.7 456 136 466.7 136 480C136 493.3 146.7 504 160 504z" />
            </svg>
          </button>
          <button
            className="prefs-btn"
            onClick={() => openPrefs()}
            title="Preferences"
            aria-label="Preferences"
          >
            ⚙
          </button>
        </div>
      </nav>
      <StyleRail />
      <div className="app-body">
        {!showSetup && isPanelVisible(leftPanel) && <SlotPanel panel={leftPanel!} />}
        <main className="main-content" ref={mainContentRef}>
          {renderMainContent()}
        </main>
        {!showSetup && isPanelVisible(rightPanel) && <SlotPanel panel={rightPanel!} />}
        {!showSetup && <PanelToggleTabs />}
      </div>
      {/* KAMP-571: global download progress bar, directly above the transport in
          every view (hides itself when the queue is idle). */}
      <GlobalDownloadBar />
      {bottomPanel && <SlotPanel panel={bottomPanel} />}
      <UpdateBanner />
      {showShortcuts && <KeyboardShortcutsOverlay onClose={() => setShowShortcuts(false)} />}
      {!splashGone && <SplashScreen hiding={splashHiding} slowStart={slowStart} />}
      <PreferencesDialog
        extensions={allExtensions}
        extState={extState}
        onReviewDenied={handleReviewDenied}
        onInstalled={refreshExtensions}
        onUninstalled={reloadAfterUninstall}
      />
      {/* Permission prompt: shown for Phase 2 extensions awaiting user approval. */}
      {permissionQueue[0] && (
        <ExtensionPermissionPrompt
          extension={permissionQueue[0]}
          onApprove={handlePermissionApprove}
          onDeny={handlePermissionDeny}
        />
      )}
      {/* Phase 2 iframes live here in a hidden holding area until their panel tab is activated */}
      <SandboxedExtensionLoader extensions={phase2Extensions} />
      <StreamingLimitNudge />
      <ReviewConfirm />
      <AdvancedLeave />
      <ReviewToast />
      {flashToast && (
        <div
          className={`flash-toast${flashToastTone === 'error' ? ' flash-toast--error' : ''}`}
          role="status"
        >
          <span className="album-rename-toast-text">{flashToast}</span>
          <div className="album-rename-toast-bar" style={{ animationDuration: '5000ms' }} />
        </div>
      )}
    </div>
  )
}
