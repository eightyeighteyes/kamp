/**
 * Needs Review (KAMP-846): the albums Kamp flagged or held, why, and what the
 * matching release would change; accept, edit, skip or dismiss them, one or
 * several at a time (KAMP-847).
 *
 * The rules are in shared/: what is shown (reviewView.ts), what a reply may
 * change (reviewEntry.ts), what a key does (reviewActions.ts) and the writes
 * themselves (reviewSession.ts). This file owns the focus, what loads while the
 * view is showing, and joins keys and buttons to the actions.
 */

import React, { useEffect, useLayoutEffect, useMemo, useRef } from 'react'
import { useStore } from '../store'
import { keyAction } from '../../../shared/reviewActions'
import type { KeyAction } from '../../../shared/reviewActions'
import { sittingView } from '../../../shared/reviewSitting'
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
  const visitReviews = useStore((s) => s.visitReviews)
  const leaveReviews = useStore((s) => s.leaveReviews)
  const seeReceipt = useStore((s) => s.seeReceipt)
  const cleared = useStore((s) => sittingView(s.reviews).receipt !== null)
  const rangeSize = useStore((s) => s.reviews.range.length)
  const dismissed = useStore((s) => s.reviews.filter === 'dismissed')
  const confirming = useStore((s) => s.reviews.confirm !== null)
  const focusAsked = useStore((s) => s.reviews.focus)
  const openReview = useStore((s) => s.openReview)
  const selectReview = useStore((s) => s.selectReview)
  const closeReviewDrawer = useStore((s) => s.closeReviewDrawer)
  const rootRef = useRef<HTMLDivElement>(null)

  const rows = useMemo(() => flattenGroups(groups), [groups])
  const selected = rows.find((r) => r.id === selectedId) ?? null

  useEffect(() => {
    if (!active) return
    void visitReviews()
    return leaveReviews
  }, [active, visitReviews, leaveReviews])

  // Seen is what lets leaving end the sitting, and the receipt is read out.
  useEffect(() => {
    if (active && cleared) seeReceipt()
  }, [active, cleared, seeReceipt])

  useEffect(() => {
    if (!active || selectedId === null) return
    const timer = setTimeout(() => void openReview(selectedId), SETTLE_MS)
    return () => clearTimeout(timer)
  }, [active, selectedId, openReview])

  // ---------------------------------------------------------------- focus

  const selectedOption = (): HTMLElement | null =>
    // By tab stop, not aria-selected: a range selects several rows.
    rootRef.current?.querySelector<HTMLElement>('[role="option"][tabindex="0"]') ?? null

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
    if (!active || confirming) return // the dialog has the focus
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

  // An undone album is listed again, or a dialog closed: the row has the focus.
  const focusDone = useRef(focusAsked)
  useEffect(() => {
    if (focusDone.current === focusAsked) return
    focusDone.current = focusAsked
    if (active) selectedOption()?.focus({ preventScroll: true })
  }, [active, focusAsked])

  // After the commit: until then the new row is not the tab stop.
  const focusRow = (): void =>
    void requestAnimationFrame(() => selectedOption()?.focus({ preventScroll: true }))

  const closeDrawer = (): void => {
    closeReviewDrawer()
    selectedOption()?.focus({ preventScroll: true })
  }

  // ---------------------------------------------------------------- actions

  /** Do what a key or a button asks; true when the selection may have moved. */
  const run = (action: KeyAction): boolean => {
    const store = useStore.getState()
    const { range } = store.reviews
    switch (action) {
      case 'down':
      case 'up': {
        const ids = rows.map((r) => r.id)
        const next = stepSelection(ids, selectedId, action === 'down' ? 1 : -1)
        if (next !== null) selectReview(next, true)
        return next !== null
      }
      case 'extend-down':
      case 'extend-up':
        store.extendReviewRange(action === 'extend-down' ? 1 : -1)
        return true
      case 'clear-range':
        store.clearReviewRange()
        return false
      case 'close-drawer':
        closeDrawer()
        return false
      case 'undo':
        store.undoReview()
        return false
      case 'block':
        return false
    }
    if (selectedId === null) return false
    const several = range.length > 1
    switch (action) {
      case 'accept':
        if (several) store.askBatch('accept')
        else store.acceptReview(selectedId)
        return !several
      case 'dismiss':
        if (several) store.askBatch('dismiss')
        else store.dismissReviews([selectedId])
        return !several
      case 'skip':
        store.skipReviews(several ? range : [selectedId])
        return true
      case 'restore':
        store.restoreReview(selectedId)
        return true
      case 'edit':
        void store.editReview(selectedId)
        return false
      case 'next-release':
        store.showNextRelease(selectedId)
        return false
    }
  }

  // ---------------------------------------------------------------- keys

  // preventDefault only, never stopPropagation: App's Space, Left and Right
  // are the transport's and must keep working here.
  const onKeyDown = (e: React.KeyboardEvent): void => {
    const target = e.target as HTMLElement
    const inList = target.closest('[role="listbox"]') !== null
    const action = keyAction(e, {
      inList,
      onControl: target.closest('button, a[href]') !== null,
      dismissed,
      drawerOpen,
      hasRange: rangeSize > 1
    })
    if (action === null) return
    e.preventDefault()
    // The dialog takes the focus itself.
    if (run(action) && inList) focusRow()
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
        <ReviewList />
        <ReviewDetail row={selected} onClose={closeDrawer} onRun={run} />
      </div>
    </div>
  )
}
