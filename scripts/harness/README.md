# scripts/harness: drive the real daemon and mpv, isolated

A library for ticket harnesses (KAMP-815). In a few lines a script can start a
real kamp daemon and mpv on scratch state, drive it over the HTTP API, record
WebSocket events, read daemon.log and mpv's own properties, and run the same
scenarios against an older ref or a one-line mutant as a positive control.
Renderer behaviour is driven over CDP against real Electron (KAMP-817; see
the Electron section). Kamp's tagging is compared with a Picard-rule
reference by `python -m scripts.harness.tagcompare` (KAMP-834; see the Tag
compare section).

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
| Every `requests` call to a real host (not loopback, not TEST-NET) is recorded before it is sent, in `markers/requests.<pid>` (`host`, `method`, `pid`, `name`, `t`); the marker lists `requests_record` and `IsolatedDaemon` requires it (KAMP-874) | post-import hook on `requests` (`netguard.record_requests`, the one writer) | a spawn grandchild's CAA request is recorded; with the test-only `KAMP_HARNESS_NO_REQUESTS_HOOK=1` the same request leaves none |

A seeded production copy has its `sessions`, `player_state` and `queue_state`
rows deleted (copy only; the source is copied as bytes and never opened).

### Limits (read before relying on it)

- **The network guard covers Python's socket module only.** requests, urllib3,
  urllib and asyncio's default loop go through it. C code that opens its own
  sockets does not: uvloop/libuv (uvicorn's optional loop), and mpv itself.
  Proxy env vars point mpv/ffmpeg at a dead loopback port as a best effort.
- **That dead proxy also hides proxied requests from the socket guard.** A
  daemon's `requests.get("https://coverartarchive.org/…")` connects to
  127.0.0.1:9 and never resolves the real host, so count requests through
  the `requests.<pid>` records, not the socket layer. urllib is not
  recorded: no daemon fetch of a non-MusicBrainz host uses it (musicbrainzngs
  goes to the loopback cache, `markers/mb-connects.<pid>`).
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
- **macOS CI runs only the keychain guard tests.** The `sandbox-macos` job
  runs three tests from `tests/test_harness_site.py` (the keychain probe, the
  direct-import block and the darwin control), because only macOS shows that
  block doing anything. The rest of `tests/test_harness_*.py` runs in the Linux
  `python` job; the `harness`-marked tests need mpv and run locally only
  (`pytest -m harness --no-cov`). The job is skipped on PRs that change only
  docs or prose, or only the project version line plus the release-please
  manifest (`scripts/ci/macos_gate.py`); a new file these tests read must not
  be skippable there (a test checks this).
- **Copying a live database is not atomic.** Quit Kamp before seeding from
  production when the copy must be exact.

## API

| Module | What |
|---|---|
| `isolation` | `ScratchLayout`, `harness_env`, `assert_isolated`, `check_port`, `free_port`, `seed_from_production`, `PRODUCTION_STATE_DIR` |
| `daemon` | `IsolatedDaemon(scratch, code_dir=, port=, allow_default_port=, seed=, allow_production_copy=, ao_null=, log_level=)` with `.api`, `.recorder()`, `.log`, `.mpv_ipc()`, `.settle()`, `.restart(hard=True)`, `.stop()` |
| `api` | `ApiClient` (`get/post/delete`, `state()`, `wait_for(pred, timeout, what)`), `WsRecorder` (`count(kind, since, until)`, `wait_for(kind, timeout, since)`), `LogTail` (`mark()`, `lines_since(mark, contains=)`, `wait_for_line`) |
| `media` | `build_library(root, albums, artist=, seconds=40, fmt="mp3"\|"flac")`, `set_mp3_date(path, date)`, `encode_audio`, `find_mpv`, `SlowAudioServer(dir, latency_s, ttl_s=)` |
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

### 4. KAMP-861 one MusicBrainz broker (committed, daemon level)

```bash
.venv/bin/python -m scripts.harness.examples.kamp861_mb_broker --tree branch
.venv/bin/python -m scripts.harness.examples.kamp861_mb_broker --controls
```

A real daemon imports seven synthetic albums while the album-edit picker
looks one up. MusicBrainz is the tag-compare stand-in behind a scratch
`CacheServer`, whose ingress log has each request's time, User-Agent and
status, hits included. Two guard hooks make that possible without a product
test hook:

- `KAMP_HARNESS_MB_HOST=127.0.0.1:<port>` makes `sitecustomize` point
  musicbrainzngs at the cache when it is imported, in the daemon, every
  pipeline worker and the broker alike (its rate limiter stays on);
- netguard then records every connect to that port in
  `markers/mb-connects.<pid>` with the pid and multiprocessing process name
  (`MainProcess`, `mb-broker`, `SpawnProcess-N`), so a check can say which
  process reached MusicBrainz.

Phase 1 drops four albums at once and calls the picker three times while
they import; phase 2 drops two more and SIGKILLs the broker after its first
served request. Checks B1 (one client pid, enqueued = served = ingress, the
product User-Agent), B2 (>= 0.9 s between ingress requests, with at least two
pipelines overlapping), B3 (no queued import overtakes a picker request),
B4 (restart on the same endpoint, fallback only inside the restart window,
nothing quarantined), B5 (every process that reached the cache is guarded;
the stand-in is the only upstream) and B6 (library tags equal origin/main's
run). origin/main runs first as B6's reference and must fail B1-B4; a FIFO
priority mutant must fail B3, and a no-restart mutant B4.
`tests/test_harness_example_861.py` pins the mutants and the pure checks.

### 6. KAMP-862 the pipeline decides by evidence (committed, daemon level)

```bash
.venv/bin/python -m scripts.harness.examples.kamp862_pipeline_decides --tree branch
.venv/bin/python -m scripts.harness.examples.kamp862_pipeline_decides --controls
```

The same daemon, stand-in and guard hooks as examples 4 and 5, plus two:
the cache forces H7's lookup to 503 and H7b's to 400 (`MusicBrainzCache(
force=)`), and `KAMP_HARNESS_MB_INNER_RETRIES=1` makes one broker call one
try, so a forced 503 costs 1 request and no wait, not up to 20 requests over
90 s. The knob rewrites `BrokerConfig.__init__`'s
default (a frozen dataclass binds it at class creation, so the class
attribute does nothing) and writes `markers/broker-config.<pid>` with the
value a fresh `BrokerConfig()` reads; KNOB fails unless the daemon and a
child read 1. Thirteen first-drop albums in three batches (written; holds
alone, so a Cover Art Archive attempt is theirs; the forced lookups, H7
last and timed) cover every outcome and lookup reason, Picard-style
all-tagged albums, compilations and a Bandcamp download. Cycle checks:
H2's undo (in process, since no endpoint runs undo yet), a rescan, 30 s of
quiet and the `test-notify` pipeline items in a guarded child.
`--controls` runs fifteen HEAD mutants, the branch without the knob,
origin/main and the sprint-1 tree b4ff4e8b, each with its expected
failures written down before the first run. Two mutants are triggered by
a sentinel the harness makes just before its phase (`arm-loop`,
`arm-rescan`), so a loop or a re-staling shows in exactly one check.
`tests/test_harness_example_862.py` pins the mutant edits and fixtures.

### 5. KAMP-868 a same-song re-import keeps the user's edits (committed, daemon level)

```bash
.venv/bin/python -m scripts.harness.examples.kamp868_same_song_user --tree branch
.venv/bin/python -m scripts.harness.examples.kamp868_same_song_user --controls
```

The same daemon, stand-in and guard hooks as example 4. Four albums are
imported: A is the stand-in's only release, first with four of its five
tracks. That drop is held as incomplete (KAMP-862), so its files carry their
recording MBIDs themselves, and U1 fails if they don't arrive. B, C and D
carry a release MBID the stand-in doesn't know, so they are held and have no
recording MBIDs. The user
then edits through the endpoints that don't rename (`PATCH
/tracks/{id}/artist`, `PATCH /albums/meta`), C is seeded as a KAMP-523
download (`pending_ingest`) and D as a name-linked purchase
(`albums.sale_item_id`), and all four are dropped again. Checks U1 (A's
edits kept in the files and DB with `user`, the bonus track 5 included;
ids unchanged), U2 (B's edited artist, no " (2)"), U3a/U3b (the Bandcamp
guards: the drop's label lands, as on main; U3a is proved to have taken the
download path by the sale id stamped in the file), U6a/U6b (a user release
id X loses to the import's Y, the other edits stay), U4 (30 s quiet: no
loop), U5 (`os.utime` and a rescan change no track, album or source) and
U7 (no live traffic). `--controls` runs origin/main and eight HEAD mutants,
one per protection, each written down with what it must fail before the
first run. Since KAMP-868 merged, origin/main must fail nothing (a
regression guard). The on-disk spelling (`mover.real_name`) has no daemon control:
the daemon can't be made to store an NFD folder, so it is pinned in unit
tests. `tests/test_harness_example_868.py` pins the mutants and the pure
checks.

### 7. KAMP-873 concurrent library opens (committed, process and daemon level)

```bash
.venv/bin/python -m scripts.harness.examples.kamp873_concurrent_opens --tree branch
.venv/bin/python -m scripts.harness.examples.kamp873_concurrent_opens --controls
```

Part P needs no daemon and is the reusable half for any DB-open or schema
change: `kamp873_stress_child.py` runs under `harness_env` with the tree
under test first on `PYTHONPATH`, opens one scratch library from six spawn
workers for 40 barrier-released rounds, and loops a reader on
`tracks_with_stats` meanwhile (P1 no open fails, P2 no read fails; a run
where no two opens overlapped is "not measured"). Part D is example 4's
daemon and stand-in: three rounds of four new albums dropped at once, two
overlapping scans after each, then D1 (every track's `mb_release_id` and
`mb_recording_id` record `mb`), D2 (no `Provenance lookup failed`, `already
exists` or `no such table` in daemon.log) and D3 (no live traffic).
`--controls`: origin/main and the autocommit mutant must fail P1 and P2; an
index-open-fails-once mutant must fail D1 and D2. The daemon race is
probabilistic, so `OPTIONAL` lists checks that are reported but not judged
on the trees that have it. `tests/test_harness_example_873.py` pins the
mutants and the pure checks.

### 8. KAMP-845 the Review API (committed, daemon level)

```bash
.venv/bin/python -m scripts.harness.examples.kamp845_review_api --tree branch
.venv/bin/python -m scripts.harness.examples.kamp845_review_api --controls
```

Example 6's daemon, stand-in and cache (production's retries, no knob), with
its own seven albums (five held with every length 40 s off, one not in
the catalogue, one flagged for a year conflict), then `/api/v1/reviews` over
HTTP only: R1 list and badge, R2 an item's diff and candidates, R3 accept
(MBIDs on disk, the DB current at the response, at most one scan), R4 undo,
R5 a partial failure (one file read-only) and a retry that writes only it
(mtimes), R6 a tag edited between GET and accept (409, then the new token),
R7 a deleted file (dropped, `tracks_missing`), R8 a pick of an MBID the
cache forces to 503 (at most 8 requests, `retry_after` inside 20 s, nothing
sent after the answer or in the cooldown), R9 `library.changed` on dismiss and restore, R10 a `user` artist
that survives accept. `--controls`: no cooldown and no click limit fail
R8; resolve-on-partial fails R5;
overwriting user fields fails R10; no token check fails R6.
`tests/test_harness_example_845.py` pins the mutants and the fixtures.

### 9. KAMP-863 Re-check decides by evidence (committed, daemon level)

```bash
.venv/bin/python -m scripts.harness.examples.kamp863_recheck_evidence --tree branch
.venv/bin/python -m scripts.harness.examples.kamp863_recheck_evidence --controls
```

Example 6's daemon, stand-in and cache, with eight albums written straight
into the scratch library and scanned (never imported): a clean search match,
a year conflict, one not in the catalogue, a Picard-tagged album (by MBID),
one with a `user` artist set through the PATCH endpoint, a Bandcamp-owned one
(`albums.sale_item_id`), one whose lookup the cache forces to 503 on demand,
and a held one with a ranked release (every length 40 s off). E1 previews
(outcome and reasons, nothing written, no review row), E2 applies with zero
MusicBrainz requests, E3 reviews and a Review-API undo, E4 holds write no
MusicBrainz ids, E5 the `user: true` mark and the overwrite, E6 the real
`kamp recheck --all --apply` beside a UI preview (and a UI token from before
the run still applies), E7 the shared cooldown and an offline apply, E8 the
latency and request count of each preview path (the musicbrainzngs 1/s limit
stays on, so these are real-rate numbers), E9 scans per apply and a review
that survives a rescan. `--controls`: origin/main, a re-looking apply, no
review, a hold that writes the release, no user mark, a UI preview in the
CLI pool, and no cooldown. `tests/test_harness_example_863.py` pins the
mutants and the fixtures.

### 10. KAMP-895 a busy MusicBrainz is asked again (committed, process and daemon level)

```bash
.venv/bin/python -m scripts.harness.examples.kamp895_busy_retries --tree branch
.venv/bin/python -m scripts.harness.examples.kamp895_busy_retries --compare
.venv/bin/python -m scripts.harness.examples.kamp895_busy_retries --controls
```

`CacheServer(answer=)` refuses requests itself, in the order they come, with
a 503 and the Retry-After a scenario asks for. Waits and the 1 request/s
limit are real. `kamp895_lookup_child.py` runs under `harness_env` with the
tree under test first on `PYTHONPATH` and starts that tree's real broker
process; ten of them run side by side, each with its own server. L1 waits
follow Retry-After, L2 never under 1 s, L3 spacing over every request of 20
lookups, L4 at most one of those fails, L5 a lookup gives up after about 90 s,
L6 Retry-After 30 is one request, L7 a refused pick ends inside 20 s and then
sends nothing, L8 a pick stuck behind an import is never sent late, L9 mixed
failures stay within 32 requests. Then one daemon: D1 an album imported under
shedding is written, D2 a refused pick over HTTP, D3 the import's spacing.
`--compare` prints the before/after table. `--controls` runs the commit
before KAMP-895 and six HEAD mutants, one per protection (about 45 minutes).
`tests/test_harness_example_895.py` pins the mutants and the pure checks.

### 11. KAMP-894 one album search settles a well-tagged album (committed, process level)

```bash
.venv/bin/python -m scripts.harness.examples.kamp894_album_first
```

Four albums through the real pipeline in the tag-compare evidence child,
against the loopback stand-in. A1 well tagged: one search, one lookup, none
per track. A2 a compilation and A3 a blank album tag: the same requests as
before. A4 a trap the album search alone gets wrong. Every album must end
with the release, tags and decision it got before the change. Three trees
run: the branch, the commit before KAMP-894 (must fail A1 alone) and a
mutant that trusts any album search result (must fail A4 alone). Under a
minute. `tests/test_harness_example_894.py` pins the trap's two scores.

### 12. KAMP-850 the detail tags, file to library and back (committed, daemon level)

```bash
.venv/bin/python -m scripts.harness.examples.kamp850_tag_fields --tree branch
.venv/bin/python -m scripts.harness.examples.kamp850_tag_fields --controls
```

One MP3, FLAC, Ogg and M4A tagged and read back with plain mutagen, never with
Kamp's own table. H1 a scan lists all thirteen fields, H2 a rescan changes
nothing and an outside edit lands, H3 a batch edit of every new field reaches
all four files with source `user`, H5 three refusals beside a good row. H4 is
**the upgrade recipe for any schema change**: origin/main's daemon builds a
library (500 more files, and a review saved by `kamp846_seed_child.py`), then
the tree under test opens the same scratch layout. Six mutants cover the five
checks; origin/main fails all of them, so it is no control by itself. No
MusicBrainz, a few minutes in all. `tests/test_harness_example_850.py` pins the
mutants and the pure checks.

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
it where 47483 is free: CI (dispatch `harness-electron.yml`), or with Kamp
closed. Never quit someone's Kamp to make room for it.

### What CI runs (KAMP-897)

Unit tests carry regression; a harness tests new functionality. On pull
requests that touch `kamp_ui/**`, the harness, the playlists driver or the
workflow, `harness-electron.yml` runs **one smoke**, the KAMP-795 playlists
example with its mutant. It is not a required check.

Don't add a ticket's harness to that run. Commit it under `examples/` with
`--controls` and `--scratch`, then run it by dispatch, one harness per run, or
locally with Kamp closed:

```bash
gh workflow run harness-electron.yml --ref <branch> -f harness=<module>
```

The other renderer examples below (KAMP-844, 846, 847, 849 and 884) are kept
as references. Nothing in CI runs or tests them, so their mutant edits and
selectors may no longer match the renderer.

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
it must fail only "legacy saved layout: Needs Review and Playlists sit between
Library and Now Playing", with Playlists last in the strip. The expectations were written
from `App.tsx` before the first run, and `tests/test_harness_example_795.py`
pins them.

### Worked example: KAMP-844 MusicBrainz dialog, with a stubbed service

```bash
.venv/bin/python -m scripts.harness.examples.kamp844_mb_dialog --controls
```

`scripts/drive_mb_dialog.mjs` records 15 checks on the dialog's bulk choice,
diffs-only filter, More fields, keys and a real Apply. It shows how to stub
an external service with no network and no product change: the driver
enables CDP `Fetch` on the renderer's two MusicBrainz endpoints and answers
each paused request from a fixture with `Fetch.fulfillRequest`. Three things
it needs, all in `stubFetch` (`scripts/harness/page.mjs`, see below):

- **CORS on every stubbed response.** The renderer runs from `file://`
  (Origin `null`) and sends `X-Kamp-Token`, so a fulfilled response without
  `Access-Control-Allow-Origin` is rejected by `fetch`. An `OPTIONS`
  preflight, if Chromium pauses one, is answered 204 with the allow headers.
- **Its own event listener.** `connectCdp` drops messages without an `id`,
  so it adds `app.ws.addEventListener('message', ...)` for
  `Fetch.requestPaused`. Every paused request must be answered, or the
  renderer hangs.
- **Holding a request is a tool.** The first release request is held until
  the driver has checked the pre-hydration state, then answered.

Each tree builds its own synthetic library (check 14 writes tags), with
`media.set_mp3_date` re-dating one track for a split album, and
`media.set_mp3_numbers` taking the disc total off another, so MusicBrainz's
disc 2 can be written to it (KAMP-849). The mutants:
`applyAll` made a no-op must fail only the three checks a bulk choice
decides; the dialog's `stopPropagation` removed must fail only the window
key-spy check, which is last because a leaked `?` opens an overlay; numbers
left out of Apply's batch must fail only the Apply check. Every
bulk check starts from a state set by per-row clicks, so a failed check
can't change what the next one sees.

### Worked example: KAMP-846 Needs Review, with seeded database rows

```bash
.venv/bin/python -m scripts.harness.examples.kamp846_needs_review --controls
```

`scripts/drive_needs_review.mjs` records 23 checks on the review list, its
details, keys, focus, narrow drawer and refresh. `scripts/harness/page.mjs`
holds what the renderer drivers share: `createPage` (real clicks and keys, waits that dump the page when they
give up, key spies, `ready()` after a reload) and `stubFetch`.

- **Rows that must match the files are saved after the scan.** A `Path` seed
  copies only `library.db`, with no files behind it, so the start-up scan
  would prune the tracks. Seed with a `SyntheticLibrary`, wait until
  `/api/v1/tracks` lists every track, then run a small child under
  `run.daemon.env` that opens the scratch `library.db`
  (`kamp846_seed_child.py`). The daemon gets no notice of another process's
  write, so the driver reloads the renderer first.
- **`stubFetch` can pass a request through.** `answer` returning null sends it
  to the daemon, so only the one pick that would ask MusicBrainz is stubbed.
  `hold` keeps any request out for as long as a check needs.
- **`Emulation.setDeviceMetricsOverride` sizes the page** for a container-query
  layout, without resizing the real window.
- **An empty run is a control.** The same tree with no reviews must fail every
  check about a review. The mutants: no refresh on `library.changed` fails the
  three checks that change a review from outside, and a `stopPropagation` in
  the view fails only the key-spy check.

### Worked example: KAMP-847 review actions, with real writes

```bash
.venv/bin/python -m scripts.harness.examples.kamp847_review_actions --controls
```

`scripts/drive_review_actions.mjs` records 21 checks on accepting, undoing,
skipping, dismissing and batches. Seven mutants, each one mistake the plan's
review named, must fail only their own checks. **Start a new renderer example
from this one**; the pieces the three examples share are:

- `ui_example.UiExample`: the trees, the mutant worktrees, `--tree`,
  `--controls` and the comparison with the expected failures.
- `reviews.py`: made-up releases, the reviews around them, and saving them
  once the daemon has scanned the files.
- `page.mjs` (`press` takes `ctrl`, `shift` and `held`, which sends real
  auto-repeat keydowns) and `reviewPage.mjs` (the Needs Review view).

What it adds:

- **Read the tags from disk, in a Python child** (`kamp847_files.py`), not
  from the page or the API. A hash shows that nothing was written; an mtime
  shows which files a retry wrote.
- **Each check has albums of its own,** so a check that fails under a mutant
  can't change what the next one sees. A mutant that runs on by itself (the
  held Enter) is checked last.
- **To make a real 409, hold the page's reads, then change a file.** With
  `GET /reviews` and the open item held, the renderer can't learn of the scan,
  so it sends the old token.
- **A mutant must fail for its own reason.** `REASONS` names the text each
  failure has to contain, so a click that missed can't pass as a control.
- **What is on screen may have been read ahead.** The view loads the next
  album early, so its details show before its own read goes out, and that
  read can land after a stubbed answer and undo it. Wait for the request,
  not only for the details (this broke KAMP-846's refused lookup).
- **Return early once the wrong outcome is certain.** Looking for a row the
  mistake removed ends as "nothing to click", which says nothing.

### Worked example: KAMP-884 the Re-check dialog, with a daemon that asks a stand-in

```bash
.venv/bin/python -m scripts.harness.examples.kamp884_recheck_modal --controls
```

`scripts/drive_recheck_modal.mjs` records 12 checks on what the dialog says,
what Apply does, and the album page following a rename. Twelve mutants.

- **`UiExample(daemon=)` gives a tree its own daemon.** It is a context
  manager over the tree's scratch folder that yields a daemon factory. Here it
  starts the MusicBrainz stand-in and its cache and points the daemon at them,
  so the outcomes are Kamp's own and nothing leaves the machine.
- **The driver takes MusicBrainz down by making a file.** The cache's `force`
  hook answers 503 while `musicbrainz/down` exists, and writes every request to
  `asked.log` for the driver to count.
- **`stubFetch({ holdReply })` keeps an answer back** after the daemon has done
  the work; `hold` keeps the request itself. `releaseHeld(which)` lets go of
  some of them, so two replies can arrive in the order a check needs.
- **"Never empty" needs an observer.** A `MutationObserver` keeps the fewest
  rows the page ever had; polling would miss one empty frame.

### Worked example: KAMP-849 the advanced edit grid, where every failure is real

```bash
.venv/bin/python -m scripts.harness.examples.kamp849_advanced_edit --controls
```

`scripts/drive_advanced_edit.mjs` records 16 checks on staging, undo, numbering,
validation, saving and leaving. Fifteen mutants: every check has one that fails
it.

- **Each check starts from `app.reload()`.** About two seconds each, and nothing
  a broken check leaves staged can reach the next. Only Retry goes on from Save.
- **The failing row fails in the daemon.** The driver moves the file's modified
  time, and the batch answers `stale_file`. To show that a reload in between
  doesn't hide it, the check proves that the grid read the album again first. A
  scan that finds nothing new announces nothing, so the driver edits another
  album to make the daemon say that the library changed.
- **Type without the keys under test.** `edit()` clicks, types (`typeOver`) and
  blurs, so a mutant of Tab or Enter fails only the check about them.
- **`albumPage.mjs` opens an album's page**, for this driver and those of
  KAMP-844 and KAMP-884.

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
  open, the end-to-end run is a CI dispatch or user item. Lifting this needs a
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

## Tag compare: Kamp's tagging vs a Picard-rule reference (KAMP-834)

`python -m scripts.harness.tagcompare run` copies a read-only fixture (by
default `~/Soulseek Downloads/__kamp-tag-test`) into a scratch dir, runs
Kamp's real import pipeline on the copy, works out what Picard's rules
would tag each album as, and writes a per-field comparison. It is the
measurement for the tag-normalisation epic (KAMP-833). KAMP-835 measures
its normaliser with the `--states original,transform` mode below.

```bash
# Online, first run: fills the MusicBrainz cache. --user-agent is required
# and is what MusicBrainz sees; there is no default identity.
.venv/bin/python -m scripts.harness.tagcompare run \
    --user-agent 'kamp-tagcompare/1 ( you@example.com )'

# Offline: answers only from the cache; a miss fails the run. Compare with
# the first run's scratch dir: the report must be byte-identical.
.venv/bin/python -m scripts.harness.tagcompare run --offline \
    --compare-with /tmp/kamp-tagcompare-<first run>

# Dev loop: a few albums (fnmatch on the album folder name) or the first N.
.venv/bin/python -m scripts.harness.tagcompare run --offline --albums 'Druqs*'
```

A run, in order:

1. **Guard** (exit 3, nothing created). Every path the run writes (scratch,
   cache) is refused if it is, sits inside, or contains the production state
   dir, library or **watch folder**: the user's running daemon would ingest a
   scratch dir under its watch folder. Paths are compared as realpaths,
   case-folded on macOS and Windows. The library and watch folder come from
   `--production-library`/`--production-watch` (both given: the production
   database is not read at all), or from the `settings` rows of a byte copy
   of `library.db` that is deleted straight after. The source must not
   overlap the scratch dir or sit in the library.
2. **Copy and hash** each album folder (uploader/album, so disc subfolders
   stay inside their album) twice: `original/` (never written) and
   `run/watch/` (the working copy). `.DS_Store`/`Thumbs.db` are skipped.
   The source is hashed again at the end; any change fails the run.
3. **Controls.** Eight synthetic albums, tagged as the reference would, seven
   damaged (see "Controls" below), join the real albums.
4. **Original state** from `original/`; then each working copy is stamped
   with `KAMP_HARNESS_ID`, which is how moved files are traced back.
   Stamping only the working copy matters: a mutagen save reorders frames
   and gives an ID3v1-only file a v2 tag (v2.3 stays v2.3).
5. **Reference** in the parent: cluster each folder (album, album artist,
   file count), search, score candidates, look up the best above 0.7 and
   map files to tracks (`kamp_core/release_match.py`). Unmatched albums are
   counted and listed with a reason, never dropped.
6. **Kamp** in one guarded child (`child.py`): scan the watch tree into a
   scratch DB, `pipeline_impl.run` on every item in order (in process, no
   daemon, no spawn), scan the library into a second scratch DB.
7. **Kamp state** is read from the library and `watch/errors`, mapped back by
   stamp; a file whose stamp never comes back is reported lost (before
   KAMP-837 Kamp's mover replaced whatever sat at the destination; now
   only the same song is replaced, and anything else gets a " (2)" name).
8. **Diff and classify** every compared field of every album; check the
   controls, the source manifest and the production identity files.

Output in `<scratch>/report/`: `albums.csv` (one row per album and field:
`original`, `kamp_scan` (how Kamp's index reads the original files),
`kamp`, `reference`, class, rule, score, reason), `tracks.csv` (every
disagreeing track field), `controls.csv`, `summary.json`/`summary.md`
(per-state metrics: player splits, missing track numbers and how many the
reference can derive, albums with more than one year, Kamp key merges, Kamp
outcomes, reference matched/unmatched) and `run.json` (cache counters and
identity, tree SHA, durations, failed checks, and `kamp_local_repair`: how
many real albums KAMP-836's import repair changed, how many fields, how many
were Bandcamp-exempt, and `not_logged` for items with no "Local repair" log
line, which is every item on a Kamp tree from before KAMP-836). Everything except `run.json`
is deterministic: no timestamps, no paths, sorted rows. Album keys are
`NNN - <album folder>`; uploader folder names never reach the report.

**Classes**, tried in order: `agree`; `both_defensible` (a divergence rule
explains it: credit style, Various Artists spelling, release vs original
date, date precision, punctuation; the rule is recorded); `reference_differs`
(reference unmatched, empty, or a release with a different track count);
`needs_a_look` (different release MBIDs, or Kamp lost the file);
`kamp_differs` (the reference is confident and Kamp disagrees).

**MusicBrainz.** Every request, the reference's and Kamp's, goes through one
loopback cache server in the parent: per-URL JSON entries under
`~/.cache/kamp-tagcompare/musicbrainz`, upstream only on a miss, one at a
time and 1.1 s apart, under an exclusive lock on the cache dir (a second run
is refused). 200 and 404 are cached; 5xx is retried and never cached.
`--offline` answers a miss with 400 and stops the run.

**The Kamp child is narrower than `sitecustomize`.** It allows the socket
connect to the cache port only (musicbrainzngs uses urllib, so a requests
patch alone constrains nothing, and the user's Kamp is on loopback 47483),
and refuses `requests` with a `ConnectionError` subclass, so the Cover Art
Archive fails the non-fatal way. Before any Kamp code it self-tests urllib
and requests against a TEST-NET literal (`192.0.2.1`, never routed) and a
probe port the parent listens on (never 47483), and exits 70 if either gets
through. The guard code lives in `scripts/harness/netguard.py`
(standard library only), which `sitecustomize`, this child, Re-check's
child and the beets child all load by path.

### Controls

| control | damage | original must report | after Kamp must report |
|---|---|---|---|
| untouched | none | no field | no field |
| no-numbers | track numbers stripped (names numbered) | `track_number`, `track_total` (one TRCK frame) | no field: Kamp restores both |
| year | one track's date set to 1987 (neither the release nor the original year) | `date` | no field: Kamp patches it back |
| artist | album artist changed on half the tracks (a 2:2 tie) | `album_artist` | `album_artist`, a player split: a tie is not guessed |
| unnumbered | track numbers stripped, names unnumbered | `track_number`, `track_total` | the same, every track missing a number: no number or total invented |
| bandcamp | the year damage plus a `KAMP_SALE_ITEM_ID` stamp | `date` | `date`, more than one year: Bandcamp albums are never normalised |
| disc-folders | a two-disc release in `Disc 1/` and `Disc 2/`, every disc tag stripped | `disc_number`, `disc_total` (one TPOS frame) | no field: Kamp takes both from the folders (KAMP-837) |
| disc-titles | the same two discs in one folder, the disc only in the album title (`... (Disc 2)`), every disc tag stripped | `album`, `disc_number`, `disc_total` | no field and no player split: Kamp strips the marker and takes the disc from it (KAMP-837) |

Each control is checked twice: the damage must show in the original files
(the diff can see it), and exactly the listed fields must still differ after
Kamp. Every field left differing must be `kamp_differs`, no control file may
be lost, and the reference must match each control. The controls carry
release MBIDs, so Kamp skips MusicBrainz for them; since KAMP-836 it still
repairs them locally first, so they test Kamp's repair as well as the
harness. No control exercises a MusicBrainz overwrite. The test suite also
breaks the diff (everything agrees) and the stamp mapping and shows both
fail the run.

A positive control for Kamp's repair: run against a tree from before
KAMP-836 (`--code-dir` at a `controls.worktree` of an older commit). The
`no-numbers` and `year` controls must fail there, and only those. The child
must import nothing from a newer `kamp_core` for this to work, which is why
it parses the repair from the log line. On a tree from after KAMP-836 but
before KAMP-837, `disc-folders` and `disc-titles` must be the only controls
that fail. The stand-in's release search ignores a trailing disc marker in
the query, as MusicBrainz's does, so the reference can match `disc-titles`.

### Limits

- **The reference is "Picard's approach", not Picard.** Weights and
  thresholds are from memory and marked `UNVERIFIED` in `release_match.py`:
  Picard 3.0.5's source was not readable offline. The Picard spike below is
  the check.
- **Committed MusicBrainz data is synthetic** (`tests/fixtures/musicbrainz`).
  The real baseline lives in the user's cache.
- Kamp outcomes are read from log text (`child.py` `_OUTCOMES`); a reworded
  log line shows up as `unknown`.
- `kamp_scan` comes from Kamp's index without its totals (`tracks` has them
  since KAMP-850, but the child doesn't copy them): those columns
  are empty there by design.
- Not on Windows yet: the child e2e tests skip there.
- Deferred: recording real responses into the fixture.

### Release scores (KAMP-76)

Kamp's tier-1 lookup scores each candidate release
(`kamp_core/release_scoring.py`) and logs one `Release scoring: chose
<mbid> score=… margin=… candidates=N` line per album. The child parses it
into the outcome record, and `summary.json`/`summary.md` gain a
`release_scores` section: score and runner-up-margin histograms, how many
albums had a close runner-up or a single candidate, and each album's score.
The section appears only when some real album was scored, so a run on a
tree from before KAMP-76 writes the same summary as before.

Hydrating up to five candidates per album instead of one changes Kamp's
request footprint, so a cache filled before KAMP-76 misses on an offline
run. The real distribution needs an online fill (a user step).

`python -m scripts.harness.examples.kamp76_release_choice --controls`
checks the choice end to end on four multi-edition albums from the
committed catalogue (silent MP3s with the catalogue's lengths, no MBIDs),
against the stand-in and a scratch cache, with nothing else reached. The
branch must choose the expected edition of every album and score all four,
and an offline rerun must give a byte-identical report. `main` must get
three wrong and score none. A `FORMAT_WEIGHT = 0.0` mutant must get only
the digital/CD/vinyl album wrong, and a reversed-date mutant must get that
album and the no-format/no-lengths one wrong. `tests/test_harness_example_76.py`
pins the mutants and expectations.

### Request counts (KAMP-856): `--requests`

```bash
# Main's requests per album, offline (a worktree of origin/main as the code).
.venv/bin/python -m scripts.harness.tagcompare run --offline --requests \
    --code-dir <worktree of origin/main> \
    --production-library ~/Music/Kamp --production-watch ~/Music/Incoming

# The branch against it: reports byte-identical, no album over the baseline.
.venv/bin/python -m scripts.harness.tagcompare run --offline --requests \
    --requests-baseline <main's scratch> --compare-with <main's scratch> \
    --production-library ~/Music/Kamp --production-watch ~/Music/Incoming
```

The child sets a loopback-only User-Agent per item
(`kamp-tagcompare-item/<NNN>`) before each pipeline run, and the cache
server logs every request with it, so each request lands on its album. The
reference stage has its own User-Agent and is left out. Output goes to
`<scratch>/report/requests/`, never into `summary.*` (request counts differ
between trees by design, and the summary must stay byte-identical):

- `requests.csv`: per album, the tier (1, 2 if the last-resort album
  search ran, 3 if looked up by MBID, 4 if the album-first search settled it
  (KAMP-894), 0 if no request), `truncated` (an offline miss stopped it), attempts (every
  HTTP request) and calls (attempts minus retries of a key that just
  failed), miss attempts, duplicates (a call for a key already answered),
  calls by kind, refused Cover Art Archive requests, seconds, the back-off
  `_mb_call` would have slept, and the tier-1 replay below.
- `requests.json`: every album's requests in order (kind, key, status),
  which `--requests-baseline` reads.
- `requests_summary.json`/`.md`: totals, calls per complete album, stage
  seconds (from `pipeline_impl.run`'s stage callback) and the replay.

**`--requests` runs past an offline miss.** The miss truncates that album
(its numbers are marked, never presented as complete) instead of stopping
the run, and the child counts `_mb_call`'s 1 + 2 + 4 s back-off instead of
sleeping it. An offline miss is a 400, so miss attempts are reported apart
and never counted as a saving.

**The replay** re-runs tier 1's vote count on the album's cached recording
search bodies. A cache filled before KAMP-76 holds every search, so this
gives each tier-1 album's complete cost (searches plus `min(5, releases
voted)` lookups) even when the run itself misses at lookup 2. It also
counts how many searches an early stop would save (candidate D: safe only
when 5th place's votes beat 6th place's plus the tracks left, and the
tracks left, both strictly).

**The baseline rule** depends on the tier, because KAMP-856's cut A
changes tier 2's lookups by design. Every album: no more attempts or calls,
the same recording searches. Tier-1 lookups (before any album search): the
same sequence, so a "subset" cut such as `ranked[:1]` fails. Tier-2
lookups: the same first lookup and no more of them, except one more per
tier-2 lookup answered 404 (KAMP-861 skips that search result instead of
quarantining the album).

KAMP-894 searches for the album before its tracks. Against a baseline that
doesn't, an album that search settled (tier 4) passes with at most two
searches and five lookups, each once. Any other album may add that search
and its shortlist to the baseline's requests. Its recording searches must be
the same, and every release the baseline looked up must be looked up exactly
once, by the shortlist or in its old place.

**A change that only adds an include** (KAMP-866 added `artist-credits` to
every release lookup) changes every lookup's key, so the exact rule reports
every album. `--ignore-lookup-query inc` (with `--requests-baseline`)
compares release-lookup keys without `inc`: a duplicate, missing or
different lookup is still reported. Ignoring `inc` also checks that every
product release lookup carries `artist-credits` (`includes_problems`), so a
dropped include can't hide behind the ignore. Recording searches, attempts
and calls keep the exact rule. Without the flag, nothing changes.

**The stand-in answers `inc` like MusicBrainz.** A release lookup with
`artist-credits` credits every track (its own credit, else the release's);
without it, no track carries one. Callers of `Catalogue.release_xml` pass
the `inc` they model (the product's `tagger._RELEASE_INCLUDES`, or the
Picard reference's `LOOKUP_INCLUDES`).

### Evidence (KAMP-839): `--states original,evidence`

```bash
.venv/bin/python -m scripts.harness.tagcompare run --offline \
    --states original,evidence \
    --production-library ~/Music/Kamp --production-watch ~/Music/Incoming
```

This mode runs Kamp's real import pipeline on working copies of the fixture,
in a guarded child (`evidence_child.py`). It records what
`kamp_core/album_evidence.py` decides for every album: auto-fix,
fix-and-flag or hold, with the reasons. Since KAMP-862 the pipeline decides
with it, and the child records the product's own decision (spies on
`build_album_evidence` and `decide`, `decided_by: product`); for a tree
that never calls `decide` it rebuilds the decision itself (`child`), and
so it does for E12, whose synthetic provenance the pipeline can't see. The
child also spies on `read_album_tags`, `assess_album` (older trees),
`choose_release`, `rank_by_mbid`, `rank_releases`, `_mb_call` and
`match_release_tracks`, so the queries, the ranking and the pairing are
the pipeline's own. It reuses `child.py`'s guard, MusicBrainz setup and
per-item run.

Two passes, each behind its own cache:

1. **Controls.** Twenty-three synthetic albums go against the loopback
   stand-in and a scratch control cache, never the user's cache. Each must
   come out exactly as listed below, or the run fails (exit 1). Two direct
   `tagger.rank_by_mbid` calls (M1, M2) run in the same child, unspied.
   The control cache answers E19's and E21's lookups itself (`force=`), the
   same online and offline.
2. **The fixture** goes against `--cache`. A KAMP-834 reference release is
   looked up through the same cache, so the report can show agreement per
   outcome. Albums with no reference are counted as `no_reference`.

**Not measured is not hold.** An offline miss answers 400, and the product
turns it into a `LookupRefusedError`, which KAMP-862 holds as
`lookup_refused` (a 5xx: `lookup_failed`). The child records every HTTP
status a MusicBrainz call failed with, and the parent reports these,
except for a control that forces its status on purpose (E19, E21:
`classify(record, forced=True)` reads the decision):

| status | when |
|---|---|
| `not measured: cache miss` | any call answered 400 |
| `not measured: upstream failure` | any call answered 5xx |
| `not measured: no candidate path` | never looked up (an older tree's `is_tagged` skip; since KAMP-862 an all-tagged album is looked up by its MBID) |
| `not measured: no local assessment` | the item never reached the local repair (no audio, extraction failed) |
| `exempt` | Bandcamp provenance |
| `error: evidence` | building the evidence or the decision raised |

Misses never fail the run. They are counted, and `evidence.md` states n
measured and n not measured, with the cause. A tree without
`kamp_core/album_evidence.py` (before KAMP-839) is refused with exit 2,
"module missing".

| control | damage | must give |
|---|---|---|
| E1 clean | none | auto_fix |
| E2 twin editions | two identical releases sharing recordings | fix_and_flag: several_close_matches |
| E3 numbers from names | TRCK stripped, names numbered | fix_and_flag: no_track_numbers |
| E4 one year off | one track dated 1987 | fix_and_flag: year_conflict |
| E5 six of eight | two files missing | hold: incomplete_tracklist |
| E6 lengths off | every file 40 s longer | hold: low_confidence_match |
| E7 not in catalogue | nothing to find | hold: no_match_found |
| E8 album blank | no album tag anywhere | fix_and_flag: missing_artist_or_album |
| E9 three tracks | a 3-track release (durations unknown) | fix_and_flag: low_confidence_match |
| E10 unreadable file | one 0-byte file of five | hold: unknown_tracks_present, completeness unchanged |
| E11 bandcamp | one `KAMP_SALE_ITEM_ID` | exempt |
| E12 user title | track 1 retitled, provenance `user` | fix_and_flag: user_edit_kept, the title kept out |
| E13 album search only | titles not in the catalogue | fix_and_flag: album_search_only (KAMP-862; tier 2 ranked as one candidate, evidence ~0.958, exactly 1 lookup) |
| E14 withheld | every lookup answered 400 | not measured: cache miss |
| E15 already tagged | every file carries the release MBID | auto_fix (KAMP-862: looked up by MBID, exactly 1 lookup, no search, source mbid) |
| E16 first lookup gone | the album search lists a ghost first; its lookup 404s | fix_and_flag: album_search_only (the 404 is skipped; exactly 2 lookups, http_codes [404]) |
| E17 compilation, files say VA | a Various Artists release, five track credits; every file's artist "Various Artists" | auto_fix; on disk each track's credit, album artist VA, the release written (KAMP-866) |
| E17b compilation, real artists | the same shape; files carry real artists, one spelled "Yy" | auto_fix; written since KAMP-862 removed the gate: on disk each track's credit |
| E18 "feat." on track 2 | track 2 credited "Band feat. Guest"; every file the band | auto_fix; on disk track 2 "Band feat. Guest", the rest the band (KAMP-866) |
| E18b "feat." on track 1 | track 1 credited "Band feat. Guest"; every file the band | auto_fix; the gate passes, on disk track 1 "Band feat. Guest", titles and MBIDs written (KAMP-866) |
| E19 lookup unavailable | claimed MBID; its lookup forced to 503 | hold: lookup_failed (KAMP-862; release lookups only) |
| E20 tagged EP | claimed MBID, three tracks | fix_and_flag: low_confidence_match (looked up by MBID, 1 lookup) |
| E21 lookup refused | claimed MBID; its lookup forced to 400 | hold: lookup_refused (exactly 1 lookup) |
| M1 rank_by_mbid | E15's files, their own release | source mbid, 1 candidate, evidence 1.0, 1 lookup, a ` via=mbid` line |
| M2 rank_by_mbid gone | E15's files, E7's absent release | exactly `NoReleaseFoundError` ("none ... resolved"; KAMP-874), 1 lookup, http_codes [404] |

Every hold is also checked to carry no MusicBrainz value. The suite checks
that records from an always-auto-fix or an always-hold decision fail the
controls. Each record also lists every MusicBrainz attempt by function
(`mb_calls`), so a control can pin its exact lookup count. A test pins E13's
and E16's outcome against the release body the stand-in serves, before any
run. On a tree without `rank_by_mbid`, M1 and M2 say `not measured:
rank_by_mbid missing` and still fail (a check that can't run never passes).

The KAMP-866 controls (E17 to E18b) also read each item's files back from
the library after the run (`on_disk`, with the tree's own `read_track_tags`),
so they check the artists written as well as the decision, and the artists
the evidence proposes. A test pins their outcome, gate decision and written
artists against the served body.

`python -m scripts.harness.examples.kamp839_evidence --controls` runs the
controls on the branch, then an offline rerun on the same control cache,
which must give a byte-identical report and make no stand-in request. Then
it runs nineteen product mutants, each in a worktree of HEAD, and one
parent-side mutant (a classifier blind to the 400). Each mutant must fail
only its own control(s). `origin/main` (KAMP-874 merged, before KAMP-862)
must fail exactly the controls whose decision the pipeline now makes
(E13, E15, E16, E17b, E19, E20, E21). A tree whose release lookups ask for other
includes than the branch (the dropped-include mutant) can't be answered
from the branch's cache, so it fills its own control cache from the
stand-in, and its requests are counted apart from the offline runs.
`tests/test_harness_example_839.py` pins the mutant edits and expectations.

**Comparing records: `--compare-tree <ref>` (KAMP-874).** For a refactor
that must change nothing, add `--compare-tree origin/main`. *ref* runs the
controls offline on the branch's control cache (it must ask for the
branch's includes), and `evidence.compare_records` compares the evidence
child's own records (`controls/kamp-out/outcomes.jsonl` and `direct.json`,
not the parent's report, which holds only PASS/FAIL details):

1. every traceback field (`error`, `evidence.build_error`) is empty in both
   trees, or `compare-tracebacks` fails and prints it;
2. timings (`seconds`, `stages`) are dropped;
3. only `evidence.lookup_error` and the direct calls' `error_type` are
   normalised: the leading `NoReleaseFoundError`/`LookupRefusedError`/
   `LookupUnavailableError` reads as `TaggingError`. Each rewrite must
   change only that name, and the rewritten fields must be exactly E7's and
   E14's `lookup_error` and M2's `error_type` (`compare-normalisation`);
4. the normalised records are identical, one `compare:<control>` outcome
   per control and direct call.

Three proof mutants run in worktrees (`COMPARE_MUTANTS`: a resolve seam
that drops the pairing, a refusal retried like a 5xx, a `decide` that
reads the source), and two normaliser mutants in this process (blank the
whitelisted fields, rewrite a field outside them). Each must fail exactly
its comparison; the resolve mutant's set is computed from *ref*'s records
(every control *ref* wrote a recording id for) and must include E17, E18
and E18b. A comparison of a tree with itself fails step 3, so the rule
can't pass on code that never raised the new types.

Output in `<scratch>/report/`: `evidence.json`/`evidence.md` give counts
per outcome and per reason, best-score and margin
histograms per outcome, the old pipeline outcome against the new status,
reference agreement per outcome, the control results and the provisional
thresholds. `evidence_albums.csv` has one row per album. `run.json` has the
cache counters, the tree SHA and the failed checks.

**Limits.** A cache filled before KAMP-76 misses on most albums, because
the five-candidate hydration is new. Offline, that measures almost nothing,
and the thresholds (`HOLD_BELOW`, `CONFIDENT_AT`, `DURATION_AGREE_MIN`) stay
provisional until an online fill (a user step: stop the real daemon first).
The file-to-track pairing is the product matcher's. The fingerprint input
is carried, not used (KAMP-340).

### Measuring a tag transform: `--states original,transform` (KAMP-835)

```bash
.venv/bin/python -m scripts.harness.tagcompare run \
    --states original,transform \
    --transform kamp_core.album_normalizer:harness_transform \
    --production-library ~/Music/Kamp --production-watch ~/Music/Incoming
```

This mode measures a pure tag transform on the original files. It makes
only the untouched `original/` copy, never starts the Kamp child and never
opens the MusicBrainz cache, so it needs no network and no `--user-agent`.
Nothing is written to any audio file: the `transform` state exists only in
memory. Give both production paths, as above, and the production database
is not read at all. The guard, the source hashing and the production
identity check are the same as a full run's.

`--transform module:function` names any callable `(tracks) -> (tracks,
undecidable codes, patch labels "field/basis", exemption or "")`. The
harness measures its effect by diffing the tracks, so it doesn't rely on
the transform's own account of what changed. `--transform` without
`--states original,transform` is a usage error (exit 2): the full run has no
transform column yet.

Six control albums go through the same copy and read path first and must
come out exactly as listed. A mismatch fails the run (exit 1) with
`HarnessCannotFail`:

| control | damage | must give |
|---|---|---|
| untouched | none | no change |
| no-numbers | track numbers stripped, names numbered | numbers and totals restored |
| year | one track's year changed | that one date restored |
| artist | one track's album artist changed | that one album artist restored |
| unnumbered | numbers stripped, names unnumbered | `no_track_numbers`, no number guessed (totals become the file count) |
| bandcamp | damaged like year and artist, one track stamped `KAMP_SALE_ITEM_ID` | exempt, no change |

The tests also show that a transform which changes nothing, and one which
changes everything, both fail the controls. Every album is transformed a
second time: any change on the second pass fails the run (idempotence, the
KAMP-836 loop guard).

Output in `<scratch>/report/`: `transform.json` and `transform.md` (per
state: albums split by a player, missing track numbers, albums with more
than one year, Kamp key merges; albums by undecidable code; patches by
field and basis; second-pass changes; the 20 most-changed album folders),
`transform_albums.csv`, `transform_changes.csv` (every changed field, old
and new) and `run.json`. Album keys are `NNN - <album folder>`, as in a
full run.

### Re-check on a library that is already damaged: `--recheck` (KAMP-838)

```bash
git worktree add /tmp/kamp-pre836 <a commit before KAMP-836>
.venv/bin/python -m scripts.harness.tagcompare run --offline \
    --recheck --import-code-dir /tmp/kamp-pre836 \
    --production-library ~/Music/Kamp --production-watch ~/Music/Incoming
```

`--recheck` builds the libraries Re-check is for. The import child runs the
old pipeline from `--import-code-dir` (required with `--recheck`, else exit
2), so the imported library carries the old damage. An `inplace` copy of
the drops is the second library. Then a second guarded child, with no
network port allowed at all, runs Re-check from `--code-dir` over both:
plan, apply, scan, mtime bump, scan, plan again. `--recheck-preview` plans
without applying.

The parent fails the run if any file is lost (the imported library counts
the watch folder too, where quarantined albums stay), if a second Re-check
proposes anything (skipped for a preview), if an mtime bump changes the DB,
if a zero-track album appears, if `musicbrainzngs` was loaded, or if a
preview changed a byte. The controls are checked twice. The import stage
must reproduce the pre-836 damage, and after Re-check each control must
read:

| control | after Re-check | why |
|---|---|---|
| untouched | no change | |
| no-numbers | numbers still missing | the old mover named the files `00 - Title`, so the names hold no number to restore |
| year | fixed | |
| artist | still wrong | a 2:2 tie filed under two artist folders: two DB albums, two units, not merged |
| unnumbered | numbers still missing | as no-numbers |
| bandcamp | untouched | exempt |
| disc-folders | still wrong | the old import flattened both discs into one folder (numbers 1,2,1,2), which Re-check refuses rather than inventing a disc |
| disc-titles | only `disc_total` left | the "(Disc N)" album titles are joined and their disc numbers set |

Output: `report/recheck.json` and `recheck.md`, the before/after metrics
per library, the units by outcome, and what Re-check would not guess.

### beets comparison: `--beets-python` (KAMP-854)

[beets](https://beets.io) is a mature library tagger with no GUI, so it can
run unattended where Picard can't. With `--beets-python` a run also runs
`beet import` (musicbrainz plugin, quiet, autotag on, `copy` and `write`)
on its own stamped copies of every album, and reports it next to Kamp.

**Install (the user, once).** beets is not a Kamp dependency and the harness
never installs it. It lives in its own venv outside the repo (a venv inside
the repo or production is refused, exit 3), pinned to 2.15.0, from PyPI
wheels only, so no setup code runs:

```bash
python3.13 -m venv ~/.cache/kamp-tagcompare/beets-2.15.0/venv
~/.cache/kamp-tagcompare/beets-2.15.0/venv/bin/python -m pip install \
    --isolated --only-binary=:all: beets==2.15.0
~/.cache/kamp-tagcompare/beets-2.15.0/venv/bin/python -m pip check
```

```bash
# Offline, before the cache has beets' requests: the control pass only.
.venv/bin/python -m scripts.harness.tagcompare run --offline \
    --beets-python ~/.cache/kamp-tagcompare/beets-2.15.0/venv/bin/python \
    --beets-controls-only

# Online, once: fills the cache with beets' JSON requests as well (about
# 820 more for the full fixture, with heavy inc= lists), under your
# --user-agent. beets' own User-Agent only ever reaches the loopback cache.
.venv/bin/python -m scripts.harness.tagcompare run \
    --user-agent 'kamp-tagcompare/1 ( you@example.com )' \
    --beets-python ~/.cache/kamp-tagcompare/beets-2.15.0/venv/bin/python
```

`KAMP_BEETS_PYTHON` works in place of `--beets-python`. A missing
interpreter is a usage error (exit 2) that prints the install commands.

Two passes, one after the other, each in `run/beets/<pass>/` (`in/`,
`library/`, `beetsdir/config.yaml`, `home/`, `tmp/`, `probe.jsonl`,
`beets-child.log`):

- **controls**: the eight controls rebuilt as silent real MP3s
  (`reader.write_silent_mp3`: beets reads through `mutagen.File`, which
  refuses the fake MP3s, and compares track lengths), stamped with the same
  ids, against **their own** stand-in and a scratch cache. Their MBIDs are
  fake: they must never reach your cache or musicbrainz.org.
- **real**: the fixture's albums, copied from the stamped working copies
  before Kamp moves them, through the run's cache server. beets asks for
  `fmt=json`, so none of its requests are in a cache Kamp's XML filled:
  offline, the first miss stops the pass (and fails the run), which is why
  `--beets-controls-only` exists.

The config is JSON written as `config.yaml` (JSON is YAML): every path in
the pass dir, `musicbrainz.host` = the cache, `threaded: no`,
`per_disc_numbering: yes`, `quiet_fallback: asis`, `duplicate_action:
keep`, plugins `musicbrainz` and `kampprobe` (copied into the pass dir).
`-C` is never used: with `write: yes` it would rewrite the input tags.

**The beets child guards itself.** It runs under `python -I -u` in the beets
venv, where there is no Kamp, no keyring and no `sitecustomize`. It loads
`netguard.py` by path and installs layer 1 (no non-loopback connect, no
DNS) and layer 2 (the cache port only, host checked too) plus the requests
guard, self-tests against TEST-NET and the parent's probe, writes
`markers/beets-loaded.<pid>`, then refuses any beets but 2.15.0
(`--beets-any-version` overrides). Its environment has a scratch
HOME/XDG/TMPDIR/BEETSDIR, the dead proxy, and no PYTHON*, PIP_*, NETRC or
KAMP_* variables.

Each pass must show the following:
- the marker, and no probe connection;
- exit 0;
- not stopped by a miss, or by more than `MAX_PASS_FAILURES` (15) upstream failures;
- at least one request (otherwise it fails with `beets made no MusicBrainz request`);
- every request `fmt=json` on a `/ws/2` path;
- a probe record for every album;
- byte-identical input copies.

The controls' upstream must never see beets' identity, and `~/.config/beets`, `~/Library/Application Support/beets` and `~/Library/Caches/beets` must be as they were.

**An upstream failure excludes one album; it doesn't stop the pass.** Live MusicBrainz lets the odd 503 through every back-off. The cache backs off 2, 4, then 8 s, and then answers that key from memory for the rest of the run, so beets' own six retries cost MusicBrainz nothing more.

Each request in the server's log carries its status and time, and each probe record carries its time. beets runs unthreaded, so a 5xx between the previous album's record and this one belongs to this album. That album's outcome becomes `upstream failed`: beets logged the error and decided it on part of its candidates.

`upstream failed` and `not imported` albums are both listed:
- in the check line;
- in run.json's `beets.upstream_failed`;
- in summary.json's `beets.excluded`;
- in summary.md.

They are kept out of every beets count, and out of Kamp's side of the beets tables too (`compared` is the n), so both columns cover the same albums.

`--beets-online-only` refills beets' JSON in a cache that already holds Kamp's answers. The reference and Kamp read the cache offline, so a miss aborts the run instead of redoing Kamp's upstream work. Only the beets real pass may go upstream.

Each control must come out with **no** differing field and an `applied`
outcome (`control_albums.BEETS_FIELDS`, each with its reason): every control
carries its release MBID, so beets looks it up, gets a strong
recommendation, and applies the release over the damage, including the two
damages Kamp keeps on purpose (the 2:2 artist tie, and the Bandcamp year).
Confirmed against real beets 2.15.0 before any real-fixture run: all eight
strong, distance 0.0 (disc-titles 0.0078, an `album` penalty for the
"(Disc N)" suffix). Change one only with a written reason, never loosen one
silently.

Output, only when the real pass ran (without `--beets-python` every file is
byte-identical to before): `beets_albums.csv` and `beets_tracks.csv` (the
Kamp columns plus `beets`; classes still say `kamp_differs` for a beets row,
the subject is only named in the call), `kamp_vs_beets.csv` (per album and
field: both values, both classes, `same`, beets' outcome), and a `beets`
section in `summary.json`/`summary.md` (per-state metrics, field classes,
outcomes like `applied (strong)` or `as-is (medium)`, Kamp = beets counts,
and per album the recommendation, distance, chosen release, reference
release and top candidates with penalty names). `run.json` has each pass's
exit code, request and probe-record counts, and beets' library counts.

Positive controls, in CI against a fake runner: a config without the
musicbrainz plugin (`--beets-config-mutant no-musicbrainz`) fails `beets
made no MusicBrainz request` and every control; a stampless reader loses
all four files of every control. The real child's guard runs in CI too, on
Kamp's interpreter: guarded it fails only at `import beets`; with its port
guard off it reaches the probe and exits 70. With the venv installed,
`KAMP_BEETS_PYTHON=<venv python> pytest -m harness --no-cov
tests/test_harness_tagcompare_beets.py` runs the controls, the no-musicbrainz
and stampless controls, and the guard-off child through real beets.

Limits: the stand-in's JSON and the probe plugin's attribute names follow
beets 2.15.0 (checked against the installed source and the e2e); re-check
both on a beets bump. Not on Windows yet.

### Picard spike (user, GUI session)

Never unattended: Picard is a GUI app, and `-e` commands can drive an
instance that is already running with the user's real settings.

1. Quit Picard. Copy a run's damaged controls and a few real albums out of
   `<scratch>/original/` into a new folder, e.g. `/tmp/picard-spike/in`.
2. In a fresh config (`picard-run -c /tmp/picard-spike/picard.ini`), turn off
   "Rename files" and "Move files", turn off cover art saving, and save.
3. Load the folder, Cluster, Lookup, check the matches, Save.
4. Read the saved copies with `scripts.harness.tagcompare.reader.read_tags`
   and compare them with the run's `reference` column for those albums.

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
> ask to quit it: if 47483 is busy, the end-to-end run is a user item (or a
> dispatch of `harness-electron.yml` with the module name; never add the
> harness to its pull-request run). Assert on DOM, localStorage and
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
