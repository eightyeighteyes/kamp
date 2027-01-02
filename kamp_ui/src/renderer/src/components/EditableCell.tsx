import React, { useId, useRef, useState } from 'react'
import { useTooltip } from '../hooks/useTooltip'
import { TOOLTIPS } from '../tooltipStrings'
import { FIELD } from '../../../shared/advancedEdit'
import type { GridField } from '../../../shared/advancedEdit'
import { handleCellKey } from './cellKeys'
import { CellReset, CellWarning } from './cellParts'
import { CopyButton } from './CopyButton'
import { PencilIcon } from './TransportIcons'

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
  /** A MusicBrainz ID: read-only until asked for, and it can be copied. */
  lockable?: boolean
  /** Why the value looks wrong, without stopping a save. */
  warning?: string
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
  lockable = false,
  warning,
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
  // A changed cell is one that was unlocked, whoever changed it (Set for all).
  const [unlocked, setUnlocked] = useState(false)
  const sealed = lockable && !unlocked && !changed
  const { kind } = FIELD[field]

  const unlock = (): void => {
    setUnlocked(true)
    inputRef.current?.focus()
  }

  const commit = (): void => {
    if (typed === null) return
    setTyped(null)
    onCommit(typed)
  }

  const onKeyDown = (e: React.KeyboardEvent<HTMLElement>): void => {
    if (e.key === 'F2' && sealed && !readOnly) {
      unlock()
      e.preventDefault()
      e.stopPropagation()
      return
    }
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
          data-cell=""
          value={preview ?? typed ?? value}
          readOnly={readOnly || sealed}
          aria-label={label}
          aria-invalid={problem !== null}
          aria-describedby={problem !== null ? problemId : undefined}
          inputMode={kind === 'number' || kind === 'total' ? 'numeric' : undefined}
          onChange={(e) => setTyped(e.target.value)}
          onBlur={commit}
          onKeyDown={onKeyDown}
        />
        {warning !== undefined && <CellWarning text={warning} />}
        {/* No tool is a Tab stop: F2 unlocks, and Escape puts back. */}
        {sealed && !readOnly && (
          <button
            type="button"
            tabIndex={-1}
            className="adv-cell__tool"
            data-unlock={field}
            aria-label={`Edit ${label}`}
            {...tooltip(TOOLTIPS.ADVANCED_UNLOCK)}
            onClick={unlock}
          >
            <PencilIcon size={12} />
          </button>
        )}
        {lockable && value !== '' && (
          <CopyButton value={value} label={label} className="adv-cell__tool" tabIndex={-1} />
        )}
        {changed && !readOnly && (
          <CellReset
            original={original}
            onClick={() => {
              onRevert()
              inputRef.current?.focus()
            }}
          />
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
