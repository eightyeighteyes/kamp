# Developer Documentation

## Prerequisites

| Tool | Version | Notes |
|---|---|---|
| Python | 3.11+ | [python.org](https://www.python.org/downloads/) — check "Add to PATH" on Windows |
| Poetry | latest | `pip install poetry` or see [python-poetry.org](https://python-poetry.org/docs/#installation) |
| Node.js | 18+ (LTS) | [nodejs.org](https://nodejs.org/) — includes npm |
| mpv | latest | [mpv.io](https://mpv.io/) — must be on `PATH` for the player server to run |
| Git | any | [git-scm.com](https://git-scm.com/) |

## Bootstrap

```bash
# 1. Clone
git clone https://github.com/eightyeighteyes/kamp
cd kamp

# 2. Enable the pre-commit hook (black + mypy)
git config core.hooksPath .githooks

# 3. Install Python dependencies (creates a .venv in the project root)
poetry install

# 4. Install UI dependencies
cd kamp_ui
npm install
```

## Run in development

```bash
cd kamp_ui
npm run dev
```

`npm run dev` launches Electron and the Vite dev server, as well as the kamp server. Frontend changes are hotloaded. Server changes often require a restart.

```bash
cd kamp_ui
npm start
```

`npm start` builds and launches Electron and the Vite server, as well as the kamp server. Frontend changes are not hotloaded, but visual performance for things like meters and animations matches what users see.

## Diagnostics sampling

Set `KAMP_DIAGNOSTICS=1` to record per-process memory (and, on the Electron
side, CPU) to disk. It is off by default and costs nothing when unset.

```bash
cd kamp_ui
KAMP_DIAGNOSTICS=1 npm start
```

Three JSONL logs accumulate, one line per sample tick, date-stamped so a
multi-day capture does not land in a single unbounded file:

| File | Written by | Covers |
| --- | --- | --- |
| `memory-<date>.jsonl` | Python daemon | daemon, mpv, preview mpv |
| `electron-<date>.jsonl` | Electron main | main, renderer, GPU, utility processes |
| `renderer-<date>.jsonl` | renderer probe | window focus vs. running animations |

The daemon writes to `<state dir>/diagnostics/` (`~/.local/share/kamp` on
macOS/Linux, `%LOCALAPPDATA%\kamp` on Windows); Electron writes to
`diagnostics/` under its `userData` directory.

Memory is sampled every 60s and the renderer probe every 10s.

### Where a credential is stored

`kamp doctor-credentials` reports, per service, whether the `sessions.session_json`
column is NULL (the credential is in a secret store) or **plaintext**, and which
keychain holds the copy. Add `--json` for a form that pastes into a bug report.
It is read-only — the library is opened read-only and nothing is written to
either keychain — and it prints no credential values, only lengths and a
truncated digest. Matching digests across two stores mean they hold the same
value; differing digests mean one is stale.

```bash
poetry run kamp doctor-credentials
```

That reports on the **dev** interpreter, which always takes the ctypes path. To
check a packaged build, run its own frozen binary instead. Only that one looks
for the keychain helper:

```bash
/Applications/Kamp.app/Contents/Resources/kamp/kamp doctor-credentials
```

A healthy packaged build reports `implementation: helper` and `dpc: present`.
`scripts/smoke_keychain_helper.sh /Applications/Kamp.app/Contents/Helpers/KampKeychainHelper.app`
checks the helper on its own (KAMP-753).

Two things to know before trusting the output:

- **`dpc: unknown (no entitlement)` is the honest answer in dev, not a bug.**
  The Data Protection Keychain is only enumerable by a binary carrying
  `keychain-access-groups`, so an unentitled read cannot tell "absent" from "not
  allowed to look". Only a positive hit, or an answer from the bundled
  `kamp-keychain-helper`, is trustworthy. Reporting that as absence is what
  misdirected the first pass at KAMP-743 into thinking a credential had vanished.
- **The two macOS implementations write to different keychains.** In dev
  (`sys.frozen` false) the module falls back to ctypes and the credential lands
  in the **Login Keychain**; in a packaged build the helper writes the **Data
  Protection Keychain**. The report's `implementation` line says which one ran.
  An unsigned local build cannot validate the entitlement, so `get_dpc` fails
  there and only a signed/CI build answers the DPC question.
- **The `sqlite` line answers a different question, and only from a packaged
  build.** It reports the SQLite version and the *untouched* `secure_delete`
  default (`2`=FAST, `1`=ON, `0`=OFF), which is what decides whether a removed
  credential leaves its bytes in the database file. FAST — the default on every
  build measured — zeroes freed space only within pages being rewritten anyway,
  so it does *not* clear pages freed whole, which is how the v11→v12 migration's
  `DROP TABLE sessions` stranded credential bytes in users' libraries (KAMP-748).
  `LibraryIndex` now sets `ON` explicitly, so a report showing `1` means
  something already configured the connection; the dev venv always reports a
  benign default, which is why only a packaged run is informative.
- **A `-wal/-shm sidecars are missing` warning means the rows may be stale.**
  Read-only access cannot create the shared-memory file a WAL database needs,
  so a `library.db` copied on its own — which is what every
  `bak-<version>-prod/` directory holds — can only be read without its
  write-ahead log. The command falls back and says so rather than failing;
  restore the sidecars, or start kamp, if you need live state. A clean
  shutdown *keeps* both sidecars, so a stopped daemon alone does not cause
  this.

New credentials are never written as plaintext (KAMP-750). If the keychain
write does not verify — or, on Windows, DPAPI fails — `set_session` raises
`CredentialStorageError` *before* touching the database, the login UI shows "Kamp
couldn't store your … login securely", and any previous login is left as it was.
The only way back to the old plaintext fallback is to launch the daemon with
`KAMP_ALLOW_PLAINTEXT_CREDENTIALS=1`, intended for a platform with no usable
store. It is deliberately an environment variable and not a config key, so it
cannot be switched on through `PATCH /api/v1/config`; the daemon logs a warning
at startup whenever it is set.

On macOS the daemon moves any plaintext row into the Login Keychain at startup
(KAMP-755). It is keyed on the row rather than a version or a marker, so it
retries every start until it succeeds, and re-runs if a row ever comes back —
which, since KAMP-750, only the escape hatch above can cause. Where the keychain already holds a value that value
wins and the row is simply dropped — `get_session` already prefers the keychain,
so an existing item is the credential in use and the row is unreachable. A row
is **never** cleared unless the credential has been read back out of the
keychain intact. Windows is excluded on purpose: there the DPAPI-wrapped row
*is* the store, so a non-NULL column is correct rather than damage.

A credential removed from the column is not the same as a credential removed
from the file. `library.db` keeps one more copy than the row count suggests, and
`.bak-*` snapshots are page-level copies that carry freed pages too — so a
backup taken after a plaintext credential ever existed could contain it even
with the live row NULL. Snapshots are now stripped of credentials as they are
written, and the daemon runs a one-off `VACUUM` at startup to clear residue that
predates the fix. Note what this does and does not achieve: it removes the
credential from the live database and from future snapshots. It does not erase
it from the physical disk, from APFS local snapshots or Time Machine, or from
copies of the state directory made by hand. That is hygiene, not containment —
re-authenticating is the only step that makes an escaped copy useless.

### Album art cache

`GET /api/v1/album-art` extracts each album's embedded art once and then serves it
from `<state dir>/art_cache/local/`, keyed by `albums.id` + `art_version`. Before
this, every request re-ran a full `id3.ID3()` parse and copied the image, which
cost **+429 MiB of permanently resident RSS** per pass over the library — Python
freed it and the allocator kept the pages (KAMP-680).

The cache stores **full-size** art and is **uncapped**, deliberately. On a real
13k-track library embedded art averages ~2.8 MB and reaches 19 MB, so expect
roughly **3 GB** at full coverage. Re-embedding art changes the key, so the old
entry is orphaned rather than replaced and nothing prunes it — growth tracks art
edits as well as album count. Downscaling or LRU eviction were considered and
declined; keep the original bytes.

It is safe to delete the directory at any time: entries are re-extracted on
demand, at the cost of one slow request each.

### Attributing Python memory growth

`KAMP_DIAGNOSTICS=1` says *which process* grew. To find out *what* inside the
daemon is holding the memory, add `KAMP_DIAGNOSTICS_TRACEMALLOC=1`:

```bash
cd kamp_ui
KAMP_DIAGNOSTICS=1 KAMP_DIAGNOSTICS_TRACEMALLOC=1 npm start
```

It is a separate switch because tracing intercepts every allocation and is not
free — fine for a diagnostic run, not for leaving on for days.

Each `memory-*.jsonl` tick then also carries `traced_current_bytes` and
`traced_peak_bytes`, and a second log `alloc-<date>.jsonl` records the largest
live allocation sites (first tick, then every 10th).

**Reading it — the comparison is the diagnosis**, not either number alone:

| footprint | `traced_current_bytes` | Meaning | Fix |
|---|---|---|---|
| high | high | live objects are retained | find and drop the reference; `alloc-*.jsonl` names the line |
| high | low | Python freed it, the allocator kept the pages | subprocess isolation (see `kamp_daemon/syncer.py`) |

That second row is the trap worth knowing about: a mechanism test can pass while
the footprint stays put, which is exactly what happened with an earlier `sys.modules`
eviction attempt. Only the footprint curve flattening counts as fixed.

The daemon's footprint against what Python holds live:

```bash
jq -r '"\(.t|strftime("%H:%M")) mem=\([.procs[]|select(.role=="daemon").footprint_bytes]|add/1048576|floor) traced=\((.traced_current_bytes//0)/1048576|floor)"' \
  ~/.local/share/kamp/diagnostics/memory-*.jsonl
```

Or the total across every tracked process, per tick:

```bash
jq -r '"\(.t) \([.procs[].footprint_bytes] | add)"' ~/.local/share/kamp/diagnostics/memory-*.jsonl
```

Four notes on reading these.

The daemon reports *current* usage, not peak — peak only ever rises, so it cannot
show a leak that has been fixed.

**`footprint_bytes` is the physical footprint, the figure Activity Monitor shows.**
It replaced `rss_bytes`, which on macOS came from `ps -o rss` and was wrong for
this purpose: `ps rss` keeps counting pages the kernel no longer charges to the
process, so after transient allocation it ratchets and never recovers. Measured
on a process churning 200 MiB blobs, `ps rss` read 310 MiB against a real 10 — and
the daemon appeared to reach 900+ MiB while Activity Monitor showed ~199 MB
(KAMP-719). **Captures predating the rename carry `rss_bytes` and must not be
compared against new ones**; on macOS their numbers are inflated several-fold.

`runningAnimations` in the renderer log is the number to watch while the window
is unfocused: it is the measurement that confirmed kamp does *not* keep CSS
animations running when it is not the active app (KAMP-704).

`appRafRequests` counts animation frames application code asked for in the
interval — 0 means nothing is driving frames and Chromium can idle, ~600 means a
rAF loop being served at 60fps, ~100 means one throttled to 10fps. It replaced an
earlier `rafTicks` field that counted the probe's *own* rAF loop, which measured
Chromium's frame cadence rather than the app's demand and kept the compositor
awake while doing it. Captures predating the rename carry `rafTicks` and are not
comparable.

## Re-checking tags from the command line

`kamp recheck` re-checks albums already in the library the way the album
page's **Re-check tags** pill does: the local tag repair, then a MusicBrainz
lookup (by the files' release MBID when every file has one, else a search),
and an outcome per album: fixed, fixed and flagged for review, or held for
review, with the reasons. Without `--apply` it only prints what it would
change and why. With `--apply` each album is written right after its own
preview, and a flagged or held album gets a review row (the Review API,
`/api/v1/reviews`), which can undo the Re-check's tag changes.

```bash
kamp recheck --album-artist "Artist" --album "Album"           # preview one album
kamp recheck --album-artist "Artist" --album "Album" --apply   # write it
kamp recheck --all                                             # preview the library (slow: looks every album up)
kamp recheck --all --apply
kamp recheck --all --local-only                                # the quick local repair only
kamp recheck --all --local-only --apply
```

MusicBrainz allows one request a second, and a searched album takes about
17, so `--all` prints an estimate before it starts and can take hours on a
large library, even without `--apply`. `--local-only` is the old fast
repair: no lookup, no outcome, no review rows, and it previews the whole
library before applying anything.

With the daemon running, every album goes through it: the daemon's own
MusicBrainz broker sends the lookup at a lower priority than the app's, so
Re-check previews in the app stay quick during a long run, and its library
watcher rescans once per apply. With no daemon the lookup runs in a
subprocess and the CLI scans once at the end. If MusicBrainz can't be
reached the run stops (exit 1) before writing that album. Re-check may
change a field you edited yourself; the preview marks those changes
"(you edited this)". Unlike an import, Re-check writes no MusicBrainz
original date, release-group id, track or disc totals or compilation flag,
so everything it takes from MusicBrainz can be undone.

Every apply writes the old values to `recheck-journal/recheck-<time>.json`
in the state directory, so a change can be put back by hand. Bandcamp
purchases, albums with a tag edit still pending, and folders that look like
more than one album are left alone. Exit codes: 0 done, 1 something failed,
changed since the preview or MusicBrainz could not be reached, 2 album not
found.

## Tests and linting

```bash
# Run all tests (from repo root)
poetry run pytest

# Run a single test file without the coverage threshold check
poetry run pytest tests/test_server.py -v --no-cov

# Type check
poetry run mypy kamp_daemon/ kamp_core/
poetry run mypy scripts/harness/

# Format
poetry run black kamp_daemon/ kamp_core/ tests/ scripts/harness/

# End-to-end tests that start a real daemon and mpv (excluded by default)
poetry run pytest -m harness --no-cov
```

### Driving the real daemon from a script

`scripts/harness/` starts a real daemon and mpv on scratch state, on a free
port, with the keychain, Bandcamp and the production library out of reach.
`poetry run python -m scripts.harness smoke` is the one-command check. To
script a ticket's harness against it, see
[scripts/harness/README.md](../scripts/harness/README.md).

Renderer behaviour gets the same treatment: `python -m scripts.harness electron
-- node <driver.mjs>` runs a Node driver over CDP against real Electron on a
scratch profile and a harness daemon on 47483. It refuses while your own Kamp
holds that port (see the README's Electron section).


## Frontend extensions

The Electron UI supports frontend extensions — npm packages that contribute panels to the nav bar.

**How it works:**

1. The main process scans `kamp_ui/extensions/` (first-party) and `node_modules/` (installed) for packages with `"kamp-extension"` in their `keywords`.
2. Each extension's entry point is an ES module that exports a `register(api)` function.
3. Extensions are classified into two security phases:
   - **Phase 1 (first-party):** listed in `kamp_ui/src/main/first-party-allowlist.json`; runs directly in the renderer with full `KampAPI` access. Reserved for kamp team extensions.
   - **Phase 2 (community):** all extensions installed by users; runs in a sandboxed `<iframe sandbox="allow-scripts">` with no access to the host DOM, localStorage, or contextBridge. Network access is restricted to the local kamp server. On first load, the user is shown a permission prompt listing the extension's declared capabilities.

**Managing extensions:**

Open **Preferences → Extensions** (Cmd+,) to view all installed extensions, enable/disable them, and configure per-extension settings. Community extensions can be installed by npm package name or by choosing a local directory. Installed extensions persist across app restarts. Removing an extension unloads it immediately and clears its stored permissions and settings.

**Writing an extension:**

```js
// package.json
{
  "name": "my-kamp-extension",
  "version": "1.0.0",
  "keywords": ["kamp-extension"],
  "main": "index.js",
  "kamp": {
    "permissions": ["player.read", "network.fetch"],
    "settings": [
      { "key": "refresh_interval", "label": "Refresh interval (s)", "type": "number", "default": 30 }
    ]
  }
}

// index.js
export function register(api) {
  api.panels.register({
    id: 'my-extension.my-panel',   // must be globally unique
    title: 'My Panel',
    defaultSlot: 'main',
    render(container) {
      container.textContent = 'Hello from my panel'
      // Return a cleanup function called on unmount:
      return () => {}
    }
  })
}
```

**Declared permissions** (`kamp.permissions`):

| Permission | Grants |
|---|---|
| `library.read` | Read library metadata via the REST API |
| `player.read` | Read playback state |
| `player.control` | Control playback (play, pause, skip, seek) |
| `network.fetch` | Make requests to external servers |
| `settings` | Read and write per-extension settings via `api.settings` |

Two reference extensions live in `extensions/` at the repo root:
- **[kamp-example-panel](extensions/kamp-example-panel/)** — minimal boilerplate; start here when building your first extension.
- **[kamp-groover](extensions/kamp-groover/)** — a complete community extension with annotated SDK usage covering `player.read`, `library.read`, subscriptions, and cleanup. Also available on npm: `npm install kamp-groover`.

### Backend extensions

The daemon supports Python backend extensions for custom tagging and artwork sources. Extensions are Python packages that declare an entry point in the `kamp.extensions` group.

**How it works:**

1. On server startup, the daemon calls `discover_extensions()` which loads all installed packages that declare a `kamp.extensions` entry point.
2. Each class is validated against `BaseTagger` or `BaseArtworkSource` ABC conformance.
3. At ingest time, after a staging item is processed and new tracks are indexed by `LibraryScanner`, the host invokes registered extensions on each new track.
4. The host enforces a single-invocation guarantee: each extension is offered each track at most once, using the `extension_audit_log` table to detect prior runs. Re-scans never trigger re-invocation.

**Invocation policy:**
- Tagger extensions run first (in registration order), then artwork sources.
- Tracks without a resolved `mb_recording_id` are skipped.
- A failed extension (crash, exception, or invalid mutation) is logged and skipped; remaining extensions and tracks continue normally.
- Extensions cannot be re-processed automatically on version update; use `kamp rollback <extension_id>` to revert mutations and allow re-processing on the next ingest.

**Writing a backend tagger:**

```python
# pyproject.toml
[project.entry-points."kamp.extensions"]
my_tagger = "my_package:MyTagger"

# my_package/__init__.py
from kamp_daemon.ext import BaseTagger
from kamp_daemon.ext.types import TrackMetadata

class MyTagger(BaseTagger):
    kampground_permissions = ["network.fetch"]
    kampground_network_domains = ["api.example.com"]

    def tag(self, track: TrackMetadata) -> TrackMetadata:
        # Enrich track metadata, then queue the result via KampGround:
        self._ctx.library.update_metadata(track.mbid, {"title": track.title.strip()})
        return track
```

`TrackMetadata` fields: `title`, `artist`, `album`, `album_artist`, `release_date`, `track_number`, `mbid` (recording MBID), then the defaulted `release_mbid`, `release_group_mbid`, `genre`, `label`, and (KAMP-837) `disc_number`, `total_discs`, `total_tracks` (tracks on this disc) and `original_date`. The KAMP-837 fields are appended last, so positional construction of the first seven still works. `0`/`""` means unknown. A library track handed to an extension carries the disc the scanner stored, which is `1` when the file had none. Only `update_metadata` changes the library, and it accepts the library's writable fields (`disc_number` yes; `total_discs`, `total_tracks` and `original_date` are not writable and raise `ValueError`).

**Audit log and rollback:**

Every mutation is logged to `extension_audit_log`. To revert all changes by an extension:

```bash
kamp rollback <extension_id>   # e.g. kamp rollback my_package.MyTagger
```
