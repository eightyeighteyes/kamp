import React from 'react'
import { useStore } from '../store'
import { useSecondsLeft } from '../hooks/useSecondsLeft'
import { useTooltip } from '../hooks/useTooltip'
import { TOOLTIPS } from '../tooltipStrings'
import { acceptBlock } from '../../../shared/reviewActions'
import type { KeyAction } from '../../../shared/reviewActions'
import type { ReviewEntry } from '../../../shared/reviewEntry'
import { failedTracks } from '../../../shared/reviewView'

function ActionButton({
  action,
  label,
  keyName,
  hint,
  primary = false,
  off = false,
  describedBy,
  onRun
}: {
  action: KeyAction
  label: string
  keyName: string
  hint: string
  primary?: boolean
  off?: boolean
  describedBy?: string
  onRun: (action: KeyAction) => void
}): React.JSX.Element {
  const tooltip = useTooltip()
  return (
    <button
      className={`album-secondary-btn review-action${primary ? ' review-action--primary' : ''}`}
      data-review-action={action}
      aria-label={`${label} (${keyName})`}
      // Not `disabled`: Accept is briefly off while the next album loads, and a
      // disabled button drops the focus of whoever pressed it. Pressing it
      // then says why.
      aria-disabled={off}
      aria-describedby={describedBy}
      onClick={() => onRun(action)}
      {...tooltip(hint)}
    >
      {label}
    </button>
  )
}

/**
 * What can be done with the album on screen, or with the selected range. The
 * keys do the same through the same *onRun* (NeedsReviewView).
 */
export function ReviewActions({
  id,
  entry,
  onRun
}: {
  id: number
  entry: ReviewEntry
  onRun: (action: KeyAction) => void
}): React.JSX.Element {
  const dismissed = useStore((s) => s.reviews.filter === 'dismissed')
  const busy = useStore((s) => id in s.reviews.busy)
  const count = useStore((s) => s.reviews.range.length)
  const left = useSecondsLeft(entry.item?.musicbrainz.retry_after ?? 0, entry.receivedAt)
  if (dismissed) {
    return (
      <div className="review-actions" role="group" aria-label="Actions">
        <ActionButton
          action="restore"
          label="Restore"
          keyName="R"
          hint={TOOLTIPS.REVIEW_RESTORE}
          primary
          off={busy}
          onRun={onRun}
        />
      </div>
    )
  }
  const many = count > 1
  const why = many ? null : acceptBlock(entry, left, busy)
  // "Still loading" comes and goes within a blink on every step down the list.
  const reason = entry.item ? why : null
  const retry = entry.item !== null && failedTracks(entry.item).failed.length > 0
  const of = (label: string): string => (many ? `${label} ${count}` : label)
  return (
    <div className="review-actions" role="group" aria-label="Actions">
      <ActionButton
        action="accept"
        label={retry && !many ? 'Retry' : of('Accept')}
        keyName="Enter"
        hint={TOOLTIPS.REVIEW_ACCEPT}
        primary
        off={why !== null}
        describedBy={reason ? 'review-accept-reason' : undefined}
        onRun={onRun}
      />
      <ActionButton
        action="edit"
        label="Edit"
        keyName="E"
        hint={TOOLTIPS.REVIEW_EDIT}
        onRun={onRun}
      />
      <ActionButton
        action="skip"
        label={of('Skip')}
        keyName="S"
        hint={TOOLTIPS.REVIEW_SKIP}
        off={!many && busy}
        onRun={onRun}
      />
      <ActionButton
        action="dismiss"
        label={of('Dismiss')}
        keyName="D"
        hint={TOOLTIPS.REVIEW_DISMISS}
        off={!many && busy}
        onRun={onRun}
      />
      {reason && (
        <span className="review-actions__reason" id="review-accept-reason">
          {reason}
        </span>
      )}
    </div>
  )
}
