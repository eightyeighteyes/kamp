import React, { useState } from 'react'
import { artUrl } from '../api/client'
import type { ReviewRow } from '../../../shared/reviewView'

// A review's cover, by one of its tracks: the album name may be blank, or be
// the very thing that is wrong. A missing cover leaves the empty square.
export function ReviewArt({
  row,
  className
}: {
  row: ReviewRow
  className: string
}): React.JSX.Element {
  // The track whose cover failed, not a flag: the same element is reused for
  // the next album, which must get its own try.
  const [failedFor, setFailedFor] = useState<number | null>(null)
  const trackId = row.art_track_id
  return (
    <span className={`review-art ${className}`}>
      {trackId !== null && failedFor !== trackId && (
        <img
          key={trackId}
          src={artUrl(row.album_artist, row.album, { trackId })}
          alt=""
          loading="lazy"
          onError={() => setFailedFor(trackId)}
        />
      )}
    </span>
  )
}
