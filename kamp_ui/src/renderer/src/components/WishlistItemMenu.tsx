/**
 * The context menu for a Wishlist grid card (KAMP-809): the queue actions a
 * library album card has, for a release Kamp streams. Favorite and the
 * download items don't apply: a release has no album row, and it always
 * streams. Remove from Wishlist is KAMP-811.
 */

import React from 'react'
import { useStore } from '../store'
import type { WishlistIdentity } from '../../../shared/wishlistView'
import { useAddToPlaylist } from '../hooks/useAddToPlaylist'
import { ContextMenu } from './ContextMenu'
import { PlayIcon, PlayNextIcon, QueueAddIcon } from './TransportIcons'

const ICON_STYLE: React.CSSProperties = {
  marginRight: 6,
  verticalAlign: 'middle',
  flexShrink: 0,
  display: 'inline-flex'
}

export function WishlistItemMenu({
  x,
  y,
  item,
  onClose,
  onRemove
}: {
  x: number
  y: number
  item: WishlistIdentity
  onClose: () => void
  // The owner's useWishlistRemove().request: the prompt outlives this menu.
  onRemove: (item: WishlistIdentity) => void
}): React.JSX.Element {
  const queueWishlist = useStore((s) => s.queueWishlist)
  const wishlistPlayable = useStore((s) => s.wishlistPlayable)
  const selectPlaylist = useStore((s) => s.selectPlaylist)

  const { submenu, modal } = useAddToPlaylist({
    getIds: async () => (await wishlistPlayable(item)).map((t) => t.id),
    onClose,
    // Like the track menus (KAMP-795): the new playlist waits in Playlists
    // while the user stays on the wishlist.
    onCreated: selectPlaylist
  })

  const action = (mode: 'play' | 'next' | 'queue'): void => {
    onClose()
    void queueWishlist(item, mode)
  }

  return (
    <>
      {!modal && (
        <ContextMenu x={x} y={y} onClose={onClose}>
          <button
            className="track-context-menu-item"
            data-wishlist-menu="play"
            onClick={() => action('play')}
          >
            <span style={ICON_STYLE}>
              <PlayIcon size={12} />
            </span>
            Play
          </button>
          <button
            className="track-context-menu-item"
            data-wishlist-menu="next"
            onClick={() => action('next')}
          >
            <span style={ICON_STYLE}>
              <PlayNextIcon size={12} />
            </span>
            Play Next
          </button>
          <button
            className="track-context-menu-item"
            data-wishlist-menu="queue"
            onClick={() => action('queue')}
          >
            <span style={ICON_STYLE}>
              <QueueAddIcon size={12} />
            </span>
            Add to Queue
          </button>
          {submenu}
          <div className="track-context-menu-divider" />
          <button
            className="track-context-menu-item"
            data-wishlist-menu="remove"
            onClick={() => {
              onClose()
              onRemove(item)
            }}
          >
            Remove from Wishlist
          </button>
        </ContextMenu>
      )}
      {modal}
    </>
  )
}
