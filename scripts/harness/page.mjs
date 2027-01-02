// What a renderer driver needs on top of electron.mjs: real mouse and key
// input, waits that say what the page looked like when they gave up, a stub
// for the renderer's own requests, and key spies. Shared by the drivers of
// KAMP-844, 846, 847, 849 and 884; the Needs Review view's own helpers are in
// reviewPage.mjs.

import { check, sleep } from './electron.mjs'

const KEY_SPECS = {
  ArrowRight: { key: 'ArrowRight', code: 'ArrowRight', windowsVirtualKeyCode: 39 },
  ArrowLeft: { key: 'ArrowLeft', code: 'ArrowLeft', windowsVirtualKeyCode: 37 },
  ArrowUp: { key: 'ArrowUp', code: 'ArrowUp', windowsVirtualKeyCode: 38 },
  ArrowDown: { key: 'ArrowDown', code: 'ArrowDown', windowsVirtualKeyCode: 40 },
  Tab: { key: 'Tab', code: 'Tab', windowsVirtualKeyCode: 9 },
  F2: { key: 'F2', code: 'F2', windowsVirtualKeyCode: 113 },
  Escape: { key: 'Escape', code: 'Escape', windowsVirtualKeyCode: 27 },
  Enter: { key: 'Enter', code: 'Enter', windowsVirtualKeyCode: 13, text: '\r' },
  ' ': { key: ' ', code: 'Space', windowsVirtualKeyCode: 32, text: ' ' },
  '?': { key: '?', code: 'Slash', windowsVirtualKeyCode: 191, text: '?', modifiers: 8 }
}
const keySpec = (k) => {
  if (KEY_SPECS[k]) return KEY_SPECS[k]
  if (!/^[a-z]$/.test(k)) throw new Error(`no key spec for ${k}`)
  const upper = k.toUpperCase()
  return { key: k, code: `Key${upper}`, windowsVirtualKeyCode: upper.charCodeAt(0), text: k }
}

/** Call *fn(msg)* for every CDP event: electron.mjs's client drops id-less messages. */
function onEvent(app, fn) {
  app.ws.addEventListener('message', (m) => {
    let msg
    try {
      msg = JSON.parse(m.data)
    } catch {
      return
    }
    if (msg.method) fn(msg)
  })
}

/**
 * Answer the renderer's requests to *urlPattern* over CDP Fetch.
 *
 * *answer({ method, path, request })* returns `{ status, body }`, or null to
 * let the request go to the daemon. *hold({ method, path, request })* true
 * keeps a request paused until releaseHeld(); *holdReply* (the same argument)
 * lets it reach the daemon and keeps the answer back instead, so the page can
 * see what the daemon did before it hears about it (KAMP-884).
 * releaseHeld(which) lets go only those *which* accepts.
 *
 * The renderer runs from file:// (Origin null) and sends X-Kamp-Token, so
 * every stubbed response carries CORS headers and a paused OPTIONS preflight
 * is answered 204. Every paused request is answered or held, or the renderer
 * would hang.
 */
export async function stubFetch(
  app,
  { urlPattern, answer, hold = () => false, holdReply = () => false }
) {
  // Every request Fetch paused, answered or not: "paused but never served"
  // and "never paused" are different failures.
  const paused = []
  const held = []
  const cors = [
    { name: 'Access-Control-Allow-Origin', value: '*' },
    { name: 'Access-Control-Allow-Headers', value: 'X-Kamp-Token, Content-Type' },
    { name: 'Access-Control-Allow-Methods', value: 'GET, POST, PATCH, OPTIONS' }
  ]
  const reply = (requestId, status, body) =>
    app.send('Fetch.fulfillRequest', {
      requestId,
      responseCode: status,
      responseHeaders:
        body === null ? cors : [...cors, { name: 'Content-Type', value: 'application/json' }],
      ...(body === null ? {} : { body: Buffer.from(JSON.stringify(body)).toString('base64') })
    })
  const about = ({ request }) => ({
    method: request.method,
    path: new URL(request.url).pathname,
    request
  })
  // Paused again on its way back, when its reply was asked for.
  const isReply = (params) => 'responseStatusCode' in params || 'responseErrorReason' in params
  const settle = async (params) => {
    const { requestId, request } = params
    try {
      if (isReply(params)) return await app.send('Fetch.continueRequest', { requestId })
      if (request.method === 'OPTIONS') return await reply(requestId, 204, null)
      const stubbed = await answer(about(params))
      if (stubbed) await reply(requestId, stubbed.status, stubbed.body)
      else if (holdReply(about(params))) {
        await app.send('Fetch.continueRequest', { requestId, interceptResponse: true })
      } else await app.send('Fetch.continueRequest', { requestId })
    } catch (e) {
      console.log(`stub: could not answer: ${e.message}`)
    }
  }
  onEvent(app, ({ method, params }) => {
    if (method !== 'Fetch.requestPaused') return
    if (isReply(params)) return void held.push(params)
    const at = about(params)
    paused.push(`${at.method} ${at.path}`)
    if (at.method !== 'OPTIONS' && hold(at)) held.push(params)
    else void settle(params)
  })
  await app.send('Fetch.enable', { patterns: [{ urlPattern, requestStage: 'Request' }] })
  return {
    paused,
    heldCount: (which = () => true) => held.filter((p) => which(about(p))).length,
    releaseHeld: (which = () => true) => {
      const going = held.filter((p) => which(about(p)))
      for (const p of going) held.splice(held.indexOf(p), 1)
      return Promise.all(going.map(settle))
    }
  }
}

/**
 * Keep the renderer's last console errors, exceptions and Log entries (a
 * blocked or failed fetch is reported there, not to the page), so a harness
 * error can say what the renderer saw. Bounded: only the tail matters.
 */
async function collectRendererLog(app, keep = 40) {
  const lines = []
  const push = (s) => {
    lines.push(s.slice(0, 400))
    if (lines.length > keep) lines.shift()
  }
  onEvent(app, ({ method, params: p }) => {
    if (method === 'Log.entryAdded') {
      push(
        `log ${p.entry.level} ${p.entry.source}: ${p.entry.text}${p.entry.url ? ` (${p.entry.url})` : ''}`
      )
    } else if (method === 'Runtime.exceptionThrown') {
      const d = p.exceptionDetails
      push(`exception: ${d.exception?.description ?? d.text}`)
    } else if (
      method === 'Runtime.consoleAPICalled' &&
      (p.type === 'error' || p.type === 'warning')
    ) {
      push(`console.${p.type}: ${p.args.map((a) => a.value ?? a.description ?? a.type).join(' ')}`)
    }
  })
  await app.send('Log.enable')
  await app.send('Runtime.enable')
  return lines
}

/**
 * The driver's hands and eyes on one app. *targets* are the selectors a
 * failure report describes; *stubState()* is printed with it.
 */
export async function createPage(app, { targets = [], stubState = () => null } = {}) {
  const rendererLog = await collectRendererLog(app)
  let lastClick = null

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

  /**
   * One key press. *held* adds that many auto-repeat keydowns before the
   * keyup, *every* ms apart (Chromium marks them `repeat`, as a real held key).
   */
  const press = async (k, { ctrl = false, shift = false, held = 0, every = 60 } = {}) => {
    const { text: typed, ...spec } = keySpec(k)
    const key = {
      ...spec,
      modifiers: (spec.modifiers ?? 0) | (ctrl ? 2 : 0) | (shift ? 8 : 0)
    }
    // A Ctrl chord types nothing.
    const down =
      typed && !ctrl ? { type: 'keyDown', ...key, text: typed } : { type: 'rawKeyDown', ...key }
    await app.send('Input.dispatchKeyEvent', down)
    for (let i = 0; i < held; i++) {
      await sleep(every)
      await app.send('Input.dispatchKeyEvent', { ...down, autoRepeat: true })
    }
    await app.send('Input.dispatchKeyEvent', { type: 'keyUp', ...key })
    await sleep(150)
  }

  /** Replace what the focused text field holds, as select-all and typing would. */
  const typeOver = async (text) => {
    await app.call(() => (document.activeElement.select(), true))
    await app.send('Input.insertText', { text })
  }

  /**
   * Print what the page looked like when a wait gave up, so the failure names
   * its cause: the view, the targets' state, what the last click hit, what the
   * stub saw, and what the renderer logged.
   */
  const dumpState = async (why) => {
    let page
    try {
      page = await app.call((selectors) => {
        const desc = (el) =>
          el
            ? `${el.tagName.toLowerCase()}${el.className ? `.${String(el.className).trim().split(/\s+/).join('.')}` : ''}`
            : null
        const visible = (el) => {
          const b = el.getBoundingClientRect()
          return b.width > 0 && b.height > 0
        }
        const texts = (nodes, n) =>
          [...nodes]
            .filter(visible)
            .map((e) => e.textContent.trim() || e.getAttribute('aria-label') || desc(e))
            .slice(0, n)
        const target = (selector) => {
          const el = document.querySelector(selector)
          if (!el) return null
          const r = el.getBoundingClientRect()
          return {
            text: el.textContent.trim().slice(0, 200),
            class: el.className,
            disabled: el.disabled,
            rect: { x: r.x, y: r.y, w: r.width, h: r.height },
            atCentre: desc(document.elementFromPoint(r.x + r.width / 2, r.y + r.height / 2))
          }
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
          targets: Object.fromEntries(selectors.map((s) => [s, target(s)])),
          dialogs: [...document.querySelectorAll('[role="dialog"], .modal')].map(desc),
          buttons: texts(document.querySelectorAll('button'), 40),
          errors: texts(document.querySelectorAll('[role="alert"], .toast, [class*="error"]'), 10),
          activeElement: desc(document.activeElement)
        }
      }, targets)
    } catch (e) {
      page = `could not read the page: ${e.message}`
    }
    console.log(`      --- state when giving up: ${why}`)
    console.log(`      page: ${JSON.stringify(page)}`)
    console.log(`      last click: ${JSON.stringify(lastClick)}`)
    console.log(`      stub: ${JSON.stringify(stubState())}`)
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
        // As a user would: a row below the fold is scrolled to first.
        el?.scrollIntoView({ block: 'nearest', behavior: 'instant' })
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
    const mouse = (type, extra) =>
      app.send('Input.dispatchMouseEvent', { type, x: at.x, y: at.y, ...extra })
    await mouse('mouseMoved', { button: 'none' })
    for (const type of ['mousePressed', 'mouseReleased']) {
      await mouse(type, { button: 'left', clickCount: 1 })
    }
  }

  const text = (sel) => app.call((s) => document.querySelector(s)?.textContent.trim() ?? null, sel)
  const exists = (sel) => app.call((s) => !!document.querySelector(s), sel)

  /**
   * Wait for the app after a reload. The splash covers it until ~1.5 s after
   * the daemon connects (App.tsx, a timer: nothing offline holds it).
   * el.click() reaches through it and real mouse input does not.
   */
  const ready = async () => {
    const tabs = "document.querySelectorAll('.view-tabs__group--left button').length >= 3"
    await app.waitFor(tabs, 'the view tabs', 60000)
    if (!(await until(async () => !(await exists('.splash-screen')), 15000))) {
      await giveUp('the splash screen never cleared after the reload')
    }
  }

  /**
   * Record every keydown at the window (bubbling, where App's shortcuts
   * listen) and at the document (capturing, which proves it was delivered).
   * A reload drops the spies.
   */
  const spyKeys = () =>
    app.call(() => {
      if (!globalThis.__kampWinKeys) {
        window.addEventListener('keydown', (e) => globalThis.__kampWinKeys.push(e.key))
        document.addEventListener('keydown', (e) => globalThis.__kampDocKeys.push(e.key), true)
      }
      globalThis.__kampWinKeys = []
      globalThis.__kampDocKeys = []
      return true
    })
  const spiedKeys = () =>
    app.call(() => ({ window: globalThis.__kampWinKeys, document: globalThis.__kampDocKeys }))

  /** Run one check; an exception is a FAIL with its message, never a crash. */
  const step = async (name, fn) => {
    try {
      const { ok, detail } = await fn()
      check(ok, name, detail)
    } catch (e) {
      check(false, name, `error: ${e.message}`)
    }
  }

  return {
    until,
    press,
    typeOver,
    giveUp,
    realClick,
    text,
    exists,
    ready,
    spyKeys,
    spiedKeys,
    step
  }
}
