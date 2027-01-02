// What the advanced grid's cells show beside their value (KAMP-851).

import React from 'react'
import { useTooltip } from '../hooks/useTooltip'
import { RetryIcon, WarnIcon } from './TransportIcons'

/** Put one cell back. Not a Tab stop: Escape in the cell does the same. */
export function CellReset({
  original,
  onClick
}: {
  original: string
  onClick: () => void
}): React.JSX.Element {
  return (
    <button
      type="button"
      tabIndex={-1}
      className="adv-cell__tool adv-cell__reset"
      aria-label={`Put back ${original || 'empty'}`}
      onClick={onClick}
    >
      <RetryIcon size={12} />
    </button>
  )
}

export function CellWarning({ text }: { text: string }): React.JSX.Element {
  const tooltip = useTooltip()
  return (
    <span className="adv-cell__warn" role="img" aria-label={text} {...tooltip(text)}>
      <WarnIcon size={13} />
    </span>
  )
}
