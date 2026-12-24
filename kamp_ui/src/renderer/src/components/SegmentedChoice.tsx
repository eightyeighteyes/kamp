import React from 'react'

export type ChoiceOption<T extends string> = {
  value: T
  /** Visible text on the button. */
  label: string
  /** Accessible name. Must contain `label` so voice control ("click MB") still works. */
  ariaLabel: string
}

type Props<T extends string> = {
  value: T
  onChange: (v: T) => void
  options: readonly [ChoiceOption<T>, ChoiceOption<T>]
  /** Names the group for assistive tech, e.g. "Choose Album title value". */
  groupLabel: string
  disabled?: boolean
}

// A two-way vertical toggle (the dialog's Local / MB pill). Prop-driven: it
// owns no selection state, so a caller can drive one per row or one for all.
export function SegmentedChoice<T extends string>({
  value,
  onChange,
  options,
  groupLabel,
  disabled
}: Props<T>): React.JSX.Element {
  return (
    <div className="mb-toggle" role="group" aria-label={groupLabel}>
      {options.map((o) => (
        <button
          key={o.value}
          className={`mb-toggle__btn${value === o.value ? ' mb-toggle__btn--active' : ''}`}
          onClick={() => onChange(o.value)}
          type="button"
          aria-label={o.ariaLabel}
          aria-pressed={value === o.value}
          disabled={disabled}
        >
          {o.label}
        </button>
      ))}
    </div>
  )
}
