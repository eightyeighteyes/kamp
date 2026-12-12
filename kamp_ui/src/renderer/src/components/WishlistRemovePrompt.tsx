/**
 * The prompt before removing a release whose tracks sit in playlists
 * (KAMP-811). Shown by useWishlistRemove.
 */

import React, { useEffect } from 'react'
import { createPortal } from 'react-dom'

const plural = (n: number, one: string): string => `${n} ${one}${n === 1 ? '' : 's'}`

export function WishlistRemovePrompt({
  tracks,
  playlists,
  onRemove,
  onCancel
}: {
  tracks: number
  playlists: number
  onRemove: () => void
  onCancel: () => void
}): React.JSX.Element {
  // A document listener, as every modal uses (KAMP-791 key order).
  useEffect(() => {
    const handler = (e: KeyboardEvent): void => {
      if (e.key === 'Escape') onCancel()
    }
    document.addEventListener('keydown', handler)
    return () => document.removeEventListener('keydown', handler)
  }, [onCancel])
  // A portal, like DuplicatePlaylistTrackModal: a card's transform would
  // otherwise clip the fixed backdrop (KAMP-547).
  return createPortal(
    <div className="modal-backdrop" role="presentation" onClick={onCancel}>
      <div
        className="modal collision-modal"
        role="dialog"
        aria-modal="true"
        aria-labelledby="wishlist-remove-title"
        data-wishlist-remove-prompt={`${tracks}/${playlists}`}
        onClick={(e) => e.stopPropagation()}
      >
        <h2 id="wishlist-remove-title" className="modal-title">
          Take it off your wishlist?
        </h2>
        <p className="modal-body">
          {plural(tracks, 'track')} from this record {tracks === 1 ? 'is' : 'are'} in{' '}
          {plural(playlists, 'playlist')}. they&apos;ll stay there, but you won&apos;t be able to
          play them.
        </p>
        <div className="modal-actions">
          <button
            className="modal-btn modal-btn--primary"
            data-wishlist-remove-confirm
            onClick={onRemove}
          >
            take it off
          </button>
          <button className="modal-btn" onClick={onCancel}>
            keep it
          </button>
        </div>
      </div>
    </div>,
    document.body
  )
}
