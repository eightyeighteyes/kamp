/**
 * Wishlist view (KAMP-807): the user's Bandcamp wishlist, or one open item.
 *
 * Rows come from the daemon's persisted wishlist (KAMP-806) and never trigger a
 * Bandcamp request from here. Like the Playlists view, there's no wrapper: the
 * grid and the album page are direct children of .main-content (the active
 * .view-pane is display:contents).
 */

import React, { useEffect, useState } from 'react'
import { useStore } from '../store'
import { wishlistArtUrl } from '../api/client'
import type { WishlistItem } from '../api/client'
import {
  formatWishlistAge,
  isWishlistStale,
  wishlistKey,
  wishlistPaneState
} from '../../../shared/wishlistView'
import { WishlistAlbumView } from './WishlistAlbumView'

// The stale note has to appear on its own while the view stays open, so the
// clock it compares against ticks each minute.
const CLOCK_TICK_MS = 60_000

function useTickSeconds(): number {
  const [now, setNow] = useState(() => Date.now() / 1000)
  useEffect(() => {
    const id = setInterval(() => setNow(Date.now() / 1000), CLOCK_TICK_MS)
    return () => clearInterval(id)
  }, [])
  return now
}

export function WishlistCover({
  item,
  className = 'album-art'
}: {
  item: WishlistItem
  className?: string
}): React.JSX.Element {
  const [artLoaded, setArtLoaded] = useState(false)
  const src = wishlistArtUrl(item)
  return (
    <div className={`${className}${artLoaded ? ' has-art' : ''}`}>
      {src && (
        <img
          className="album-art-img"
          src={src}
          alt=""
          // A real wishlist is about a thousand rows, and each cold cover is a
          // CDN fetch in the daemon. Only ask for what scrolls into view.
          loading="lazy"
          onLoad={() => setArtLoaded(true)}
          onError={() => setArtLoaded(false)}
        />
      )}
    </div>
  )
}

function WishlistCard({ item }: { item: WishlistItem }): React.JSX.Element {
  const openWishlistItem = useStore((s) => s.openWishlistItem)
  const open = (): void => openWishlistItem(item)
  return (
    <div
      className="album-card"
      tabIndex={0}
      data-wishlist-key={wishlistKey(item)}
      onClick={open}
      onKeyDown={(e) => e.key === 'Enter' && open()}
    >
      <WishlistCover item={item} />
      {item.tralbum_type === 't' && <div className="wishlist-track-badge">Track</div>}
      <div className="album-info">
        <div className="album-title">{item.item_title}</div>
        <div className="album-artist">{item.band_name}</div>
      </div>
    </div>
  )
}

function WishlistGrid(): React.JSX.Element {
  const { items, walkedAt, loaded, receivedAt } = useStore((s) => s.wishlist)
  // A tick can be up to a minute old, and a snapshot stamped after it would
  // then age backwards ("2 days ago" for a three-day-old wishlist). The
  // snapshot's own arrival time is never earlier than its walk, so measure
  // from whichever is later.
  const now = Math.max(useTickSeconds(), receivedAt)
  const state = wishlistPaneState({ loaded, itemCount: items.length, walkedAt })

  const renderBody = (): React.JSX.Element => {
    if (state === 'loading') return <div className="album-grid-empty">Loading your wishlist…</div>
    if (state === 'not-loaded')
      return (
        <div className="album-grid-empty">
          Your wishlist hasn&rsquo;t been loaded yet. It updates after the next Bandcamp sync.
        </div>
      )
    if (state === 'empty')
      return (
        <div className="album-grid-empty">
          Nothing on your wishlist. Heart a record in the Crate, or on Bandcamp, and it shows up
          here.
        </div>
      )
    return (
      <div className="album-grid">
        {items.map((item) => (
          <WishlistCard key={wishlistKey(item)} item={item} />
        ))}
      </div>
    )
  }

  return (
    <div className="album-grid-container" data-wishlist-state={state}>
      {state === 'items' && isWishlistStale(walkedAt, now) && walkedAt !== null && (
        <div className="wishlist-stale-note" data-wishlist-stale="true">
          Last updated {formatWishlistAge(now - walkedAt)}. It refreshes after a Bandcamp sync.
        </div>
      )}
      {renderBody()}
    </div>
  )
}

export function WishlistView(): React.JSX.Element {
  const selected = useStore((s) => s.wishlist.selected)
  return selected ? <WishlistAlbumView /> : <WishlistGrid />
}
