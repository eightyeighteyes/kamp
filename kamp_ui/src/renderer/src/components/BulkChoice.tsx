import React from 'react'
import { useTooltip } from '../hooks/useTooltip'
import { TOOLTIPS } from '../tooltipStrings'
import type { Choice } from '../../../shared/mbCompare'
import type { BulkState } from '../../../shared/mbDialogState'

type Props = {
  /** Derived by the caller (`bulkState`), never stored. */
  value: BulkState
  onChoose: (c: Choice) => void
  /** Visible name of the scope, e.g. "All fields", "Album", "Tracks". */
  label: string
  /** "N differ" or "Loading…". */
  countText: string
  /** Until the release is hydrated: a choice made then would be lost (KAMP-844). */
  disabled: boolean
  /** Harness hook (`data-scope`). */
  scope: string
}

// All local | Mixed | All MusicBrainz for one scope. Kept apart from
// SegmentedChoice, whose markup KAMP-843 pinned: this one is horizontal, has
// three segments, a read-only middle and a count. Mixed is aria-disabled, not
// disabled, so it stays focusable and screen readers still announce its
// pressed state; clicking it does nothing.
export function BulkChoice({
  value,
  onChoose,
  label,
  countText,
  disabled,
  scope
}: Props): React.JSX.Element {
  const tooltip = useTooltip()
  const btn = (active: boolean): string => `mb-bulk__btn${active ? ' mb-bulk__btn--active' : ''}`
  return (
    <div className="mb-bulk" role="group" aria-label={`${label}: choose all`} data-scope={scope}>
      <span className="mb-bulk__label">{label}</span>
      <div className="mb-bulk__segments">
        <button
          type="button"
          className={btn(value === 'local')}
          aria-pressed={value === 'local'}
          aria-label={`All local: ${label}`}
          disabled={disabled}
          onClick={() => onChoose('local')}
          {...tooltip(TOOLTIPS.MB_ALL_LOCAL)}
        >
          All local
        </button>
        <button
          type="button"
          className={`${btn(value === 'mixed')} mb-bulk__btn--mixed`}
          aria-pressed={value === 'mixed'}
          aria-disabled="true"
          aria-label="Mixed: some local, some MusicBrainz"
          {...tooltip(TOOLTIPS.MB_MIXED)}
        >
          Mixed
        </button>
        <button
          type="button"
          className={btn(value === 'mb')}
          aria-pressed={value === 'mb'}
          aria-label={`All MusicBrainz: ${label}`}
          disabled={disabled}
          onClick={() => onChoose('mb')}
          {...tooltip(TOOLTIPS.MB_ALL_MB)}
        >
          All MusicBrainz
        </button>
      </div>
      <span className="mb-bulk__count">{countText}</span>
    </div>
  )
}
