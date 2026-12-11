import {
  app,
  shell,
  BrowserWindow,
  ipcMain,
  dialog,
  Menu,
  session,
  net,
  webContents,
  screen as electronScreen
} from 'electron'
import { dirname, join, resolve } from 'path'
import { createWriteStream, existsSync, mkdirSync, readFileSync, writeFileSync } from 'fs'
import { homedir } from 'os'
import { spawn, ChildProcess, execFileSync } from 'child_process'
import { createInterface } from 'readline'
import * as http from 'http'
import { electronApp, optimizer, is } from '@electron-toolkit/utils'
import icon from '../../resources/icon.png?asset'
import { theme, themes } from '../shared/theme'
import type { ThemeName } from '../shared/theme'
import { discoverExtensions, installExtension, uninstallExtension } from './extensions'
import { readManifest } from './communityManifest'
import { describeLoginCompleteFailure } from './bandcampLoginError'
import { appendStderrTail, describeDaemonExit } from './daemonFatal'
import { guardHelperProcess } from './helperPipe'
import { shouldInjectKampToken } from './kampTokenScope'
import { isBandcampCookieDomain, relayRedirectAllowed } from './relayRedirect'
import { isOpenableExternalUrl } from './externalUrl'
import type { FrameIds } from './kampTokenScope'
import {
  diagnosticsEnabled,
  startDiagnostics,
  stopDiagnostics,
  writeRendererSample
} from './diagnostics'

// ---------------------------------------------------------------------------
// Auth token
// ---------------------------------------------------------------------------

function kampTokenFilePath(): string {
  if (process.platform === 'win32') {
    return join(process.env.LOCALAPPDATA ?? join(homedir(), 'AppData', 'Local'), 'kamp', '.token')
  }
  return join(homedir(), '.local', 'share', 'kamp', '.token')
}

// Re-read on every call so a daemon restart's fresh token is always used,
// matching the same strategy used by the preload and renderer.
function readKampToken(): string | null {
  try {
    return readFileSync(kampTokenFilePath(), 'utf8').trim()
  } catch {
    return null
  }
}

/** Return headers with the auth token attached. */
function authHeaders(extra?: Record<string, string>): Record<string, string> {
  const token = readKampToken()
  return token ? { 'X-Kamp-Token': token, ...extra } : { ...extra }
}

// KAMP-744: the main-process-only secret.  Credential-returning endpoints
// (session-cookies) require it on top of X-Kamp-Token, because the token
// injector puts X-Kamp-Token on renderer requests.  Never add this header in
// the injector or expose it through the preload.  Re-read per call, like
// readKampToken, so a daemon restart's fresh value is picked up.
function readMainToken(): string | null {
  try {
    return readFileSync(join(dirname(kampTokenFilePath()), '.main-token'), 'utf8').trim()
  } catch {
    return null
  }
}

function mainAuthHeaders(): Record<string, string> {
  const main = readMainToken()
  return authHeaders(main ? { 'X-Kamp-Main-Token': main } : undefined)
}

// The one route from a renderer-supplied URL to the OS (KAMP-791). Anything
// that is not a web page is refused and logged rather than handed to whatever
// protocol handler claims it; see externalUrl.ts. The URL is logged only by
// scheme, so a refused value cannot smuggle anything long into the log.
function openExternalWebPage(url: unknown, via: string): void {
  if (!isOpenableExternalUrl(url)) {
    const scheme = typeof url === 'string' ? url.split(':', 1)[0].slice(0, 32) : typeof url
    console.warn(`[kamp] refused to open a non-web URL via ${via} (scheme: ${scheme})`)
    return
  }
  shell.openExternal(url).catch((err) => {
    console.error(`[kamp] openExternal via ${via} failed: ${String(err)}`)
  })
}

// webContents ids whose MAIN FRAME may receive the injected X-Kamp-Token.
// Populated by createWindow(); see kampTokenScope.ts for why it is an allowlist.
const trustedWebContents = new Set<number>()

function trustedMainFrame(webContentsId: number): FrameIds | null {
  if (!trustedWebContents.has(webContentsId)) return null
  const wc = webContents.fromId(webContentsId)
  if (!wc || wc.isDestroyed()) return null
  const { processId, routingId } = wc.mainFrame
  return { processId, routingId }
}

// Set the app name before the app is ready so the macOS menu bar and all
// default menu items ("About Kamp", "Quit Kamp") reflect the correct name.
app.setName('Kamp')

// KAMP-780: simulate a machine with hardware acceleration off, to exercise the
// WebGL backgrounds' static fallback. Must run before `ready`. Test-only switch.
if (process.env.KAMP_DISABLE_GPU === '1') app.disableHardwareAcceleration()

// ---------------------------------------------------------------------------
// Now Playing helper (per-platform)
// ---------------------------------------------------------------------------
// macOS routes media keys to the process that owns MPNowPlayingInfoCenter;
// Windows routes them to the process that owns SystemMediaTransportControls.
// Chromium's Media Session API only activates either ownership when Chromium
// itself is producing audio output — which Kamp does not (audio goes through
// mpv). A dedicated helper subprocess owns the OS session and bridges media
// key events back to the Python daemon via the player REST API.
//
//   macOS:   Swift CLI (native/NowPlayingHelper.swift) → MPRemoteCommandCenter
//   Windows: Rust CLI (native/now-playing-helper-win/) → SMTC
//
// Both speak the same newline-delimited JSON protocol over stdin/stdout so
// the relay code below is platform-agnostic. Electron sends a 30s heartbeat
// ping; the Windows helper self-exits if Electron stops pinging for >90s.

let _helper: ChildProcess | null = null
let _heartbeatInterval: NodeJS.Timeout | null = null
// The Crate preview's live state, forwarded by the preload (KAMP-736). Main
// needs it for the SMTC status below; the daemon decides what a key MEANS.
let _previewState: { state: string; title: string } = { state: 'idle', title: '' }

// The preview owns the OS widget while it is playing OR PAUSED, not only while
// audible. A paused preview is still the thing the user is looking at, and
// handing the widget back to a queue that is also paused would just swap one
// stopped record for another.
//
// Getting this wrong is what made the first cut of KAMP-736 half-work: pausing
// a preview with the spacebar left the widget advertising `playing: true`, so
// the control kept showing a pause icon. It looked correct when paused FROM the
// widget only because macOS flips its own control optimistically on a press —
// nothing we sent was involved.
const _previewHoldsWidget = (): boolean =>
  _previewState.state === 'playing' || _previewState.state === 'paused'

type MainPlayerState = {
  current_track: {
    title: string
    artist: string
    album_artist: string
    album: string
    embedded_art: boolean
  } | null
  playing: boolean
  position: number
  duration: number
}

// Main's last known state, remembered even while the preview owns the widget so
// it can be re-asserted the moment the preview lets go. Nothing else re-asserts
// it: the preview took the floor by PAUSING main, so when it stops there is no
// play_state.changed to ride back in on.
let _lastMainState: MainPlayerState | null = null
// Cache artwork as base64 strings keyed by "album_artist|album" so we only
// fetch once per album rather than on every position-tick update.
const _artworkCache = new Map<string, string>()
// Key of the album currently loaded in the player ("album_artist|album"),
// used to guard deferred artwork re-sends against stale in-flight fetches.
let _currentAlbumKey = ''

function findNowPlayingBinary(): string | null {
  // Binary filename diverges by platform: Windows needs the .exe suffix
  // both for filesystem lookup and for execFile resolution (PATHEXT only
  // applies to bare-name lookups on PATH, not absolute paths — same trap
  // documented in CLAUDE.md "Cross-platform bundled-asset filename divergence").
  const exeName = process.platform === 'win32' ? 'now-playing-helper.exe' : 'now-playing-helper'
  if (app.isPackaged) {
    const bundled = join(process.resourcesPath, exeName)
    if (existsSync(bundled)) return bundled
  }
  const dev = resolve(app.getAppPath(), 'resources', exeName)
  if (existsSync(dev)) return dev
  return null
}

// The daemon's state dir (kamp_daemon/config.py _state_dir); also where the
// auth token lives.
function kampStateDir(): string {
  return process.platform === 'win32'
    ? join(process.env.LOCALAPPDATA ?? join(homedir(), 'AppData', 'Local'), 'kamp')
    : join(homedir(), '.local', 'share', 'kamp')
}

// Per-launch helper log so a packaged install (no visible stderr) is still
// observable. Truncates on every spawn — we only care about the most recent
// run, not history.
function helperLogPath(): string {
  return join(kampStateDir(), 'now-playing-helper.log')
}

function sendToHelper(msg: object): void {
  if (!_helper?.stdin?.writable) return
  _helper.stdin.write(JSON.stringify(msg) + '\n')
}

function postToPlayer(path: string, body?: unknown): void {
  net
    .fetch(`http://127.0.0.1:47483${path}`, {
      method: 'POST',
      headers:
        body === undefined
          ? authHeaders()
          : { ...authHeaders(), 'Content-Type': 'application/json' },
      ...(body === undefined ? {} : { body: JSON.stringify(body) })
    })
    .catch(() => {})
}

/** Tell the OS about the main queue, from the last state we were given. */
function advertiseMain(): void {
  const state = _lastMainState
  if (!state?.current_track) {
    _currentAlbumKey = ''
    sendToHelper({ cmd: 'stop' })
    return
  }
  const track = state.current_track

  // Build the update synchronously from whatever artwork is already cached, so
  // position and playback state stay in sync without waiting on a round trip.
  const artKey = `${track.album_artist}|${track.album}`
  _currentAlbumKey = artKey
  const cachedArtwork = _artworkCache.get(artKey)

  sendToHelper({
    cmd: 'update',
    title: track.title,
    artist: track.artist,
    album: track.album,
    position: state.position,
    duration: state.duration,
    playing: state.playing,
    ...(cachedArtwork !== undefined ? { artworkBase64: cachedArtwork } : {})
  })

  // Fetch artwork in the background on a cache miss so later updates for the
  // same album include it. net.fetch routes through Chromium's stack
  // (session.defaultSession), which already allows the kamp server and avoids
  // the Cloudflare TLS fingerprint issue for local requests.
  if (track.embedded_art && cachedArtwork === undefined) {
    const url =
      `http://127.0.0.1:47483/api/v1/album-art` +
      `?album_artist=${encodeURIComponent(track.album_artist)}` +
      `&album=${encodeURIComponent(track.album)}`
    net
      .fetch(url, { headers: authHeaders() })
      .then((res) => {
        if (!res.ok) return
        return res.arrayBuffer()
      })
      .then((buf) => {
        if (!buf) return
        const b64 = Buffer.from(buf).toString('base64')
        _artworkCache.set(artKey, b64)
        // Re-send the FULL update rather than just the artwork: applyUpdate in
        // the Swift helper replaces nowPlayingInfo from scratch, so a partial
        // message would drop title/artist/etc. Guard against a track change
        // that arrived while the fetch was in flight, and against the preview
        // having taken the widget in the meantime.
        if (_currentAlbumKey === artKey && !_previewHoldsWidget()) {
          sendToHelper({
            cmd: 'update',
            title: track.title,
            artist: track.artist,
            album: track.album,
            position: state.position,
            duration: state.duration,
            playing: state.playing,
            artworkBase64: b64
          })
        }
      })
      .catch(() => {
        // Mark the cache so this is not retried on every position tick.
        _artworkCache.set(artKey, '')
      })
  }
}

/** Tell the OS about whichever player currently owns the widget. */
function advertiseNowPlaying(): void {
  if (!_previewHoldsWidget()) {
    advertiseMain()
    return
  }
  _currentAlbumKey = ''
  sendToHelper({
    cmd: 'update',
    title: _previewState.title || 'Crate preview',
    // The deck names the record, not the band — the preview snapshot carries
    // one title string and no separate artist field.
    artist: 'Kamp — the Crate',
    album: '',
    position: 0,
    duration: 0,
    // The half that was missing: a paused preview has to advertise itself as
    // paused, or the OS control keeps offering to pause something that already
    // stopped.
    playing: _previewState.state === 'playing'
  })
}

function startNowPlayingHelper(): void {
  // Linux MPRIS integration is a separate task. macOS and Windows share the
  // helper spawn path; the binary is selected by findNowPlayingBinary().
  if (process.platform !== 'darwin' && process.platform !== 'win32') return
  const binary = findNowPlayingBinary()
  if (!binary) {
    console.warn('[kamp] now-playing-helper binary not found — media keys disabled')
    return
  }
  const child = spawn(binary, [], { stdio: ['pipe', 'pipe', 'pipe'], windowsHide: true })
  _helper = child
  // A dead helper stays down for the session (KAMP-786 decision). Every
  // listener closes over the local `child`, not `_helper`: stopNowPlayingHelper
  // nulls the global before the final write's error arrives.
  guardHelperProcess(child, (reason) => {
    console.warn(`[kamp] now-playing helper stopped: ${reason}`)
    if (_helper !== child) return
    _helper = null
    if (_heartbeatInterval) {
      clearInterval(_heartbeatInterval)
      _heartbeatInterval = null
    }
  })
  // Tee the helper's stderr to a per-launch log file so packaged installs
  // (no visible stderr) remain debuggable. Truncate on every spawn.
  try {
    const logPath = helperLogPath()
    mkdirSync(dirname(logPath), { recursive: true })
    const logStream = createWriteStream(logPath, { flags: 'w' })
    // Open failures (a locked file) arrive asynchronously, past the catch, and
    // pipe() does not forward them: without this they are an uncaught dialog.
    logStream.on('error', (e) => console.warn('[kamp] helper log write failed:', e))
    child.stderr.pipe(logStream)
  } catch (e) {
    console.warn('[kamp] could not open helper log:', e)
  }

  // Parse newline-delimited JSON events emitted by the helper to stdout.
  const rl = createInterface({ input: child.stdout })
  rl.on('line', (line) => {
    try {
      const evt = JSON.parse(line) as { event: string }
      // Every one of these is an AMBIGUOUS press (KAMP-736). A media key names
      // no transport, and kamp has two mpv engines — the user's queue and the
      // Crate preview — so the daemon resolves which one is meant. It is the
      // only process that can see both.
      //
      // This used to decide here, from a main-player-only `_isPlaying`: with a
      // preview playing and the queue idle, the key sent `resume` and started
      // the user's own music underneath the record they were listening to.
      //
      // Note the platforms disagree about which events exist. macOS registers a
      // real togglePlayPauseCommand; the Windows SMTC helper has no such button
      // and emits `play` or `pause` depending on the PlaybackStatus we
      // advertise — which is why that status has to follow the preview (see
      // the update below) and why `play` is arbitrated rather than meaning
      // "resume the queue".
      switch (evt.event) {
        case 'play':
        case 'pause':
        case 'togglePlayPause':
        case 'next':
        case 'prev':
          postToPlayer('/api/v1/player/transport', {
            action: evt.event === 'togglePlayPause' ? 'toggle' : evt.event
          })
          break
      }
    } catch {
      // Ignore malformed lines
    }
  })

  // 30s heartbeat — the helper's watchdog exits the process if no input
  // arrives for >90s, so this is the keepalive that prevents a self-kill
  // during long idle pauses where the player state isn't changing.
  _heartbeatInterval = setInterval(() => sendToHelper({ cmd: 'ping' }), 30_000)
}

function stopNowPlayingHelper(): void {
  sendToHelper({ cmd: 'stop' })
  if (_heartbeatInterval) {
    clearInterval(_heartbeatInterval)
    _heartbeatInterval = null
  }
  _helper?.kill()
  _helper = null
}

// ---------------------------------------------------------------------------
// Server lifecycle
// ---------------------------------------------------------------------------

let serverProcess: ChildProcess | null = null
// Set on 'before-quit': the daemon dying because we are shutting it down must
// never raise the "couldn't start" dialog (KAMP-788).
let appQuitting = false

type KampInvocation = { command: string; args: string[] }

function findKampInvocation(): KampInvocation | null {
  const isWindows = process.platform === 'win32'
  if (app.isPackaged) {
    // Inside the .app/installer, electron-builder places extraResources
    // directly under Contents/Resources/. The PyInstaller onedir bundle's
    // executable is named "kamp" on POSIX and "kamp.exe" on Windows; both
    // are direct binaries so the invocation has no extra args.
    const bundled = join(process.resourcesPath, 'kamp', isWindows ? 'kamp.exe' : 'kamp')
    if (existsSync(bundled)) return { command: bundled, args: [] }
  }
  // Dev fallback: app.getAppPath() returns the kamp_ui directory; the Poetry
  // venv lives one level up (repo root). On POSIX Poetry produces a single
  // .venv/bin/kamp script with a shebang. On Windows Poetry produces a pair
  // — .venv\Scripts\kamp (Python script) and .venv\Scripts\kamp.cmd (batch
  // wrapper). Spawning the .cmd from Node needs `shell: true`, which opens
  // argument-quoting hazards. Invoke python.exe directly against the script
  // file instead.
  const venvRoot = resolve(app.getAppPath(), '../.venv')
  if (isWindows) {
    // pythonw.exe is the no-console variant shipped with every CPython install
    // on Windows. Prefer it over python.exe so the daemon never allocates a
    // console window in dev mode (windowsHide:true is belt-and-suspenders).
    const pyw = join(venvRoot, 'Scripts', 'pythonw.exe')
    const py = join(venvRoot, 'Scripts', 'python.exe')
    const script = join(venvRoot, 'Scripts', 'kamp')
    const pythonExe = existsSync(pyw) ? pyw : py
    if (existsSync(pythonExe) && existsSync(script)) return { command: pythonExe, args: [script] }
  } else {
    const bin = join(venvRoot, 'bin', 'kamp')
    if (existsSync(bin)) return { command: bin, args: [] }
  }
  return null
}

function isServerRunning(): Promise<boolean> {
  return new Promise((resolve) => {
    const req = http.get('http://127.0.0.1:47483/api/v1/player/state', (res) => {
      res.resume() // discard body
      resolve(res.statusCode !== undefined)
    })
    req.on('error', () => resolve(false))
    req.setTimeout(1000, () => {
      req.destroy()
      resolve(false)
    })
  })
}

async function startServer(): Promise<void> {
  if (await isServerRunning()) return

  const invocation = findKampInvocation()
  if (!invocation) {
    console.error('[kamp] kamp binary not found — start the server manually')
    return
  }

  // When running from the packaged app, point the server at the bundled mpv
  // binary so it works on machines without Homebrew or mpv in PATH. The
  // macOS bundle ships a single Mach-O at Contents/Resources/mpv (deps live
  // in the sibling mpv-libs/ folder, resolved via @executable_path). The
  // Windows bundle ships mpv.exe alongside its mingw runtime DLLs in a
  // resources\mpv\ subdirectory (Windows resolves DLLs from the executable's
  // directory), so the env var must point at the .exe rather than the dir.
  const mpvBin = app.isPackaged
    ? process.platform === 'win32'
      ? join(process.resourcesPath, 'mpv', 'mpv.exe')
      : join(process.resourcesPath, 'mpv')
    : undefined

  // detached: true puts the daemon in its own process group so that
  // stopServer() can kill the group (daemon + mpv) all at once on POSIX.
  // Windows uses taskkill /T for tree kill and does not need detached; in
  // fact CreateProcess silently ignores CREATE_NO_WINDOW (windowsHide) when
  // combined with DETACHED_PROCESS, which would let kamp.exe's console
  // window flash on launch (KAMP-430).
  const spawnEnv: NodeJS.ProcessEnv = { ...process.env }
  if (mpvBin) spawnEnv['KAMP_MPV_BIN'] = mpvBin
  // Tell the daemon it's running in dev mode so it allows the Vite dev server
  // origin (http://localhost:5173) in CORS — the renderer loads from there.
  if (is.dev) spawnEnv['KAMP_DEV'] = '1'
  serverProcess = spawn(invocation.command, [...invocation.args, 'daemon'], {
    detached: process.platform !== 'win32',
    stdio: ['ignore', 'pipe', 'pipe'],
    windowsHide: true,
    env: spawnEnv
  })

  let stderrTail = ''
  serverProcess.stdout?.on('data', (d) => console.log('[kamp daemon]', String(d).trimEnd()))
  serverProcess.stderr?.on('data', (d) => {
    console.error('[kamp daemon]', String(d).trimEnd())
    stderrTail = appendStderrTail(stderrTail, String(d))
  })
  serverProcess.on('exit', (code) => {
    console.log(`[kamp daemon] exited (${code})`)
    serverProcess = null
  })
  // 'close', not 'exit': 'exit' can fire before stderr has drained, which
  // would lose the KAMP_FATAL marker (KAMP-788).
  serverProcess.on('close', (code) => {
    if (appQuitting) return // our own shutdown kill is not a failure
    const fatal = describeDaemonExit(code, stderrTail, join(kampStateDir(), 'logs', 'daemon.log'))
    if (!fatal) return
    dialog.showErrorBox(fatal.title, fatal.message)
    app.quit()
  })
  // A spawn failure emits 'error' and no 'exit'; unhandled, Electron shows it
  // as an uncaught-exception dialog (KAMP-786). Its 'close' carries a negative
  // errno, never EXIT_MPV_START, so describeDaemonExit stays silent for it.
  serverProcess.on('error', (err) => {
    console.error('[kamp daemon] failed to start:', err)
    serverProcess = null
  })
}

function stopServer(): void {
  if (serverProcess?.pid) {
    try {
      if (process.platform === 'win32') {
        // process.kill(-pid) is POSIX-only — Node ignores the negative sign on
        // Windows and the daemon orphans (KAMP-283). taskkill /T recursively
        // kills the process tree (daemon + sandbox helpers + mpv as belt-and-
        // suspenders for the daemon-side Job Object); /F is forced (SIGKILL-
        // equivalent). Synchronous because process.on('exit') is one of the
        // call sites and won't run async work.
        execFileSync('taskkill', ['/PID', String(serverProcess.pid), '/T', '/F'], {
          stdio: 'ignore',
          windowsHide: true
        })
      } else {
        // Negative PID kills the entire process group (daemon + children).
        process.kill(-serverProcess.pid, 'SIGKILL')
      }
    } catch {
      // Process may have already exited; taskkill exits non-zero in that case
      // and execFileSync throws. Either way, nothing to clean up here.
    }
    serverProcess = null
  }
}

// ---------------------------------------------------------------------------
// Update check
// ---------------------------------------------------------------------------

type ReleaseEntry = { version: string; notes: string }
type UpdateState = { dismissedVersion: string }

function updateStatePath(): string {
  return join(app.getPath('userData'), 'update-state.json')
}

function readUpdateState(): UpdateState | null {
  try {
    return JSON.parse(readFileSync(updateStatePath(), 'utf8')) as UpdateState
  } catch {
    return null
  }
}

function writeUpdateState(state: UpdateState): void {
  try {
    writeFileSync(updateStatePath(), JSON.stringify(state))
  } catch {
    // Non-critical — ignore write errors.
  }
}

function semverGt(a: string, b: string): boolean {
  const parse = (v: string): number[] => v.replace(/^v/, '').split('.').map(Number)
  const [aMaj = 0, aMin = 0, aPatch = 0] = parse(a)
  const [bMaj = 0, bMin = 0, bPatch = 0] = parse(b)
  if (aMaj !== bMaj) return aMaj > bMaj
  if (aMin !== bMin) return aMin > bMin
  return aPatch > bPatch
}

// Stored so the renderer can pull it via 'update:get-pending' on mount,
// avoiding the race between net.fetch resolving and ipcRenderer.on subscribing.
let _pendingUpdate: ReleaseEntry | null = null

async function checkForUpdate(win: BrowserWindow): Promise<void> {
  try {
    const fake = process.env['KAMP_FAKE_UPDATE'] === '1'
    console.log('[kamp update] checking (fake=%s, installed=%s)', fake, app.getVersion())
    const res = await net.fetch('https://kamp.fm/releases.json')
    if (!res.ok) {
      console.log('[kamp update] fetch failed: HTTP %d', res.status)
      return
    }
    const releases = (await res.json()) as ReleaseEntry[]
    if (!releases.length) {
      console.log('[kamp update] releases.json is empty')
      return
    }
    const latest = releases[0]
    const installed = app.getVersion()
    console.log('[kamp update] latest=%s installed=%s', latest.version, installed)
    if (!fake && !semverGt(latest.version, installed)) {
      console.log('[kamp update] already on latest version')
      return
    }
    const state = readUpdateState()
    if (!fake && state?.dismissedVersion === latest.version) {
      console.log('[kamp update] %s already dismissed', latest.version)
      return
    }
    _pendingUpdate = { version: latest.version, notes: latest.notes }
    console.log('[kamp update] sending update:available for %s', latest.version)
    win.webContents.send('update:available', _pendingUpdate)
  } catch (err) {
    console.error('[kamp update] error:', err)
  }
}

// ---------------------------------------------------------------------------
// Bandcamp login via BrowserWindow
// ---------------------------------------------------------------------------

// `cancelled` marks a window the user closed themselves, so a caller with no
// room for an error (the reconnect button) can stay quiet about it.
type BandcampLoginResult = { ok: true } | { ok: false; error: string; cancelled?: boolean }

/**
 * KAMP-750: true while the Bandcamp relay has cookies injected into the
 * partition for in-flight requests.  The login window shares that partition,
 * so purging it then would delete the cookies those requests depend on and
 * send them out unauthenticated, which Bandcamp answers with 429 (KAMP-640).
 * Replaced with the real lease check once the relay is set up.
 */
let relayHoldsBandcampCookies: () => boolean = () => false

/**
 * KAMP-747: is this URL somewhere the login window is allowed to navigate?
 *
 * Governs TOP-LEVEL navigation only — sub-resources (images and audio from
 * bcbits.com, the reCAPTCHA iframe) never reach this function, so do not add
 * their hosts here when something fails to load.  See the guards in
 * openBandcampLogin for why.
 *
 * Parses rather than string-matches, which is load-bearing.  Do not
 * "simplify" this into a startsWith/includes on the raw URL; the decided
 * cases are:
 *   - userinfo: https://bandcamp.com@evil.com/ has hostname evil.com -> blocked
 *   - suffix, not substring: evilbandcamp.com and bandcamp.com.evil.com
 *     both -> blocked
 *   - hostname, not host: host carries the port, so bandcamp.com:8443 would
 *     match neither branch.  Fails closed either way, but for the wrong reason
 *   - https only: the window's single entry point is https, so allowing http
 *     would buy nothing but a downgrade path
 *   - trailing dot (bandcamp.com.) and IPv6 ([::1]) -> blocked, fail closed
 *   - case: new URL() already lowercases the hostname for special schemes
 */
function isBandcampLoginUrl(raw: string): boolean {
  let parsed: URL
  try {
    parsed = new URL(raw)
  } catch {
    return false
  }
  if (parsed.protocol !== 'https:') return false
  const host = parsed.hostname
  return host === 'bandcamp.com' || host.endsWith('.bandcamp.com')
}

/**
 * Cloudflare's bot-management cookies (cf_clearance, __cf_bm, __cflb, _cfuvid).
 * Chromium earned them and only Chromium can use them, so they stay in its
 * store after login (KAMP-746).  This is about Chromium's store only: what the
 * daemon persists is decided by AUTH_COOKIE_NAMES in kamp_daemon/bandcamp.py.
 */
const CLOUDFLARE_COOKIES = new Set(['cf_clearance', '__cf_bm', '__cflb', '_cfuvid'])

function isCloudflareCookie(name: string): boolean {
  return CLOUDFLARE_COOKIES.has(name)
}

// ---------------------------------------------------------------------------
// Bandcamp session partition (KAMP-745)
// ---------------------------------------------------------------------------
// All Bandcamp traffic — the login window, the relay's cookie lease and its
// net.request calls — runs on this partition, never on session.defaultSession.
// The default session serves the Kamp UI and the community-extension iframes
// and carries the X-Kamp-Token injector; keeping Bandcamp off it means neither
// side can reach the other's credentials through a shared jar.
//
// "persist:" because cf_clearance lives only here (the daemon never persists
// it, KAMP-746) and an in-memory partition would lose it on every restart,
// inviting a fresh Cloudflare challenge on the relay.  The on-disk profile is
// <userData>/Partitions/bandcamp/, which is what the cleanups below target.
const BANDCAMP_PARTITION = 'persist:bandcamp'

let _bandcampSession: Electron.Session | null = null

/**
 * The Bandcamp partition's session.  Only valid after app ready.
 *
 * The Content-Disposition sanitiser is registered here, on first creation,
 * rather than at a point in the startup sequence — so no request can ever
 * reach the partition before it exists.
 *
 * Deliberately NOT registered here: the X-Kamp-Token injector.  Bandcamp
 * traffic has no business carrying the Kamp token.
 */
function bandcampSession(): Electron.Session {
  if (_bandcampSession !== null) return _bandcampSession
  const ses = session.fromPartition(BANDCAMP_PARTITION)

  // Bandcamp CDN responses include non-Latin-1 characters in
  // Content-Disposition filenames.  The relay reads headers through
  // net.request, but a value with code points > 0xFF can still throw inside
  // Electron's header handling and crash the main process.  onHeadersReceived
  // fires before ClientRequest processes the response, so sanitising here
  // intercepts it in time.
  //
  // Every https host, not just Bandcamp's (KAMP-638): the relay now fetches
  // artists' custom domains, which are servers the artist controls, and one
  // bad header must not be able to crash Kamp.  Only the login window and the
  // relay use this partition, so nothing else is affected.
  ses.webRequest.onHeadersReceived(
    { urls: ['https://*/*'] },
    (details, callback) => {
      if (!details.responseHeaders) {
        callback({})
        return
      }
      const responseHeaders: Record<string, string[]> = {}
      for (const [key, values] of Object.entries(details.responseHeaders)) {
        responseHeaders[key] = values.map((v) =>
          [...v].every((c) => c.charCodeAt(0) <= 0xff)
            ? v
            : [...v].map((c) => (c.charCodeAt(0) <= 0xff ? c : '?')).join('')
        )
      }
      callback({ responseHeaders })
    }
  )

  _bandcampSession = ses
  return ses
}

/** URL to pass to cookies.remove() for a cookie read back from the store. */
function cookieUrl(c: Electron.Cookie): string {
  return `https://${(c.domain ?? 'bandcamp.com').replace(/^\./, '')}${c.path ?? '/'}`
}

/**
 * Startup cleanup for both sessions.  Idempotent and a cheap no-op once
 * clean, so it runs on every launch.
 *
 * (a) defaultSession: before KAMP-745 every Bandcamp cookie went through it,
 *     and a crash or force-quit while a relay lease was held left the injected
 *     auth cookies there — persistent, since they carry an expirationDate.
 *     Remove them all, plus anything past logins left in its page storage.
 * (b) the partition: the same crash hazard now applies here, so drop every
 *     non-Cloudflare cookie a dead process stranded.
 *
 * MUST be awaited before the renderer exists.  The renderer is the only
 * source of relayed requests, and sweep (b) running concurrently with a lease
 * would delete the cookies that lease just injected — the KAMP-640 race one
 * level down.
 */
async function cleanBandcampSessions(): Promise<void> {
  try {
    const def = session.defaultSession
    const stray = (await def.cookies.get({})).filter((c) => isBandcampCookieDomain(c.domain))
    for (const c of stray) await def.cookies.remove(cookieUrl(c), c.name)
    await def.clearStorageData({ origin: 'https://bandcamp.com' })
    await def.cookies.flushStore()
    if (stray.length > 0) {
      console.log(`[kamp] removed ${stray.length} Bandcamp cookie(s) from the default session`)
    }
  } catch (err) {
    console.error('[kamp] default-session Bandcamp cleanup failed:', err)
  }

  try {
    const removed = await purgeBandcampPartitionCookies(bandcampSession())
    if (removed > 0) {
      console.log(`[kamp] removed ${removed} stranded cookie(s) from the Bandcamp partition`)
    }
  } catch (err) {
    console.error('[kamp] Bandcamp partition cleanup failed:', err)
  }
}

/**
 * Remove every cookie from the Bandcamp partition except Cloudflare's, and
 * flush the deletions to disk.  Returns how many were removed.
 *
 * Any domain, not just Bandcamp's: the login page leaves third-party trackers
 * behind (facebook.com `fr`, google.com `_GRECAPTCHA`, measured on a real
 * login), and nothing but Bandcamp traffic uses this partition, so there is
 * nothing on it worth keeping.  Cloudflare's cookies stay because Chromium is
 * their only holder and the relay needs them to stay unchallenged (KAMP-746).
 */
async function purgeBandcampPartitionCookies(ses: Electron.Session): Promise<number> {
  const doomed = (await ses.cookies.get({})).filter((c) => !isCloudflareCookie(c.name))
  for (const c of doomed) {
    try {
      await ses.cookies.remove(cookieUrl(c), c.name)
    } catch {
      // Non-fatal: one cookie that will not delete must not strand the rest.
    }
  }
  await ses.cookies.flushStore()
  return doomed.length
}

/**
 * Open a BrowserWindow pointing at bandcamp.com/login.  Poll the Bandcamp
 * partition's cookie jar once per second; when ``js_logged_in=1`` appears,
 * collect all .bandcamp.com cookies, format them as a Playwright
 * storage_state payload, and POST to the Python daemon's login-complete
 * endpoint so it can persist bandcamp_session.json.
 *
 * Returns { ok: true } on success or { ok: false, error } if the user closes
 * the window without completing login or if the HTTP call fails.
 */
async function openBandcampLogin(): Promise<BandcampLoginResult> {
  return new Promise((resolve) => {
    const loginWin = new BrowserWindow({
      width: 820,
      height: 720,
      title: 'Log in to Bandcamp',
      // No preload — this is a plain browser tab, not a Kamp UI window.
      webPreferences: {
        // KAMP-747: all three are written out rather than inherited.  With
        // sandbox on and no preload these two are already the Electron
        // defaults, so this closes no current hole — it pins the posture so a
        // later refactor that attaches a preload (which would silently turn
        // contextIsolation off) has to say so in the diff.
        sandbox: true,
        nodeIntegration: false,
        contextIsolation: true,
        // KAMP-745: the Bandcamp partition, not the default session.  Its jar
        // stays out of reach of the Kamp UI and extension iframes, and it is
        // outside the X-Kamp-Token injector.
        partition: BANDCAMP_PARTITION
      }
    })
    // Read and clean cookies through the window's own session, so the window
    // and the code harvesting it cannot drift onto different partitions.
    const loginSession = loginWin.webContents.session
    bandcampSession() // ensure the partition's sanitiser is registered

    loginWin.loadURL('https://bandcamp.com/login')

    let settled = false
    let harvesting = false
    // Mutable ref — clearInterval needs to see the id assigned below.
    const poll = { timer: undefined as ReturnType<typeof setInterval> | undefined }

    // KAMP-747: the most recent refused navigation that went NOWHERE. Reported
    // in the settle() error because in a packaged build console.warn goes
    // nowhere the user can see, and this window is a bare BrowserWindow with no
    // menu, back button or reload — so a silent dead end would leave the user
    // unable to tell a confinement failure from "Bandcamp is broken".  A
    // navigation re-homed to the system browser is deliberately NOT recorded
    // here: the browser opening is itself visible, so it is not a dead end, and
    // naming it would put noise in the error after a harmless footer click.
    let lastBlocked: string | null = null

    // Only the first of a burst for the same URL is handed to the browser.  A
    // refused navigation can arrive several times over — a redirect chain, or
    // the page retrying — and each one would otherwise be another browser tab.
    let lastDiverted: { url: string; at: number } = { url: '', at: 0 }

    const schemeOf = (url: string): string | null => {
      try {
        return new URL(url).protocol
      } catch {
        return null
      }
    }

    /**
     * Refuse an off-origin URL, then re-home it in the system browser.
     *
     * The confinement is only livable because of this.  The login page carries
     * genuine outbound links — the reCAPTCHA notice points at
     * policies.google.com, and a footer link 302s to songtradr.com — and
     * refusing those without re-homing them leaves a dead link in a window with
     * no address bar to work around it.
     *
     * The OS browser is strictly less privileged than the navigation it
     * replaces: no Bandcamp cookie jar, no X-Kamp-Token injection, no preload.
     * This is applied to will-redirect as well as will-navigate because a user
     * click can reach its off-origin hop via a 302 — bandcamp.com's careers
     * link does exactly that — and Electron exposes no user-gesture flag to
     * tell that apart from a scripted redirect.
     */
    const divertExternal = (url: string, how: string): void => {
      const scheme = schemeOf(url)
      if (scheme !== 'https:' && scheme !== 'http:') {
        lastBlocked = url
        console.warn('[kamp login] refused %s to %s (scheme not openable)', how, url)
        return
      }
      const now = Date.now()
      if (lastDiverted.url === url && now - lastDiverted.at < 2000) return
      lastDiverted = { url, at: now }
      console.log('[kamp login] refused %s to %s — opening in the system browser', how, url)
      void shell.openExternal(url).catch((err) => {
        // It did not open after all, so this one really is a dead end.
        lastBlocked = url
        console.error('[kamp login] openExternal(%s) failed: %s', url, String(err))
      })
    }

    const settle = async (result: BandcampLoginResult): Promise<void> => {
      if (settled) return
      settled = true
      clearInterval(poll.timer)
      if (!loginWin.isDestroyed()) loginWin.destroy()
      resolve(result)
    }

    const sendLoginComplete = async (): Promise<void> => {
      // Once set, this call owns settling: the poll must not start a second
      // harvest while the POST is in flight, and the 'closed' handler must not
      // report the window this call destroys as a user cancel.
      harvesting = true
      const cookies = await loginSession.cookies.get({ url: 'https://bandcamp.com' })
      const payload = {
        cookies: cookies.map((c) => ({
          name: c.name,
          value: c.value,
          domain: c.domain ?? '.bandcamp.com',
          path: c.path ?? '/',
          expires: c.expirationDate ?? -1,
          httpOnly: c.httpOnly ?? false,
          secure: c.secure ?? false,
          sameSite: c.sameSite ?? 'Lax'
        })),
        origins: []
      }
      let result: BandcampLoginResult
      try {
        const res = await net.fetch('http://127.0.0.1:47483/api/v1/bandcamp/login-complete', {
          method: 'POST',
          headers: authHeaders({ 'Content-Type': 'application/json' }),
          body: JSON.stringify(payload)
        })
        // KAMP-750: a storage failure comes back as a 422 whose detail is the
        // actionable message ("make sure your keychain is unlocked..."), so
        // pass it through rather than a bare status code.
        result = res.ok
          ? { ok: true }
          : { ok: false, error: describeLoginCompleteFailure(res.status, await res.text()) }
      } catch (err) {
        result = { ok: false, error: err instanceof Error ? err.message : String(err) }
      }
      await closeAndCleanPartition()
      await settle(result)
    }

    /**
     * Close the login page, then clear what it left in the partition -- on
     * success AND failure.  The daemon either holds the auth cookies now, or
     * (KAMP-750) refused to store them because no keychain was available; in
     * neither case should the jar linger in the Chromium profile as plaintext,
     * or failing closed would just move the credential from the database into
     * Partitions/bandcamp.  A retry costs the user one more sign-in.
     */
    const closeAndCleanPartition = async (): Promise<void> => {
      // Close the page BEFORE cleaning up.  While it is alive its scripts
      // keep writing cookies: on a real login, bandcamp's analytics re-set
      // _ga after the removals below had already run, and it survived until
      // the next launch's sweep.  `harvesting` keeps the 'closed' handler
      // from reporting this as a user cancel.
      clearInterval(poll.timer)
      if (!loginWin.isDestroyed()) loginWin.destroy()
      // Not while the relay holds a cookie lease: this partition is the one
      // it injects into, and purging mid-request de-authenticates in-flight
      // Bandcamp traffic (KAMP-640).  The next launch's cleanBandcampSessions
      // sweep removes what is left.
      if (relayHoldsBandcampCookies()) {
        console.warn('[kamp login] relay in flight; partition cleanup deferred to next launch')
        return
      }
      // The daemon filters to its own allowlist (KAMP-746) — this side sends
      // everything and keeps no copy of that list.  Cloudflare's own state is
      // kept: see purgeBandcampPartitionCookies.
      //
      // The partition is its own on-disk profile (Partitions/bandcamp), so the
      // login page's other storage lands there too.  Nothing needs it after
      // login; cookies are excluded so Cloudflare's state survives.
      //
      // A failure here does not change the login's outcome, and the next
      // launch's sweep removes whatever was left.
      try {
        await purgeBandcampPartitionCookies(loginSession)
        await loginSession.clearStorageData({
          storages: [
            'localstorage',
            'indexdb',
            'serviceworkers',
            'cachestorage',
            'shadercache'
            // 'websql' is gone: Chromium removed WebSQL, and Electron 45 dropped
            // it from the storages type (KAMP-715).
          ]
        })
        await loginSession.clearCache()
      } catch (err) {
        console.warn('[kamp login] partition cleanup failed:', err)
      }
    }

    // KAMP-747: confine the window.  It carries a live Bandcamp cookie jar, so
    // whatever origin ends up here sees a logged-in Bandcamp session: fail
    // closed.  Since KAMP-745 the window runs on the Bandcamp partition and is
    // no longer inside the X-Kamp-Token injector, so this is defense in depth
    // rather than the only thing between a stray origin and the local API.
    //
    // will-navigate covers link clicks and window.location writes.  It is
    // main-frame-only by definition, which is what keeps third-party sub-frames
    // (the reCAPTCHA iframe) working, and it does NOT fire for loadURL — so the
    // initial load above cannot be refused by its own guard.
    loginWin.webContents.on('will-navigate', (event) => {
      if (isBandcampLoginUrl(event.url)) return
      event.preventDefault()
      divertExternal(event.url, 'will-navigate')
    })

    // A server-side 302 never reaches will-navigate, so without this the guard
    // above confines links but not redirects.  Two asymmetries with it:
    //   - will-redirect fires for SUB-FRAMES too (hence isMainFrame, which
    //     will-navigate has no need of).  Cancelling those would kill a 302
    //     inside the captcha frame and break the login it is meant to protect.
    //   - it has no loadURL exemption, so a redirect off the initial
    //     /login request does reach the allowlist.  That is intended.
    loginWin.webContents.on('will-redirect', (event) => {
      if (!event.isMainFrame) return
      if (isBandcampLoginUrl(event.url)) return
      event.preventDefault()
      divertExternal(event.url, 'will-redirect')
    })

    // Never open a second window: a child would share this window's Bandcamp
    // session and arrive with none of the guards above.  Everything goes
    // through divertExternal, so a popup lands in the system browser as the main window's handler does
    // — but unlike that handler the scheme is parsed first, so a non-http(s)
    // URL cannot be handed to the OS, and openExternal's rejectable promise
    // gets a catch.  A bandcamp.com popup is re-homed too rather than loaded in
    // place: replacing a half-filled login form has no undo in a window with no
    // back button, and loadURL would bypass the will-navigate guard beside it.
    loginWin.webContents.setWindowOpenHandler(({ url }) => {
      divertExternal(url, 'window.open')
      return { action: 'deny' }
    })

    poll.timer = setInterval(async () => {
      if (settled || harvesting) return
      const cookies = await loginSession.cookies.get({ url: 'https://bandcamp.com' })
      const loggedIn = cookies.some((c) => c.name === 'js_logged_in' && c.value === '1')
      // Re-check: another tick may have started harvesting during the await.
      if (loggedIn && !harvesting) await sendLoginComplete()
    }, 1000)

    loginWin.on('closed', () => {
      // sendLoginComplete destroys the window itself and settles on its own.
      if (harvesting) return
      // Name the refused navigation if there was one: this is the only channel
      // that reaches the user in a packaged build, where the console warnings
      // above go nowhere.  Both callers render result.error already.
      // A blocked navigation is not a plain cancel: the user may have closed
      // the window because it dead-ended, so that one is still reported.
      void settle(
        lastBlocked
          ? {
              ok: false,
              error: `Login window closed before completing sign-in. Navigation to ${lastBlocked} was blocked — report this if sign-in cannot be completed.`
            }
          : { ok: false, error: 'Login window closed before completing sign-in.', cancelled: true }
      )
    })
  })
}

// ---------------------------------------------------------------------------
// Bandcamp HTTP proxy relay
// ---------------------------------------------------------------------------
// bandcamp.py in the PyInstaller bundle cannot reach bandcamp.com directly
// because PyInstaller's OpenSSL has a different TLS fingerprint that Cloudflare
// flags.  The server broadcasts a "bandcamp.proxy-fetch" WebSocket event; the
// preload receives it and calls ipcRenderer.invoke("bandcamp:proxy-fetch"),
// which is handled here.  net.request runs on the Bandcamp partition
// (KAMP-745) so Chromium's TLS stack (real browser fingerprint, cf_clearance
// cookie) handles the request.

// x/y/width/height are always the window's *normal* (un-maximized,
// non-fullscreen) geometry, so un-maximizing after a restore lands on the size
// the user last chose rather than filling the screen (KAMP-676).
type WindowState = {
  x: number
  y: number
  width: number
  height: number
  maximized: boolean
  fullScreen: boolean
}

function windowStateFile(): string {
  return join(app.getPath('userData'), 'window-state.json')
}

function loadWindowState(): WindowState {
  const { width: sw, height: sh } = electronScreen.getPrimaryDisplay().workAreaSize
  const w = 900
  const h = 1000
  const defaults: WindowState = {
    x: Math.round((sw - w) / 2),
    y: Math.round((sh - h) / 2),
    width: w,
    height: h,
    maximized: false,
    fullScreen: false
  }
  try {
    const raw: unknown = JSON.parse(readFileSync(windowStateFile(), 'utf8'))
    if (typeof raw !== 'object' || raw === null) return defaults
    const f = raw as Partial<Record<keyof WindowState, unknown>>
    // Validate each field rather than casting the parsed JSON wholesale: a
    // truncated or hand-edited file would otherwise hand NaN/undefined straight
    // to the BrowserWindow constructor. Files written by builds before KAMP-676
    // simply lack the two flags and fall back to false.
    const num = (v: unknown, fallback: number): number =>
      typeof v === 'number' && Number.isFinite(v) ? v : fallback
    return {
      x: num(f.x, defaults.x),
      y: num(f.y, defaults.y),
      width: num(f.width, defaults.width),
      height: num(f.height, defaults.height),
      maximized: f.maximized === true,
      fullScreen: f.fullScreen === true
    }
  } catch {
    return defaults
  }
}

// The live state, kept in memory and mutated by the window event handlers. The
// handlers deliberately do NOT re-query the window for the flags: isFullScreen()
// is documented as unsafe to read during the asynchronous macOS fullscreen
// transition, so the flags are captured only from the discrete transition
// events, which fire once the transition has settled (KAMP-676).
let windowState: WindowState | null = null
let windowStateTimer: NodeJS.Timeout | null = null
// Set on 'before-quit' so teardown-time window events cannot rewrite the state
// we are about to persist — see the app.on('before-quit') handler.
let windowStateQuitting = false

function flushWindowState(): void {
  if (windowStateTimer !== null) {
    clearTimeout(windowStateTimer)
    windowStateTimer = null
  }
  if (windowState === null) return
  try {
    writeFileSync(windowStateFile(), JSON.stringify(windowState))
  } catch {
    // Non-critical — ignore write errors.
  }
}

function scheduleWindowStateSave(): void {
  // Debounced because 'moved' is an alias of 'move' on macOS and fires for every
  // frame of a drag; a synchronous write per frame blocks the UI thread. 'close'
  // flushes synchronously, so a pending save is never lost on quit.
  if (windowStateTimer !== null) return
  windowStateTimer = setTimeout(() => {
    windowStateTimer = null
    flushWindowState()
  }, 300)
}

// `atClose` bypasses the quitting guard: the close handler is the only geometry
// read on Linux, where 'moved'/'resized' never fire at all, so it must still run
// after 'before-quit'. Ordinary move/resize events stay gated so a teardown
// animation cannot write an intermediate rect.
function recordWindowGeometry(win: BrowserWindow, atClose = false): void {
  if (windowState === null) return
  if (windowStateQuitting && !atClose) return
  // Only record geometry from a settled normal state. A fullscreen animation
  // emits 'move' repeatedly with intermediate rects, and persisting one of
  // those as the normal size is worse than the bug this fixes.
  if (win.isMaximized() || win.isFullScreen()) return
  const { x, y, width, height } = win.getNormalBounds()
  windowState = { ...windowState, x, y, width, height }
  scheduleWindowStateSave()
}

function setWindowFlags(flags: Partial<Pick<WindowState, 'maximized' | 'fullScreen'>>): void {
  if (windowState === null || windowStateQuitting) return
  const next = { ...windowState, ...flags }
  // Kept mutually exclusive with fullscreen winning, so the ambiguous both-true
  // case never reaches disk and the restore path has no precedence to resolve.
  if (next.fullScreen) next.maximized = false
  windowState = next
  scheduleWindowStateSave()
}

function buildAppMenu(): void {
  // Build a minimal application menu that exposes Preferences (Cmd+,) under
  // the app name menu on macOS, while preserving standard Edit and Window items.
  const template: Electron.MenuItemConstructorOptions[] = [
    {
      label: app.name,
      submenu: [
        {
          label: 'Preferences…',
          accelerator: 'CmdOrCtrl+,',
          click: () => {
            // Send an IPC message to the focused renderer so it opens the dialog.
            const win = BrowserWindow.getFocusedWindow()
            win?.webContents.send('open-preferences')
          }
        },
        { type: 'separator' },
        { role: 'services' },
        { type: 'separator' },
        { role: 'hide' },
        { role: 'hideOthers' },
        { role: 'unhide' },
        { type: 'separator' },
        { role: 'quit' }
      ]
    },
    {
      label: 'Edit',
      submenu: [
        { role: 'undo' },
        { role: 'redo' },
        { type: 'separator' },
        { role: 'cut' },
        { role: 'copy' },
        { role: 'paste' },
        { role: 'selectAll' }
      ]
    },
    {
      label: 'View',
      submenu: [
        // Dev tools are only useful during development — hide them in the packaged app.
        ...(!app.isPackaged
          ? [
              { role: 'reload' as const },
              { role: 'forceReload' as const },
              { role: 'toggleDevTools' as const },
              { type: 'separator' as const }
            ]
          : []),
        { role: 'resetZoom' as const, accelerator: 'CommandOrControl+0' },
        // Custom click handler (not role) so the [-3, +3] clamp applies. The
        // native accelerator is kept without registerAccelerator:false so macOS
        // captures Cmd+= at the menu level, which prevents Chromium's built-in
        // zoom shortcut from also firing and double-stepping.
        {
          label: 'Zoom In',
          accelerator: 'CommandOrControl+=',
          click: (_, win) => {
            const bw = win as BrowserWindow | undefined
            if (bw) bw.webContents.setZoomLevel(Math.min(3, bw.webContents.getZoomLevel() + 1))
          }
        },
        // Zoom-out keyboard shortcut is handled via before-input-event (see
        // createWindow) because 'CommandOrControl+-' doesn't parse reliably.
        {
          label: 'Zoom Out',
          accelerator: 'CommandOrControl+-',
          registerAccelerator: false,
          click: (_, win) => {
            const bw = win as BrowserWindow | undefined
            if (bw) bw.webContents.setZoomLevel(Math.max(-3, bw.webContents.getZoomLevel() - 1))
          }
        },
        { type: 'separator' as const },
        { role: 'togglefullscreen' as const }
      ]
    },
    {
      label: 'Window',
      role: 'window',
      submenu: [{ role: 'minimize' }, { role: 'zoom' }, { role: 'close' }]
    }
  ]
  Menu.setApplicationMenu(Menu.buildFromTemplate(template))
}

function createWindow(): void {
  const restored = loadWindowState()
  windowState = restored

  // Create the browser window.
  const mainWindow = new BrowserWindow({
    // Destructured rather than spread: the constructor option is lowercase
    // `fullscreen`, so spreading this object would pass a camelCase `fullScreen`
    // that silently does nothing (TypeScript does not flag excess properties
    // arriving via spread).
    x: restored.x,
    y: restored.y,
    width: restored.width,
    height: restored.height,
    // Only ever set when true. Electron: "When explicitly set to false the
    // fullscreen button will be hidden or disabled on macOS" — passing false on
    // a normal launch would take away the green traffic-light button.
    ...(restored.fullScreen ? { fullscreen: true as const } : {}),
    minWidth: 800,
    minHeight: 600,
    show: false,
    autoHideMenuBar: true,
    // Match the app's dark background so the native window surface never
    // shows through as white gutters during resize or repaint.
    backgroundColor: theme.bg,
    // Hide the native title bar on macOS and Windows — the view-tabs nav takes
    // its place and acts as the drag region. macOS keeps traffic lights at
    // top-left; Windows keeps min/max/close as an overlay at top-right (see
    // the .view-tabs right-padding in layout.css that reserves space for it).
    ...(process.platform === 'darwin' || process.platform === 'win32'
      ? { titleBarStyle: 'hidden' as const }
      : {}),
    ...(process.platform === 'win32'
      ? { titleBarOverlay: { color: theme.bg, symbolColor: '#e6e6e6' } }
      : {}),
    ...(process.platform === 'linux' ? { icon } : {}),
    webPreferences: {
      preload: join(__dirname, '../preload/index.js'),
      sandbox: false
    }
  })

  mainWindow.on('ready-to-show', () => {
    // maximize() before show(): Electron's maximize "will also show (but not
    // focus) the window if it isn't being displayed already", so the window
    // first appears already maximized rather than popping from small to large,
    // and the show() below supplies the focus maximize withholds. Fullscreen
    // needs nothing here — it came from the constructor option above.
    if (restored.maximized) mainWindow.maximize()
    mainWindow.show()
  })

  // Persist geometry on move/resize, and the maximized/fullscreen flags from
  // their own transition events — see the windowState helpers for why the flags
  // cannot be read from the geometry handlers (KAMP-676).
  mainWindow.on('moved', () => recordWindowGeometry(mainWindow))
  mainWindow.on('resized', () => recordWindowGeometry(mainWindow))
  mainWindow.on('maximize', () => setWindowFlags({ maximized: true }))
  mainWindow.on('unmaximize', () => setWindowFlags({ maximized: false }))
  // Guarded because macOS can emit a fullscreen transition while the window is
  // being torn down, and sending to a destroyed webContents throws.
  const notifyFullScreen = (on: boolean): void => {
    if (!mainWindow.isDestroyed() && !mainWindow.webContents.isDestroyed()) {
      mainWindow.webContents.send('window:full-screen', on)
    }
  }
  mainWindow.on('enter-full-screen', () => {
    setWindowFlags({ fullScreen: true })
    notifyFullScreen(true)
  })
  mainWindow.on('leave-full-screen', () => {
    // isMaximized() is safe to read here: the transition has settled by the
    // time this fires, and on macOS leaving fullscreen can land on a zoomed
    // window rather than a normal one.
    setWindowFlags({ fullScreen: false, maximized: mainWindow.isMaximized() })
    notifyFullScreen(false)
  })
  // 'moved'/'resized' are macOS+Windows only, so without this Linux never
  // persisted window geometry at all. Also the flush point for any debounced
  // save still pending when the user quits.
  mainWindow.on('close', () => {
    recordWindowGeometry(mainWindow, true)
    flushWindowState()
  })

  // KAMP-744: only this window's main frame is trusted with the injected
  // X-Kamp-Token (see kampTokenScope.ts).  Keyed by id and removed on destroy
  // so a window recreated on macOS 'activate' is trusted and a stale id is not.
  const wcId = mainWindow.webContents.id
  trustedWebContents.add(wcId)
  mainWindow.webContents.once('destroyed', () => trustedWebContents.delete(wcId))

  mainWindow.webContents.setWindowOpenHandler((details) => {
    // Same gate as the shell:open-external IPC (KAMP-791): web pages only.
    openExternalWebPage(details.url, 'window.open')
    return { action: 'deny' }
  })

  // Zoom-out: 'CommandOrControl+-' doesn't register reliably (Electron parser
  // ambiguity on '-'), so intercept via physical key code instead.
  // Zoom-in uses a native menu accelerator whose OS-level capture prevents
  // Chromium's built-in Cmd+= from also firing — so no before-input-event
  // handling needed (and adding it would double-step).
  mainWindow.webContents.on('before-input-event', (event, input) => {
    // View cycling (KAMP-560): Ctrl+Tab / Ctrl+Shift+Tab step through the top-level
    // tabs. Handled here (not in the renderer) because keydown does not cross the
    // sandboxed-extension iframe boundary, so a renderer listener would miss the
    // event whenever an extension tab is focused. preventDefault stops the page from
    // receiving the keydown (so the default Tab focus-traversal is suppressed too).
    // Ctrl on all platforms — macOS Cmd+Tab is the OS app switcher and unreachable.
    // Must come BEFORE the zoom early-return below, which rejects Shift.
    if (
      input.type === 'keyDown' &&
      input.code === 'Tab' &&
      input.control &&
      !input.alt &&
      !input.meta
    ) {
      event.preventDefault()
      mainWindow.webContents.send('cycle-view', input.shift ? 'prev' : 'next')
      return
    }

    // Zoom-out: 'CommandOrControl+-' doesn't register reliably (Electron parser
    // ambiguity on '-'), so intercept via physical key code instead.
    if (input.type !== 'keyDown' || input.shift || input.alt) return
    const cmdOrCtrl = process.platform === 'darwin' ? input.meta : input.control
    if (cmdOrCtrl && input.code === 'Minus') {
      mainWindow.webContents.setZoomLevel(Math.max(-3, mainWindow.webContents.getZoomLevel() - 1))
    }
  })

  // HMR for renderer base on electron-vite cli.
  // Load the remote URL for development or the local html file for production.
  if (is.dev && process.env['ELECTRON_RENDERER_URL']) {
    mainWindow.loadURL(process.env['ELECTRON_RENDERER_URL'])
  } else {
    mainWindow.loadFile(join(__dirname, '../renderer/index.html'))
  }
}

// This method will be called when Electron has finished
// initialization and is ready to create browser windows.
// Some APIs can only be used after this event occurs.
app.whenReady().then(async () => {
  electronApp.setAppUserModelId('com.kamp.app')

  buildAppMenu()

  // KAMP-716: opt-in per-process sampling (KAMP_DIAGNOSTICS=1). Started before
  // the window so the baseline includes startup. No-op when the env var is unset.
  startDiagnostics()

  // The renderer probe asks before arming itself: an always-on rAF loop would
  // itself be one more animation running on an unfocused window.
  ipcMain.handle('diagnostics:enabled', () => diagnosticsEnabled())

  // The renderer's animation-activity probe reports here (KAMP-704). Writing
  // from main rather than the renderer keeps file I/O off the render thread --
  // the very thing being measured.
  ipcMain.on(
    'diagnostics:renderer-sample',
    (
      _event,
      sample: {
        focused: boolean
        hidden: boolean
        appRafRequests: number
        runningAnimations: number
      }
    ) => {
      writeRendererSample(sample)
    }
  )

  // Default open or close DevTools by F12 in development
  // and ignore CommandOrControl + R in production.
  // see https://github.com/alex8088/electron-toolkit/tree/master/packages/utils
  app.on('browser-window-created', (_, window) => {
    optimizer.watchWindowShortcuts(window)
  })

  // IPC test
  ipcMain.on('ping', () => console.log('pong'))

  // The Crate preview's state, forwarded by the preload on every
  // discovery.preview event and once on WS open (KAMP-736).
  //
  // Two jobs. It decides what the OS is told while a preview is audible, and on
  // Windows that is load-bearing rather than cosmetic: SMTC resolves the
  // physical play/pause key to a Play or a Pause event from the PlaybackStatus
  // we advertise, so a Stopped queue advertised over a playing preview sends
  // `play` — and no amount of arbitration in the daemon can turn that back into
  // the pause the user pressed.
  //
  // Every transition is re-advertised, including into `paused` and back out to
  // `idle`. An early return on anything but `playing` was the first cut's bug:
  // pausing with the spacebar left the control showing a pause icon, because
  // the last thing the helper had been told was `playing: true` and nothing
  // ever corrected it. Letting go of the widget re-asserts the queue, which
  // nothing else does — the preview took the floor by pausing main, so there is
  // no play_state.changed coming to do it.
  ipcMain.on('preview:state-changed', (_event, snapshot: { state?: string; title?: string }) => {
    _previewState = {
      state: snapshot.state ?? 'idle',
      title: snapshot.title ?? ''
    }
    advertiseNowPlaying()
  })

  // Forward player state from the preload to the Now Playing helper.
  // The preload sends this on every track.changed / play_state.changed WS event
  // and once on WS open (initial fetch), so the helper stays in sync.
  ipcMain.on(
    'player:state-changed',
    (
      _event,
      state: {
        current_track: {
          title: string
          artist: string
          album_artist: string
          album: string
          embedded_art: boolean
        } | null
        playing: boolean
        position: number
        duration: number
      }
    ) => {
      // Remembered unconditionally, advertised only when the preview is not
      // holding the widget. Main's state still CHANGES while a preview runs —
      // the preview takes the floor by pausing it — and that is exactly the
      // state we need to re-assert when the preview lets go.
      _lastMainState = state

      // The preview outranks the queue for what the OS is told (KAMP-736). It
      // is what the user can hear, and on Windows the advertised status also
      // decides whether the physical key arrives as Play or Pause — so
      // advertising a Stopped queue while a crate record plays is precisely
      // what made that key unfixable from the daemon side.
      if (_previewHoldsWidget()) return
      advertiseMain()
    }
  )

  ipcMain.handle('kamp:get-extensions', () => discoverExtensions())

  ipcMain.handle('bandcamp:begin-login', () => openBandcampLogin())

  type BandcampCookie = {
    name: string
    value: string
    domain: string
    path: string
    expires: number
    httpOnly: boolean
    secure: boolean
    sameSite: string
  }

  // --- Bandcamp cookie lease (KAMP-640) ---------------------------------
  // Relayed requests run CONCURRENTLY: the preload fires ipcRenderer.invoke
  // per WebSocket event without awaiting, and ipcMain.handle runs each async
  // callback concurrently. They all share one cookie jar — the Bandcamp
  // partition (KAMP-745; session.defaultSession before that).
  //
  // Injecting and deleting per request therefore raced: whichever request
  // finished first deleted the cookies out from under every request still in
  // flight, which then went out UNAUTHENTICATED and came back 429. That is why
  // the download queue cascaded on Windows and in packaged builds while macOS
  // (which never uses the relay — each thread has its own requests.Session)
  // stayed stable, and why it got worse exactly when concurrency was highest.
  //
  // So: reference-count the injection. The first request in injects, concurrent
  // requests await that same promise, and the cookies are removed only once the
  // last in-flight request has released. The security property is unchanged —
  // cookies are absent from the session store whenever nothing is in flight.
  let cookieLeases = 0
  let cookieInjection: Promise<string[]> | null = null
  let cookieRemoval: Promise<void> | null = null
  relayHoldsBandcampCookies = () => cookieLeases > 0

  async function injectBandcampCookies(): Promise<string[]> {
    // In the PyInstaller bundle, cookies are stored by the daemon rather than
    // in the Bandcamp partition (cleared after login to avoid plaintext on disk).
    // Fetch them from the daemon endpoint rather than reading from the WS payload
    // so auth cookies are never broadcast to all WS clients.
    const cookieResp = await net.fetch('http://127.0.0.1:47483/api/v1/bandcamp/session-cookies', {
      headers: mainAuthHeaders()
    })
    if (!cookieResp.ok) {
      // A 403 here means the main token is missing or stale; surface it rather
      // than proceeding unauthenticated (which Bandcamp answers with 429).
      throw new Error(`session-cookies: HTTP ${cookieResp.status}`)
    }
    const { cookies } = (await cookieResp.json()) as { cookies: BandcampCookie[] }
    const injectedNames: string[] = []
    for (const c of cookies) {
      const sameSiteLower = c.sameSite?.toLowerCase()
      const sameSite = (['lax', 'strict', 'no_restriction', 'unspecified'] as const).includes(
        sameSiteLower as never
      )
        ? (sameSiteLower as 'unspecified' | 'no_restriction' | 'lax' | 'strict')
        : 'unspecified'
      try {
        await bandcampSession().cookies.set({
          url: `https://${c.domain.replace(/^\./, '')}`,
          name: c.name,
          value: c.value,
          domain: c.domain,
          path: c.path,
          secure: c.secure,
          httpOnly: c.httpOnly,
          expirationDate: c.expires > 0 ? c.expires : undefined,
          sameSite
        })
        injectedNames.push(c.name)
      } catch {
        // Non-fatal: skip cookies that fail to set (e.g. malformed domain).
      }
    }
    return injectedNames
  }

  async function acquireBandcampCookies(): Promise<void> {
    cookieLeases += 1
    // Increment before awaiting: a request arriving mid-injection must hold a
    // lease already, or the injecting request could release to 0 and delete the
    // cookies the newcomer is about to depend on.
    if (cookieInjection === null) {
      // Chain behind any cleanup still draining, or that cleanup's removals
      // would delete the cookies this injection is about to write — the same
      // race one level down.
      const priorRemoval = cookieRemoval
      cookieInjection = (async () => {
        if (priorRemoval !== null) await priorRemoval
        return injectBandcampCookies()
      })()
    }
    try {
      await cookieInjection
    } catch (err) {
      // Injection failed — the request proceeds and fails on its own terms
      // rather than hanging. The lease is still released by the caller.
      console.warn('[kamp] Bandcamp cookie injection failed:', err)
    }
  }

  async function releaseBandcampCookies(): Promise<void> {
    cookieLeases -= 1
    if (cookieLeases > 0 || cookieInjection === null) return
    const pending = cookieInjection
    cookieInjection = null
    cookieRemoval = (async () => {
      let names: string[] = []
      try {
        names = await pending
      } catch {
        return // nothing was injected
      }
      for (const name of names) {
        try {
          await bandcampSession().cookies.remove('https://bandcamp.com', name)
        } catch {
          // Non-fatal: a cookie that will not delete must not break the response.
        }
      }
    })()
    await cookieRemoval
  }

  ipcMain.handle(
    'bandcamp:proxy-fetch',
    async (
      _event,
      req: {
        id: string
        url: string
        method: string
        headers: Record<string, string>
        body: string | null
      }
    ) => {
      await acquireBandcampCookies()
      try {
        return await runProxyFetch(req)
      } finally {
        // finally, so a throw or timeout cannot leak a lease and pin the
        // cookies in the session store for the life of the process.
        await releaseBandcampCookies()
      }
    }
  )

  async function runProxyFetch(req: {
    id: string
    url: string
    method: string
    headers: Record<string, string>
    body: string | null
  }): Promise<void> {
    let status = 502
    let body = 'net.fetch error'
    let contentType = 'text/plain'
    let url = req.url

    try {
      // Use net.request (Node.js IncomingMessage) instead of net.fetch (undici) so
      // response headers are plain objects with no ByteString validation.
      // net.fetch wraps response headers in undici's Headers class, which throws an
      // uncaught TypeError inside ClientRequest.emit for values with code points
      // > 0xFF (e.g. non-ASCII Content-Disposition filenames from Bandcamp CDN).
      // That exception bypasses our try/catch and crashes the main process.
      const safeHeaders = Object.fromEntries(
        Object.entries(req.headers).filter(([, v]) => [...v].every((c) => c.charCodeAt(0) <= 0xff))
      )
      const result = await new Promise<{
        status: number
        body: string
        contentType: string
        url: string
      }>((resolve, reject) => {
        let finalUrl = req.url
        const request = net.request({
          method: req.method,
          url: req.url,
          session: bandcampSession(),
          useSessionCookies: true
        })
        for (const [k, v] of Object.entries(safeHeaders)) {
          request.setHeader(k, v)
        }
        // Track the final URL through redirects (popplers5.bandcamp.com →
        // bcbits.com). followRedirect() must be called synchronously here.
        //
        // KAMP-638: the daemon may now ask for an artist's custom domain.  Its
        // session cookies are scoped to .bandcamp.com, so Chromium sends that
        // host none, exactly as macOS dev's requests.Session does.  A redirect
        // could still carry the request somewhere cookies DO attach, or off
        // https; relayRedirectAllowed refuses both (see relayRedirect.ts).
        request.on('redirect', (_code, _method, redirectUrl) => {
          if (!relayRedirectAllowed(finalUrl, redirectUrl)) {
            // abort() emits 'abort', not 'error', so resolve here or the
            // promise would hang until the daemon's own timeout.
            request.abort()
            resolve({
              status: 502,
              body: `relay refused redirect ${finalUrl} -> ${redirectUrl}`,
              contentType: 'text/plain',
              url: finalUrl
            })
            return
          }
          finalUrl = redirectUrl
          request.followRedirect()
        })
        request.on('response', (response) => {
          const resStatus = response.statusCode
          const ct = response.headers['content-type']
          const resContentType = Array.isArray(ct) ? ct[0] : (ct ?? 'text/html')
          if (req.method === 'HEAD') {
            // HEAD responses have no body per HTTP spec — resolve immediately.
            resolve({ status: resStatus, body: '', contentType: resContentType, url: finalUrl })
            return
          }
          const chunks: Buffer[] = []
          let totalBytes = 0
          // Bandcamp API responses are at most a few KB. 10 MB guards against
          // stale GET events (from before the HEAD fix) buffering entire ZIPs.
          const MAX_BODY = 10 * 1024 * 1024
          response.on('data', (chunk: Buffer) => {
            totalBytes += chunk.length
            if (totalBytes <= MAX_BODY) chunks.push(chunk)
          })
          response.on('end', () => {
            resolve({
              status: totalBytes > MAX_BODY ? 413 : resStatus,
              body: Buffer.concat(chunks).toString('utf-8'),
              contentType: resContentType,
              url: finalUrl
            })
          })
          response.on('error', reject)
        })
        request.on('error', reject)
        if (req.body) request.write(req.body)
        request.end()
      })
      status = result.status
      body = result.body
      contentType = result.contentType
      url = result.url
    } catch (err) {
      body = String(err)
    }

    // Cookie removal is NOT done here — see releaseBandcampCookies. Removing
    // per request deleted them out from under other in-flight requests.
    await net.fetch('http://127.0.0.1:47483/api/v1/bandcamp/fetch-result', {
      method: 'POST',
      headers: authHeaders({ 'Content-Type': 'application/json' }),
      body: JSON.stringify({ id: req.id, status, body, content_type: contentType, url })
    })
  }

  ipcMain.handle('kamp:install-extension', (_event, source: 'npm' | 'local', nameOrPath: string) =>
    installExtension(source, nameOrPath)
  )

  ipcMain.handle('kamp:uninstall-extension', (_event, id: string) => uninstallExtension(id))

  ipcMain.on('shell:show-item-in-folder', (_event, filePath: string) => {
    shell.showItemInFolder(filePath)
  })

  // KAMP-558: open a folder (the Music Library) in Finder/Explorer. shell.openPath
  // reports failure via a resolved non-empty string (never throws), so surface it
  // in the log rather than failing silently when the folder is missing/renamed.
  ipcMain.on('shell:open-path', (_event, path: string) => {
    if (!path) return
    void shell.openPath(path).then((err) => {
      if (err) console.error(`[kamp] shell.openPath(${path}) failed: ${err}`)
    })
  })

  ipcMain.on('shell:open-external', (_event, url: unknown) => {
    openExternalWebPage(url, 'shell:open-external')
  })

  // KAMP-631: sync the native window chrome to the active palette. Deriving
  // both the background and the Windows titlebar overlay from the shared themes
  // table here (rather than passing colors in) keeps a single source of truth —
  // the create-vs-update divergence that left the native bg pinned to the
  // default '#141414' (the letterbox seam) is exactly what a second copy caused.
  // Called from both startup (main.tsx) and interactive switches (store.setTheme).
  ipcMain.on('kamp:sync-theme-chrome', (_event, name: string) => {
    const win = BrowserWindow.getAllWindows()[0]
    if (!win) return
    const t = themes[name as ThemeName] ?? theme
    win.setBackgroundColor(t.bg)
    // setTitleBarOverlay throws on a window created without an overlay (macOS/
    // Linux have none), so guard to win32 where the window is created with one.
    if (process.platform === 'win32') {
      win.setTitleBarOverlay({ color: t.bg, symbolColor: t.text })
    }
  })

  ipcMain.handle('update:dismiss', (_event, version: string) => {
    writeUpdateState({ dismissedVersion: version })
  })

  // Renderer calls this on mount so it can pick up an update that resolved
  // before ipcRenderer.on('update:available') was registered (timing race).
  ipcMain.handle('update:get-pending', () => _pendingUpdate)

  // Same timing race as above, for fullscreen (KAMP-676): a window restored
  // fullscreen is already fullscreen before the renderer loads, so the
  // enter-full-screen event has long fired by the time the renderer subscribes.
  // Resolved against the asking window rather than getAllWindows()[0], which
  // can be the Bandcamp login window.
  ipcMain.handle('window:is-full-screen', (event) => {
    return BrowserWindow.fromWebContents(event.sender)?.isFullScreen() ?? false
  })

  ipcMain.handle('open-directory', async () => {
    const result = await dialog.showOpenDialog({
      properties: ['openDirectory', 'createDirectory'],
      title: 'Choose Music Library Folder',
      defaultPath: join(homedir(), 'Music')
    })
    return result.canceled ? null : result.filePaths[0]
  })

  // Reinstall community extensions from the manifest. This ensures they are
  // present in node_modules in packaged builds where node_modules may not
  // survive between launches. Already-installed packages are a fast no-op.
  const manifest = readManifest()
  if (manifest.length > 0) {
    const results = await Promise.allSettled(
      manifest.map((entry) =>
        entry.source === 'local'
          ? installExtension('local', entry.path)
          : installExtension('npm', entry.name)
      )
    )
    results.forEach((r, i) => {
      if (r.status === 'fulfilled' && !r.value.ok) {
        console.warn(`[kamp] failed to reinstall extension "${manifest[i].name}": ${r.value.error}`)
      } else if (r.status === 'rejected') {
        console.warn(`[kamp] failed to reinstall extension "${manifest[i].name}":`, r.reason)
      }
    })
  }

  // Start the kamp server if it isn't already running. The renderer's
  // existing reconnect loop handles the brief gap while the server starts up.
  await startServer()

  // Inject X-Kamp-Token on requests to the local API that cannot carry it
  // themselves — <img src> art loads and the WebSockets.  This keeps art URLs
  // free of the token so the browser HTTP cache is stable across daemon
  // restarts (the token changes each time, but the URL doesn't).
  //
  // KAMP-744: SCOPED, not blanket.  Only the main window's main frame, plus
  // album-art images from any frame (the extension SDK's getAlbumArtUrl).
  // The community-extension iframe shares this session; injecting for every
  // frame authenticated it against the whole API, Bandcamp cookie jar
  // included.  The rules and their rationale live in kampTokenScope.ts — do
  // not widen this filter or bypass the predicate.
  //
  // Default session ONLY (KAMP-745).  It is deliberately not registered on the
  // Bandcamp partition: nothing on that partition should carry the Kamp token.
  session.defaultSession.webRequest.onBeforeSendHeaders(
    { urls: ['http://127.0.0.1:47483/*', 'ws://127.0.0.1:47483/*'] },
    (details, callback) => {
      let inject = false
      try {
        inject = shouldInjectKampToken(details, trustedMainFrame)
      } catch {
        // A disposed WebFrameMain throws on property access: fail closed.
      }
      const token = inject ? readKampToken() : null
      const requestHeaders = { ...details.requestHeaders }
      if (token) requestHeaders['X-Kamp-Token'] = token
      callback({ requestHeaders })
    }
  )

  // The Bandcamp Content-Disposition sanitiser lives on the Bandcamp partition
  // (see bandcampSession()).  Clean both sessions before the renderer exists:
  // it is the only source of relayed requests, so awaiting here is what keeps
  // the partition sweep from racing a lease (see cleanBandcampSessions).
  await cleanBandcampSessions()

  // Start the Now Playing helper after the server so it can accept key events
  // immediately. The preload primes it with current player state on WS connect.
  startNowPlayingHelper()

  createWindow()

  // Check for updates once per launch after the window is created. The fetch
  // is async so the renderer will have mounted and subscribed before the IPC
  // event fires even on fast local networks.
  const mainWin = BrowserWindow.getAllWindows()[0]
  if (mainWin) void checkForUpdate(mainWin)

  app.on('activate', function () {
    // On macOS it's common to re-create a window in the app when the
    // dock icon is clicked and there are no other windows open.
    if (BrowserWindow.getAllWindows().length === 0) createWindow()
  })
})

// Freeze the persisted window state once a quit starts (KAMP-676). macOS tears
// down the fullscreen space during termination, and if that emits
// 'leave-full-screen' the handler would clear the flag moments before 'close'
// flushes it — so quitting from fullscreen would silently fail to restore it,
// which is the most likely path for this bug in the first place. The state at
// the moment the user chose to quit is the state worth keeping.
app.on('before-quit', () => {
  windowStateQuitting = true
  appQuitting = true
})

// Quit when all windows are closed, except on macOS. There, it's common
// for applications and their menu bar to stay active until the user quits
// explicitly with Cmd + Q.
app.on('window-all-closed', () => {
  if (process.platform !== 'darwin') {
    app.quit()
  }
})

// Kill the server and Now Playing helper when the app exits.
// On POSIX, send SIGTERM so the daemon can flush deferred ops (5 s window),
// then SIGKILL if it hasn't exited within 8 s.  On Windows there is no
// catchable SIGTERM, so we fall through to the existing force-kill path.
// `process.on('exit')` is the synchronous fallback for abrupt exits.
app.on('will-quit', (event) => {
  stopDiagnostics()
  stopNowPlayingHelper()

  if (!serverProcess?.pid || process.platform === 'win32') {
    stopServer()
    return
  }

  // Prevent the app from quitting until the daemon exits or times out.
  event.preventDefault()

  const child = serverProcess
  const pid = serverProcess.pid
  serverProcess = null // prevent double-kill in process.on('exit')

  const killTimer = setTimeout(() => {
    try {
      process.kill(-pid, 'SIGKILL')
    } catch {
      /* already gone */
    }
    app.exit(0)
  }, 8000)

  child.on('exit', () => {
    clearTimeout(killTimer)
    app.exit(0)
  })

  try {
    process.kill(-pid, 'SIGTERM')
  } catch {
    clearTimeout(killTimer)
    app.exit(0)
  }
})
process.on('exit', stopServer)

// In this file you can include the rest of your app's specific main process
// code. You can also put them in separate files and require them here.
