import React from 'react'
import { UNDO_TOAST_MS } from '../../../shared/toastTimes'

type Props = {
  text: string
  /** Without it the toast is a plain message. */
  onUndo?: () => void
  /** The bar shrinks over this long; the caller owns the timer. */
  ttl?: number
  /** False where something else already tells screen readers. */
  live?: boolean
}

// The bottom-right toast with an Undo button: the album page's rename toast,
// extracted for Needs Review (KAMP-847).
export function UndoToast({
  text,
  onUndo,
  ttl = UNDO_TOAST_MS,
  live = true
}: Props): React.JSX.Element {
  return (
    <div className="album-rename-toast" role={live ? 'status' : undefined}>
      <span className="album-rename-toast-text">{text}</span>
      {onUndo && (
        <button className="album-rename-toast-undo" onClick={onUndo}>
          Undo
        </button>
      )}
      <div className="album-rename-toast-bar" style={{ animationDuration: `${ttl}ms` }} />
    </div>
  )
}
