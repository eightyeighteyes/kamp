// KAMP-849: what the MusicBrainz dialog's Apply does, in order. The requests
// are passed in, so `node --test` can fail any of them. Every step that fails
// is told, and stops only what needs its result.

import { totalText } from './advancedEdit.ts'
import type { BatchEdit, BatchReply, GridTrack } from './advancedEdit.ts'
import type { AlbumRef } from './advancedSession.ts'
import type { AlbumFieldId, Choice, MBTrackApply } from './mbCompare.ts'

export type ApplyTrack = GridTrack & { mb_recording_id: string }

type MBTrackLike = {
  disc_number: number
  track_number: number
  title: string
  artist: string
  recording_mbid: string
}

export type MBApply<M extends MBTrackLike = MBTrackLike> = {
  album: Record<AlbumFieldId, Choice>
  tracks: MBTrackApply<M>[]
  release: {
    mbid: string
    title: string
    album_artist: string
    release_date: string
    label: string
  }
}

type MetaFields = { mb_release_id: string; release_date?: string; label?: string }
type NameFields = { album?: string; album_artist?: string }

export type ApplyApi = {
  patchMeta: (album: AlbumRef, fields: MetaFields) => Promise<unknown>
  /** Null once renamed; a count when other files are in the way. */
  rename: (album: AlbumRef, fields: NameFields) => Promise<{ collision_count: number } | null>
  /** With each file's version: a batch edit has to send one. */
  getTracks: (album: AlbumRef) => Promise<ApplyTrack[]>
  batchTags: (edits: BatchEdit[]) => Promise<BatchReply>
  setRecording: (trackId: number, mbid: string) => Promise<unknown>
}

/** A track, and why a value chosen for it was not written. */
type NotWritten = { title: string; why: string }

/**
 * One batch with everything chosen for the tracks. Batched, so a file that is
 * renamed for its title gets its new number too, and the library is scanned
 * once. A number past the file's own total would fail its whole row, the title
 * with it, so it is left out and named instead.
 */
export function buildBatch(
  chosen: readonly MBTrackApply<MBTrackLike>[],
  tracks: readonly ApplyTrack[]
): { edits: BatchEdit[]; leftOut: NotWritten[] } {
  const byId = new Map(tracks.map((t) => [t.id, t]))
  const edits: BatchEdit[] = []
  const leftOut: NotWritten[] = []
  for (const c of chosen) {
    const track = byId.get(c.localId)
    if (!track) continue
    const title = track.pending_title ?? track.title
    const fields: BatchEdit['fields'] = {}
    for (const [field, choice, what, total] of [
      ['disc_number', c.disc, 'disc', track.disc_total],
      ['track_number', c.number, 'track', track.track_total]
    ] as const) {
      const n = c.mb[field]
      if (choice !== 'mb' || n < 1 || n === track[field]) continue
      if (total && n > total) {
        leftOut.push({ title, why: `${what} ${n}, its file says ${totalText(field, total)}` })
      } else fields[field] = n
    }
    if (c.title === 'mb' && c.mb.title && c.mb.title !== title) fields.title = c.mb.title
    if (c.artist === 'mb' && c.mb.artist && c.mb.artist !== track.artist) {
      fields.artist = c.mb.artist
    }
    if (Object.keys(fields).length > 0) {
      edits.push({ track_id: track.id, file_version: track.file_version ?? null, fields })
    }
  }
  return { edits, leftOut }
}

const LISTED = 3

function notWrittenText(items: readonly NotWritten[]): string {
  const shown = items.slice(0, LISTED).map((i) => `“${i.title}” (${i.why})`)
  const more = items.length - shown.length
  return `Not written: ${shown.join(', ')}${more > 0 ? ` and ${more} more` : ''}.`
}

const messageOf = (err: unknown): string => (err instanceof Error ? err.message : String(err))
const sentence = (text: string): string => (/[.!?]$/.test(text) ? text : `${text}.`)

/** Apply *payload* to *album*. Returns what went wrong, or null. */
export async function applyRelease<M extends MBTrackLike>(
  album: AlbumRef,
  { album: fields, tracks: chosen, release }: MBApply<M>,
  api: ApplyApi
): Promise<string | null> {
  const problems: string[] = []

  const meta: MetaFields = { mb_release_id: release.mbid }
  if (fields.release_date === 'mb' && release.release_date) meta.release_date = release.release_date
  if (fields.label === 'mb' && release.label) meta.label = release.label
  try {
    await api.patchMeta(album, meta)
  } catch {
    problems.push('Kamp couldn’t write the album’s release.')
  }

  const name: NameFields = {}
  if (fields.title === 'mb' && release.title && release.title !== album.album) {
    name.album = release.title
  }
  if (
    fields.album_artist === 'mb' &&
    release.album_artist &&
    release.album_artist !== album.album_artist
  ) {
    name.album_artist = release.album_artist
  }
  // The tracks are read under the name the album has after this, which is the
  // old one when the rename was refused.
  let now = album
  if (Object.keys(name).length > 0) {
    try {
      const met = await api.rename(album, name)
      if (met === null) now = { ...album, ...name }
      else {
        const files =
          met.collision_count === 1
            ? 'a file with its name is'
            : `${met.collision_count} files with those names are`
        problems.push(`The album wasn’t renamed: ${files} already there.`)
      }
    } catch (err) {
      problems.push(sentence(`The album wasn’t renamed: ${messageOf(err)}`))
    }
  }

  let tracks: ApplyTrack[]
  try {
    tracks = await api.getTracks(now)
  } catch {
    problems.push('Kamp couldn’t read the album’s files, so no track was changed.')
    return problems.join(' ')
  }

  const { edits, leftOut } = buildBatch(chosen, tracks)
  if (edits.length > 0) {
    try {
      const { results } = await api.batchTags(edits)
      const titles = new Map(tracks.map((t) => [t.id, t.pending_title ?? t.title]))
      for (const r of results) {
        if (r.status !== 'failed') continue
        leftOut.push({
          title: titles.get(r.track_id) ?? '',
          why: r.message ?? 'Kamp couldn’t write it'
        })
      }
    } catch {
      problems.push('Kamp couldn’t confirm the changes to the tracks.')
    }
  }
  if (leftOut.length > 0) problems.push(notWrittenText(leftOut))

  // Which recording a track is doesn't depend on which values were chosen.
  const held = new Map(tracks.map((t) => [t.id, t.mb_recording_id]))
  const linked = await Promise.allSettled(
    chosen
      .filter((c) => c.mb.recording_mbid && held.get(c.localId) !== undefined)
      .filter((c) => c.mb.recording_mbid !== held.get(c.localId))
      .map((c) => api.setRecording(c.localId, c.mb.recording_mbid))
  )
  const unlinked = linked.filter((r) => r.status === 'rejected').length
  if (unlinked > 0) {
    problems.push(
      `Kamp couldn’t link ${unlinked} ${unlinked === 1 ? 'track' : 'tracks'} to MusicBrainz.`
    )
  }
  return problems.length > 0 ? problems.join(' ') : null
}
