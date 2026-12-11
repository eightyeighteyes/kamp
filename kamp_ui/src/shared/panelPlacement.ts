/**
 * KAMP-795: where a newly registered panel goes in a slot that a saved layout
 * already orders.
 *
 * The panel layout is persisted, so a built-in added in a later release finds
 * every existing user's main slot already filled. Appending put Playlists after
 * Crate instead of between Library and Now Playing. A built-in therefore goes
 * right after the nearest panel that precedes it in registration order and is
 * already in the slot. If none precedes it, it goes before the nearest one that
 * follows. Registration order is the order a fresh install shows, so both kinds
 * of user see the same strip.
 *
 * Panels outside `registryOrder` (extensions) are appended, as before. This
 * runs on every launch until the layout is next saved, so it must be pure and
 * idempotent: a panel already in the slot is left where it is.
 */
export function placeNewPanel(
  slot: readonly string[],
  id: string,
  registryOrder: readonly string[]
): string[] {
  if (slot.includes(id)) return [...slot]
  const at = registryOrder.indexOf(id)
  if (at < 0) return [...slot, id]

  for (let i = at - 1; i >= 0; i--) {
    const pos = slot.indexOf(registryOrder[i])
    if (pos >= 0) return [...slot.slice(0, pos + 1), id, ...slot.slice(pos + 1)]
  }
  for (let i = at + 1; i < registryOrder.length; i++) {
    const pos = slot.indexOf(registryOrder[i])
    if (pos >= 0) return [...slot.slice(0, pos), id, ...slot.slice(pos)]
  }
  return [...slot, id]
}
