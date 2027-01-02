// The keys of one cell of the advanced grid (KAMP-849), shared by its text,
// MusicBrainz ID and checkbox cells. What a key means is `cellKeyAction`; this
// does it.

import type React from 'react'
import { cellKeyAction } from '../../../shared/advancedEdit'
import type { GridField } from '../../../shared/advancedEdit'
import { ringStep } from '../../../shared/cellRing'

/** The cells of *from*'s own grid, in its column only when *field* is given. */
const cellsAround = (from: HTMLElement, field?: GridField): HTMLElement[] => {
  const column = field ? `[data-field="${field}"]` : ''
  return [...(from.closest('table')?.querySelectorAll<HTMLElement>(`[data-cell]${column}`) ?? [])]
}

const go = (to: HTMLElement | null): boolean => {
  if (!to) return false
  to.focus() // The blur stages the cell that is left.
  if (to instanceof HTMLInputElement) to.select()
  return true
}

export type CellKeys = {
  field: GridField
  /** The cell holds text that is not staged yet. */
  typing: boolean
  /** There is a staged value Escape would put back. */
  changed: boolean
  /** Stage what is typed, when Enter has no cell to move to. */
  commit: () => void
  revert: () => void
  /** Escape in a cell that has nothing to put back. */
  onLeave: () => void
  onUndo: () => void
  onRedo: () => void
}

/** Do what *e* means in a cell, and keep it from everything above if it did. */
export function handleCellKey(e: React.KeyboardEvent<HTMLElement>, cell: CellKeys): void {
  const action = cellKeyAction(e.nativeEvent, { typing: cell.typing, changed: cell.changed })
  if (action === null) return
  const from = e.currentTarget
  const { field } = cell
  if (action === 'next' || action === 'prev') {
    // At either end Tab is the browser's: it goes on to the buttons.
    if (!go(ringStep(cellsAround(from), from, action === 'next' ? 1 : -1))) return
  } else if (action === 'down' || action === 'up') {
    if (!go(ringStep(cellsAround(from, field), from, action === 'down' ? 1 : -1))) cell.commit()
  } else if (action === 'revert') cell.revert()
  else if (action === 'undo') cell.onUndo()
  else if (action === 'redo') cell.onRedo()
  else cell.onLeave()
  e.preventDefault()
  e.stopPropagation()
}
