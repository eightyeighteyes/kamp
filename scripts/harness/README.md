# scripts/harness: drive the real daemon and mpv, isolated

A library for ticket harnesses (KAMP-815). In a few lines a script can start a
real kamp daemon and mpv on scratch state, drive it over the HTTP API, record
WebSocket events, read daemon.log and mpv's own properties, and run the same
scenarios against an older ref or a one-line mutant as a positive control.
Renderer behaviour is driven over CDP against real Electron (KAMP-817; see
the Electron section).

## Quick start

From the repo root:

```bash
# macOS
.venv/bin/python -m scripts.harness smoke
# Windows (Smart App Control blocks the venv launchers; see kamp_ui/CLAUDE.md)
poetry run python -m scripts.harness smoke
```

`smoke` builds a two-album synthetic library, starts a daemon on a free port,
plays, checks the position advances, presses Next and waits for
`track.changed`, then checks the port is free, the process group and mpv are
gone, and no production state file changed. The scratch dir is printed and
always kept (evidence after a failure; the harness never deletes a path).

A ticket script (put it in the scratchpad, run it from the repo root with the
repo on `PYTHONPATH`):

```python
from pathlib import Path
from scripts.harness import IsolatedDaemon, build_library

scratch = Path("/tmp/kamp-harness-1234")
lib = build_library(scratch / "media" / "library", {"AlbumA": 4, "AlbumB": 2})
with IsolatedDaemon(scratch / "run", seed=lib) as d:
    d.api.post("/api/v1/library/scan")
    d.api.post("/api/v1/player/volume", {"volume": 0})
    with d.recorder() as ws:
        d.api.post("/api/v1/player/play",
                   {"album_artist": "Harness", "album": "AlbumA", "track_index": 0})
        d.api.wait_for(lambda s: s["playing"], 20, "playing")
```

Import as `from scripts.harness import ...`, never `import harness`.

## What is guaranteed, and how

Every guard runs in the harness parent **and again inside every Python process
the harness starts**: `harness_env` puts `_site/` on `PYTHONPATH`, so the
daemon and each `multiprocessing` spawn child (syncer, pipeline, extension
workers) import `_site/sitecustomize.py` before any kamp code. It needs no
product change, so it works on any tree, including refs older than the
harness.

| Guard | Where | Test |
|---|---|---|
| State dir cannot be, sit inside, or contain the production one, and must be under the scratch root | `isolation.assert_isolated`; child exits 70 with `KAMP_HARNESS_FATAL` | `test_harness_isolation.py`, `test_harness_site.py` |
| Port must be free; 47483 needs `allow_default_port=True` | `isolation.check_port` | both, plus `test_harness_daemon.py` |
| The daemon is ours: it answers the scratch token (a foreign daemon answers 401) | `IsolatedDaemon._verify_owner` | `test_harness_daemon.py` |
| The guard is loaded in the daemon's own pid (`markers/harness-loaded.<pid>`) | `IsolatedDaemon._verify_guard` | refusal control starts the stand-in without `_site` |
| The daemon runs the tree under test (child probe **and** daemon.log's `kamp <ver> (Python <ver>, <path>)` line) | `controls.assert_imported_from`, `_verify_log_tree` | `test_harness_controls.py`, `test_harness_daemon.py` |
| Keychain modules cannot be imported; `keyring` is an in-memory backend | `sys.modules[...] = None`, `keyring.set_keyring(MemoryKeyring())` | incl. a spawn grandchild; darwin and win32 controls |
| No non-loopback connect or DNS lookup | `socket.socket.connect`/`connect_ex`, `socket.getaddrinfo` | control without the harness |
| mpv gets `--ao=null` and its IPC endpoint is recorded | post-import hook on `kamp_core.playback` | stub tree; real daemon reads `current-ao == "null"` |

A seeded production copy has its `sessions`, `player_state` and `queue_state`
rows deleted (copy only; the source is copied as bytes and never opened).

### Limits (read before relying on it)

- **The network guard covers Python's socket module only.** requests, urllib3,
  urllib and asyncio's default loop go through it. C code that opens its own
  sockets does not: uvloop/libuv (uvicorn's optional loop), and mpv itself.
  Proxy env vars point mpv/ffmpeg at a dead loopback port as a best effort.
- **A production seed points at your real music files.** It needs
  `allow_production_copy=True`. A scenario on it must not call tag-writing or
  move/rename endpoints: they change the real files, and no state-dir snapshot
  would notice.
- **Bandcamp traffic is hard-wired to 47483** (`bandcamp._PROXY_FETCH_URL`,
  used on Windows and frozen builds). A free-port daemon that reached a
  Bandcamp path would post to the *real* daemon, which answers 401. Nothing in
  the harness lifts the network guard today; any future Bandcamp mode must
  deal with this first.
- **`--ao=null` hides buffer-timing bugs (KAMP-508).** Playback runs in real
  time, but with no device buffer a late fade, an underrun at a gapless
  boundary, or the mute gate on a refill cannot show up. Verify those on a
  real device. `IsolatedDaemon(ao_null=False)` plays through the default
  output.
- **macOS CI runs the guard tests, not the e2e ones.** The `sandbox-macos` job
  runs `tests/test_harness_*.py`; the `harness`-marked tests need mpv and run
  locally only (`pytest -m harness --no-cov`).
- **Copying a live database is not atomic.** Quit Kamp before seeding from
  production when the copy must be exact.

## API

| Module | What |
|---|---|
| `isolation` | `ScratchLayout`, `harness_env`, `assert_isolated`, `check_port`, `free_port`, `seed_from_production`, `PRODUCTION_STATE_DIR` |
| `daemon` | `IsolatedDaemon(scratch, code_dir=, port=, allow_default_port=, seed=, allow_production_copy=, ao_null=, log_level=)` with `.api`, `.recorder()`, `.log`, `.mpv_ipc()`, `.settle()`, `.restart(hard=True)`, `.stop()` |
| `api` | `ApiClient` (`get/post/delete`, `state()`, `wait_for(pred, timeout, what)`), `WsRecorder` (`count(kind, since, until)`, `wait_for(kind, timeout, since)`), `LogTail` (`mark()`, `lines_since(mark, contains=)`, `wait_for_line`) |
| `media` | `build_library(root, albums, artist=, seconds=40, fmt="mp3"\|"flac")`, `encode_audio`, `find_mpv`, `SlowAudioServer(dir, latency_s, ttl_s=)` |
| `mpv` | `MpvIpcClient(server_arg)` (`get`, `command`, `observe`), `headless_engine()` |
| `controls` | `worktree(ref, scratch)`, `mutant(path, old, new, scratch)`, `Scenario`, `run_scenarios`, `check_controls`, `StateSnapshot` |
| `process` | `ProcessTree` (POSIX process group / Windows `taskkill /T /F`) |
| `electron` (Python) | `ElectronRun(scratch, code_dir=, ui_dir=, seed=, build=)` with `.drive(argv, timeout=)` -> `DriverResult` (`.complete(names)`), `.teardown`; `linked_node_modules`, `kill_electron_survivors`, `REAL_USER_DATA_DIR`, `HarnessRefused` |
| `electron.mjs` (Node) | `withKamp(fn)`, `check(ok, name, detail)`, `finish()`, plus the pieces it is built from: `readHandoff`, `proveHarnessDaemon`, `launchKamp`, `connectCdp`, `killTree`, `waitForLocalStorage` |

Notes:

- `seed` is `"empty"`, a `SyntheticLibrary`, a database `Path`, or
  `"production"`.
- `stop()` settles first: it pauses, waits for `playing == False`, then 1 s.
  The Lua fade applies a pause a few hundred ms late, and skipping the settle
  failed 8 of 12 KAMP-793 scenarios. Pass `after_each=d.settle` to
  `run_scenarios`.
- `restart(hard=True)` is what a crash looks like. The position is saved every
  5 s, so wait more than that before restarting in a restore scenario.
- Gapless shows only in daemon.log (`eof: had_lookahead=`, needs
  `log_level="DEBUG"`, the default).
- Tracks shorter than 15 s are never gapless (`_GAPLESS_GUARD_SECS`), so
  `build_library` refuses them.
- `check_controls` raises `HarnessCannotFail` when a control passes everything,
  passes or skips an expected failure, or no control exists. A skip is never a
  pass.

## Worked examples

### 1. KAMP-793 Previous (committed, run against the library)

`examples/kamp793_previous.py` is the harness that verified PR #897, ported.

```bash
.venv/bin/python -m scripts.harness.examples.kamp793_previous --controls
```

It runs 12 scenarios on three trees: the branch must pass all 12;
`1a26797c^` (before the fix, through `worktree`) must fail exactly the 9
changed behaviours and pass the 3 unchanged ones; the mutant (the lookahead
re-arm deleted from Previous's restart branch, through `mutant`) must fail only
"restart near end keeps gapless", with `had_lookahead=False` in daemon.log.
The expectations were written from the diff before any control ran.

### 2. KAMP-799 gapless over a slow stream (sketch, run once by hand)

The stream path's failure modes come from `SlowAudioServer`; mpv's real
playlist comes from `MpvIpcClient`:

```python
from scripts.harness import SlowAudioServer, MpvIpcClient, build_library, headless_engine

lib = build_library(scratch / "media", {"Stream": 2})
folder = lib.root / "Harness" / "Stream"
with SlowAudioServer(folder, latency_s=1.5, ttl_s=60) as srv, headless_engine() as engine:
    engine.play(srv.url("01.mp3"))
    with MpvIpcClient(engine._ipc.server_arg) as mpv:
        print(mpv.get("path"), mpv.get("demuxer-cache-state"))
    # srv.requests shows each request's status and Range; a stale ts gets 410,
    # /missing/... gets 404, as an expired or deleted CDN URL would.
```

Run on macOS during KAMP-815: mpv opened the URL with `Range: bytes=0-`
(206), waited out the 1.5 s latency and played. A full gapless check also arms
a second URL as the lookahead and records the `had_lookahead` argument the
engine passes to `on_track_end`.

### 3. KAMP-637 size backfill (follow-up, not ported)

`scripts/measure_size_backfill.{ps1,py}` was the other port candidate. It is
deferred (KAMP-815 review): its only real mode is Windows with the user's
Bandcamp session, which needs (a) the DPAPI session blob decoded, which the
`win_credential` block prevents; (b) the network guard lifted for Bandcamp and
the CDN; and (c) a story for `_PROXY_FETCH_URL` being hard-wired to 47483 (see
Limits). None of that can be proven from macOS, and an untested
"allow_bandcamp" switch would be exactly the kind of escape hatch the guards
exist to prevent. The port would use `IsolatedDaemon(seed="production",
allow_production_copy=True, allow_default_port=True)` once a tested Bandcamp
mode exists.

## Windows notes

- Run everything as `.venv\Scripts\python.exe -m ...` if Smart App Control
  blocks `poetry.exe` (a pip launcher stub; kamp_ui/CLAUDE.md, KAMP-795).
  `poetry run python -m ...` works where it is allowed.
- Set `KAMP_MPV_BIN` if neither the repo build nor the installed app's
  `resources\mpv\mpv.exe` is present.
- Teardown is `taskkill /T /F`. The daemon installs a SIGTERM handler, but
  another process cannot deliver SIGTERM on Windows, so every stop is hard.
- `MpvIpcClient.get` uses the named pipe as a plain file, one request at a
  time. It is unverified as a second client next to the daemon; `observe()` is
  refused on Windows (concurrent pipe I/O deadlocks without overlapped I/O).
  Fall back to `ApiClient.wait_for` and `LogTail`.
- The smoke check, the guard tests and the KAMP-793 example have not been run
  on Windows yet. Nor has the Electron harness end to end: on Windows the
  mutant's `node_modules` is a junction, removed by itself before the
  worktree, and teardown is `taskkill /T /F` per recorded pid.

## Electron: drive the real renderer over CDP (KAMP-817)

The renderer, preload, CSP and Electron main are hard-wired to 47483, so a
renderer harness needs a harness daemon **on 47483**. It therefore cannot run
next to your own Kamp, and it doesn't try: if anything listens on 47483 it
refuses at once (exit 3, a TCP connect only, nothing built or started). Run
it where 47483 is free: CI (`harness-electron.yml`), or with Kamp closed.
Never quit someone's Kamp to make room for it.

A driver is a Node script on `electron.mjs` (scratchpad is fine). Run it
through the Python runner, from the repo root:

```bash
# macOS / Linux
.venv/bin/python -m scripts.harness electron -- node /path/to/my_driver.mjs
# Windows (Smart App Control blocks poetry.exe, see kamp_ui/CLAUDE.md)
.venv\Scripts\python.exe -m scripts.harness electron -- node C:\path\to\my_driver.mjs
```

```js
// my_driver.mjs
import { withKamp, check, finish } from 'file:///<repo>/scripts/harness/electron.mjs'

const TABS = "[...document.querySelectorAll('.view-tabs__group--left button')]"
await withKamp(async (app) => {
  await app.waitFor(`${TABS}.length >= 3`, 'the view tabs', 60000)
  const saved = await app.storage.snapshot(['kamp:panel-layout'])
  await app.storage.set('kamp:panel-layout', JSON.stringify(legacyLayout))
  await app.reload({ afterLoad: () => app.waitFor(`${TABS}.length >= 3`, 'tabs') })
  const titles = await app.evaluate(`${TABS}.map((b) => b.textContent.trim())`)
  check(titles.indexOf('Playlists') === titles.indexOf('Library') + 1, 'Playlists after Library', titles.join(' | '))
  const { status, body } = await app.api('/api/v1/ui') // scratch token added for you
  check(status === 200 && body.active_view === 'playlists', 'persisted view')
  await app.storage.restore(saved)
})
finish() // exit 0 all passed, 1 any failed, 2 nothing checked
```

`app` has `evaluate(expr)`, `call(fn, ...args)` (arguments go by value, never
spliced into source: use it for anything that came from the API), `send` and
`fire` (raw CDP; `fire` never waits), `waitFor(expr, what, ms)` and
`waitForSelector(sel, what, ms)` (false on timeout, survive a reload),
`storage.get/set/remove/snapshot/restore`, `reload({ afterLoad })`, and
`api(path, init)`. Run alone, a driver refuses (exit 3) with no network call.

For a positive control across trees, run the same driver against a mutant UI
tree, each with its own scratch, as `examples/kamp795_playlists.py` does:

```python
with mutant("kamp_ui/src/shared/panelPlacement.ts", old, new, scratch / "trees") as wt:
    with linked_node_modules(wt / "kamp_ui"):  # unlinked before the worktree goes
        with ElectronRun(scratch / "mutant", ui_dir=wt / "kamp_ui", seed=lib) as run:
            result = run.drive([node, str(driver)])
outcomes = result.complete(CHECK_NAMES)  # exit 2/3, a timeout or a missing name: mismatch
check_controls(results, expected, expected_names=CHECK_NAMES)
```

### Worked example: KAMP-795 Playlists

```bash
.venv/bin/python -m scripts.harness.examples.kamp795_playlists --controls
```

`scripts/drive_playlists_view.mjs` records 12 checks. The branch must pass
all of them. The mutant makes `placeNewPanel` append every new built-in
(`const at = -1`), so a saved pre-Playlists layout gets Playlists at the end:
it must fail only "legacy saved layout: Playlists sits between Library and
Now Playing", with Playlists last in the strip. The expectations were written
from `App.tsx` before the first run, and `tests/test_harness_example_795.py`
pins them.

### What is guaranteed, and how

| Guard | Where | Test |
|---|---|---|
| 47483 already taken: refuse before building or spawning, by TCP connect only | `ElectronRun.start` | `test_harness_electron.py` (refusal + free-port control, CLI exit 3) |
| The driver runs only from a complete handoff: port 47483, scratch paths inside scratch (realpath, case-folded on macOS/Windows), a profile that can't overlap the real one, the daemon's own guard marker with every guard, daemon alive | `readHandoff` | `electron.test.mjs` (each refusal, never reaching the network, plus an accept control); Python's handoff is fed to Node's check |
| 47483 is the harness daemon: scratch token gets exactly 200, no token exactly 401; checked before Electron starts and again once the page is up | `proveHarnessDaemon` | stand-ins: the user's daemon shape (401), a catch-all (200), 5xx, 302, a hang, no listener, a dead pid |
| Chromium writes only the scratch profile: nothing is driven until `Local Storage` exists in the scratch `--user-data-dir` | `waitForLocalStorage` in `launchKamp` | a launch that drops `--user-data-dir` is refused before connecting |
| Only this tree's renderer page is driven (`out/renderer/index.html` under `ui_dir`) | `connectCdp` | devtools and another app's page are skipped; no match refuses |
| No Electron survives: Node kills its tree on close and on SIGINT/SIGTERM; Python kills the process group in `electron.pid` if the driver died hard | `close`, `kill_electron_survivors` | detached grandchild survives a driver kill (control) and is then killed |
| A crash or a refusal is never a FAIL | exit 2 / 3; `DriverResult.complete`, `check_controls(expected_names=)` | a run truncated after 1 of 3 checks is a mismatch |
| The real profile is unchanged | teardown snapshot of every file under `Local Storage` plus `window-state.json`/`update-state.json` | a LevelDB-style append is seen |

Also: Chromium gets `--use-mock-keychain` on macOS and
`--password-store=basic` on Linux, so its "Kamp Safe Storage" lookup stays
off your keychain; `ELECTRON_*`/`VSCODE_*` are scrubbed (a VS Code terminal's
`ELECTRON_RUN_AS_NODE` makes Electron plain Node, KAMP-786); the CDP port is
a free port, never 9222.

What the ownership proof does *not* promise: if your Kamp grabs 47483 in the
seconds between Python's TCP check and the proof, the proof's two requests
reach it. It sees a scratch token it rejects and a tokenless request, never a
real credential, and the harness refuses.

### Limits

- **Not next to a running Kamp, by design.** On a dev machine where Kamp is
  open, the end-to-end run is a CI or user item. Lifting this needs a
  product-side port override (CSP, client.ts, preload, sandbox shim, main).
- **CDP key events never reach main's `before-input-event`**, so Ctrl+Tab and
  other keys handled in main can't be driven. Check those by hand.
- **A reload drops page globals** such as `__kampGL.tune()`; re-apply them in
  `reload({ afterLoad })`.
- **Electron's own network is not guarded.** The Python socket guard covers
  the daemon, not Chromium: the update check still fetches
  `https://kamp.fm/releases.json`. Bandcamp paths are hard-wired to 47483,
  which here is the harness daemon (no account, so nothing to relay).
- **Assert on DOM, localStorage and network only**, never on appearance.
- **The harness window takes the OS media keys** while it runs.
- **Never cut a run's output with `head` or `Select-Object -First N`**: it
  skips teardown. The full driver log is `harness-logs/driver.out`;
  Electron's is `harness-logs/electron.out`.
- **macOS and Windows end-to-end runs are user items** (with Kamp closed);
  CI runs Linux. The unit tests run on all three (`npm test` in `ui` and
  `ui-windows`, pytest everywhere).

## Proposed text for the work-jira and estimate-jira commands

Not applied: those files are the user's global config, outside this repo.

**work-jira, Step 7a (harness):**

> If the change has runtime behaviour that unit tests can't reach (daemon,
> engine, mpv, API, WebSocket), plan a harness on `scripts/harness/`. Script
> it in the scratchpad: `IsolatedDaemon` with a `build_library` seed, the
> scenarios as `Scenario`s, `run_scenarios(..., after_each=d.settle)`. Write
> the expected failures for a positive control (`worktree` of the commit
> before the change, or a `mutant` deleting the fix's key line) **before** the
> first run, and finish with `check_controls`. Only if the library lacks a
> piece the ticket needs, add it to `scripts/harness/` with a test, in the
> same branch. Run `python -m scripts.harness smoke` first to show the
> environment works.
>
> **Renderer/Electron behaviour:** write a Node driver on
> `scripts/harness/electron.mjs` (`withKamp`, `check`, `finish`) and run it
> with `python -m scripts.harness electron -- node <driver.mjs>`. That starts
> an `IsolatedDaemon` on 47483 and Electron on a scratch `--user-data-dir`,
> and refuses if anything else holds 47483, including your own Kamp. Never
> ask to quit it: if 47483 is busy, the end-to-end run is a user item (or
> Linux CI via `harness-electron.yml`). Assert on DOM, localStorage and
> network, never appearance. For the positive control run the same driver
> against a `mutant` UI tree, as `examples/kamp795_playlists.py` does, and
> pass the full list of check names to `check_controls`. Keys handled in
> main (Ctrl+Tab) can't be driven over CDP.

**estimate-jira, Step 3a (harness cost):**

> Price the harness by tier: **library** (scenarios on `scripts/harness/`
> only, about a Single to a Side; Electron/CDP drivers on `electron.mjs`
> count here), **library + extension** (a new building block in
> `scripts/harness/` with tests, about a Side more), or **bespoke** (a
> Windows-only path, an LP or more). Name the positive control in the
> estimate. Where the user's Kamp runs, an Electron end-to-end run is a user
> item.
