/**
 * "Last free listen" (KAMP-814). Bandcamp lets you stream an unowned track a
 * few times, then asks you to buy it. Its web player nudges when you START the
 * play that reaches the limit, and lets that play happen; this does the same,
 * for a wishlist track on the main queue. Non-blocking, and dismissible per
 * track. Buy opens the record's wishlist page, where the vetted [Buy] lives,
 * rather than adding a second way to open an external URL.
 */

import React, { useState } from 'react'
import { useStore } from '../store'
import { streamingNudge } from '../../../shared/wishlistView'

export function StreamingLimitNudge(): React.JSX.Element | null {
  const limit = useStore((s) => s.player.streaming_limit)
  const trackId = useStore((s) => s.player.current_track?.id ?? null)
  const openWishlistRelease = useStore((s) => s.openWishlistRelease)
  const [dismissed, setDismissed] = useState<number | null>(null)

  if (trackId === null || dismissed === trackId) return null
  if (streamingNudge(limit) !== 'last' || !limit) return null

  return (
    <div className="streaming-nudge" role="status" data-streaming-nudge={trackId}>
      <span className="streaming-nudge__text">
        Last free listen of this one. Bandcamp asks you to buy after {limit.limit}{' '}
        {limit.limit === 1 ? 'play' : 'plays'}.
      </span>
      <button
        className="streaming-nudge__buy"
        onClick={() =>
          openWishlistRelease({ tralbum_id: limit.tralbum_id, tralbum_type: limit.tralbum_type })
        }
      >
        Buy
      </button>
      <button
        className="streaming-nudge__close"
        aria-label="Dismiss"
        onClick={() => setDismissed(trackId)}
      >
        ×
      </button>
    </div>
  )
}
