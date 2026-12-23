# scripts/harness: drive the real daemon and mpv, isolated

A library for ticket harnesses (KAMP-815). In a few lines a script can start a
real kamp daemon and mpv on scratch state, drive it over the HTTP API, record
WebSocket events, read daemon.log and mpv's own properties, and run the same
scenarios against an older ref or a one-line mutant as a positive control.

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

- Run everything as `poetry run python -m ...` (Smart App Control).
- Set `KAMP_MPV_BIN` if neither the repo build nor the installed app's
  `resources\mpv\mpv.exe` is present.
- Teardown is `taskkill /T /F`. The daemon installs a SIGTERM handler, but
  another process cannot deliver SIGTERM on Windows, so every stop is hard.
- `MpvIpcClient.get` uses the named pipe as a plain file, one request at a
  time. It is unverified as a second client next to the daemon; `observe()` is
  refused on Windows (concurrent pipe I/O deadlocks without overlapped I/O).
  Fall back to `ApiClient.wait_for` and `LogTail`.
- The smoke check, the guard tests and the KAMP-793 example have not been run
  on Windows yet.

## Extension points (KAMP-817 Electron driver)

- Electron is hard-wired to 47483: use `IsolatedDaemon(allow_default_port=True)`,
  which still refuses if anything already listens there.
- Start Electron with `harness_env(...)` (it clears `ELECTRON_*`/`VSCODE_*`),
  a scratch `--user-data-dir`, and as a `ProcessTree`.
- The CDP lessons in `scripts/CLAUDE.md` (never await `Browser.close`) apply.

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

**estimate-jira, Step 3a (harness cost):**

> Price the harness by tier: **library** (scenarios on `scripts/harness/`
> only, about a Single to a Side), **library + extension** (a new building
> block in `scripts/harness/` with tests, about a Side more), or **bespoke**
> (Electron/CDP until KAMP-817 lands, or a Windows-only path, an LP or more).
> Name the positive control in the estimate.
