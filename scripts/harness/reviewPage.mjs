// The Needs Review view as a driver sees it (KAMP-846, KAMP-847): the tab, the
// list, the details, and the reviews behind them. Assertions read the DOM and
// the daemon's API only.

import { existsSync, readFileSync } from 'node:fs'
import { join } from 'node:path'

export const REVIEWS = '/api/v1/reviews'
export const VIEW = '.view-pane--active .review-view'
export const LIST = `${VIEW} .review-list`
export const DETAIL = `${VIEW} .review-detail`
export const DISMISSED_BTN = `${LIST} .mb-filter__btn`
export const WAIT = 6000

export const same = (a, b) => JSON.stringify(a) === JSON.stringify(b)

/** How long the daemon's log is, and its lines about asking MusicBrainz. */
export function musicBrainzAsked(app) {
  const log = join(app.handoff.state_dir, 'logs', 'daemon.log')
  const lines = existsSync(log) ? readFileSync(log, 'utf8').split('\n') : []
  return {
    lines: lines.length,
    asked: lines.filter((l) => /MusicBrainz (release fetch|request|did not answer)/.test(l))
  }
}

/** *page* is createPage's. The reviews are read once, so ids outlive the list. */
export async function createReviewPage(app, { until, giveUp, realClick, exists }) {
  const listed = async (status) => {
    const { body } = await app.api(`${REVIEWS}?status=${status}`)
    return body.groups.flatMap((g) => g.items)
  }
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
          ? {
              left: Number(limited.dataset.retryIn),
              disabled: limited.getAttribute('aria-disabled') === 'true'
            }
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

  return {
    listed,
    resize,
    idOf,
    rowSel,
    itemPath,
    tabs,
    tab,
    clickTab,
    list,
    isOn,
    detail,
    show,
    pickCard,
    dismiss
  }
}
