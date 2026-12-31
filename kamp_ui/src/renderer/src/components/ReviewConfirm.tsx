import React, { useEffect, useRef } from 'react'
import { useStore } from '../store'
import { useDialogKeys } from '../hooks/useDialogKeys'
import { confirmText, isHeldPress } from '../../../shared/reviewActions'
import type { BatchAction } from '../../../shared/reviewActions'

/**
 * The yes before several albums are accepted or dismissed at once (KAMP-847).
 * App renders it, outside the view: React events bubble through a portal, and
 * the view's own keys would run underneath.
 *
 * Cancel has the focus, and a held key presses nothing: the Enter that opened
 * the dialog may still be down.
 */
function Dialog({ action, count }: { action: BatchAction; count: number }): React.JSX.Element {
  const confirmBatch = useStore((s) => s.confirmBatch)
  const cancelBatch = useStore((s) => s.cancelBatch)
  const dialogRef = useRef<HTMLDivElement>(null)
  const cancelRef = useRef<HTMLButtonElement>(null)
  useDialogKeys(dialogRef, (e) => {
    if (isHeldPress(e)) e.preventDefault()
    else if (e.key === 'Escape') {
      e.preventDefault()
      cancelBatch()
    }
  })
  // Closing hands the focus back to the list through the store's `focus`.
  useEffect(() => cancelRef.current?.focus(), [])
  const text = confirmText(action, count)
  return (
    <div className="modal-backdrop" role="presentation" onClick={cancelBatch}>
      <div
        className="modal collision-modal"
        role="alertdialog"
        aria-modal="true"
        aria-labelledby="review-confirm-title"
        aria-describedby="review-confirm-body"
        data-review-confirm={count}
        ref={dialogRef}
        onClick={(e) => e.stopPropagation()}
      >
        <h2 id="review-confirm-title" className="modal-title">
          {text.title}
        </h2>
        <p id="review-confirm-body" className="modal-body review-confirm__body">
          {text.body}
        </p>
        <div className="modal-actions">
          <button className="modal-btn" ref={cancelRef} onClick={cancelBatch}>
            Cancel
          </button>
          <button
            className="modal-btn modal-btn--primary"
            data-review-confirm-yes=""
            onClick={confirmBatch}
          >
            {text.confirm}
          </button>
        </div>
      </div>
    </div>
  )
}

export function ReviewConfirm(): React.JSX.Element | null {
  const confirm = useStore((s) => s.reviews.confirm)
  return confirm && <Dialog action={confirm.action} count={confirm.ids.length} />
}
