/**
 * One open wishlist item (KAMP-807/808): the header, the [Buy] pill, and the
 * album's track list, fetched when the page opens.
 *
 * Play, Play next, Add to queue and a row click put the album on the main
 * queue (KAMP-809): the daemon gives its tracks real rows, and the existing
 * id-based queue endpoints play them.
 */

import React, { useEffect, useState } from 'react'
import { useStore } from '../store'
import { wishlistArtUrl } from '../api/client'
import type { Track, WishlistTracks } from '../api/client'
import { AlbumHero, AlbumPlayControls, HERO_DEFAULT } from './AlbumHero'
import {
  retrySecondsLeft,
  sameWishlistItem,
  trackStatusLabel,
  wishlistKey
} from '../../../shared/wishlistView'
import type { WishlistIdentity } from '../../../shared/wishlistView'
import { WISHLIST_DRAG_TYPE, encodeWishlistDrag } from '../../../shared/wishlistTrack'
import { TrackContextMenu } from './TrackContextMenu'
import { useWishlistRemove } from '../hooks/useWishlistRemove'
import { formatLongDuration, formatTime } from '../utils/formatTime'

// The refusal words. The daemon sends a status; the renderer writes these.
function refusalLine(status: string): string {
  switch (status) {
    case 'rate_limited':
      return 'Bandcamp asked Kamp to slow down for a moment.'
    case 'not_connected':
      return 'Sign in to Bandcamp to see this record’s tracks.'
    case 'no_link':
      return 'The track list shows up after the next Bandcamp sync.'
    case 'host_blocked':
      return 'This record lives on a site Kamp doesn’t fetch from yet. It will after the next Bandcamp sync.'
    default:
      return 'Couldn’t load the track list from Bandcamp.'
  }
}

// Ticks once a second while a countdown is showing, and not otherwise.
function useSecondsLeft(retryAfter: number, receivedAt: number): number {
  const [now, setNow] = useState(() => Date.now() / 1000)
  const left = retrySecondsLeft(retryAfter, receivedAt, Math.max(now, receivedAt))
  useEffect(() => {
    if (left <= 0) return
    const id = setInterval(() => setNow(Date.now() / 1000), 1000)
    return () => clearInterval(id)
  }, [left])
  return left
}

function TrackRows({
  data,
  item,
  onPlayFrom,
  onMenu
}: {
  data: WishlistTracks
  item: WishlistIdentity
  onPlayFrom: (position: number) => void
  onMenu: (position: number, x: number, y: number) => void
}): React.JSX.Element {
  return (
    <ul className="track-rows wishlist-tracks" data-wishlist-tracks={data.tracks.length}>
      {data.tracks.map((t) => {
        const label = trackStatusLabel(t.status)
        // An unplayable row does nothing: the queue would skip it anyway.
        const playable = !label
        return (
          <li
            key={t.position}
            className={`track-row wishlist-track${label ? ' track-row--preorder-unavailable' : ''}`}
            data-track-status={t.status}
            data-position={t.position}
            // A click plays the album from this row, like a library track list.
            onClick={playable ? () => onPlayFrom(t.position) : undefined}
            onContextMenu={(e) => {
              if (!playable) return
              e.preventDefault()
              onMenu(t.position, e.clientX, e.clientY)
            }}
            // Drag to the queue panel, like a library track. The queue gives
            // it a row on drop.
            draggable={playable}
            onDragStart={(e) => {
              e.dataTransfer.effectAllowed = 'copy'
              e.dataTransfer.setData(
                WISHLIST_DRAG_TYPE,
                encodeWishlistDrag({
                  tralbum_id: item.tralbum_id,
                  tralbum_type: item.tralbum_type,
                  position: t.position
                })
              )
            }}
          >
            <span />
            <span className="track-row-num">{t.track_num}</span>
            <span className="track-row-title-cell">
              <span className="track-row-title">{t.title}</span>
              {label && <span className="wishlist-track__status">{label}</span>}
            </span>
            <span />
            <span className="track-row-duration">{t.duration ? formatTime(t.duration) : ''}</span>
          </li>
        )
      })}
    </ul>
  )
}

function Refusal({
  status,
  retryAfter,
  receivedAt,
  onRetry
}: {
  status: string
  retryAfter: number
  receivedAt: number
  onRetry: () => void
}): React.JSX.Element {
  const left = useSecondsLeft(retryAfter, receivedAt)
  const canRetry = status !== 'no_link' && status !== 'host_blocked'
  return (
    <div className="wishlist-album__refusal" data-wishlist-refusal={status}>
      <span>{refusalLine(status)}</span>
      {canRetry && (
        <button
          className="wishlist-album__retry"
          onClick={onRetry}
          disabled={left > 0}
          data-retry-in={left}
        >
          {left > 0 ? `Try again in ${left}s` : 'Try again'}
        </button>
      )}
    </div>
  )
}

export function WishlistAlbumView(): React.JSX.Element | null {
  const selected = useStore((s) => s.wishlist.selected)
  const items = useStore((s) => s.wishlist.items)
  const closeWishlistItem = useStore((s) => s.closeWishlistItem)
  const loadWishlistTracks = useStore((s) => s.loadWishlistTracks)
  const queueWishlist = useStore((s) => s.queueWishlist)
  const wishlistTrack = useStore((s) => s.wishlistTrack)
  const [menu, setMenu] = useState<{ track: Track; x: number; y: number } | null>(null)
  const { request: requestRemove, prompt: removePrompt } = useWishlistRemove()
  const item = selected ? items.find((i) => sameWishlistItem(i, selected)) : undefined
  const entry = useStore((s) => (item ? s.wishlistTracks[wishlistKey(item)] : undefined))
  // One queue action at a time: each one may fetch the album page.
  const [busy, setBusy] = useState(false)

  useEffect(() => {
    if (item) void loadWishlistTracks(item)
    // The pair is the identity; the object is rebuilt on every snapshot.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [item?.tralbum_id, item?.tralbum_type, loadWishlistTracks])

  // setWishlist closes the page when its row leaves the wishlist, so this only
  // covers the render between the two.
  if (!item) return null

  const data = entry?.data ?? null
  const buyUrl = data?.buy_url ?? null
  const retry = (): void => void loadWishlistTracks(item, true)
  // No dead buttons: only a loaded list with something streamable can play.
  const canPlay =
    data !== null && data.status === 'ok' && data.tracks.some((t) => t.status === 'playable')
  const run = (mode: 'play' | 'next' | 'queue', fromPosition?: number): void => {
    if (busy) return
    setBusy(true)
    void queueWishlist(item, mode, { fromPosition }).finally(() => setBusy(false))
  }
  // The library track menu, given the track once it has a row: play next, add
  // to queue, favorites and playlists all work on a real id.
  const openRowMenu = (position: number, x: number, y: number): void => {
    if (busy) return
    setBusy(true)
    void wishlistTrack(item, position)
      .then((track) => track && setMenu({ track, x, y }))
      .finally(() => setBusy(false))
  }

  const renderBody = (): React.JSX.Element => {
    if (!entry || (entry.loading && !data)) {
      return <div className="wishlist-album__note">Loading the track list…</div>
    }
    if (entry.failed) {
      return (
        <Refusal
          status="unavailable"
          retryAfter={0}
          receivedAt={entry.receivedAt}
          onRetry={retry}
        />
      )
    }
    if (data && data.status !== 'ok') {
      return (
        <Refusal
          status={data.status}
          retryAfter={data.retry_after}
          receivedAt={entry.receivedAt}
          onRetry={retry}
        />
      )
    }
    if (data && data.tracks.length === 0) {
      return <div className="wishlist-album__note">Bandcamp lists no tracks for this one.</div>
    }
    return data ? (
      <TrackRows data={data} item={item} onPlayFrom={(p) => run('play', p)} onMenu={openRowMenu} />
    ) : (
      <></>
    )
  }

  // The Library's "year · duration" line. No release date is stored for a
  // wishlist record (KAMP-819), so it's the kind and the total length.
  const totalDuration = (data?.tracks ?? []).reduce((s, t) => s + (t.duration || 0), 0)
  const kindLine = [
    item.tralbum_type === 't' ? 'Track' : 'Album',
    totalDuration > 0 ? formatLongDuration(totalDuration) : ''
  ]
    .filter(Boolean)
    .join(' · ')

  // KAMP-818: the Library album page's layout (shared AlbumHero and
  // AlbumPlayControls, the track-list-* classes), minus everything that edits
  // a record you own.
  return (
    <div
      className="track-list-view wishlist-album"
      style={{ '--hero-height-pct': HERO_DEFAULT } as React.CSSProperties}
      data-wishlist-open={wishlistKey(item)}
    >
      <AlbumHero src={wishlistArtUrl(item)} />

      <nav className="breadcrumb" aria-label="Navigation">
        <button className="wishlist-album__back" onClick={closeWishlistItem}>
          Wishlist
        </button>
        <span className="breadcrumb-sep" aria-hidden="true">
          ›
        </span>
        <span>{item.item_title}</span>
      </nav>

      <div className="track-list-identity">
        <div className="track-list-identity-text">
          <h1 className="track-list-album-title">{item.item_title}</h1>
          <h2 className="track-list-album-artist">{item.band_name}</h2>
          <div className="track-list-album-year">{kindLine}</div>
        </div>
        <div className="album-controls-group">
          <div className="streaming-controls wishlist-album__actions">
            {buyUrl && (
              <button
                className="wishlist-album__buy"
                data-buy-url={buyUrl}
                onClick={() => window.api.openExternal(buyUrl)}
              >
                Buy
              </button>
            )}
            {/* KAMP-811: on success the wishlist push closes this page. */}
            <button
              className="album-secondary-btn wishlist-album__remove"
              data-wishlist-action="remove"
              aria-label="Remove from wishlist"
              onClick={() => requestRemove(item)}
            >
              Remove
            </button>
          </div>
          {/* No dead buttons: shown only when something here can stream. */}
          {canPlay && (
            <AlbumPlayControls
              onQueue={() => run('queue')}
              onPlayNext={() => run('next')}
              onPlay={() => run('play')}
              disabled={busy}
              extras={{
                queue: { 'data-wishlist-action': 'queue' },
                next: { 'data-wishlist-action': 'next' },
                play: { 'data-wishlist-action': 'play' }
              }}
            />
          )}
        </div>
      </div>

      <div className="track-list-divider" />

      <div className="track-list-body">{renderBody()}</div>
      {menu && (
        <TrackContextMenu x={menu.x} y={menu.y} track={menu.track} onClose={() => setMenu(null)} />
      )}
      {removePrompt}
    </div>
  )
}
