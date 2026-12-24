import React from 'react'
import { SegmentedChoice } from './SegmentedChoice'
import { CHOICE_OPTIONS, describeDiff, isDiff, isOverridden } from '../../../shared/mbCompare'
import type { Choice } from '../../../shared/mbCompare'

type Props = {
  /** Visible label in the first column (a field name or a track number). */
  label: string
  /** Name used for assistive tech, e.g. "Album title" or "Track 3 title". */
  a11yName: string
  local: string
  mb: string
  choice: Choice
  /** Omit for a read-only row: no toggle is rendered. */
  onChoose?: (v: Choice) => void
  /** `sub` hangs off the row above it (the per-track artist row). */
  variant?: 'field' | 'sub'
  /**
   * When set, a blank value renders as this dimmed text. Left unset, a blank
   * value renders as nothing, which is what the track-title rows have always done.
   */
  emptyText?: string
  // ---- KAMP-844, all optional: unset, the row renders exactly as before ----
  /** Overrides `local !== mb`, for rows whose shown text isn't the compared value. */
  differs?: boolean
  /** Overrides the accessible name; a read-only row must not say "using ...". */
  description?: string
  /** A number difference that may mean a wrong pairing: drawn loudly. */
  loud?: boolean
  /** Short visible flag after the values, e.g. "Disc differs". */
  flag?: string
  /** Extra content under the values, e.g. the per-track breakdown. */
  children?: React.ReactNode
  /** Harness hook (`data-row`). */
  rowId?: string
}

// One local-versus-MusicBrainz comparison: label, choice toggle, the local
// value (struck through once MB's differing value is chosen) and the MB value
// (warning colour when it differs, safe colour when it matches).
export function FieldDiffRow({
  label,
  a11yName,
  local,
  mb,
  choice,
  onChoose,
  variant = 'field',
  emptyText,
  differs: differsOverride,
  description,
  loud,
  flag,
  children,
  rowId
}: Props): React.JSX.Element {
  const differs = differsOverride ?? isDiff(local, mb)
  const overridden = isOverridden(choice, differs)
  const show = (v: string): React.ReactNode =>
    v || (emptyText === undefined ? v : <em style={{ opacity: 0.4 }}>{emptyText}</em>)
  const sub = variant === 'sub'
  return (
    <div
      className={`mb-cmp-row${sub ? ' mb-cmp-row--sub' : ''}${loud ? ' mb-cmp-row--loud' : ''}`}
      role="group"
      aria-label={description ?? describeDiff(a11yName, local, mb, choice)}
      data-row={rowId}
    >
      <span className={`mb-cmp-row__label${sub ? ' mb-cmp-row__label--sub' : ''}`}>{label}</span>
      {onChoose && (
        <SegmentedChoice
          value={choice}
          onChange={onChoose}
          options={CHOICE_OPTIONS}
          groupLabel={`Choose ${a11yName} value`}
        />
      )}
      <div className="mb-cmp-row__values">
        {/* <del> carries "replaced" to assistive tech; the class keeps the visual. */}
        <span className={`mb-cmp-row__local${overridden ? ' mb-cmp-row__local--overridden' : ''}`}>
          {overridden ? <del>{show(local)}</del> : show(local)}
        </span>
        <span
          className={`mb-cmp-row__mb${differs ? ' mb-cmp-row__mb--diff' : ' mb-cmp-row__mb--same'}`}
        >
          {show(mb)}
        </span>
        {flag && <span className="mb-cmp-row__flag">{flag}</span>}
        {children}
      </div>
    </div>
  )
}
