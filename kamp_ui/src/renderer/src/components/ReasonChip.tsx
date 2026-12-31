import React from 'react'
import { useTooltip } from '../hooks/useTooltip'

type Props = {
  children: React.ReactNode
  /** KAMP-846: `warning` draws an amber border; the text stays --text. */
  tone?: 'warning'
  /** KAMP-846: one sentence more, as a tooltip and an accessible description. */
  description?: string
}

// A small neutral pill for a short fact about a record ("Current", "Album").
// Text is --text, not --text-dim: dim-on-hover failed 4.5:1 in most palettes.
export function ReasonChip({ children, tone, description }: Props): React.JSX.Element {
  const tooltip = useTooltip()
  return (
    <span
      className={`mb-reason-chip${tone === 'warning' ? ' mb-reason-chip--warning' : ''}`}
      {...(description ? { 'aria-description': description, ...tooltip(description) } : {})}
    >
      {children}
    </span>
  )
}
