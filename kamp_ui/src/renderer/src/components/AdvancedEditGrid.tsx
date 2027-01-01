import React, { useEffect, useRef, useState } from 'react'
import { useStore } from '../store'
import { useTooltip } from '../hooks/useTooltip'
import { TOOLTIPS } from '../tooltipStrings'
import {
  GRID_FIELDS,
  applyNumbering,
  cancelNumbering,
  cellKeyAction,
  changesText,
  columnValue,
  discardEdits,
  gridKeyAction,
  isChanged,
  isDirty,
  numberingPreview,
  openNumbering,
  problemAt,
  redo,
  revert,
  rowMessage,
  saveBlock,
  setForAll,
  setNumberingPerDisc,
  undo,
  valueAt
} from '../../../shared/advancedEdit'
import type { Draft, GridField, GridRow } from '../../../shared/advancedEdit'
import { EditableCell } from './EditableCell'

const HEADINGS: Record<GridField, string> = {
  disc_number: 'Disc',
  track_number: 'Track',
  title: 'Title',
  artist: 'Artist'
}

type Change = (fn: (draft: Draft) => Draft) => void

/**
 * One column's value for the whole album. Typing stages nothing until Enter or
 * the button: leaving the field must not overwrite every row.
 */
function SetForAll({
  field,
  draft,
  readOnly,
  change,
  onLeave
}: {
  field: GridField
  draft: Draft
  readOnly: boolean
  change: Change
  onLeave: () => void
}): React.JSX.Element {
  const [typed, setTyped] = useState<string | null>(null)
  const inputRef = useRef<HTMLInputElement>(null)
  const tooltip = useTooltip()
  const { value, mixed } = columnValue(draft, field)
  const name = HEADINGS[field].toLowerCase()

  const apply = (): void => {
    if (typed === null || readOnly) return
    setTyped(null)
    change((d) => setForAll(d, field, typed))
    inputRef.current?.focus()
  }
  const onKeyDown = (e: React.KeyboardEvent): void => {
    const typing = typed !== null && typed !== value
    const action = cellKeyAction(e.nativeEvent, { typing, changed: false })
    // Tab goes on to the button, and from there into the rows.
    if (action === null || action === 'next' || action === 'prev') return
    if (action === 'down' || action === 'up') apply()
    else if (action === 'revert') setTyped(null)
    else if (action === 'undo') change(undo)
    else if (action === 'redo') change(redo)
    else onLeave()
    e.preventDefault()
    e.stopPropagation()
  }

  return (
    <div className="adv-all">
      <input
        ref={inputRef}
        className={`adv-all__input${mixed ? ' adv-all__input--mixed' : ''}`}
        data-all={field}
        value={typed ?? value}
        placeholder={mixed ? '(mixed)' : ''}
        readOnly={readOnly}
        aria-label={`${HEADINGS[field]} for every track${mixed ? ', mixed values' : ''}`}
        onChange={(e) => setTyped(e.target.value)}
        onKeyDown={onKeyDown}
      />
      <button
        type="button"
        className="adv-btn adv-btn--small"
        data-set-all={field}
        aria-disabled={typed === null || readOnly}
        aria-label={`Set ${name} for all`}
        {...tooltip(TOOLTIPS.ADVANCED_SET_ALL)}
        onClick={apply}
      >
        Set for all
      </button>
    </div>
  )
}

/** The Auto-number strip: its preview is in the cells already. */
function NumberingStrip({
  draft,
  change,
  onDone
}: {
  draft: Draft
  change: Change
  onDone: () => void
}): React.JSX.Element {
  const applyRef = useRef<HTMLButtonElement>(null)
  useEffect(() => applyRef.current?.focus(), [])
  const perDisc = draft.numbering?.perDisc ?? false
  return (
    <div className="adv-strip" role="group" aria-label="Auto-number">
      <span>Track numbers follow the order of the rows.</span>
      {/* A button, because the app's rule against mouse focus rings leaves
          inputs out, and a real checkbox would show one on the next key. */}
      <button
        type="button"
        role="checkbox"
        aria-checked={perDisc}
        className="adv-strip__option"
        data-per-disc=""
        onClick={() => change((d) => setNumberingPerDisc(d, !perDisc))}
      >
        <span className="adv-strip__box" aria-hidden="true">
          {perDisc ? '✓' : ''}
        </span>
        Start again at 1 on each disc
      </button>
      <span className="adv-strip__note">
        Discs are the ones in the grid now, with your changes.
      </span>
      <button
        type="button"
        className="adv-btn"
        data-numbering="cancel"
        onClick={() => {
          change(cancelNumbering)
          onDone()
        }}
      >
        Cancel
      </button>
      <button
        ref={applyRef}
        type="button"
        className="adv-btn adv-btn--primary"
        data-numbering="apply"
        onClick={() => {
          change(applyNumbering)
          onDone()
        }}
      >
        Apply numbers
      </button>
    </div>
  )
}

/** The sticky first column: which track the row is, and what is wrong with it. */
function RowHeading({
  draft,
  row,
  deferred
}: {
  draft: Draft
  row: GridRow
  deferred: boolean
}): React.JSX.Element {
  const tooltip = useTooltip()
  const number = [valueAt(draft, row, 'disc_number'), valueAt(draft, row, 'track_number')]
  const message = rowMessage(draft, row.id)
  return (
    <th scope="row" className="adv-head">
      <div className="adv-head__line">
        <span className="adv-head__number">{number.map((n) => n || '–').join('.')}</span>
        <span className="adv-head__title">{valueAt(draft, row, 'title')}</span>
        {deferred && (
          <span
            className="deferred-op-pip"
            {...tooltip(TOOLTIPS.ADVANCED_DEFERRED)}
            role="img"
            aria-label={TOOLTIPS.ADVANCED_DEFERRED}
          />
        )}
      </div>
      {row.locked !== null && <div className="adv-head__locked">{row.locked}</div>}
      {message !== null && (
        <div className="adv-cell__problem" data-row-error="">
          {message}
        </div>
      )}
    </th>
  )
}

/**
 * The album's tracks as a grid (KAMP-849). Edits are staged and saved together.
 * The rules are in shared/advancedEdit.ts, the requests in advancedSession.ts.
 */
export function AdvancedEditGrid({
  returnFocusTo
}: {
  /** The button that opened it, for when it closes under the focus. */
  returnFocusTo: React.RefObject<HTMLElement | null>
}): React.JSX.Element {
  const draft = useStore((s) => s.advancedEdit.draft)
  const asking = useStore((s) => s.advancedEdit.asking)
  const deferredOps = useStore((s) => s.deferredOps)
  const { change, stage, save, close } = useStore((s) => s.advanced)
  const rootRef = useRef<HTMLDivElement>(null)
  const tooltip = useTooltip()

  // On opening, and when the leave question is answered with "keep editing".
  useEffect(() => {
    if (!asking) rootRef.current?.focus()
  }, [asking])
  useEffect(
    () => () => {
      if (document.activeElement === document.body) returnFocusTo.current?.focus()
    },
    [returnFocusTo]
  )

  const focusGrid = (): void => rootRef.current?.focus()
  const exit = (): void => {
    if (!draft?.numbering) close()
    else {
      change(cancelNumbering)
      focusGrid()
    }
  }

  // Keys on the grid itself and its buttons. A text cell handles its own, and
  // lets go of the ones that are the browser's.
  const onKeyDown = (e: React.KeyboardEvent): void => {
    const target = e.target as HTMLElement
    if (target.matches('input')) return
    const action = gridKeyAction(e.nativeEvent, target !== rootRef.current)
    if (action === null) return
    e.stopPropagation()
    if (action === 'own') return
    e.preventDefault()
    if (action === 'undo') change(undo)
    else if (action === 'redo') change(redo)
    else exit()
  }

  const numbers = draft?.numbering ? numberingPreview(draft) : {}
  const readOnly = draft === null || draft.saving || draft.numbering !== null
  const blocked = draft ? saveBlock(draft) : null
  const dirty = draft !== null && isDirty(draft)

  return (
    <div
      ref={rootRef}
      className="adv-edit"
      tabIndex={-1}
      role="region"
      aria-label="Advanced edit"
      aria-busy={draft === null || draft.saving}
      data-advanced={draft === null ? 'loading' : draft.saving ? 'saving' : 'ready'}
      onKeyDown={onKeyDown}
    >
      {draft?.numbering && <NumberingStrip draft={draft} change={change} onDone={focusGrid} />}
      <div className="adv-scroll">
        {draft && (
          <table className="adv-grid">
            <thead>
              <tr>
                <th scope="col" className="adv-head">
                  Every track
                </th>
                {GRID_FIELDS.map((field) => (
                  <th scope="col" key={field} className={`adv-column adv-column--${field}`}>
                    <div className="adv-column__name">{HEADINGS[field]}</div>
                    {field === 'track_number' ? (
                      <button
                        type="button"
                        className="adv-btn adv-btn--small"
                        data-numbering="open"
                        aria-disabled={readOnly}
                        {...tooltip(TOOLTIPS.ADVANCED_AUTO_NUMBER)}
                        onClick={() => !readOnly && change(openNumbering)}
                      >
                        Auto-number
                      </button>
                    ) : (
                      <SetForAll
                        field={field}
                        draft={draft}
                        readOnly={readOnly}
                        change={change}
                        onLeave={focusGrid}
                      />
                    )}
                  </th>
                ))}
              </tr>
            </thead>
            <tbody>
              {draft.rows.map((row) => (
                <tr key={row.id} data-track={row.id} data-locked={row.locked !== null || undefined}>
                  <RowHeading draft={draft} row={row} deferred={row.id in deferredOps} />
                  {GRID_FIELDS.map((field) =>
                    row.locked !== null ? (
                      <td key={field} className={`adv-cell adv-cell--locked adv-cell--${field}`}>
                        {valueAt(draft, row, field)}
                      </td>
                    ) : (
                      <EditableCell
                        key={field}
                        field={field}
                        label={`${HEADINGS[field]}, ${row.original.title}`}
                        value={valueAt(draft, row, field)}
                        original={row.original[field]}
                        changed={isChanged(draft, row.id, field)}
                        problem={problemAt(draft, row.id, field)}
                        preview={field === 'track_number' ? numbers[row.id] : undefined}
                        readOnly={readOnly}
                        onCommit={(text) => stage(row.id, field, text)}
                        onRevert={() => change((d) => revert(d, row.id, field))}
                        onLeave={() => (draft.numbering ? exit() : focusGrid())}
                        onUndo={() => change(undo)}
                        onRedo={() => change(redo)}
                      />
                    )
                  )}
                </tr>
              ))}
            </tbody>
          </table>
        )}
      </div>
      <div className="adv-bar">
        <span className="adv-bar__count" data-adv-count="">
          {draft ? changesText(draft) : 'Reading the files…'}
        </span>
        <span
          className={`adv-bar__banner${draft?.banner?.error ? ' adv-bar__banner--error' : ''}`}
          role="status"
          data-adv-banner=""
        >
          {draft?.banner?.text}
        </span>
        <button
          type="button"
          className="adv-btn"
          data-adv="cancel"
          {...tooltip(TOOLTIPS.ADVANCED_CANCEL)}
          onClick={close}
        >
          Cancel
        </button>
        <button
          type="button"
          className="adv-btn"
          data-adv="discard"
          aria-disabled={!dirty || readOnly}
          {...tooltip(TOOLTIPS.ADVANCED_DISCARD)}
          onClick={() => !readOnly && change(discardEdits)}
        >
          Discard
        </button>
        <button
          type="button"
          className="adv-btn adv-btn--primary"
          data-adv="save"
          aria-disabled={blocked !== null}
          {...tooltip(blocked ?? TOOLTIPS.ADVANCED_SAVE)}
          onClick={() => void save()}
        >
          {draft?.saving ? 'Saving…' : 'Save'}
        </button>
      </div>
    </div>
  )
}
