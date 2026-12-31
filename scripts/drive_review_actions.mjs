// KAMP-847: accepting, undoing, skipping, dismissing and batches in Needs
// Review, against the real renderer, a real daemon and real (synthetic) files.
//
// Never run it directly:
//   python -m scripts.harness.examples.kamp847_review_actions --controls
// builds the library and the reviews, starts a harness daemon on 47483 and
// Electron on a scratch profile, and refuses next to a running Kamp. Run alone
// it refuses (exit 3).
//
// Tags are read back from disk by a Python child (kamp847_files.py), never from
// what the page or the API says. Requests go through CDP Fetch so they can be
// counted and held; one accept is answered here with a 503. Every check is
// recorded, as a FAIL if it could not run, and acts on albums of its own.

import { execFile } from 'node:child_process'
import { chmodSync } from 'node:fs'
import { join } from 'node:path'
import { promisify } from 'node:util'
import { withKamp, finish, sleep } from './harness/electron.mjs'
import { createPage, stubFetch } from './harness/page.mjs'
import {
  createReviewPage,
  DETAIL,
  DISMISSED_BTN,
  LIST,
  musicBrainzAsked,
  REVIEWS,
  same,
  VIEW,
  WAIT
} from './harness/reviewPage.mjs'

const [PYTHON, MUSIC] = process.argv.slice(2)
const DIALOG = '[data-review-confirm]'

// Check names: each appears exactly once (tests/test_harness_example_847.py).
const ENTER =
  'Enter sends one accept, the next album has the focus while it is out, and the tags land on disk'
const UNDO =
  'Undo in the toast puts the old tags back on disk and the album back on the list, focused'
const NO_WRITE =
  'undoing an accept that wrote nothing reopens the album and leaves every file byte alone'
const NEXT_RELEASE = "C shows the other release's differences and writes nothing"
const ON_BUTTON = 'Enter on another focused button presses that button and accepts nothing'
const SKIP = 'S moves the album to the end with no request, and Ctrl+Z brings it back'
const DISMISS = 'D dismisses the album and Ctrl+Z lists it again, focused'
const RESTORE = 'a dismissed album comes back with R from the Dismissed filter'
const EDIT = "E opens that album's page in edit mode"
const PARTIAL = 'a locked file keeps the album open and is named, and Retry writes only that file'
const STALE =
  'tags changed behind the screen: the real 409 writes nothing and shows the new differences'
const LIMITED = 'a refused lookup turns Accept off with a countdown, and on again after it'
const CANCEL = 'Enter on a range asks with the count, and Escape files nothing and keeps the range'
const HELD_RANGE = 'a held Enter opens the question and does not answer it'
const DIALOG_KEYS = 'no key reaches the window while the question is open'
const BATCH = 'a yes reads each album again and files all three, with the release the user chose'
const BATCH_UNDO = 'one Ctrl+Z takes the whole batch back, tags and list'
const KEYS_PASS = 'the action keys still reach the window'
const HELD_LIST = 'a held Enter in the list files one album'
const HELD_BUTTON = 'a held Enter on the Accept button files one album'
const NO_MB = 'MusicBrainz was never asked'

const python = async (...args) => {
  const module = ['-m', 'scripts.harness.examples.kamp847_files', ...args]
  return (await promisify(execFile)(PYTHON, module, { timeout: 60000 })).stdout
}
const fileOf = (album, n) => join(MUSIC, album, `0${n}.mp3`)
const files = async (album) => JSON.parse(await python('tags', join(MUSIC, album)))
const tagsOf = (read) => read.map((f) => f.tags)
const releasesOf = (read) => [...new Set(read.map((f) => f.tags.release))]

await withKamp(async (app) => {
  // ------------------------------------------------------------ the stub
  const holding = new Set()
  let limited = '' // the one accept that is answered here
  const stub = await stubFetch(app, {
    urlPattern: `*${REVIEWS}*`,
    hold: ({ method, path }) => holding.has(`${method} ${path}`),
    answer: ({ method, path }) =>
      `${method} ${path}` === limited
        ? {
            status: 503,
            body: { code: 'musicbrainz_unavailable', message: 'stubbed', retry_after: 4 }
          }
        : null
  })
  const release = async () => {
    holding.clear()
    await stub.releaseHeld()
  }
  /** The actions sent since *mark* (for one review, or `<action> <id>` for all). */
  const mark = () => stub.paused.length
  const calls = (since, id = null) =>
    stub.paused
      .slice(since)
      .filter((r) => r.startsWith('POST '))
      .map((r) => r.split('/').slice(-2))
      .filter(([of]) => id === null || of === String(id))
      .map(([of, action]) => (id === null ? `${action} ${of}` : action))
  const accepts = (since) => calls(since).filter((c) => c.startsWith('accept '))

  // ------------------------------------------------------------ helpers
  const page = await createPage(app, {
    targets: [VIEW, DETAIL, DIALOG],
    stubState: () => ({ paused: stub.paused.slice(-20), held: stub.heldCount() })
  })
  const { until, press, giveUp, realClick, text, exists, step } = page
  const view = await createReviewPage(app, page)
  const { listed, idOf, rowSel, itemPath, tab, clickTab, list, isOn, detail, show } = view

  const button = (action) => `${DETAIL} [data-review-action="${action}"]`
  const badge = async () => Number((await tab()).badge ?? 0)
  const said = () => text('[data-review-said]')
  const toast = () =>
    app.call(() => {
      const el = document.querySelector('[data-review-toast]')
      return (
        el && [el.dataset.reviewToast, el.querySelector('.album-rename-toast-text').textContent]
      )
    })
  const rowState = (album) =>
    app.call((s) => document.querySelector(s)?.dataset.reviewRowState ?? null, rowSel(album))
  const isListed = (album) => exists(rowSel(album))
  const settled = () =>
    until(
      async () =>
        !(await exists('[data-review-row-state="queued"], [data-review-row-state="writing"]')),
      20000
    )
  const canAccept = () => exists(`${button('accept')}[aria-disabled="false"]`)
  /** Select *album* and wait until it can be accepted. */
  const open = async (album) => {
    const d = await show(album)
    if (!(await until(canAccept, WAIT))) await giveUp(`${album} never became acceptable`)
    return d
  }
  /** Select the three batch albums. */
  const range = ['Bat 1', 'Bat 2', 'Bat 3']
  const openRange = async () => {
    await open(range[0])
    await press('ArrowDown', { shift: true })
    await press('ArrowDown', { shift: true })
    const { selected } = await list()
    if (!same(selected, range.map(idOf))) await giveUp(`the range is ${JSON.stringify(selected)}`)
  }
  const back = (albums, on) =>
    until(async () => {
      const there = await Promise.all(albums.map(isListed))
      return there.every(Boolean) && (await isOn(on))
    }, WAIT)
  const result = (parts, extra = {}) => ({
    ok: Object.values(parts).every(Boolean),
    detail: JSON.stringify({ ...parts, ...extra })
  })

  // ------------------------------------------------------------ setup
  await view.resize(1600)
  // The reviews were saved behind the renderer's back: reload to count them.
  await app.reload({ afterLoad: page.ready })
  await clickTab()
  if (!(await until(async () => (await list()).state === 'rows', WAIT))) {
    await giveUp('the reviews never appeared')
  }

  // ------------------------------------------------------------ accept and undo
  const before = await files('Enter A')
  let waiting = 0
  await step(ENTER, async () => {
    const id = idOf('Enter A')
    await open('Enter A')
    waiting = await badge()
    const since = mark()
    holding.add(`POST ${REVIEWS}/${id}/accept`)
    await press('Enter')
    const held = await until(() => stub.heldCount() === 1, WAIT)
    const moved = await until(() => isOn('Enter B'), 2000)
    const saving = await rowState('Enter A')
    const untouched = same(tagsOf(await files('Enter A')), tagsOf(before))
    await release()
    await until(async () => !(await isListed('Enter A')), WAIT)
    const fewer = await until(async () => (await badge()) === waiting - 1, WAIT)
    const shown = await toast()
    const now = await files('Enter A')
    const want = before.map((f, i) => ({
      ...f.tags,
      title: i === 1 ? 'Renamed Two' : f.tags.title,
      album: 'Enter A Remastered',
      date: '2011'
    }))
    const written = now.every(
      ({ tags }, i) =>
        same({ ...tags, release: '', recording: '' }, { ...want[i], release: '', recording: '' }) &&
        tags.release !== '' &&
        tags.recording !== ''
    )
    return result(
      {
        held,
        moved,
        untouched,
        written,
        fewer,
        saving: saving === 'writing',
        once: same(calls(since), [`accept ${id}`]),
        undoOffered: shown?.[0] === 'undo' && shown[1].startsWith('Filed.'),
        stillOnNext: await isOn('Enter B')
      },
      { shown, now: tagsOf(now) }
    )
  })
  await step(UNDO, async () => {
    const since = mark()
    await realClick('.album-rename-toast-undo')
    const listedAgain = await back(['Enter A'], 'Enter A')
    await settled()
    const now = await files('Enter A')
    const more = await until(async () => (await badge()) === waiting, WAIT)
    return result(
      {
        sent: same(calls(since), [`undo ${idOf('Enter A')}`]),
        tagsBack: same(tagsOf(now), tagsOf(before)),
        listed: listedAgain,
        more
      },
      { now: tagsOf(now), toast: await toast() }
    )
  })
  await step(NO_WRITE, async () => {
    const id = idOf('Same')
    const was = await files('Same')
    await open('Same')
    const since = mark()
    await press('Enter')
    const left = await until(async () => !(await isListed('Same')), WAIT)
    await press('z', { ctrl: true })
    const again = await back(['Same'], 'Same')
    await settled()
    const now = await files('Same')
    return result(
      {
        left,
        again,
        bytes: same(now, was),
        reopened: same(calls(since, id), ['accept', 'reopen'])
      },
      { calls: calls(since, id), toast: await toast() }
    )
  })

  // ------------------------------------------------------------ the other keys
  await step(NEXT_RELEASE, async () => {
    const was = await files('Choices')
    const first = (await open('Choices')).diff
    const since = mark()
    await press('c')
    const second = [
      ['Label', 'empty', 'Second Label'],
      ['MusicBrainz IDs', 'empty', 'IDs for this release']
    ]
    const changed = await until(async () => same((await detail()).diff, second), WAIT)
    return result(
      {
        changed: changed && !same(first, second),
        // A refresh of the open album asks for the same release again.
        onlyLooked: new Set(calls(since)).size === 1 && calls(since, idOf('Choices'))[0] === 'pick',
        bytes: same(await files('Choices'), was)
      },
      { first, calls: calls(since) }
    )
  })
  await step(ON_BUTTON, async () => {
    await open('Choices')
    const toggle = `${DETAIL} .mb-more__toggle`
    await app.call((s) => (document.querySelector(s).focus(), true), toggle)
    const since = mark()
    await press('Enter')
    const pressed = await until(() => exists(`${toggle}[aria-expanded="true"]`), 2000)
    await sleep(300)
    return result({ pressed, nothing: calls(since).length === 0 }, { calls: calls(since) })
  })
  await step(SKIP, async () => {
    await open('Skipper')
    const since = mark()
    await press('s')
    const last = await until(
      async () =>
        same((await list()).groups.at(-1), ['Skipped (1)', 'Harness – Skipper']) &&
        (await isOn('Dismissed')),
      2000
    )
    await press('z', { ctrl: true })
    const unskipped = await until(
      async () => !(await list()).groups.at(-1)[0].startsWith('Skipped') && (await isOn('Skipper')),
      2000
    )
    return result({ last, unskipped, nothing: calls(since).length === 0 }, { calls: calls(since) })
  })
  await step(DISMISS, async () => {
    const id = idOf('Dismissed')
    await open('Dismissed')
    const was = await badge()
    const since = mark()
    await press('d')
    const left = await until(
      async () => !(await isListed('Dismissed')) && (await badge()) === was - 1,
      WAIT
    )
    const next = await isOn('Editor')
    await press('z', { ctrl: true })
    const again = await back(['Dismissed'], 'Dismissed')
    return result({ left, next, again, sent: same(calls(since, id), ['dismiss', 'restore']) })
  })
  await step(RESTORE, async () => {
    const id = idOf('Dismissed')
    await settled()
    await open('Dismissed')
    const since = mark()
    await realClick(button('dismiss'))
    const left = await until(async () => !(await isListed('Dismissed')), WAIT)
    await realClick(DISMISSED_BTN)
    const filed = await until(() => isListed('Dismissed'), WAIT)
    await realClick(rowSel('Dismissed'))
    await press('r')
    const gone = await until(async () => !(await isListed('Dismissed')), WAIT)
    await realClick(DISMISSED_BTN)
    const again = await until(() => isListed('Dismissed'), WAIT)
    return result({
      left,
      filed,
      gone,
      again,
      sent: same(calls(since, id), ['dismiss', 'restore'])
    })
  })
  await step(EDIT, async () => {
    await open('Editor')
    await press('e')
    const editing = await until(() => exists('.view-pane--active .track-list-view--edit'), WAIT)
    const shown = await text('.view-pane--active .breadcrumb')
    await clickTab()
    const returned = await until(() => exists(VIEW), WAIT)
    return result({ editing, right: !!shown?.includes('Editor'), returned }, { shown })
  })

  // ------------------------------------------------------------ when it goes wrong
  await step(PARTIAL, async () => {
    const id = idOf('Locked')
    const was = await files('Locked')
    await open('Locked')
    chmodSync(fileOf('Locked', 2), 0o444)
    let told
    let halfway
    let parts
    try {
      await press('Enter')
      await until(async () => (await said())?.includes('tracks failed'), WAIT)
      told = await said()
      // Filed with a track missing: the row this check needs has gone.
      if (!told?.includes('1 of 3 tracks failed')) return result({ failed: false }, { told })
      await settled()
      await realClick(rowSel('Locked'))
      const failed = await until(() => exists(`${DETAIL} [data-review-failed="1"]`), WAIT)
      halfway = await files('Locked')
      parts = {
        failed,
        named: (await text(`${DETAIL} [data-review-failed] li`)).startsWith('Track 2: '),
        marked: (await rowState('Locked')) === 'failed',
        retry: (await text(button('accept'))) === 'Retry',
        others: same(
          halfway.map((f, i) => f.sha !== was[i].sha),
          [true, false, true]
        )
      }
    } finally {
      chmodSync(fileOf('Locked', 2), 0o644)
    }
    await until(canAccept, WAIT)
    const since = mark()
    await realClick(button('accept'))
    const left = await until(async () => !(await isListed('Locked')), WAIT)
    const now = await files('Locked')
    return result(
      {
        ...parts,
        left,
        once: same(calls(since), [`accept ${id}`]),
        onlyThatFile: same(
          now.map((f, i) => f.mtime !== halfway[i].mtime),
          [false, true, false]
        ),
        allWritten: releasesOf(now).length === 1 && now[0].tags.release !== ''
      },
      { told, releases: now.map((f) => f.tags.release) }
    )
  })
  await step(STALE, async () => {
    const id = idOf('Stale')
    await open('Stale')
    // The page may not hear of the change: its reads are held from here on.
    holding.add(`GET ${REVIEWS}`)
    holding.add(itemPath('Stale'))
    try {
      await python('title', fileOf('Stale', 1), 'Edited Outside')
      await app.api('/api/v1/library/scan', { method: 'POST' })
      const seen = await until(async () => (await listed('stale')).some((r) => r.id === id), 20000)
      const was = await files('Stale')
      const since = mark()
      await press('Enter')
      const told = await until(
        async () => (await rowState('Stale')) === 'failed' && !(await said())?.startsWith('Filed'),
        WAIT
      )
      const message = await said()
      if (!told) return result({ seen, told }, { message })
      await realClick(rowSel('Stale'))
      const problem = await text(`${DETAIL} [data-review-problem]`)
      const { diff } = await detail()
      return result(
        {
          seen,
          told,
          explained: !!problem,
          bytes: same(await files('Stale'), was),
          once: same(calls(since), [`accept ${id}`]),
          fresh: diff.some((r) => same(r, ['Title · Track 1', 'Edited Outside', 'Stale 1']))
        },
        { message, problem, diff }
      )
    } finally {
      await release()
    }
  })
  await step(LIMITED, async () => {
    const id = idOf('Limited')
    const was = await files('Limited')
    await open('Limited')
    limited = `POST ${REVIEWS}/${id}/accept`
    holding.add(itemPath('Limited')) // a refresh would end the wait early
    try {
      const since = mark()
      await realClick(button('accept'))
      await settled()
      await realClick(rowSel('Limited'))
      const left = async () => {
        const reason = await text(`${DETAIL} #review-accept-reason`)
        return Number(/Try again in (\d+)s/.exec(reason ?? '')?.[1] ?? 0)
      }
      await until(async () => (await left()) > 0, 2000)
      const first = await left()
      const off = await exists(`${button('accept')}[aria-disabled="true"]`)
      await press('Enter') // off means off for the key too
      await sleep(1200)
      const second = await left()
      const on = await until(canAccept, 8000)
      return result(
        {
          off,
          counts: first > second && second > 0,
          on,
          once: same(calls(since), [`accept ${id}`]),
          bytes: same(await files('Limited'), was)
        },
        { first, second }
      )
    } finally {
      limited = ''
      await release()
    }
  })

  // ------------------------------------------------------------ several at once
  await step(CANCEL, async () => {
    await openRange()
    const since = mark()
    await press('Enter')
    const asked = await exists('[data-review-confirm="3"]')
    const title = await text(`${DIALOG} h2`)
    const onCancel = await app.call(() => document.activeElement?.textContent === 'Cancel')
    await press('Escape')
    const closed = !(await exists(DIALOG))
    await sleep(300)
    const l = await list()
    return result(
      {
        asked,
        counted: title === 'Accept 3 albums?',
        onCancel,
        closed,
        kept: same(l.selected, range.map(idOf)) && l.focused === idOf('Bat 3'),
        nothing: calls(since).length === 0
      },
      { title, focused: l.focused }
    )
  })
  await step(HELD_RANGE, async () => {
    await openRange()
    const since = mark()
    await press('Enter', { held: 10 })
    const asking = await exists('[data-review-confirm="3"]')
    const nothing = calls(since).length === 0
    await press('Escape')
    return result({ asking, nothing }, { calls: calls(since) })
  })
  await step(DIALOG_KEYS, async () => {
    await openRange()
    await press('Enter')
    const asking = await exists(DIALOG)
    await page.spyKeys()
    const since = mark()
    const sent = ['j', 's', 'd', 'ArrowRight', 'Escape']
    for (const k of sent) await press(k)
    const spied = await page.spiedKeys()
    const undelivered = sent.filter((k) => !spied.document.includes(k))
    return result(
      { asking, delivered: undelivered.length === 0, quiet: spied.window.length === 0 },
      { undelivered, window: spied.window, calls: calls(since) }
    )
  })
  const batchBefore = await Promise.all(range.map(files))
  await step(BATCH, async () => {
    const ids = range.map(idOf)
    // The user prefers the second release for the middle album.
    await open('Bat 2')
    const first = await app.call(
      (s) => document.querySelector(s)?.dataset.candidate,
      `${DETAIL} .review-candidate[aria-pressed="true"]`
    )
    await press('c')
    await until(async () => (await detail()).diff.some((r) => r[0] === 'Label'), WAIT)
    const choice = await app.call(
      (s) => document.querySelector(s)?.dataset.candidate,
      `${DETAIL} .review-candidate[aria-pressed="true"]`
    )
    await openRange()
    await press('Enter')
    const since = mark()
    await realClick('[data-review-confirm-yes]')
    const filed = await until(async () => (await said())?.startsWith('Filed 3.'), 20000)
    const sent = stub.paused.slice(since)
    const read = ids.every((id) => {
      const accept = sent.indexOf(`POST ${REVIEWS}/${id}/accept`)
      const get = sent.indexOf(`GET ${REVIEWS}/${id}`)
      return get >= 0 && get < accept
    })
    const now = await Promise.all(range.map(files))
    const releases = now.map(releasesOf)
    return result(
      {
        filed,
        chosen: !!choice && choice !== first && same(releases[1], [choice]),
        inOrder: same(
          accepts(since),
          ids.map((id) => `accept ${id}`)
        ),
        read,
        written: releases.every((r) => r.length === 1 && r[0] !== ''),
        gone: !(await Promise.all(range.map(isListed))).some(Boolean)
      },
      { releases, choice, said: await said(), toast: await toast() }
    )
  })
  await step(BATCH_UNDO, async () => {
    await app.call((s) => (document.querySelector(s).focus(), true), VIEW)
    const since = mark()
    await press('z', { ctrl: true })
    await until(async () => (await said())?.startsWith('Undone'), 20000)
    const again = await back(range, 'Bat 1')
    const now = await Promise.all(range.map(files))
    return result(
      {
        sent: same(
          calls(since),
          range.map((a) => `undo ${idOf(a)}`)
        ),
        tagsBack: same(now.map(tagsOf), batchBefore.map(tagsOf)),
        listed: again
      },
      { said: await said(), calls: calls(since) }
    )
  })

  // ------------------------------------------------------------ keys
  await step(KEYS_PASS, async () => {
    await open('Keys')
    await page.spyKeys()
    const sent = [
      ['c'],
      ['s'],
      ['z', { ctrl: true }],
      ['ArrowDown', { shift: true }],
      ['Escape'],
      ['k'], // back from the row the range reached
      ['ArrowRight'],
      ['Enter']
    ]
    for (const [k, how] of sent) await press(k, how)
    const spied = await page.spiedKeys()
    const names = sent.map(([k]) => k)
    const missing = names.filter((k) => !spied.window.includes(k))
    const undelivered = names.filter((k) => !spied.document.includes(k))
    await settled()
    return result(
      { delivered: undelivered.length === 0, passed: missing.length === 0 },
      { missing, undelivered }
    )
  })
  // Last, because without the guard they file whatever comes next.
  await step(HELD_LIST, async () => {
    await open('Hold 1')
    const since = mark()
    await press('Enter', { held: 12, every: 100 })
    await settled()
    await sleep(300)
    const sent = accepts(since)
    return result(
      { one: same(sent, [`accept ${idOf('Hold 1')}`]), next: await isOn('Hold 2') },
      { tooMany: sent.length > 1, sent }
    )
  })
  await step(HELD_BUTTON, async () => {
    await open('Hold 3')
    await realClick(button('accept'))
    const moved = await until(
      async () => (await detail()).id === idOf('Hold 4') && (await canAccept()),
      WAIT
    )
    const onButton = await app.call(() => document.activeElement?.dataset.reviewAction)
    const since = mark()
    await press('Enter', { held: 12, every: 100 })
    await settled()
    await sleep(300)
    const sent = accepts(since).filter((c) => c !== `accept ${idOf('Hold 3')}`)
    return result(
      {
        moved,
        onButton: onButton === 'accept',
        one: same(sent, [`accept ${idOf('Hold 4')}`]),
        next: await isListed('Hold 5')
      },
      { sent }
    )
  })
  await step(NO_MB, async () => {
    const { lines, asked } = musicBrainzAsked(app)
    return result(
      { logged: lines > 1, quiet: asked.length === 0 },
      { lines, asked: asked.slice(0, 3) }
    )
  })
  if (await exists(LIST)) await release()
})
finish()
