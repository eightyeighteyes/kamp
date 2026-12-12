/**
 * The album page's hero and play controls, shared by the Library album page
 * (TrackList) and the wishlist album page (KAMP-818), so the two look the same
 * and change together. Presentational only: no store reads, no editing state.
 * TrackList keeps its edit-mode behaviour (resize, art pan, hero menu) on top.
 */

import React, { useState } from 'react'
import { useTooltip } from '../hooks/useTooltip'
import { TOOLTIPS } from '../tooltipStrings'
import { PauseIcon, PlayIcon, PlayNextIcon, QueueAddIcon } from './TransportIcons'

//: The hero's default height (percent of the view), the Library's own.
export const HERO_DEFAULT = 45

export function HeroImage({
  src,
  objectPositionY = 0
}: {
  src: string
  objectPositionY?: number
}): React.JSX.Element {
  const [loaded, setLoaded] = useState(false)
  return (
    <img
      className={`track-list-hero-img${loaded ? ' loaded' : ''}`}
      src={src}
      alt=""
      draggable={false}
      style={{ objectPosition: `center ${objectPositionY}%` }}
      onLoad={() => setLoaded(true)}
      onError={() => setLoaded(false)}
    />
  )
}

// The full-width art (taller than the hero, so it bleeds into the track list)
// and the gradient overlay that spans the view. Handlers are the caller's.
export function AlbumHero({
  src,
  objectPositionY,
  title,
  onMouseDown,
  onContextMenu
}: {
  src: string | null
  objectPositionY?: number
  title?: string
  onMouseDown?: React.MouseEventHandler<HTMLDivElement>
  onContextMenu?: React.MouseEventHandler<HTMLDivElement>
}): React.JSX.Element {
  return (
    <>
      <div
        className={`track-list-hero${src ? ' has-art' : ''}`}
        title={title}
        onMouseDown={onMouseDown}
        onContextMenu={onContextMenu}
      >
        {src && <HeroImage src={src} objectPositionY={objectPositionY} />}
      </div>
      {/* Overlay spans the full view so the gradient covers both hero and the top of the track list */}
      <div className="track-list-hero-overlay" />
    </>
  )
}

type ButtonExtras = Record<string, string | boolean | undefined>

// Add to queue, Play next, Play all: the Library's control row. *extras*
// carries per-button attributes a page needs (the wishlist's data hooks).
export function AlbumPlayControls({
  onQueue,
  onPlayNext,
  onPlay,
  playing = false,
  disabled = false,
  extras = {}
}: {
  onQueue: () => void
  onPlayNext: () => void
  onPlay: () => void
  playing?: boolean
  disabled?: boolean
  extras?: { queue?: ButtonExtras; next?: ButtonExtras; play?: ButtonExtras }
}): React.JSX.Element {
  const tooltip = useTooltip()
  return (
    <div className="album-controls">
      <button
        className="album-secondary-btn"
        {...tooltip(TOOLTIPS.LIBRARY_ADD_TO_QUEUE)}
        aria-label="Add album to queue"
        disabled={disabled}
        onClick={onQueue}
        {...extras.queue}
      >
        <QueueAddIcon size={16} />
      </button>
      <button
        className="album-secondary-btn"
        {...tooltip(TOOLTIPS.LIBRARY_PLAY_NEXT)}
        aria-label="Play album next"
        disabled={disabled}
        onClick={onPlayNext}
        {...extras.next}
      >
        <PlayNextIcon size={16} />
      </button>
      <button
        className="play-all-btn"
        aria-label={playing ? 'Pause' : 'Play all'}
        disabled={disabled}
        onClick={onPlay}
        {...extras.play}
      >
        {playing ? <PauseIcon size={18} /> : <PlayIcon size={18} />}
      </button>
    </div>
  )
}
