import React, { useEffect, useRef, useState } from 'react'
import { useStore } from '../store'
import { useTooltip } from '../hooks/useTooltip'
import { TOOLTIPS } from '../tooltipStrings'
import { artUrl, fetchAlbumGenres, fetchMusicBrainzCandidates, patchTrackMeta } from '../api/client'
import type {
  AlbumTagsCollision,
  MusicBrainzCandidate,
  Track,
  TrackTagsCollision
} from '../api/client'
import { ContextMenu } from './ContextMenu'
import { TrackContextMenu } from './TrackContextMenu'
import { EditableTrackField } from './EditableTrackField'
import { EditableAlbumField } from './EditableAlbumField'
import { CollisionModal } from './CollisionModal'
import { AdvancedEditGrid } from './AdvancedEditGrid'
import { AlbumMetaPanel } from './AlbumMetaPanel'
import { MusicBrainzModal } from './MusicBrainzModal'
import type { MBApplyPayload } from './MusicBrainzModal'
import { AlbumArtModal } from './AlbumArtModal'
import { UndoToast } from './UndoToast'
import { RecheckModal } from './RecheckModal'
import { isFollowTarget, type AlbumKey } from '../../../shared/recheck'
import { UNDO_TOAST_MS } from '../../../shared/toastTimes'
import { isDirty } from '../../../shared/advancedEdit'
import { AlbumHero, AlbumPlayControls, HERO_DEFAULT } from './AlbumHero'
import {
  BandcampIcon,
  CloudIcon,
  DownloadArrowIcon,
  FavoriteIcon,
  PencilIcon,
  PlayIcon,
  PauseIcon,
  RemoveFromQueueIcon,
  ShareIcon,
  WarnIcon
} from './TransportIcons'
import { downloadAlbum } from '../api/client'
import { formatTime, formatLongDuration } from '../utils/formatTime'

const HERO_MIN = 15
const HERO_KEY = 'kamp:hero-height-pct'
const ART_OFFSET_DEFAULT = 0
const artOffsetKey = (artist: string, album: string): string =>
  `kamp:album-art-offset:${encodeURIComponent(artist)}:${encodeURIComponent(album)}`

function sourceIcon(source: string, size: number): React.JSX.Element {
  if (source === 'bandcamp') return <BandcampIcon size={size} />
  return <CloudIcon size={size} />
}

type ContextMenu = { x: number; y: number; track: Track }
type AlbumRenameToast = {
  message: string
  undo?: () => Promise<AlbumTagsCollision | null>
}

type MBFetchState =
  | { status: 'idle' }
  | { status: 'loading' }
  | { status: 'ready'; candidates: MusicBrainzCandidate[] }
  | { status: 'error'; message: string }

export function TrackList(): React.JSX.Element | null {
  const album = useStore((s) => s.library.selectedAlbum)
  const tracks = useStore((s) => s.library.tracks)
  const currentTrack = useStore((s) => s.player.current_track)
  const playing = useStore((s) => s.player.playing)
  const selectAlbum = useStore((s) => s.selectAlbum)
  const selectArtist = useStore((s) => s.selectArtist)
  const playTrack = useStore((s) => s.playTrack)
  const togglePlayPause = useStore((s) => s.togglePlayPause)
  const setAlbumFavorite = useStore((s) => s.setAlbumFavorite)
  const setFavorite = useStore((s) => s.setFavorite)
  const addAlbumToQueue = useStore((s) => s.addAlbumToQueue)
  const playAlbumNext = useStore((s) => s.playAlbumNext)

  const configValues = useStore((s) => s.configValues)
  const connected = configValues?.['bandcamp.connected'] ?? false
  const downloadingAlbumIds = useStore((s) => s.downloadingAlbumIds)
  const markAlbumDownloading = useStore((s) => s.markAlbumDownloading)
  const removeDownload = useStore((s) => s.removeDownload)

  const albumEditMode = useStore((s) => s.albumEditMode)
  const setAlbumEditMode = useStore((s) => s.setAlbumEditMode)
  const advanced = useStore((s) => s.advanced)
  const advancedOpen = useStore((s) => s.advancedEdit.album !== null)
  const advancedDirty = useStore(
    (s) => s.advancedEdit.draft !== null && isDirty(s.advancedEdit.draft)
  )
  const albumMetaExpanded = useStore((s) => s.albumMetaExpanded)
  const setAlbumMetaExpanded = useStore((s) => s.setAlbumMetaExpanded)
  const patchAlbumMeta = useStore((s) => s.patchAlbumMeta)
  const patchTrackTitle = useStore((s) => s.patchTrackTitle)
  const patchTrackDisplay = useStore((s) => s.patchTrackDisplay)
  const patchTrackArtist = useStore((s) => s.patchTrackArtist)
  const patchAlbumTags = useStore((s) => s.patchAlbumTags)
  const patchAlbumDisplay = useStore((s) => s.patchAlbumDisplay)
  const refreshOpenAlbum = useStore((s) => s.refreshOpenAlbum)
  const patchOpenAlbum = useStore((s) => s.patchOpenAlbum)
  const albumRenameProgress = useStore((s) => s.albumRenameProgress)
  const deferredOps = useStore((s) => s.deferredOps)
  const showFlashToast = useStore((s) => s.showFlashToast)

  const flashTrackId = useStore((s) => s.flashTrackId)

  const albumTitleRef = useRef<HTMLHeadingElement>(null)
  const toastTimerRef = useRef<ReturnType<typeof setTimeout> | null>(null)
  const mbAbortRef = useRef<AbortController | null>(null)
  // The MusicBrainz dialog returns focus here on close (KAMP-844). Not the
  // element focused when it opened: the pill is disabled while searching, so
  // focus may already have left it.
  const mbPillRef = useRef<HTMLButtonElement>(null)
  const advancedBtnRef = useRef<HTMLButtonElement>(null)
  const didDragRef = useRef(false)
  const dragStartYRef = useRef(0)
  const heroAtDragStartRef = useRef(HERO_DEFAULT)
  const toggleTimeoutRef = useRef<ReturnType<typeof setTimeout> | null>(null)
  const artOffsetAtPanStartRef = useRef(ART_OFFSET_DEFAULT)
  const panStartYRef = useRef(0)
  const pendingSingleSelect = useRef<number | null>(null)
  const [heroHeightPct, setHeroHeightPct] = useState<number>(() => {
    const saved = parseFloat(localStorage.getItem(HERO_KEY) ?? '')
    return isNaN(saved) ? HERO_DEFAULT : Math.min(HERO_DEFAULT, Math.max(HERO_MIN, saved))
  })
  const [artOffsetPct, setArtOffsetPct] = useState<number>(() => {
    if (!album) return ART_OFFSET_DEFAULT
    const saved = parseFloat(
      localStorage.getItem(artOffsetKey(album.album_artist, album.album)) ?? ''
    )
    return isNaN(saved) ? ART_OFFSET_DEFAULT : Math.min(100, Math.max(0, saved))
  })
  const [selectedIndices, setSelectedIndices] = useState<Set<number>>(new Set())
  const [anchorIdx, setAnchorIdx] = useState<number | null>(null)
  const [isResizing, setIsResizing] = useState(false)
  const [isArtPanning, setIsArtPanning] = useState(false)
  const [collision, setCollision] = useState<
    (TrackTagsCollision & { pendingTrackId: number; pendingTitle: string }) | null
  >(null)
  const [albumCollision, setAlbumCollision] = useState<
    (AlbumTagsCollision & { pendingOpts: Parameters<typeof patchAlbumTags>[2] }) | null
  >(null)
  const [albumRenameToast, setAlbumRenameToast] = useState<AlbumRenameToast | null>(null)
  const [mbState, setMbState] = useState<MBFetchState>({ status: 'idle' })
  const [artSearchOpen, setArtSearchOpen] = useState(false)
  // KAMP-838: Re-check tags. The album the dialog was opened on, not the open
  // one: a repair can rename the album, and the page follows (KAMP-884) while
  // the dialog still shows that repair's result.
  const [recheckTarget, setRecheckTarget] = useState<AlbumKey | null>(null)
  const recheckFollow = useStore((s) => s.recheckFollow)
  const tooltip = useTooltip()

  // Reset MB state when navigating to a different album (derived state from props).
  // Using the render-time pattern avoids a setState-in-effect lint violation.
  const albumKey = album ? `${album.album_artist}\0${album.album}` : null
  const [prevAlbumKey, setPrevAlbumKey] = useState<string | null>(albumKey)
  if (albumKey !== prevAlbumKey) {
    setPrevAlbumKey(albumKey)
    setMbState({ status: 'idle' })
    setArtSearchOpen(false)
    if (!album || !isFollowTarget(recheckFollow, album)) setRecheckTarget(null)
    setSelectedIndices(new Set())
    setAnchorIdx(null)
    const savedOffset = album
      ? parseFloat(localStorage.getItem(artOffsetKey(album.album_artist, album.album)) ?? '')
      : NaN
    setArtOffsetPct(
      isNaN(savedOffset) ? ART_OFFSET_DEFAULT : Math.min(100, Math.max(0, savedOffset))
    )
  }

  const handleArtPanMouseDown = (e: React.MouseEvent): void => {
    if (e.button !== 0 || !album?.has_art) return
    e.preventDefault()
    artOffsetAtPanStartRef.current = artOffsetPct
    panStartYRef.current = e.clientY
    setIsArtPanning(true)

    const onMove = (ev: MouseEvent): void => {
      const delta = ev.clientY - panStartYRef.current
      setArtOffsetPct(Math.min(100, Math.max(0, artOffsetAtPanStartRef.current - delta * 0.5)))
    }

    const onUp = (): void => {
      document.removeEventListener('mousemove', onMove)
      document.removeEventListener('mouseup', onUp)
      setIsArtPanning(false)
      if (album) {
        setArtOffsetPct((o) => {
          localStorage.setItem(artOffsetKey(album.album_artist, album.album), String(Math.round(o)))
          return o
        })
      }
    }

    document.addEventListener('mousemove', onMove)
    document.addEventListener('mouseup', onUp)
  }

  const handleResizeMouseDown = (e: React.MouseEvent): void => {
    e.preventDefault()
    didDragRef.current = false
    dragStartYRef.current = e.clientY
    heroAtDragStartRef.current = heroHeightPct
    setIsResizing(true)

    const onMove = (ev: MouseEvent): void => {
      const deltaVh = ((ev.clientY - dragStartYRef.current) / window.innerHeight) * 100
      if (Math.abs(ev.clientY - dragStartYRef.current) > 4) didDragRef.current = true
      if (!didDragRef.current) return
      setHeroHeightPct(
        Math.min(HERO_DEFAULT, Math.max(HERO_MIN, heroAtDragStartRef.current + deltaVh))
      )
    }

    const onUp = (): void => {
      document.removeEventListener('mousemove', onMove)
      document.removeEventListener('mouseup', onUp)
      setIsResizing(false)
      if (didDragRef.current) {
        setHeroHeightPct((h) => {
          localStorage.setItem(HERO_KEY, String(Math.round(h)))
          return h
        })
      }
    }

    document.addEventListener('mousemove', onMove)
    document.addEventListener('mouseup', onUp)
  }

  const handleResizeReset = (): void => {
    // Cancel any pending toggle from the first click of this double-click
    if (toggleTimeoutRef.current) {
      clearTimeout(toggleTimeoutRef.current)
      toggleTimeoutRef.current = null
    }
    setHeroHeightPct(HERO_DEFAULT)
    localStorage.setItem(HERO_KEY, String(HERO_DEFAULT))
  }

  const handleToggle = (): void => {
    if (didDragRef.current) {
      didDragRef.current = false
      return
    }
    // Debounce so the second click of a double-click can cancel this toggle
    // before it fires — double-click resets the hero without toggling the panel.
    if (toggleTimeoutRef.current) {
      clearTimeout(toggleTimeoutRef.current)
      toggleTimeoutRef.current = null
      return
    }
    const next = !albumMetaExpanded
    toggleTimeoutRef.current = setTimeout(() => {
      toggleTimeoutRef.current = null
      setAlbumMetaExpanded(next)
    }, 200)
  }

  const showRenameToast = (toast: AlbumRenameToast): void => {
    if (toastTimerRef.current) clearTimeout(toastTimerRef.current)
    setAlbumRenameToast(toast)
    toastTimerRef.current = setTimeout(() => setAlbumRenameToast(null), UNDO_TOAST_MS)
  }

  // Focus the album title heading when entering edit mode so screen readers
  // receive the live-region announcement in context.
  useEffect(() => {
    if (albumEditMode) albumTitleRef.current?.focus()
  }, [albumEditMode])

  // Abort any in-flight MB request when the album changes or on unmount.
  useEffect(() => {
    return () => {
      mbAbortRef.current?.abort()
      mbAbortRef.current = null
    }
  }, [albumKey])

  // Clear resizing state and pending toggle on unmount.
  // Document mousemove/mouseup listeners clean themselves up on the next mouseup.
  useEffect(() => {
    return () => {
      if (toggleTimeoutRef.current) clearTimeout(toggleTimeoutRef.current)
      setIsResizing(false)
    }
  }, [])

  const handleFetchMB = (): void => {
    if (!album) return
    mbAbortRef.current?.abort()
    const ctrl = new AbortController()
    mbAbortRef.current = ctrl
    setMbState({ status: 'loading' })
    fetchMusicBrainzCandidates(album.album_artist, album.album, ctrl.signal).then(
      (candidates) => {
        if (!ctrl.signal.aborted) setMbState({ status: 'ready', candidates })
      },
      (err: unknown) => {
        if (ctrl.signal.aborted) return
        const msg = err instanceof Error ? err.message : 'MusicBrainz lookup failed'
        setMbState({ status: 'error', message: msg })
        // Auto-reset error display after 4 s so the pill returns to idle.
        setTimeout(() => setMbState({ status: 'idle' }), 4_000)
      }
    )
  }

  const handleMBApply = async (payload: MBApplyPayload): Promise<void> => {
    if (!album) return
    setMbState({ status: 'idle' })

    const mbRelease = payload.release

    // 1. Album meta (release_date, label, mb_release_id)
    const metaOpts: { release_date?: string; label?: string; mb_release_id?: string } = {
      mb_release_id: mbRelease.mbid
    }
    if (payload.album.release_date === 'mb' && mbRelease.release_date)
      metaOpts.release_date = mbRelease.release_date
    if (payload.album.label === 'mb' && mbRelease.label) metaOpts.label = mbRelease.label
    await patchAlbumMeta(album.album_artist, album.album, metaOpts)

    // 2. Album tags (title, album_artist)
    const tagOpts: { album?: string; album_artist?: string } = {}
    if (payload.album.title === 'mb') tagOpts.album = mbRelease.title
    if (payload.album.album_artist === 'mb') tagOpts.album_artist = mbRelease.album_artist
    if (tagOpts.album || tagOpts.album_artist) {
      await patchAlbumTags(album.album_artist, album.album, tagOpts)
    }

    // 3. Track titles + artists (sequential) + recording MBIDs (parallel).
    // The modal already resolved each local track to its MB counterpart, so
    // there is no key derivation here to drift from the modal's (KAMP-583).
    const localById = new Map(tracks.map((t) => [t.id, t]))
    const mbidPromises: Promise<unknown>[] = []
    for (const entry of payload.tracks) {
      const local = localById.get(entry.localId)
      if (!local) continue
      const mbTrack = entry.mb
      // Title and artist both rewrite this file's tags: keep them sequential
      // (never in mbidPromises) so two mutagen writes can't race on one file.
      if (entry.title === 'mb' && local.title !== mbTrack.title) {
        await patchTrackTitle(local.id, mbTrack.title)
      }
      if (entry.artist === 'mb' && mbTrack.artist && local.artist !== mbTrack.artist) {
        await patchTrackArtist(local.id, mbTrack.artist)
      }
      if (mbTrack.recording_mbid && local.mb_recording_id !== mbTrack.recording_mbid) {
        mbidPromises.push(patchTrackMeta(local.id, mbTrack.recording_mbid))
      }
    }
    if (mbidPromises.length > 0) await Promise.allSettled(mbidPromises)

    await refreshOpenAlbum()
  }

  const handleRowMouseDown = (e: React.MouseEvent, idx: number): void => {
    if (e.button !== 0) return
    if (e.shiftKey && anchorIdx !== null) {
      const lo = Math.min(anchorIdx, idx)
      const hi = Math.max(anchorIdx, idx)
      setSelectedIndices(new Set(Array.from({ length: hi - lo + 1 }, (_, i) => lo + i)))
    } else if (e.metaKey || e.ctrlKey) {
      setSelectedIndices((prev) => {
        const next = new Set(prev)
        next.has(idx) ? next.delete(idx) : next.add(idx)
        return next
      })
      setAnchorIdx(idx)
    } else if (selectedIndices.has(idx) && selectedIndices.size > 1) {
      // Defer collapse to mouseup so a drag can start with the full selection.
      pendingSingleSelect.current = idx
    } else {
      setSelectedIndices(new Set([idx]))
      setAnchorIdx(idx)
    }
  }

  const handleRowMouseUp = (idx: number): void => {
    if (pendingSingleSelect.current === idx) {
      pendingSingleSelect.current = null
      setSelectedIndices(new Set([idx]))
      setAnchorIdx(idx)
    }
  }

  const handleDragStart = (e: React.DragEvent, idx: number, track: Track): void => {
    pendingSingleSelect.current = null
    const isMulti = selectedIndices.has(idx) && selectedIndices.size > 1
    if (isMulti) {
      const sorted = [...selectedIndices].sort((a, b) => a - b)
      const ids = sorted.map((i) => tracks[i].id)
      e.dataTransfer.setData('text/kamp-track-ids', JSON.stringify(ids))
      const ghost = document.createElement('div')
      ghost.textContent = `${sorted.length} tracks`
      ghost.style.cssText =
        'position:fixed;top:-100px;background:var(--accent);color:#fff;padding:4px 10px;border-radius:3px;font-size:12px;font-weight:600'
      document.body.appendChild(ghost)
      e.dataTransfer.setDragImage(ghost, 0, 0)
      requestAnimationFrame(() => document.body.removeChild(ghost))
    } else {
      e.dataTransfer.setData('text/kamp-track-id', String(track.id))
    }
    e.dataTransfer.effectAllowed = 'copy'
  }

  const [menu, setMenu] = useState<ContextMenu | null>(null)
  const [heroMenu, setHeroMenu] = useState<{ x: number; y: number } | null>(null)

  if (!album) return null

  const isRemoteAlbum = album.source !== 'local'
  // KAMP-552: the sale_item_id is exposed on the album (parsed server-side from
  // the tracks' bandcamp sources) — no longer parsed from a track file_path.
  const saleItemId = isRemoteAlbum ? (album.sale_item_id ?? null) : null
  const isDownloading = saleItemId !== null && downloadingAlbumIds.has(saleItemId)

  const isCurrentAlbum =
    currentTrack?.album === album.album && currentTrack?.album_artist === album.album_artist

  const totalDuration = tracks.reduce((sum, t) => sum + (t.duration || 0), 0)

  return (
    <div
      className={`track-list-view${albumEditMode ? ' track-list-view--edit' : ''}${isResizing ? ' track-list-view--resizing' : ''}${isArtPanning ? ' track-list-view--art-panning' : ''}`}
      style={{ '--hero-height-pct': heroHeightPct } as React.CSSProperties}
    >
      {/* Hero: full-width art — image intentionally taller than hero to bleed into track list */}
      <AlbumHero
        src={
          album.has_art
            ? artUrl(album.album_artist, album.album, {
                trackId: album.track_id,
                version: album.art_version
              })
            : null
        }
        objectPositionY={artOffsetPct}
        title={albumEditMode && album.has_art ? 'Drag to reposition art' : undefined}
        onMouseDown={albumEditMode && album.has_art ? handleArtPanMouseDown : undefined}
        onContextMenu={(e) => {
          if (!album.album_url) return
          e.preventDefault()
          setHeroMenu({ x: e.clientX, y: e.clientY })
        }}
      />
      {heroMenu && album.album_url && (
        <ContextMenu x={heroMenu.x} y={heroMenu.y} onClose={() => setHeroMenu(null)}>
          <button
            className="track-context-menu-item"
            onClick={() => {
              void navigator.clipboard.writeText(album.album_url!)
              showFlashToast(`Copied link to ${album.album}`)
              setHeroMenu(null)
            }}
          >
            <span
              style={{
                marginRight: 6,
                verticalAlign: 'middle',
                flexShrink: 0,
                display: 'inline-flex'
              }}
            >
              <ShareIcon size={12} />
            </span>
            Copy Bandcamp link
          </button>
        </ContextMenu>
      )}

      {/* Breadcrumb floats over the hero */}
      <nav className="breadcrumb" aria-label="Navigation">
        <button
          onClick={() => {
            selectAlbum(null)
            selectArtist(null)
          }}
        >
          Library
        </button>
        <span className="breadcrumb-sep" aria-hidden="true">
          ›
        </span>
        <button
          onClick={() => {
            selectAlbum(null)
            selectArtist(album.album_artist)
          }}
        >
          {album.display_album_artist ?? album.album_artist}
        </button>
        <span className="breadcrumb-sep" aria-hidden="true">
          ›
        </span>
        <span>{album.display_album ?? album.album}</span>
        {album.is_preorder && (
          <span className="album-preorder-badge" aria-label="Pre-Order">
            Pre-Order
          </span>
        )}
      </nav>

      {/* Edit toggles. Advanced needs files to write, so a streaming-only album
          has quick edit alone, which changes only how it is shown. */}
      <div className="edit-modes">
        <button
          className={`breadcrumb-edit-btn${albumEditMode ? ' active' : ''}`}
          aria-pressed={albumEditMode}
          aria-disabled={advancedDirty}
          {...(advancedDirty ? tooltip(TOOLTIPS.ADVANCED_QUICK_BLOCKED) : undefined)}
          onClick={() => !advancedDirty && setAlbumEditMode(!albumEditMode)}
        >
          <PencilIcon size={11} />
          {albumEditMode ? 'Done' : 'Quick edit'}
        </button>
        {album.source !== 'bandcamp' && (
          <button
            ref={advancedBtnRef}
            className={`breadcrumb-edit-btn${advancedOpen ? ' active' : ''}`}
            aria-pressed={advancedOpen}
            {...tooltip(advancedOpen ? TOOLTIPS.ADVANCED_CANCEL : TOOLTIPS.ADVANCED_OPEN)}
            onClick={() => {
              if (advancedOpen) {
                advanced.close()
                return
              }
              setAlbumEditMode(false)
              void advanced.open(album)
            }}
          >
            Advanced
          </button>
        )}
      </div>

      {/* MusicBrainz fetch pill — only for local albums in edit mode */}
      {album.source === 'local' && albumEditMode && (
        <button
          ref={mbPillRef}
          className={`breadcrumb-edit-btn mb-pill${mbState.status === 'loading' ? ' mb-pill--loading' : mbState.status === 'error' ? ' mb-pill--error' : ''}`}
          disabled={mbState.status === 'loading'}
          {...tooltip(mbState.status === 'error' ? mbState.message : TOOLTIPS.LIBRARY_FETCH_MB)}
          onClick={handleFetchMB}
          type="button"
        >
          {mbState.status === 'loading' ? (
            <>
              Searching
              <span className="mb-pill__dots" aria-hidden="true">
                <span>.</span>
                <span>.</span>
                <span>.</span>
              </span>
            </>
          ) : mbState.status === 'error' ? (
            'No match'
          ) : (
            'MusicBrainz'
          )}
          {mbState.status === 'loading' && (
            <span
              className="mb-pill__progress"
              aria-hidden="true"
              style={{ animationDuration: `${tracks.length * 1.5}s` }}
            />
          )}
        </button>
      )}

      {/* iTunes album art fetch pill — only for local albums in edit mode */}
      {album.source === 'local' && albumEditMode && (
        <button
          className="breadcrumb-edit-btn mb-pill mb-pill--second"
          {...tooltip(TOOLTIPS.LIBRARY_FETCH_ART)}
          onClick={() => setArtSearchOpen(true)}
          type="button"
        >
          Fetch Album Art
        </button>
      )}

      {/* KAMP-838 Re-check pill: local albums in edit mode, like the two above */}
      {album.source === 'local' && albumEditMode && (
        <button
          className="breadcrumb-edit-btn mb-pill mb-pill--third"
          {...tooltip(TOOLTIPS.LIBRARY_RECHECK)}
          onClick={() => setRecheckTarget({ album_artist: album.album_artist, album: album.album })}
          type="button"
        >
          Re-check tags
        </button>
      )}

      {/* Screen-reader announcement for edit-mode transitions */}
      <div aria-live="polite" className="sr-only">
        {albumEditMode ? 'Edit mode on. Album, artist, and track titles are editable.' : ''}
      </div>

      {/* Static identity block — does not scroll */}
      <div className="track-list-identity">
        <div className="track-list-identity-text">
          <button
            className={`track-list-album-fav-btn favorite-btn${album.favorite ? ' active' : ''}`}
            {...tooltip(
              album.favorite ? TOOLTIPS.ALBUM_FAVORITE_REMOVE : TOOLTIPS.ALBUM_FAVORITE_ADD
            )}
            aria-label={album.favorite ? 'Remove from favorites' : 'Add to favorites'}
            aria-pressed={album.favorite}
            onClick={() => setAlbumFavorite(album.album_artist, album.album, !album.favorite)}
          >
            <FavoriteIcon active={album.favorite} size={36} />
          </button>
          <EditableAlbumField
            value={album.display_album ?? album.album}
            editMode={albumEditMode}
            disabled={albumRenameProgress !== null}
            className="track-list-album-title"
            onSave={async (newAlbum) => {
              const oldAlbum = album.album
              const oldArtist = album.album_artist
              if (album.source === 'bandcamp') {
                await patchAlbumDisplay(
                  oldArtist,
                  oldAlbum,
                  newAlbum,
                  album.display_album_artist ?? null
                )
                return
              }
              const count = album.track_count
              try {
                const result = await patchAlbumTags(oldArtist, oldAlbum, { album: newAlbum })
                if (result?.collision) {
                  setAlbumCollision({ ...result, pendingOpts: { album: newAlbum } })
                } else {
                  showRenameToast({
                    message: `${count} ${count === 1 ? 'file' : 'files'} reorganized`,
                    undo: () => patchAlbumTags(oldArtist, newAlbum, { album: oldAlbum })
                  })
                }
              } catch (err) {
                showRenameToast({ message: err instanceof Error ? err.message : 'Rename failed' })
              }
            }}
            renderStatic={(val) => (
              <h1 ref={albumTitleRef} className="track-list-album-title" tabIndex={-1}>
                {val}
              </h1>
            )}
          />
          <EditableAlbumField
            value={album.display_album_artist ?? album.album_artist}
            editMode={albumEditMode}
            disabled={albumRenameProgress !== null}
            className="track-list-album-artist-input"
            onSave={async (newArtist) => {
              const oldArtist = album.album_artist
              const oldAlbum = album.album
              if (album.source === 'bandcamp') {
                await patchAlbumDisplay(oldArtist, oldAlbum, album.display_album ?? null, newArtist)
                return
              }
              const count = album.track_count
              try {
                const result = await patchAlbumTags(oldArtist, oldAlbum, {
                  album_artist: newArtist
                })
                if (result?.collision) {
                  setAlbumCollision({ ...result, pendingOpts: { album_artist: newArtist } })
                } else {
                  showRenameToast({
                    message: `${count} ${count === 1 ? 'file' : 'files'} reorganized`,
                    undo: () => patchAlbumTags(newArtist, oldAlbum, { album_artist: oldArtist })
                  })
                }
              } catch (err) {
                showRenameToast({ message: err instanceof Error ? err.message : 'Rename failed' })
              }
            }}
            renderStatic={(val) => (
              <h2 className="track-list-album-artist">
                <button
                  className="track-list-artist-link"
                  onClick={() => {
                    selectAlbum(null)
                    selectArtist(album.album_artist)
                  }}
                >
                  {val}
                </button>
              </h2>
            )}
          />
          {(album.release_date || totalDuration > 0) && (
            <div className="track-list-album-year">
              {[album.release_date, totalDuration > 0 ? formatLongDuration(totalDuration) : '']
                .filter(Boolean)
                .join(' · ')}
            </div>
          )}
          {albumRenameProgress && (
            <div className="album-rename-progress" aria-live="polite">
              Renaming {albumRenameProgress.done} of {albumRenameProgress.total}…
            </div>
          )}
        </div>
        <div className="album-controls-group">
          {(isRemoteAlbum || album.sale_item_id) && (
            <div className="streaming-controls">
              <span className="source-pill">
                {sourceIcon(isRemoteAlbum ? album.source : 'bandcamp', 16)}
              </span>
              {isRemoteAlbum && saleItemId && (
                <button
                  className={`album-download-btn${isDownloading ? ' album-download-btn--downloading' : ''}`}
                  {...tooltip('Download Album')}
                  aria-label="Download album"
                  disabled={isDownloading}
                  onClick={() => {
                    markAlbumDownloading(saleItemId)
                    void downloadAlbum(saleItemId)
                  }}
                >
                  <DownloadArrowIcon size={16} />
                </button>
              )}
              {!isRemoteAlbum && album.sale_item_id && (
                <button
                  className="album-download-btn"
                  {...tooltip('Remove download')}
                  aria-label="Remove download"
                  onClick={() => void removeDownload(album.sale_item_id!)}
                >
                  <RemoveFromQueueIcon size={16} />
                </button>
              )}
              {album.album_url && (
                <button
                  className="album-secondary-btn"
                  {...tooltip('Copy Bandcamp link')}
                  aria-label="Copy Bandcamp link"
                  onClick={() => {
                    void navigator.clipboard.writeText(album.album_url!)
                    showFlashToast(`Copied link to ${album.album}`)
                  }}
                >
                  <ShareIcon size={16} />
                </button>
              )}
            </div>
          )}

          <AlbumPlayControls
            onQueue={() => void addAlbumToQueue(album.album_artist, album.album, album.track_id)}
            onPlayNext={() => void playAlbumNext(album.album_artist, album.album, album.track_id)}
            onPlay={() =>
              isCurrentAlbum
                ? togglePlayPause()
                : playTrack(album.album_artist, album.album, 0, album.track_id)
            }
            playing={isCurrentAlbum && playing}
          />
        </div>
      </div>

      <div className="track-list-divider" />

      <AlbumMetaPanel
        tracks={tracks}
        editMode={albumEditMode}
        expanded={albumMetaExpanded}
        onToggle={handleToggle}
        onSave={(opts) => patchAlbumMeta(album.album_artist, album.album, opts)}
        onFetchGenres={() =>
          fetchAlbumGenres(album.album_artist, album.album).then((r) => r.genres)
        }
        onHandleMouseDown={handleResizeMouseDown}
        onHandleDoubleClick={handleResizeReset}
      />

      {advancedOpen ? (
        <AdvancedEditGrid returnFocusTo={advancedBtnRef} />
      ) : (
        <div className="track-list-body">
          <ol className="track-rows">
            {tracks.map((track, i) => {
              const isCurrent = currentTrack?.id === track.id
              const isRemoteTrack = track.source !== 'local'
              const isTrackOffline = isRemoteTrack && !connected
              const isPreorderUnavailable = track.is_available === false
              const isSelected = selectedIndices.has(i)
              return (
                <li
                  key={track.id}
                  className={[
                    'track-row',
                    isCurrent ? 'current' : '',
                    isTrackOffline ? 'track-row--offline' : '',
                    isPreorderUnavailable ? 'track-row--preorder-unavailable' : '',
                    flashTrackId === track.id ? 'track-row--new-flash' : '',
                    isSelected ? 'selected' : ''
                  ]
                    .filter(Boolean)
                    .join(' ')}
                  tabIndex={0}
                  onMouseDown={(e) => handleRowMouseDown(e, i)}
                  onMouseUp={() => handleRowMouseUp(i)}
                  onDoubleClick={() => {
                    if (isTrackOffline || isPreorderUnavailable) return
                    if (isCurrent) {
                      togglePlayPause()
                    } else {
                      playTrack(album.album_artist, album.album, i, album.track_id)
                    }
                  }}
                  onKeyDown={(e) => {
                    if (e.key !== 'Enter') return
                    if (isTrackOffline || isPreorderUnavailable) return
                    if (isCurrent) togglePlayPause()
                    else playTrack(album.album_artist, album.album, i, album.track_id)
                  }}
                  {...(!isTrackOffline && !isPreorderUnavailable
                    ? {
                        draggable: true,
                        onDragStart: (e: React.DragEvent) => handleDragStart(e, i, track)
                      }
                    : {})}
                  onContextMenu={(e) => {
                    e.preventDefault()
                    if (!isSelected) {
                      setSelectedIndices(new Set([i]))
                      setAnchorIdx(i)
                    }
                    setMenu({ x: e.clientX, y: e.clientY, track })
                  }}
                >
                  <span className="track-row-fav">
                    <button
                      className={`track-row-fav-btn${track.favorite ? ' active' : ''}`}
                      onClick={(e) => {
                        e.stopPropagation()
                        void setFavorite(track, !track.favorite)
                      }}
                      aria-label={track.favorite ? 'Remove from favorites' : 'Add to favorites'}
                      aria-pressed={track.favorite}
                    >
                      <FavoriteIcon active={track.favorite} size={10} />
                    </button>
                  </span>
                  <span className="track-row-num">
                    {isRemoteTrack && !isCurrent && (
                      <span className="track-row-cloud" aria-hidden="true">
                        <CloudIcon size={8} />
                      </span>
                    )}
                    {isCurrent ? (
                      playing ? (
                        <PlayIcon size={11} />
                      ) : (
                        <PauseIcon size={11} />
                      )
                    ) : (
                      track.track_number
                    )}
                  </span>
                  <span className="track-row-title-cell">
                    {isTrackOffline && (
                      <span
                        className="track-row-offline-icon"
                        title="Track unavailable offline"
                        aria-hidden="true"
                      >
                        <WarnIcon size={11} />
                      </span>
                    )}
                    <EditableTrackField
                      trackId={track.id}
                      value={track.title}
                      className="track-row-title"
                      editMode={albumEditMode}
                      deferred={track.id in deferredOps}
                      onSave={async (trackId, newTitle) => {
                        if (isRemoteTrack) {
                          await patchTrackDisplay(trackId, { display_title: newTitle })
                          return
                        }
                        const result = await patchTrackTitle(trackId, newTitle)
                        if (result?.collision) {
                          setCollision({
                            ...result,
                            pendingTrackId: trackId,
                            pendingTitle: newTitle
                          })
                        }
                      }}
                    />
                  </span>
                  <EditableTrackField
                    trackId={track.id}
                    value={track.artist}
                    className="track-row-artist"
                    editMode={albumEditMode}
                    onSave={async (trackId, newArtist) => {
                      if (isRemoteTrack) {
                        await patchTrackDisplay(trackId, { display_artist: newArtist })
                        return
                      }
                      await patchTrackArtist(trackId, newArtist)
                    }}
                  />
                  <span className="track-row-duration">
                    {track.duration > 0 ? formatTime(track.duration) : '—'}
                  </span>
                </li>
              )
            })}
          </ol>
        </div>
      )}

      {menu && (
        <TrackContextMenu
          x={menu.x}
          y={menu.y}
          track={menu.track}
          onClose={() => setMenu(null)}
          selectedTracks={
            selectedIndices.size > 1
              ? [...selectedIndices].sort((a, b) => a - b).map((i) => tracks[i])
              : undefined
          }
        />
      )}
      {mbState.status === 'ready' && (
        <MusicBrainzModal
          candidates={mbState.candidates}
          localTracks={tracks}
          onApply={(payload) => void handleMBApply(payload)}
          onClose={() => setMbState({ status: 'idle' })}
          returnFocusTo={mbPillRef}
        />
      )}
      {artSearchOpen && (
        <AlbumArtModal
          albumArtist={album.album_artist}
          album={album.album}
          hasExistingArt={album.has_art}
          onClose={() => setArtSearchOpen(false)}
          onApplied={(updatedAlbum) => {
            setArtSearchOpen(false)
            patchOpenAlbum(updatedAlbum)
          }}
        />
      )}
      {recheckTarget && (
        <RecheckModal target={recheckTarget} onClose={() => setRecheckTarget(null)} />
      )}
      {collision && (
        <CollisionModal
          targetPath={collision.target_path}
          onOverwrite={() => {
            const { pendingTrackId, pendingTitle } = collision
            setCollision(null)
            void patchTrackTitle(pendingTrackId, pendingTitle, true)
          }}
          onSkip={() => setCollision(null)}
          onCancel={() => setCollision(null)}
        />
      )}
      {albumCollision && (
        <CollisionModal
          targetPath={albumCollision.first_path}
          onOverwrite={() => {
            const opts = albumCollision.pendingOpts
            setAlbumCollision(null)
            void patchAlbumTags(album.album_artist, album.album, { ...opts, overwrite: true })
          }}
          onSkip={() => {
            const opts = albumCollision.pendingOpts
            setAlbumCollision(null)
            void patchAlbumTags(album.album_artist, album.album, {
              ...opts,
              skip_conflicts: true
            })
          }}
          onCancel={() => setAlbumCollision(null)}
        />
      )}
      {albumRenameToast && (
        <UndoToast
          text={albumRenameToast.message}
          onUndo={
            albumRenameToast.undo &&
            (() => {
              setAlbumRenameToast(null)
              if (toastTimerRef.current) clearTimeout(toastTimerRef.current)
              void albumRenameToast.undo!()
            })
          }
        />
      )}
    </div>
  )
}
