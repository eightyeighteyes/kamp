import React from 'react'
import { useStore } from '../store'
import { getTracksForAlbum, downloadAlbum, trackUri } from '../api/client'
import { RemoveFromQueueIcon } from './TransportIcons'
import type { Album } from '../api/client'
import { ContextMenu } from './ContextMenu'
import { revealInFinderLabel } from '../hooks/platformLabel'
import { useAddToPlaylist } from '../hooks/useAddToPlaylist'
import {
  DownloadArrowIcon,
  FavoriteIcon,
  PlayNextIcon,
  QueueAddIcon,
  ShareIcon
} from './TransportIcons'

interface Props {
  x: number
  y: number
  album: Album
  onClose: () => void
}

export function AlbumContextMenu({ x, y, album, onClose }: Props): React.JSX.Element {
  const playAlbumNext = useStore((s) => s.playAlbumNext)
  const addAlbumToQueue = useStore((s) => s.addAlbumToQueue)
  const setAlbumFavorite = useStore((s) => s.setAlbumFavorite)
  const markAlbumDownloading = useStore((s) => s.markAlbumDownloading)
  const removeDownload = useStore((s) => s.removeDownload)
  const showFlashToast = useStore((s) => s.showFlashToast)
  const openPlaylist = useStore((s) => s.openPlaylist)

  // Fetch tracks client-side so the album's per-track ids are available (the
  // album card itself carries no track ids). This also handles missing-album
  // cards, which are looked up by album.track_id (a separate album-identity key).
  const { submenu, modal } = useAddToPlaylist({
    getIds: async () =>
      (await getTracksForAlbum(album.album_artist, album.album, album.track_id)).map((t) => t.id),
    onClose,
    onCreated: openPlaylist
  })

  return (
    <>
      {!modal && (
        <ContextMenu x={x} y={y} onClose={onClose}>
          <button
            className="track-context-menu-item"
            onClick={() => {
              void playAlbumNext(album.album_artist, album.album, album.track_id)
              onClose()
            }}
          >
            <span
              style={{
                marginRight: 6,
                verticalAlign: 'middle',
                flexShrink: 0,
                display: 'inline-flex'
              }}
            >
              <PlayNextIcon size={12} />
            </span>
            Play Next
          </button>
          <button
            className="track-context-menu-item"
            onClick={() => {
              void addAlbumToQueue(album.album_artist, album.album, album.track_id)
              onClose()
            }}
          >
            <span
              style={{
                marginRight: 6,
                verticalAlign: 'middle',
                flexShrink: 0,
                display: 'inline-flex'
              }}
            >
              <QueueAddIcon size={12} />
            </span>
            Add to Queue
          </button>
          <button
            className="track-context-menu-item"
            onClick={() => {
              void setAlbumFavorite(album.album_artist, album.album, !album.favorite)
              onClose()
            }}
          >
            <span
              style={{
                marginRight: 6,
                verticalAlign: 'middle',
                flexShrink: 0,
                display: 'inline-flex'
              }}
            >
              <FavoriteIcon active={!album.favorite} size={12} />
            </span>
            {album.favorite ? 'Remove from Favorites' : 'Add to Favorites'}
          </button>
          {album.album_url && (
            <button
              className="track-context-menu-item"
              onClick={() => {
                void navigator.clipboard.writeText(album.album_url!)
                showFlashToast(`Copied link to ${album.album}`)
                onClose()
              }}
            >
              <span
                style={{
                  marginRight: 6,
                  verticalAlign: 'middle',
                  flexShrink: 0,
                  display: 'inline-flex'
                }}
              >
                <ShareIcon size={12} />
              </span>
              Copy Bandcamp link
            </button>
          )}
          {album.source !== 'local' && (
            <button
              className="track-context-menu-item track-context-menu-item--action"
              onClick={() => {
                // KAMP-552: sale_item_id is on the album (parsed server-side).
                const saleItemId = album.sale_item_id ?? null
                if (saleItemId) {
                  markAlbumDownloading(saleItemId)
                  void downloadAlbum(saleItemId)
                }
                onClose()
              }}
            >
              <span
                style={{
                  marginRight: 6,
                  verticalAlign: 'middle',
                  flexShrink: 0,
                  display: 'inline-flex'
                }}
              >
                <DownloadArrowIcon size={12} />
              </span>
              Download this album
            </button>
          )}
          {album.source === 'local' &&
            album.sale_item_id &&
            (album.num_streamable_tracks ?? 0) > 0 && (
              <button
                className="track-context-menu-item track-context-menu-item--action"
                onClick={() => {
                  void removeDownload(album.sale_item_id!)
                  onClose()
                }}
              >
                <span
                  style={{
                    marginRight: 6,
                    verticalAlign: 'middle',
                    flexShrink: 0,
                    display: 'inline-flex'
                  }}
                >
                  <RemoveFromQueueIcon size={12} />
                </span>
                Remove download
              </button>
            )}
          {album.source === 'local' && (
            <button
              className="track-context-menu-item"
              onClick={async () => {
                // Resolve the on-disk path from the album's first track (missing-album
                // cards resolve their single track by track_id).
                const tracks = await getTracksForAlbum(
                  album.album_artist,
                  album.album,
                  album.track_id
                )
                const filePath = tracks[0] ? trackUri(tracks[0]) : ''
                if (filePath) window.api.showItemInFolder(filePath)
                onClose()
              }}
            >
              {revealInFinderLabel()}
            </button>
          )}
          {submenu}
        </ContextMenu>
      )}
      {modal}
    </>
  )
}
