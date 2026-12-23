// KAMP-817: unit tests for the Electron/CDP harness driver (electron.mjs).
//
// Run by `npm test` in kamp_ui (named as a literal path there, not a glob, so
// a moved or renamed file fails the run instead of passing with 0 tests).
// Nothing here starts Electron or talks to 47483: the network, the CDP socket
// and the processes are all fakes or local stand-ins on free ports.

import { test } from 'node:test'
import assert from 'node:assert/strict'
import { mkdtempSync, mkdirSync, writeFileSync, realpathSync } from 'node:fs'
import { tmpdir } from 'node:os'
import { join } from 'node:path'
import { spawnSync } from 'node:child_process'
import { createServer } from 'node:http'
import { pathToFileURL } from 'node:url'

import {
  DEFAULT_PORT,
  EXIT,
  HarnessRefused,
  connectCdp,
  electronArgs,
  proveHarnessDaemon,
  readHandoff,
  scrubEnv,
  withKamp
} from './electron.mjs'

// ------------------------------------------------------------------ fixtures

const REQUIRED_GUARDS = ['state_dir', 'keychain', 'keyring', 'network', 'playback']

/** A complete, valid handoff under a fresh scratch dir; `edit` mutates it. */
function fixture(edit = () => {}) {
  const root = realpathSync(mkdtempSync(join(tmpdir(), 'kamp-817-')))
  const scratch = join(root, 'scratch')
  const state = join(scratch, 'home', '.local', 'share', 'kamp')
  const markers = join(scratch, 'markers')
  mkdirSync(state, { recursive: true })
  mkdirSync(markers, { recursive: true })
  writeFileSync(join(state, '.token'), 'scratch-token\n')
  const daemonPid = process.pid // alive for the whole test
  const marker = join(markers, `harness-loaded.${daemonPid}`)
  writeFileSync(marker, JSON.stringify({ pid: daemonPid, ppid: 1, guards: REQUIRED_GUARDS }))
  const handoff = {
    version: 1,
    port: DEFAULT_PORT,
    scratch,
    state_dir: state,
    token_file: join(state, '.token'),
    daemon_pid: daemonPid,
    marker,
    user_data_dir: join(scratch, 'electron-user-data'),
    real_user_data_dir: join(root, 'real', 'Kamp'),
    ui_dir: join(root, 'kamp_ui'),
    results_file: join(scratch, 'results.jsonl'),
    electron_pid_file: join(scratch, 'electron.pid'),
    logs: join(scratch, 'harness-logs')
  }
  edit(handoff, { root, scratch, markers })
  const file = join(scratch, 'handoff.json')
  writeFileSync(file, JSON.stringify(handoff))
  return { handoff, file, root, scratch, env: { KAMP_HARNESS_HANDOFF: file } }
}

function deadPid() {
  // A child that has exited: its pid names no process (reuse within the test
  // is not a realistic concern).
  return spawnSync(process.execPath, ['-e', '0']).pid
}

// ------------------------------------------------------------------ scrubEnv / args

test('scrubEnv drops ELECTRON_* and VSCODE_* and keeps the rest', () => {
  const env = scrubEnv({
    ELECTRON_RUN_AS_NODE: '1',
    ELECTRON_FOO: 'x',
    VSCODE_PID: '42',
    PATH: '/bin',
    HOME: '/scratch/home',
    KAMP_HARNESS_HANDOFF: '/scratch/handoff.json'
  })
  assert.deepEqual(env, {
    PATH: '/bin',
    HOME: '/scratch/home',
    KAMP_HARNESS_HANDOFF: '/scratch/handoff.json'
  })
})

test('electronArgs passes the CDP port and scratch profile through electron-vite', () => {
  const args = electronArgs({ cdpPort: 9333, userDataDir: '/s/ud', platform: 'win32' })
  assert.deepEqual(args, [
    'preview',
    '--skipBuild',
    '--',
    '--remote-debugging-port=9333',
    '--user-data-dir=/s/ud'
  ])
})

test('electronArgs keeps Chromium off the Login Keychain on macOS only', () => {
  const mac = electronArgs({ cdpPort: 1, userDataDir: '/u', platform: 'darwin' })
  const linux = electronArgs({ cdpPort: 1, userDataDir: '/u', platform: 'linux' })
  assert.ok(mac.includes('--use-mock-keychain'))
  assert.ok(!linux.includes('--use-mock-keychain'))
  // Linux: no gnome-keyring/kwallet lookup either.
  assert.ok(linux.includes('--password-store=basic'))
  assert.ok(!mac.includes('--password-store=basic'))
})

// ------------------------------------------------------------------ readHandoff

test('a complete handoff is accepted (control for every refusal below)', () => {
  const { handoff, env } = fixture()
  const got = readHandoff(env)
  assert.equal(got.port, DEFAULT_PORT)
  assert.equal(got.daemon_pid, handoff.daemon_pid)
})

test('no KAMP_HARNESS_HANDOFF is refused with a pointer to the Python runner', () => {
  assert.throws(() => readHandoff({}), (e) => {
    assert.ok(e instanceof HarnessRefused)
    assert.match(e.message, /python -m scripts\.harness electron/)
    return true
  })
})

test('a handoff file that does not exist is refused', () => {
  assert.throws(() => readHandoff({ KAMP_HARNESS_HANDOFF: '/nonexistent/handoff.json' }), HarnessRefused)
})

const REFUSALS = {
  'a port other than 47483': (h) => (h.port = 48000),
  'a version other than 1': (h) => (h.version = 2),
  'a token file outside scratch': (h, { root }) => (h.token_file = join(root, '.token')),
  'a relative path': (h) => (h.results_file = 'results.jsonl'),
  'user_data_dir equal to the real one': (h) => (h.real_user_data_dir = h.user_data_dir),
  'user_data_dir inside the real one': (h) => (h.real_user_data_dir = h.scratch),
  'user_data_dir containing the real one': (h) =>
    (h.real_user_data_dir = join(h.user_data_dir, 'nested', 'Kamp')),
  'a missing marker': (h, { markers }) => (h.marker = join(markers, 'harness-loaded.1')),
  'a marker for another pid': (h) => (h.daemon_pid = h.daemon_pid + 100000),
  'a marker missing a guard': (h) =>
    writeFileSync(
      h.marker,
      JSON.stringify({ pid: h.daemon_pid, guards: REQUIRED_GUARDS.filter((g) => g !== 'keychain') })
    ),
  'a daemon pid that is not running': (h, { markers }) => {
    const pid = deadPid()
    h.daemon_pid = pid
    h.marker = join(markers, `harness-loaded.${pid}`)
    writeFileSync(h.marker, JSON.stringify({ pid, guards: REQUIRED_GUARDS }))
  }
}

for (const [name, edit] of Object.entries(REFUSALS)) {
  test(`refused: ${name}, before any network call`, async () => {
    const { env } = fixture(edit)
    assert.throws(() => readHandoff(env), HarnessRefused)
    // The public entry point refuses the same way and never reaches the
    // network or the driver body.
    let fetched = 0
    let ran = false
    let code = null
    await withKamp(
      async () => {
        ran = true
      },
      {
        env,
        fetchImpl: async () => {
          fetched++
          throw new Error('no network in a refusal')
        },
        exit: (c) => (code = c),
        log: () => {}
      }
    )
    assert.equal(fetched, 0)
    assert.equal(ran, false)
    assert.equal(code, EXIT.refused)
  })
}

// ------------------------------------------------------------------ ownership proof

/**
 * A stand-in for whatever holds the port: `respond(hasToken)` returns a
 * status, or 'hang' to never answer. Bound to a free port, never 47483.
 */
async function standIn(respond) {
  const server = createServer((req, res) => {
    const hasToken = req.headers['x-kamp-token'] === 'scratch-token'
    const status = respond(hasToken, req)
    if (status === 'hang') return
    res.writeHead(status, status === 302 ? { Location: 'http://127.0.0.1:9/' } : {})
    res.end('{}')
  })
  await new Promise((r) => server.listen(0, '127.0.0.1', r))
  return {
    port: server.address().port,
    close: () => {
      server.closeAllConnections()
      return new Promise((r) => server.close(r))
    }
  }
}

async function prove(respond, extra = {}) {
  const { handoff } = fixture()
  const s = await standIn(respond)
  try {
    await proveHarnessDaemon(handoff, { _port: s.port, timeoutMs: 500, ...extra })
    return 'accepted'
  } catch (e) {
    if (e instanceof HarnessRefused) return `refused: ${e.message}`
    throw e
  } finally {
    await s.close()
  }
}

test('a daemon that takes the scratch token and 401s without it is accepted', async () => {
  // The control for every refusal below: this is the real daemon's shape.
  assert.equal(await prove((hasToken) => (hasToken ? 200 : 401)), 'accepted')
})

test('a listener that rejects the scratch token is refused (the user’s own Kamp)', async () => {
  assert.match(await prove(() => 401), /^refused/)
})

test('a catch-all that answers 200 without a token is refused', async () => {
  assert.match(await prove(() => 200), /^refused/)
})

for (const status of [500, 302]) {
  test(`a listener answering ${status} is refused`, async () => {
    assert.match(await prove(() => status), /^refused/)
  })
}

test('a listener that never answers is refused after the timeout', async () => {
  assert.match(await prove(() => 'hang'), /^refused/)
})

test('nothing listening is refused', async () => {
  const { handoff } = fixture()
  const s = await standIn(() => 200)
  const port = s.port
  await s.close() // now nothing listens there
  await assert.rejects(proveHarnessDaemon(handoff, { _port: port, timeoutMs: 500 }), HarnessRefused)
})

test('the proof is refused when the daemon pid has died since the handoff', async () => {
  let asked = 0
  const verdict = await prove(
    (hasToken) => {
      asked++
      return hasToken ? 200 : 401
    },
    { pidAlive: () => false }
  )
  assert.match(verdict, /^refused/)
  assert.equal(asked, 0, 'no request is sent for a dead daemon')
})

// ------------------------------------------------------------------ CDP client

/** localStorage as Chromium exposes it, over a Map that survives reloads. */
function fakeStorage(store) {
  return {
    get length() {
      return store.size
    },
    key: (i) => [...store.keys()][i] ?? null,
    getItem: (k) => (store.has(k) ? store.get(k) : null),
    setItem: (k, v) => store.set(k, String(v)),
    removeItem: (k) => store.delete(k)
  }
}

/**
 * A page target speaking just enough CDP: Runtime.evaluate/callFunctionOn
 * run the given source against a stub global, Page.reload swaps in a new
 * document (globals gone, localStorage kept). `opts.drop` names methods that
 * never get a reply; `opts.throwFirst` makes the first N evaluates fail the
 * way a mid-reload context does.
 */
class FakePage {
  constructor(opts = {}) {
    this.opts = opts
    this.store = new Map()
    this.selectors = new Set(opts.selectors ?? [])
    this.reloads = 0
    this.evaluates = 0
    this.sent = []
    this.newDocument()
  }

  newDocument() {
    const selectors = this.selectors
    this.global = {
      localStorage: fakeStorage(this.store),
      document: { readyState: 'complete', querySelector: (s) => (selectors.has(s) ? {} : null) }
    }
  }

  run(source, args = []) {
    const g = this.global
    const fn = new Function('globalThis', 'localStorage', 'document', `return (${source})`)
    const value = fn(g, g.localStorage, g.document)
    return typeof value === 'function' ? value(...args) : value
  }

  async handle({ method, params }) {
    this.sent.push(method)
    if ((this.opts.drop ?? []).includes(method)) return undefined
    if (method === 'Runtime.evaluate') {
      if (params.expression === 'globalThis') return { result: { type: 'object', objectId: 'g1' } }
      if (this.evaluates++ < (this.opts.throwFirst ?? 0)) throw new Error('Cannot find context with specified id')
      return this.reply(() => this.run(params.expression))
    }
    if (method === 'Runtime.callFunctionOn') {
      return this.reply(() =>
        this.run(
          params.functionDeclaration,
          params.arguments.map((a) => a.value)
        )
      )
    }
    if (method === 'Page.reload') {
      this.reloads++
      setTimeout(() => this.newDocument(), 50) // the new document commits later
      return {}
    }
    return {}
  }

  async reply(fn) {
    try {
      return { result: { type: 'object', value: await fn() } }
    } catch (e) {
      return { result: { type: 'object' }, exceptionDetails: { text: `Uncaught ${e.message}` } }
    }
  }
}

function fakeSocketFor(page, opened = []) {
  return class FakeWebSocket {
    constructor(url) {
      opened.push(url)
      setTimeout(() => this.onopen?.({}), 0)
    }
    send(raw) {
      const msg = JSON.parse(raw)
      page.handle(msg).then(
        (result) => result !== undefined && this.onmessage?.({ data: JSON.stringify({ id: msg.id, result }) }),
        (e) => this.onmessage?.({ data: JSON.stringify({ id: msg.id, error: { message: e.message } }) })
      )
    }
    close() {
      setTimeout(() => this.onclose?.({}), 0)
    }
  }
}

const UI_DIR = join(tmpdir(), 'kamp-817-ui', 'kamp_ui')
const KAMP_URL = pathToFileURL(join(UI_DIR, 'out', 'renderer', 'index.html')).href

function targetsFetch(targets) {
  return async (url) => {
    assert.match(url, /\/json\/list$/)
    return { ok: true, json: async () => targets }
  }
}

async function connectFake(page, extra = {}) {
  const opened = []
  const cdp = await connectCdp(9999, {
    uiDir: UI_DIR,
    WebSocketImpl: fakeSocketFor(page, opened),
    fetchImpl: targetsFetch([
      { type: 'page', url: 'devtools://devtools/bundled/inspector.html', webSocketDebuggerUrl: 'ws://devtools' },
      { type: 'page', url: 'file:///elsewhere/out/renderer/index.html', webSocketDebuggerUrl: 'ws://other' },
      { type: 'page', url: `${KAMP_URL}#/library`, webSocketDebuggerUrl: 'ws://kamp' }
    ]),
    timeoutMs: 1000,
    log: () => {},
    ...extra
  })
  return { cdp, opened }
}

test('connectCdp drives only this tree’s Kamp page, not devtools or another app', async () => {
  const { cdp, opened } = await connectFake(new FakePage())
  assert.deepEqual(opened, ['ws://kamp'])
  cdp.close()
})

test('connectCdp refuses when no page is this tree’s renderer', async () => {
  await assert.rejects(
    connectCdp(9999, {
      uiDir: UI_DIR,
      WebSocketImpl: fakeSocketFor(new FakePage()),
      fetchImpl: targetsFetch([
        { type: 'page', url: 'file:///elsewhere/out/renderer/index.html', webSocketDebuggerUrl: 'ws://other' }
      ]),
      timeoutMs: 300
    }),
    HarnessRefused
  )
})

test('evaluate returns values and throws on a page exception', async () => {
  const { cdp } = await connectFake(new FakePage())
  assert.equal(await cdp.evaluate('1 + 2'), 3)
  assert.deepEqual(await cdp.call((a, b) => [b, a], 'x', 'y'), ['y', 'x'])
  await assert.rejects(cdp.evaluate('(() => { throw new Error("boom") })()'), /boom/)
  cdp.close()
})

test('send times out when Chromium never replies', async () => {
  const { cdp } = await connectFake(new FakePage({ drop: ['Page.navigate'] }))
  const t0 = performance.now()
  await assert.rejects(cdp.send('Page.navigate', {}, { timeoutMs: 200 }), /Page\.navigate.*timed out/)
  // Tolerance of one Windows clock tick (~16 ms) below the deadline.
  assert.ok(performance.now() - t0 >= 180)
  cdp.close()
})

test('fire sends without waiting, which Browser.close needs', async () => {
  const page = new FakePage({ drop: ['Browser.close'] })
  const { cdp } = await connectFake(page)
  assert.equal(cdp.fire('Browser.close'), undefined)
  await new Promise((r) => setTimeout(r, 20))
  assert.ok(page.sent.includes('Browser.close'))
  cdp.close()
})

test('a closed socket fails pending requests instead of hanging', async () => {
  const { cdp } = await connectFake(new FakePage({ drop: ['Page.navigate'] }))
  const pending = cdp.send('Page.navigate', {}, { timeoutMs: 10000 })
  cdp.close()
  await assert.rejects(pending, /closed/)
})

test('waitFor is false on timeout and survives a mid-reload error', async () => {
  const { cdp } = await connectFake(new FakePage({ throwFirst: 2 }))
  // The first two evaluates throw like a context torn down by a reload.
  assert.equal(await cdp.waitFor('true', 'something true', 3000), true)
  assert.equal(await cdp.waitFor('false', 'never', 300), false)
  cdp.close()
})

test('waitForSelector passes the selector as an argument, not spliced source', async () => {
  const page = new FakePage({ selectors: [".view-pane--active .x[data-k='1']"] })
  const { cdp } = await connectFake(page)
  assert.equal(await cdp.waitForSelector(".view-pane--active .x[data-k='1']", 'x', 1000), true)
  assert.equal(await cdp.waitForSelector('.missing', 'missing', 300), false)
  cdp.close()
})

test('storage snapshot and restore round-trip, an absent key restored as removed', async () => {
  const page = new FakePage()
  const { cdp } = await connectFake(page)
  await cdp.storage.set('kamp:panel-layout', 'original')
  const snap = await cdp.storage.snapshot(['kamp:panel-layout', 'kamp:absent'])
  assert.deepEqual(snap, { 'kamp:panel-layout': 'original', 'kamp:absent': null })

  await cdp.storage.set('kamp:panel-layout', 'legacy')
  await cdp.storage.set('kamp:absent', 'now present')
  assert.equal(await cdp.storage.get('kamp:absent'), 'now present')

  await cdp.storage.restore(snap)
  assert.equal(await cdp.storage.get('kamp:panel-layout'), 'original')
  assert.equal(await cdp.storage.get('kamp:absent'), null)
  assert.equal(page.store.has('kamp:absent'), false)

  await cdp.storage.remove('kamp:panel-layout')
  assert.deepEqual(await cdp.storage.snapshot(), {})
  cdp.close()
})

test('reload runs afterLoad once the new document is up', async () => {
  const page = new FakePage()
  const { cdp } = await connectFake(page)
  await cdp.evaluate('(globalThis.tuned = true)')
  let sawFreshDocument = null
  await cdp.reload({
    afterLoad: async () => {
      // e.g. re-apply __kampGL.tune(): a reload drops page globals.
      sawFreshDocument = (await cdp.evaluate('globalThis.tuned')) === undefined
    },
    timeoutMs: 2000
  })
  assert.equal(page.reloads, 1)
  assert.equal(sawFreshDocument, true)
  cdp.close()
})

test('path checks see through symlinks and case on case-insensitive platforms', () => {
  // The scratch path spelt in upper case is the same directory on APFS/NTFS.
  const { env } = fixture((h) => {
    h.user_data_dir = h.user_data_dir.toUpperCase()
  })
  const platform = process.platform
  if (platform === 'darwin' || platform === 'win32') {
    assert.doesNotThrow(() => readHandoff(env))
  } else {
    assert.throws(() => readHandoff(env), HarnessRefused)
  }
})
