import React, { memo } from 'react'
import { useStore } from '../store'
import { useTooltip } from '../hooks/useTooltip'
import { TOOLTIPS } from '../tooltipStrings'
import { sittingView } from '../../../shared/reviewSitting'
import {
  albumLabel,
  artistLabel,
  confidencePercent,
  differText,
  failedTracks,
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

// Memoised: every toast and countdown changes the store, and a large library
// can list thousands.
const Row = memo(function Row({
  row,
  current,
  selected
}: {
  row: ReviewRow
  /** The one the detail shows, and the list's only tab stop. */
  current: boolean
  /** The current one, and any others in the range. */
  selected: boolean
}): React.JSX.Element {
  const selectReview = useStore((s) => s.selectReview)
  const selectReviewsTo = useStore((s) => s.selectReviewsTo)
  const busy = useStore((s) => s.reviews.busy[row.id])
  // A failure can arrive after the user has moved on, so the row shows it.
  const failed = useStore((s) => {
    const e = s.reviews.entries[row.id]
    return !!e && (e.problem !== '' || (!!e.item && failedTracks(e.item).failed.length > 0))
  })
  const state = busy === 'writing' ? 'Saving…' : busy ? 'Waiting…' : failed ? 'Not filed' : ''
  return (
    <div
      className={`review-row${selected ? ' review-row--selected' : ''}${busy ? ' review-row--busy' : ''}`}
      role="option"
      aria-selected={selected}
      aria-disabled={busy ? true : undefined}
      aria-label={[optionLabel(row), state].filter(Boolean).join(' ')}
      tabIndex={current ? 0 : -1}
      data-review-id={row.id}
      data-review-row-state={busy ?? (failed ? 'failed' : undefined)}
      onClick={(e) => (e.shiftKey ? selectReviewsTo(row.id) : selectReview(row.id, true))}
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
          {state && (
            <span
              className={`review-row__state${failed && !busy ? ' review-row__state--failed' : ''}`}
            >
              {busy === 'writing' && <span className="review-spinner" aria-hidden="true" />}
              {state}
            </span>
          )}
        </span>
      </span>
      <Confidence value={row.confidence} />
    </div>
  )
})

function lastChecked(receivedAt: number): string {
  const at = new Date(receivedAt * 1000)
  return `Last checked ${at.toLocaleTimeString([], { hour: 'numeric', minute: '2-digit' })}`
}

export function ReviewList(): React.JSX.Element {
  const reviews = useStore((s) => s.reviews)
  const { filter, groups, loaded, failed, receivedAt, selectedId, range } = reviews
  const { receipt, pending, count } = sittingView(reviews)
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
        {count && <span className="review-list__count">{count.text}</span>}
        <button
          className="mb-filter__btn"
          aria-pressed={dismissed}
          onClick={() => setReviewFilter(dismissed ? 'open' : 'dismissed')}
          {...tooltip(TOOLTIPS.REVIEW_DISMISSED)}
        >
          Dismissed
        </button>
      </div>
      {/* The count says it; the rule is the same thing drawn. */}
      {count && (
        <div className="review-list__rule" aria-hidden="true">
          <div className="review-list__filled" style={{ width: `${count.fraction * 100}%` }} />
        </div>
      )}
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
      {/* No role="status": the view's one live region says this. */}
      {receipt && (
        <div className={`review-empty${state === 'rows' ? ' review-cleared--above' : ''}`}>
          <p className="review-empty__title">{receipt.title}</p>
          <p className="review-empty__text">{receipt.tally}</p>
        </div>
      )}
      {state === 'empty' && !receipt && !pending && (
        <div className="review-empty" role="status">
          <p className="review-empty__title">
            {dismissed ? 'Nothing dismissed' : 'Nothing to review'}
          </p>
          <p className="review-empty__text">{lastChecked(receivedAt)}</p>
        </div>
      )}
      {state === 'rows' && (
        <div
          className="review-list__rows"
          role="listbox"
          aria-label="Albums to review"
          aria-multiselectable={!dismissed}
        >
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
                <Row
                  key={row.id}
                  row={row}
                  current={row.id === selectedId}
                  selected={row.id === selectedId || range.includes(row.id)}
                />
              ))}
            </div>
          ))}
        </div>
      )}
    </div>
  )
}
