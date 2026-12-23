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

import {
  DEFAULT_PORT,
  EXIT,
  HarnessRefused,
  electronArgs,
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
