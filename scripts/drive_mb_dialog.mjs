// KAMP-844: the MusicBrainz dialog's bulk choice, diffs-only filter, More
// fields, keys and Apply, against the real renderer and a real daemon, over CDP.
//
// Never run it directly:
//   python -m scripts.harness.examples.kamp844_mb_dialog --controls
// builds the synthetic library (Harness / MBAlbum, five tracks, track 5 dated
// 2023), starts a harness daemon on 47483 and Electron on a scratch profile,
// and refuses next to a running Kamp. Run alone it refuses (exit 3).
//
// MusicBrainz is never reached: CDP's Fetch domain answers the renderer's two
// MusicBrainz endpoints from the fixture below, so the daemon never sees them.
// Assertions read the DOM (aria-pressed, data-row) and the daemon API only.
// Every check is recorded, as a FAIL if it could not run: a control pins the
// full list (scripts/harness/examples/kamp844_mb_dialog.py).

import { existsSync, readFileSync } from 'node:fs'
import { join } from 'node:path'
import { withKamp, check, finish, sleep } from './harness/electron.mjs'

const ARTIST = 'Harness'
const ALBUM = 'MBAlbum'
const PILL = '.mb-pill:not(.mb-pill--second):not(.mb-pill--third)'
const MODAL = '.mb-modal'
const TABS = "[...document.querySelectorAll('.view-tabs__group--left button')]"

// Check names: each appears exactly once (tests/test_harness_example_844.py).
const STUB =
  'the MusicBrainz stub served the search and the release; the daemon made no MusicBrainz call'
const PRE =
  'before the release loads, the bulk controls and Apply are disabled, the count says Loading, and L does nothing'
const COUNT = 'the header counts the 5 applicable differing rows'
const INITIAL = 'the dialog opens on All MusicBrainz'
const ALL_LOCAL = 'All local sets every applicable row to Local and leaves an agreeing row alone'
const MIXED = 'one row set apart shows Mixed'
const TRACKS_MB =
  'Tracks All MusicBrainz moves the track rows to MB and leaves the album rows alone'
const FILTER = 'diffs-only hides the 2 agreeing tracks and says so; off shows them'
const SPLIT = 'the release date row says "differs across tracks" with a 2024 x4 / 2023 x1 breakdown'
const MORE =
  'More fields opened by itself with 3 differ; the track 4 disc shift is loud, has no toggle and is not in the header count'
const WARNING = 'the track-count warning says 5 in library, 4 on MusicBrainz'
const KEYS = 'L and A set every applicable row; ArrowRight and ArrowLeft switch candidates'
const ESCAPE = 'Escape closes the dialog and focus returns to the MusicBrainz pill'
const APPLY =
  'Enter on the dialog applies: chosen MB title and date written, local choices and disc/track numbers unchanged'
const NO_LEAK = 'while the dialog is open no key reaches the window (ArrowRight, Space, Q, C, ?, L)'

// ---------------------------------------------------------------- fixture

const CANDIDATES = [
  {
    mbid: 'mb-rel-1',
    release_group_mbid: 'rg-1',
    title: ALBUM,
    album_artist: ARTIST,
    release_date: '2024',
    label: 'Stub Label',
    release_type: 'Album',
    is_current: false
  },
  {
    mbid: 'mb-rel-2',
    release_group_mbid: 'rg-2',
    title: `${ALBUM} (Deluxe)`,
    album_artist: ARTIST,
    release_date: '2025',
    label: 'Stub Label',
    release_type: 'Album',
    is_current: false
  }
]

// Track 1 agrees, 2 and 3 are renamed, 3 credits a guest, 4 sits on disc 2
// (the +1 disc fallback: loud), 5 is missing (unmatched, count warning).
const mbTrack = (disc, num, title, artist, total) => ({
  disc_number: disc,
  track_number: num,
  title,
  artist,
  total_tracks: total,
  recording_mbid: `rec-${num}`
})
const releaseFor = (c) => ({
  ...c,
  original_date: '1999-01-01',
  total_discs: 2,
  tracks: [
    mbTrack(1, 1, `${ALBUM} 1`, ARTIST, 3),
    mbTrack(1, 2, 'Renamed Two', ARTIST, 3),
    mbTrack(1, 3, 'Renamed Three', 'Guest', 3),
    mbTrack(2, 4, `${ALBUM} 4`, ARTIST, 1)
  ]
})

/**
 * Answer the renderer's MusicBrainz requests from the fixture. The renderer
 * runs from file:// (Origin null) and sends X-Kamp-Token, so every response
 * carries CORS headers, and an OPTIONS preflight, if Chromium pauses one, is
 * answered 204. Every paused request is answered, or the renderer would hang.
 * The first release request is held until the driver lets it go, so the
 * pre-hydration state can be checked.
 */
function installStub(app) {
  const served = []
  const held = []
  // Every request Fetch paused, answered or not: "paused but never served"
  // and "never paused" are different failures.
  const paused = []
  let holdNext = true
  const cors = [
    { name: 'Access-Control-Allow-Origin', value: '*' },
    { name: 'Access-Control-Allow-Headers', value: 'X-Kamp-Token, Content-Type' },
    { name: 'Access-Control-Allow-Methods', value: 'GET, OPTIONS' }
  ]
  const reply = (requestId, status, body) =>
    app
      .send('Fetch.fulfillRequest', {
        requestId,
        responseCode: status,
        responseHeaders:
          body === null ? cors : [...cors, { name: 'Content-Type', value: 'application/json' }],
        ...(body === null ? {} : { body: Buffer.from(JSON.stringify(body)).toString('base64') })
      })
      .catch((e) => console.log(`stub: fulfill failed: ${e.message}`))
  const answer = ({ requestId, request }) => {
    const url = new URL(request.url)
    if (request.method === 'OPTIONS') {
      served.push(`OPTIONS ${url.pathname}`)
      return reply(requestId, 204, null)
    }
    if (url.pathname === '/api/v1/albums/musicbrainz') {
      served.push('search')
      return reply(requestId, 200, { candidates: CANDIDATES })
    }
    const m = url.pathname.match(/^\/api\/v1\/albums\/musicbrainz\/release\/([^/]+)$/)
    const c = m && CANDIDATES.find((x) => x.mbid === decodeURIComponent(m[1]))
    if (c) {
      served.push(`release ${c.mbid}`)
      return reply(requestId, 200, releaseFor(c))
    }
    served.push(`unexpected ${url.pathname}`)
    return reply(requestId, 404, { detail: 'not in the KAMP-844 stub' })
  }
  // electron.mjs's client drops id-less messages, so listen for events here.
  app.ws.addEventListener('message', (m) => {
    let msg
    try {
      msg = JSON.parse(m.data)
    } catch {
      return
    }
    if (msg.method !== 'Fetch.requestPaused') return
    const p = msg.params
    paused.push(`${p.request.method} ${p.request.url}`)
    if (
      holdNext &&
      p.request.method !== 'OPTIONS' &&
      p.request.url.includes('/musicbrainz/release/')
    ) {
      holdNext = false
      held.push(p)
      return
    }
    void answer(p)
  })
  return {
    served,
    paused,
    heldCount: () => held.length,
    releaseHeld: () => Promise.all(held.splice(0).map(answer))
  }
}

// ---------------------------------------------------------------- keys

const KEY_SPECS = {
  ArrowRight: { key: 'ArrowRight', code: 'ArrowRight', windowsVirtualKeyCode: 39 },
  ArrowLeft: { key: 'ArrowLeft', code: 'ArrowLeft', windowsVirtualKeyCode: 37 },
  Escape: { key: 'Escape', code: 'Escape', windowsVirtualKeyCode: 27 },
  Enter: { key: 'Enter', code: 'Enter', windowsVirtualKeyCode: 13, text: '\r' },
  ' ': { key: ' ', code: 'Space', windowsVirtualKeyCode: 32, text: ' ' },
  a: { key: 'a', code: 'KeyA', windowsVirtualKeyCode: 65, text: 'a' },
  l: { key: 'l', code: 'KeyL', windowsVirtualKeyCode: 76, text: 'l' },
  q: { key: 'q', code: 'KeyQ', windowsVirtualKeyCode: 81, text: 'q' },
  c: { key: 'c', code: 'KeyC', windowsVirtualKeyCode: 67, text: 'c' },
  '?': { key: '?', code: 'Slash', windowsVirtualKeyCode: 191, text: '?', modifiers: 8 }
}

/**
 * Keep the renderer's last console errors, exceptions and Log entries (a
 * blocked or failed fetch is reported there, not to the page), so a harness
 * error can say what the renderer saw. Bounded: only the tail matters.
 */
function collectRendererLog(app, keep = 40) {
  const lines = []
  const push = (s) => {
    lines.push(s.slice(0, 400))
    if (lines.length > keep) lines.shift()
  }
  app.ws.addEventListener('message', (m) => {
    let msg
    try {
      msg = JSON.parse(m.data)
    } catch {
      return
    }
    const p = msg.params
    if (msg.method === 'Log.entryAdded') {
      push(
        `log ${p.entry.level} ${p.entry.source}: ${p.entry.text}${p.entry.url ? ` (${p.entry.url})` : ''}`
      )
    } else if (msg.method === 'Runtime.exceptionThrown') {
      const d = p.exceptionDetails
      push(`exception: ${d.exception?.description ?? d.text}`)
    } else if (
      msg.method === 'Runtime.consoleAPICalled' &&
      (p.type === 'error' || p.type === 'warning')
    ) {
      push(`console.${p.type}: ${p.args.map((a) => a.value ?? a.description ?? a.type).join(' ')}`)
    }
  })
  return lines
}

await withKamp(async (app) => {
  const stub = installStub(app)
  const rendererLog = collectRendererLog(app)
  await app.send('Log.enable')
  await app.send('Runtime.enable')
  await app.send('Fetch.enable', {
    patterns: [{ urlPattern: '*/api/v1/albums/musicbrainz*', requestStage: 'Request' }]
  })

  // ------------------------------------------------------------ helpers
  const until = async (probe, ms = 15000) => {
    const end = Date.now() + ms
    while (Date.now() < end) {
      try {
        if (await probe()) return true
      } catch {
        // the page is mid-render
      }
      await sleep(100)
    }
    return false
  }
  const press = async (k) => {
    const s = KEY_SPECS[k]
    await app.send('Input.dispatchKeyEvent', { type: s.text ? 'keyDown' : 'rawKeyDown', ...s })
    const { text: _text, ...up } = s
    await app.send('Input.dispatchKeyEvent', { type: 'keyUp', ...up })
    await sleep(150)
  }
  const focusDialog = () => app.call((sel) => (document.querySelector(sel)?.focus(), true), MODAL)
  let lastClick = null
  /**
   * Print what the page looked like when a wait gave up, so the failure names
   * its cause: the view, the pill's state, what the last click hit, what the
   * stub paused and served, and what the renderer logged.
   */
  const dumpState = async (why) => {
    let page
    try {
      page = await app.call(
        (pill, modal) => {
          const desc = (el) =>
            el
              ? `${el.tagName.toLowerCase()}${el.className ? `.${String(el.className).trim().split(/\s+/).join('.')}` : ''}`
              : null
          const p = document.querySelector(pill)
          const r = p?.getBoundingClientRect()
          const visible = (el) => {
            const b = el.getBoundingClientRect()
            return b.width > 0 && b.height > 0
          }
          return {
            url: location.href,
            viewport: { w: innerWidth, h: innerHeight, dpr: devicePixelRatio },
            focus: document.hasFocus(),
            visibility: document.visibilityState,
            tabs: [...document.querySelectorAll('.view-tabs__group--left button')].map(
              (b) => `${b.textContent.trim()}[${b.className}]`
            ),
            activePanes: [...document.querySelectorAll('.view-pane--active > *')].map(desc),
            pill: p
              ? {
                  text: p.textContent.trim(),
                  class: p.className,
                  disabled: p.disabled,
                  rect: { x: r.x, y: r.y, w: r.width, h: r.height },
                  atCentre: desc(document.elementFromPoint(r.x + r.width / 2, r.y + r.height / 2))
                }
              : null,
            modal: !!document.querySelector(modal),
            dialogs: [...document.querySelectorAll('[role="dialog"], .modal')].map(desc),
            buttons: [...document.querySelectorAll('button')]
              .filter(visible)
              .map((b) => b.textContent.trim() || b.getAttribute('aria-label') || desc(b))
              .slice(0, 40),
            errors: [
              ...document.querySelectorAll(
                '.mb-pill--error, [role="alert"], .toast, [class*="error"]'
              )
            ]
              .filter(visible)
              .map((e) => e.textContent.trim())
              .filter(Boolean)
              .slice(0, 10),
            activeElement: desc(document.activeElement)
          }
        },
        PILL,
        MODAL
      )
    } catch (e) {
      page = `could not read the page: ${e.message}`
    }
    console.log(`      --- state when giving up: ${why}`)
    console.log(`      page: ${JSON.stringify(page)}`)
    console.log(`      last click: ${JSON.stringify(lastClick)}`)
    console.log(
      `      stub: paused=${JSON.stringify(stub.paused)} served=${JSON.stringify(stub.served)} held=${stub.heldCount()}`
    )
    console.log(`      renderer log (tail):${rendererLog.length ? '' : ' none'}`)
    for (const line of rendererLog) console.log(`        ${line}`)
  }
  const giveUp = async (why) => {
    await dumpState(why)
    throw new Error(why)
  }
  // A real click: an el.click() from Runtime.evaluate never moves focus.
  const realClick = async (sel) => {
    const measure = () =>
      app.call((s) => {
        const el = document.querySelector(s)
        const r = el?.getBoundingClientRect()
        if (!r) return null
        const x = r.x + r.width / 2
        const y = r.y + r.height / 2
        const hit = document.elementFromPoint(x, y)
        return {
          x,
          y,
          w: r.width,
          h: r.height,
          onTarget: !!hit && el.contains(hit),
          hit: hit ? `${hit.tagName}.${hit.className}` : null
        }
      }, sel)
    // The mouse lands on whatever is on top: a covered or zero-size target
    // would swallow the click and surface later as a vague timeout. CI run
    // 51630748009 hit the splash screen, which fades on a timer after the
    // reload; wait (bounded) for the target to be on top before clicking.
    let at = null
    await until(async () => {
      at = await measure()
      lastClick = { sel, ...at }
      return !!at?.onTarget
    }, 10000)
    if (!at) await giveUp(`nothing to click at ${sel}`)
    if (!at.onTarget) await giveUp(`a click at ${sel} would hit ${at.hit}, not the target`)
    await app.send('Input.dispatchMouseEvent', {
      type: 'mouseMoved',
      x: at.x,
      y: at.y,
      button: 'none'
    })
    for (const type of ['mousePressed', 'mouseReleased']) {
      await app.send('Input.dispatchMouseEvent', {
        type,
        x: at.x,
        y: at.y,
        button: 'left',
        clickCount: 1
      })
    }
  }
  const rowChoice = (id) =>
    app.call((rid) => {
      const r = document.querySelector(`[data-row="${CSS.escape(rid)}"]`)
      if (!r) return 'missing'
      const b = r.querySelector('.mb-toggle__btn[aria-pressed="true"]')
      return b ? b.textContent.trim() : 'no toggle'
    }, id)
  const choices = async (ids) => {
    const out = {}
    for (const id of ids) out[id] = await rowChoice(id)
    return out
  }
  const setRow = (id, side) =>
    app.call(
      (rid, s) => {
        const b = [
          ...(document
            .querySelector(`[data-row="${CSS.escape(rid)}"]`)
            ?.querySelectorAll('.mb-toggle__btn') ?? [])
        ].find((x) => x.textContent.trim() === s)
        if (!b) throw new Error(`no ${s} toggle on ${rid}`)
        b.click()
        return true
      },
      id,
      side
    )
  const setRows = async (ids, side) => {
    for (const id of ids) await setRow(id, side)
    await sleep(100)
  }
  const pressed = (scope) =>
    app.call(
      (s) =>
        [...document.querySelectorAll(`[data-scope="${s}"] .mb-bulk__btn`)]
          .find((b) => b.getAttribute('aria-pressed') === 'true')
          ?.textContent.trim() ?? 'none',
      scope
    )
  const bulkClick = async (scope, text) => {
    await app.call(
      (s, t) => {
        const b = [...document.querySelectorAll(`[data-scope="${s}"] .mb-bulk__btn`)].find(
          (x) => x.textContent.trim() === t
        )
        if (!b) throw new Error(`no ${t} in ${s}`)
        b.click()
        return true
      },
      scope,
      text
    )
    await sleep(150)
  }
  const text = (sel) => app.call((s) => document.querySelector(s)?.textContent.trim() ?? null, sel)
  const exists = (sel) => app.call((s) => !!document.querySelector(s), sel)
  const rowSel = (id) => `[data-row="${id}"]`
  const hydrated = () => exists('[data-row^="track:"]')
  const all = (map, v) => Object.values(map).every((x) => x === v)

  /** Run one check; an exception is a FAIL with its message, never a crash. */
  const step = async (name, fn) => {
    try {
      const { ok, detail } = await fn()
      check(ok, name, detail)
    } catch (e) {
      check(false, name, `error: ${e.message}`)
    }
  }

  // ------------------------------------------------------------ setup
  const scan = await app.api('/api/v1/library/scan', { method: 'POST' })
  if (scan.status !== 200) throw new Error(`library scan answered ${scan.status}`)
  const q = new URLSearchParams({ album_artist: ARTIST, album: ALBUM })
  const before = (await app.api(`/api/v1/tracks?${q}`)).body ?? []
  if (before.length !== 5) throw new Error(`expected 5 seeded tracks, got ${before.length}`)
  const id = Object.fromEntries(before.map((t) => [t.track_number, t.id]))
  const T2 = `track:${id[2]}:title`
  const T3 = `track:${id[3]}:title`
  const A3 = `track:${id[3]}:artist`
  const TRACK_ROWS = [T2, T3, A3]
  const ALBUM_ROWS = ['album:release_date', 'album:label']
  const APPLICABLE = [...ALBUM_ROWS, ...TRACK_ROWS]

  // The library changed behind the renderer's back: reload to list it.
  await app.reload({ afterLoad: () => app.waitFor(`${TABS}.length >= 3`, 'the view tabs', 60000) })
  // The splash covers the app until ~1.5 s after the daemon connects (App.tsx,
  // a timer: nothing offline holds it). el.click() reaches through it, real
  // mouse input does not, so let it go before the first interaction.
  if (!(await until(async () => !(await exists('.splash-screen')), 15000))) {
    await giveUp('the splash screen never cleared after the reload')
  }
  await app.evaluate(`(() => {
    globalThis.__kampWinKeys = []
    globalThis.__kampDocKeys = []
    window.addEventListener('keydown', (e) => globalThis.__kampWinKeys.push(e.key))
    document.addEventListener('keydown', (e) => globalThis.__kampDocKeys.push(e.key), true)
    return true
  })()`)
  await app.call(() => {
    ;[...document.querySelectorAll('.view-tabs__group--left button')]
      .find((b) => b.textContent.trim() === 'Library')
      ?.click()
    return true
  })
  const cardSel = '.view-pane--active .album-card'
  if (
    !(await until(
      () =>
        app.call(
          (s, a) => [...document.querySelectorAll(s)].some((c) => c.textContent.includes(a)),
          cardSel,
          ALBUM
        ),
      30000
    ))
  ) {
    await giveUp('the seeded album never showed in the Library')
  }
  await app.call(
    (s, a) => {
      ;[...document.querySelectorAll(s)].find((c) => c.textContent.includes(a)).click()
      return true
    },
    cardSel,
    ALBUM
  )
  if (
    !(await until(() =>
      app.call(() =>
        [...document.querySelectorAll('.breadcrumb-edit-btn')].some((b) =>
          b.textContent.includes('Edit tags')
        )
      )
    ))
  ) {
    await giveUp('the album page never showed Edit tags')
  }
  await app.call(() => {
    ;[...document.querySelectorAll('.breadcrumb-edit-btn')]
      .find((b) => b.textContent.includes('Edit tags'))
      .click()
    return true
  })
  if (!(await app.waitForSelector(PILL, 'the MusicBrainz pill')))
    await giveUp('no MusicBrainz pill in edit mode')

  const openDialog = async () => {
    await realClick(PILL)
    if (!(await app.waitForSelector(MODAL, 'the MusicBrainz dialog', 20000)))
      await giveUp('the dialog never opened')
  }

  // ------------------------------------------------------------ 1-4: open, hold the release, hydrate
  await openDialog()
  const heldOk = await until(() => stub.heldCount() === 1)
  const pre = {
    held: heldOk,
    pageLocalDisabled: await app.call(
      () => document.querySelector('[data-scope="page"] .mb-bulk__btn')?.disabled ?? null
    ),
    tracksMbDisabled: await app.call(
      () =>
        [...document.querySelectorAll('[data-scope="tracks"] .mb-bulk__btn')].pop()?.disabled ??
        null
    ),
    applyDisabled: await app.call(
      () => document.querySelector('.mb-modal__btn--accent')?.disabled ?? null
    ),
    count: await text('[data-scope="page"] .mb-bulk__count')
  }
  await focusDialog()
  await press('l')
  await stub.releaseHeld()
  const loaded = await until(hydrated, 20000)
  if (!loaded) await giveUp('the release never hydrated')
  pre.after = await pressed('page')

  await step(STUB, async () => {
    const log = join(app.handoff.state_dir, 'logs', 'daemon.log')
    const daemonLog = existsSync(log) ? readFileSync(log, 'utf8') : ''
    const mbFailed = daemonLog.includes('MusicBrainz request failed')
    return {
      ok: stub.served.includes('search') && stub.served.includes('release mb-rel-1') && !mbFailed,
      detail: `served=${JSON.stringify(stub.served)} daemonMbFailure=${mbFailed}`
    }
  })
  await step(PRE, async () => ({
    ok:
      pre.held &&
      pre.pageLocalDisabled === true &&
      pre.tracksMbDisabled === true &&
      pre.applyDisabled === true &&
      pre.count === 'Loading…' &&
      pre.after === 'All MusicBrainz',
    detail: JSON.stringify(pre)
  }))
  await step(COUNT, async () => {
    const c = await text('[data-scope="page"] .mb-bulk__count')
    return { ok: c === '5 differ', detail: c }
  })
  await step(INITIAL, async () => {
    const p = await pressed('page')
    return { ok: p === 'All MusicBrainz', detail: p }
  })

  // ------------------------------------------------------------ 5-7: bulk, each from a per-row state
  await step(ALL_LOCAL, async () => {
    await setRows(['album:title'], 'MB') // agrees with MB: no bulk choice may touch it
    await bulkClick('page', 'All local')
    const c = await choices(APPLICABLE)
    const agreeing = await rowChoice('album:title')
    const p = await pressed('page')
    await setRows(['album:title'], 'Local')
    return {
      ok: all(c, 'Local') && agreeing === 'MB' && p === 'All local',
      detail: `rows=${JSON.stringify(c)} album:title=${agreeing} page=${p}`
    }
  })
  await step(MIXED, async () => {
    await setRows(APPLICABLE, 'MB')
    await setRows([T2], 'Local')
    const p = await pressed('page')
    return { ok: p === 'Mixed', detail: p }
  })
  await step(TRACKS_MB, async () => {
    await setRows(APPLICABLE, 'Local')
    await bulkClick('tracks', 'All MusicBrainz')
    const t = await choices(TRACK_ROWS)
    const a = await choices(ALBUM_ROWS)
    return {
      ok: all(t, 'MB') && all(a, 'Local'),
      detail: `tracks=${JSON.stringify(t)} album=${JSON.stringify(a)}`
    }
  })

  // ------------------------------------------------------------ 8-11: filter, split, More, warning
  await step(FILTER, async () => {
    const T1 = rowSel(`track:${id[1]}:title`)
    const T4 = rowSel(`track:${id[4]}:title`)
    const on = {
      hidden: await text('.mb-filter__hidden'),
      t1: await exists(T1),
      t4: await exists(T4),
      unmatched: await exists(rowSel(`track:${id[5]}:unmatched`))
    }
    await app.call(() => (document.querySelector('.mb-filter__btn').click(), true))
    await sleep(150)
    const off = {
      hidden: await text('.mb-filter__hidden'),
      t1: await exists(T1),
      t4: await exists(T4)
    }
    await app.call(() => (document.querySelector('.mb-filter__btn').click(), true))
    await sleep(150)
    return {
      ok:
        on.hidden === '2 tracks match, hidden' &&
        !on.t1 &&
        !on.t4 &&
        on.unmatched &&
        off.hidden === null &&
        off.t1 &&
        off.t4,
      detail: `on=${JSON.stringify(on)} off=${JSON.stringify(off)}`
    }
  })
  await step(SPLIT, async () => {
    const r = await app.call((s) => {
      const row = document.querySelector(s)
      return {
        local: row?.querySelector('.mb-cmp-row__local')?.textContent.trim() ?? null,
        breakdown: [...(row?.querySelectorAll('.mb-cmp-row__breakdown li') ?? [])].map((li) =>
          li.textContent.trim()
        )
      }
    }, rowSel('album:release_date'))
    return {
      ok:
        r.local === 'differs across tracks' &&
        JSON.stringify(r.breakdown) === JSON.stringify(['2024: 4 tracks', '2023: 1 track']),
      detail: JSON.stringify(r)
    }
  })
  await step(MORE, async () => {
    const more = (section) =>
      app.call((s) => {
        const t = document.querySelector(`[data-more="${s}"] .mb-more__toggle`)
        return {
          expanded: t?.getAttribute('aria-expanded'),
          count: t?.querySelector('.mb-more__count')?.textContent.trim()
        }
      }, section)
    const tracks = await more('tracks')
    const albumMore = await more('album')
    const shift = await app.call(
      (s) => {
        const r = document.querySelector(s)
        return r
          ? {
              loud: r.classList.contains('mb-cmp-row--loud'),
              flag: r.querySelector('.mb-cmp-row__flag')?.textContent.trim() ?? null,
              toggle: !!r.querySelector('.mb-toggle')
            }
          : null
      },
      rowSel(`more:${id[4]}:disc`)
    )
    const header = await text('[data-scope="page"] .mb-bulk__count')
    return {
      ok:
        tracks.expanded === 'true' &&
        tracks.count === '3 differ' &&
        albumMore.expanded === 'true' &&
        albumMore.count === '1 differ' &&
        shift?.loud === true &&
        shift.flag === 'Disc differs' &&
        shift.toggle === false &&
        header === '5 differ',
      detail: JSON.stringify({ tracks, album: albumMore, shift, header })
    }
  })
  await step(WARNING, async () => {
    const w = await text('.mb-warning-banner')
    return { ok: !!w && w.includes('5 in library, 4 on MusicBrainz'), detail: w }
  })

  // ------------------------------------------------------------ 12-13: keys, Escape and focus return
  await step(KEYS, async () => {
    await setRows(APPLICABLE, 'MB')
    await focusDialog()
    await press('l')
    const afterL = await choices(APPLICABLE)
    await press('a')
    const afterA = await choices(APPLICABLE)
    await press('ArrowRight')
    await until(async () => (await text('.mb-modal__nav-count')) === '2 / 2', 5000)
    const right = await text('.mb-modal__nav-count')
    await focusDialog()
    await press('ArrowLeft')
    await until(async () => (await text('.mb-modal__nav-count')) === '1 / 2', 5000)
    const left = await text('.mb-modal__nav-count')
    await until(hydrated, 10000)
    return {
      ok: all(afterL, 'Local') && all(afterA, 'MB') && right === '2 / 2' && left === '1 / 2',
      detail: `L=${JSON.stringify(afterL)} A=${JSON.stringify(afterA)} right=${right} left=${left}`
    }
  })
  await step(ESCAPE, async () => {
    await focusDialog()
    await press('Escape')
    const closed = await until(async () => !(await exists(MODAL)), 5000)
    const onPill = await app.call((s) => document.activeElement === document.querySelector(s), PILL)
    const active = await app.call(() => document.activeElement?.className ?? null)
    return { ok: closed && onPill, detail: `closed=${closed} activeElement=${active}` }
  })

  // ------------------------------------------------------------ 14: Apply with Enter, read back from the daemon
  await step(APPLY, async () => {
    await openDialog()
    if (!(await until(hydrated, 20000))) await giveUp('the reopened dialog never hydrated')
    await setRows(['album:release_date', T2], 'MB')
    await setRows(['album:label', T3, A3], 'Local')
    await focusDialog()
    await press('Enter')
    const closed = await until(async () => !(await exists(MODAL)), 10000)
    let after = []
    const byNum = () => Object.fromEntries(after.map((t) => [t.track_number, t]))
    const written = await until(async () => {
      after = (await app.api(`/api/v1/tracks?${q}`)).body ?? []
      return (
        after.length === 5 &&
        byNum()[2]?.title === 'Renamed Two' &&
        after.every((t) => t.release_date === '2024')
      )
    }, 20000)
    const n = byNum()
    const was = Object.fromEntries(before.map((t) => [t.track_number, t]))
    const titlesKept = [1, 3, 4, 5].every((k) => n[k]?.title === was[k].title)
    const artistKept = n[3]?.artist === was[3].artist
    const labelsKept = after.every((t) => t.label === was[t.track_number]?.label)
    const numbersKept =
      JSON.stringify(after.map((t) => t.track_number).sort()) === '[1,2,3,4,5]' &&
      after.every((t) => t.disc_number === was[t.track_number]?.disc_number)
    return {
      ok: closed && written && titlesKept && artistKept && labelsKept && numbersKept,
      detail: JSON.stringify({
        closed,
        written,
        titlesKept,
        artistKept,
        labelsKept,
        numbersKept,
        tracks: after.map((t) => [
          t.disc_number,
          t.track_number,
          t.title,
          t.artist,
          t.release_date,
          t.label
        ])
      })
    }
  })

  // ------------------------------------------------------------ 15: no key leaks to App (last: on a leak, ? and Q open things)
  await step(NO_LEAK, async () => {
    await openDialog()
    if (!(await until(hydrated, 20000))) await giveUp('the reopened dialog never hydrated')
    await app.evaluate(
      '(globalThis.__kampWinKeys.length = 0, globalThis.__kampDocKeys.length = 0, true)'
    )
    const sent = ['ArrowRight', ' ', 'q', 'c', '?', 'l']
    for (const k of sent) {
      await focusDialog()
      await press(k)
    }
    const win = await app.evaluate('globalThis.__kampWinKeys.slice()')
    const doc = await app.evaluate('globalThis.__kampDocKeys.slice()')
    // The document capture spy proves each key was delivered, so an empty
    // window list means stopped, not "never sent".
    return {
      ok: win.length === 0 && sent.every((k) => doc.includes(k)),
      detail: `window=${JSON.stringify(win)} document=${JSON.stringify(doc)}`
    }
  })
})
finish()
