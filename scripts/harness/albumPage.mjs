// The Library's album page as a driver opens it (KAMP-844, 849, 884): the tab,
// the grid of albums, and one album's page with its tracks.

export const PANE = '.view-pane--active'

/** *page* is createPage's. */
export function createAlbumPage(app, { until, giveUp, exists }, { ms = 30000 } = {}) {
  /** Click the first *selector* that says exactly *wanted*. */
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
  const clickTab = (title) => clickText('.view-tabs__group--left button', title)
  const openedAlbum = () =>
    app.call(
      (pane) =>
        document.querySelector(`${pane} .breadcrumb > span:last-of-type`)?.textContent ?? null,
      PANE
    )

  /** Back at the grid of albums, from wherever the Library was left. */
  const closeAlbum = async () => {
    await clickTab('Library')
    if (await exists(`${PANE} .breadcrumb`)) {
      await clickText(`${PANE} .breadcrumb > button`, 'Library')
    }
    if (!(await until(() => exists(`${PANE} .album-card`), ms))) await giveUp('no Library grid')
  }
  /** Open *album*'s page and wait for its tracks. */
  const openAlbum = async (album) => {
    await closeAlbum()
    const opened = await until(async () => {
      if ((await openedAlbum()) === album) return true
      // The card may not be there yet: the library is read when the app starts.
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
    }, ms)
    if (!opened) await giveUp(`${album}'s page never opened`)
    if (!(await until(() => exists(`${PANE} .track-row`), ms))) {
      await giveUp(`${album} never showed its tracks`)
    }
  }
  /** The header's edit buttons, by what they say. */
  const clickEdit = (label) => clickText(`${PANE} .breadcrumb-edit-btn`, label)

  return { clickText, clickTab, openedAlbum, closeAlbum, openAlbum, clickEdit }
}
