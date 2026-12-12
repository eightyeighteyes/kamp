/**
 * Remove a release from the wishlist, asking first when it would leave
 * playlist entries behind (KAMP-811, the KAMP-804 "keep, dim" decision).
 *
 * One hook for the card menu and the album page, so the prompt and its rule
 * live in one place. With no playlist entries it removes straight away: a
 * removal from the Crate's heart never asked either.
 */

import React, { useState } from 'react'
import { useStore } from '../store'
import { getWishlistReferences } from '../api/client'
import type { WishlistIdentity } from '../../../shared/wishlistView'
import { WishlistRemovePrompt } from '../components/WishlistRemovePrompt'

type Pending = { item: WishlistIdentity; tracks: number; playlists: number }

export function useWishlistRemove(): {
  request: (item: WishlistIdentity) => void
  prompt: React.JSX.Element | null
} {
  const removeWishlistItem = useStore((s) => s.removeWishlistItem)
  const [pending, setPending] = useState<Pending | null>(null)

  const request = (item: WishlistIdentity): void => {
    void (async () => {
      let refs = { tracks: 0, playlists: 0 }
      try {
        refs = await getWishlistReferences(item.tralbum_id, item.tralbum_type)
      } catch {
        // Can't tell: ask, rather than leave dimmed entries unannounced.
        refs = { tracks: 1, playlists: 1 }
      }
      if (refs.playlists > 0) setPending({ item, ...refs })
      else void removeWishlistItem(item)
    })()
  }

  const prompt = pending ? (
    <WishlistRemovePrompt
      tracks={pending.tracks}
      playlists={pending.playlists}
      onCancel={() => setPending(null)}
      onRemove={() => {
        const { item } = pending
        setPending(null)
        void removeWishlistItem(item)
      }}
    />
  ) : null

  return { request, prompt }
}
