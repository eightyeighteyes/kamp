import React from 'react'

type Props = {
  /** Zero-based position of the viewed candidate. */
  index: number
  count: number
  onSelect: (newIndex: number) => void
}

// Previous / "n / m" / next. Navigation only: any badge (the "Current" chip)
// is the caller's, so the header's DOM order stays the caller's call.
export function CandidateNav({ index, count, onSelect }: Props): React.JSX.Element | null {
  if (count <= 1) return null
  return (
    <div className="mb-modal__nav" role="group" aria-label="Switch candidate">
      <button
        className="mb-modal__nav-btn"
        type="button"
        aria-label="Previous candidate"
        disabled={index === 0}
        onClick={() => onSelect(index - 1)}
      >
        ‹
      </button>
      <span className="mb-modal__nav-count">
        {index + 1} / {count}
      </span>
      <button
        className="mb-modal__nav-btn"
        type="button"
        aria-label="Next candidate"
        disabled={index === count - 1}
        onClick={() => onSelect(index + 1)}
      >
        ›
      </button>
    </div>
  )
}
