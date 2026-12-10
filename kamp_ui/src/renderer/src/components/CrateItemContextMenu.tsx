// The right-click menu on a crate record (KAMP-791): its title row, its bin
// sleeve, or the record on the deck.
//
// Both items act on `item.item_url`. Copy goes through the store's
// copyCrateItemUrl, the same action as the C key, so a copy from the menu is
// recorded as engagement exactly like one from the keyboard: one action, one
// path. Opening is not recorded yet — that needs a new discovery_events kind.
//
// "Bandcamp" even for a custom artist domain (KAMP-638): those pages are still
// Bandcamp pages, served under the artist's own name.
import React from 'react'
import { useStore } from '../store'
import { ContextMenu } from './ContextMenu'
import { BandcampIcon, ShareIcon } from './TransportIcons'
import type { CrateItem } from '../api/client'

interface Props {
  x: number
  y: number
  item: CrateItem
  onClose: () => void
}

const iconStyle: React.CSSProperties = {
  marginRight: 6,
  verticalAlign: 'middle',
  flexShrink: 0,
  display: 'inline-flex'
}

export function CrateItemContextMenu({ x, y, item, onClose }: Props): React.JSX.Element {
  const copyCrateItemUrl = useStore((s) => s.copyCrateItemUrl)

  return (
    <ContextMenu x={x} y={y} onClose={onClose}>
      <button
        className="track-context-menu-item"
        onClick={() => {
          // Main refuses anything that is not a web page (externalUrl.ts).
          window.api.openExternal(item.item_url)
          onClose()
        }}
      >
        <span style={iconStyle}>
          <BandcampIcon size={12} />
        </span>
        Open on Bandcamp
      </button>
      <button
        className="track-context-menu-item"
        onClick={() => {
          void copyCrateItemUrl(item)
          onClose()
        }}
      >
        <span style={iconStyle}>
          <ShareIcon size={12} />
        </span>
        Copy Bandcamp link
      </button>
    </ContextMenu>
  )
}
