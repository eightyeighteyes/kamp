import React, { useEffect, useState } from 'react'
import { createPortal } from 'react-dom'
import { recheckAlbumApply, recheckAlbumPreview } from '../api/client'
import {
  applyAllowed,
  fieldLabel,
  groupByFolder,
  resultSummary,
  type AlbumKey,
  type RecheckPlan,
  type RecheckResult
} from '../../../shared/recheck'

type Props = {
  albumArtist: string
  album: string
  onClose: () => void
  /** Called once Apply wrote something; the album key the repair leads to. */
  onApplied: (albumAfter: AlbumKey | null) => void
}

type State =
  | { phase: 'loading' }
  | { phase: 'preview'; plan: RecheckPlan }
  | { phase: 'applying'; plan: RecheckPlan }
  | { phase: 'done'; result: RecheckResult }
  | { phase: 'error'; message: string }

const shown = (value: string): string => (value === '' ? '(empty)' : value)

function PlanFiles({ plan }: { plan: RecheckPlan }): React.JSX.Element {
  return (
    <div className="recheck-modal__files">
      {groupByFolder(plan.files).map((group) => (
        <section key={group.folder} className="recheck-modal__group">
          <h3 className="recheck-modal__folder">{group.folder || 'Album folder'}</h3>
          <ul>
            {group.files.map((file) => (
              <li key={file.path} className="recheck-modal__file">
                <span className="recheck-modal__name">{file.name}</span>
                {file.changes.map((c) => (
                  <span key={c.field} className="recheck-modal__change">
                    {fieldLabel(c.field)}: <s>{shown(c.old)}</s> → {shown(c.new)}
                  </span>
                ))}
                {file.not_changed.map((n) => (
                  <span key={n.field} className="recheck-modal__kept">
                    {fieldLabel(n.field)} not changed: {n.reason}
                  </span>
                ))}
              </li>
            ))}
          </ul>
        </section>
      ))}
    </div>
  )
}

export function RecheckModal({ albumArtist, album, onClose, onApplied }: Props): React.JSX.Element {
  const [state, setState] = useState<State>({ phase: 'loading' })
  // Escape and the backdrop must not abandon a write half-way through the UI.
  const busy = state.phase === 'applying'

  useEffect(() => {
    const ctrl = new AbortController()
    recheckAlbumPreview(albumArtist, album, ctrl.signal).then(
      (plan) => setState({ phase: 'preview', plan }),
      (err: unknown) => {
        if (ctrl.signal.aborted) return
        setState({ phase: 'error', message: err instanceof Error ? err.message : String(err) })
      }
    )
    return () => ctrl.abort()
  }, [albumArtist, album])

  useEffect(() => {
    const handler = (e: KeyboardEvent): void => {
      if (e.key === 'Escape' && !busy) onClose()
    }
    document.addEventListener('keydown', handler)
    return () => document.removeEventListener('keydown', handler)
  }, [onClose, busy])

  const apply = (plan: RecheckPlan): void => {
    setState({ phase: 'applying', plan })
    recheckAlbumApply(albumArtist, album, plan.token).then(
      (result) => {
        setState({ phase: 'done', result })
        if (result.written.length > 0) onApplied(result.album_after)
      },
      (err: unknown) =>
        setState({ phase: 'error', message: err instanceof Error ? err.message : String(err) })
    )
  }

  let body: React.ReactNode
  let actions: React.ReactNode = (
    <button className="modal-btn modal-btn--primary" onClick={onClose}>
      Close
    </button>
  )
  if (state.phase === 'loading') {
    body = <p className="modal-body">Reading the album&apos;s files…</p>
  } else if (state.phase === 'error') {
    body = <p className="modal-body">{state.message}</p>
  } else if (state.phase === 'done') {
    const { result } = state
    body = (
      <div className="modal-body">
        <p>{resultSummary(result)}</p>
        {result.skipped.length + result.failed.length > 0 && (
          <ul className="recheck-modal__outcomes">
            {result.skipped.map((s) => (
              <li key={s.path}>
                {s.path}: {s.reason}
              </li>
            ))}
            {result.failed.map((f) => (
              <li key={f.path} className="recheck-modal__failed">
                {f.path}: {f.error}
              </li>
            ))}
          </ul>
        )}
      </div>
    )
  } else {
    const { plan } = state
    body = (
      <div className="modal-body">
        {plan.skip_reason ? (
          <p className="recheck-modal__banner">
            Kamp will leave this album alone: {plan.skip_reason}
          </p>
        ) : plan.change_count === 0 ? (
          <p>Nothing to change in {plan.file_count} files.</p>
        ) : (
          <p>
            {plan.change_count} {plan.change_count === 1 ? 'change' : 'changes'} in{' '}
            {plan.files.filter((f) => f.changes.length > 0).length} of {plan.file_count} files.
          </p>
        )}
        {plan.refused.length > 0 && (
          <p className="recheck-modal__refused">
            Not guessed: {plan.refused.map((r) => r.reason).join(', ')}
          </p>
        )}
        {!plan.skip && <PlanFiles plan={plan} />}
      </div>
    )
    actions = (
      <>
        <button className="modal-btn" onClick={onClose} disabled={busy}>
          Cancel
        </button>
        <button
          className="modal-btn modal-btn--primary"
          disabled={busy || !applyAllowed(plan)}
          onClick={() => apply(plan)}
        >
          {busy ? 'Applying…' : 'Apply'}
        </button>
      </>
    )
  }

  // Portal to body, as CollisionModal does (KAMP-547).
  return createPortal(
    <div className="modal-backdrop" role="presentation" onClick={() => !busy && onClose()}>
      <div
        className="modal recheck-modal"
        role="dialog"
        aria-modal="true"
        aria-labelledby="recheck-modal-title"
        onClick={(e) => e.stopPropagation()}
      >
        <h2 id="recheck-modal-title" className="modal-title">
          Re-check tags
        </h2>
        {body}
        <div className="modal-actions">{actions}</div>
      </div>
    </div>,
    document.body
  )
}
