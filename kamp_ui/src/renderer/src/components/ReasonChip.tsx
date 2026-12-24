import React from 'react'

// A small neutral pill for a short fact about a record ("Current", "Album").
// Text is --text, not --text-dim: dim-on-hover failed 4.5:1 in most palettes.
export function ReasonChip({ children }: { children: React.ReactNode }): React.JSX.Element {
  return <span className="mb-reason-chip">{children}</span>
}
