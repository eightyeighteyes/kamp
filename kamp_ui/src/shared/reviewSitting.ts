// KAMP-852: what the Needs Review list says about the sitting. Pure, so
// `node --test` covers it without a component.

import type { ReviewsState } from './reviewSession.ts'
import { flattenGroups } from './reviewView.ts'

export type SittingView = {
  /** The list is done: the line and the tally under it. */
  receipt: { title: string; tally: string } | null
  /** The list is empty but can't say why yet, so it says nothing. */
  pending: boolean
  /** The header's count; *fraction* is how far the rule has filled. */
  count: { text: string; fraction: number } | null
}

export type SittingState = Pick<
  ReviewsState,
  'filter' | 'loaded' | 'failed' | 'away' | 'groups' | 'skipped' | 'sorted' | 'busy'
>

const QUIET: SittingView = { receipt: null, pending: false, count: null }

// Skipped albums stay listed, so a list with skips is done when only they are
// left. The number sorted includes them, so that the parts add up to it.
function receiptText(
  sorted: ReviewsState['sorted'],
  skipped: number
): { title: string; tally: string } {
  const filings = Object.values(sorted)
  const fixed = filings.filter((f) => f === 'fixed').length
  const kept = filings.length - fixed
  const total = filings.length + skipped
  const parts = [
    fixed && `${fixed} fixed`,
    kept && `${kept} kept as ${kept === 1 ? 'it was' : 'they were'}`,
    skipped && `${skipped} skipped`
  ].filter(Boolean)
  return {
    title: skipped
      ? 'That’s the lot, apart from what you skipped.'
      : 'That’s the lot. Nothing left to sort.',
    tally: `Sorted ${total} ${total === 1 ? 'album' : 'albums'}: ${parts.join(', ')}.`
  }
}

export function sittingView(s: SittingState): SittingView {
  // A failed load has its own message, and the Dismissed list no sitting.
  if (s.filter !== 'open' || !s.loaded || s.failed) return QUIET
  const rows = flattenGroups(s.groups)
  const listed = new Set(rows.map((r) => r.id))
  const skipped = new Set(s.skipped)
  const left = rows.filter((r) => skipped.has(r.id)).length
  const filings = Object.keys(s.sorted).length
  const filed = filings > 0
  // Skipped rows are left too, so this agrees with the "N left." toast.
  const total = rows.length + filings
  // The list can lose an album before the reply that counts it.
  const writing = Object.keys(s.busy)
    .map(Number)
    .some((id) => !listed.has(id) && !(id in s.sorted))
  const done = rows.length === left && filed && !writing && !s.away
  return {
    receipt: done ? receiptText(s.sorted, left) : null,
    pending: rows.length === 0 && (writing || (s.away && filed)),
    count:
      rows.length > 0
        ? { text: `${rows.length} of ${total} left`, fraction: filings / total }
        : null
  }
}
