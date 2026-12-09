// KAMP-778: run the Now Playing GPU variants unattended over the DevTools Protocol.
//
// Start the app with diagnostics and a debugging port, open Now Playing, start music:
//   $env:KAMP_DIAGNOSTICS = '1'
//   cd kamp_ui; npx electron-vite preview -- --remote-debugging-port=9222
// Then, from the repo root:
//   node scripts/drive_gpu_measure.mjs [outDir] [--only name,name] [--seconds 60]
//
// Each variant writes the background choice and art visibility into the same
// localStorage keys the picker uses, reloads the renderer (playback lives in the
// daemon, so music keeps going), applies its __kampGL.tune() knobs, lets it settle,
// then runs sample_gpu_windows.ps1. Every knob a variant depends on is passed
// explicitly, because tune() is lost on reload (KAMP-777). The user's own choices
// are restored at the end.

import { spawnSync } from 'node:child_process'
import { join, dirname } from 'node:path'
import { fileURLToPath } from 'node:url'
import { tmpdir } from 'node:os'

const PORT = 9222
const ANIM_KEY = 'kamp:nowplaying-animation'
const LEGACY_KEY = 'kamp:nowplaying-glow-enabled'
const ART_KEY = 'kamp:nowplaying-art-visible'
const SETTLE_MS = 8000

const VARIANTS = [
  { name: 'none', anim: 'none' },
  { name: 'reference', anim: 'none', reference: true },
  { name: 'bokeh', anim: 'bokeh', tune: { scale: 0.25, blur: 28 } },
  { name: 'bokeh-blur0', anim: 'bokeh', tune: { scale: 0.25, blur: 0 } },
  { name: 'borealis', anim: 'borealis', tune: { scale: 0.25, fps: 30 } },
  { name: 'borealis-art', anim: 'borealis', art: true, tune: { scale: 0.25, fps: 30 } },
  { name: 'borealis-s0125', anim: 'borealis', tune: { scale: 0.125, fps: 30 } },
  { name: 'borealis-fps15', anim: 'borealis', tune: { scale: 0.25, fps: 15 } },
  { name: 'chapel', anim: 'chapel' },
  { name: 'halation', anim: 'halation' },
  { name: 'tannhauser', anim: 'tannhauser' },
  { name: 'castalia', anim: 'castalia' }
]

const args = process.argv.slice(2)
const flag = (n) => {
  const i = args.indexOf(n)
  return i >= 0 ? args.splice(i, 2)[1] : undefined
}
const only = flag('--only')?.split(',')
const seconds = Number(flag('--seconds') ?? 60)
const outDir = args[0] ?? join(tmpdir(), 'kamp-778')
const sampler = join(dirname(fileURLToPath(import.meta.url)), 'sample_gpu_windows.ps1')
const sleep = (ms) => new Promise((r) => setTimeout(r, ms))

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

async function waitFor(evaluate, expression, what, ms = 20000) {
  const end = Date.now() + ms
  while (Date.now() < end) {
    try {
      if (await evaluate(expression)) return
    } catch {
      // The page is mid-reload; the context comes back shortly.
    }
    await sleep(250)
  }
  throw new Error(`timed out waiting for ${what}`)
}

async function load(cdp, anim, artVisible) {
  const js = JSON.stringify
  await cdp.evaluate(
    `localStorage.setItem(${js(ANIM_KEY)}, ${js(anim)});` +
      `localStorage.setItem(${js(LEGACY_KEY)}, ${js(anim === 'none' ? 'false' : 'true')});` +
      `localStorage.setItem(${js(ART_KEY)}, ${js(String(artVisible))}); true`
  )
  await cdp.send('Page.reload', { ignoreCache: false })
  await sleep(500)
  await waitFor(cdp.evaluate, '!!window.__kampGL', '__kampGL (is KAMP_DIAGNOSTICS=1 set?)')
  await waitFor(
    cdp.evaluate,
    // .now-playing renders only with a track loaded (.now-playing-empty otherwise).
    "!!document.querySelector('.now-playing')",
    'the Now Playing view with a track loaded (open it and start music first)'
  )
  if (anim !== 'none') {
    try {
      await waitFor(cdp.evaluate, '!!window.__kampGL.stats()', `${anim} to register with __kampGL`, 6000)
    } catch {
      // A shader that can't get a context (KAMP_DISABLE_GPU) mounts the static
      // gradient, which registers nothing. Measure that rather than abort.
      const el = await cdp.evaluate(
        "(() => { const e = document.querySelector('.now-playing-backdrop'); return e ? e.tagName : 'none' })()"
      )
      console.log(`   ${anim} registered no engine; backdrop is ${el} (DIV = static fallback)`)
    }
  }
}

async function main() {
  const cdp = await connect()
  // Same window for every variant: maximise it (best effort; the Browser domain
  // may be unavailable on a page session, then the user's size is kept).
  try {
    const { result } = await cdp.send('Browser.getWindowForTarget')
    if (result) await cdp.send('Browser.setWindowBounds', { windowId: result.windowId, bounds: { windowState: 'maximized' } })
  } catch {
    // keep the current size
  }
  console.log('waiting for Now Playing with a track loaded...')
  await waitFor(cdp.evaluate, "!!document.querySelector('.now-playing')", 'Now Playing with a track loaded', 300000)
  const saved = await cdp.evaluate(
    `JSON.stringify([${[ANIM_KEY, LEGACY_KEY, ART_KEY].map((k) => `localStorage.getItem('${k}')`).join(',')}])`
  )
  console.log(`renderer: ${await cdp.evaluate(
    "(() => { const gl = document.createElement('canvas').getContext('webgl'); const x = gl && gl.getExtension('WEBGL_debug_renderer_info'); return x ? gl.getParameter(x.UNMASKED_RENDERER_WEBGL) : 'n/a' })()"
  )}`)
  console.log(`devicePixelRatio: ${await cdp.evaluate('devicePixelRatio')}, window: ${await cdp.evaluate('innerWidth + "x" + innerHeight')}`)

  const todo = only ? VARIANTS.filter((v) => only.includes(v.name)) : VARIANTS
  try {
    for (const v of todo) {
      await load(cdp, v.anim, !!v.art)
      if (v.reference) {
        await cdp.evaluate('window.__kampGL.reference(); true')
        await waitFor(cdp.evaluate, '!!window.__kampGL.stats()', 'the reference background')
      }
      if (v.tune) await cdp.evaluate(`window.__kampGL.tune(${JSON.stringify(v.tune)}); true`)
      // (tune() on a fallen-back shader only warns: no engine is registered.)
      await sleep(SETTLE_MS)
      // The first stats() call resets its counters, so the second one, after the
      // run, reports the frame rate the run actually drew at.
      const before = await cdp.evaluate('JSON.stringify(window.__kampGL.stats() ?? null)')
      console.log(`\n== ${v.name}: ${before}`)
      const r = spawnSync(
        'powershell',
        ['-NoProfile', '-ExecutionPolicy', 'Bypass', '-File', sampler, '-Variant', v.name, '-Seconds', String(seconds), '-OutDir', outDir],
        { stdio: 'inherit' }
      )
      if (r.status !== 0) throw new Error(`sampler failed for ${v.name}`)
      console.log(`   after: ${await cdp.evaluate('JSON.stringify(window.__kampGL.stats() ?? null)')}`)
      if (v.reference) await cdp.evaluate('window.__kampGL.clear(); true')
    }
  } finally {
    const [anim, legacy, art] = JSON.parse(saved)
    const restore = (k, val) => (val === null ? `localStorage.removeItem('${k}')` : `localStorage.setItem('${k}', ${JSON.stringify(val)})`)
    await cdp.evaluate(`${restore(ANIM_KEY, anim)}; ${restore(LEGACY_KEY, legacy)}; ${restore(ART_KEY, art)}; true`)
    await cdp.send('Page.reload', {})
    cdp.ws.close()
  }
  spawnSync('powershell', ['-NoProfile', '-ExecutionPolicy', 'Bypass', '-File', sampler, '-Summarize', '-OutDir', outDir], { stdio: 'inherit' })
}

main().catch((e) => {
  console.error(e.message)
  process.exit(1)
})
