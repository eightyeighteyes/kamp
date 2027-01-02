import React, { useId, useRef, useState } from 'react'
import { useTooltip } from '../hooks/useTooltip'
import type { GridField } from '../../../shared/advancedEdit'
import { handleCellKey } from './cellKeys'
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

  const onKeyDown = (e: React.KeyboardEvent<HTMLElement>): void =>
    handleCellKey(e, {
      field,
      typing,
      changed: changed && !readOnly,
      commit,
      revert: () => {
        setTyped(null)
        if (changed) onRevert()
      },
      onLeave,
      onUndo,
      onRedo
    })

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
          data-cell=""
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
