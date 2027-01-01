import React, { useId, useRef, useState } from 'react'
import { useTooltip } from '../hooks/useTooltip'
import { cellKeyAction } from '../../../shared/advancedEdit'
import type { GridField } from '../../../shared/advancedEdit'
import { ringStep } from '../../../shared/cellRing'
import { RetryIcon } from './TransportIcons'

type Props = {
  field: GridField
  /** Names the cell for assistive tech, e.g. "Track number, Song 1". */
  label: string
  /** The staged value, or the original while there is none. */
  value: string
  original: string
  changed: boolean
  /** Why the value can't be saved, or why it wasn't. */
  problem: string | null
  /** A value Auto-number would stage, shown in its place. */
  preview?: string
  readOnly: boolean
  onCommit: (text: string) => void
  onRevert: () => void
  /** Escape in a cell that has nothing to put back. */
  onLeave: () => void
  onUndo: () => void
  onRedo: () => void
}

/** The cells of *from*'s own grid, in its column only when *field* is given. */
const cellsAround = (from: HTMLInputElement, field?: GridField): HTMLInputElement[] => {
  const column = field ? `[data-field="${field}"]` : ''
  return [
    ...(from.closest('table')?.querySelectorAll<HTMLInputElement>(`.adv-cell-input${column}`) ?? [])
  ]
}

/**
 * One text cell of the advanced grid (KAMP-849). What is typed stays here until
 * the cell is left, and is then staged; nothing is saved from a cell.
 */
export function EditableCell({
  field,
  label,
  value,
  original,
  changed,
  problem,
  preview,
  readOnly,
  onCommit,
  onRevert,
  onLeave,
  onUndo,
  onRedo
}: Props): React.JSX.Element {
  // Null while the cell shows what is staged, so an undo or a save shows through.
  const [typed, setTyped] = useState<string | null>(null)
  const inputRef = useRef<HTMLInputElement>(null)
  const problemId = useId()
  const tooltip = useTooltip()
  const typing = typed !== null && typed !== value

  const commit = (): void => {
    if (typed === null) return
    setTyped(null)
    onCommit(typed)
  }

  const go = (to: HTMLInputElement | null): boolean => {
    if (!to) return false
    to.focus() // The blur stages this cell.
    to.select()
    return true
  }

  const onKeyDown = (e: React.KeyboardEvent<HTMLInputElement>): void => {
    const action = cellKeyAction(e.nativeEvent, { typing, changed: changed && !readOnly })
    if (action === null) return
    const from = e.currentTarget
    if (action === 'next' || action === 'prev') {
      // At either end Tab is the browser's: it goes on to the buttons.
      if (!go(ringStep(cellsAround(from), from, action === 'next' ? 1 : -1))) return
    } else if (action === 'down' || action === 'up') {
      if (!go(ringStep(cellsAround(from, field), from, action === 'down' ? 1 : -1))) commit()
    } else if (action === 'revert') {
      setTyped(null)
      if (changed) onRevert()
    } else if (action === 'undo') onUndo()
    else if (action === 'redo') onRedo()
    else onLeave()
    e.preventDefault()
    e.stopPropagation()
  }

  return (
    <td
      className={`adv-cell adv-cell--${field}${changed ? ' adv-cell--changed' : ''}${preview !== undefined ? ' adv-cell--preview' : ''}`}
    >
      <div
        className="adv-cell__box"
        {...(changed ? tooltip(`Was: ${original || 'empty'}`) : undefined)}
      >
        <input
          ref={inputRef}
          className="adv-cell-input"
          data-field={field}
          value={preview ?? typed ?? value}
          readOnly={readOnly}
          aria-label={label}
          aria-invalid={problem !== null}
          aria-describedby={problem !== null ? problemId : undefined}
          inputMode={field === 'track_number' || field === 'disc_number' ? 'numeric' : undefined}
          onChange={(e) => setTyped(e.target.value)}
          onBlur={commit}
          onKeyDown={onKeyDown}
        />
        {changed && !readOnly && (
          // Not a Tab stop: Escape in the cell does the same.
          <button
            type="button"
            tabIndex={-1}
            className="adv-cell__reset"
            aria-label={`Put back ${original || 'empty'}`}
            onClick={() => {
              onRevert()
              inputRef.current?.focus()
            }}
          >
            <RetryIcon size={12} />
          </button>
        )}
      </div>
      {problem !== null && (
        <div id={problemId} className="adv-cell__problem">
          {problem}
        </div>
      )}
    </td>
  )
}
