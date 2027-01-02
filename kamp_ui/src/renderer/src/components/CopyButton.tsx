import React from 'react'
import { useTooltip } from '../hooks/useTooltip'
import { TOOLTIPS } from '../tooltipStrings'

/** Puts *value* on the clipboard: the liner notes' and the grid's (KAMP-851). */
export function CopyButton({
  value,
  label,
  className,
  tabIndex
}: {
  value: string
  /** What is copied, as the button's name says it: "Copy <label>". */
  label: string
  className: string
  tabIndex?: number
}): React.JSX.Element {
  const tooltip = useTooltip()
  return (
    <button
      type="button"
      className={className}
      tabIndex={tabIndex}
      {...tooltip(TOOLTIPS.META_COPY)}
      aria-label={`Copy ${label}`}
      onClick={() => void navigator.clipboard.writeText(value)}
    >
      ⧉
    </button>
  )
}
