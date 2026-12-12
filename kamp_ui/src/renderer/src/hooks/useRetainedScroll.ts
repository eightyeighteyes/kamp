import { useLayoutEffect, useRef } from 'react'
import type { RefObject } from 'react'

// Offsets outlive the components: a grid unmounts while one of its albums is
// open (the Library and Wishlist views swap grid and album page), and
// remounting must land where it was. Keyed per view so one grid's offset never
// moves another's (KAMP-827).
const saved = new Map<string, number>()

/**
 * Keep a grid's scroll position across its own unmount and remount.
 *
 * The scroller is `.main-content`, shared by every view, so the offset is read
 * and written only while the grid's own view pane is the active one. A grid
 * that unmounts from a background pane (an album opened from another view)
 * would otherwise save the other view's offset, and one that mounts in the
 * background would move the visible view. Restoring in a layout effect puts the
 * grid back before paint, with no visible jump. Switching tabs is App's job
 * (its per-view offsets), not this hook's.
 */
export function useRetainedScroll<T extends HTMLElement>(key: string): RefObject<T | null> {
  const ref = useRef<T>(null)
  useLayoutEffect(() => {
    const el = ref.current
    const scroller = el?.closest<HTMLElement>('.main-content')
    const active = (): boolean => !!el?.closest('.view-pane--active')
    if (scroller && active()) scroller.scrollTop = saved.get(key) ?? 0
    return () => {
      if (scroller && active()) saved.set(key, scroller.scrollTop)
    }
  }, [key])
  return ref
}
