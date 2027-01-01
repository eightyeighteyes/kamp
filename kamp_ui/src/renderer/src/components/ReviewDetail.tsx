import React, { useLayoutEffect, useRef, useState } from 'react'
import { useStore } from '../store'
import { useSecondsLeft } from '../hooks/useSecondsLeft'
import { useTooltip } from '../hooks/useTooltip'
import { TOOLTIPS } from '../tooltipStrings'
import { describeReadOnly } from '../../../shared/mbCompare'
import type { KeyAction } from '../../../shared/reviewActions'
import { EMPTY_ENTRY, canPick } from '../../../shared/reviewEntry'
import type { ReviewEntry } from '../../../shared/reviewEntry'
import { settleFor } from '../../../shared/reviewSettle'
import {
  albumLabel,
  appliedRows,
  artistLabel,
  candidateFacts,
  candidateIndex,
  candidateTitle,
  confidencePercent,
  detailRows,
  differText,
  failedTracks,
  keptSummary,
  matchingFields,
  reasonDetail,
  unplacedTracks
} from '../../../shared/reviewView'
import type { DetailRow, ReviewCandidate, ReviewItem, ReviewRow } from '../../../shared/reviewView'
import { CandidateNav } from './CandidateNav'
import { FieldDiffRow } from './FieldDiffRow'
import { MusicBrainzWait } from './MusicBrainzWait'
import { ReasonChip } from './ReasonChip'
import { ReviewActions } from './ReviewActions'
import { ReviewArt } from './ReviewArt'

// What Kamp already holds stays usable; only releases it would have to ask
// for have to wait.
function LimitedBanner({
  entry,
  onRetry
}: {
  entry: ReviewEntry
  onRetry: () => void
}): React.JSX.Element | null {
  const mb = entry.item?.musicbrainz
  if (!mb || mb.available) return null
  return (
    <MusicBrainzWait
      live
      retryAfter={mb.retry_after}
      receivedAt={entry.receivedAt}
      label="Try again"
      onRetry={onRetry}
    >
      Kamp can’t ask MusicBrainz right now. Only what your own files show is listed as a reason.
    </MusicBrainzWait>
  )
}

// The last accept's failures (KAMP-847). Not a live region: the toast's own
// region has said it. Accept is Retry now, and proposes only what is missing.
function FailedTracks({ item }: { item: ReviewItem }): React.JSX.Element | null {
  const { total, failed } = failedTracks(item)
  if (failed.length === 0) return null
  return (
    <div className="mb-warning-banner" data-review-failed={failed.length}>
      <strong>
        {failed.length} of {total} tracks failed
      </strong>
      <ul className="review-failed">
        {failed.map((t) => (
          <li key={t.id}>
            {t.name}: {t.message}
          </li>
        ))}
      </ul>
    </div>
  )
}

function CandidateCard({
  candidate,
  viewed,
  asking,
  disabled,
  onPick
}: {
  candidate: ReviewCandidate
  viewed: boolean
  asking: boolean
  disabled: boolean
  onPick: () => void
}): React.JSX.Element {
  const percent = confidencePercent(candidate.evidence)
  const facts = candidateFacts(candidate)
  return (
    <button
      className="review-candidate"
      aria-pressed={viewed}
      aria-busy={asking}
      disabled={disabled}
      data-candidate={candidate.mbid}
      onClick={viewed ? undefined : onPick}
    >
      <span className="review-candidate__title">{candidateTitle(candidate)}</span>
      {candidate.artist && <span>{candidate.artist}</span>}
      {facts.length > 0 && <span>{facts.join(' · ')}</span>}
      <span className="review-candidate__foot">
        {asking
          ? 'Asking MusicBrainz…'
          : [
              percent === null ? '' : `${percent}% match`,
              candidate.stored || viewed ? '' : 'Looked up when you choose it'
            ]
              .filter(Boolean)
              .join(' · ')}
      </span>
    </button>
  )
}

function Candidates({
  item,
  entry,
  onPick
}: {
  item: ReviewItem
  entry: ReviewEntry
  onPick: (mbid: string) => void
}): React.JSX.Element | null {
  const tooltip = useTooltip()
  // Ticks, so a release that has to wait unlocks by itself.
  const left = useSecondsLeft(item.musicbrainz.retry_after, entry.receivedAt)
  if (item.candidates.length === 0) return null
  const index = candidateIndex(item)
  return (
    <section className="review-section" aria-label="Possible releases">
      <div className="review-section__head">
        <h3 className="review-section__title" {...tooltip(TOOLTIPS.REVIEW_NEXT_RELEASE)}>
          Compared with
        </h3>
        {index >= 0 && (
          <CandidateNav
            index={index}
            count={item.candidates.length}
            onSelect={(i) => {
              // A release that can't be looked up now: the banner says why.
              if (canPick(entry, item.candidates[i], left)) onPick(item.candidates[i].mbid)
            }}
          />
        )}
      </div>
      <div className="review-candidates">
        {item.candidates.map((c) => (
          <CandidateCard
            key={c.mbid}
            candidate={c}
            viewed={c.mbid === item.selected_mbid}
            asking={!c.stored && entry.picking === c.mbid}
            disabled={c.mbid !== item.selected_mbid && !canPick(entry, c, left)}
            onPick={() => onPick(c.mbid)}
          />
        ))}
      </div>
    </section>
  )
}

function DiffRows({
  rows,
  describe
}: {
  rows: DetailRow[]
  describe: (r: DetailRow) => string
}): React.JSX.Element {
  return (
    <div className="review-rows">
      {rows.map((r) => (
        <FieldDiffRow
          key={r.id}
          rowId={r.id}
          label={r.scope ? `${r.label} · ${r.scope}` : r.label}
          a11yName={r.a11yName}
          local={r.current}
          mb={r.proposed}
          // Nothing is chosen here. `local` keeps the current value plain;
          // `mb` would strike it out, as if it had been replaced.
          choice="local"
          emptyText="empty"
          differs
          description={describe(r)}
        />
      ))}
    </div>
  )
}

function Matching({ item }: { item: ReviewItem }): React.JSX.Element | null {
  const [open, setOpen] = useState(false)
  const fields = matchingFields(item)
  if (fields.length === 0) return null
  return (
    <div className="mb-more">
      <button className="mb-more__toggle" aria-expanded={open} onClick={() => setOpen(!open)}>
        <span aria-hidden="true">{open ? '▾' : '▸'}</span>
        {fields.length === 1 ? '1 field matches' : `${fields.length} fields match`}
      </button>
      {open && (
        <dl className="review-matching">
          {fields.map((f) => (
            <React.Fragment key={f.key}>
              <dt>{f.label}</dt>
              <dd>{f.value}</dd>
            </React.Fragment>
          ))}
        </dl>
      )}
    </div>
  )
}

function ItemBody({
  item,
  entry,
  onPick,
  onRetry
}: {
  item: ReviewItem
  entry: ReviewEntry
  onPick: (mbid: string) => void
  onRetry: () => void
}): React.JSX.Element {
  const differing = detailRows(item)
  const applied = appliedRows(item)
  const kept = keptSummary(item)
  const unplaced = unplacedTracks(item)
  const message = item.check && !item.check.ok ? item.check.message : null
  return (
    <>
      <LimitedBanner entry={entry} onRetry={onRetry} />
      {entry.problem && (
        <div className="mb-warning-banner" data-review-problem="">
          {entry.problem}
        </div>
      )}
      <FailedTracks item={item} />
      {(message || entry.note) && (
        <div className="mb-warning-banner" role="status">
          {message || entry.note}
        </div>
      )}
      {entry.failed && (
        <div className="mb-warning-banner mb-warning-banner--action" role="status">
          <span>Kamp couldn’t get an answer. What’s shown may be out of date.</span>
          <button className="album-secondary-btn" onClick={onRetry}>
            Try again
          </button>
        </div>
      )}
      <ul className="review-reasons" aria-label="Why this album is here">
        {item.reasons.map((r) => (
          <li key={r.code}>
            <ReasonChip tone="warning">{r.text}</ReasonChip>
            <span>{reasonDetail(r.code)}</span>
          </li>
        ))}
      </ul>
      <Candidates item={item} entry={entry} onPick={onPick} />
      <section className="review-section" aria-label="Differences" data-review-diff="">
        {item.proposal.release_mbid ? (
          <>
            <h3 className="review-section__title">{differText(item.differing_fields)}</h3>
            {differing.length > 0 ? (
              <p className="review-section__note">Your value first, the release’s below it.</p>
            ) : (
              <p className="review-section__note">Your files already say what this release says.</p>
            )}
            <DiffRows
              rows={differing}
              describe={(r) => describeReadOnly(r.a11yName, r.current, r.proposed, 'differs')}
            />
            <Matching key={item.id} item={item} />
          </>
        ) : (
          <>
            <h3 className="review-section__title">No release to compare</h3>
            <p className="review-section__note">
              Kamp has no MusicBrainz release for this album, so there is nothing to suggest.
            </p>
          </>
        )}
        {kept.length > 0 && (
          <p className="review-section__note">Kept because you edited it: {kept.join(', ')}.</p>
        )}
        {unplaced.length > 0 && (
          <p className="review-section__note">Not on this release: {unplaced.join('; ')}.</p>
        )}
      </section>
      {applied.length > 0 && (
        <section className="review-section" aria-label="What Kamp changed" data-review-applied="">
          <h3 className="review-section__title">What Kamp changed</h3>
          <p className="review-section__note">The value it had first, what Kamp wrote below it.</p>
          <DiffRows
            rows={applied}
            describe={(r) =>
              `${r.a11yName}: was ${r.current || 'empty'}, Kamp wrote ${r.proposed || 'nothing'}`
            }
          />
        </section>
      )}
    </>
  )
}

/** The selected album. *row* is the list's, so its name shows before the item loads. */
export function ReviewDetail({
  row,
  onClose,
  onRun
}: {
  row: ReviewRow | null
  onClose: () => void
  onRun: (action: KeyAction) => void
}): React.JSX.Element | null {
  const entry = useStore((s) => (row ? s.reviews.entries[row.id] : undefined)) ?? EMPTY_ENTRY
  const pickReview = useStore((s) => s.pickReview)
  const retryReview = useStore((s) => s.retryReview)
  const tooltip = useTooltip()
  const accepted = useStore((s) => s.reviews.accepted)
  const card = useRef<HTMLElement>(null)
  const seen = useRef(accepted)
  useLayoutEffect(() => {
    const reduced = window.matchMedia('(prefers-reduced-motion: reduce)').matches
    const settle = settleFor(seen.current, accepted, reduced)
    seen.current = accepted
    if (settle) card.current?.animate(settle.frames, settle.ms)
  }, [accepted])
  if (!row) return null
  const { item } = entry
  const percent = confidencePercent(row.confidence)
  return (
    // The pane scrolls, so it is a tab stop: arrows then scroll it.
    <section
      ref={card}
      className="review-detail"
      tabIndex={0}
      aria-label={`${artistLabel(row)}, ${albumLabel(row)}`}
      data-review-detail={row.id}
    >
      <header className="review-detail__header">
        <ReviewArt row={row} className="review-detail__art" />
        <div className="review-detail__names">
          <h2 className="review-detail__album">{albumLabel(row)}</h2>
          <div>{artistLabel(row)}</div>
          <div className="review-detail__facts" {...tooltip(TOOLTIPS.REVIEW_CONFIDENCE)}>
            {row.track_count === 1 ? '1 track' : `${row.track_count} tracks`} ·{' '}
            {percent === null ? 'no match to score' : `best match ${percent}%`}
          </div>
        </div>
        <button className="review-detail__close" onClick={onClose} aria-label="Close details">
          ✕
        </button>
      </header>
      <ReviewActions id={row.id} entry={entry} onRun={onRun} />
      {item ? (
        <ItemBody
          item={item}
          entry={entry}
          onPick={(mbid) => void pickReview(row.id, mbid)}
          onRetry={() => void retryReview(row.id)}
        />
      ) : entry.failed ? (
        <div className="review-empty" role="status">
          <p className="review-empty__title">Couldn’t load this album</p>
          <button className="album-secondary-btn" onClick={() => void retryReview(row.id)}>
            Try again
          </button>
        </div>
      ) : (
        <div role="status" aria-label="Loading the differences">
          {Array.from({ length: 4 }, (_, i) => (
            <div key={i} className="review-skeleton review-skeleton--line" />
          ))}
        </div>
      )}
    </section>
  )
}
