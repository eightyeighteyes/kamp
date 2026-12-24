import React, { useEffect, useMemo, useRef, useState } from 'react'
import { fetchMusicBrainzRelease } from '../api/client'
import type {
  MusicBrainzCandidate,
  MusicBrainzRelease,
  MusicBrainzTrack,
  Track
} from '../api/client'
import {
  artistDiffers,
  defaultAlbumSelection,
  defaultTrackArtistSelection,
  defaultTrackSelection,
  findMBTrack,
  trackKey
} from '../../../shared/mbCompare'
import { CandidateNav } from './CandidateNav'
import { FieldDiffRow } from './FieldDiffRow'
import { ReasonChip } from './ReasonChip'

// Fields that can be toggled between local and MB values.
type FieldId = 'title' | 'album_artist' | 'release_date' | 'label'

// Per-track selection key: "disc-track"
type TrackKey = string

type SelectionState = {
  album: Record<FieldId, 'local' | 'mb'>
  tracks: Record<TrackKey, 'local' | 'mb'>
  // Per-track artist choice, keyed like `tracks` (KAMP-583).
  trackArtists: Record<TrackKey, 'local' | 'mb'>
}

// One entry per local track the modal could resolve to an MB track. Resolution
// happens HERE, once, and the resolved MB track travels with the choice —
// previously the modal resolved with findMBTrack's disc normalisation but the
// apply path re-derived its own key from raw MB coords, so on a disc-shifted
// album the modal showed a toggle and Apply silently skipped the track.
export type MBTrackApply = {
  localId: number
  mb: MusicBrainzTrack
  title: 'local' | 'mb'
  artist: 'local' | 'mb'
}

export type MBApplyPayload = {
  album: Record<FieldId, 'local' | 'mb'>
  tracks: MBTrackApply[]
  // Full release only: applying a shallow candidate would stamp a new
  // mb_release_id while leaving every track's recording id stale (KAMP-584).
  release: MusicBrainzRelease
}

type Props = {
  candidates: MusicBrainzCandidate[]
  localTracks: Track[]
  onApply: (payload: MBApplyPayload) => void
  onClose: () => void
}

const FIELD_LABELS: Record<FieldId, string> = {
  title: 'Album',
  album_artist: 'Artist',
  release_date: 'Release Date',
  label: 'Label'
}

// Names for assistive tech: the visible labels alone ("Album", "Artist") would
// leave "Artist" ambiguous between the album artist and a track's artist.
const FIELD_A11Y_NAMES: Record<FieldId, string> = {
  title: 'Album title',
  album_artist: 'Album artist',
  release_date: 'Release date',
  label: 'Label'
}

export function MusicBrainzModal({
  candidates,
  localTracks,
  onApply,
  onClose
}: Props): React.JSX.Element {
  const localAlbum = localTracks[0]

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

  const [sel, setSel] = useState<SelectionState>(() => ({
    album: defaultAlbumSelection(candidate, localTracks),
    tracks: release ? defaultTrackSelection(release, localTracks) : {},
    trackArtists: release ? defaultTrackArtistSelection(release, localTracks) : {}
  }))

  // Reset selection when the active candidate changes (render-time derived
  // state pattern), keyed by mbid so the shallow → hydrated swap of the same
  // candidate does NOT wipe the user's album-field toggles.
  const [prevMbid, setPrevMbid] = useState(candidate.mbid)
  const [trackDefaultsFor, setTrackDefaultsFor] = useState<string | null>(
    release ? candidate.mbid : null
  )
  if (candidate.mbid !== prevMbid) {
    setPrevMbid(candidate.mbid)
    setSel({
      album: defaultAlbumSelection(candidate, localTracks),
      tracks: release ? defaultTrackSelection(release, localTracks) : {},
      trackArtists: release ? defaultTrackArtistSelection(release, localTracks) : {}
    })
    setTrackDefaultsFor(release ? candidate.mbid : null)
  } else if (release && trackDefaultsFor !== candidate.mbid) {
    // Hydration just resolved for the viewed candidate: merge in the
    // per-track defaults without touching album-field selections.
    setTrackDefaultsFor(candidate.mbid)
    setSel((s) => ({
      ...s,
      tracks: defaultTrackSelection(release, localTracks),
      trackArtists: defaultTrackArtistSelection(release, localTracks)
    }))
  }

  useEffect(() => {
    const handler = (e: KeyboardEvent): void => {
      if (e.key === 'Escape') onClose()
    }
    document.addEventListener('keydown', handler)
    return () => document.removeEventListener('keydown', handler)
  }, [onClose])

  const setAlbumField = (field: FieldId, v: 'local' | 'mb'): void =>
    setSel((s) => ({ ...s, album: { ...s.album, [field]: v } }))

  const setTrackField = (key: TrackKey, v: 'local' | 'mb'): void =>
    setSel((s) => ({ ...s, tracks: { ...s.tracks, [key]: v } }))

  const setTrackArtistField = (key: TrackKey, v: 'local' | 'mb'): void =>
    setSel((s) => ({ ...s, trackArtists: { ...s.trackArtists, [key]: v } }))

  // Resolve local → MB once, at Apply, so the caller never re-derives keys.
  const buildApplyTracks = (r: MusicBrainzRelease): MBTrackApply[] => {
    const out: MBTrackApply[] = []
    for (const local of localTracks) {
      const mb = findMBTrack(r, local)
      if (!mb) continue
      const key = trackKey(local.disc_number, local.track_number)
      out.push({
        localId: local.id,
        mb,
        title: sel.tracks[key] ?? 'local',
        artist: sel.trackArtists[key] ?? 'local'
      })
    }
    return out
  }

  const albumFieldRows: Array<{ field: FieldId; localVal: string; mbVal: string }> = useMemo(
    () => [
      {
        field: 'title',
        localVal: localAlbum?.album ?? '',
        mbVal: candidate.title
      },
      {
        field: 'album_artist',
        localVal: localAlbum?.album_artist ?? '',
        mbVal: candidate.album_artist
      },
      {
        field: 'release_date',
        localVal: localAlbum?.release_date ?? '',
        mbVal: candidate.release_date
      },
      {
        field: 'label',
        localVal: localAlbum?.label ?? '',
        mbVal: candidate.label
      }
    ],
    [candidate, localAlbum]
  )

  return (
    <div className="modal-backdrop" role="presentation" onClick={onClose}>
      <div
        className="modal mb-modal"
        role="dialog"
        aria-modal="true"
        aria-labelledby="mb-modal-title"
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

        {/* Body */}
        <div className="mb-modal__body">
          {/* Album-level fields */}
          <div className="mb-modal__section-label">Album</div>
          {albumFieldRows.map(({ field, localVal, mbVal }) => (
            <FieldDiffRow
              key={field}
              label={FIELD_LABELS[field]}
              a11yName={FIELD_A11Y_NAMES[field]}
              local={localVal}
              mb={mbVal}
              choice={sel.album[field]}
              onChoose={(v) => setAlbumField(field, v)}
              emptyText="empty"
            />
          ))}

          {/* Track-level titles (available once the candidate is hydrated) */}
          <div className="mb-modal__section-label">Tracks</div>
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
          {release &&
            localTracks.map((local) => {
              const mb = findMBTrack(release, local)
              const key = trackKey(local.disc_number, local.track_number)

              if (!mb) {
                return (
                  <div key={local.id} className="mb-cmp-row mb-cmp-row--unmatched">
                    <span className="mb-cmp-row__label">
                      {local.disc_number > 1 ? `${local.disc_number}-` : ''}
                      {local.track_number}
                    </span>
                    <div className="mb-cmp-row__values" style={{ gridColumn: '2 / -1' }}>
                      <span className="mb-cmp-row__local">{local.title}</span>
                      <span className="mb-cmp-row__mb--no-match">no MB match</span>
                    </div>
                  </div>
                )
              }

              // Artist gets its own row, but only where MB actually disagrees:
              // on a single-artist album every track would otherwise carry a
              // redundant row with nothing to choose (KAMP-583).
              const showArtist = artistDiffers(mb, local)
              const trackLabel = `${local.disc_number > 1 ? `${local.disc_number}-` : ''}${local.track_number}`
              return (
                <React.Fragment key={local.id}>
                  <FieldDiffRow
                    label={trackLabel}
                    a11yName={`Track ${trackLabel} title`}
                    local={local.title}
                    mb={mb.title}
                    choice={sel.tracks[key] ?? 'local'}
                    onChoose={(v) => setTrackField(key, v)}
                  />
                  {showArtist && (
                    <FieldDiffRow
                      variant="sub"
                      label="artist"
                      a11yName={`Track ${trackLabel} artist`}
                      local={local.artist}
                      mb={mb.artist}
                      choice={sel.trackArtists[key] ?? 'local'}
                      onChoose={(v) => setTrackArtistField(key, v)}
                      emptyText="empty"
                    />
                  )}
                </React.Fragment>
              )
            })}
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
            onClick={() =>
              release && onApply({ album: sel.album, tracks: buildApplyTracks(release), release })
            }
          >
            Apply selected
          </button>
        </div>
      </div>
    </div>
  )
}
