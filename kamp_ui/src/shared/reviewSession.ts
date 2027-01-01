// The Needs Review view's state and everything that changes it (KAMP-846/847):
// loading the list and its items, and the actions with their write queue, undo
// stack and toasts. The store holds the state and passes in the requests, so
// `node --test` can run whole sequences (accept, reply, undo) without either.
//
// Rules the actions keep:
// - One write at a time, in the order asked for. The selection moves on at the
//   key press; a reply is handled by review id and never moves it back.
// - An accept sends the token and release that were on screen at the press.
// - A request that got no answer may have been carried out: the album is read
//   again, and nothing is ever sent twice.

import {
  NO_RANGE,
  acceptBlock,
  acceptOutcome,
  advance,
  arrange,
  batchText,
  dropUndo,
  expireToast,
  extendRange,
  filedText,
  latestUndo,
  leftListText,
  markUndoing,
  nextCandidate,
  offerToast,
  pushUndo,
  rangeTo,
  serialQueue,
  settleUndo,
  undoOutcome,
  undoneText
} from './reviewActions.ts'
import type {
  ActionReply,
  BatchAction,
  ReviewToasts,
  UndoCall,
  UndoEntry,
  UndoOutcome
} from './reviewActions.ts'
import {
  EMPTY_ENTRY,
  landChanged,
  landFailure,
  landItem,
  landPartial,
  landPick,
  landProblem,
  landRefusal,
  refreshPlan,
  retryPlan,
  startAccept,
  startGet,
  startPick
} from './reviewEntry.ts'
import type { RequestPlan, ReviewEntry } from './reviewEntry.ts'
import { sittingView } from './reviewSitting.ts'
import { albumLabel, failedTracks, flattenGroups, selectionAfter } from './reviewView.ts'
import type { ReviewFilter, ReviewGroup, ReviewItem, ReviewList } from './reviewView.ts'
import { MESSAGE_TOAST_MS, UNDO_TOAST_MS } from './toastTimes.ts'
import { retrySecondsLeft } from './wishlistView.ts'

export type ReviewAction = 'accept' | 'dismiss' | 'restore' | 'undo' | 'reopen'

/** *fixed*: accepted and tags written. *kept*: filed with nothing changed. */
export type Filing = 'fixed' | 'kept'

export type ReviewPickReply =
  | { kind: 'item'; item: ReviewItem }
  | { kind: 'limited'; retryAfter: number; item: ReviewItem | null }

export type ReviewApi = {
  getReviews: (filter: ReviewFilter) => Promise<ReviewList>
  getReviewCount: () => Promise<{ open: number }>
  getReview: (id: number) => Promise<ReviewItem>
  pickReviewRelease: (id: number, mbid: string) => Promise<ReviewPickReply>
  /** Resolves with any answer, a refusal included; rejects when there was none. */
  actOnReview: (
    id: number,
    action: ReviewAction,
    body?: Record<string, unknown>
  ) => Promise<ActionReply>
}

// `openCount` is the tab badge, always current and independent of the filter;
// the list and the open item load only while the view is showing, because each
// list read works out every review's difference and an item read can mark its
// review stale.
export type ReviewsState = {
  filter: ReviewFilter
  /** The list in the server's order. */
  served: ReviewGroup[]
  /** The list as it is shown: `served` with skipped albums last. */
  groups: ReviewGroup[]
  loaded: boolean
  failed: boolean
  /** When the list last arrived (Unix seconds, 0 before any): "last checked". */
  receivedAt: number
  openCount: number
  selectedId: number | null
  /** Several selected rows (KAMP-847); empty unless there are at least two. */
  anchor: number | null
  range: number[]
  /** Narrow window only: the detail is a drawer over the list. */
  drawerOpen: boolean
  entries: Record<number, ReviewEntry>
  /** In skip order, until Kamp restarts. */
  skipped: number[]
  /** Albums with a write waiting or running. */
  busy: Record<number, 'queued' | 'writing'>
  undo: UndoEntry[]
  toasts: ReviewToasts
  /** What a screen reader is told. `key` changes so a repeat is said again. */
  said: { key: number; text: string }
  /** The batch waiting for a yes. */
  confirm: { action: BatchAction; ids: number[] } | null
  /** Changes when the selected row should take the focus. */
  focus: number
  /**
   * Albums filed this sitting (KAMP-852). By review id, never a running number,
   * so a retry, a batch or an undo can't count one twice.
   */
  sorted: Record<number, Filing>
  /** The view has been left, and the list not read since it came back. */
  away: boolean
  /** The receipt has been on screen, so leaving ends the sitting. */
  receiptSeen: boolean
  /** Goes up with each accept, at the press; the detail card settles on it. */
  accepted: number
}

export const INITIAL_REVIEWS: ReviewsState = {
  filter: 'open',
  served: [],
  groups: [],
  loaded: false,
  failed: false,
  receivedAt: 0,
  openCount: 0,
  selectedId: null,
  anchor: null,
  range: [],
  drawerOpen: false,
  entries: {},
  skipped: [],
  busy: {},
  undo: [],
  toasts: { shown: null, waiting: null },
  said: { key: 0, text: '' },
  confirm: null,
  focus: 0,
  sorted: {},
  away: false,
  receiptSeen: false,
  accepted: 0
}

export type ReviewSession = {
  // The one to call when anything may have changed: it always updates the
  // badge, and the list and the open item when the view is showing.
  refreshReviews: () => Promise<void>
  loadReviews: () => Promise<void>
  /** The view came on screen: read the list. */
  visitReviews: () => Promise<void>
  /** The view left the screen, for another tab, a search or the editor. */
  leaveReviews: () => void
  /** The view is showing the receipt. */
  seeReceipt: () => void
  setReviewFilter: (filter: ReviewFilter) => void
  selectReview: (id: number, openDrawer: boolean) => void
  /** Shift-click: everything from the anchor to *id*. */
  selectReviewsTo: (id: number) => void
  /** Shift+Down/Up. */
  extendReviewRange: (delta: 1 | -1) => void
  clearReviewRange: () => void
  closeReviewDrawer: () => void
  /** Read the item again, keeping a picked release. Never asks MusicBrainz. */
  refreshReview: (id: number) => Promise<void>
  /** Read the item the selection rests on, then the one that follows it. */
  openReview: (id: number) => Promise<void>
  /** From a click only: a release Kamp doesn't hold costs one MusicBrainz request. */
  pickReview: (id: number, mbid: string) => Promise<void>
  retryReview: (id: number) => Promise<void>
  showNextRelease: (id: number) => void
  acceptReview: (id: number) => void
  dismissReviews: (ids: readonly number[]) => void
  restoreReview: (id: number) => void
  skipReviews: (ids: readonly number[]) => void
  /** Take back the action *key* names, else the latest one. */
  undoReview: (key?: number) => void
  askBatch: (action: BatchAction) => void
  cancelBatch: () => void
  confirmBatch: () => void
}

const UNCONFIRMED = 'Kamp couldn’t confirm this. Check the album before you try again.'

export function createReviewSession({
  get,
  set,
  api,
  isShowing,
  now = () => Date.now() / 1000,
  delay = (ms, fn) => void setTimeout(fn, ms)
}: {
  get: () => ReviewsState
  set: (change: (s: ReviewsState) => Partial<ReviewsState>) => void
  api: ReviewApi
  isShowing: () => boolean
  now?: () => number
  delay?: (ms: number, fn: () => void) => void
}): ReviewSession {
  // Request numbers, so an overtaken reply is recognised. Not state: nothing
  // renders from them.
  const seq = { count: 0, list: 0, item: 0, key: 0 }
  // Albums filed here, with the newest list read that was out at the time. A
  // read no newer than that may still list the album; and an album in here
  // left because the user filed it, so nobody is told that it "changed".
  const filed = new Map<number, number>()
  const NOT_IN_A_READ = -1
  // Album names, for a message about one that is no longer listed.
  const names = new Map<number, string>()
  // Albums this run of Kamp has written tags to and not undone (KAMP-852): a
  // later retry or dismissal that writes nothing still leaves them fixed.
  const wrote = new Set<number>()
  // Whether the view is on screen, as it last said. Not `isShowing`, which is
  // still true while a search or the editor covers the view.
  let onScreen = true
  // The receipt the live region was last given, so it is read out once.
  let announced = ''
  // How many albums the message that is showing or waiting speaks for.
  let left = { key: 0, count: 0 }
  const enqueue = serialQueue()

  // ---------------------------------------------------------------- state

  const idsOf = (groups: readonly ReviewGroup[]): number[] => flattenGroups(groups).map((r) => r.id)

  /** The state for a new list (or a new order of it). */
  const relist = (
    s: ReviewsState,
    served: ReviewGroup[],
    skipped: number[] = s.skipped
  ): Partial<ReviewsState> => {
    const groups = arrange(served, skipped)
    const ids = idsOf(groups)
    const listed = new Set(ids)
    const selectedId = selectionAfter(idsOf(s.groups), ids, s.selectedId)
    const range = s.range.filter((id) => listed.has(id))
    const asked = s.confirm?.ids.filter((id) => listed.has(id)) ?? []
    return {
      served,
      groups,
      skipped,
      selectedId,
      drawerOpen: s.drawerOpen && selectedId !== null,
      ...(range.length > 1 ? { range } : NO_RANGE),
      // The dialog states a count, so it must stay what a yes would file.
      confirm: s.confirm && asked.length > 0 ? { ...s.confirm, ids: asked } : null,
      // Items that left the list are not kept, or a long session holds every
      // review it ever showed.
      entries: Object.fromEntries(
        Object.entries(s.entries).filter(([id]) => listed.has(Number(id)))
      )
    }
  }

  const without = (groups: readonly ReviewGroup[], gone: (id: number) => boolean): ReviewGroup[] =>
    groups
      .map((g) => ({ ...g, items: g.items.filter((r) => !gone(r.id)) }))
      .filter((g) => g.items.length > 0)

  /** The tally without *ids*: they are back on a list, or were never filed. */
  const uncounted = (
    sorted: ReviewsState['sorted'],
    ids: ReadonlySet<number>
  ): ReviewsState['sorted'] =>
    Object.fromEntries(Object.entries(sorted).filter(([id]) => !ids.has(Number(id))))

  /** What filing *id* now amounts to. *item* is the one loaded, if any: its last
   * accept shows what a reply that never arrived had written. */
  const filingOf = (id: number, item: ReviewItem | null | undefined): Filing =>
    wrote.has(id) || item?.last_apply?.some((r) => r.status === 'written') ? 'fixed' : 'kept'

  /**
   * Take an album off the list without waiting for the next read. With
   * *filing* the user filed it, and it is counted in the same change, so the
   * list is never seen empty with its last album uncounted.
   */
  const remove = (id: number, filing?: Filing): void => {
    filed.set(id, seq.list)
    set((s) => ({
      ...relist(
        s,
        without(s.served, (x) => x === id),
        s.skipped.filter((x) => x !== id)
      ),
      ...(filing && { sorted: { ...s.sorted, [id]: filing } })
    }))
  }

  const patchEntry = (id: number, change: (e: ReviewEntry) => ReviewEntry): void =>
    set((s) => ({ entries: { ...s.entries, [id]: change(s.entries[id] ?? EMPTY_ENTRY) } }))
  /** Only where there is a row to show it on. */
  const patchListed = (id: number, change: (e: ReviewEntry) => ReviewEntry): void => {
    if (idsOf(get().groups).includes(id)) patchEntry(id, change)
  }

  const setBusy = (ids: readonly number[], to: 'queued' | 'writing' | null): void =>
    set((s) => {
      const busy = { ...s.busy }
      for (const id of ids) {
        if (to === null) delete busy[id]
        else busy[id] = to
      }
      return { busy }
    })

  const secondsLeft = (e: ReviewEntry | undefined): number =>
    e?.item ? retrySecondsLeft(e.item.musicbrainz.retry_after, e.receivedAt, now()) : 0

  const nameOf = (id: number): string => {
    const row = flattenGroups(get().served).find((r) => r.id === id)
    if (row) names.set(id, albumLabel(row))
    return names.get(id) ?? 'This album'
  }

  // ---------------------------------------------------------------- messages

  const receiptNow = (): string => {
    const { receipt } = sittingView(get())
    return receipt ? `${receipt.title} ${receipt.tally}` : ''
  }
  // The receipt is read out by the one live region, with the message that
  // finished the list. The view may draw it before that message or after, so a
  // message that would replace a bare receipt takes it along.
  const say = (text: string): void => {
    const receipt = receiptNow()
    const add = receipt !== text && (receipt !== announced || get().said.text === receipt)
    announced = receipt
    const full = receipt && add ? `${text} ${receipt}` : text
    set((s) => ({ said: { key: s.said.key + 1, text: full } }))
  }

  const startToastTimer = (): void => {
    const { shown } = get().toasts
    if (!shown) return
    delay(shown.undoKey === null ? MESSAGE_TOAST_MS : UNDO_TOAST_MS, () => {
      if (get().toasts.shown?.key === shown.key) endToast(shown.key)
    })
  }
  const endToast = (key: number): void => {
    set((s) => ({ toasts: expireToast(s.toasts, key) }))
    startToastTimer()
  }
  /** Show and say *text*. With *undoKey*, the toast has an Undo button. */
  const tell = (text: string, undoKey: number | null = null): number => {
    const key = ++seq.key
    set((s) => ({ toasts: offerToast(s.toasts, { key, text, undoKey }) }))
    if (get().toasts.shown?.key === key) startToastTimer()
    say(text)
    return key
  }
  const tellLeft = (count: number): void => {
    const { shown, waiting } = get().toasts
    const still = [shown?.key, waiting?.key].includes(left.key)
    const total = still ? left.count + count : count
    left = { key: tell(leftListText(total)), count: total }
  }

  // ---------------------------------------------------------------- reading

  // Send one item request and land its reply. What each reply may change is
  // decided in reviewEntry.ts. *fromClick* marks a pick the user is waiting
  // for; a refresh that re-applies a pick is silent.
  const send = async (id: number, plan: RequestPlan, fromClick: boolean): Promise<void> => {
    // An album being written is about to be different: its reply brings it.
    if (get().busy[id]) return
    if (plan.kind === 'wait') {
      patchEntry(id, (e) => ({ ...e, queued: true }))
      return
    }
    const n = ++seq.item
    const landed = (change: (e: ReviewEntry) => ReviewEntry): void => {
      // Gone from the list meanwhile: there is nothing to show the reply in.
      const held = get().entries[id]
      if (held === undefined || held.seq !== n) return
      patchEntry(id, change)
      // The library changed while the pick was out, so its answer may be old.
      if (held.queued) void session.refreshReview(id)
    }
    if (plan.kind === 'get') {
      patchEntry(id, (e) => startGet(e, n))
      try {
        const item = await api.getReview(id)
        landed((e) => landItem(e, n, item, now()))
      } catch {
        landed((e) => landFailure(e, n))
      }
      return
    }
    const { mbid } = plan
    patchEntry(id, (e) => (fromClick ? startPick(e, n, mbid) : startGet(e, n)))
    try {
      const reply = await api.pickReviewRelease(id, mbid)
      landed((e) =>
        reply.kind === 'item'
          ? landPick(e, n, reply.item, now())
          : landRefusal(e, n, mbid, reply, now())
      )
    } catch {
      landed((e) => landFailure(e, n))
    }
  }

  // ---------------------------------------------------------------- writing

  /**
   * An action on *ids* begins: they are busy, it can be undone, and the
   * selection has moved on. An older read of them can no longer land.
   */
  const begin = (ids: readonly number[]): number => {
    const key = ++seq.key
    set((s) => {
      const busy = new Set([...Object.keys(s.busy).map(Number), ...ids])
      const entries = { ...s.entries }
      for (const id of ids) {
        if (entries[id]) entries[id] = startAccept(entries[id], ++seq.item)
      }
      const from = ids[ids.length - 1]
      const moves = s.selectedId !== null && ids.includes(s.selectedId)
      return {
        ...NO_RANGE,
        entries,
        undo: pushUndo(s.undo, key, ids),
        selectedId: moves ? (advance(idsOf(s.groups), from, busy) ?? s.selectedId) : s.selectedId
      }
    })
    setBusy(ids, 'queued')
    return key
  }
  const settle = (key: number, id: number, call: UndoCall | null): void =>
    set((s) => ({ undo: settleUndo(s.undo, key, id, call) }))
  const canUndo = (key: number): number | null =>
    get().undo.some((e) => e.key === key) ? key : null
  const leftOver = (): number => idsOf(get().groups).length

  const write = (id: number, job: () => Promise<void>): Promise<void> =>
    enqueue(async () => {
      setBusy([id], 'writing')
      try {
        await job()
      } finally {
        setBusy([id], null)
      }
    })

  /** What became of one album, for the sentence that sums it up. */
  type Result = { kind: 'filed' | 'stays' | 'gone'; text: string }

  const sendAccept = async (
    id: number,
    key: number,
    item: ReviewItem,
    name: string
  ): Promise<Result> => {
    let reply: ActionReply
    try {
      reply = await api.actOnReview(id, 'accept', {
        proposal_token: item.proposal_token,
        ...(item.selected_mbid ? { release_mbid: item.selected_mbid } : {})
      })
    } catch {
      return noAnswer(id, key, name)
    }
    const out = acceptOutcome(reply)
    if ((out.kind === 'filed' || out.kind === 'partial') && out.wrote) wrote.add(id)
    if (out.kind === 'filed') {
      settle(key, id, out.wrote ? 'undo' : 'reopen')
      remove(id, filingOf(id, item))
      return { kind: 'filed', text: filedText('Filed', leftOver()) }
    }
    if (out.kind === 'partial') {
      settle(key, id, out.wrote ? 'undo' : null)
      patchListed(id, (e) => landPartial(e, e.seq, out.item, now()))
      const { failed, total } = failedTracks(out.item)
      return { kind: 'stays', text: `${name}: ${failed.length} of ${total} tracks failed.` }
    }
    settle(key, id, null)
    if (out.kind === 'dropped') {
      remove(id)
      return { kind: 'gone', text: `${name}: ${out.message}` }
    }
    if (out.kind === 'limited') {
      const { retryAfter } = out
      patchListed(id, (e) =>
        landRefusal(e, e.seq, item.selected_mbid, { retryAfter, item: null }, now())
      )
      return { kind: 'stays', text: `${name}: MusicBrainz is unavailable right now.` }
    }
    patchListed(id, (e) =>
      out.kind === 'changed'
        ? landChanged(e, e.seq, out.item, out.message, now())
        : landProblem(e, e.seq, out.message)
    )
    return { kind: 'stays', text: `${name}: ${out.message}` }
  }

  /** It may have been carried out or not. Look, and leave the rest to the user. */
  const noAnswer = async (id: number, key: number, name: string): Promise<Result> => {
    settle(key, id, null)
    filed.set(id, NOT_IN_A_READ)
    patchListed(id, (e) => landProblem(e, e.seq, UNCONFIRMED))
    setBusy([id], null)
    if (isShowing()) {
      await session.refreshReview(id)
      await session.loadReviews()
    }
    return { kind: 'stays', text: `${name}: ${UNCONFIRMED}` }
  }

  const sendDismiss = async (id: number, key: number, name: string): Promise<Result> => {
    let reply: ActionReply
    try {
      reply = await api.actOnReview(id, 'dismiss')
    } catch {
      return noAnswer(id, key, name)
    }
    if (reply.ok) {
      const filing = filingOf(id, get().entries[id]?.item)
      settle(key, id, 'restore')
      remove(id, filing)
      return { kind: 'filed', text: filedText('Dismissed', leftOver()) }
    }
    settle(key, id, null)
    if (reply.status === 404) {
      remove(id)
      return { kind: 'gone', text: leftListText(1) }
    }
    const text = 'Kamp couldn’t dismiss this album.'
    patchListed(id, (e) => landProblem(e, e.seq, text))
    return { kind: 'stays', text: `${name}: ${text}` }
  }

  /**
   * An album as a batch may accept it: read again just before, and compared
   * with the release the user chose. A plain read answers with the default
   * release, so a pick has to be asked for by name.
   */
  const readForBatch = async (
    id: number,
    picked: string | null
  ): Promise<{ item: ReviewItem } | { block: string; gone: boolean }> => {
    let item = await api.getReview(id)
    const blocked = (): string | null => {
      const e = { ...EMPTY_ENTRY, item, receivedAt: now() }
      return acceptBlock(e, secondsLeft(e), false)
    }
    const why = blocked()
    if (why !== null && (picked === null || item.status !== 'open' || item.check?.ok === false)) {
      return { block: why, gone: item.status !== 'open' }
    }
    if (picked !== null && picked !== item.selected_mbid) {
      const { check } = item
      const reply = await api.pickReviewRelease(id, picked)
      if (reply.kind === 'limited') {
        return { block: 'MusicBrainz is unavailable right now.', gone: false }
      }
      item = { ...reply.item, check }
    }
    const block = blocked()
    return block === null ? { item } : { block, gone: item.status !== 'open' }
  }

  const acceptInBatch = async (
    id: number,
    key: number,
    picked: string | null,
    name: string
  ): Promise<Result> => {
    let read: Awaited<ReturnType<typeof readForBatch>>
    try {
      read = await readForBatch(id, picked)
    } catch {
      read = { block: 'Kamp couldn’t load this album.', gone: false }
    }
    if ('item' in read) return sendAccept(id, key, read.item, name)
    const { block, gone } = read
    settle(key, id, null)
    if (gone) remove(id)
    else patchListed(id, (e) => landProblem(e, e.seq, block))
    return { kind: gone ? 'gone' : 'stays', text: `${name}: ${block}` }
  }

  const runBatch = (
    ids: readonly number[],
    verb: string,
    one: (id: number, key: number, name: string) => Promise<Result>
  ): void => {
    if (ids.length === 0) return
    const called = new Map(ids.map((id) => [id, nameOf(id)]))
    const key = begin(ids)
    const results: Result[] = []
    for (const id of ids) {
      void write(id, async () => {
        results.push(await one(id, key, called.get(id) ?? ''))
      })
    }
    // Behind the last write, so it speaks for all of them.
    void enqueue(async () => {
      const count = (kind: Result['kind']): number => results.filter((r) => r.kind === kind).length
      const gone = count('gone')
      const text =
        ids.length === 1
          ? results[0].text
          : [batchText(verb, count('filed'), count('stays')), gone ? leftListText(gone) : '']
              .filter(Boolean)
              .join(' ')
      tell(text, canUndo(key))
    })
  }

  // ---------------------------------------------------------------- undo

  const takeBack = async (id: number, call: UndoCall): Promise<UndoOutcome | null> => {
    if (call === 'unskip') {
      set((s) =>
        relist(
          s,
          s.served,
          s.skipped.filter((x) => x !== id)
        )
      )
      return { kind: 'undone', problems: 0, listed: true }
    }
    try {
      const body = call === 'undo' ? { return_to_list: true } : undefined
      const out = undoOutcome(await api.actOnReview(id, call, body))
      // An accept from before a restart wrote tags; this one only closed it.
      if (out.kind === 'refused' && out.code === 'tags_written') return takeBack(id, 'undo')
      return out
    } catch {
      return null
    }
  }

  const runUndo = async (key: number): Promise<void> => {
    // Gone: the action it was for failed and wrote nothing.
    const entry = get().undo.find((e) => e.key === key)
    if (!entry) return
    const back: number[] = []
    let problems = 0
    let refusal = ''
    let retry: UndoEntry['steps'] = []
    const undone = new Set<number>()
    for (const step of entry.steps) {
      if (step.call === null) continue
      const { id } = step
      if (step.call !== 'unskip') setBusy([id], 'writing')
      const out = await takeBack(id, step.call)
      setBusy([id], null)
      if (out === null) {
        refusal = UNCONFIRMED
      } else if (out.kind === 'refused') {
        refusal = `${nameOf(id)}: ${out.message}`
        if (out.again) retry = [...retry, step]
      } else {
        // A restore reverts no tags, so what was written still counts.
        if (step.call === 'undo' || step.call === 'reopen') wrote.delete(id)
        if (step.call !== 'unskip') undone.add(id)
        problems += out.problems
        if (out.listed) back.push(id)
        // Its tags changed while it was dismissed.
        else if (step.call === 'restore') refusal = leftListText(1)
      }
    }
    set((s) => ({
      undo:
        retry.length > 0
          ? s.undo.map((e) => (e.key === key ? { key, undoing: false, steps: retry } : e))
          : dropUndo(s.undo, key)
    }))
    for (const id of back) filed.delete(id)
    if (back.length > 0) await showAgain(back[0])
    // After the list is back, so it is not seen empty with the tally gone.
    set((s) => ({ sorted: uncounted(s.sorted, undone) }))
    tell(refusal || undoneText(back.length, problems))
  }

  /** List *id* again and put the user on it. */
  const showAgain = async (id: number): Promise<void> => {
    if (get().filter !== 'open') set(() => emptied('open'))
    if (isShowing()) {
      await session.loadReviews()
      const same = get().selectedId === id
      if (idsOf(get().groups).includes(id)) set(() => ({ selectedId: id, ...NO_RANGE }))
      // The view reads a new selection by itself.
      if (same) void session.refreshReview(id)
    } else {
      set(() => ({ selectedId: id, ...NO_RANGE }))
    }
    set((s) => ({ focus: s.focus + 1 }))
  }

  const emptied = (filter: ReviewFilter): Partial<ReviewsState> => ({
    filter,
    served: [],
    groups: [],
    loaded: false,
    failed: false,
    selectedId: null,
    ...NO_RANGE,
    confirm: null,
    drawerOpen: false
  })

  // ---------------------------------------------------------------- actions

  const session: ReviewSession = {
    refreshReviews: async () => {
      const n = ++seq.count
      void api
        .getReviewCount()
        .then(({ open }) => {
          if (n === seq.count) set(() => ({ openCount: open }))
        })
        .catch(() => undefined) // Best-effort: the next change asks again.
      if (!isShowing()) return
      const before = get().selectedId
      await session.loadReviews()
      // A selection the new list moved is loaded by the view, like any other.
      const { selectedId } = get()
      if (selectedId !== null && selectedId === before) void session.refreshReview(selectedId)
    },
    loadReviews: async () => {
      const { filter } = get()
      const n = ++seq.list
      try {
        const { groups } = await api.getReviews(filter)
        if (n !== seq.list) return
        const s = get()
        const served = without(groups, (id) => (filed.get(id) ?? NOT_IN_A_READ) >= n)
        const listed = new Set(idsOf(served))
        // Back on a list: if it leaves again, that is news.
        for (const id of listed) filed.delete(id)
        const changed = s.loaded
          ? idsOf(s.groups).filter((id) => !listed.has(id) && !filed.has(id) && !s.busy[id])
          : []
        set((s) => ({
          ...relist(s, served),
          // Listed as open again, so it is not sorted after all.
          ...(filter === 'open' && { sorted: uncounted(s.sorted, listed) }),
          loaded: true,
          failed: false,
          ...(onScreen && { away: false }),
          receivedAt: now()
        }))
        if (changed.length > 0) tellLeft(changed.length)
      } catch {
        if (n !== seq.list) return
        set(() => ({ failed: true }))
      }
    },
    visitReviews: () => {
      onScreen = true
      return session.loadReviews()
    },
    // A sitting ends when the user leaves after seeing its receipt: a detour
    // to search or to the editor before that keeps the count.
    leaveReviews: () => {
      onScreen = false
      set((s) => ({
        away: true,
        receiptSeen: false,
        ...(s.receiptSeen && { sorted: {} })
      }))
    },
    seeReceipt: () => {
      const receipt = receiptNow()
      if (!receipt) return
      if (!get().receiptSeen) set(() => ({ receiptSeen: true }))
      if (announced !== receipt) say(receipt)
    },
    setReviewFilter: (filter) => {
      if (filter === get().filter) return
      set(() => emptied(filter))
      void session.loadReviews()
    },
    selectReview: (id, openDrawer) =>
      set((s) => ({
        selectedId: id,
        drawerOpen: openDrawer || s.drawerOpen,
        ...NO_RANGE
      })),
    selectReviewsTo: (id) =>
      set((s) => {
        if (s.selectedId === null || s.filter !== 'open') return { selectedId: id, ...NO_RANGE }
        const { selected, ...range } = rangeTo(idsOf(s.groups), s, s.selectedId, id)
        return { selectedId: selected, ...range }
      }),
    extendReviewRange: (delta) =>
      set((s) => {
        if (s.selectedId === null) return {}
        const { selected, ...range } = extendRange(idsOf(s.groups), s, s.selectedId, delta)
        return { selectedId: selected, anchor: range.anchor, range: range.range }
      }),
    clearReviewRange: () => set(() => NO_RANGE),
    closeReviewDrawer: () => set(() => ({ drawerOpen: false })),
    refreshReview: (id) => send(id, refreshPlan(get().entries[id] ?? EMPTY_ENTRY), false),
    openReview: async (id) => {
      await session.refreshReview(id)
      const s = get()
      if (s.selectedId !== id || !isShowing()) return
      // The next album is read ahead, so that after an action it can be
      // accepted at once instead of after a pause and a read.
      const next = advance(idsOf(s.groups), id, new Set(Object.keys(s.busy).map(Number)))
      if (next !== null && !s.entries[next]?.item) await session.refreshReview(next)
    },
    pickReview: (id, mbid) => send(id, { kind: 'pick', mbid }, true),
    retryReview: (id) => send(id, retryPlan(get().entries[id] ?? EMPTY_ENTRY), true),
    showNextRelease: (id) => {
      const e = get().entries[id] ?? EMPTY_ENTRY
      const mbid = nextCandidate(e, secondsLeft(e))
      if (mbid === null) say('There’s no other release to show.')
      else void session.pickReview(id, mbid)
    },
    acceptReview: (id) => {
      const e = get().entries[id]
      const why = acceptBlock(e, secondsLeft(e), id in get().busy)
      if (why !== null || !e?.item) {
        say(why ?? '')
        return
      }
      const { item } = e
      set((s) => ({ accepted: s.accepted + 1 }))
      runBatch([id], 'Filed', (_, key, name) => sendAccept(id, key, item, name))
    },
    dismissReviews: (ids) => {
      const free = ids.filter((id) => !(id in get().busy))
      runBatch(free, 'Dismissed', sendDismiss)
    },
    restoreReview: (id) => {
      if (id in get().busy) return
      const name = nameOf(id)
      setBusy([id], 'queued')
      set((s) => ({
        selectedId:
          s.selectedId === id
            ? (advance(idsOf(s.groups), id, new Set([id])) ?? s.selectedId)
            : s.selectedId
      }))
      void write(id, async () => {
        const out = await takeBack(id, 'restore')
        if (out === null || out.kind === 'refused') {
          tell(`${name}: ${out === null ? UNCONFIRMED : out.message}`)
          return
        }
        // Its dismissal is taken back; there is nothing of it left to undo.
        set((s) => ({
          undo: s.undo
            .map((e) => ({
              ...e,
              steps: e.steps.filter((x) => !(x.id === id && x.call === 'restore'))
            }))
            .filter((e) => e.steps.length > 0),
          sorted: uncounted(s.sorted, new Set([id]))
        }))
        remove(id)
        tell(out.listed ? 'Restored. The album is back on the list.' : leftListText(1))
      })
    },
    skipReviews: (ids) => {
      const free = ids.filter((id) => !(id in get().busy))
      if (free.length === 0) return
      const key = ++seq.key
      set((s) => {
        const from = free[free.length - 1]
        const next = advance(idsOf(s.groups), from, new Set(free))
        const skipped = [...s.skipped.filter((id) => !free.includes(id)), ...free]
        const undo = free.reduce(
          (stack, id) => settleUndo(stack, key, id, 'unskip'),
          pushUndo(s.undo, key, free)
        )
        return {
          ...relist({ ...s, ...NO_RANGE }, s.served, skipped),
          undo,
          selectedId: next ?? s.selectedId
        }
      })
      say(filedText('Skipped', leftOver()))
    },
    undoReview: (key) => {
      const { undo, toasts } = get()
      const entry =
        key === undefined ? latestUndo(undo) : undo.find((e) => e.key === key && !e.undoing)
      if (toasts.shown && toasts.shown.undoKey === (entry?.key ?? key)) endToast(toasts.shown.key)
      if (!entry) {
        say('There’s nothing to undo.')
        return
      }
      set((s) => ({ undo: markUndoing(s.undo, entry.key, true) }))
      void enqueue(() => runUndo(entry.key))
    },
    askBatch: (action) =>
      set((s) => {
        const ids = s.range.filter((id) => !(id in s.busy))
        return { confirm: ids.length > 0 ? { action, ids } : null }
      }),
    cancelBatch: () => set((s) => ({ confirm: null, focus: s.focus + 1 })),
    confirmBatch: () => {
      const { confirm, entries } = get()
      if (!confirm) return
      set((s) => ({ confirm: null, focus: s.focus + 1 }))
      if (confirm.action === 'dismiss') {
        session.dismissReviews(confirm.ids)
        return
      }
      set((s) => ({ accepted: s.accepted + 1 }))
      const picks = new Map(confirm.ids.map((id) => [id, entries[id]?.picked ?? null]))
      runBatch(confirm.ids, 'Filed', (id, k, name) =>
        acceptInBatch(id, k, picks.get(id) ?? null, name)
      )
    }
  }
  return session
}
