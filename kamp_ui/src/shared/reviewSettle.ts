// KAMP-852: the detail card's settle on accept. Decided here, so `node --test`
// covers it without a component.

export type Settle = { frames: Keyframe[]; ms: number }

// It plays on the card already showing the next album, so that nothing waits
// for it: the next accept can be pressed at once.
const SETTLE: Settle = {
  frames: [
    { opacity: 0.4, transform: 'translateX(4px)' },
    { opacity: 1, transform: 'none' }
  ],
  ms: 120
}

/**
 * What to play now that *accepted* accepts have been pressed, *seen* being the
 * number the card last saw. Comparing the two, not remembering a first run, is
 * what keeps a mount (run twice in StrictMode) still.
 */
export function settleFor(seen: number, accepted: number, reducedMotion: boolean): Settle | null {
  return accepted > seen && !reducedMotion ? SETTLE : null
}
