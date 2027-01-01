// KAMP-852: what the Needs Review list says about the sitting. Pure, so
// `node --test` covers it without a component.

import type { ReviewsState } from './reviewSession.ts'

export type SittingView = {
  /** The list is done: the line and the tally under it. */
  receipt: { title: string; tally: string } | null
  /** The list is empty but can't say why yet, so it says nothing. */
  pending: boolean
}

export type SittingState = Pick<
  ReviewsState,
  'filter' | 'loaded' | 'failed' | 'away' | 'groups' | 'skipped' | 'sorted' | 'busy'
>

export function sittingView(s: SittingState): SittingView {
  void s
  return { receipt: null, pending: false }
}
