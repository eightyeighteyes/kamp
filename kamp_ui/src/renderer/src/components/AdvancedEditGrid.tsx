import React, { useEffect, useRef, useState } from 'react'
import { useStore } from '../store'
import { useTooltip } from '../hooks/useTooltip'
import { TOOLTIPS } from '../tooltipStrings'
import {
  FIELD,
  applyNumbering,
  cancelNumbering,
  cellKeyAction,
  changesText,
  columnValue,
  discardEdits,
  gridKeyAction,
  hiddenProblems,
  isChanged,
  isDirty,
  isMbid,
  numberingPreview,
  openNumbering,
  problemAt,
  redo,
  revert,
  rowMessage,
  saveBlock,
  setForAll,
  setNumberingPerDisc,
  totalsWarning,
  undo,
  valueAt
} from '../../../shared/advancedEdit'
import type { Draft, GridField, GridRow } from '../../../shared/advancedEdit'
import {
  COLUMN_GROUPS,
  changesInGroup,
  loadGroups,
  saveGroups,
  toggleGroup,
  visibleFields
} from '../../../shared/advancedColumns'
import type { ColumnGroup } from '../../../shared/advancedColumns'
import { CheckCell, Checkbox } from './CheckCell'
import { CopyButton } from './CopyButton'
import { EditableCell } from './EditableCell'
import { PencilIcon } from './TransportIcons'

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
  const { name, kind } = FIELD[field]
  const flag = kind === 'flag'
  const [unlocked, setUnlocked] = useState(false)
  const sealed = isMbid(field) && !unlocked

  const unlock = (): void => {
    setUnlocked(true)
    inputRef.current?.focus()
  }
  const apply = (): void => {
    if (typed === null || readOnly) return
    setTyped(null)
    change((d) => setForAll(d, field, typed))
    // A checkbox has no input to go back to.
    inputRef.current?.focus()
  }
  const onKeyDown = (e: React.KeyboardEvent): void => {
    if (e.key === 'F2' && sealed && !readOnly) {
      unlock()
      e.preventDefault()
      e.stopPropagation()
      return
    }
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
      {flag ? (
        // Only Set for all stages it, as with a typed value.
        <Checkbox
          checked={mixed && typed === null ? 'mixed' : (typed ?? value) === '1'}
          className="adv-check"
          data-all={field}
          aria-label={`${name} for every track`}
          aria-readonly={readOnly}
          onClick={() => {
            if (readOnly) return
            const on = !(mixed && typed === null) && (typed ?? value) === '1'
            setTyped(on ? '' : '1')
          }}
          onKeyDown={(e) => {
            // Escape drops the choice; with none made it leaves, as elsewhere.
            if (e.key !== 'Escape' || typed === null) return
            setTyped(null)
            e.preventDefault()
            e.stopPropagation()
          }}
        />
      ) : (
        <input
          ref={inputRef}
          className={`adv-all__input${mixed ? ' adv-all__input--mixed' : ''}`}
          data-all={field}
          value={typed ?? value}
          placeholder={mixed ? '(mixed)' : ''}
          readOnly={readOnly || sealed}
          aria-label={`${name} for every track${mixed ? ', mixed values' : ''}`}
          onChange={(e) => setTyped(e.target.value)}
          onKeyDown={onKeyDown}
        />
      )}
      {sealed && !readOnly && (
        <button
          type="button"
          tabIndex={-1}
          className="adv-cell__tool"
          data-unlock={field}
          aria-label={`Edit ${name} for every track`}
          {...tooltip(TOOLTIPS.ADVANCED_UNLOCK)}
          onClick={unlock}
        >
          <PencilIcon size={12} />
        </button>
      )}
      <button
        type="button"
        className="adv-btn adv-btn--small"
        data-set-all={field}
        aria-disabled={typed === null || readOnly}
        aria-label={`Set for all: ${name}`}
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
  deferred,
  visible
}: {
  draft: Draft
  row: GridRow
  deferred: boolean
  visible: readonly GridField[]
}): React.JSX.Element {
  const tooltip = useTooltip()
  const number = [valueAt(draft, row, 'disc_number'), valueAt(draft, row, 'track_number')]
  const message = rowMessage(draft, row.id)
  return (
    <th scope="row" className="adv-head">
      <div className="adv-head__box">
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
        {/* A hidden column must not hide what is wrong in it. */}
        {hiddenProblems(draft, row.id, visible).map((p) => (
          <div key={p.field} className="adv-cell__problem" data-hidden-error={p.field}>
            {p.name}: {p.message}
          </div>
        ))}
      </div>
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

  const [groups, setGroups] = useState(() => loadGroups())
  const visible = visibleFields(groups)
  const toggle = (group: ColumnGroup): void => {
    const next = toggleGroup(groups, group)
    setGroups(next)
    saveGroups(next)
    // Its preview is in a column that is going.
    if (draft?.numbering && !next.includes('numbering')) change(cancelNumbering)
  }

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
  const warnings = draft ? totalsWarning(draft) : {}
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
      {/* Inside the grid's own element, so its keys don't reach the player. */}
      <div className="adv-groups" role="group" aria-label="Columns">
        <span>Columns</span>
        {COLUMN_GROUPS.map(({ key, label }) => {
          const shown = groups.includes(key)
          const pending = draft && !shown ? changesInGroup(draft, key) : 0
          return (
            <button
              key={key}
              type="button"
              className="adv-btn adv-btn--small"
              data-group={key}
              aria-pressed={shown}
              {...tooltip(TOOLTIPS.ADVANCED_COLUMNS)}
              onClick={() => toggle(key)}
            >
              {label}
              {pending > 0 && (
                <span className="adv-groups__count">
                  {' '}
                  ({pending} {pending === 1 ? 'change' : 'changes'})
                </span>
              )}
            </button>
          )
        })}
      </div>
      {draft?.numbering && <NumberingStrip draft={draft} change={change} onDone={focusGrid} />}
      <div className="adv-scroll">
        {draft && (
          <table className="adv-grid">
            <thead>
              <tr>
                <th scope="col" className="adv-head">
                  Every track
                </th>
                {visible.map((field) => (
                  <th
                    scope="col"
                    key={field}
                    className={`adv-column adv-column--${FIELD[field].kind} adv-column--${field}`}
                    data-column={field}
                    aria-label={FIELD[field].name}
                  >
                    <div className="adv-column__box">
                      <div className="adv-column__name">{FIELD[field].heading}</div>
                      <SetForAll
                        field={field}
                        draft={draft}
                        readOnly={readOnly}
                        change={change}
                        onLeave={focusGrid}
                      />
                      {field === 'track_number' && (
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
                      )}
                    </div>
                  </th>
                ))}
              </tr>
            </thead>
            <tbody>
              {draft.rows.map((row) => (
                <tr key={row.id} data-track={row.id} data-locked={row.locked !== null || undefined}>
                  <RowHeading
                    draft={draft}
                    row={row}
                    deferred={row.id in deferredOps}
                    visible={visible}
                  />
                  {visible.map((field) => {
                    const value = valueAt(draft, row, field)
                    const label = `${FIELD[field].name}, ${row.original.title}`
                    if (row.locked !== null) {
                      return (
                        <td key={field} className={`adv-cell adv-cell--locked adv-cell--${field}`}>
                          {FIELD[field].kind === 'flag' ? (value ? '✓' : '') : value}
                          {isMbid(field) && value !== '' && (
                            <CopyButton value={value} label={label} className="adv-cell__tool" />
                          )}
                        </td>
                      )
                    }
                    const cell = {
                      field,
                      label,
                      value,
                      original: row.original[field],
                      changed: isChanged(draft, row.id, field),
                      problem: problemAt(draft, row.id, field),
                      readOnly,
                      onCommit: (text: string) => stage(row.id, field, text),
                      onRevert: () => change((d) => revert(d, row.id, field)),
                      onLeave: () => (draft.numbering ? exit() : focusGrid()),
                      onUndo: () => change(undo),
                      onRedo: () => change(redo)
                    }
                    if (FIELD[field].kind === 'flag') return <CheckCell key={field} {...cell} />
                    return (
                      <EditableCell
                        key={field}
                        {...cell}
                        lockable={isMbid(field)}
                        warning={
                          field === 'track_total' || field === 'disc_total'
                            ? warnings[row.id]?.[field]
                            : undefined
                        }
                        preview={field === 'track_number' ? numbers[row.id] : undefined}
                      />
                    )
                  })}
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
