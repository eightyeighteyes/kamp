// KAMP-849: one advanced edit from opening to leaving: reading the rows, the
// save, and the question asked before pending edits are dropped. The store
// holds the state and passes in the requests, so `node --test` can answer them
// in any order. What each step does to the rows is in advancedEdit.ts.

import {
  buildEdits,
  failSave,
  isDirty,
  openDraft,
  rebase,
  saveBlock,
  settleSave,
  stage,
  startSave
} from './advancedEdit.ts'
import type { BatchEdit, BatchReply, Draft, GridField, GridTrack } from './advancedEdit.ts'

export type AlbumRef = { album_artist: string; album: string; track_id: number | null }

export type AdvancedState = {
  /** The album being edited, or null when advanced edit is off. */
  album: AlbumRef | null
  /** Null until the album's tracks have been read. */
  draft: Draft | null
  /** Something wants to leave, and there are edits to lose. */
  asking: boolean
}
export const CLOSED_ADVANCED: AdvancedState = { album: null, draft: null, asking: false }

export type AdvancedSession = {
  open: (album: AlbumRef) => Promise<void>
  /** Leave, by the same question as everything else that would. */
  close: () => void
  /**
   * Run *leave*, which takes the user away from the grid. With edits pending it
   * waits for an answer. Several can wait: the breadcrumb clears the album and
   * the artist in two calls, and dropping the second would leave it half done.
   */
  guard: (leave: () => void) => void
  keep: () => void
  discard: () => void
  /** The album has a new name. */
  follow: (album: AlbumRef) => void
  /** Read the rows again, keeping what is pending. */
  reload: () => Promise<void>
  /** Kamp wrote *trackId*'s file itself, so its new version is no surprise. */
  release: (trackId: number) => void
  change: (fn: (draft: Draft) => Draft) => void
  stage: (id: number, field: GridField, value: string) => void
  save: () => Promise<void>
}

export function createAdvancedSession({
  get,
  set,
  api,
  tell,
  onSaved
}: {
  get: () => AdvancedState
  set: (change: (s: AdvancedState) => Partial<AdvancedState>) => void
  api: {
    getTracks: (album: AlbumRef) => Promise<GridTrack[]>
    batchTags: (edits: BatchEdit[]) => Promise<BatchReply>
  }
  tell: (text: string) => void
  /** After every save, answered or not: the library may have changed. */
  onSaved: (reply: BatchReply | null) => void
}): AdvancedSession {
  // Not state: nothing renders from these.
  let visit = 0
  let read = 0
  let waiting: (() => void)[] = []
  const released = new Set<number>()

  const reset = (): void => {
    visit++
    read++
    released.clear()
    set(() => CLOSED_ADVANCED)
  }
  const change: AdvancedSession['change'] = (fn) =>
    set((s) => (s.draft ? { draft: fn(s.draft) } : {}))
  const pending = (): boolean => {
    const { draft } = get()
    return draft !== null && isDirty(draft)
  }
  const proceed = (): void => {
    const leaving = waiting
    waiting = []
    reset()
    for (const leave of leaving) leave()
  }

  const session: AdvancedSession = {
    open: async (album) => {
      reset()
      const mine = visit
      set(() => ({ album }))
      try {
        const tracks = await api.getTracks(album)
        if (visit === mine) set(() => ({ draft: openDraft(tracks) }))
      } catch {
        if (visit !== mine) return
        reset()
        tell('Kamp couldn’t read this album’s files.')
      }
    },
    close: () => session.guard(() => undefined),
    guard: (leave) => {
      if (!pending()) {
        if (get().album) reset()
        leave()
        return
      }
      waiting.push(leave)
      set(() => ({ asking: true }))
    },
    keep: () => {
      waiting = []
      set(() => ({ asking: false }))
    },
    discard: proceed,
    follow: (album) => set((s) => (s.album ? { album } : {})),
    reload: async () => {
      const { album, draft } = get()
      if (!album || !draft) return
      const mine = ++read
      let tracks: GridTrack[]
      try {
        tracks = await api.getTracks(album)
      } catch {
        return // The next change reads again.
      }
      // Overtaken, or an album that is being renamed and reads back empty.
      if (read !== mine || tracks.length === 0) return
      const moved = new Set(released)
      released.clear()
      change((d) => rebase(d, tracks, moved))
    },
    release: (trackId) => void released.add(trackId),
    change,
    stage: (id, field, value) => change((d) => stage(d, [{ id, field, value }])),
    save: async () => {
      const { draft } = get()
      if (!draft || saveBlock(draft) !== null) return
      const mine = visit
      const edits = buildEdits(draft)
      change(startSave)
      let reply: BatchReply | null = null
      try {
        reply = await api.batchTags(edits)
      } catch {
        // No answer is not "nothing was written".
      }
      onSaved(reply)
      if (visit !== mine) return
      // A read that was out may hold the files as they were before.
      read++
      if (reply) {
        const answer = reply
        change((d) => settleSave(d, answer))
      } else {
        for (const e of edits) released.add(e.track_id)
        change(failSave)
      }
      if (get().asking && !pending()) proceed()
      else await session.reload()
    }
  }
  return session
}
