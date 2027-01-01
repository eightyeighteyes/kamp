import React from 'react'
import { useStore } from '../store'
import { ConfirmDialog } from './ConfirmDialog'
import { changesText } from '../../../shared/advancedEdit'

/** Asked before anything that would drop the advanced grid's edits (KAMP-849). */
export function AdvancedLeave(): React.JSX.Element | null {
  const { draft, asking } = useStore((s) => s.advancedEdit)
  const { keep, discard } = useStore((s) => s.advanced)
  if (!asking || !draft) return null
  return (
    <ConfirmDialog
      name="advanced-leave"
      title={`Discard ${changesText(draft)}?`}
      body={
        draft.saving
          ? 'Kamp is still saving. This closes by itself when everything is written.'
          : 'They haven’t been saved to your files.'
      }
      cancel="Keep editing"
      confirm="Discard"
      onCancel={keep}
      onConfirm={discard}
    />
  )
}
