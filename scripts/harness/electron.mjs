// KAMP-817: drive the real Kamp renderer over CDP, against a harness daemon.
//
// A renderer driver imports this module and is started by the Python side,
// never by hand:
//
//   python -m scripts.harness electron -- node my_driver.mjs
//
// Python starts an IsolatedDaemon on 47483 (the renderer is hard-wired to it),
// proves it is guarded, and writes a handoff file. This module refuses unless
// the handoff is complete and the listener on 47483 answers like the daemon
// Python started; then it launches `electron-vite preview` on a scratch
// --user-data-dir with a free CDP port, and only drives the page once Chromium
// has created `Local Storage` in that scratch profile.
//
// Plain ESM with no dependencies (Node 22+: global fetch and WebSocket).

import { existsSync, readFileSync, realpathSync } from 'node:fs'
import { dirname, basename, isAbsolute, join, relative, sep } from 'node:path'
import { fileURLToPath } from 'node:url'

if (typeof WebSocket === 'undefined') {
  throw new Error('scripts/harness/electron.mjs needs Node 22+ (global WebSocket)')
}

/** The port the renderer, preload, CSP and Electron main are hard-wired to. */
export const DEFAULT_PORT = 47483

/**
 * Driver exit codes. Python maps 0/1 to check outcomes, 2 to a harness error
 * and 3 to a refusal: neither of the last two is ever a FAIL, so a control
 * can't "fail as expected" by crashing or by refusing to start.
 */
export const EXIT = Object.freeze({ pass: 0, fail: 1, error: 2, refused: 3 })

/** Guards sitecustomize must report in the daemon's own marker (KAMP-815). */
const REQUIRED_GUARDS = ['state_dir', 'keychain', 'keyring', 'network', 'playback']

/** Handoff fields that must be absolute paths inside the scratch root. */
const SCRATCH_PATHS = [
  'state_dir',
  'token_file',
  'marker',
  'user_data_dir',
  'results_file',
  'electron_pid_file',
  'logs'
]

/** The harness refused to start: nothing was driven, and that is not a FAIL. */
export class HarnessRefused extends Error {
  constructor(message) {
    super(message)
    this.name = 'HarnessRefused'
  }
}

// ------------------------------------------------------------------ env / args

/**
 * The environment for electron-vite and Electron. A VS Code terminal exports
 * ELECTRON_RUN_AS_NODE, which turns Electron into plain Node (KAMP-786).
 * electron-vite sets its own ELECTRON_* after this, so scrubbing is safe.
 */
export function scrubEnv(env) {
  return Object.fromEntries(
    Object.entries(env).filter(([k]) => !k.startsWith('ELECTRON_') && !k.startsWith('VSCODE_'))
  )
}

/**
 * electron-vite's argv. Everything after `--` reaches Electron. The scratch
 * profile is the guard for the user's real localStorage; the keychain flags
 * keep Chromium's "Kamp Safe Storage" lookup off the real keychain/keyring.
 */
export function electronArgs({ cdpPort, userDataDir, platform = process.platform }) {
  const args = [
    'preview',
    '--skipBuild',
    '--',
    `--remote-debugging-port=${cdpPort}`,
    `--user-data-dir=${userDataDir}`
  ]
  if (platform === 'darwin') args.push('--use-mock-keychain')
  if (platform === 'linux') args.push('--password-store=basic')
  return args
}

// ------------------------------------------------------------------ handoff

/**
 * A path in canonical form for comparison: symlinks resolved (macOS /tmp is
 * /private/tmp) through the nearest existing ancestor, and case-folded where
 * the file system is case-insensitive (APFS, NTFS), so `Kamp` and `kamp`
 * can't slip past each other.
 */
function canonical(p, platform = process.platform) {
  let head = p
  const tail = []
  while (!existsSync(head)) {
    const parent = dirname(head)
    if (parent === head) break
    tail.unshift(basename(head))
    head = parent
  }
  let out = existsSync(head) ? realpathSync.native(head) : head
  if (tail.length) out = join(out, ...tail)
  return platform === 'darwin' || platform === 'win32' ? out.toLowerCase() : out
}

/** True when *child* is *parent* or lies inside it (both canonical). */
function within(child, parent) {
  const rel = relative(parent, child)
  return rel === '' || (!rel.startsWith(`..${sep}`) && rel !== '..' && !isAbsolute(rel))
}

function pidAlive(pid) {
  try {
    process.kill(pid, 0)
    return true
  } catch (e) {
    return e.code === 'EPERM' // exists, owned by someone else
  }
}

/**
 * Read and validate the handoff Python wrote. Makes no network call: every
 * refusal here happens before anything is sent to 47483.
 */
export function readHandoff(env = process.env, { platform = process.platform } = {}) {
  const refuse = (why) => {
    throw new HarnessRefused(
      `${why}. Start renderer drivers with \`python -m scripts.harness electron -- node <driver>\`` +
        ' (see scripts/harness/README.md); never against a running Kamp.'
    )
  }
  const file = env.KAMP_HARNESS_HANDOFF
  if (!file) refuse('KAMP_HARNESS_HANDOFF is not set')
  if (!existsSync(file)) refuse(`handoff ${file} does not exist`)
  let h
  try {
    h = JSON.parse(readFileSync(file, 'utf8'))
  } catch (e) {
    refuse(`handoff ${file} is not JSON (${e.message})`)
  }
  if (h.version !== 1) refuse(`handoff version ${h.version} is not 1`)
  if (h.port !== DEFAULT_PORT) refuse(`handoff port ${h.port} is not ${DEFAULT_PORT}`)
  for (const key of ['scratch', 'real_user_data_dir', 'ui_dir', ...SCRATCH_PATHS]) {
    if (typeof h[key] !== 'string' || !isAbsolute(h[key])) refuse(`handoff ${key} is not an absolute path`)
  }
  const scratch = canonical(h.scratch, platform)
  for (const key of SCRATCH_PATHS) {
    if (!within(canonical(h[key], platform), scratch)) refuse(`handoff ${key} ${h[key]} is outside scratch ${h.scratch}`)
  }
  const ud = canonical(h.user_data_dir, platform)
  const real = canonical(h.real_user_data_dir, platform)
  if (within(ud, real) || within(real, ud)) {
    refuse(`user_data_dir ${h.user_data_dir} overlaps the real Electron profile ${h.real_user_data_dir}`)
  }
  if (!Number.isInteger(h.daemon_pid) || h.daemon_pid <= 0) refuse('handoff daemon_pid is not a pid')
  if (!existsSync(h.marker)) refuse(`no guard marker at ${h.marker}`)
  let marker
  try {
    marker = JSON.parse(readFileSync(h.marker, 'utf8'))
  } catch (e) {
    refuse(`guard marker ${h.marker} is not JSON (${e.message})`)
  }
  if (marker.pid !== h.daemon_pid) refuse(`guard marker is for pid ${marker.pid}, not the daemon ${h.daemon_pid}`)
  const missing = REQUIRED_GUARDS.filter((g) => !(marker.guards ?? []).includes(g))
  if (missing.length) refuse(`daemon ${h.daemon_pid} lacks guards ${missing.join(', ')}`)
  if (!pidAlive(h.daemon_pid)) refuse(`the harness daemon (pid ${h.daemon_pid}) is not running`)
  if (!existsSync(h.token_file)) refuse(`no scratch token at ${h.token_file}`)
  return h
}

// ------------------------------------------------------------------ ownership proof

const readToken = (h) => readFileSync(h.token_file, 'utf8').trim()

/**
 * Prove the listener on 47483 is the daemon Python started: the scratch
 * token gets exactly 200, and no token gets exactly 401. The user's real
 * daemon answers the scratch token with 401; a catch-all stand-in answers
 * both with 200. Anything else (5xx, a redirect, a timeout, no listener)
 * fails closed.
 *
 * What this does and does not promise: Python refused before starting
 * anything if 47483 already had a listener (a TCP connect, no HTTP). If the
 * user's Kamp grabbed the port since, these two requests reach it; it sees a
 * scratch token it rejects and a tokenless request, never a real credential,
 * and the harness refuses.
 *
 * `_port` is a test seam only (a stand-in on a free port). It is a function
 * parameter, never read from env or argv, so no driver can point the proof
 * somewhere else.
 */
export async function proveHarnessDaemon(
  handoff,
  { fetchImpl = fetch, _port = DEFAULT_PORT, timeoutMs = 5000, pidAlive: alive = pidAlive } = {}
) {
  if (!alive(handoff.daemon_pid)) {
    throw new HarnessRefused(`the harness daemon (pid ${handoff.daemon_pid}) is not running`)
  }
  const url = `http://127.0.0.1:${_port}/api/v1/player/state`
  const status = async (headers) => {
    try {
      const r = await fetchImpl(url, { headers, redirect: 'manual', signal: AbortSignal.timeout(timeoutMs) })
      await r.body?.cancel()
      return r.status
    } catch (e) {
      return `no answer (${e.name}: ${e.message})`
    }
  }
  const withToken = await status({ 'X-Kamp-Token': readToken(handoff) })
  if (withToken !== 200) {
    throw new HarnessRefused(
      `port ${_port} answered the scratch token with ${withToken}, not 200: it is not the harness daemon` +
        ' (your own Kamp answers 401)'
    )
  }
  const without = await status({})
  if (without !== 401) {
    throw new HarnessRefused(
      `port ${_port} answered a request without a token with ${without}, not 401: not a token-checking Kamp daemon`
    )
  }
}

// ------------------------------------------------------------------ CDP client

export const sleep = (ms) => new Promise((r) => setTimeout(r, ms))

/**
 * True when *url* is this tree's packaged renderer (`out/renderer/index.html`
 * under *uiDir*, as `loadFile` opens it). Hash and query are ignored. This is
 * what keeps a driver off another Chromium that happens to expose CDP.
 */
export function isKampPage(url, uiDir, platform = process.platform) {
  let u
  try {
    u = new URL(url)
  } catch {
    return false
  }
  if (u.protocol !== 'file:') return false
  u.hash = ''
  u.search = ''
  const expected = canonical(join(uiDir, 'out', 'renderer', 'index.html'), platform)
  return canonical(fileURLToPath(u), platform) === expected
}

/**
 * Connect to this tree's Kamp page on *port* and return a small client.
 *
 * Every request has a timeout: Chromium drops some replies (it closes the
 * socket before answering Browser.close), and a hung await looks like a stuck
 * check. `fire` is for exactly those fire-and-forget commands.
 */
export async function connectCdp(
  port,
  {
    uiDir,
    WebSocketImpl = WebSocket,
    fetchImpl = fetch,
    timeoutMs = 60000,
    sendTimeoutMs = 30000,
    log = console.log
  } = {}
) {
  const end = Date.now() + timeoutMs
  let page = null
  let seen = []
  while (!page && Date.now() < end) {
    try {
      const r = await fetchImpl(`http://127.0.0.1:${port}/json/list`)
      seen = (await r.json()).filter((t) => t.type === 'page')
      page = seen.find((t) => isKampPage(t.url, uiDir)) ?? null
    } catch {
      // Chromium not answering yet
    }
    if (!page) await sleep(250)
  }
  if (!page) {
    throw new HarnessRefused(
      `no CDP page on port ${port} is ${uiDir}'s renderer (pages: ${seen.map((t) => t.url).join(', ') || 'none'})`
    )
  }

  const ws = new WebSocketImpl(page.webSocketDebuggerUrl)
  await new Promise((res, rej) => {
    ws.onopen = res
    ws.onerror = () => rej(new Error(`could not open ${page.webSocketDebuggerUrl}`))
  })
  let nextId = 0
  let closed = false
  const pending = new Map()
  ws.onmessage = (m) => {
    const msg = JSON.parse(m.data)
    const p = msg.id !== undefined && pending.get(msg.id)
    if (!p) return
    pending.delete(msg.id)
    clearTimeout(p.timer)
    if (msg.error) p.reject(new Error(`${p.method}: ${msg.error.message}`))
    else p.resolve(msg.result)
  }
  const failAll = () => {
    closed = true
    for (const p of pending.values()) {
      clearTimeout(p.timer)
      p.reject(new Error(`${p.method}: CDP socket closed`))
    }
    pending.clear()
  }
  ws.onclose = failAll
  ws.onerror = failAll

  const send = (method, params = {}, { timeoutMs: ms = sendTimeoutMs } = {}) =>
    new Promise((resolve, reject) => {
      if (closed) return reject(new Error(`${method}: CDP socket closed`))
      const id = ++nextId
      const timer = setTimeout(() => {
        pending.delete(id)
        reject(new Error(`${method} timed out after ${ms} ms`))
      }, ms)
      pending.set(id, { resolve, reject, timer, method })
      ws.send(JSON.stringify({ id, method, params }))
    })

  const fire = (method, params = {}) => {
    if (!closed) ws.send(JSON.stringify({ id: ++nextId, method, params }))
  }

  const unwrap = (r, what) => {
    if (r?.exceptionDetails) {
      const d = r.exceptionDetails
      throw new Error(`${what}: ${d.exception?.description ?? d.text}`)
    }
    return r?.result?.value
  }

  const evaluate = async (expression) =>
    unwrap(await send('Runtime.evaluate', { expression, awaitPromise: true, returnByValue: true }), expression)

  // Run *fn* in the page with *args* as real CDP arguments, never spliced
  // into source text, so values from the API can't become code.
  const call = async (fn, ...args) => {
    // A fresh handle per call: object ids die on every reload.
    const g = await send('Runtime.evaluate', { expression: 'globalThis' })
    const objectId = g?.result?.objectId
    if (!objectId) throw new Error('no page global to call on')
    const r = await send('Runtime.callFunctionOn', {
      objectId,
      functionDeclaration: fn.toString(),
      arguments: args.map((value) => ({ value })),
      awaitPromise: true,
      returnByValue: true
    })
    return unwrap(r, `call ${fn.name || 'function'}`)
  }

  const poll = async (probe, what, ms) => {
    const until = Date.now() + ms
    while (Date.now() < until) {
      try {
        if (await probe()) return true
      } catch {
        // mid-reload: the context is gone until the new document commits
      }
      await sleep(100)
    }
    log(`      timed out waiting for ${what}`)
    return false
  }
  const waitFor = (expression, what = expression, ms = 15000) => poll(() => evaluate(expression), what, ms)
  const waitForSelector = (selector, what = selector, ms = 15000) =>
    poll(() => call((s) => !!document.querySelector(s), selector), what, ms)

  const storage = {
    get: (key) => call((k) => localStorage.getItem(k), key),
    set: (key, value) =>
      call(
        (k, v) => {
          localStorage.setItem(k, v)
          return true
        },
        key,
        value
      ),
    remove: (key) =>
      call((k) => {
        localStorage.removeItem(k)
        return true
      }, key),
    /** `{key: value | null}` for *keys* (all keys when omitted). */
    snapshot: (keys = null) =>
      call((ks) => {
        const all = ks ?? Array.from({ length: localStorage.length }, (_, i) => localStorage.key(i))
        return Object.fromEntries(all.map((k) => [k, localStorage.getItem(k)]))
      }, keys),
    /** Put a snapshot back; a key that was absent (null) is removed. */
    restore: (snap) =>
      call((s) => {
        for (const [k, v] of Object.entries(s)) {
          if (v === null) localStorage.removeItem(k)
          else localStorage.setItem(k, v)
        }
        return true
      }, snap)
  }

  /**
   * Reload and wait for the new document. A reload drops every page global
   * (`__kampGL.tune()` included), so *afterLoad* is where to re-apply them.
   */
  const reload = async ({ afterLoad, timeoutMs: ms = 30000 } = {}) => {
    await call((m) => {
      globalThis.__kampHarnessDoc = m
      return true
    }, `${Date.now()}`)
    await send('Page.reload', {})
    const fresh = await waitFor(
      "globalThis.__kampHarnessDoc === undefined && document.readyState === 'complete'",
      'the reloaded document',
      ms
    )
    if (!fresh) throw new Error('the page did not reload')
    if (afterLoad) await afterLoad()
  }

  await send('Page.enable').catch(() => {})
  return {
    ws,
    url: page.url,
    send,
    fire,
    evaluate,
    call,
    waitFor,
    waitForSelector,
    storage,
    reload,
    close: () => {
      if (!closed) ws.close()
      failAll()
    }
  }
}

// ------------------------------------------------------------------ entry point

/**
 * Run *fn(app)* against a freshly launched Kamp, then always close it.
 *
 * Never throws: a refusal exits 3 and any other error exits 2, after the
 * app is closed, so neither can be mistaken for a check that FAILed.
 * `opts` carries test seams (env, fetchImpl, exit, log) and launch options.
 */
export async function withKamp(fn, opts = {}) {
  const { env = process.env, exit = (c) => process.exit(c), log = console.error } = opts
  let code = null
  try {
    readHandoff(env, opts)
    throw new Error('launch is not implemented yet')
  } catch (e) {
    code = e instanceof HarnessRefused ? EXIT.refused : EXIT.error
    log(`${e instanceof HarnessRefused ? 'REFUSED' : 'HARNESS ERROR'}: ${e.message}`)
  }
  if (code !== null) exit(code)
}
