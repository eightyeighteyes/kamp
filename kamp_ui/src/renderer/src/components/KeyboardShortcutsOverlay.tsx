import React, { useEffect } from 'react'

const isMac = navigator.platform.startsWith('Mac')
const mod = isMac ? 'Cmd' : 'Ctrl'

type Shortcut = {
  keys: string[]
  description: string
  note?: string
}

type Group = {
  label: string
  shortcuts: Shortcut[]
}

const GROUPS: Group[] = [
  {
    label: 'Playback',
    shortcuts: [
      {
        keys: ['Space'],
        description: 'Play / Pause',
        // KAMP-736: these follow the audio rather than the queue. Noted on
        // Space alone — it is the one people reach for, and repeating it on
        // all three would cost more in scanning than it buys in precision.
        note: 'Acts on whatever is playing, including a crate preview'
      },
      { keys: ['→'], description: 'Next track' },
      { keys: ['←'], description: 'Previous track' }
    ]
  },
  {
    label: 'Navigation',
    shortcuts: [
      { keys: [mod, 'K'], description: 'Focus search' },
      // Ctrl (not Cmd) on all platforms — macOS Cmd+Tab is the OS app switcher.
      { keys: ['Ctrl', 'Tab'], description: 'Cycle views (Shift to reverse)' },
      { keys: ['Q'], description: 'Queue panel' },
      { keys: ['C'], description: 'Collection panel', note: 'Library only' },
      { keys: [mod, ','], description: 'Preferences' }
    ]
  },
  {
    label: 'Queue',
    shortcuts: [{ keys: ['Shift', 'click'], description: 'Range select in Next Up' }]
  },
  {
    label: 'Needs Review',
    shortcuts: [
      {
        keys: ['J'],
        description: 'Next album',
        note: 'Or ↓ in the list'
      },
      {
        keys: ['K'],
        description: 'Previous album',
        note: 'Or ↑ in the list'
      },
      { keys: ['Enter'], description: 'Accept', note: 'Writes the tags and files the album' },
      { keys: ['C'], description: 'Compare with the next release' },
      { keys: ['E'], description: 'Edit the album yourself' },
      { keys: ['S'], description: 'Skip to the end of the list' },
      { keys: ['D'], description: 'Dismiss', note: 'The files stay as they are' },
      { keys: ['R'], description: 'Restore', note: 'In the Dismissed list' },
      { keys: [mod, 'Z'], description: 'Undo the last action' },
      {
        keys: ['Shift', '↓'],
        description: 'Select several albums',
        note: 'Or ↑, or Shift and a click; then Enter, S or D'
      },
      { keys: ['Esc'], description: 'Drop the selection, or close the details' }
    ]
  },
  {
    label: 'Crate',
    shortcuts: [
      {
        keys: [',', '.'],
        description: 'Previous / next record',
        note: 'The only keys that move through the crate'
      },
      {
        keys: ['Space'],
        description: 'Preview / hold',
        note: 'Your queue pauses and comes back'
      },
      {
        keys: ['Enter', 'double-click'],
        description: 'Put this record on',
        note: 'Replaces whatever is on the deck'
      },
      {
        keys: ['drag', 'to deck'],
        description: 'Put this record on',
        note: 'From the record you are looking at, or any row in the list'
      },
      {
        keys: ['←', '→'],
        description: 'Previous / next track',
        note: 'The preview while one is playing, otherwise your own queue'
      },
      {
        keys: ['click', 'transport'],
        description: 'Your queue takes over',
        note: 'The record stays on the deck — press play there to pick it back up'
      },
      {
        keys: ['W'],
        description: 'Wishlist / un-wishlist',
        note: 'Writes to your Bandcamp account'
      },
      { keys: ['C'], description: 'Copy link' },
      { keys: ['Esc'], description: 'Stop the preview, then leave the crate' }
    ]
  },
  {
    label: 'View',
    shortcuts: [
      { keys: [mod, '+'], description: 'Zoom in' },
      { keys: [mod, '-'], description: 'Zoom out' },
      { keys: [mod, '0'], description: 'Actual size' }
    ]
  },
  {
    label: 'Help',
    shortcuts: [
      { keys: ['?'], description: 'Show / hide keyboard shortcuts' },
      { keys: ['Esc'], description: 'Close this overlay' }
    ]
  }
]

interface Props {
  onClose: () => void
}

export function KeyboardShortcutsOverlay({ onClose }: Props): React.JSX.Element {
  useEffect(() => {
    function onKeyDown(e: KeyboardEvent): void {
      if (e.key === 'Escape') onClose()
      // Prevent playback shortcuts from firing while overlay is open.
      e.stopPropagation()
    }
    document.addEventListener('keydown', onKeyDown, true)
    return () => document.removeEventListener('keydown', onKeyDown, true)
  }, [onClose])

  return (
    <div className="modal-backdrop" role="presentation" onClick={onClose}>
      <div
        className="modal shortcuts-overlay"
        role="dialog"
        aria-modal="true"
        aria-labelledby="shortcuts-title"
        onClick={(e) => e.stopPropagation()}
      >
        <h2 id="shortcuts-title" className="shortcuts-overlay-title">
          Keyboard Shortcuts
        </h2>
        {GROUPS.map((group) => (
          <div key={group.label} className="shortcuts-group">
            <div className="shortcuts-group-label">{group.label}</div>
            {group.shortcuts.map((shortcut) => (
              <div key={shortcut.description} className="shortcuts-row">
                <span className="shortcuts-keys">
                  {shortcut.keys.map((key, i) => (
                    <React.Fragment key={key}>
                      {i > 0 && <span className="shortcuts-plus">+</span>}
                      <kbd>{key}</kbd>
                    </React.Fragment>
                  ))}
                </span>
                <span className="shortcuts-description">
                  {shortcut.description}
                  {shortcut.note && <span className="shortcuts-note">({shortcut.note})</span>}
                </span>
              </div>
            ))}
          </div>
        ))}
        <button className="shortcuts-close-btn" onClick={onClose}>
          Close
        </button>
      </div>
    </div>
  )
}
