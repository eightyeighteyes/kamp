import React from 'react'
import { useStore } from '../store'
import { ConfirmDialog } from './ConfirmDialog'
import { confirmText } from '../../../shared/reviewActions'

/**
 * The yes before several albums are accepted or dismissed at once (KAMP-847).
 * Closing hands the focus back to the list through the store's `focus`.
 */
export function ReviewConfirm(): React.JSX.Element | null {
  const confirm = useStore((s) => s.reviews.confirm)
  const confirmBatch = useStore((s) => s.confirmBatch)
  const cancelBatch = useStore((s) => s.cancelBatch)
  if (!confirm) return null
  return (
    <ConfirmDialog
      name={`review-${confirm.ids.length}`}
      {...confirmText(confirm.action, confirm.ids.length)}
      onConfirm={confirmBatch}
      onCancel={cancelBatch}
    />
  )
}
