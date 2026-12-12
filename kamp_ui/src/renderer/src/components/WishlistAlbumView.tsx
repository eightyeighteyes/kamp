/**
 * One open wishlist item (KAMP-807/808): the header, the [Buy] pill, and the
 * album's track list, fetched when the page opens.
 *
 * Play, add-to-queue and play-next arrive with KAMP-809, which puts wishlist
 * tracks on the main queue; until then the list is read-only.
 */

import React, { useEffect, useState } from 'react'
import { useStore } from '../store'
import type { WishlistTracks } from '../api/client'
import {
  retrySecondsLeft,
  sameWishlistItem,
  trackStatusLabel,
  wishlistKey
} from '../../../shared/wishlistView'
import { formatTime } from '../utils/formatTime'
import { WishlistCover } from './WishlistView'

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

function TrackRows({ data }: { data: WishlistTracks }): React.JSX.Element {
  return (
    <ul className="track-rows wishlist-tracks" data-wishlist-tracks={data.tracks.length}>
      {data.tracks.map((t) => {
        const label = trackStatusLabel(t.status)
        return (
          <li
            key={`${t.track_num}:${t.title}`}
            className={`track-row wishlist-track${label ? ' track-row--preorder-unavailable' : ''}`}
            data-track-status={t.status}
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
  const item = selected ? items.find((i) => sameWishlistItem(i, selected)) : undefined
  const entry = useStore((s) => (item ? s.wishlistTracks[wishlistKey(item)] : undefined))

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
    return data ? <TrackRows data={data} /> : <></>
  }

  return (
    <div className="wishlist-album" data-wishlist-open={wishlistKey(item)}>
      <button className="wishlist-album__back" onClick={closeWishlistItem}>
        &lsaquo; Wishlist
      </button>
      <div className="wishlist-album__header">
        <WishlistCover item={item} className="album-art wishlist-album__art" />
        <div className="wishlist-album__meta">
          <div className="wishlist-album__kind">
            {item.tralbum_type === 't' ? 'Track' : 'Album'}
          </div>
          <h1 className="wishlist-album__title">{item.item_title}</h1>
          <div className="wishlist-album__artist">{item.band_name}</div>
          {buyUrl && (
            <button
              className="wishlist-album__buy"
              data-buy-url={buyUrl}
              onClick={() => window.api.openExternal(buyUrl)}
            >
              Buy
            </button>
          )}
        </div>
      </div>
      {renderBody()}
    </div>
  )
}
