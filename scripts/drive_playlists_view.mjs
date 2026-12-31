// KAMP-795: verify Playlists as a top-level view against the real app, over CDP.
//
// Ported onto scripts/harness/electron.mjs (KAMP-817). Never run it directly:
//   python -m scripts.harness electron -- node scripts/drive_playlists_view.mjs
// starts a harness daemon on 47483 and Electron on a scratch profile, and
// refuses next to a running Kamp. Run alone it refuses (exit 3) with no
// network call. The positive control across trees is
//   python -m scripts.harness.examples.kamp795_playlists --controls
// Every check must pass; one that cannot run is recorded as a FAIL.

import { withKamp, check, finish, sleep } from './harness/electron.mjs'

// A main slot as saved by a build before Playlists (and KAMP-846's Needs
// Review) existed.
const LEGACY_MAIN = ['kamp.base-kamp', 'kamp.library', 'kamp.now-playing', 'kamp.downloads', 'kamp.crate']

const TABS = "[...document.querySelectorAll('.view-tabs__group--left button')]"

await withKamp(async (app) => {
  const tabTitles = () => app.evaluate(`${TABS}.map((b) => b.textContent.trim())`)
  const activeTab = () =>
    app.evaluate(`(${TABS}.find((b) => b.classList.contains('active')) ?? {}).textContent?.trim() ?? null`)
  const clickTab = (title) =>
    app.call((wanted) => {
      const b = [...document.querySelectorAll('.view-tabs__group--left button')].find(
        (el) => el.textContent.trim() === wanted
      )
      if (!b) return false
      b.click()
      return true
    }, title)
  const inActivePane = (sel) => app.call((s) => !!document.querySelector(`.view-pane--active ${s}`), sel)

  async function persistedView(expected) {
    const end = Date.now() + 5000
    let last = null
    while (Date.now() < end) {
      last = (await app.api('/api/v1/ui')).body?.active_view
      if (last === expected) return last
      await sleep(200)
    }
    return last
  }

  if (!(await app.waitFor(`${TABS}.length >= 3`, 'the view tabs', 60000))) throw new Error('app never rendered tabs')

  // 1. An existing user's saved layout, from before Playlists. Remove the panel
  // wherever it is and write the legacy main slot, then reload.
  await app.call((legacyMain, LATER) => {
    const raw = localStorage.getItem('kamp:panel-layout')
    const l = raw ? JSON.parse(raw) : { version: 1, slots: { left: [], right: [], bottom: [], main: [] }, hidden: [] }
    for (const s of Object.keys(l.slots)) l.slots[s] = l.slots[s].filter((id) => !LATER.includes(id))
    l.hidden = l.hidden.filter((id) => !LATER.includes(id))
    l.slots.main = legacyMain
    localStorage.setItem('kamp:panel-layout', JSON.stringify(l))
    return true
  }, LEGACY_MAIN, ['kamp.playlists', 'kamp.review'])
  await app.reload({
    afterLoad: () => app.waitFor(`${TABS}.some((b) => b.textContent.trim() === 'Playlists')`, 'a Playlists tab', 30000)
  })
  const titles = await tabTitles()
  const at = (t) => titles.indexOf(t)
  check(
    at('Needs Review') === at('Library') + 1 &&
      at('Playlists') === at('Needs Review') + 1 &&
      at('Now Playing') === at('Playlists') + 1,
    'legacy saved layout: Needs Review and Playlists sit between Library and Now Playing',
    titles.join(' | ')
  )

  // 2. The persisted view. (The Ctrl+Tab ring is the tab strip above, both
  // built from ringPanels. The key itself can't be driven from here: CDP key
  // events never reach main's before-input-event, which turns Ctrl+Tab into the
  // cycle-view IPC. It stays a manual check.)
  await clickTab('Library')
  await sleep(300)
  check(!(await inActivePane('.library-collection-selector')), 'Library has no Albums | Playlists selector')
  await clickTab('Playlists')
  check((await activeTab()) === 'Playlists', 'the Playlists tab activates the view', await activeTab())
  check((await persistedView('playlists')) === 'playlists', 'daemon persists active_view=playlists')

  // 3. Open a playlist from the grid (openPlaylist via PlaylistCard).
  // A dedicated playlist with a plain title, so step 5's search can find it
  // (search rejects hyphens and colons, a separate bug).
  const TITLE = 'Harness Playlist Ninetyfive'
  let playlists = (await app.api('/api/v1/playlists')).body ?? []
  if (!playlists.some((p) => p.title === TITLE)) {
    await app.api('/api/v1/playlists', { method: 'POST', body: JSON.stringify({ title: TITLE }) })
    playlists = (await app.api('/api/v1/playlists')).body ?? []
  }
  check(
    playlists.some((p) => p.title === TITLE),
    'the harness playlist exists'
  )
  await clickTab('Library')
  await clickTab('Playlists') // tab click reloads the list
  await app.waitForSelector('.view-pane--active .album-card', 'a playlist card')
  await app.evaluate("document.querySelector('.view-pane--active .album-card').click(); true")
  const opened = await app.waitForSelector('.view-pane--active .breadcrumb', 'the open playlist')
  check(opened, 'clicking a playlist card opens it in the Playlists pane')

  await clickTab('Now Playing')
  await sleep(300)
  // Positive control within the check: the switch must really have left
  // Playlists, or "still open" would pass with nothing having moved.
  const away = await activeTab()
  await clickTab('Playlists')
  await sleep(300)
  check(
    away !== 'Playlists' && (await activeTab()) === 'Playlists' && (await inActivePane('.breadcrumb')),
    'leaving Playlists and coming back by tab keeps the playlist open',
    `away=${away}`
  )
  await clickTab('Playlists')
  await sleep(300)
  check(
    !(await inActivePane('.breadcrumb')) && (await inActivePane('.album-grid-container')),
    'clicking the Playlists tab while on it returns to the grid'
  )

  // 4. Restart into Playlists.
  await app.reload({ afterLoad: () => app.waitFor(`${TABS}.length >= 3`, 'tabs after reload', 30000) })
  // The tab, not the pane: Library shows an .album-grid-container too, and it
  // is what is on screen until the saved view arrives.
  await app.waitFor(
    `${TABS}.some((b) => b.classList.contains('active') && b.textContent.trim() === 'Playlists')`,
    'the restored Playlists tab'
  )
  await app.waitForSelector('.view-pane--active .album-grid-container', 'restored pane')
  check((await activeTab()) === 'Playlists', 'a reload restores the Playlists view', await activeTab())

  // 5. A search result opens the playlist and clears the search overlay.
  await clickTab('Library')
  await app.evaluate("document.querySelector('.view-tabs input').focus(); true")
  await app.send('Input.insertText', { text: TITLE })
  const visibleCard = (title) =>
    app.call(
      (t) =>
        [...document.querySelectorAll('.album-card')].some((c) => c.offsetParent && c.textContent.includes(t)),
      title
    )
  let found = false
  const end = Date.now() + 15000
  while (!found && Date.now() < end) {
    found = await visibleCard(TITLE).catch(() => false)
    if (!found) await sleep(200)
  }
  check(found, 'search shows the playlist', TITLE)
  const OPENS = 'a search result opens the playlist in Playlists and clears search'
  if (found) {
    await app.call((t) => {
      ;[...document.querySelectorAll('.album-card')].find((c) => c.offsetParent && c.textContent.includes(t)).click()
      return true
    }, TITLE)
    await app.waitForSelector('.view-pane--active .breadcrumb', 'the playlist from search')
    const q = await app.evaluate("document.querySelector('.view-tabs input').value")
    check(
      q === '' && (await activeTab()) === 'Playlists' && (await inActivePane('.breadcrumb')),
      OPENS,
      `query=${JSON.stringify(q)} tab=${await activeTab()}`
    )
  } else {
    // Recorded, not skipped: a control must see every check name.
    check(false, OPENS, 'not run: search found nothing')
  }

  // 6. With no playlists the toolbar and its create buttons still show. Runs
  // last because it deletes every playlist (in the scratch daemon). Step 5
  // left a playlist open; deleting it behind the UI's back would leave that
  // view up, so first return to the grid the way a user does.
  const openBefore = await inActivePane('.breadcrumb')
  if (openBefore) {
    await clickTab('Playlists')
    await app.waitFor("!document.querySelector('.view-pane--active .breadcrumb')", 'the grid')
  }
  for (const p of (await app.api('/api/v1/playlists')).body ?? []) {
    await app.api(`/api/v1/playlists/${p.id}`, { method: 'DELETE' })
  }
  const left = ((await app.api('/api/v1/playlists')).body ?? []).length
  await clickTab('Library')
  await clickTab('Playlists') // the tab click reloads the list
  const emptyShown = await app.waitForSelector('.view-pane--active .album-grid-empty', 'the empty state')
  const ctas = await app.evaluate(
    "[...document.querySelectorAll('.view-pane--active .album-grid-toolbar .playlist-cta-btn')].map((b) => b.textContent.trim())"
  )
  check(
    left === 0 && emptyShown && ctas.includes('New Playlist') && ctas.includes('New Magic Playlist'),
    'with no playlists the toolbar still offers New Playlist and New Magic Playlist',
    `left=${left} openBefore=${openBefore} empty=${emptyShown} breadcrumb=${await inActivePane('.breadcrumb')} buttons=${JSON.stringify(ctas)}`
  )
})
finish()
