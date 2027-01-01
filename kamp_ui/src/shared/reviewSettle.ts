// KAMP-852: the detail card's settle on accept. Decided here, so `node --test`
// covers it without a component.

export type Settle = { frames: Keyframe[]; ms: number }

export function settleFor(seen: number, accepted: number, reducedMotion: boolean): Settle | null {
  void seen
  void accepted
  void reducedMotion
  return null
}
