/**
 * "Add to Playlist" for a context menu whose tracks are fetched on demand: a
 * library album card (its tracks aren't on the card) or a wishlist release
 * (its tracks get rows only when used, KAMP-809).
 *
 * Owns the submenu, the duplicate-track prompt and the adds, so a menu only
 * says how to get its ids. Extracted from AlbumContextMenu for KAMP-809 rather
 * than copied into a second menu.
 */

import React, { useState } from 'react'
import { useStore } from '../store'
import { getPlaylistTracks } from '../api/client'
import type { Playlist } from '../api/client'
import { ContextMenuSubmenu } from '../components/ContextMenuSubmenu'
import { DuplicatePlaylistTrackModal } from '../components/DuplicatePlaylistTrackModal'
import { truncateTitle } from '../utils/truncateTitle'

type DuplicateModalState = {
  playlistId: number
  playlistName: string
  allIds: number[]
  uniqueIds: number[]
}

export function useAddToPlaylist({
  getIds,
  onClose,
  onCreated
}: {
  // The tracks to add. An empty list (nothing playable, a refusal) adds nothing.
  getIds: () => Promise<number[]>
  onClose: () => void
  // What a menu does with a playlist it just created (open it, or not).
  onCreated: (pl: Playlist) => Promise<void>
}): { submenu: React.JSX.Element; modal: React.JSX.Element | null } {
  const playlists = useStore((s) => s.library.playlists)
  const addTrackToPlaylist = useStore((s) => s.addTrackToPlaylist)
  const createPlaylist = useStore((s) => s.createPlaylist)
  const showFlashToast = useStore((s) => s.showFlashToast)
  const [duplicate, setDuplicate] = useState<DuplicateModalState | null>(null)

  const addAll = async (playlistId: number, ids: number[], name: string): Promise<void> => {
    for (const id of ids) await addTrackToPlaylist(playlistId, id)
    showFlashToast(`Added to ${truncateTitle(name, 35)}`)
  }

  const addTo = (playlistId: number): void => {
    const name = playlists.find((p) => p.id === playlistId)?.title ?? ''
    void (async () => {
      const allIds = await getIds()
      if (allIds.length === 0) {
        onClose()
        return
      }
      const existing = new Set((await getPlaylistTracks(playlistId)).map((t) => t.id))
      const uniqueIds = allIds.filter((id) => !existing.has(id))
      if (uniqueIds.length === allIds.length) {
        await addAll(playlistId, allIds, name)
        onClose()
      } else {
        setDuplicate({ playlistId, playlistName: name, allIds, uniqueIds })
      }
    })()
  }

  const addToNew = (): void => {
    onClose()
    void (async () => {
      const ids = await getIds()
      if (ids.length === 0) return
      const pl = await createPlaylist('New Playlist')
      await onCreated(pl)
      for (const id of ids) await addTrackToPlaylist(pl.id, id)
    })()
  }

  const finish = (ids: number[] | null): void => {
    if (duplicate && ids) void addAll(duplicate.playlistId, ids, duplicate.playlistName)
    setDuplicate(null)
    onClose()
  }

  const submenu = (
    <ContextMenuSubmenu label="Add to Playlist">
      {/* KAMP-632: magic (criteria-based) playlists fill themselves from their
          criteria, so adding to them is a no-op. */}
      {playlists
        .filter((pl) => !pl.criteria)
        .map((pl) => (
          <button key={pl.id} className="track-context-menu-item" onClick={() => addTo(pl.id)}>
            {truncateTitle(pl.title)}
          </button>
        ))}
      {playlists.some((pl) => !pl.criteria) && <div className="track-context-menu-divider" />}
      <button className="track-context-menu-item" onClick={addToNew}>
        New Playlist
      </button>
    </ContextMenuSubmenu>
  )

  const modal = duplicate ? (
    <DuplicatePlaylistTrackModal
      playlistName={duplicate.playlistName}
      hasMixed={duplicate.uniqueIds.length > 0}
      onAddAll={() => finish(duplicate.allIds)}
      onAddUnique={() => finish(duplicate.uniqueIds)}
      onCancel={() => finish(null)}
    />
  ) : null

  return { submenu, modal }
}
