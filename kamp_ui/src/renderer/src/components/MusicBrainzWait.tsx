import React from 'react'
import { useSecondsLeft } from '../hooks/useSecondsLeft'

type Props = {
  /** Why MusicBrainz can't be asked, and what that means here. */
  children: React.ReactNode
  /** The daemon's wait in seconds, and when (epoch seconds) it said so. */
  retryAfter: number
  receivedAt: number
  /** The button's words; the seconds left are added while it waits. */
  label: string
  onRetry: () => void
  /** Announce the text. Off in a dialog that has a live region of its own. */
  live?: boolean
}

// MusicBrainz is limited or offline: say so, and offer to ask again once the
// wait is over. Needs Review and Re-check share it (KAMP-884).
export function MusicBrainzWait({
  children,
  retryAfter,
  receivedAt,
  label,
  onRetry,
  live = false
}: Props): React.JSX.Element {
  const left = useSecondsLeft(retryAfter, receivedAt)
  return (
    <div className="mb-warning-banner mb-warning-banner--action" data-review-limited="">
      {/* Only the text is live: a countdown in here is read out every second. */}
      <span role={live ? 'status' : undefined}>{children}</span>
      {/* aria-disabled, not disabled, so the focus stays while it counts. */}
      <button
        className="album-secondary-btn"
        type="button"
        aria-disabled={left > 0}
        data-retry-in={left}
        onClick={() => {
          if (left <= 0) onRetry()
        }}
      >
        {left > 0 ? `${label} in ${left}s` : label}
      </button>
    </div>
  )
}
