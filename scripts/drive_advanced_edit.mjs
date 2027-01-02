// KAMP-849: the advanced edit grid, against the real renderer, a real daemon and
// real (synthetic) files.
//
// Never run it directly:
//   python -m scripts.harness.examples.kamp849_advanced_edit --controls
// builds the albums, starts a harness daemon on 47483 and Electron on a scratch
// profile, and refuses next to a running Kamp. Run alone it refuses (exit 3).
//
// Requests go through CDP Fetch so they can be read and counted; the daemon
// answers every one, and the failing row fails because its file really changed.
// Every check is recorded, as a FAIL if it could not run, and starts from a
// reloaded page, so nothing staged by one is there for the next.

import { execFile } from 'node:child_process'
import { utimesSync } from 'node:fs'
import { join } from 'node:path'
import { promisify } from 'node:util'
import { createAlbumPage, PANE } from './harness/albumPage.mjs'
import { withKamp, finish, sleep } from './harness/electron.mjs'
import { createPage, stubFetch } from './harness/page.mjs'
import { same, WAIT } from './harness/reviewPage.mjs'

const [PYTHON, MUSIC] = process.argv.slice(2)
const GRID = `${PANE} .adv-edit`
const ASK = '[data-confirm="advanced-leave"]'
const QUICK_INPUT = `${PANE} .track-row-title--input`
const BATCH = '/api/v1/tracks/batch-tags'
/** A rescan, its 300 ms of quiet and a reload. */
const RELOAD = 20000

// Check names: each is written exactly once.
const MODES =
  'Advanced puts the grid in place of the rows, and Quick edit is off only while edits are pending'
const STAGE =
  'a typed cell is marked and counted, typing the old value back is no change, and nothing is sent'
const RING = 'Tab and Enter go to the next cell and the row below, and Tab leaves after the last'
const REVERT = 'Escape and the reset arrow each put one cell back, and the grid stays open'
const UNDO = 'Ctrl+Z and Ctrl+Shift+Z step through staged edits, and leave half-typed text alone'
const SET_ALL =
  'Set for all stages nothing until its button, then takes a mixed column to one value'
const AUTO =
  'Auto-number previews 1 to 4 in file order; Cancel stages nothing and Apply is one undo step'
const VALIDATE =
  'a number past its total, a total below its number and a word each say why, and Save sends nothing'
const SAVE_FAILS =
  'one request has exactly the changed fields; the row whose file changed stays pending and says so'
const RETRY = 'the second Save sends that row alone, and it is written'
const PERSIST = 'disc and track numbers are in the files, and still there after a rescan'
const EARLY = 'library.changed before the answer does not clear the draft'
const LEAVE =
  'Escape, Cancel and the breadcrumb ask; keeping keeps the edits, another tab does not ask, Discard leaves'
const QUICK = 'quick edit still saves a title, and its Tab goes title, artist, next title'
const GROUPS =
  'column groups show and hide, every column has Set for all, and the choice survives a reload'
const STORAGE =
  'a junk or unreadable stored choice still opens the grid, and a failing write still toggles'
const LAYOUT =
  'with every group on, no cell the focus moves to stops under the header or the row headings'
const MBID =
  'an ID ignores typing until its pencil or F2, and copy hands over the whole value, locked rows too'
const HIDDEN =
  'a bad date in a hidden column is said in the row heading, counted on its toggle, and blocks Save'
const DETAIL_SAVE =
  'totals, the original date and an ID are saved as exactly those fields, and the files keep their release date'
const FLAGS =
  'compilation toggles and shows mixed, and Set for all on it and on Composer saves a boolean and a list'
const FOCUS = 'a mouse click then a key shows no focus ring on a grid button; Tab does'
const KEYS = 'no arrow or Space from a grid button reaches the window, and Space presses the button'

const GROUPS_KEY = 'kamp:advanced-groups'
const ALL_GROUPS = ['numbering', 'dates', 'identity', 'flags', 'sort', 'classical']
const NUMBERING = ['disc_number', 'disc_total', 'track_number', 'track_total']
const DEFAULT_COLUMNS = [...NUMBERING, 'title', 'artist']
/** The Detail Album's IDs, as the fixture writes them. */
const RELEASE_ID = '11111111-1111-4111-8111-111111111111'
const OTHER_ID = '44444444-4444-4444-8444-444444444444'
const GROUP_ID = '33333333-3333-4333-8333-333333333333'

const disk = async (album) => {
  const module = ['-m', 'scripts.harness.examples.kamp847_files', 'tags', join(MUSIC, album)]
  return JSON.parse((await promisify(execFile)(PYTHON, module, { timeout: 60000 })).stdout)
}

await withKamp(async (app) => {
  // ------------------------------------------------------------ the requests
  const sent = []
  const isBatch = ({ method, path }) => method === 'POST' && path === BATCH
  let holdingReply = () => false
  /** The track whose row is answered as having no file, so it is locked. */
  let missing = null
  const stub = await stubFetch(app, {
    urlPattern: '*/api/v1/*',
    holdReply: (r) => holdingReply(r),
    answer: async ({ method, path, request }) => {
      sent.push({ method, path, url: request.url, body: request.postData ?? null })
      const url = new URL(request.url)
      if (missing === null || method !== 'GET' || path !== '/api/v1/tracks') return null
      if (!url.searchParams.has('versions')) return null
      const { status, body } = await app.api(`${path}${url.search}`)
      return {
        status,
        body: body.map((t) => (t.id === missing ? { ...t, file_version: null } : t))
      }
    }
  })
  const writes = (since) => sent.slice(since).filter((r) => r.method !== 'GET')
  /** The batches since *since*: per request, its tracks' ids and fields. */
  const batches = (since) =>
    sent
      .slice(since)
      .filter(isBatch)
      .map((r) => JSON.parse(r.body).tracks.map((t) => [t.track_id, t.fields]))
  const reads = (since) =>
    sent.slice(since).filter((r) => r.path === '/api/v1/tracks' && /versions=true/.test(r.url))

  // ------------------------------------------------------------ helpers
  const page = await createPage(app, {
    targets: [GRID, ASK],
    stubState: () => ({ sent: sent.slice(-12).map((r) => r.path), held: stub.heldCount() })
  })
  const { until, press, typeOver, giveUp, realClick, exists, step } = page
  const { clickText, clickTab, openAlbum, clickEdit } = createAlbumPage(app, page)
  const stored = await app.storage.snapshot(['kamp:meta-expanded', GROUPS_KEY])

  /** What the grid shows; rows by title, as read before any edit. */
  const look = () =>
    app.call((root) => {
      const el = document.querySelector(root)
      if (!el) return { phase: null }
      const save = el.querySelector('[data-adv="save"]')
      const artists = el.querySelector('[data-all="artist"]')
      return {
        phase: el.dataset.advanced,
        count: el.querySelector('[data-adv-count]').textContent,
        banner: el.querySelector('[data-adv-banner]').textContent,
        canSave: save.getAttribute('aria-disabled') === 'false',
        artists: [artists.value, artists.placeholder],
        rows: [...el.querySelectorAll('tr[data-track]')].map((tr) => ({
          id: Number(tr.dataset.track),
          values: Object.fromEntries(
            [...tr.querySelectorAll('input')].map((i) => [i.dataset.field, i.value])
          ),
          changed: [...tr.querySelectorAll('.adv-cell--changed input')].map((i) => i.dataset.field),
          preview: tr.querySelectorAll('.adv-cell--preview').length,
          problems: [...tr.querySelectorAll('td .adv-cell__problem')].map((p) => p.textContent),
          failed: tr.querySelector('[data-row-error]')?.textContent ?? null
        }))
      }
    }, GRID)
  const changed = (at) => at.rows.map((r) => r.changed)
  const column = (at, field) => at.rows.map((r) => r.values[field])

  /** A reloaded page on *album*, with what quick edit opened closed again. */
  const fresh = async (album) => {
    holdingReply = () => false
    missing = null
    await stub.releaseHeld()
    await app.storage.restore(stored)
    await app.reload({ afterLoad: page.ready })
    await openAlbum(album)
  }
  const openGrid = async (album) => {
    await fresh(album)
    await clickEdit('Advanced')
    if (!(await until(async () => (await look()).phase === 'ready', WAIT))) {
      await giveUp(`${album} never opened in the grid`)
    }
    return (await look()).rows.map((r) => r.id)
  }
  const cell = (id, field) => `${GRID} tr[data-track="${id}"] [data-field="${field}"]`
  const blur = () => app.call(() => (document.activeElement.blur(), true))
  /** Type over a cell and leave it, by no key, so a broken key can't matter. */
  const edit = async (id, field, text) => {
    await realClick(cell(id, field))
    await typeOver(text)
    await blur()
    await sleep(50)
  }
  const focus = (selector) => app.call((s) => (document.querySelector(s).focus(), true), selector)
  /** Where the focus is: "<row>:<field>", or what the button is. */
  const focused = () =>
    app.call((root) => {
      const el = document.activeElement
      const tr = el.closest('tr[data-track]')
      if (!tr) return el.dataset.adv ?? (el.matches(root) ? 'grid' : el.tagName)
      const rows = [...document.querySelectorAll(`${root} tr[data-track]`)]
      return `${rows.indexOf(tr) + 1}:${el.dataset.field ?? 'button'}`
    }, GRID)
  const save = () => realClick(`${GRID} [data-adv="save"]`)
  const saved = (banner) => until(async () => (await look()).banner === banner, WAIT)
  const tracksOf = async (album) => {
    const q = new URLSearchParams({ album_artist: 'Harness', album })
    return (await app.api(`/api/v1/tracks?${q}`)).body
  }
  /** The library's numbers, by title. */
  const numbers = async (album) =>
    (await tracksOf(album))
      .map((t) => [t.title, t.disc_number, t.track_number])
      .sort((a, b) => a[0].localeCompare(b[0]))
  const scan = async () => {
    const { status } = await app.api('/api/v1/library/scan', { method: 'POST' })
    if (status !== 200) throw new Error(`library scan answered ${status}`)
  }
  /** Change another album, so the daemon says the library changed. */
  const announce = async () => {
    const [{ id }] = await tracksOf('Bare Album')
    const body = JSON.stringify({ artist: 'Announced' })
    const { status } = await app.api(`/api/v1/tracks/${id}/artist`, { method: 'PATCH', body })
    if (status !== 200) throw new Error(`the other edit answered ${status}`)
  }
  const touch = (album, n) => {
    const later = Date.now() / 1000 + 60
    utimesSync(join(MUSIC, album, `0${n}.mp3`), later, later)
  }
  /** *extra* is for the reader; a name it shared with a part would hide the part. */
  const result = (parts, extra = {}) => ({
    ok: Object.values(parts).every(Boolean),
    detail: JSON.stringify({ ...parts, ...extra })
  })

  await app.send('Emulation.setDeviceMetricsOverride', {
    width: 1600,
    height: 900,
    deviceScaleFactor: 1,
    mobile: false
  })

  // ------------------------------------------------------------ staging
  const header = () =>
    app.call(
      (pane) =>
        [...document.querySelectorAll(`${pane} .breadcrumb-edit-btn`)].map((b) => [
          b.textContent.trim(),
          b.getAttribute('aria-pressed'),
          b.getAttribute('aria-disabled')
        ]),
      PANE
    )
  const shown = async () => [
    await exists(GRID),
    await exists(`${PANE} .track-row`),
    await exists(QUICK_INPUT)
  ]
  await step(MODES, async () => {
    const [one] = await openGrid('Grid Album')
    const clean = { header: await header(), shown: await shown() }
    await edit(one, 'artist', 'Someone')
    const dirty = await header()
    await clickEdit('Quick edit')
    await sleep(300)
    const stayed = { shown: await shown(), asked: await exists(ASK) }
    const pair = same(clean.header, [
      ['Quick edit', 'false', 'false'],
      ['Advanced', 'true', null]
    ])
    const instead = same(clean.shown, [true, false, false])
    const off = dirty[0][2] === 'true' && !stayed.asked && same(stayed.shown, [true, false, false])
    // A Quick edit that is not off asks to leave, over the grid's own buttons.
    if (!off) return result({ pair, instead, off }, { clean, dirty, stayed })
    await realClick(`${GRID} [data-adv="discard"]`)
    const again = await header()
    await clickEdit('Quick edit')
    await until(() => exists(QUICK_INPUT), WAIT)
    return result(
      {
        pair,
        instead,
        off,
        on: again[0][2] === 'false' && same(await shown(), [false, true, true])
      },
      { clean, dirty, stayed }
    )
  })
  await step(STAGE, async () => {
    const [, two] = await openGrid('Grid Album')
    const since = sent.length
    await edit(two, 'artist', 'Someone')
    const typed = await look()
    await edit(two, 'artist', 'Harness')
    const back = await look()
    return result(
      {
        marked: same(changed(typed), [[], ['artist'], [], [], []]),
        counted: typed.count === '1 change' && typed.canSave,
        noChange: back.count === 'No changes' && changed(back).flat().length === 0 && !back.canSave,
        quiet: writes(since).length === 0
      },
      { typed: typed.count, back: back.count }
    )
  })
  await step(RING, async () => {
    const ids = await openGrid('Grid Album')
    await realClick(cell(ids[0], 'title'))
    const at = [await focused()]
    for (const [k, shift] of [
      ['Tab', false],
      ['Tab', false],
      ['Tab', true],
      ['Enter', false],
      ['Enter', true]
    ]) {
      await press(k, { shift })
      at.push(await focused())
    }
    await realClick(cell(ids[4], 'artist'))
    await press('Tab')
    return result(
      {
        ring: same(at, [
          '1:title',
          '1:artist',
          '2:disc_number',
          '1:artist',
          '2:artist',
          '1:artist'
        ]),
        left: (await focused()) === 'cancel'
      },
      { at, last: await focused() }
    )
  })
  await step(REVERT, async () => {
    const [one, two] = await openGrid('Grid Album')
    await edit(one, 'title', 'Renamed')
    await edit(two, 'artist', 'Someone')
    await realClick(cell(one, 'title'))
    await press('Escape')
    const first = { ...(await look()), on: await focused() }
    await press('Escape')
    const left = { on: await focused(), asked: await exists(ASK), phase: (await look()).phase }
    const reset = `${GRID} tr[data-track="${two}"] .adv-cell--changed .adv-cell__reset`
    if (await exists(reset)) await realClick(reset)
    const last = await look()
    return result(
      {
        one:
          first.count === '1 change' &&
          first.rows[0].values.title === 'Grid Album 1' &&
          same(changed(first), [[], ['artist'], [], [], []]),
        stays: first.on === '1:title' && same(left, { on: 'grid', asked: false, phase: 'ready' }),
        arrow: last.count === 'No changes' && last.rows[1].values.artist === 'Harness'
      },
      { first: changed(first), on: first.on, left, last: last.count }
    )
  })
  await step(UNDO, async () => {
    const [one, two, three] = await openGrid('Grid Album')
    await edit(one, 'artist', 'First')
    await edit(two, 'artist', 'Second')
    const artists = async () => column(await look(), 'artist').slice(0, 3)
    await realClick(cell(three, 'artist'))
    const seen = []
    for (const shift of [false, false, true, true]) {
      await press('z', { ctrl: true, shift })
      seen.push((await artists()).slice(0, 2))
    }
    await typeOver('Half')
    await press('z', { ctrl: true })
    const typing = await artists()
    return result(
      {
        steps: same(seen, [
          ['First', 'Harness'],
          ['Harness', 'Harness'],
          ['First', 'Harness'],
          ['First', 'Second']
        ]),
        typing: same(typing.slice(0, 2), ['First', 'Second'])
      },
      { seen, now: typing }
    )
  })
  await step(SET_ALL, async () => {
    await openGrid('Grid Album')
    const before = await look()
    await realClick(`${GRID} [data-all="artist"]`)
    await typeOver('Everyone')
    await blur()
    await sleep(100)
    const typed = await look()
    await realClick(`${GRID} [data-set-all="artist"]`)
    await sleep(100)
    const after = await look()
    return result(
      {
        mixed: same(before.artists, ['', '(mixed)']),
        waits: typed.count === 'No changes',
        all: column(after, 'artist').every((a) => a === 'Everyone'),
        counted: after.count === '5 changes' && same(after.artists, ['Everyone', ''])
      },
      { artists: column(after, 'artist'), count: after.count }
    )
  })
  await step(AUTO, async () => {
    await openGrid('Bare Album')
    const at = async () => {
      const g = await look()
      return [g.count, column(g, 'track_number').join(), g.rows.map((r) => r.preview).join()]
    }
    const numbering = async (which) => {
      await realClick(`${GRID} [data-numbering="${which}"]`)
      await sleep(100)
      return at()
    }
    const titles = column(await look(), 'title')
    const before = await at()
    const preview = await numbering('open')
    const cancelled = await numbering('cancel')
    await numbering('open')
    const applied = await numbering('apply')
    await press('z', { ctrl: true })
    const undone = await at()
    return result(
      {
        order: same(
          titles,
          [1, 2, 3, 4].map((n) => `Bare Album ${n}`)
        ),
        preview: same(preview, ['No changes', '1,2,3,4', '1,1,1,1']),
        cancelled: same(cancelled, before),
        applied: same(applied, ['4 changes', '1,2,3,4', '0,0,0,0']),
        oneStep: same(undone, before)
      },
      { titles, before, seen: [preview, cancelled, applied, undone] }
    )
  })
  await step(VALIDATE, async () => {
    const [one, two, three] = await openGrid('Grid Album')
    const since = sent.length
    await edit(three, 'track_total', '1')
    const tried = []
    for (const [id, text] of [
      [one, '9'],
      [two, 'x']
    ]) {
      await edit(id, 'track_number', text)
      await save()
      await sleep(500)
      tried.push((await look()).canSave)
    }
    const at = await look()
    return result(
      {
        why:
          same(at.rows[0].problems, ['The total is 5 tracks. Raise it or lower this number.']) &&
          same(at.rows[1].problems, ['Enter a whole number from 1 to 65535.']) &&
          same(at.rows[2].problems, ['Track number 3 is past this total.']),
        off: same(tried, [false, false]),
        quiet: writes(since).length === 0
      },
      { problems: at.rows.map((r) => r.problems), sent: writes(since).length }
    )
  })

  // ------------------------------------------------------------ saving
  let failing = null
  await step(SAVE_FAILS, async () => {
    const ids = await openGrid('Save Album')
    for (const [i, id] of ids.entries()) await edit(id, 'track_number', String(4 - i))
    // Another program writes file 2, and the grid reads the album again before
    // the save: it must go on sending the version the edit was made on. A scan
    // announces nothing by itself, so an edit to another album does.
    touch('Save Album', 2)
    await scan()
    const since = sent.length
    await announce()
    if (!(await until(() => reads(since).length > 0, RELOAD))) await giveUp('the grid never reread')
    await sleep(1000)
    const draft = await look()
    const from = sent.length
    await save()
    const some = await saved('3 of 4 written')
    const at = await look()
    failing = ids[1]
    return result(
      {
        kept: draft.count === '4 changes',
        request: same(batches(from), [ids.map((id, i) => [id, { track_number: 4 - i }])]),
        some,
        pending: at.count === '1 change' && same(changed(at), [[], ['track_number'], [], []]),
        why: /changed since you opened it/.test(at.rows[1]?.failed ?? ''),
        library: same(
          (await numbers('Save Album')).map((n) => n[2]),
          [4, 2, 2, 1]
        )
      },
      { banner: at.banner, failed: at.rows[1]?.failed, requests: batches(from) }
    )
  })
  await step(RETRY, async () => {
    const from = sent.length
    await save()
    const written = await saved('1 of 1 written')
    const at = await look()
    return result(
      {
        alone: same(batches(from), [[[failing, { track_number: 3 }]]]),
        written,
        clean: at.count === 'No changes',
        library: same(
          (await numbers('Save Album')).map((n) => n[2]),
          [4, 3, 2, 1]
        )
      },
      { banner: at.banner, requests: batches(from) }
    )
  })
  await step(PERSIST, async () => {
    const [, , three, four] = await openGrid('Persist Album')
    await edit(three, 'disc_number', '2')
    await edit(three, 'track_number', '1')
    await edit(four, 'disc_number', '2')
    await edit(four, 'track_number', '2')
    await save()
    const written = await saved('2 of 2 written')
    const want = [
      ['Persist Album 1', 1, 1],
      ['Persist Album 2', 1, 2],
      ['Persist Album 3', 2, 1],
      ['Persist Album 4', 2, 2]
    ]
    const files = (await disk('Persist Album')).map(({ tags }) => [
      tags.title,
      tags.disc,
      tags.number
    ])
    for (const n of [1, 2, 3, 4]) touch('Persist Album', n)
    await scan()
    const library = await numbers('Persist Album')
    return result(
      { written, files: same(files, want), rescanned: same(library, want) },
      { onDisk: files }
    )
  })
  await step(EARLY, async () => {
    const [one] = await openGrid('Early Album')
    await edit(one, 'artist', 'Held Artist')
    holdingReply = isBatch
    const since = sent.length
    await save()
    const answered = await until(() => stub.heldCount(isBatch) === 1, WAIT)
    const reread = await until(() => reads(since).length > 0, RELOAD)
    await sleep(1000)
    const during = await look()
    holdingReply = () => false
    await stub.releaseHeld()
    const written = await saved('1 of 1 written')
    return result(
      {
        answered,
        reread,
        kept:
          during.phase === 'saving' &&
          during.count === '1 change' &&
          during.rows[0].values.artist === 'Held Artist',
        written: written && (await look()).count === 'No changes'
      },
      { during: [during.phase, during.count] }
    )
  })

  // ------------------------------------------------------------ leaving
  await step(LEAVE, async () => {
    await openGrid('Grid Album')
    await realClick(`${GRID} [data-adv="cancel"]`)
    const clean = !(await exists(ASK)) && !(await exists(GRID))
    await clickEdit('Advanced')
    await until(async () => (await look()).phase === 'ready', WAIT)
    const [{ id }] = (await look()).rows
    await edit(id, 'artist', 'Someone')
    const library = `${PANE} .breadcrumb > button`
    const asks = []
    const keep = async (leave) => {
      await leave()
      await sleep(200)
      const asked = await exists(ASK)
      if (asked) await press('Escape')
      await sleep(200)
      asks.push([asked, await exists(ASK), (await look()).count ?? null, await focused()])
      return asked
    }
    const kept = ['1 change', 'grid']
    const byKey = async () => {
      await focus(GRID)
      await press('Escape')
    }
    // One that did not ask has left, and there is nothing more to try.
    const all =
      (await keep(byKey)) &&
      (await keep(() => realClick(`${GRID} [data-adv="cancel"]`))) &&
      (await keep(() => clickText(library, 'Library')))
    if (!all) return result({ clean, asked: false }, { asks })
    await clickTab('Playlists')
    await until(async () => !(await exists(GRID)), WAIT)
    const away = !(await exists(GRID))
    await clickTab('Library')
    await until(() => exists(GRID), WAIT)
    const back = !(await exists(ASK)) && (await look()).count === '1 change'
    await clickText(library, 'Library')
    await until(() => exists(ASK), WAIT)
    await realClick(`${ASK} [data-confirm-yes]`)
    const left = await until(
      async () => (await exists(`${PANE} .album-card`)) && !(await exists(GRID)),
      WAIT
    )
    return result(
      {
        clean,
        asked: true,
        kept: asks.every((a) => same(a, [true, false, ...kept])),
        otherTab: away && back,
        discarded: left && !(await exists(ASK))
      },
      { asks }
    )
  })

  // ------------------------------------------------------------ quick edit
  await step(QUICK, async () => {
    await fresh('Quick Album')
    await clickEdit('Quick edit')
    await until(() => exists(QUICK_INPUT), WAIT)
    const on = () => app.call(() => document.activeElement.value ?? document.activeElement.tagName)
    await realClick(QUICK_INPUT)
    const ring = [await on()]
    for (const shift of [false, false, true]) {
      await press('Tab', { shift })
      ring.push(await on())
    }
    await realClick(QUICK_INPUT)
    await typeOver('Quick Renamed')
    await press('Enter')
    const named = await until(
      async () => (await tracksOf('Quick Album')).some((t) => t.title === 'Quick Renamed'),
      WAIT
    )
    return result(
      { ring: same(ring, ['Quick Album 1', 'Harness', 'Quick Album 2', 'Harness']), named },
      { at: ring }
    )
  })

  // ------------------------------------------------------------ columns (KAMP-851)
  const columns = () =>
    app.call(
      (root) =>
        [...document.querySelectorAll(`${root} th[data-column]`)].map((th) => th.dataset.column),
      GRID
    )
  const shows = (want, ms = WAIT) => until(async () => same(await columns(), want), ms)
  const group = (key) => realClick(`${GRID} [data-group="${key}"]`)
  const show = async (...keys) => {
    for (const key of keys) await group(key)
    await sleep(100)
  }
  const inRow = (id, rest) => `${GRID} tr[data-track="${id}"] ${rest}`
  const attribute = (selector, name) =>
    app.call((s, n) => document.querySelector(s)?.getAttribute(n) ?? null, selector, name)
  const readOnly = (selector) => app.call((s) => document.querySelector(s).readOnly, selector)
  const valueOf = (selector) => app.call((s) => document.querySelector(s).value, selector)
  const spyClipboard = () =>
    app.call(() => {
      globalThis.__kampCopied = []
      navigator.clipboard.writeText = (text) => {
        globalThis.__kampCopied.push(text)
        return Promise.resolve()
      }
      return true
    })
  const copied = () => app.call(() => globalThis.__kampCopied)
  const copy = (id, field) => realClick(inRow(id, `.adv-cell--${field} [aria-label^="Copy"]`))

  await step(GROUPS, async () => {
    await openGrid('Grid Album')
    const first = await columns()
    await show('dates', 'identity', 'flags', 'sort', 'classical')
    const all = await app.call((root) => {
      const heads = [...document.querySelectorAll(`${root} th[data-column]`)]
      const track = document.querySelector(`${root} [data-all="track_number"]`)
      return {
        count: heads.length,
        setAll: heads.every((th) => th.querySelector('[data-set-all]')),
        track: [track?.placeholder, !!document.querySelector(`${root} [data-numbering="open"]`)]
      }
    }, GRID)
    // Hiding the column an open Auto-number previews in cancels it.
    await realClick(`${GRID} [data-numbering="open"]`)
    await sleep(100)
    await show('numbering')
    const cancelled = !(await exists(`${GRID} [data-numbering="apply"]`))
    await show('identity', 'flags', 'sort', 'classical')
    const want = ['title', 'artist', 'release_date', 'original_date']
    const chosen = await shows(want)
    // No restore: the choice is what has to survive.
    await app.reload({ afterLoad: page.ready })
    await openAlbum('Grid Album')
    await clickEdit('Advanced')
    const kept = await shows(want)
    return result(
      {
        defaults: same(first, DEFAULT_COLUMNS),
        every: same(all, { count: 20, setAll: true, track: ['(mixed)', true] }),
        cancelled,
        chosen,
        kept
      },
      { first, all, now: await columns() }
    )
  })

  await step(STORAGE, async () => {
    await fresh('Grid Album')
    await app.storage.set(GROUPS_KEY, '{"a":1}')
    await clickEdit('Advanced')
    const junk = await shows(DEFAULT_COLUMNS, 5000)
    // Throws for this key only, from before the page's own scripts, and counts.
    const { identifier } = await app.send('Page.addScriptToEvaluateOnNewDocument', {
      source: `(() => {
        const KEY = ${JSON.stringify(GROUPS_KEY)}
        const hits = (globalThis.__kampStorageHits = { get: 0, set: 0 })
        for (const [name, kind] of [['getItem', 'get'], ['setItem', 'set']]) {
          const real = Storage.prototype[name]
          Storage.prototype[name] = function (key, ...rest) {
            if (key === KEY) {
              hits[kind] += 1
              throw new DOMException('harness', 'SecurityError')
            }
            return real.call(this, key, ...rest)
          }
        }
      })()`
    })
    let opened = false
    let toggled = false
    let hits = null
    try {
      await fresh('Grid Album')
      await clickEdit('Advanced')
      opened = await shows(DEFAULT_COLUMNS, 5000)
      if (opened) {
        await group('dates')
        toggled = await shows([...DEFAULT_COLUMNS, 'release_date', 'original_date'], 5000)
      }
      hits = await app.call(() => globalThis.__kampStorageHits ?? null)
    } finally {
      await app.send('Page.removeScriptToEvaluateOnNewDocument', { identifier })
    }
    return result({ junk, opened, read: hits?.get > 0, toggled, written: hits?.set > 0 }, { hits })
  })

  await step(LAYOUT, async () => {
    const size = (width, height) =>
      app.send('Emulation.setDeviceMetricsOverride', {
        width,
        height,
        deviceScaleFactor: 1,
        mobile: false
      })
    try {
      await size(900, 520)
      const ids = await openGrid('Grid Album')
      await show(...ALL_GROUPS.slice(1))
      const seen = await app.call(
        (root, last, first) => {
          const scroll = document.querySelector(`${root} .adv-scroll`)
          const head = document.querySelector(`${root} thead`)
          const corner = document.querySelector(`${root} thead .adv-head`)
          const title = (id) =>
            document.querySelector(`${root} tr[data-track="${id}"] [data-field="title"]`)
          const style = getComputedStyle(scroll)
          const padded = {
            top: parseFloat(style.scrollPaddingTop) >= head.getBoundingClientRect().height,
            left: parseFloat(style.scrollPaddingLeft) >= corner.getBoundingClientRect().width - 0.5
          }
          const sideways = scroll.scrollWidth > scroll.clientWidth
          const down = scroll.scrollHeight > scroll.clientHeight
          scroll.scrollLeft = scroll.scrollWidth
          title(last).focus()
          scroll.scrollTop = scroll.scrollHeight
          title(first).focus()
          const at = title(first).getBoundingClientRect()
          return {
            padded,
            sideways,
            down,
            clear: {
              top: at.top >= head.getBoundingClientRect().bottom - 1,
              left: at.left >= corner.getBoundingClientRect().right - 1
            }
          }
        },
        GRID,
        ids.at(-1),
        ids[0]
      )
      return result(
        {
          padded: seen.padded.top && seen.padded.left,
          scrolls: seen.sideways && seen.down,
          clear: seen.clear.top && seen.clear.left
        },
        { seen }
      )
    } finally {
      await size(1600, 900)
    }
  })

  await step(MBID, async () => {
    const [one, , three] = await openGrid('Detail Album')
    await show('identity')
    const release = cell(one, 'mb_release_id')
    const sealed =
      (await readOnly(release)) && (await readOnly(`${GRID} [data-all="mb_release_id"]`))
    await realClick(release)
    await typeOver('typed over')
    await blur()
    await sleep(100)
    const ignored = (await look()).count === 'No changes' && (await valueOf(release)) === RELEASE_ID
    await spyClipboard()
    await copy(one, 'mb_release_id')
    const whole = await copied()
    // The pencil for one cell, F2 for another.
    const pencil = inRow(one, '[data-unlock="mb_release_id"]')
    if (await exists(pencil)) await realClick(pencil)
    await edit(one, 'mb_release_id', OTHER_ID)
    await realClick(cell(one, 'mb_recording_id'))
    const before = await readOnly(cell(one, 'mb_recording_id'))
    await press('F2')
    const f2 = before && !(await readOnly(cell(one, 'mb_recording_id')))
    const pencilled = (await look()).count === '1 change'
    await fresh('Detail Album')
    missing = three
    await clickEdit('Advanced')
    await until(async () => (await look()).phase === 'ready', WAIT)
    await show('identity')
    const locked =
      (await attribute(`${GRID} tr[data-track="${three}"]`, 'data-locked')) === 'true' &&
      !(await exists(cell(three, 'mb_release_id')))
    await spyClipboard()
    await copy(three, 'mb_release_id')
    const lockedCopy = await copied()
    return result(
      {
        sealed,
        ignored,
        copied: same(whole, [RELEASE_ID]),
        pencilled,
        f2,
        locked: locked && same(lockedCopy, [RELEASE_ID])
      },
      { whole, lockedCopy }
    )
  })

  await step(HIDDEN, async () => {
    const [one] = await openGrid('Detail Album')
    await show('dates')
    await edit(one, 'original_date', '2001-02-30')
    await show('dates')
    const at = await app.call(
      (root) => ({
        errors: [...document.querySelectorAll(`${root} [data-hidden-error]`)].map(
          (e) => e.textContent
        ),
        toggle: document.querySelector(`${root} [data-group="dates"]`).textContent
      }),
      GRID
    )
    return result(
      {
        heading: same(at.errors, ['Original date: That date isn’t in the calendar.']),
        counted: at.toggle === 'Dates (1 change)',
        blocked: !(await look()).canSave
      },
      at
    )
  })

  await step(DETAIL_SAVE, async () => {
    const [one, two, three] = await openGrid('Detail Album')
    await show('dates', 'identity')
    await edit(one, 'disc_total', '2')
    await edit(two, 'track_total', '5')
    await edit(three, 'original_date', '1999-12')
    const pencil = inRow(three, '[data-unlock="mb_release_group_id"]')
    if (await exists(pencil)) await realClick(pencil)
    await edit(three, 'mb_release_group_id', GROUP_ID)
    const warned = await attribute(
      inRow(one, '.adv-cell--disc_total .adv-cell__warn'),
      'aria-label'
    )
    const from = sent.length
    await save()
    const written = await saved('3 of 3 written')
    const files = await disk('Detail Album')
    const [a, b, c] = files.map((f) => f.details)
    return result(
      {
        warned: warned === 'Disc totals differ across the album.',
        request: same(batches(from), [
          [
            [one, { disc_number: 1, disc_total: 2 }],
            [two, { track_number: 2, track_total: 5 }],
            [three, { original_date: '1999-12', mb_release_group_id: GROUP_ID }]
          ]
        ]),
        written,
        files:
          a.disc_tag === 1 &&
          a.disc_total === 2 &&
          b.track_total === 5 &&
          c.original_date === '1999-12' &&
          c.release_group === GROUP_ID,
        dated: files.every((f) => f.tags.date === '2001-05-17')
      },
      { requests: batches(from), details: files.map((f) => f.details) }
    )
  })

  await step(FLAGS, async () => {
    const ids = await openGrid('Flag Album')
    await show('flags', 'classical')
    const box = (id) => inRow(id, '[data-field="compilation"]')
    const header = `${GRID} [data-all="compilation"]`
    const checks = async () => [
      await attribute(header, 'aria-checked'),
      ...(await Promise.all(ids.map((id) => attribute(box(id), 'aria-checked'))))
    ]
    const count = async () => (await look()).count
    const clean = await checks()
    await realClick(box(ids[0]))
    await sleep(100)
    const one = await checks()
    await page.spyKeys()
    await press(' ')
    const off = await count()
    await press(' ')
    const on = await count()
    const heard = await page.spiedKeys()
    // The header goes from mixed to checked, and stages nothing by itself.
    await realClick(header)
    await sleep(100)
    const chosen = [await attribute(header, 'aria-checked'), await count()]
    await realClick(`${GRID} [data-set-all="compilation"]`)
    await sleep(100)
    const every = await checks()
    await realClick(`${GRID} [data-all="composer"]`)
    await typeOver('A; ')
    await blur()
    await realClick(`${GRID} [data-set-all="composer"]`)
    await sleep(100)
    const composers = column(await look(), 'composer')
    const from = sent.length
    await save()
    const written = await saved('3 of 3 written')
    const files = (await disk('Flag Album')).map((f) => [f.details.compilation, f.details.composer])
    return result(
      {
        mixed: same(clean, ['false', 'false', 'false', 'false']) && one[0] === 'mixed',
        space: off === 'No changes' && on === '1 change' && heard.window.length === 0,
        waits: same(chosen, ['true', '1 change']),
        all: same(every, ['true', 'true', 'true', 'true']) && same(composers, ['A', 'A', 'A']),
        request: same(batches(from), [ids.map((id) => [id, { compilation: true, composer: 'A' }])]),
        written,
        files: same(
          files,
          ids.map(() => [true, 'A'])
        )
      },
      { one, chosen, requests: batches(from), files }
    )
  })

  // ------------------------------------------------------------ focus and keys
  await step(FOCUS, async () => {
    await openGrid('Grid Album')
    const outline = () =>
      app.call(() => [
        document.activeElement.className,
        getComputedStyle(document.activeElement).outlineStyle
      ])
    await realClick(`${GRID} [data-numbering="open"]`)
    await sleep(100)
    await realClick(`${GRID} [data-per-disc]`)
    await press('ArrowDown')
    const mouse = await outline()
    await press('Tab')
    const key = await outline()
    return result(
      {
        mouse: same(mouse, ['adv-strip__option', 'none']),
        key: same(key, ['adv-btn', 'solid'])
      },
      { seen: [mouse, key] }
    )
  })
  await step(KEYS, async () => {
    // Last: a leaked Space or arrow would move the player.
    await openGrid('Grid Album')
    await focus(`${GRID} [data-numbering="open"]`)
    await page.spyKeys()
    // B does nothing anywhere: it shows that the window spy hears a key.
    const keys = ['b', 'ArrowLeft', 'ArrowRight', 'ArrowUp', 'ArrowDown', ' ']
    for (const k of keys) await press(k)
    const heard = await page.spiedKeys()
    const pressed = await exists(`${GRID} [data-numbering="apply"]`)
    // A column toggle is inside the grid's element too.
    await focus(`${GRID} [data-group="dates"]`)
    await page.spyKeys()
    for (const k of keys) await press(k)
    const toggle = await page.spiedKeys()
    return result(
      {
        delivered: same(heard.document, keys) && same(toggle.document, keys),
        quiet: same(heard.window, ['b']) && same(toggle.window, ['b']),
        pressed,
        toggled: (await columns()).includes('release_date')
      },
      { window: [heard.window, toggle.window] }
    )
  })
  await app.storage.restore(stored)
})

finish()
