// KAMP-795: verify Playlists as a top-level view against the real app, over CDP.
//
// Run through scripts/verify_playlists_view.ps1, which starts a daemon on a
// scratch state dir and Electron on a scratch userData, then calls:
//   node scripts/drive_playlists_view.mjs --state-dir <dir>
// Every check must pass; a check that cannot run fails the run. Never point
// this at a real Kamp: it rewrites the renderer's saved panel layout.

import { readFileSync } from 'node:fs'
import { join } from 'node:path'

const args = process.argv.slice(2)
const flag = (n) => {
  const i = args.indexOf(n)
  return i >= 0 ? args[i + 1] : undefined
}
const stateDir = flag('--state-dir')
if (!stateDir) throw new Error('--state-dir is required')
const API = 'http://127.0.0.1:47483'
const TOKEN = readFileSync(join(stateDir, '.token'), 'utf8').trim()
const PORT = 9222
const sleep = (ms) => new Promise((r) => setTimeout(r, ms))

// A main slot as saved by a build before Playlists existed.
const LEGACY_MAIN = ['kamp.base-kamp', 'kamp.library', 'kamp.now-playing', 'kamp.downloads', 'kamp.crate']

let failures = 0
function check(ok, what, detail = '') {
  console.log(`${ok ? 'PASS' : 'FAIL'}  ${what}${detail ? `  (${detail})` : ''}`)
  if (!ok) failures++
}

async function api(path, init = {}) {
  const r = await fetch(API + path, {
    ...init,
    headers: { 'Content-Type': 'application/json', 'X-Kamp-Token': TOKEN, ...(init.headers ?? {}) }
  })
  return { status: r.status, body: r.headers.get('content-type')?.includes('json') ? await r.json() : null }
}

async function connect() {
  const targets = await (await fetch(`http://127.0.0.1:${PORT}/json`)).json()
  const page = targets.find((t) => t.type === 'page' && !t.url.startsWith('devtools:'))
  if (!page) throw new Error('no page target on the debugging port')
  const ws = new WebSocket(page.webSocketDebuggerUrl)
  await new Promise((res, rej) => {
    ws.onopen = res
    ws.onerror = rej
  })
  let id = 0
  const pending = new Map()
  ws.onmessage = (m) => {
    const msg = JSON.parse(m.data)
    if (msg.id && pending.has(msg.id)) {
      pending.get(msg.id)(msg)
      pending.delete(msg.id)
    }
  }
  const send = (method, params = {}) =>
    new Promise((res) => {
      pending.set(++id, res)
      ws.send(JSON.stringify({ id, method, params }))
    })
  const evaluate = async (expression) => {
    const r = await send('Runtime.evaluate', { expression, awaitPromise: true, returnByValue: true })
    if (r.result?.exceptionDetails) throw new Error(`${expression}: ${r.result.exceptionDetails.text}`)
    return r.result?.result?.value
  }
  return { ws, send, evaluate }
}

async function waitFor(cdp, expression, what, ms = 15000) {
  const end = Date.now() + ms
  while (Date.now() < end) {
    try {
      if (await cdp.evaluate(expression)) return true
    } catch {
      // mid-reload
    }
    await sleep(200)
  }
  console.log(`      timed out waiting for ${what}`)
  return false
}

const TABS = "[...document.querySelectorAll('.view-tabs__group--left button')]"
const tabTitles = (cdp) => cdp.evaluate(`${TABS}.map((b) => b.textContent.trim())`)
const activeTab = (cdp) =>
  cdp.evaluate(`(${TABS}.find((b) => b.classList.contains('active')) ?? {}).textContent?.trim() ?? null`)
const clickTab = (cdp, title) =>
  cdp.evaluate(`(() => { const b = ${TABS}.find((b) => b.textContent.trim() === ${JSON.stringify(title)}); if (!b) return false; b.click(); return true })()`)
const inActivePane = (cdp, sel) => cdp.evaluate(`!!document.querySelector('.view-pane--active ${sel}')`)

async function persistedView(expected) {
  const end = Date.now() + 5000
  let last = null
  while (Date.now() < end) {
    last = (await api('/api/v1/ui')).body?.active_view
    if (last === expected) return last
    await sleep(200)
  }
  return last
}

async function main() {
  const cdp = await connect()
  await cdp.send('Page.enable')
  if (!(await waitFor(cdp, `${TABS}.length >= 3`, 'the view tabs', 60000))) throw new Error('app never rendered tabs')

  // 1. An existing user's saved layout, from before Playlists. Remove the panel
  // wherever it is and write the legacy main slot, then reload.
  await cdp.evaluate(`(() => {
    const raw = localStorage.getItem('kamp:panel-layout')
    const l = raw ? JSON.parse(raw) : { version: 1, slots: { left: [], right: [], bottom: [], main: [] }, hidden: [] }
    for (const s of Object.keys(l.slots)) l.slots[s] = l.slots[s].filter((id) => id !== 'kamp.playlists')
    l.hidden = l.hidden.filter((id) => id !== 'kamp.playlists')
    l.slots.main = ${JSON.stringify(LEGACY_MAIN)}
    localStorage.setItem('kamp:panel-layout', JSON.stringify(l))
    return true
  })()`)
  await cdp.send('Page.reload', {})
  await sleep(1000)
  await waitFor(cdp, `${TABS}.some((b) => b.textContent.trim() === 'Playlists')`, 'a Playlists tab', 30000)
  const titles = await tabTitles(cdp)
  const at = (t) => titles.indexOf(t)
  check(
    at('Playlists') === at('Library') + 1 && at('Now Playing') === at('Playlists') + 1,
    'legacy saved layout: Playlists sits between Library and Now Playing',
    titles.join(' | ')
  )

  // 2. The persisted view. (The Ctrl+Tab ring is the tab strip above, both
  // built from ringPanels. The key itself can't be driven from here: CDP key
  // events never reach main's before-input-event, which turns Ctrl+Tab into the
  // cycle-view IPC. It stays a manual check.)
  await clickTab(cdp, 'Library')
  await sleep(300)
  check(!(await inActivePane(cdp, '.library-collection-selector')), 'Library has no Albums | Playlists selector')
  await clickTab(cdp, 'Playlists')
  check((await activeTab(cdp)) === 'Playlists', 'the Playlists tab activates the view', await activeTab(cdp))
  check((await persistedView('playlists')) === 'playlists', 'daemon persists active_view=playlists')

  // 3. Open a playlist from the grid (openPlaylist via PlaylistCard).
  // A dedicated playlist with a plain title, so step 5's search can find it
  // (search rejects hyphens and colons, a separate bug).
  const TITLE = 'Harness Playlist Ninetyfive'
  let playlists = (await api('/api/v1/playlists')).body ?? []
  if (!playlists.some((p) => p.title === TITLE)) {
    await api('/api/v1/playlists', { method: 'POST', body: JSON.stringify({ title: TITLE }) })
    playlists = (await api('/api/v1/playlists')).body ?? []
  }
  check(playlists.some((p) => p.title === TITLE), 'the harness playlist exists')
  await clickTab(cdp, 'Library')
  await clickTab(cdp, 'Playlists') // tab click reloads the list
  await waitFor(cdp, "!!document.querySelector('.view-pane--active .album-card')", 'a playlist card')
  await cdp.evaluate("document.querySelector('.view-pane--active .album-card').click(); true")
  const opened = await waitFor(cdp, "!!document.querySelector('.view-pane--active .breadcrumb')", 'the open playlist')
  check(opened, 'clicking a playlist card opens it in the Playlists pane')

  await clickTab(cdp, 'Now Playing')
  await sleep(300)
  // Positive control within the check: the switch must really have left
  // Playlists, or "still open" would pass with nothing having moved.
  const away = await activeTab(cdp)
  await clickTab(cdp, 'Playlists')
  await sleep(300)
  check(
    away !== 'Playlists' && (await activeTab(cdp)) === 'Playlists' && (await inActivePane(cdp, '.breadcrumb')),
    'leaving Playlists and coming back by tab keeps the playlist open',
    `away=${away}`
  )
  await clickTab(cdp, 'Playlists')
  await sleep(300)
  check(
    !(await inActivePane(cdp, '.breadcrumb')) && (await inActivePane(cdp, '.album-grid-container')),
    'clicking the Playlists tab while on it returns to the grid'
  )

  // 4. Restart into Playlists.
  await cdp.send('Page.reload', {})
  await sleep(1000)
  await waitFor(cdp, `${TABS}.length >= 3`, 'tabs after reload', 30000)
  await waitFor(cdp, "!!document.querySelector('.view-pane--active .album-grid-container')", 'restored pane')
  check((await activeTab(cdp)) === 'Playlists', 'a reload restores the Playlists view', await activeTab(cdp))

  // 5. A search result opens the playlist and clears the search overlay.
  const title = TITLE
  await clickTab(cdp, 'Library')
  await cdp.evaluate("document.querySelector('.view-tabs input').focus(); true")
  await cdp.send('Input.insertText', { text: title })
  const found = await waitFor(
    cdp,
    `[...document.querySelectorAll('.album-card')].some((c) => c.offsetParent && c.textContent.includes(${JSON.stringify(title)}))`,
    'the playlist in search results'
  )
  check(found, 'search shows the playlist', title)
  if (found) {
    await cdp.evaluate(
      `[...document.querySelectorAll('.album-card')].find((c) => c.offsetParent && c.textContent.includes(${JSON.stringify(title)})).click(); true`
    )
    await waitFor(cdp, "!!document.querySelector('.view-pane--active .breadcrumb')", 'the playlist from search')
    const q = await cdp.evaluate("document.querySelector('.view-tabs input').value")
    check(
      q === '' && (await activeTab(cdp)) === 'Playlists' && (await inActivePane(cdp, '.breadcrumb')),
      'a search result opens the playlist in Playlists and clears search',
      `query=${JSON.stringify(q)} tab=${await activeTab(cdp)}`
    )
  }

  // 6. With no playlists the toolbar and its create buttons still show. Runs
  // last because it deletes every playlist (in the scratch copy). Step 5 left
  // a playlist open; deleting it behind the UI's back would leave that view
  // up, so first return to the grid the way a user does.
  const openBefore = await inActivePane(cdp, '.breadcrumb')
  if (openBefore) {
    await clickTab(cdp, 'Playlists')
    await waitFor(cdp, "!document.querySelector('.view-pane--active .breadcrumb')", 'the grid')
  }
  for (const p of (await api('/api/v1/playlists')).body ?? []) {
    await api(`/api/v1/playlists/${p.id}`, { method: 'DELETE' })
  }
  const left = ((await api('/api/v1/playlists')).body ?? []).length
  await clickTab(cdp, 'Library')
  await clickTab(cdp, 'Playlists') // the tab click reloads the list
  const emptyShown = await waitFor(cdp, "!!document.querySelector('.view-pane--active .album-grid-empty')", 'the empty state')
  const ctas = await cdp.evaluate(
    "[...document.querySelectorAll('.view-pane--active .album-grid-toolbar .playlist-cta-btn')].map((b) => b.textContent.trim())"
  )
  check(
    left === 0 && emptyShown && ctas.includes('New Playlist') && ctas.includes('New Magic Playlist'),
    'with no playlists the toolbar still offers New Playlist and New Magic Playlist',
    `left=${left} openBefore=${openBefore} empty=${emptyShown} breadcrumb=${await inActivePane(cdp, '.breadcrumb')} buttons=${JSON.stringify(ctas)}`
  )

  cdp.ws.close()
  console.log(failures === 0 ? '\nALL CHECKS PASSED' : `\n${failures} CHECK(S) FAILED`)
  process.exit(failures === 0 ? 0 : 1)
}

main().catch((e) => {
  console.error(e.message)
  process.exit(2)
})
