// KAMP-884: the Re-check dialog's outcome, marks, countdown and errors, and the
// album page following a rename, against the real renderer and a real daemon.
//
// Never run it directly:
//   python -m scripts.harness.examples.kamp884_recheck_modal --controls
// builds the albums, starts a harness daemon on 47483 whose MusicBrainz is a
// loopback stand-in, and Electron on a scratch profile, and refuses next to a
// running Kamp. Run alone it refuses (exit 3).
//
// Requests go through CDP Fetch so they can be counted and held; only the
// expired preview is answered here. Every check is recorded, as a FAIL if it
// could not run, and opens an album of its own.

import { createHash } from 'node:crypto'
import { existsSync, readFileSync, readdirSync, writeFileSync } from 'node:fs'
import { join } from 'node:path'
import { withKamp, finish, sleep } from './harness/electron.mjs'
import { createPage, stubFetch } from './harness/page.mjs'
import { createReviewPage, same, WAIT } from './harness/reviewPage.mjs'

const [MUSIC, MUSICBRAINZ] = process.argv.slice(2)
const PANE = '.view-pane--active'
const PILL = `${PANE} .mb-pill--third`
const MODAL = '.recheck-modal'
const APPLY = `${MODAL} .modal-btn--primary`
const RETRY = `${MODAL} [data-review-limited] button`
const ROWS = `${PANE} .track-row`
const PREVIEW_PATH = '/api/v1/albums/recheck/preview'
const APPLY_PATH = '/api/v1/albums/recheck/apply'
/** A rescan, its 300 ms of quiet and a reload. */
const RELOAD = 20000

// Check names: each appears exactly once (tests/test_harness_example_884.py).
const MATCHED = 'a confident match says so and names its release'
const FLAGGED = 'a flagged album says what Apply does and shows its reasons'
const EDITS = 'a field the user edited is marked, and counted beside Apply'
const SLOW = 'a slow preview says it is asking MusicBrainz'
const RECORDED =
  'a held album with nothing to write can be applied: the badge goes up and no file byte changes'
const STAYS = 'an album the user dismissed is said to stay dismissed, and Apply is off'
const EXPIRY = "an expired preview shows the daemon's own words, and Check again recovers"
const FOLLOWED =
  'the page moves to a renamed album before Apply answers, never empty, and the dialog stays'
const LATE_REPLY = "a late answer about the old name does not empty the renamed album's page"
const MERGE = 'a rename into an album already listed waits for Apply, then moves'
const WAITS =
  'MusicBrainz down: the button counts down, does nothing until then, and checks again after'
const STAND_IN = 'MusicBrainz was asked, and only the stand-in'

const asked = () => {
  const log = join(MUSICBRAINZ, 'asked.log')
  return existsSync(log) ? readFileSync(log, 'utf8').split('\n').filter(Boolean) : []
}
const bytes = (album) =>
  readdirSync(join(MUSIC, album))
    .sort()
    .map((f) => [
      f,
      createHash('sha256')
        .update(readFileSync(join(MUSIC, album, f)))
        .digest('hex')
    ])

await withKamp(async (app) => {
  // ------------------------------------------------------------ the stub
  let holding = () => false
  let holdingReply = () => false
  let expired = false
  const stub = await stubFetch(app, {
    urlPattern: '*/api/v1/*',
    hold: (r) => holding(r),
    holdReply: (r) => holdingReply(r),
    answer: ({ path }) =>
      expired && path === APPLY_PATH
        ? {
            status: 409,
            body: {
              detail: {
                code: 'preview_expired',
                message: 'This preview has expired. Re-check the album again.'
              }
            }
          }
        : null
  })
  const isApply = ({ method, path }) => method === 'POST' && path === APPLY_PATH
  const isPreview = ({ method, path }) => method === 'POST' && path === PREVIEW_PATH
  const isTracksOf = (album) => (r) =>
    r.method === 'GET' &&
    r.path === '/api/v1/tracks' &&
    new URL(r.request.url).searchParams.get('album') === album
  const letGo = async () => {
    holding = holdingReply = () => false
    await stub.releaseHeld()
  }
  const sent = (since, what) => stub.paused.slice(since).filter((r) => r === what).length

  const page = await createPage(app, {
    targets: [PILL, MODAL, APPLY],
    stubState: () => ({ paused: stub.paused.slice(-20), held: stub.heldCount() })
  })
  const { until, press, giveUp, realClick, exists, step } = page
  const view = await createReviewPage(app, page)
  const badge = async () => Number((await view.tab()).badge ?? 0)

  // ------------------------------------------------------------ helpers
  /** What the page and the dialog say. */
  const look = () =>
    app.call(
      (modal, rows, pane) => {
        const el = document.querySelector(modal)
        const t = (sel) => el?.querySelector(sel)?.textContent.trim() ?? null
        const apply = el?.querySelector('.modal-btn--primary')
        return {
          album: document.querySelector(`${pane} .breadcrumb > span:last-of-type`)?.textContent,
          rows: document.querySelectorAll(rows).length,
          phase: el?.dataset.phase ?? null,
          banner: t('.recheck-modal__banner'),
          release: t('.recheck-modal__release'),
          count: t('.recheck-modal__count'),
          overwrite: t('.recheck-modal__overwrite'),
          summary: t('.recheck-modal__summary'),
          body: t('.modal-body'),
          status: t('[role="status"]'),
          reasons: [...(el?.querySelectorAll('.recheck-modal__reasons .mb-reason-chip') ?? [])].map(
            (c) => c.textContent.trim()
          ),
          marked: [...(el?.querySelectorAll('.recheck-modal__edited') ?? [])].map((m) =>
            m.parentElement.textContent.trim()
          ),
          canApply: apply?.textContent === 'Apply' && !apply.disabled
        }
      },
      MODAL,
      ROWS,
      PANE
    )
  const inPhase = (phase, ms = RELOAD) => until(async () => (await look()).phase === phase, ms)
  const clickText = (selector, wanted) =>
    app.call(
      (s, w) => {
        const el = [...document.querySelectorAll(s)].find((e) => e.textContent.trim() === w)
        el?.click()
        return !!el
      },
      selector,
      wanted
    )

  /** Back at the grid with no dialog, whatever the last check left. */
  const reset = async () => {
    await letGo()
    expired = false
    await until(async () => (await look()).phase !== 'applying', RELOAD)
    if (await exists(MODAL)) await press('Escape')
    await clickText('.view-tabs__group--left button', 'Library')
    if (await exists(`${PANE} .breadcrumb`)) {
      await clickText(`${PANE} .breadcrumb > button`, 'Library')
    }
    if (!(await until(() => exists(`${PANE} .album-card`), WAIT))) await giveUp('no Library grid')
  }
  /** Open *album*'s page and press its Re-check pill, holding *hold* from then. */
  const openDialog = async (album, hold = () => false) => {
    await reset()
    const opened = await until(async () => {
      if ((await look()).album === album) return true
      await app.call(
        (s, a) => {
          ;[...document.querySelectorAll(s)]
            .find((c) => c.querySelector('.album-title')?.textContent.trim() === a)
            ?.click()
        },
        `${PANE} .album-card`,
        album
      )
      return false
    }, WAIT)
    if (!opened) await giveUp(`${album}'s page never opened`)
    if (!(await until(async () => (await look()).rows > 0, WAIT))) {
      await giveUp(`${album} never showed its tracks`)
    }
    if (!(await exists(PILL))) await clickText(`${PANE} .breadcrumb-edit-btn`, 'Edit tags')
    if (!(await until(() => exists(PILL), WAIT))) await giveUp('no Re-check pill')
    holding = hold
    await realClick(PILL)
  }
  const openPreview = async (album) => {
    await openDialog(album)
    if (!(await inPhase('preview'))) await giveUp(`${album} never previewed`)
    return look()
  }
  /** Remember the fewest tracks the page ever shows. */
  const watchPage = () =>
    app.call(
      (rows, pane) => {
        globalThis.__kampWatch?.stop()
        const seen = { fewest: Infinity, stop: () => observer.disconnect() }
        const read = () => {
          seen.fewest = Math.min(seen.fewest, document.querySelectorAll(rows).length)
        }
        const observer = new MutationObserver(read)
        observer.observe(document.querySelector(pane), { childList: true, subtree: true })
        read()
        globalThis.__kampWatch = seen
        return true
      },
      ROWS,
      PANE
    )
  const fewest = () => app.call(() => globalThis.__kampWatch.fewest)
  const showing = (album, rows, ms = RELOAD) =>
    until(async () => {
      const at = await look()
      return at.album === album && at.rows === rows
    }, ms)
  /** *extra* is for the reader; a name it shared with a part would hide the part. */
  const result = (parts, extra = {}) => ({
    ok: Object.values(parts).every(Boolean),
    detail: JSON.stringify({ ...parts, ...extra })
  })

  // Dismissing and restoring a review reloads the library, as any other change
  // would while an Apply is being written.
  const [toggled] = await view.listed('dismissed')
  let isDismissed = true
  const reloadLibrary = async () => {
    const since = stub.paused.length
    await view.dismiss(toggled.id, isDismissed ? 'restore' : 'dismiss')
    isDismissed = !isDismissed
    const reloaded = await until(() => sent(since, 'GET /api/v1/albums') > 0, RELOAD)
    if (!reloaded) await giveUp('the library never reloaded')
    return since
  }

  // ------------------------------------------------------------ setup
  await view.resize(1600)
  await app.reload({ afterLoad: page.ready })

  // ------------------------------------------------------------ the preview
  await step(MATCHED, async () => {
    const at = await openPreview('Modal Clean')
    return result(
      {
        outcome: at.banner === 'Kamp is confident about this match.',
        release: at.release === 'Matched: Modal Clean by Evidence Control Band (2010)',
        count: at.count === '10 changes in 5 of 5 files.',
        canApply: at.canApply
      },
      { at }
    )
  })
  await step(FLAGGED, async () => {
    const at = await openPreview('Modal Years')
    return result(
      {
        outcome: at.banner === 'Apply fixes what it can and adds this album to Needs Review.',
        reasons: at.reasons.length === 1 && /year/i.test(at.reasons[0])
      },
      { at }
    )
  })
  await step(EDITS, async () => {
    const at = await openPreview('Modal Edited')
    return result(
      {
        marked: same(at.marked, [
          'Artist: Modal Own Artist → Evidence Control Band (you edited this)'
        ]),
        counted: at.overwrite === 'Apply will overwrite 1 field you edited.'
      },
      { at }
    )
  })
  await step(SLOW, async () => {
    await openDialog('Modal Clean', isPreview)
    await until(() => stub.heldCount(isPreview) === 1, WAIT)
    const first = await look()
    const slow = await until(async () => {
      const at = await look()
      return at.body === 'Asking MusicBrainz…' && at.status === at.body
    }, 5000)
    await letGo()
    return result(
      {
        quick: first.body === 'Reading the album’s files…',
        slow,
        answered: await inPhase('preview')
      },
      { first }
    )
  })

  // ------------------------------------------------------------ reviews
  await step(RECORDED, async () => {
    const before = bytes('Modal Nowhere')
    const had = await badge()
    const at = await openPreview('Modal Nowhere')
    if (!at.canApply) return result({ canApply: false }, { at })
    await realClick(APPLY)
    await inPhase('done')
    const { summary } = await look()
    return result(
      {
        canApply: true,
        said: at.count === 'Nothing to write. Apply adds this album to Needs Review.',
        why: at.banner === 'MusicBrainz has no release that looks like these files.',
        summary: summary === 'Added to Needs Review.',
        badge: await until(async () => (await badge()) === had + 1, RELOAD),
        untouched: same(bytes('Modal Nowhere'), before)
      },
      { at, after: summary, had }
    )
  })
  await step(STAYS, async () => {
    const at = await openPreview('Modal Dismissed')
    return result(
      {
        said: /You dismissed this album in Needs Review, and it stays dismissed\.$/.test(at.count),
        off: !at.canApply
      },
      { at }
    )
  })

  // ------------------------------------------------------------ an expired preview
  await step(EXPIRY, async () => {
    await openPreview('Modal Expired')
    expired = true
    await realClick(APPLY)
    await inPhase('error')
    expired = false
    const at = await look()
    await realClick(`${MODAL} .modal-actions .modal-btn:not(.modal-btn--primary)`)
    const again = await inPhase('preview')
    const focusKept = await app.call(
      (s) => !!document.querySelector(s)?.contains(document.activeElement),
      MODAL
    )
    await realClick(APPLY)
    await inPhase('done')
    const { summary } = await look()
    return result(
      {
        told:
          at.body === 'This preview has expired. Re-check the album again.' &&
          at.status === at.body,
        recovered: again && summary === 'Updated 5 files.',
        focusKept
      },
      { at, summary }
    )
  })

  // ------------------------------------------------------------ following a rename
  await step(FOLLOWED, async () => {
    // The daemon renames the album and says the library changed; only its
    // answer to Apply is kept back.
    await openPreview('Follow Before')
    await watchPage()
    holdingReply = isApply
    await realClick(APPLY)
    const moved = await showing('Follow After', 5)
    const answered = stub.heldCount(isApply) === 1
    await sleep(2500) // long enough for a second preview to come back
    const { phase } = await look()
    await letGo()
    await inPhase('done')
    await sleep(1000)
    const at = await look()
    return result(
      {
        moved,
        dialogStayed: phase === 'applying',
        answered,
        summary: at.summary === 'Updated 5 files.',
        neverEmpty: (await fewest()) === 5
      },
      { phase, at }
    )
  })
  await step(LATE_REPLY, async () => {
    const old = isTracksOf('Later Before')
    await openPreview('Later Before')
    await watchPage()
    holding = (r) => isApply(r) || old(r)
    await realClick(APPLY)
    await until(() => stub.heldCount(isApply) === 1, WAIT)
    await reloadLibrary()
    const late = await until(() => stub.heldCount(old) > 0, RELOAD)
    await stub.releaseHeld(isApply)
    const moved = await showing('Later After', 5)
    await letGo() // the old name's tracks arrive now: there are none
    await sleep(1500)
    const at = await look()
    return result(
      {
        late,
        moved,
        summary: at.summary === 'Updated 5 files.',
        neverEmpty: (await fewest()) === 5
      },
      { at, fewest: await fewest() }
    )
  })
  await step(MERGE, async () => {
    await openPreview('Merge Source')
    await watchPage()
    holding = isApply
    await realClick(APPLY)
    await until(() => stub.heldCount(isApply) === 1, WAIT)
    const since = await reloadLibrary()
    await until(() => sent(since, 'GET /api/v1/tracks') > 0, WAIT)
    await sleep(1000)
    const during = await look()
    await letGo()
    const moved = await showing('Merge Target', 10)
    await sleep(1500)
    const at = await look()
    return result(
      {
        stayed: during.album === 'Merge Source' && during.rows === 5,
        moved,
        summary: at.summary === 'Updated 5 files.',
        neverEmpty: (await fewest()) === 5
      },
      { during, at }
    )
  })

  // ------------------------------------------------------------ MusicBrainz down
  const retry = () =>
    app.call((s) => {
      const b = document.querySelector(s)
      return b && { left: Number(b.dataset.retryIn), off: b.getAttribute('aria-disabled') }
    }, RETRY)
  await step(WAITS, async () => {
    await reset()
    writeFileSync(join(MUSICBRAINZ, 'down'), '')
    const before = asked().length
    const at = await openPreview('Modal Down')
    const refused = asked().length
    const counting = await retry()
    const since = stub.paused.length
    await realClick(RETRY)
    await sleep(1500)
    const quiet = sent(since, `POST ${PREVIEW_PATH}`) === 0
    // The page's clock only: the daemon's own cooldown goes on.
    await app.call(() => {
      const real = Date.now.bind(Date)
      Date.now = () => real() + 120000
      return true
    })
    const open = await until(async () => (await retry())?.off === 'false', WAIT)
    const from = stub.paused.length
    await realClick(RETRY)
    const again = await until(
      async () => sent(from, `POST ${PREVIEW_PATH}`) === 1 && (await retry())?.left > 0,
      WAIT
    )
    return result(
      {
        counting: counting?.left > 0 && counting.off === 'true',
        quiet,
        open,
        again,
        why: at.banner.startsWith('This album wasn’t checked against MusicBrainz.'),
        refused: refused > before,
        cooldown: asked().length === refused
      },
      { at, button: counting }
    )
  })
  await step(STAND_IN, async () => {
    const answered = asked().filter((l) => l.startsWith('0 '))
    const log = readFileSync(join(app.handoff.state_dir, 'logs', 'daemon.log'), 'utf8')
    const blocked = log.split('\n').filter((l) => l.includes('harness blocked'))
    return {
      ok: answered.length > 0 && blocked.length === 0,
      detail: JSON.stringify({ answered: answered.length, blocked: blocked.slice(0, 3) })
    }
  })
})

finish()
