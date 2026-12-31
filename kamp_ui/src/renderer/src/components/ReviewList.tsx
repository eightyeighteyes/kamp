import React from 'react'
import { useStore } from '../store'
import { useTooltip } from '../hooks/useTooltip'
import { TOOLTIPS } from '../tooltipStrings'
import {
  albumLabel,
  artistLabel,
  confidencePercent,
  differText,
  flattenGroups,
  optionLabel,
  reasonDetail,
  reviewPaneState
} from '../../../shared/reviewView'
import type { ReviewRow } from '../../../shared/reviewView'
import { ReasonChip } from './ReasonChip'
import { ReviewArt } from './ReviewArt'

// A row has room for two reasons. They come most severe first, so the first
// one is the group the row is in; the detail lists them all.
const ROW_REASONS = 2

function Confidence({ value }: { value: number | null }): React.JSX.Element {
  const tooltip = useTooltip()
  const percent = confidencePercent(value)
  return (
    <span className="review-row__confidence" {...tooltip(TOOLTIPS.REVIEW_CONFIDENCE)}>
      <span className="review-row__percent">{percent === null ? '–' : `${percent}%`}</span>
      {percent !== null && (
        <span className="review-row__bar">
          <span className="review-row__fill" style={{ width: `${percent}%` }} />
        </span>
      )}
    </span>
  )
}

function Row({
  row,
  selected,
  onSelect
}: {
  row: ReviewRow
  selected: boolean
  onSelect: (id: number) => void
}): React.JSX.Element {
  return (
    <div
      className={`review-row${selected ? ' review-row--selected' : ''}`}
      role="option"
      aria-selected={selected}
      aria-label={optionLabel(row)}
      tabIndex={selected ? 0 : -1}
      data-review-id={row.id}
      onClick={() => onSelect(row.id)}
    >
      <ReviewArt row={row} className="review-row__art" />
      <span className="review-row__text">
        <span className="review-row__name">
          {artistLabel(row)} – {albumLabel(row)}
        </span>
        <span className="review-row__facts">
          {row.reasons.slice(0, ROW_REASONS).map((r) => (
            <ReasonChip key={r.code} tone="warning" description={reasonDetail(r.code)}>
              {r.text}
            </ReasonChip>
          ))}
          <span className="review-row__differ">{differText(row.differing_fields)}</span>
        </span>
      </span>
      <Confidence value={row.confidence} />
    </div>
  )
}

function lastChecked(receivedAt: number): string {
  const at = new Date(receivedAt * 1000)
  return `Last checked ${at.toLocaleTimeString([], { hour: 'numeric', minute: '2-digit' })}`
}

export function ReviewList({ onSelect }: { onSelect: (id: number) => void }): React.JSX.Element {
  const { filter, groups, loaded, failed, receivedAt, selectedId } = useStore((s) => s.reviews)
  const loadReviews = useStore((s) => s.loadReviews)
  const setReviewFilter = useStore((s) => s.setReviewFilter)
  const tooltip = useTooltip()
  const dismissed = filter === 'dismissed'
  const state = reviewPaneState({ loaded, failed, rowCount: flattenGroups(groups).length })
  const retry = (
    <button className="album-secondary-btn" onClick={() => void loadReviews()}>
      Try again
    </button>
  )

  return (
    <div className="review-list" data-review-state={state}>
      <div className="review-list__header">
        <h1 className="review-list__title">Needs Review</h1>
        <button
          className="mb-filter__btn"
          aria-pressed={dismissed}
          onClick={() => setReviewFilter(dismissed ? 'open' : 'dismissed')}
          {...tooltip(TOOLTIPS.REVIEW_DISMISSED)}
        >
          Dismissed
        </button>
      </div>
      {state === 'rows' && failed && (
        <div className="review-list__note" role="status">
          Couldn’t refresh this list. {retry}
        </div>
      )}
      {state === 'loading' && (
        <div className="review-list__skeleton" aria-label="Loading reviews" role="status">
          {Array.from({ length: 6 }, (_, i) => (
            <div key={i} className="review-skeleton review-skeleton--row" />
          ))}
        </div>
      )}
      {state === 'failed' && (
        <div className="review-empty" role="status">
          <p className="review-empty__title">Couldn’t load your reviews</p>
          {retry}
        </div>
      )}
      {state === 'empty' && (
        <div className="review-empty" role="status">
          <p className="review-empty__title">
            {dismissed ? 'Nothing dismissed' : 'Nothing to review'}
          </p>
          <p className="review-empty__text">{lastChecked(receivedAt)}</p>
        </div>
      )}
      {state === 'rows' && (
        <div className="review-list__rows" role="listbox" aria-label="Albums to review">
          {groups.map((g, i) => (
            <div
              key={g.reason}
              className="review-group"
              role="group"
              aria-labelledby={`review-group-${i}`}
            >
              <div className="review-group__label" id={`review-group-${i}`}>
                {g.text || 'Other'} ({g.items.length})
              </div>
              {g.items.map((row) => (
                <Row key={row.id} row={row} selected={row.id === selectedId} onSelect={onSelect} />
              ))}
            </div>
          ))}
        </div>
      )}
    </div>
  )
}
