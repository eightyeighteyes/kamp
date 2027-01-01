import { test } from 'node:test'
import assert from 'node:assert/strict'
import { INITIAL_REVIEWS, createReviewSession } from './reviewSession.ts'
import type { ReviewAction, ReviewsState } from './reviewSession.ts'
import type { ActionReply } from './reviewActions.ts'
import { sittingView } from './reviewSitting.ts'
import { flattenGroups } from './reviewView.ts'
import type { ReviewCandidate, ReviewItem, ReviewRow } from './reviewView.ts'

// The session against a small stand-in for the Review API: enough state that a
// wrong call shows up in what the list ends up as, not only in a call log.

const row = (id: number, status = 'open'): ReviewRow => ({
  id,
  album_artist: 'Artist',
  album: `Album ${id}`,
  outcome: 'hold',
  reasons: [],
  primary_reason: 'year_conflict',
  confidence: 0.5,
  track_count: 2,
  differing_fields: 1,
  art_track_id: id,
  status,
  resolution: null,
  dropped_reason: null
})
const candidate = (mbid: string, stored = true): ReviewCandidate => ({
  mbid,
  title: mbid,
  artist: '',
  track_count: 2,
  year: '',
  label: '',
  country: '',
  score: null,
  evidence: null,
  stored
})

type Call = { id: number; action: string; body: Record<string, unknown> | undefined }

// The return type is what the tests use; writing it out would say it twice.
// eslint-disable-next-line @typescript-eslint/explicit-function-return-type
function setup(ids: number[]) {
  const status = new Map(ids.map((id) => [id, 'open']))
  const over = new Map<number, Partial<ReviewItem>>()
  const calls: Call[] = []
  /** Replies to give instead of the normal one, by "action id". */
  const replies = new Map<string, ActionReply | Error>()
  const holds = new Map<string, Promise<void>>()
  const makeItem = (id: number, mbid = 'a'): ReviewItem => ({
    ...row(id, status.get(id)),
    tracks: [],
    candidates: [candidate('a'), candidate('b')],
    selected_mbid: mbid,
    proposal: { release_mbid: mbid, token: `${id}${mbid}`, empty: false, tracks: [] },
    proposal_token: `${id}${mbid}`,
    changes: [],
    not_undoable: [],
    last_apply: null,
    last_undo: null,
    musicbrainz: { available: true, retry_after: 0 },
    check: { ok: true, code: null, message: null },
    ...over.get(id)
  })
  const timers: { ms: number; fn: () => void }[] = []
  let state: ReviewsState = INITIAL_REVIEWS
  let showing = true
  let listFails = false
  /** Every state the view could have drawn. */
  const history: ReviewsState[] = []
  const act = async (
    id: number,
    action: ReviewAction,
    body?: Record<string, unknown>
  ): Promise<ActionReply> => {
    calls.push({ id, action, body })
    await holds.get(`${action} ${id}`)
    const forced = replies.get(`${action} ${id}`)
    if (forced instanceof Error) throw forced
    if (forced) return forced
    const to = { accept: 'resolved', dismiss: 'dismissed', restore: 'open', undo: 'open' }
    status.set(id, (to as Record<string, string>)[action] ?? 'open')
    return {
      ok: true,
      status: 200,
      body: {
        status: status.get(id),
        results: action === 'accept' ? [{ track_id: 1, status: 'written', written: ['album'] }] : []
      }
    }
  }
  const session = createReviewSession({
    get: () => state,
    set: (change) => {
      state = { ...state, ...change(state) }
      history.push(state)
    },
    isShowing: () => showing,
    now: () => 1000,
    delay: (ms, fn) => timers.push({ ms, fn }),
    api: {
      getReviews: async (filter) => {
        const items = ids.filter((id) => status.get(id) === filter).map((id) => row(id, filter))
        await holds.get('list 0') // what it read is already fixed
        if (listFails) throw new Error('offline')
        return {
          status: filter,
          groups: items.length ? [{ reason: 'year_conflict', text: 'Year', items }] : [],
          total: items.length
        }
      },
      getReviewCount: async () => ({
        open: [...status.values()].filter((s) => s === 'open').length
      }),
      getReview: async (id) => {
        calls.push({ id, action: 'get', body: undefined })
        return makeItem(id)
      },
      pickReviewRelease: async (id, mbid) => {
        calls.push({ id, action: 'pick', body: { mbid } })
        const item = makeItem(id, mbid)
        delete item.check // a pick does not revalidate
        return { kind: 'item', item }
      },
      actOnReview: act
    }
  })
  const listed = (): number[] => flattenGroups(state.groups).map((r) => r.id)
  return {
    session,
    calls,
    replies,
    status,
    over,
    timers,
    listed,
    history,
    state: () => state,
    failList: () => {
      listFails = true
    },
    hide: () => {
      showing = false
    },
    /** Keep *action* on *id* waiting; the returned call lets it go. */
    hold: (action: string, id: number): (() => void) => {
      let release = (): void => undefined
      holds.set(`${action} ${id}`, new Promise((r) => (release = r)))
      return () => release()
    },
    writes: () => calls.filter((c) => !['get', 'pick'].includes(c.action)),
    settle: async () => {
      for (let i = 0; i < 60; i++) await Promise.resolve()
      await new Promise((r) => setTimeout(r, 0))
    }
  }
}
async function opened(ids: number[]): Promise<ReturnType<typeof setup>> {
  const t = setup(ids)
  await t.session.loadReviews()
  await t.session.openReview(ids[0])
  return t
}

// ---------------------------------------------------------------- one album

test('accept sends what is on screen and moves on before the reply', async () => {
  const t = await opened([1, 2, 3])
  await t.session.pickReview(1, 'b')
  const release = t.hold('accept', 1)
  t.session.acceptReview(1)
  await t.settle()
  assert.deepEqual(t.writes(), [
    { id: 1, action: 'accept', body: { proposal_token: '1b', release_mbid: 'b' } }
  ])
  assert.equal(t.state().selectedId, 2)
  assert.equal(t.state().busy[1], 'writing')
  assert.deepEqual(t.listed(), [1, 2, 3])
  assert.equal(t.state().toasts.shown, null)
  release()
  await t.settle()
  assert.deepEqual(t.listed(), [2, 3])
  assert.equal(t.state().selectedId, 2)
  assert.deepEqual(t.state().busy, {})
  assert.equal(t.state().toasts.shown?.text, 'Filed. 2 left.')
  assert.notEqual(t.state().toasts.shown?.undoKey, null)
  assert.equal(t.state().said.text, 'Filed. 2 left.')
})

test('the next album is already loaded, so it can be accepted at once', async () => {
  const t = await opened([1, 2, 3])
  t.session.acceptReview(1)
  t.session.acceptReview(2)
  await t.settle()
  assert.deepEqual(
    t.writes().map((c) => c.id),
    [1, 2]
  )
  assert.deepEqual(t.listed(), [3])
})

test('writes never overlap', async () => {
  const t = await opened([1, 2])
  const release = t.hold('accept', 1)
  t.session.acceptReview(1)
  t.session.dismissReviews([2])
  await t.settle()
  assert.equal(t.writes().length, 1)
  assert.equal(t.state().busy[2], 'queued')
  release()
  await t.settle()
  assert.deepEqual(
    t.writes().map((c) => c.action),
    ['accept', 'dismiss']
  )
})

test('an album being written is neither read, picked for nor accepted again', async () => {
  const t = await opened([1, 2])
  const release = t.hold('accept', 1)
  t.session.acceptReview(1)
  const before = t.calls.length
  await t.session.refreshReview(1)
  await t.session.pickReview(1, 'b')
  t.session.acceptReview(1)
  t.session.dismissReviews([1])
  await t.settle()
  assert.equal(t.writes().length, 1)
  assert.equal(t.calls.slice(before).filter((c) => c.id === 1 && c.action !== 'accept').length, 0)
  release()
})

test('a partial accept stays listed and never moves the selection back', async () => {
  const t = await opened([1, 2])
  const back = {
    ...row(1),
    tracks: [],
    last_apply: [
      { track_id: 1, status: 'written', message: '' },
      { track_id: 2, status: 'failed', message: 'x' }
    ]
  }
  t.replies.set('accept 1', {
    ok: true,
    status: 200,
    body: {
      status: 'open',
      results: [
        { track_id: 1, status: 'written', written: ['album'] },
        { track_id: 2, status: 'failed', written: [] }
      ],
      item: { ...t.state().entries[1].item!, ...back, proposal_token: 'rest' }
    }
  })
  t.session.acceptReview(1)
  await t.settle()
  assert.deepEqual(t.listed(), [1, 2])
  assert.equal(t.state().selectedId, 2)
  assert.equal(t.state().toasts.shown?.text, 'Album 1: 1 of 2 tracks failed.')
  assert.notEqual(t.state().toasts.shown?.undoKey, null)
  // Retry sends the token that came back.
  t.replies.delete('accept 1')
  t.session.acceptReview(1)
  await t.settle()
  assert.equal(t.writes()[1].body?.proposal_token, 'rest')
  assert.deepEqual(t.listed(), [2])
  assert.equal(t.state().undo.length, 1)
})

test('a partial accept that wrote nothing offers no Undo', async () => {
  const t = await opened([1])
  t.replies.set('accept 1', {
    ok: true,
    status: 200,
    body: {
      status: 'open',
      results: [{ track_id: 1, status: 'failed', written: [] }],
      item: t.state().entries[1].item!
    }
  })
  t.session.acceptReview(1)
  await t.settle()
  assert.equal(t.state().toasts.shown?.undoKey, null)
  assert.deepEqual(t.state().undo, [])
  t.session.undoReview()
  await t.settle()
  assert.equal(t.writes().length, 1)
})

test('a changed proposal is shown, marked, and not sent again', async () => {
  const t = await opened([1, 2])
  const fresh = { ...t.state().entries[1].item!, proposal_token: 'new', differing_fields: 4 }
  t.replies.set('accept 1', {
    ok: false,
    status: 409,
    body: { code: 'proposal_changed', message: 'Check them again.', item: fresh }
  })
  t.session.acceptReview(1)
  await t.settle()
  assert.equal(t.writes().length, 1)
  assert.deepEqual(t.listed(), [1, 2])
  assert.equal(t.state().entries[1].item?.proposal_token, 'new')
  assert.equal(t.state().entries[1].problem, 'Check them again.')
  assert.deepEqual(t.state().undo, [])
})

test('no answer is not taken as either: the album is read again, never resent', async () => {
  const t = await opened([1, 2])
  t.replies.set('accept 1', new Error('connection lost'))
  t.session.acceptReview(1)
  const before = t.calls.length
  await t.settle()
  assert.equal(t.writes().length, 1)
  assert.ok(t.calls.slice(before).some((c) => c.id === 1 && c.action === 'get'))
  assert.match(t.state().entries[1].problem, /couldn’t confirm/)
  assert.deepEqual(t.listed(), [1, 2])
})

test('while MusicBrainz is limited nothing is sent, and the reason is said', async () => {
  const t = setup([1])
  t.over.set(1, { musicbrainz: { available: false, retry_after: 30 } })
  await t.session.loadReviews()
  await t.session.openReview(1)
  t.session.acceptReview(1)
  await t.settle()
  assert.equal(t.writes().length, 0)
  assert.match(t.state().said.text, /30s/)
})

// ---------------------------------------------------------------- undo

test('undo takes back the last action, lists the album and selects it', async () => {
  const t = await opened([1, 2, 3])
  t.session.acceptReview(1)
  await t.settle()
  const focus = t.state().focus
  t.session.undoReview()
  await t.settle()
  assert.deepEqual(t.writes()[1], { id: 1, action: 'undo', body: { return_to_list: true } })
  assert.deepEqual(t.listed(), [1, 2, 3])
  assert.equal(t.state().selectedId, 1)
  assert.notEqual(t.state().focus, focus)
  assert.deepEqual(t.state().undo, [])
  assert.equal(t.state().toasts.shown?.undoKey, null)
})

test('an accept that wrote nothing is reopened, never undone', async () => {
  const t = await opened([1])
  t.replies.set('accept 1', { ok: true, status: 200, body: { status: 'resolved', results: [] } })
  t.session.acceptReview(1)
  await t.settle()
  t.session.undoReview()
  await t.settle()
  assert.equal(t.writes()[1].action, 'reopen')
})

test('undo pressed during a write takes back that write, not the one before', async () => {
  const t = await opened([1, 2, 3])
  t.session.acceptReview(1)
  await t.settle()
  const release = t.hold('accept', 2)
  t.session.acceptReview(2)
  t.session.undoReview()
  await t.settle()
  release()
  await t.settle()
  assert.deepEqual(
    t.writes().map((c) => [c.action, c.id]),
    [
      ['accept', 1],
      ['accept', 2],
      ['undo', 2]
    ]
  )
})

test('undo from the Dismissed filter goes back to the open list', async () => {
  const t = await opened([1, 2])
  t.session.dismissReviews([1])
  await t.settle()
  t.session.setReviewFilter('dismissed')
  await t.settle()
  t.session.undoReview()
  await t.settle()
  assert.equal(t.writes()[1].action, 'restore')
  assert.equal(t.state().filter, 'open')
  assert.deepEqual(t.listed(), [1, 2])
})

test('a restored album’s dismissal has nothing left to undo', async () => {
  const t = await opened([1, 2])
  t.session.dismissReviews([1])
  await t.settle()
  t.session.setReviewFilter('dismissed')
  await t.settle()
  t.session.restoreReview(1)
  await t.settle()
  assert.deepEqual(t.listed(), [])
  assert.deepEqual(t.state().undo, [])
})

test('an undo refused for now can be asked again', async () => {
  const t = await opened([1, 2])
  t.session.acceptReview(1)
  await t.settle()
  t.replies.set('undo 1', {
    ok: false,
    status: 409,
    body: { code: 'files_changed', message: 'Scan first.' }
  })
  t.session.undoReview()
  await t.settle()
  assert.equal(t.state().toasts.shown?.text, 'Album 1: Scan first.')
  t.replies.delete('undo 1')
  t.session.undoReview()
  await t.settle()
  assert.deepEqual(t.listed(), [1, 2])
})

// ---------------------------------------------------------------- skip

test('skip makes no call, and the skipped album stays last through a refresh', async () => {
  const t = await opened([1, 2, 3])
  const before = t.calls.length
  t.session.skipReviews([1])
  assert.equal(t.calls.length, before)
  assert.deepEqual(t.listed(), [2, 3, 1])
  assert.equal(t.state().selectedId, 2)
  assert.equal(t.state().said.text, 'Skipped. 3 left.')
  await t.session.loadReviews()
  assert.deepEqual(t.listed(), [2, 3, 1])
  t.session.undoReview()
  await t.settle()
  assert.deepEqual(t.listed(), [1, 2, 3])
  assert.equal(t.writes().length, 0)
})

test('a first selection is never an album that was skipped', async () => {
  const t = await opened([1, 2])
  t.session.skipReviews([1])
  t.session.setReviewFilter('dismissed')
  await t.settle()
  t.session.setReviewFilter('open')
  await t.settle()
  assert.equal(t.state().selectedId, 2)
})

// ---------------------------------------------------------------- the list by itself

test('albums that leave without being filed here are told once', async () => {
  const t = await opened([1, 2, 3, 4])
  t.status.set(1, 'stale')
  await t.session.loadReviews()
  assert.match(t.state().toasts.shown?.text ?? '', /^This album changed/)
  t.status.set(2, 'stale')
  await t.session.loadReviews()
  assert.match(t.state().toasts.shown?.text ?? '', /^2 albums changed/)
})

test('filing or switching the filter is not "changed by itself"', async () => {
  const t = await opened([1, 2])
  t.session.dismissReviews([1])
  await t.settle()
  await t.session.loadReviews()
  assert.equal(t.state().toasts.waiting, null)
  t.session.setReviewFilter('dismissed')
  await t.settle()
  assert.equal(t.state().toasts.waiting, null)
})

test('a list read from before the reply can’t bring a filed album back', async () => {
  const t = await opened([1, 2])
  const letList = t.hold('list', 0)
  const reading = t.session.loadReviews() // asked while 1 is still open
  t.session.acceptReview(1)
  await t.settle()
  assert.deepEqual(t.listed(), [2])
  letList()
  await reading
  assert.deepEqual(t.listed(), [2])
})

test('a list that loses an album before its reply lands is not news', async () => {
  const t = await opened([1, 2])
  const release = t.hold('accept', 1)
  t.session.acceptReview(1)
  t.status.set(1, 'resolved') // written, and library.changed came first
  await t.session.loadReviews()
  assert.deepEqual(t.listed(), [2])
  assert.equal(t.state().toasts.shown, null)
  release()
  await t.settle()
  assert.equal(t.state().toasts.shown?.text, 'Filed. 1 left.')
  assert.equal(t.state().toasts.waiting, null)
})

test('a hidden view loads nothing, and the result still reaches the toast', async () => {
  const t = await opened([1, 2])
  const release = t.hold('accept', 1)
  t.session.acceptReview(1)
  t.hide()
  release()
  await t.settle()
  assert.equal(t.state().toasts.shown?.text, 'Filed. 1 left.')
})

// ---------------------------------------------------------------- toasts

test('a toast goes when its time is up, and the message behind it has its turn', async () => {
  const t = await opened([1, 2, 3])
  t.session.dismissReviews([1])
  await t.settle()
  t.status.set(2, 'stale')
  await t.session.loadReviews()
  assert.equal(t.state().toasts.shown?.text, 'Dismissed. 2 left.')
  t.timers[0].fn()
  assert.match(t.state().toasts.shown?.text ?? '', /changed/)
  t.timers[1].fn()
  assert.equal(t.state().toasts.shown, null)
})

// ---------------------------------------------------------------- batch

test('a batch asks first, and only a confirmation files', async () => {
  const t = await opened([1, 2, 3, 4])
  t.session.extendReviewRange(1)
  t.session.extendReviewRange(1)
  assert.deepEqual(t.state().range, [1, 2, 3])
  t.session.askBatch('accept')
  assert.deepEqual(t.state().confirm, { action: 'accept', ids: [1, 2, 3] })
  t.session.cancelBatch()
  await t.settle()
  assert.equal(t.writes().length, 0)
  assert.deepEqual(t.state().range, [1, 2, 3])
  t.session.askBatch('accept')
  t.session.confirmBatch()
  await t.settle()
  assert.deepEqual(t.listed(), [4])
  assert.equal(t.state().selectedId, 4)
  assert.equal(t.state().toasts.shown?.text, 'Filed 3.')
  // One action: one undo brings all three back.
  assert.equal(t.state().undo.length, 1)
  t.session.undoReview()
  await t.settle()
  assert.deepEqual(t.listed(), [1, 2, 3, 4])
})

test('a batch reads each album first and keeps the release the user chose', async () => {
  const t = await opened([1, 2])
  await t.session.pickReview(1, 'b')
  t.session.extendReviewRange(1)
  t.session.askBatch('accept')
  const before = t.calls.length
  t.session.confirmBatch()
  await t.settle()
  assert.deepEqual(
    t.calls.slice(before).map((c) => [c.action, c.id, c.body?.proposal_token]),
    [
      ['get', 1, undefined],
      ['pick', 1, undefined],
      ['accept', 1, '1b'],
      ['get', 2, undefined],
      ['accept', 2, '2a']
    ]
  )
})

test('a batch leaves what it may not accept, and counts it', async () => {
  const t = await opened([1, 2, 3, 4, 5])
  for (let i = 0; i < 4; i++) t.session.extendReviewRange(1)
  t.session.askBatch('accept')
  t.over.set(1, { check: { ok: false, code: 'files_changed', message: 'Scan first.' } })
  t.over.set(2, { musicbrainz: { available: false, retry_after: 30 } })
  t.over.set(3, { proposal: { release_mbid: '', token: '3', empty: true, tracks: [] } })
  t.over.set(4, { status: 'stale' }) // no longer under review
  t.session.confirmBatch()
  await t.settle()
  assert.deepEqual(
    t.writes().map((c) => c.id),
    [5]
  )
  assert.deepEqual(t.listed(), [1, 2, 3])
  assert.equal(
    t.state().toasts.shown?.text,
    'Filed 1. 3 still need you. This album changed, so it’s off the list.'
  )
  assert.equal(t.state().entries[1]?.problem, 'Scan first.')
})

// ---------------------------------------------------------------- the sitting's tally (KAMP-852)

const WROTE_NOTHING: ActionReply = {
  ok: true,
  status: 200,
  body: { status: 'resolved', results: [] }
}
/** Some tracks written, one failed: the album stays listed. */
const partly = (t: ReturnType<typeof setup>): ActionReply => ({
  ok: true,
  status: 200,
  body: {
    status: 'open',
    results: [
      { track_id: 1, status: 'written', written: ['album'] },
      { track_id: 2, status: 'failed', written: [] }
    ],
    item: t.state().entries[1].item!
  }
})

test('an accept that wrote is fixed; one with nothing to write, and a dismissal, are kept', async () => {
  const t = await opened([1, 2, 3])
  t.replies.set('accept 2', WROTE_NOTHING)
  t.session.acceptReview(1)
  await t.settle()
  t.session.acceptReview(2)
  await t.settle()
  t.session.dismissReviews([3])
  await t.settle()
  assert.deepEqual(t.state().sorted, { 1: 'fixed', 2: 'kept', 3: 'kept' })
})

test('a batch counts each of its albums', async () => {
  const t = await opened([1, 2, 3, 4])
  t.session.extendReviewRange(1)
  t.session.askBatch('accept')
  t.session.confirmBatch()
  await t.settle()
  t.session.extendReviewRange(1)
  t.session.askBatch('dismiss')
  t.session.confirmBatch()
  await t.settle()
  assert.deepEqual(t.state().sorted, { 1: 'fixed', 2: 'fixed', 3: 'kept', 4: 'kept' })
})

test('an album an earlier partial accept wrote to is fixed, whatever ends it', async () => {
  for (const end of ['retry', 'dismiss']) {
    const t = await opened([1, 2])
    t.replies.set('accept 1', partly(t))
    t.session.acceptReview(1)
    await t.settle()
    assert.deepEqual(t.state().sorted, {})
    t.replies.set('accept 1', WROTE_NOTHING)
    if (end === 'retry') t.session.acceptReview(1)
    else t.session.dismissReviews([1])
    await t.settle()
    assert.deepEqual(t.state().sorted, { 1: 'fixed' }, end)
  }
})

test('no answer counts nothing, and a retry counts what the lost accept had written', async () => {
  const t = await opened([1, 2])
  t.replies.set('accept 1', new Error('connection lost'))
  t.over.set(1, { last_apply: [{ track_id: 1, status: 'written', message: '' }] })
  t.session.acceptReview(1)
  await t.settle()
  assert.deepEqual(t.state().sorted, {})
  t.replies.set('accept 1', WROTE_NOTHING)
  t.session.acceptReview(1)
  await t.settle()
  assert.deepEqual(t.state().sorted, { 1: 'fixed' })
})

test('undo takes the album out of the tally, and forgets what was written', async () => {
  const t = await opened([1, 2])
  t.session.acceptReview(1)
  await t.settle()
  t.session.undoReview()
  await t.settle()
  assert.deepEqual(t.state().sorted, {})
  await t.session.openReview(1) // the view reads the selection
  t.replies.set('accept 1', WROTE_NOTHING)
  t.session.acceptReview(1)
  await t.settle()
  assert.deepEqual(t.state().sorted, { 1: 'kept' })
  t.session.undoReview() // reopen
  await t.settle()
  assert.deepEqual(t.state().sorted, {})
})

test('a restore from the Dismissed list takes the album out of the tally', async () => {
  const t = await opened([1, 2])
  t.session.dismissReviews([1])
  await t.settle()
  t.session.setReviewFilter('dismissed')
  await t.settle()
  t.session.restoreReview(1)
  await t.settle()
  assert.deepEqual(t.state().sorted, {})
})

test('a refused or unanswered undo leaves the tally', async () => {
  const t = await opened([1, 2])
  t.session.acceptReview(1)
  await t.settle()
  t.replies.set('undo 1', { ok: false, status: 409, body: { code: 'files_changed' } })
  t.session.undoReview()
  await t.settle()
  t.replies.set('undo 1', new Error('connection lost'))
  t.session.undoReview()
  await t.settle()
  assert.deepEqual(t.state().sorted, { 1: 'fixed' })
})

test('albums that changed or were dropped are not counted', async () => {
  const t = await opened([1, 2, 3])
  t.replies.set('accept 1', { ok: false, status: 404, body: {} })
  t.replies.set('dismiss 2', { ok: false, status: 404, body: {} })
  t.session.acceptReview(1)
  await t.settle()
  t.session.dismissReviews([2])
  await t.settle()
  for (const id of [1, 2, 3]) t.status.set(id, 'stale')
  await t.session.loadReviews()
  assert.deepEqual(t.listed(), [])
  assert.deepEqual(t.state().sorted, {})
})

test('an old read leaves the tally; an album listed again is taken out of it', async () => {
  const t = await opened([1, 2])
  const letList = t.hold('list', 0)
  const reading = t.session.loadReviews()
  t.session.acceptReview(1)
  await t.settle()
  letList()
  await reading
  assert.deepEqual(t.state().sorted, { 1: 'fixed' })
  t.status.set(1, 'open') // flagged again
  await t.session.loadReviews()
  assert.deepEqual(t.state().sorted, {})
})

// ---------------------------------------------------------------- the receipt (KAMP-852)

const RECEIPT = 'That’s the lot. Nothing left to sort. Sorted 1 album: 1 fixed.'
const receiptOf = (t: ReturnType<typeof setup>): string => {
  const r = sittingView(t.state()).receipt
  return r ? `${r.title} ${r.tally}` : ''
}
/** Filed the only album; *seen*: its receipt was on screen. */
async function done(seen: boolean): Promise<ReturnType<typeof setup>> {
  const t = await opened([1])
  t.session.acceptReview(1)
  await t.settle()
  if (seen) t.session.seeReceipt()
  return t
}

test('the list is never empty without its receipt on the way there', async () => {
  for (const listFirst of [false, true]) {
    const t = await opened([1])
    const release = t.hold('accept', 1)
    t.session.acceptReview(1)
    if (listFirst) {
      t.status.set(1, 'resolved') // written, and library.changed came first
      await t.session.loadReviews()
    }
    release()
    await t.settle()
    for (const s of [...t.history]) {
      if (!s.loaded || s.groups.length > 0) continue
      const view = sittingView(s)
      assert.ok(view.pending || view.receipt, `listFirst=${listFirst}`)
    }
    assert.equal(receiptOf(t), RECEIPT)
  }
})

test('leaving before the receipt has been seen keeps the count', async () => {
  const t = await opened([1, 2])
  t.session.acceptReview(1)
  await t.settle()
  t.session.leaveReviews() // another tab, a search, the editor
  await t.session.visitReviews()
  assert.deepEqual(t.state().sorted, { 1: 'fixed' })
})

test('leaving after the receipt ends the sitting, skipped albums or not', async () => {
  const t = await done(true)
  t.session.leaveReviews()
  assert.deepEqual(t.state().sorted, {})

  const u = await opened([1, 2])
  u.session.skipReviews([2])
  u.session.acceptReview(1)
  await u.settle()
  u.session.seeReceipt()
  u.session.leaveReviews()
  assert.deepEqual(u.state().sorted, {})
  assert.deepEqual(u.state().skipped, [2])
})

test('a receipt that was never on screen does not end the sitting', async () => {
  const unseen = await done(false)
  unseen.session.leaveReviews()
  assert.deepEqual(unseen.state().sorted, { 1: 'fixed' })

  const dismissed = await done(false)
  dismissed.session.setReviewFilter('dismissed')
  await dismissed.settle()
  dismissed.session.seeReceipt()
  dismissed.session.leaveReviews()
  assert.deepEqual(dismissed.state().sorted, { 1: 'fixed' })

  const failed = await done(false)
  failed.failList()
  await failed.session.loadReviews()
  failed.session.seeReceipt()
  failed.session.leaveReviews()
  assert.deepEqual(failed.state().sorted, { 1: 'fixed' })
})

test('a receipt seen before switching to Dismissed still ends the sitting', async () => {
  const t = await done(true)
  t.session.setReviewFilter('dismissed')
  await t.settle()
  t.session.leaveReviews()
  assert.deepEqual(t.state().sorted, {})
})

test('coming back shows no receipt until the list has been read again', async () => {
  const t = await opened([1])
  const release = t.hold('accept', 1)
  t.session.acceptReview(1)
  t.session.leaveReviews()
  release()
  await t.settle()
  assert.equal(receiptOf(t), '')
  // A read while a search covers the view is not a visit.
  await t.session.loadReviews()
  assert.equal(receiptOf(t), '')
  await t.session.visitReviews()
  assert.equal(receiptOf(t), RECEIPT)
  // It was not seen before leaving, so the count is still there.
  assert.deepEqual(t.state().sorted, { 1: 'fixed' })
})

test('the receipt is read out with the message that finished the list, once', async () => {
  // The view draws the receipt before, or after, the filing's toast.
  for (const drawnFirst of [true, false]) {
    const t = await opened([1])
    const said: string[] = []
    t.session.acceptReview(1)
    for (let i = 0; i < 60; i++) {
      await Promise.resolve()
      if (drawnFirst && receiptOf(t)) t.session.seeReceipt()
      said.push(t.state().said.text)
    }
    await t.settle()
    t.session.seeReceipt()
    assert.equal(t.state().said.text, `Filed. None left. ${RECEIPT}`, `drawnFirst=${drawnFirst}`)
    const key = t.state().said.key
    t.session.seeReceipt()
    assert.equal(t.state().said.key, key)
    assert.equal(t.state().toasts.shown?.text, 'Filed. None left.')
  }
})

test('a receipt that is waiting on return is read out then', async () => {
  const t = await opened([1])
  const release = t.hold('accept', 1)
  t.session.acceptReview(1)
  t.session.leaveReviews()
  release()
  await t.settle()
  assert.equal(t.state().said.text, 'Filed. None left.')
  await t.session.visitReviews()
  t.session.seeReceipt()
  assert.equal(t.state().said.text, RECEIPT)
})

// ---------------------------------------------------------------- the settle (KAMP-852)

test('each accept asks for one settle, at the press and with the move', async () => {
  const t = await opened([1, 2, 3, 4])
  const release = t.hold('accept', 1)
  t.history.length = 0
  t.session.acceptReview(1)
  assert.equal(t.state().accepted, 1)
  assert.equal(t.state().selectedId, 2)
  release()
  await t.settle()
  assert.equal(t.state().accepted, 1)
  t.session.extendReviewRange(1)
  t.session.askBatch('accept')
  assert.equal(t.state().accepted, 1)
  t.session.confirmBatch()
  assert.equal(t.state().accepted, 2) // one for the batch
})

test('a blocked accept, a dismissal and a skip ask for none', async () => {
  const t = setup([1, 2, 3])
  t.over.set(1, { musicbrainz: { available: false, retry_after: 30 } })
  await t.session.loadReviews()
  await t.session.openReview(1)
  t.session.acceptReview(1)
  t.session.dismissReviews([2])
  t.session.skipReviews([3])
  await t.settle()
  assert.equal(t.state().accepted, 0)
})

test('an album that leaves while the dialog is open leaves the batch', async () => {
  const t = await opened([1, 2, 3])
  t.session.extendReviewRange(1)
  t.session.extendReviewRange(1)
  t.session.askBatch('dismiss')
  t.status.set(2, 'stale')
  await t.session.loadReviews()
  assert.deepEqual(t.state().confirm?.ids, [1, 3])
  t.session.confirmBatch()
  await t.settle()
  assert.deepEqual(
    t.writes().map((c) => [c.action, c.id]),
    [
      ['dismiss', 1],
      ['dismiss', 3]
    ]
  )
})
