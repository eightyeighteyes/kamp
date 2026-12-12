/**
 * Wishlist view (KAMP-807): the user's Bandcamp wishlist, or one open item.
 *
 * Rows come from the daemon's persisted wishlist (KAMP-806) and never trigger a
 * Bandcamp request from here. Like the Playlists view, there's no wrapper: the
 * grid and the album page are direct children of .main-content (the active
 * .view-pane is display:contents).
 */

import React, { useEffect, useMemo, useState } from 'react'
import { useStore } from '../store'
import { wishlistArtUrl } from '../api/client'
import type { WishlistItem } from '../api/client'
import {
  formatWishlistAge,
  isWishlistStale,
  parseWishlistSort,
  sortWishlist,
  wishlistKey,
  wishlistPaneState
} from '../../../shared/wishlistView'
import type { SortDir, WishlistSort } from '../../../shared/wishlistView'
import { SortControl } from './SortControl'
import { WISHLIST_DRAG_TYPE, encodeWishlistDrag } from '../../../shared/wishlistTrack'
import { WishlistAlbumView } from './WishlistAlbumView'
import { WishlistItemMenu } from './WishlistItemMenu'
import { useWishlistRemove } from '../hooks/useWishlistRemove'
import { useRetainedScroll } from '../hooks/useRetainedScroll'

// The stale note has to appear on its own while the view stays open, so the
// clock it compares against ticks each minute.
const CLOCK_TICK_MS = 60_000

// KAMP-819: the Library's options, minus Release Date (the wishlist stores none).
const WISHLIST_SORT_OPTIONS: { key: WishlistSort; label: string }[] = [
  { key: 'artist', label: 'Artist' },
  { key: 'album', label: 'Album' },
  { key: 'date_added', label: 'Date Added' },
  { key: 'last_played', label: 'Last Played' },
  { key: 'most_played', label: 'Most Played' }
]

// Per viewer, like the Playlists grid's sort: nothing else needs it.
const WISHLIST_SORT_KEY = 'kamp:wishlist-sort'

function loadWishlistSort(): { order: WishlistSort; dir: SortDir } {
  try {
    return parseWishlistSort(localStorage.getItem(WISHLIST_SORT_KEY))
  } catch {
    return parseWishlistSort(null)
  }
}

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
  const [menu, setMenu] = useState<{ x: number; y: number } | null>(null)
  const identity = { tralbum_id: item.tralbum_id, tralbum_type: item.tralbum_type }
  // Held here, not in the menu: the menu closes before the prompt opens.
  const { request: requestRemove, prompt: removePrompt } = useWishlistRemove()
  return (
    <>
      <div
        className="album-card"
        tabIndex={0}
        data-wishlist-key={wishlistKey(item)}
        onClick={open}
        onKeyDown={(e) => e.key === 'Enter' && open()}
        onContextMenu={(e) => {
          e.preventDefault()
          setMenu({ x: e.clientX, y: e.clientY })
        }}
        // Drag the release to the queue panel, like a library album card.
        draggable
        onDragStart={(e) => {
          e.dataTransfer.effectAllowed = 'copy'
          e.dataTransfer.setData(WISHLIST_DRAG_TYPE, encodeWishlistDrag(identity))
        }}
      >
        <WishlistCover item={item} />
        {item.tralbum_type === 't' && <div className="wishlist-track-badge">Track</div>}
        <div className="album-info">
          <div className="album-title">{item.item_title}</div>
          <div className="album-artist">{item.band_name}</div>
        </div>
      </div>
      {/* Outside the card: the menu portals, but React events still bubble
          through the component tree, and a click there must not open the card. */}
      {menu && (
        <WishlistItemMenu
          x={menu.x}
          y={menu.y}
          item={identity}
          onClose={() => setMenu(null)}
          onRemove={requestRemove}
        />
      )}
      {removePrompt}
    </>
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
  // KAMP-819: the wishlist's own sort, never the Library's store fields, so
  // sorting one can't change the other.
  const [sort, setSort] = useState(loadWishlistSort)
  const chooseSort = (next: { order: WishlistSort; dir: SortDir }): void => {
    setSort(next)
    try {
      localStorage.setItem(WISHLIST_SORT_KEY, JSON.stringify(next))
    } catch {
      // A sort that doesn't persist is still a sort.
    }
  }
  const sorted = useMemo(() => sortWishlist(items, sort.order, sort.dir), [items, sort])
  // KAMP-827: the grid unmounts while an album is open; back lands where it
  // was. Lazy art needs nothing extra: the cards are on screen before paint,
  // so the browser loads their covers as it would after a scroll.
  const containerRef = useRetainedScroll<HTMLDivElement>('wishlist')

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
        {sorted.map((item) => (
          <WishlistCard key={wishlistKey(item)} item={item} />
        ))}
      </div>
    )
  }

  return (
    <div className="album-grid-container" data-wishlist-state={state} ref={containerRef}>
      {state === 'items' && (
        <div className="album-grid-toolbar" data-wishlist-sort={`${sort.order}:${sort.dir}`}>
          <SortControl
            value={sort.order}
            options={WISHLIST_SORT_OPTIONS}
            dir={sort.dir}
            onChange={(key) => chooseSort({ ...sort, order: key as WishlistSort })}
            onDirChange={(dir) => chooseSort({ ...sort, dir })}
          />
        </div>
      )}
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
