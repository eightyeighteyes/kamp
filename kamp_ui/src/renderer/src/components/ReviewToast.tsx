import React from 'react'
import { useStore } from '../store'
import { MESSAGE_TOAST_MS, UNDO_TOAST_MS } from '../../../shared/toastTimes'
import { UndoToast } from './UndoToast'

/**
 * What became of the user's Needs Review actions (KAMP-847). App renders it,
 * not the view: the queue keeps writing after the user moves to another tab,
 * and a failure must not land in a hidden pane.
 *
 * One live region says everything, so the toast itself is not one, or each
 * message would be read twice.
 */
export function ReviewToast(): React.JSX.Element {
  const said = useStore((s) => s.reviews.said)
  const shown = useStore((s) => s.reviews.toasts.shown)
  const undoReview = useStore((s) => s.undoReview)
  const undoKey = shown?.undoKey ?? null
  return (
    <>
      <div className="sr-only" role="status" data-review-said="">
        <span key={said.key}>{said.text}</span>
      </div>
      {shown && (
        <div className="review-toast" data-review-toast={undoKey === null ? 'message' : 'undo'}>
          <UndoToast
            key={shown.key}
            text={shown.text}
            ttl={undoKey === null ? MESSAGE_TOAST_MS : UNDO_TOAST_MS}
            onUndo={undoKey === null ? undefined : () => undoReview(undoKey)}
            live={false}
          />
        </div>
      )}
    </>
  )
}
