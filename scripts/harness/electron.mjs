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

import { spawn, spawnSync } from 'node:child_process'
import {
  appendFileSync,
  closeSync,
  existsSync,
  mkdirSync,
  openSync,
  readFileSync,
  realpathSync,
  writeFileSync
} from 'node:fs'
import { createConnection, createServer as createNetServer } from 'node:net'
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
  let path
  try {
    // Decodes %7E / %20. `windows` follows *platform*, not the host, so the
    // Windows rules (a host-less file:///elsewhere/... is invalid) are testable
    // anywhere. An invalid URL must mean "not Kamp", never a throw: connectCdp
    // runs this inside Array.find, and a throw hid the real page behind it.
    path = fileURLToPath(u, { windows: platform === 'win32' })
  } catch {
    return false
  }
  const expected = canonical(join(uiDir, 'out', 'renderer', 'index.html'), platform)
  return canonical(path, platform) === expected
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

// ------------------------------------------------------------------ processes

/** True if something accepts TCP connections on 127.0.0.1:*port*. */
export function portListening(port) {
  return new Promise((res) => {
    const s = createConnection({ port, host: '127.0.0.1' })
    s.once('connect', () => (s.destroy(), res(true)))
    s.once('error', () => res(false))
  })
}

/** A port nothing listens on right now (the OS picks it). Never 9222. */
export function freePort() {
  return new Promise((res, rej) => {
    const s = createNetServer()
    s.once('error', rej)
    s.listen(0, '127.0.0.1', () => {
      const { port } = s.address()
      s.close(() => res(port))
    })
  })
}

async function until(probe, what, ms, interval = 200) {
  const end = Date.now() + ms
  while (Date.now() < end) {
    if (await probe()) return
    await sleep(interval)
  }
  throw new Error(`timed out after ${ms} ms waiting for ${what}`)
}

function groupAlive(pid) {
  try {
    process.kill(-pid, 0)
    return true
  } catch (e) {
    return e.code === 'EPERM'
  }
}

/**
 * Take down *child* and everything it started: electron-vite, Electron and
 * Chromium's helpers. POSIX: the child was spawned `detached`, so it leads
 * its own process group; SIGTERM the group, then SIGKILL it, then wait until
 * the group is empty. Windows has no group signal: `taskkill /T /F` walks the
 * parent/child tree.
 */
export async function killTree(child, platform = process.platform, { graceMs = 3000, timeoutMs = 15000 } = {}) {
  if (!child?.pid) return
  const exited = () => child.exitCode !== null || child.signalCode !== null
  if (platform === 'win32') {
    if (!exited()) spawnSync('taskkill', ['/T', '/F', '/PID', String(child.pid)], { windowsHide: true })
    await until(async () => !pidAlive(child.pid), `pid ${child.pid} to exit`, timeoutMs, 100)
    return
  }
  const signalGroup = (sig) => {
    try {
      process.kill(-child.pid, sig)
    } catch {
      // the group is already gone
    }
  }
  signalGroup('SIGTERM')
  const end = Date.now() + graceMs
  while (groupAlive(child.pid) && Date.now() < end) await sleep(100)
  // Always follow with SIGKILL: the leader may have exited while a Chromium
  // helper ignored SIGTERM.
  signalGroup('SIGKILL')
  await until(async () => !groupAlive(child.pid), `process group ${child.pid} to empty`, timeoutMs, 100)
}

/**
 * Wait for Chromium to create `Local Storage` in the scratch profile. If it
 * never does, Electron ignored --user-data-dir and is writing the user's real
 * profile, so refuse before a single localStorage write is driven (KAMP-795).
 */
export async function waitForLocalStorage(userDataDir, ms = 60000) {
  const dir = join(userDataDir, 'Local Storage')
  try {
    await until(async () => existsSync(dir), dir, ms)
  } catch {
    throw new HarnessRefused(
      `Chromium did not create ${dir} within ${ms} ms: Electron may have ignored --user-data-dir,` +
        ' so nothing is driven (the real localStorage must not be touched)'
    )
  }
}

/** Pids of Electron's own processes, from the browser endpoint (best effort). */
async function browserPids(port, { fetchImpl = fetch, WebSocketImpl = WebSocket, timeoutMs = 5000 } = {}) {
  const version = await (await fetchImpl(`http://127.0.0.1:${port}/json/version`)).json()
  const ws = new WebSocketImpl(version.webSocketDebuggerUrl)
  try {
    return await new Promise((res, rej) => {
      const timer = setTimeout(() => rej(new Error('SystemInfo.getProcessInfo timed out')), timeoutMs)
      ws.onopen = () => ws.send(JSON.stringify({ id: 1, method: 'SystemInfo.getProcessInfo' }))
      ws.onerror = () => rej(new Error('browser endpoint refused'))
      ws.onmessage = (m) => {
        const msg = JSON.parse(m.data)
        if (msg.id !== 1) return
        clearTimeout(timer)
        res((msg.result?.processInfo ?? []).map((p) => p.id).filter(Number.isInteger))
      }
    })
  } finally {
    ws.close()
  }
}

function writePidFile(handoff, record) {
  writeFileSync(handoff.electron_pid_file, JSON.stringify(record))
}

// ------------------------------------------------------------------ launch

/**
 * Launch this tree's Kamp against the proven harness daemon and connect.
 *
 * Order matters, and the tests pin it: prove the daemon, check the CDP port
 * is free, spawn, record the pids (Python kills them if this process dies
 * hard), wait for CDP, wait for scratch `Local Storage`, connect to the Kamp
 * page, then prove the daemon again now the page is up. A refusal before the
 * spawn means nothing was started; after it, the app is closed first.
 */
export async function launchKamp(handoff, opts = {}) {
  const {
    env = process.env,
    platform = process.platform,
    spawnImpl = spawn,
    prove = () => proveHarnessDaemon(handoff, opts),
    listening = portListening,
    connect = (port) => connectCdp(port, { uiDir: handoff.ui_dir, ...opts }),
    pidsOf = (port) => browserPids(port, opts),
    killTreeImpl = killTree,
    argsImpl = electronArgs,
    cdpTimeoutMs = 120000,
    localStorageTimeoutMs = 60000,
    log = console.log
  } = opts

  await prove()
  const cdpPort = opts.cdpPort ?? (await freePort())
  if (await listening(cdpPort)) throw new HarnessRefused(`CDP port ${cdpPort} already has a listener`)

  const electronVite = join(handoff.ui_dir, 'node_modules', 'electron-vite', 'bin', 'electron-vite.js')
  if (!opts.spawnImpl && !existsSync(electronVite)) {
    throw new Error(`${electronVite} not found: run npm ci in ${handoff.ui_dir}`)
  }
  mkdirSync(handoff.logs, { recursive: true })
  const out = openSync(join(handoff.logs, 'electron.out'), 'a')
  // process.execPath + the .js entry, not node_modules/.bin's .cmd shim, which
  // Windows can only start through a shell.
  const child = spawnImpl(
    process.execPath,
    [electronVite, ...argsImpl({ cdpPort, userDataDir: handoff.user_data_dir, platform })],
    {
      cwd: handoff.ui_dir,
      env: scrubEnv(env),
      detached: platform !== 'win32', // its own process group, killed as one
      stdio: ['ignore', out, out],
      windowsHide: true
    }
  )
  closeSync(out)
  const record = { launcher_pid: child.pid, pgid: platform === 'win32' ? null : child.pid, cdp_port: cdpPort, electron_pids: [] }
  writePidFile(handoff, record)
  log(`electron-vite pid ${child.pid}, CDP port ${cdpPort}, profile ${handoff.user_data_dir}`)

  let cdp = null
  let closed = false
  const close = async () => {
    if (closed) return
    closed = true
    if (cdp) {
      // Never await Browser.close: Chromium drops the socket before replying.
      try {
        cdp.fire('Browser.close')
      } catch {
        // already gone; the kill below does the work
      }
      await sleep(1000)
      cdp.close()
    }
    await killTreeImpl(child, platform)
    if (platform === 'win32') {
      for (const pid of record.electron_pids) {
        if (pidAlive(pid)) spawnSync('taskkill', ['/T', '/F', '/PID', String(pid)], { windowsHide: true })
      }
    }
    await until(async () => !(await listening(cdpPort)), `CDP port ${cdpPort} to free`, 15000)
    // Kept, marked closed: Python still reads the CDP port to check it is
    // free, but kills nothing it lists (those pids may have been reused).
    writePidFile(handoff, { ...record, closed: true })
  }

  try {
    const exited = () => child.exitCode !== null && child.exitCode !== undefined
    await until(
      async () => {
        if (exited()) throw new Error(`electron-vite exited with ${child.exitCode}; see ${join(handoff.logs, 'electron.out')}`)
        return listening(cdpPort)
      },
      `Electron's CDP port ${cdpPort}`,
      cdpTimeoutMs
    )
    await waitForLocalStorage(handoff.user_data_dir, localStorageTimeoutMs)
    cdp = await connect(cdpPort)
    try {
      record.electron_pids = await pidsOf(cdpPort)
      writePidFile(handoff, record)
    } catch (e) {
      log(`note: Electron's own pids unknown (${e.message}); teardown relies on the process tree`)
    }
    await prove()
  } catch (e) {
    await close().catch((err) => log(`teardown after a failed launch: ${err.message}`))
    throw e
  }

  return {
    ...cdp,
    handoff,
    cdpPort,
    child,
    /** The harness daemon's API with the scratch token: `{status, body}`. */
    api: async (path, init = {}) => {
      const r = await fetch(`http://127.0.0.1:${DEFAULT_PORT}${path}`, {
        ...init,
        headers: { 'Content-Type': 'application/json', 'X-Kamp-Token': readToken(handoff), ...(init.headers ?? {}) }
      })
      const json = r.headers.get('content-type')?.includes('json')
      return { status: r.status, body: json ? await r.json() : null }
    },
    close
  }
}

// ------------------------------------------------------------------ checks

const checks = { file: null, passed: 0, failed: 0 }

/** Test seam: forget recorded checks and the results file. */
export function resetChecks() {
  Object.assign(checks, { file: null, passed: 0, failed: 0 })
}

/**
 * Record one check: print PASS/FAIL and append it to the handoff's results
 * file, which Python reads back as an Outcome. Names must be unique and
 * stable: a control pins them.
 */
export function check(ok, name, detail = '') {
  const result = ok ? 'PASS' : 'FAIL'
  console.log(`${result}  ${name}${detail ? `  (${detail})` : ''}`)
  if (ok) checks.passed++
  else checks.failed++
  if (checks.file) appendFileSync(checks.file, `${JSON.stringify({ name, result, detail: String(detail) })}\n`)
}

/** Exit 0 if every check passed, 1 if any failed, 2 if none ran at all. */
export function finish({ exit = (c) => process.exit(c), log = console.log } = {}) {
  const total = checks.passed + checks.failed
  if (total === 0) {
    log('HARNESS ERROR: no checks were recorded')
    return exit(EXIT.error)
  }
  log(checks.failed ? `\n${checks.failed} CHECK(S) FAILED` : `\nALL ${total} CHECKS PASSED`)
  return exit(checks.failed ? EXIT.fail : EXIT.pass)
}

// ------------------------------------------------------------------ entry point

/**
 * Run *fn(app)* against a freshly launched Kamp, then always close it.
 *
 * Never throws: a refusal exits 3 and any other error exits 2, after the
 * app is closed, so neither can be mistaken for a check that FAILed. SIGINT
 * and SIGTERM close the app too, so a stopped run leaves nothing holding the
 * CDP port. `opts` carries test seams (env, fetchImpl, exit, log, launch)
 * and launch options (cdpPort, timeouts).
 */
export async function withKamp(fn, opts = {}) {
  const { env = process.env, exit = (c) => process.exit(c), log = console.error, launch = launchKamp } = opts
  let app = null
  let code = null
  const onSignal = (sig) => {
    log(`${sig}: closing Kamp`)
    Promise.resolve(app?.close())
      .catch(() => {})
      .finally(() => exit(EXIT.error))
  }
  const signals = opts.signals === false ? [] : ['SIGINT', 'SIGTERM']
  for (const sig of signals) process.on(sig, onSignal)
  try {
    const handoff = readHandoff(env, opts)
    checks.file = handoff.results_file
    app = await launch(handoff, opts)
    await fn(app)
  } catch (e) {
    code = e instanceof HarnessRefused ? EXIT.refused : EXIT.error
    // A refusal is a decision, not a bug: its message is the whole story.
    log(e instanceof HarnessRefused ? `REFUSED: ${e.message}` : `HARNESS ERROR: ${e.stack ?? e.message}`)
  } finally {
    try {
      await app?.close()
    } catch (e) {
      log(`HARNESS ERROR: teardown: ${e.message}`)
      code = code ?? EXIT.error
    }
    for (const sig of signals) process.off(sig, onSignal)
  }
  if (code !== null) exit(code)
}
