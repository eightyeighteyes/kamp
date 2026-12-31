// KAMP-846: the Needs Review view against the real renderer and a real daemon,
// over CDP.
//
// Never run it directly:
//   python -m scripts.harness.examples.kamp846_needs_review --controls
// builds the synthetic library, saves the synthetic reviews, starts a harness
// daemon on 47483 and Electron on a scratch profile, and refuses next to a
// running Kamp. Run alone it refuses (exit 3).
//
// Review requests go through CDP Fetch: most reach the daemon, some are held to
// see the view while they are out, and a pick that would ask MusicBrainz is
// answered here. Assertions read the DOM and the daemon API only. Every check
// is recorded, as a FAIL if it could not run: a control pins the full list
// (scripts/harness/examples/kamp846_needs_review.py).

import { existsSync, readFileSync } from 'node:fs'
import { join } from 'node:path'
import { withKamp, finish, sleep } from './harness/electron.mjs'
import { createPage, stubFetch } from './harness/page.mjs'

const REVIEWS = '/api/v1/reviews'
const VIEW = '.view-pane--active .review-view'
const LIST = `${VIEW} .review-list`
const DETAIL = `${VIEW} .review-detail`
const DISMISSED_BTN = `${LIST} .mb-filter__btn`
const WAIT = 6000

// Check names: each appears exactly once (tests/test_harness_example_846.py).
const ORDER = 'Needs Review sits right after Library'
const BADGE = "the tab's badge and accessible name say 5 are waiting"
const NO_BLOCK =
  "while one album's details are held, the list is shown and another album loads"
const FOCUS = "opening the view focuses the first row, the list's only tab stop"
const ROWS = 'rows are grouped by reason, most severe first, with their match and reasons'
const DIFFERS = 'each row says how many fields differ'
const MOVE = 'J, K, Down and Up move the selection and the focus, with one tab stop'
const DETAIL_ROWS =
  'the detail lists the 4 differing fields and names the one track whose title differs'
const MATCHING = 'the 4 agreeing fields are behind a toggle'
const SWITCH = 'choosing the second release shows its own 2 differences'
const PICK_STAYS = 'a chosen release stays chosen when the library changes'
const APPLIED = 'an album Kamp already fixed shows what Kamp changed, on which track'
const OFFLINE = 'a refused lookup keeps the details, lists local reasons only and counts down'
const RETRY = 'Try again asks again after the wait and shows the release'
const DISMISSED = 'the Dismissed filter shows only the dismissed album'
const RECLICK = 'clicking the current tab returns to the open list and closes the drawer'
const SEARCH = 'clicking the tab clears a search that covers the view'
const DRAWER = 'narrow: a row opens the drawer, Escape closes it and returns focus to the row'
const KEYS_PASS = "the view's keys and the transport keys all reach the window"
const PERSIST = 'the view and its badge are back after a reload'
const REMOVE = 'an album dismissed elsewhere leaves the list, and the next one takes over'
const EMPTY = 'with everything dismissed the view says so and the badge is gone'
const NO_MB = 'MusicBrainz was never asked'

const same = (a, b) => JSON.stringify(a) === JSON.stringify(b)

await withKamp(async (app) => {
  const listed = async (status) => {
    const { body } = await app.api(`${REVIEWS}?status=${status}`)
    return body.groups.flatMap((g) => g.items)
  }

  // ------------------------------------------------------------ the stub
  const holding = new Set()
  // Picks of a release no review stores: answered here, never by the daemon.
  const lookups = []
  let runnerUp = null // { id, mbid, item }
  const stub = await stubFetch(app, {
    urlPattern: `*${REVIEWS}/*`,
    hold: ({ method, path }) => holding.has(`${method} ${path}`),
    answer: ({ method, path, request }) => {
      if (method !== 'POST' || !path.endsWith('/pick')) return null
      const mbid = JSON.parse(request.postData).release_mbid
      if (mbid !== runnerUp?.mbid) return null
      lookups.push(mbid)
      const { item } = runnerUp
      if (lookups.length === 1) {
        // What the API answers in a cooldown: local reasons, no release.
        const refused = {
          ...item,
          reasons: [],
          selected_mbid: '',
          differing_fields: 0,
          proposal: { ...item.proposal, release_mbid: '', empty: true, tracks: [] },
          musicbrainz: { available: false, retry_after: 3 }
        }
        return {
          status: 503,
          body: {
            code: 'musicbrainz_unavailable',
            message: 'stubbed',
            retry_after: 3,
            item: refused
          }
        }
      }
      return {
        status: 200,
        body: {
          ...item,
          selected_mbid: mbid,
          candidates: item.candidates.map((c) =>
            c.mbid === mbid ? { ...c, title: 'Twins (Reissue)' } : c
          )
        }
      }
    }
  })
  const picksOf = (id) => stub.paused.filter((r) => r === `POST ${REVIEWS}/${id}/pick`).length

  const page = await createPage(app, {
    targets: [VIEW, DETAIL],
    stubState: () => ({ paused: stub.paused, held: stub.heldCount(), lookups })
  })
  const { until, press, giveUp, realClick, text, exists, step } = page

  // ------------------------------------------------------------ helpers
  const resize = (width) =>
    app.send('Emulation.setDeviceMetricsOverride', {
      width,
      height: 900,
      deviceScaleFactor: 1,
      mobile: false
    })
  const open = await listed('open')
  const dismissed = await listed('dismissed')
  const idOf = (album) => {
    const row = [...open, ...dismissed].find((r) => r.album === album)
    if (!row) throw new Error(`no review of ${album}`)
    return row.id
  }
  const rowSel = (album) => `${LIST} [data-review-id="${idOf(album)}"]`
  const itemPath = (album) => `GET ${REVIEWS}/${idOf(album)}`

  const tabs = () =>
    app.call(() =>
      [...document.querySelectorAll('.view-tabs__group--left button')].map((b, i) => ({
        // The badge is a child: the title is the button's own text.
        title: b.firstChild.textContent,
        badge: b.querySelector('.view-tab__badge')?.textContent ?? null,
        label: b.getAttribute('aria-label'),
        nth: i + 1
      }))
    )
  const tab = async () => (await tabs()).find((t) => t.title === 'Needs Review')
  const clickTab = async () =>
    realClick(`.view-tabs__group--left button:nth-of-type(${(await tab()).nth})`)

  const list = () =>
    app.call((root) => {
      const t = (el, sel) => el.querySelector(sel)?.textContent.trim() ?? null
      const options = [...document.querySelectorAll(`${root} [role="option"]`)]
      return {
        state: document.querySelector(root)?.dataset.reviewState ?? null,
        groups: [...document.querySelectorAll(`${root} [role="group"]`)].map((g) => [
          t(g, '.review-group__label'),
          ...[...g.querySelectorAll('[role="option"]')].map((o) => t(o, '.review-row__name'))
        ]),
        rows: options.map((o) => ({
          percent: t(o, '.review-row__percent'),
          chips: [...o.querySelectorAll('.mb-reason-chip')].map((c) => c.textContent.trim()),
          differ: t(o, '.review-row__differ')
        })),
        selected: options
          .filter((o) => o.getAttribute('aria-selected') === 'true')
          .map((o) => Number(o.dataset.reviewId)),
        tabStops: options.filter((o) => o.tabIndex === 0).map((o) => Number(o.dataset.reviewId)),
        focused: Number(document.activeElement?.dataset?.reviewId ?? 0)
      }
    }, LIST)
  /** Selected, focused and the only tab stop. */
  const isOn = async (album) => {
    const id = idOf(album)
    const l = await list()
    return same([l.selected, l.tabStops, l.focused], [[id], [id], id])
  }

  const detail = () =>
    app.call((root) => {
      const el = document.querySelector(root)
      const rows = (sel) =>
        [...(el?.querySelectorAll(`${sel} [data-row]`) ?? [])].map((r) =>
          ['label', 'local', 'mb'].map(
            (part) => r.querySelector(`.mb-cmp-row__${part}`)?.textContent.trim() ?? null
          )
        )
      const limited = el?.querySelector('[data-review-limited] button')
      return {
        id: Number(el?.dataset.reviewDetail ?? 0),
        shown: !!el && el.getClientRects().length > 0,
        diff: rows('[data-review-diff]'),
        applied: rows('[data-review-applied]'),
        reasons: [...(el?.querySelectorAll('.review-reasons .mb-reason-chip') ?? [])].map((c) =>
          c.textContent.trim()
        ),
        viewed: [...(el?.querySelectorAll('.review-candidate[aria-pressed="true"]') ?? [])].map(
          (c) => c.querySelector('.review-candidate__title').textContent
        ),
        asking: !!el?.querySelector('.review-candidate[aria-busy="true"]'),
        limited: limited
          ? { left: Number(limited.dataset.retryIn), disabled: limited.disabled }
          : null
      }
    }, DETAIL)
  /** Select *album* and wait for its details. */
  const show = async (album) => {
    await realClick(rowSel(album))
    const loaded = `${DETAIL}[data-review-detail="${idOf(album)}"] [data-review-diff]`
    if (!(await until(() => exists(loaded), WAIT))) await giveUp(`${album} never loaded`)
    return detail()
  }
  const pickCard = (n) => realClick(`${DETAIL} .review-candidate:nth-child(${n})`)
  const dismiss = async (id, action = 'dismiss') => {
    const r = await app.api(`${REVIEWS}/${id}/${action}`, { method: 'POST' })
    if (r.status !== 200) throw new Error(`${action} answered ${r.status}`)
  }

  // ------------------------------------------------------------ setup
  await resize(1600)
  // The reviews were saved behind the renderer's back: reload to count them.
  await app.reload({ afterLoad: page.ready })

  await step(ORDER, async () => {
    const titles = (await tabs()).map((t) => t.title)
    const at = titles.indexOf('Library')
    return { ok: at >= 0 && titles[at + 1] === 'Needs Review', detail: titles.join(' | ') }
  })
  await step(BADGE, async () => {
    await until(async () => (await tab()).badge === '5', WAIT)
    const t = await tab()
    return { ok: t.badge === '5' && t.label === 'Needs Review, 5 waiting', detail: JSON.stringify(t) }
  })

  // ------------------------------------------------------------ opening
  // The first album's details are held from the start, so nothing the list
  // shows can have waited for them.
  let opened = null
  await step(NO_BLOCK, async () => {
    holding.add(itemPath('Silent'))
    await clickTab()
    await until(async () => stub.heldCount() === 1 && (await list()).state === 'rows', WAIT)
    opened = await list()
    const held = { count: stub.heldCount(), state: opened.state, detail: await detail() }
    await press('j')
    const other = await until(async () => (await detail()).diff.length > 0, WAIT)
    const moved = await detail()
    // The late reply is another album's: it may not take the pane over.
    holding.clear()
    await stub.releaseHeld()
    await sleep(400)
    const after = await detail()
    return {
      ok:
        held.count === 1 &&
        held.state === 'rows' &&
        held.detail.id === idOf('Silent') &&
        held.detail.diff.length === 0 &&
        other &&
        moved.id === idOf('Low A') &&
        same(after, moved),
      detail: JSON.stringify({ held, moved: moved.id, rows: moved.diff.length, after: after.id })
    }
  })
  if (!opened) {
    // The step gave up before it opened the view (no reviews): open it now.
    holding.clear()
    await clickTab()
    await until(async () => (await list()).state === 'empty', WAIT)
  }
  await step(FOCUS, async () => {
    const id = idOf('Silent')
    const l = opened
    return {
      ok: same([l.selected, l.tabStops, l.focused], [[id], [id], id]),
      detail: JSON.stringify({ id, ...l, groups: undefined, rows: undefined })
    }
  })

  // ------------------------------------------------------------ the list
  const expectedGroups = [
    ['No match found (1)', 'Harness – Silent'],
    ['Low-confidence match (2)', 'Harness – Low A', 'Harness – Low B'],
    ['Several close matches (1)', 'Harness – Twins'],
    ['Tracks disagree on year (1)', 'Harness – Years']
  ]
  await step(ROWS, async () => {
    const l = await list()
    const rows = l.rows.map((r) => [r.percent, ...r.chips])
    return {
      ok:
        same(l.groups, expectedGroups) &&
        same(rows, [
          ['–', 'No match found'],
          ['52%', 'Low-confidence match'],
          // Three reasons, stored with this one last: a row shows the top two.
          ['71%', 'Low-confidence match', 'Several close matches'],
          ['88%', 'Several close matches'],
          ['97%', 'Tracks disagree on year']
        ]),
      detail: JSON.stringify({ groups: l.groups, rows })
    }
  })
  await step(DIFFERS, async () => {
    const got = (await list()).rows.map((r) => r.differ)
    const want = [
      'No fields differ',
      '4 fields differ',
      '2 fields differ',
      '2 fields differ',
      'No fields differ'
    ]
    return { ok: same(got, want), detail: JSON.stringify(got) }
  })
  await step(MOVE, async () => {
    await realClick(rowSel('Silent'))
    const trail = []
    for (const [key, album] of [
      ['j', 'Low A'],
      ['ArrowDown', 'Low B'],
      ['k', 'Low A'],
      ['ArrowUp', 'Silent'],
      ['k', 'Silent'] // the top is the end, not a wrap
    ]) {
      await press(key)
      trail.push([key, album, await until(() => isOn(album), 2000)])
    }
    return { ok: trail.every((t) => t[2]), detail: JSON.stringify(trail) }
  })

  // ------------------------------------------------------------ the detail
  await step(DETAIL_ROWS, async () => {
    const { diff } = await show('Low A')
    return {
      ok: same(diff, [
        ['Album', 'Low A', 'Low A Remastered'],
        ['Date', '2024', '2011'],
        ['Title · Track 2', 'Low A 2', 'Renamed Two'],
        ['MusicBrainz IDs', 'empty', 'IDs for this release']
      ]),
      detail: JSON.stringify(diff)
    }
  })
  await step(MATCHING, async () => {
    const toggle = `${DETAIL} .mb-more__toggle`
    const label = await text(toggle)
    const before = await exists(`${DETAIL} .review-matching`)
    await realClick(toggle)
    await until(() => exists(`${DETAIL} .review-matching`), 2000)
    const fields = await app.call(
      (s) =>
        [...document.querySelectorAll(`${s} dt`)].map((dt) => [
          dt.textContent,
          dt.nextElementSibling.textContent
        ]),
      `${DETAIL} .review-matching`
    )
    return {
      ok:
        label.endsWith('4 fields match') &&
        !before &&
        same(fields, [
          ['Album artist', 'Harness'],
          ['Disc number', '1'],
          ['Track number', 'varies by track'],
          ['Artist', 'Harness']
        ]),
      detail: JSON.stringify({ label, before, fields })
    }
  })
  const secondDiff = [
    ['Label', 'empty', 'Second Label'],
    ['MusicBrainz IDs', 'empty', 'IDs for this release']
  ]
  await step(SWITCH, async () => {
    const first = (await show('Low A')).viewed
    await pickCard(2)
    await until(async () => same((await detail()).diff, secondDiff), WAIT)
    const d = await detail()
    return {
      ok: same(first, ['Low A Remastered']) && same(d.viewed, ['Low A']) && same(d.diff, secondDiff),
      detail: JSON.stringify({ first, viewed: d.viewed, diff: d.diff })
    }
  })
  await step(PICK_STAYS, async () => {
    const id = idOf('Low A')
    const before = picksOf(id)
    // Another album's review changes and changes back: library.changed, with
    // nothing different about this one.
    await dismiss(idOf('Old'), 'restore')
    await dismiss(idOf('Old'))
    // The refresh must really have run, or "it stayed" proves nothing.
    const refreshed = await until(() => picksOf(id) > before, WAIT)
    await sleep(500)
    const d = await detail()
    return {
      ok: refreshed && d.id === id && same(d.viewed, ['Low A']) && same(d.diff, secondDiff),
      detail: JSON.stringify({ refreshed, viewed: d.viewed, diff: d.diff })
    }
  })
  await step(APPLIED, async () => {
    const d = await show('Years')
    const heading = await text(`${DETAIL} [data-review-diff] h3`)
    return {
      ok:
        same(d.applied, [['Date · Track 2', '2023', '2024']]) &&
        d.diff.length === 0 &&
        heading === 'No fields differ',
      detail: JSON.stringify({ applied: d.applied, diff: d.diff, heading })
    }
  })

  // ------------------------------------------------------------ MusicBrainz limited
  await step(OFFLINE, async () => {
    const id = idOf('Twins')
    const item = (await app.api(`${REVIEWS}/${id}`)).body
    runnerUp = { id, item, mbid: item.candidates.find((c) => !c.stored).mbid }
    const before = await show('Twins')
    const pick = `POST ${REVIEWS}/${id}/pick`
    holding.add(pick)
    await pickCard(2)
    await until(() => stub.heldCount() === 1, WAIT)
    const asking = (await detail()).asking
    holding.delete(pick)
    await stub.releaseHeld()
    await until(async () => (await detail()).limited !== null, WAIT)
    const refused = await detail()
    await sleep(1200)
    const later = (await detail()).limited
    return {
      ok:
        asking &&
        before.diff.length === 2 &&
        same(before.reasons, ['Several close matches']) &&
        same(refused.diff, before.diff) &&
        same(refused.viewed, before.viewed) &&
        same(refused.reasons, []) &&
        refused.limited?.disabled === true &&
        refused.limited.left > 0 &&
        later !== null &&
        later.left < refused.limited.left,
      detail: JSON.stringify({ asking, before, refused, later })
    }
  })
  await step(RETRY, async () => {
    const button = `${DETAIL} [data-review-limited] button`
    const asked = lookups.length
    const unlocked = await until(async () => (await detail()).limited?.disabled === false, 8000)
    await realClick(button)
    await until(async () => (await detail()).limited === null, WAIT)
    const d = await detail()
    return {
      ok:
        unlocked &&
        asked === 1 &&
        lookups.length === 2 &&
        d.limited === null &&
        same(d.viewed, ['Twins (Reissue)']),
      detail: JSON.stringify({ unlocked, asked, lookups: lookups.length, ...d })
    }
  })

  // ------------------------------------------------------------ filter and navigation
  const filterOn = () =>
    app.call((s) => document.querySelector(s)?.getAttribute('aria-pressed') === 'true', DISMISSED_BTN)
  const drawerOpen = () => exists(`${VIEW} [data-detail-open="true"]`)
  await step(DISMISSED, async () => {
    await realClick(DISMISSED_BTN)
    const want = [['No match found (1)', 'Harness – Old']]
    await until(async () => same((await list()).groups, want), WAIT)
    const { groups } = await list()
    const { badge } = await tab()
    // The badge counts what is waiting, whatever the list is showing.
    return {
      ok: same(groups, want) && badge === '5' && (await filterOn()),
      detail: JSON.stringify({ groups, badge })
    }
  })
  await step(RECLICK, async () => {
    await realClick(rowSel('Old'))
    const before = { filter: await filterOn(), drawer: await drawerOpen() }
    await clickTab()
    await until(async () => same((await list()).groups, expectedGroups), WAIT)
    const after = { filter: await filterOn(), drawer: await drawerOpen() }
    const { groups } = await list()
    return {
      ok:
        same(before, { filter: true, drawer: true }) &&
        same(after, { filter: false, drawer: false }) &&
        same(groups, expectedGroups),
      detail: JSON.stringify({ before, after, groups: groups.length })
    }
  })
  await step(SEARCH, async () => {
    await realClick('.search-input')
    await app.send('Input.insertText', { text: 'Low' })
    const covered = await until(
      async () => (await exists('.search-view')) && !(await exists(VIEW)),
      WAIT
    )
    await clickTab()
    const back = await until(
      async () => (await exists(VIEW)) && !(await exists('.search-view')),
      WAIT
    )
    const query = await app.call(() => document.querySelector('.search-input').value)
    return { ok: covered && back && query === '', detail: JSON.stringify({ covered, back, query }) }
  })
  await step(DRAWER, async () => {
    await resize(800) // the window's minimum width
    try {
      await until(async () => !(await detail()).shown, 2000)
      const before = (await detail()).shown
      await realClick(rowSel('Low B'))
      const opens = await until(async () => (await detail()).shown, 2000)
      // Read the details, then leave them: focus was inside the drawer.
      await app.call((s) => (document.querySelector(s).focus(), true), DETAIL)
      const inside = await app.call(
        (s) => document.activeElement === document.querySelector(s),
        DETAIL
      )
      await press('Escape')
      const closes = await until(async () => !(await detail()).shown, 2000)
      const onRow = await isOn('Low B')
      return {
        ok: !before && opens && inside && closes && onRow,
        detail: JSON.stringify({ before, opens, inside, closes, onRow })
      }
    } finally {
      await resize(1600)
    }
  })
  await step(KEYS_PASS, async () => {
    await realClick(rowSel('Low A'))
    await page.spyKeys()
    const sent = ['j', 'k', 'ArrowDown', 'ArrowUp', 'ArrowRight', 'ArrowLeft', ' ', 'Escape']
    for (const k of sent) await press(k)
    const spied = await page.spiedKeys()
    // The document spy proves delivery, so a missing key was stopped.
    const undelivered = sent.filter((k) => !spied.document.includes(k))
    const missing = sent.filter((k) => !spied.window.includes(k))
    return {
      ok: undelivered.length === 0 && missing.length === 0,
      detail: `missing=${JSON.stringify(missing)} undelivered=${JSON.stringify(undelivered)}`
    }
  })
  await step(PERSIST, async () => {
    const { body } = await app.api(`${REVIEWS}/count`)
    const badge = body.open > 0 ? String(body.open) : null
    await app.reload({ afterLoad: page.ready })
    const back = await until(async () => (await exists(VIEW)) && (await tab()).badge === badge, WAIT)
    return { ok: back, detail: JSON.stringify({ back, badge: (await tab()).badge, want: badge }) }
  })

  // ------------------------------------------------------------ changes from outside
  await step(REMOVE, async () => {
    await realClick(rowSel('Low A'))
    const before = await isOn('Low A')
    await dismiss(idOf('Low A'))
    await until(async () => (await tab()).badge === '4' && (await isOn('Low B')), WAIT)
    const { badge } = await tab()
    const l = await list()
    const gone = !(await exists(rowSel('Low A')))
    // The focused row left the page: the next one has the focus, or J is dead.
    const next = await isOn('Low B')
    return {
      ok: before && badge === '4' && gone && next,
      detail: JSON.stringify({ before, badge, gone, next, selected: l.selected, focused: l.focused })
    }
  })
  await step(EMPTY, async () => {
    for (const r of await listed('open')) await dismiss(r.id)
    await until(async () => (await list()).state === 'empty' && !(await tab()).badge, WAIT)
    const { badge, label } = await tab()
    const title = await text(`${LIST} .review-empty__title`)
    const checked = await text(`${LIST} .review-empty__text`)
    return {
      ok:
        title === 'Nothing to review' &&
        /^Last checked .*\d/.test(checked ?? '') &&
        badge === null &&
        label === null &&
        !(await exists(DETAIL)),
      detail: JSON.stringify({ title, checked, badge, label })
    }
  })
  await step(NO_MB, async () => {
    const log = join(app.handoff.state_dir, 'logs', 'daemon.log')
    const lines = existsSync(log) ? readFileSync(log, 'utf8').split('\n') : []
    const asked = lines.filter((l) => /MusicBrainz (release fetch|request|did not answer)/.test(l))
    return {
      ok: lines.length > 1 && asked.length === 0,
      detail: `log lines=${lines.length} asked=${JSON.stringify(asked.slice(0, 3))}`
    }
  })
})
finish()
