/**
 * Needs Review (KAMP-846): the albums Kamp flagged or held, why, and what the
 * matching release would change. Read-only: accepting and dismissing are
 * KAMP-847's.
 *
 * The rules (order, selection, detail rows, reply order) are in
 * shared/reviewView.ts and shared/reviewEntry.ts. This file owns the keys, the
 * focus and what loads while the view is showing.
 */

import React, { useEffect, useLayoutEffect, useMemo, useRef } from 'react'
import { useStore } from '../store'
import { flattenGroups, stepSelection } from '../../../shared/reviewView'
import { ReviewDetail } from './ReviewDetail'
import { ReviewList } from './ReviewList'

// Holding J passes many rows a second. Each item read checks the album against
// the library, so only the row the selection rests on is read.
const SETTLE_MS = 80

// `active` is false while the pane is mounted but hidden (every pane stays
// mounted): nothing may load, select or take focus then. An item read can mark
// its review stale, which a view nobody is looking at must not do.
export function NeedsReviewView({ active = false }: { active?: boolean }): React.JSX.Element {
  const groups = useStore((s) => s.reviews.groups)
  const selectedId = useStore((s) => s.reviews.selectedId)
  const drawerOpen = useStore((s) => s.reviews.drawerOpen)
  const loadReviews = useStore((s) => s.loadReviews)
  const refreshReview = useStore((s) => s.refreshReview)
  const selectReview = useStore((s) => s.selectReview)
  const closeReviewDrawer = useStore((s) => s.closeReviewDrawer)
  const rootRef = useRef<HTMLDivElement>(null)

  const rows = useMemo(() => flattenGroups(groups), [groups])
  const selected = rows.find((r) => r.id === selectedId) ?? null

  useEffect(() => {
    if (active) void loadReviews()
  }, [active, loadReviews])

  useEffect(() => {
    if (!active || selectedId === null) return
    const timer = setTimeout(() => void refreshReview(selectedId), SETTLE_MS)
    return () => clearTimeout(timer)
  }, [active, selectedId, refreshReview])

  // ---------------------------------------------------------------- focus

  const selectedOption = (): HTMLElement | null =>
    rootRef.current?.querySelector<HTMLElement>('[role="option"][aria-selected="true"]') ?? null

  // What held focus when the view opened, while its row is still to be
  // focused. The rows may arrive after the view does; by then the user may
  // have moved on (typing in the search box), and that focus is not taken.
  const openedFrom = useRef<{ holder: Element | null } | null>(null)
  // The row that last had focus, to notice it leaving the list.
  const focusedRow = useRef<number | null>(null)

  useEffect(() => {
    openedFrom.current = active ? { holder: document.activeElement } : null
  }, [active])

  useLayoutEffect(() => {
    if (!active) return
    const option = selectedOption()
    if (!option) return
    const current = document.activeElement
    const adrift = current === null || current === document.body
    const opening = openedFrom.current
    if (opening) {
      openedFrom.current = null
      if (rootRef.current?.contains(current)) return
      if (adrift || current === opening.holder) option.focus({ preventScroll: true })
      return
    }
    // The focused row was removed, which drops focus on the body: hand it to
    // the row that took over, so J keeps working.
    const lost = focusedRow.current
    if (adrift && lost !== null && !rows.some((r) => r.id === lost)) {
      option.focus({ preventScroll: true })
    }
  })

  useEffect(() => {
    if (active) selectedOption()?.scrollIntoView({ block: 'nearest' })
  }, [active, selectedId])

  const select = (id: number, focusRow: boolean): void => {
    selectReview(id, true)
    if (!focusRow) return
    // After the commit: until then the new row is not the tab stop.
    requestAnimationFrame(() => selectedOption()?.focus({ preventScroll: true }))
  }

  const closeDrawer = (): void => {
    closeReviewDrawer()
    selectedOption()?.focus({ preventScroll: true })
  }

  // ---------------------------------------------------------------- keys

  // preventDefault only, never stopPropagation: App's Space, Left and Right
  // are the transport's and must keep working here. Enter is left alone for
  // KAMP-847.
  const onKeyDown = (e: React.KeyboardEvent): void => {
    if (e.metaKey || e.ctrlKey || e.altKey || e.shiftKey) return
    const inList = (e.target as HTMLElement).closest('[role="listbox"]') !== null
    const key = e.key.toLowerCase()
    // Up and Down belong to whatever has focus: in the detail they scroll it.
    const down = key === 'j' || (inList && key === 'arrowdown')
    const up = key === 'k' || (inList && key === 'arrowup')
    if (down || up) {
      e.preventDefault()
      const next = stepSelection(
        rows.map((r) => r.id),
        selectedId,
        down ? 1 : -1
      )
      if (next !== null) select(next, inList)
    } else if (key === 'escape' && drawerOpen) {
      e.preventDefault()
      closeDrawer()
    }
  }

  return (
    // tabIndex -1: a click on plain text keeps J and K working. Not a tab stop.
    <div
      className="review-view"
      ref={rootRef}
      tabIndex={-1}
      onKeyDown={onKeyDown}
      onFocus={(e) => {
        const id = (e.target as HTMLElement).dataset.reviewId
        focusedRow.current = id === undefined ? null : Number(id)
      }}
    >
      <div className="review-view__panes" data-detail-open={drawerOpen}>
        <ReviewList onSelect={(id) => select(id, false)} />
        <ReviewDetail row={selected} onClose={closeDrawer} />
      </div>
    </div>
  )
}
