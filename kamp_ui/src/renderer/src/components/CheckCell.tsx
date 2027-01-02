import React, { useId, useRef } from 'react'
import { useTooltip } from '../hooks/useTooltip'
import type { GridField } from '../../../shared/advancedEdit'
import { CellReset } from './cellParts'
import { handleCellKey } from './cellKeys'

/**
 * A button, because the app's rule against mouse focus rings leaves inputs out,
 * and a real checkbox would show one on the next key.
 */
export function Checkbox({
  checked,
  buttonRef,
  ...props
}: {
  checked: boolean | 'mixed'
  buttonRef?: React.Ref<HTMLButtonElement>
} & React.ButtonHTMLAttributes<HTMLButtonElement>): React.JSX.Element {
  return (
    <button ref={buttonRef} type="button" role="checkbox" aria-checked={checked} {...props}>
      <span className="adv-strip__box" aria-hidden="true">
        {checked === 'mixed' ? '–' : checked ? '✓' : ''}
      </span>
    </button>
  )
}

/** A yes-or-no cell of the advanced grid (KAMP-851): the compilation flag. */
export function CheckCell({
  field,
  label,
  value,
  original,
  changed,
  problem,
  readOnly,
  onCommit,
  onRevert,
  onLeave,
  onUndo,
  onRedo
}: {
  field: GridField
  label: string
  /** '1' or ''. */
  value: string
  original: string
  changed: boolean
  problem: string | null
  readOnly: boolean
  onCommit: (text: string) => void
  onRevert: () => void
  onLeave: () => void
  onUndo: () => void
  onRedo: () => void
}): React.JSX.Element {
  const buttonRef = useRef<HTMLButtonElement>(null)
  const problemId = useId()
  const tooltip = useTooltip()

  const onKeyDown = (e: React.KeyboardEvent<HTMLElement>): void => {
    // Space presses the box, and must not reach the player's shortcuts.
    if (e.key === ' ') e.stopPropagation()
    else {
      handleCellKey(e, {
        field,
        typing: false,
        changed: changed && !readOnly,
        commit: () => undefined,
        revert: onRevert,
        onLeave,
        onUndo,
        onRedo
      })
    }
  }

  return (
    <td className={`adv-cell adv-cell--${field}${changed ? ' adv-cell--changed' : ''}`}>
      <div
        className="adv-cell__box"
        {...(changed ? tooltip(`Was: ${original ? 'checked' : 'unchecked'}`) : undefined)}
      >
        <Checkbox
          buttonRef={buttonRef}
          checked={value === '1'}
          className="adv-check"
          data-field={field}
          data-cell=""
          aria-label={label}
          aria-readonly={readOnly}
          aria-invalid={problem !== null}
          aria-describedby={problem !== null ? problemId : undefined}
          onClick={() => !readOnly && onCommit(value === '1' ? '' : '1')}
          onKeyDown={onKeyDown}
        />
        {changed && !readOnly && (
          <CellReset
            original={original ? 'checked' : 'unchecked'}
            onClick={() => {
              onRevert()
              buttonRef.current?.focus()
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
