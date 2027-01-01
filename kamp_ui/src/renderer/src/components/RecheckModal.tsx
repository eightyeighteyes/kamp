import React, { useEffect, useRef, useState } from 'react'
import { createPortal } from 'react-dom'
import { recheckAlbumPreview } from '../api/client'
import { useStore } from '../store'
import {
  MUSICBRAINZ_DOWN,
  SLOW_PREVIEW_MS,
  applyAllowed,
  changeLine,
  changeValue,
  fieldLabel,
  groupByFolder,
  loadingText,
  musicBrainzDown,
  outcomeBanner,
  overwriteLine,
  releaseLine,
  resultSummary,
  skipText,
  statusText,
  type AlbumKey,
  type RecheckPlan,
  type RecheckView
} from '../../../shared/recheck'
import { reasonDetail } from '../../../shared/reviewView'
import { MusicBrainzWait } from './MusicBrainzWait'
import { ReasonChip } from './ReasonChip'

type Props = {
  /** The album the dialog was opened on. A repair can rename it, so this is
   * never the album page's live one. */
  target: AlbumKey
  onClose: () => void
}

const messageOf = (err: unknown): string => (err instanceof Error ? err.message : String(err))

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
                    {fieldLabel(c.field)}: <s>{changeValue(c.old)}</s> → {changeValue(c.new)}
                    {c.user && <span className="recheck-modal__edited"> (you edited this)</span>}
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

function PlanBody({
  plan,
  receivedAt,
  onCheckAgain
}: {
  plan: RecheckPlan
  receivedAt: number
  onCheckAgain: () => void
}): React.JSX.Element {
  const banner = outcomeBanner(plan)
  const release = releaseLine(plan)
  const changes = changeLine(plan)
  const reasons = plan.reasons ?? []
  return (
    <div className="modal-body">
      {musicBrainzDown(plan) && (
        <MusicBrainzWait
          retryAfter={plan.musicbrainz?.retry_after ?? 0}
          receivedAt={receivedAt}
          label="Check again"
          onRetry={onCheckAgain}
        >
          {MUSICBRAINZ_DOWN}
        </MusicBrainzWait>
      )}
      {plan.skip_reason && <p className="recheck-modal__banner">{skipText(plan.skip_reason)}</p>}
      {banner && (
        <p className="recheck-modal__banner" data-outcome={plan.outcome}>
          {banner}
        </p>
      )}
      {!plan.skip && reasons.length > 0 && (
        <ul className="recheck-modal__reasons" aria-label="Why this album needs a look">
          {reasons.map((r) => (
            <li key={r.code} data-reason={r.code}>
              <ReasonChip tone="warning" description={reasonDetail(r.code)}>
                {r.text}
              </ReasonChip>
            </li>
          ))}
        </ul>
      )}
      {release && <p className="recheck-modal__release">{release}</p>}
      {changes && <p className="recheck-modal__count">{changes}</p>}
      {plan.refused.length > 0 && (
        <p className="recheck-modal__refused">
          Not guessed: {plan.refused.map((r) => r.reason).join(', ')}
        </p>
      )}
      {!plan.skip && <PlanFiles plan={plan} />}
    </div>
  )
}

export function RecheckModal({ target, onClose }: Props): React.JSX.Element {
  const applyRecheck = useStore((s) => s.applyRecheck)
  const [view, setView] = useState<RecheckView>({ phase: 'loading' })
  // Each "Check again" is a new attempt: the preview effect runs per attempt.
  const [attempt, setAttempt] = useState(0)
  const [slow, setSlow] = useState(false)
  const [receivedAt, setReceivedAt] = useState(0)
  const dialogRef = useRef<HTMLDivElement>(null)
  // Escape and the backdrop must not abandon a write half-way through the UI.
  const busy = view.phase === 'applying'

  useEffect(() => {
    const ctrl = new AbortController()
    const timer = setTimeout(() => setSlow(true), SLOW_PREVIEW_MS)
    recheckAlbumPreview(target.album_artist, target.album, ctrl.signal)
      .then(
        (plan) => {
          if (ctrl.signal.aborted) return
          setReceivedAt(Date.now() / 1000)
          setView({ phase: 'preview', plan })
        },
        (err: unknown) => {
          if (!ctrl.signal.aborted) setView({ phase: 'error', message: messageOf(err) })
        }
      )
      .finally(() => clearTimeout(timer))
    return () => {
      clearTimeout(timer)
      ctrl.abort()
    }
  }, [target, attempt])

  useEffect(() => {
    const handler = (e: KeyboardEvent): void => {
      if (e.key === 'Escape' && !busy) onClose()
    }
    document.addEventListener('keydown', handler)
    return () => document.removeEventListener('keydown', handler)
  }, [onClose, busy])

  const checkAgain = (): void => {
    // The button that was pressed goes away, and would take the focus with it.
    dialogRef.current?.focus()
    setSlow(false)
    setView({ phase: 'loading' })
    setAttempt((n) => n + 1)
  }

  const apply = (plan: RecheckPlan): void => {
    setView({ phase: 'applying', plan })
    applyRecheck(target, plan).then(
      (result) => setView({ phase: 'done', result }),
      (err: unknown) => setView({ phase: 'error', message: messageOf(err) })
    )
  }

  const plan = view.phase === 'preview' || view.phase === 'applying' ? view.plan : null
  const overwrites = plan && overwriteLine(plan)

  // Portal to body, as CollisionModal does (KAMP-547).
  return createPortal(
    <div className="modal-backdrop" role="presentation" onClick={() => !busy && onClose()}>
      <div
        ref={dialogRef}
        tabIndex={-1}
        className="modal recheck-modal"
        role="dialog"
        aria-modal="true"
        aria-labelledby="recheck-modal-title"
        data-phase={view.phase}
        onClick={(e) => e.stopPropagation()}
      >
        <h2 id="recheck-modal-title" className="modal-title">
          Re-check tags
        </h2>
        {/* The one live region, there from the start so every change is read. */}
        <p className="sr-only" role="status">
          {statusText(view, slow)}
        </p>
        {view.phase === 'loading' && <p className="modal-body">{loadingText(slow)}</p>}
        {view.phase === 'error' && <p className="modal-body">{view.message}</p>}
        {view.phase === 'done' && (
          <div className="modal-body">
            <p className="recheck-modal__summary">{resultSummary(view.result)}</p>
            {view.result.skipped.length + view.result.failed.length > 0 && (
              <ul className="recheck-modal__outcomes">
                {view.result.skipped.map((s) => (
                  <li key={s.path}>
                    {s.path}: {s.reason}
                  </li>
                ))}
                {view.result.failed.map((f) => (
                  <li key={f.path}>
                    {f.path}: {f.error}
                  </li>
                ))}
              </ul>
            )}
          </div>
        )}
        {plan && <PlanBody plan={plan} receivedAt={receivedAt} onCheckAgain={checkAgain} />}
        {overwrites && <p className="recheck-modal__overwrite">{overwrites}</p>}
        <div className="modal-actions">
          {view.phase === 'error' && (
            <button className="modal-btn" onClick={checkAgain}>
              Check again
            </button>
          )}
          {plan ? (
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
          ) : (
            <button className="modal-btn modal-btn--primary" onClick={onClose}>
              Close
            </button>
          )}
        </div>
      </div>
    </div>,
    document.body
  )
}
