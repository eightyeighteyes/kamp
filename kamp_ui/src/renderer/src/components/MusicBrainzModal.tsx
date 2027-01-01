import React, { useEffect, useMemo, useRef, useState } from 'react'
import { fetchMusicBrainzRelease } from '../api/client'
import type {
  MusicBrainzCandidate,
  MusicBrainzRelease,
  MusicBrainzTrack,
  Track
} from '../api/client'
import {
  NO_TRACK_CHOICES,
  defaultAlbumSelection,
  defaultTrackChoices,
  describeReadOnly
} from '../../../shared/mbCompare'
import type { AlbumFieldId, Choice, TrackChoices } from '../../../shared/mbCompare'
import type { MBApply } from '../../../shared/mbApply'
import {
  applyAll,
  buildRows,
  bulkState,
  choiceOf,
  chosenTracks,
  countDiffering,
  dialogKeyAction,
  differLabel,
  moreExpanded,
  moreFieldsSummary,
  trackCountMismatch,
  visibleMoreRows,
  visibleTrackRows
} from '../../../shared/mbDialogState'
import type { DialogRow, SelGroup } from '../../../shared/mbDialogState'
import { useDialogKeys } from '../hooks/useDialogKeys'
import { useTooltip } from '../hooks/useTooltip'
import { TOOLTIPS } from '../tooltipStrings'
import { BulkChoice } from './BulkChoice'
import { CandidateNav } from './CandidateNav'
import { FieldDiffRow } from './FieldDiffRow'
import { ReasonChip } from './ReasonChip'

type SelectionState = { album: Record<AlbumFieldId, Choice> } & TrackChoices

// A full release only: applying a shallow candidate would stamp a new
// mb_release_id while leaving every track's recording id stale (KAMP-584).
export type MBApplyPayload = MBApply<MusicBrainzTrack>

type Props = {
  candidates: MusicBrainzCandidate[]
  localTracks: Track[]
  onApply: (payload: MBApplyPayload) => void
  onClose: () => void
  /** Focus goes back here on close; else to whatever was focused on open. */
  returnFocusTo?: React.RefObject<HTMLElement | null>
}

type MoreOverride = { album: boolean | null; tracks: boolean | null }

const NO_MORE_OVERRIDE: MoreOverride = { album: null, tracks: null }

const MORE_NOTES = {
  album: 'Comparison only: Apply doesn’t write the disc count, original date or release group yet.',
  tracks: 'Comparison only: disc numbers that agree, and totals, which Apply doesn’t write yet.'
}

export function MusicBrainzModal({
  candidates,
  localTracks,
  onApply,
  onClose,
  returnFocusTo
}: Props): React.JSX.Element {
  const tooltip = useTooltip()
  const dialogRef = useRef<HTMLDivElement>(null)

  const [candidateIndex, setCandidateIndex] = useState(0)
  const candidate = candidates[candidateIndex]

  // Lazy hydration cache, keyed by the candidate's mbid (not index): rapid
  // navigation can resolve out of order, and a cached entry must land on the
  // candidate that requested it. A merged mbid hydrates to a release whose
  // own id differs — Apply uses the hydrated (canonical) release.
  const [hydrated, setHydrated] = useState<Record<string, MusicBrainzRelease>>({})
  const [hydrationError, setHydrationError] = useState<Record<string, string>>({})
  const hydrateAbortRef = useRef<AbortController | null>(null)

  const release: MusicBrainzRelease | undefined = hydrated[candidate.mbid]

  useEffect(() => {
    const mbid = candidate.mbid
    if (hydrated[mbid] || hydrationError[mbid]) return
    // Supersede any in-flight hydration — one request at a time.
    hydrateAbortRef.current?.abort()
    const ctrl = new AbortController()
    hydrateAbortRef.current = ctrl
    fetchMusicBrainzRelease(mbid, ctrl.signal).then(
      (r) => {
        if (!ctrl.signal.aborted) setHydrated((prev) => ({ ...prev, [mbid]: r }))
      },
      (err: unknown) => {
        if (ctrl.signal.aborted) return
        const msg = err instanceof Error ? err.message : 'Failed to load release'
        setHydrationError((prev) => ({ ...prev, [mbid]: msg }))
      }
    )
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [candidate.mbid])

  // Abort in-flight hydration when the modal unmounts (close).
  useEffect(() => {
    return () => {
      hydrateAbortRef.current?.abort()
      hydrateAbortRef.current = null
    }
  }, [])

  const defaults = (): SelectionState => ({
    album: defaultAlbumSelection(candidate, localTracks),
    ...(release ? defaultTrackChoices(release, localTracks) : NO_TRACK_CHOICES)
  })
  const [sel, setSel] = useState<SelectionState>(defaults)

  // Diffs-only is on for every open and stays as the user set it while they
  // page through candidates (not reset per candidate, not persisted).
  const [diffsOnly, setDiffsOnly] = useState(true)
  // Per-section More fields toggle: null means "open while something
  // differs", derived at render because the data arrives with hydration.
  const [moreOverride, setMoreOverride] = useState<MoreOverride>(NO_MORE_OVERRIDE)

  // Reset selection when the active candidate changes (render-time derived
  // state pattern), keyed by mbid so the shallow → hydrated swap of the same
  // candidate does NOT wipe the user's album-field toggles.
  const [prevMbid, setPrevMbid] = useState(candidate.mbid)
  const [trackDefaultsFor, setTrackDefaultsFor] = useState<string | null>(
    release ? candidate.mbid : null
  )
  if (candidate.mbid !== prevMbid) {
    setPrevMbid(candidate.mbid)
    setSel(defaults())
    setTrackDefaultsFor(release ? candidate.mbid : null)
    setMoreOverride(NO_MORE_OVERRIDE)
  } else if (release && trackDefaultsFor !== candidate.mbid) {
    // Hydration just resolved for the viewed candidate: merge in the
    // per-track defaults without touching album-field selections.
    setTrackDefaultsFor(candidate.mbid)
    setSel((s) => ({ ...s, ...defaultTrackChoices(release, localTracks) }))
  }

  const currentReleaseGroup = candidates.find((c) => c.is_current)?.release_group_mbid
  const rows = useMemo(
    () => buildRows({ localTracks, candidate, release, currentReleaseGroup }),
    [localTracks, candidate, release, currentReleaseGroup]
  )
  const pageRows = useMemo(() => [...rows.album, ...rows.tracks], [rows])
  const isHydrated = release !== undefined
  const mismatch = trackCountMismatch(localTracks, release)

  // Bulk choices wait for hydration: it replaces the track choices, so a
  // choice made before it would be half lost and show as Mixed.
  const chooseAll = (scope: DialogRow[], c: Choice): void => {
    if (!isHydrated) return
    setSel((s) => applyAll(scope, s, c))
  }

  const setChoice = (where: { group: SelGroup; key: string }, v: Choice): void =>
    setSel((s) => ({ ...s, [where.group]: { ...s[where.group], [where.key]: v } }))

  const apply = (): void => {
    if (release) {
      onApply({ album: sel.album, tracks: chosenTracks(release, localTracks, sel), release })
    }
  }

  useDialogKeys(dialogRef, (e, dialog) => {
    const action = dialogKeyAction(e, {
      onContainer: document.activeElement === dialog,
      applyEnabled: isHydrated,
      bulkEnabled: isHydrated,
      index: candidateIndex,
      count: candidates.length
    })
    if (!action) return
    e.preventDefault()
    if (action === 'close') onClose()
    else if (action === 'prev') setCandidateIndex(candidateIndex - 1)
    else if (action === 'next') setCandidateIndex(candidateIndex + 1)
    else if (action === 'all-local') chooseAll(pageRows, 'local')
    else if (action === 'all-mb') chooseAll(pageRows, 'mb')
    else if (action === 'apply') apply()
  })

  // Focus the dialog on open and give focus back on close. The opener is
  // read in the same effect, before focusing: StrictMode mounts twice in dev.
  useEffect(() => {
    const opener = document.activeElement instanceof HTMLElement ? document.activeElement : null
    const target = returnFocusTo?.current ?? opener
    dialogRef.current?.focus()
    return () => {
      // A rename on Apply can re-render the page; never focus a detached node.
      if (target?.isConnected) target.focus()
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [])

  const renderRow = (r: DialogRow): React.JSX.Element => {
    if (r.kind === 'unmatched') {
      return (
        <div
          key={r.id}
          className="mb-cmp-row mb-cmp-row--unmatched"
          role="group"
          aria-label={`Track ${r.label}: no MusicBrainz match, keeps the local value`}
          data-row={r.id}
        >
          <span className="mb-cmp-row__label">{r.label}</span>
          <div className="mb-cmp-row__values" style={{ gridColumn: '2 / -1' }}>
            <span className="mb-cmp-row__local">{r.local}</span>
            <span className="mb-cmp-row__mb--no-match">no MB match: keeps the local value</span>
          </div>
        </div>
      )
    }
    const where = r.sel
    // A choice only where Apply can act on it: agreeing rows keep their
    // toggle (as before), but a row whose MB value is empty has nothing to
    // write, and More rows are comparison only.
    const choosable = where !== undefined && (r.applicable || !r.differs)
    const description = choosable
      ? undefined
      : describeReadOnly(
          r.a11yName,
          r.local,
          r.mb,
          r.kind === 'more'
            ? 'comparison only, not applied'
            : 'MusicBrainz has no value, keeps local'
        )
    return (
      <FieldDiffRow
        key={r.id}
        rowId={r.id}
        variant={r.kind === 'sub' ? 'sub' : 'field'}
        label={r.label}
        a11yName={r.a11yName}
        local={r.local}
        mb={r.mb}
        choice={choiceOf(r, sel)}
        onChoose={choosable && where ? (v) => setChoice(where, v) : undefined}
        emptyText={r.kind === 'field' && r.section === 'tracks' ? undefined : 'empty'}
        differs={r.differs}
        description={description}
        loud={r.loud}
        flag={r.loud ? 'Disc differs' : undefined}
      >
        {r.breakdown.length > 0 && (
          <ul className="mb-cmp-row__breakdown" aria-label={`${r.a11yName} per track`}>
            {r.breakdown.map((b) => (
              <li key={b.value}>
                {b.value || 'empty'}: {b.count} {b.count === 1 ? 'track' : 'tracks'}
              </li>
            ))}
          </ul>
        )}
      </FieldDiffRow>
    )
  }

  const renderMore = (section: 'album' | 'tracks', moreRows: DialogRow[]): React.ReactNode => {
    if (!release) return null
    const summary = moreFieldsSummary(moreRows)
    const expanded = moreExpanded(moreOverride[section], summary)
    return (
      <div className="mb-more" data-more={section}>
        <button
          type="button"
          className="mb-more__toggle"
          aria-expanded={expanded}
          onClick={() => setMoreOverride((o) => ({ ...o, [section]: !expanded }))}
          {...tooltip(TOOLTIPS.MB_MORE_FIELDS)}
        >
          <span aria-hidden="true">{expanded ? '▾' : '▸'}</span>
          <span>More fields</span>
          <span className={`mb-more__count${summary.differs ? '' : ' mb-more__count--none'}`}>
            {summary.differs} differ
          </span>
        </button>
        {/* An instant display toggle: no height animation (kamp_ui/CLAUDE.md). */}
        {expanded && (
          <>
            <div className="mb-more__note">{MORE_NOTES[section]}</div>
            {visibleMoreRows(moreRows, diffsOnly).map(renderRow)}
          </>
        )}
      </div>
    )
  }

  const tracksShown = visibleTrackRows(rows.tracks, diffsOnly)

  return (
    <div className="modal-backdrop" role="presentation" onClick={onClose}>
      <div
        ref={dialogRef}
        className="modal mb-modal"
        role="dialog"
        aria-modal="true"
        aria-labelledby="mb-modal-title"
        tabIndex={-1}
        onClick={(e) => e.stopPropagation()}
      >
        {/* Header */}
        <div className="mb-modal__header">
          <h2 id="mb-modal-title" className="mb-modal__title">
            MusicBrainz — {candidate.title}
          </h2>
          <div className="mb-modal__header-right">
            <CandidateNav
              index={candidateIndex}
              count={candidates.length}
              onSelect={setCandidateIndex}
            />
            {candidate.is_current && <ReasonChip>Current</ReasonChip>}
            {candidate.release_type && <ReasonChip>{candidate.release_type}</ReasonChip>}
          </div>
        </div>

        {/* Page-level bulk choice, under the title */}
        <div className="mb-modal__bulkbar">
          <BulkChoice
            scope="page"
            label="All fields"
            value={bulkState(pageRows, sel)}
            onChoose={(c) => chooseAll(pageRows, c)}
            countText={differLabel(countDiffering(pageRows), isHydrated)}
            disabled={!isHydrated}
          />
        </div>

        {/* Body */}
        <div className="mb-modal__body">
          {/* Album-level fields */}
          <div className="mb-modal__section-label">Album</div>
          <BulkChoice
            scope="album"
            label="Album"
            value={bulkState(rows.album, sel)}
            onChoose={(c) => chooseAll(rows.album, c)}
            countText={differLabel(countDiffering(rows.album), isHydrated)}
            disabled={!isHydrated}
          />
          {rows.album.map(renderRow)}
          {renderMore('album', rows.moreAlbum)}

          {/* Track-level titles (available once the candidate is hydrated) */}
          <div className="mb-modal__section-label">Tracks</div>
          {mismatch && (
            <div className="mb-warning-banner" role="note">
              Track count differs: {mismatch.local} in library, {mismatch.mb} on MusicBrainz.
              Unmatched tracks keep their local values.
            </div>
          )}
          <BulkChoice
            scope="tracks"
            label="Tracks"
            value={bulkState(rows.tracks, sel)}
            onChoose={(c) => chooseAll(rows.tracks, c)}
            countText={differLabel(countDiffering(rows.tracks), isHydrated)}
            disabled={!isHydrated}
          />
          {/* Also hides agreeing More fields rows in both sections. */}
          <div className="mb-filter">
            <button
              type="button"
              className="mb-filter__btn"
              aria-pressed={diffsOnly}
              onClick={() => setDiffsOnly((v) => !v)}
              {...tooltip(TOOLTIPS.MB_DIFFS_ONLY)}
            >
              Differences only
            </button>
            {diffsOnly && tracksShown.hiddenTracks > 0 && (
              <span className="mb-filter__hidden">
                {tracksShown.hiddenTracks}{' '}
                {tracksShown.hiddenTracks === 1 ? 'track matches' : 'tracks match'}, hidden
              </span>
            )}
          </div>
          {!release && hydrationError[candidate.mbid] && (
            <div className="mb-cmp-row mb-cmp-row--unmatched">
              <div className="mb-cmp-row__values" style={{ gridColumn: '1 / -1' }}>
                <span className="mb-cmp-row__mb--no-match">
                  Couldn&apos;t load this release: {hydrationError[candidate.mbid]}
                </span>
              </div>
            </div>
          )}
          {!release && !hydrationError[candidate.mbid] && (
            <div className="mb-cmp-row mb-cmp-row--unmatched">
              <div className="mb-cmp-row__values" style={{ gridColumn: '1 / -1' }}>
                <span className="mb-cmp-row__local">Loading track list…</span>
              </div>
            </div>
          )}
          {tracksShown.rows.map(renderRow)}
          {renderMore('tracks', rows.moreTracks)}
        </div>

        {/* Footer */}
        <div className="mb-modal__footer">
          <button className="mb-modal__btn mb-modal__btn--ghost" type="button" onClick={onClose}>
            Cancel
          </button>
          <button
            className="mb-modal__btn mb-modal__btn--accent"
            type="button"
            disabled={!release}
            onClick={apply}
          >
            Apply selected
          </button>
        </div>
      </div>
    </div>
  )
}
