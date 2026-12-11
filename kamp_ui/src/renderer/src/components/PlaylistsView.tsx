/**
 * Playlists view (KAMP-795): the playlist grid, or the open playlist.
 *
 * A top-level view of its own (kamp.playlists) rather than a sub-tab of the
 * Library, where it was hard to find. No wrapper element: the grid and the
 * playlist view are laid out as direct children of .main-content (the active
 * .view-pane is display:contents), which is what their CSS expects.
 */

import React from 'react'
import { useStore } from '../store'
import { PlaylistGrid } from './PlaylistGrid'
import { PlaylistView } from './PlaylistView'

export function PlaylistsView(): React.JSX.Element {
  const selectedPlaylist = useStore((s) => s.library.selectedPlaylist)
  return selectedPlaylist ? <PlaylistView /> : <PlaylistGrid />
}
