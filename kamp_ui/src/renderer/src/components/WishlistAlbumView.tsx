/**
 * One open wishlist item (KAMP-807). The header and the way back to the grid
 * live here; KAMP-808 adds the track list, the [Buy] pill and play actions.
 */

import React from 'react'
import { useStore } from '../store'
import { sameWishlistItem, wishlistKey } from '../../../shared/wishlistView'
import { WishlistCover } from './WishlistView'

export function WishlistAlbumView(): React.JSX.Element | null {
  const selected = useStore((s) => s.wishlist.selected)
  const items = useStore((s) => s.wishlist.items)
  const closeWishlistItem = useStore((s) => s.closeWishlistItem)
  const item = selected ? items.find((i) => sameWishlistItem(i, selected)) : undefined
  // setWishlist closes the page when its row leaves the wishlist, so this only
  // covers the render between the two.
  if (!item) return null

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
        </div>
      </div>
    </div>
  )
}
