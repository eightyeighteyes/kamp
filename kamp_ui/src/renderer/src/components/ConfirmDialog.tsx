import React, { useEffect, useId, useRef } from 'react'
import { useDialogKeys } from '../hooks/useDialogKeys'
import { isHeldPress } from '../../../shared/reviewActions'

type Props = {
  /** Harness hook (`data-confirm`). */
  name: string
  title: string
  body: string
  cancel?: string
  confirm: string
  onCancel: () => void
  onConfirm: () => void
}

/**
 * A yes or no that holds every key until it is answered. App renders it,
 * outside the views: React events bubble through a portal, so a view's own keys
 * would run underneath, and a view that isn't showing would hide the question.
 *
 * Cancel has the focus, and a held key presses nothing: the key that opened the
 * dialog may still be down.
 */
export function ConfirmDialog({
  name,
  title,
  body,
  cancel = 'Cancel',
  confirm,
  onCancel,
  onConfirm
}: Props): React.JSX.Element {
  const id = useId()
  const dialogRef = useRef<HTMLDivElement>(null)
  const cancelRef = useRef<HTMLButtonElement>(null)
  useDialogKeys(dialogRef, (e) => {
    if (isHeldPress(e)) e.preventDefault()
    else if (e.key === 'Escape') {
      e.preventDefault()
      onCancel()
    }
  })
  // Where the focus goes afterwards is the caller's: it knows what closed.
  useEffect(() => cancelRef.current?.focus(), [])
  return (
    <div className="modal-backdrop" role="presentation" onClick={onCancel}>
      <div
        className="modal collision-modal"
        role="alertdialog"
        aria-modal="true"
        aria-labelledby={`${id}-title`}
        aria-describedby={`${id}-body`}
        data-confirm={name}
        ref={dialogRef}
        onClick={(e) => e.stopPropagation()}
      >
        <h2 id={`${id}-title`} className="modal-title">
          {title}
        </h2>
        <p id={`${id}-body`} className="modal-body confirm-dialog__body">
          {body}
        </p>
        <div className="modal-actions">
          <button className="modal-btn" ref={cancelRef} onClick={onCancel}>
            {cancel}
          </button>
          <button className="modal-btn modal-btn--primary" data-confirm-yes="" onClick={onConfirm}>
            {confirm}
          </button>
        </div>
      </div>
    </div>
  )
}
