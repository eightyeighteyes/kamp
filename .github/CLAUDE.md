# CI workflows and release

Lessons moved out of the root CLAUDE.md so they load only when working under this directory.

## Release-please skips anything without a conventional prefix — KAMP-784
After 2026-08-10, squash merges were titled `KAMP-NNN: …` instead of `feat(KAMP-NNN): …`. Release-please ignored all of them, and three months of work went unreleased while the workflow stayed green.
- **A green release-please run proves nothing.** It succeeds and logs `No user facing commits found since <sha> - skipping`. If no release PR is open after a `feat`/`fix` merge, read that line in the run log before anything else.
- **A stale release PR hides the gap.** 1.27.0's PR was opened in August from the last prefixed commits and merged in October. Its notes listed 4 changes and silently dropped the 49 merged in between. Diff a release PR's entries against `git log <last tag>..main` before merging it.
- **Fix past PRs with `BEGIN_COMMIT_OVERRIDE`, not new commits.** Release-please reads a merged PR's body on every run, so a block like `BEGIN_COMMIT_OVERRIDE\nfeat(KAMP-765): Borealis…\nEND_COMMIT_OVERRIDE` reclassifies that squash commit. A `Release-As:` commit would force a version but leave the changelog empty. Notes for a release that already shipped can only be fixed by hand, in `CHANGELOG.md` and with `gh release edit`.
- **The title check must also validate the commit.** `squash_merge_commit_title` is `COMMIT_OR_PR_TITLE`, so a single-commit PR is squashed under its *commit* subject and the PR title is ignored. `pr-title.yml` sets `validateSingleCommit` for this reason. Dependabot carries `commit-message.prefix` for the same check.
- **Pick the type for the changelog reader.** `feat`, `fix`, `perf` and `deps` are visible. A spike write-up (`docs`), an engine with no user-facing change yet (`refactor`), and CI or dev-tool bumps (`ci`/`chore`) stay hidden. One `feat` since the last tag makes a minor bump.
- **This file is tracked as `claude.md`.** On the case-insensitive macOS filesystem, `git add CLAUDE.md` matches nothing and says nothing, so the commit silently leaves the lessons out. Stage it as `claude.md` and check `git show --stat` after committing.
- A one-off `Something went wrong while executing your query` failure in a release-please run is a transient GitHub GraphQL error. The next push retries it, so don't investigate it.

## Skipping a required check for PRs that cannot affect it — KAMP-855
`sandbox-macos` queued for a scarce macOS runner on docs-only PRs. A `changes` job runs `scripts/ci/macos_gate.py` and `sandbox-macos` has `needs: changes` plus an `if:`.
- **Use a job-level `if:`, never `on.paths`.** A job skipped by `if:` reports `skipped`, which satisfies a required check by name. A workflow filtered out by `paths:` creates no check run at all, so the PR waits forever.
- **Required checks live in a ruleset, not branch protection** (branch protection is a 404 here): `gh api repos/eightyeighteyes/kamp/rulesets`. The context is the job id, so never rename `sandbox-macos` or add `name:`.
- **A job skipped because a `needs` job failed is also green.** Hence `!cancelled()` (not a bare `needs`), `needs.changes.result != 'success'` in the `if:`, and a script that fails open: every error, any non-`pull_request` event (so every push to main), an empty diff, or a HEAD that is not a merge commit answers "run it".
- **The skip list is the risk, not the mechanism.** It is an inverse list (only `docs/**`, `project/**`, and `*.md` outside `scripts/` and `tests/` skip; everything unknown runs). `kamp_ui/**` is deliberately not skippable: the macOS tests read `kamp_ui/package.json`, `kamp_ui/src/renderer/src/App.tsx` and `kamp_ui/src/shared/panelPlacement.ts` (a mutant target), and probe `kamp_ui/resources`. `tests/test_ci_macos_gate.py` computes the files the tests read and fails if any is skippable, so when a macOS-job test reads a new file, that test tells you.
- **A test that parses repo source with `ast` runs on CI's Python 3.11, which rejects 3.12+ syntax (PEP 701 f-strings) that the 3.13 dev venv accepts.** The read-set scan falls back to a text scan on `SyntaxError` and never skips the file, since a skipped file reads nothing and would make its paths skippable.
- **Diff with `--no-renames`.** Plain `git diff --name-only` lists only the new path of a rename, so moving `kamp_core/x.py` into `docs/` looked docs-only.
- **Rollback.** The throwaway-PR proof (base is not main) shows the skip, not that the ruleset accepts a skipped required check; only the first docs-only PR to main shows that. If its merge stays blocked on `sandbox-macos`, revert the `if:` (one commit), or keep the job always starting and make its steps conditional.
- Still open on KAMP-855: a fail-fast timeout/retry for an unacquired runner, the `test_harness_process` PermissionError flake (`scripts/harness/process.py:159`), and choosing another runner label.

## Fewer macOS jobs: cancel superseded PR runs — KAMP-871
`ci.yml` has a workflow-level `concurrency` group, `${{ github.workflow }}-${{ github.event.pull_request.number || github.sha }}`, with `cancel-in-progress` only for `pull_request` events. Measured before it (10 `sandbox-macos` jobs, 2026-12-24 to 12-30): 6 started within 5 s, 3 waited about 5 min, 2 never got a runner. A superseded push held a queue slot the whole time.
- **Key main pushes on the sha, not the ref.** With `cancel-in-progress` off, GitHub still replaces an older *pending* run with a newer one in the same group, so two quick merges would lose the first merge's run.
- **A cancelled job from a superseded push is not a failed required check.** The new push starts its own `sandbox-macos` under the same job id. Only the latest commit's check gates the PR.
- **PyYAML is not a dependency**, so `tests/test_ci_concurrency.py` reads the block as text. It checks the shape (per-PR group, sha fallback, cancel for PRs only). Whether GitHub cancels is only provable on a real PR: push twice and look for a `cancelled` run.
- **The queue-time numbers come from `gh api repos/<repo>/actions/runs/<id>/jobs`**: `started_at - created_at` for the job. A job with `runner_id` 0 and no steps never got a runner.

## Bundling binaries in the .app
**Never copy the Homebrew node binary into the app bundle.** Homebrew node links against Homebrew-specific dylibs (`libnode.dylib`, `llhttp`, `libuv`, `ada-url`, `simdjson`, `brotli`, `c-ares`) that are absent on clean machines. Always download from nodejs.org — the official tarball's `bin/node` only links against macOS system libraries (`CoreFoundation`, `libSystem`, `libc++`). Same caution applies to any Homebrew binary: run `otool -L <binary>` and verify all deps are under `/usr/lib/` or `/System/`.

## Apple notarization stapling is a flaky network call — KAMP-752
`xcrun stapler` fetches the issued notarization ticket from `api.apple-cloudkit.com`, and that call intermittently fails with `NSURLErrorDomain Code=-1005 "The network connection was lost."` and `Failed to staple your application with code: 68`. It has no relation to the build: **signing and notarization both succeed**, and stapling only attaches the ticket so Gatekeeper can validate *offline*. But it fails the `Build DMG` step, which skips DMG branding, verification and upload — a red build and no installer, from a transient on Apple's side.

- **Do not reach for `notarize: false` to get a tighter retry.** electron-builder owns notarization via `notarize: true`, and `@electron/notarize` submits and staples in a single flow with no hook between the two. Scoping a retry to the staple alone means reimplementing release notarization by hand. Retry the whole step instead; an extra electron-builder + notarization cycle is ~5 min and the job allows 90.
- **Make the retry conditional on the failure signature** (`Failed to staple`, `api.apple-cloudkit.com`, `code: 68`). An unconditional retry turns a real problem — expired certificate, bad `CSC_LINK`, wrong team ID — into three notarization cycles before it reports, which is how a 5-minute diagnosis becomes a 20-minute one.
- **`set -o pipefail` is load-bearing** when capturing through `tee`: without it the pipeline reports `tee`'s success and the failure is swallowed. Use `grep -F` for the predicate, since `code: 68` is a literal and must not be read as a pattern.
- A stapling failure is *not* evidence that signing is misconfigured. Check whether the pre-sign and certificate-import steps passed before investigating anything else.

## GitHub Actions: upload-artifact LCA stripping

`actions/upload-artifact@v4+` (v7 same generation) strips the **least common ancestor** of all `path:` entries from archive paths. A single-path upload preserves the path-relative-to-LCA layout fine, but multi-path uploads collapse to the deepest shared parent and the `kamp_ui/` (or other) prefix disappears from the archive.

- Symptom: `download-artifact` (with no `path:`) extracts to `$GITHUB_WORKSPACE`, files land in the "wrong" directory, and downstream tools (`electron-builder`, scripts assuming a known layout) silently miss them.
- Especially dangerous with `electron-builder`: missing `extraResources` sources log `file source doesn't exist from=...` but the build **still exits 0**, producing a silently-broken installer with a green CI conclusion.
- Fix: either upload a **single path** (matches the macOS `bundle-${arch}` pattern in this repo), or set the download step's `path:` to the LCA so the archive layout restores correctly.
- Defense in depth: any `package`-style job that consumes a bundle artifact should run a **pre-flight `Test-Path`/`test -f` check** for the required source files and fail loudly if any are missing. Don't rely on the packager to surface the problem.

## PowerShell file encoding (Windows codepage trap)

PowerShell on Windows reads `.ps1` and inline-script files via the system codepage (CP1252) by default, **not** UTF-8. Em-dashes (`—`, U+2014), curly quotes, and other non-ASCII text in `.ps1` sources or in YAML inline scripts that target `pwsh` get reinterpreted byte-by-byte and break the parser ("Unexpected token", "string is missing the terminator"). Use ASCII `--` and straight quotes in PowerShell sources and in any `run:` block on `windows-latest`. AST-parse new `.ps1` files locally before pushing: `[System.Management.Automation.Language.Parser]::ParseFile($path, [ref]$tokens, [ref]$errs)`.

## Runner-image fragility (windows-latest)

Don't assume tools are preinstalled on `windows-latest` without checking the [runner-images](https://github.com/actions/runner-images) repo for the current image. Inkscape was on the image historically and is **not** at the time of writing — assuming `C:\Program Files\Inkscape\bin\inkscape.exe` works is a CI-only failure that won't surface in any local check. Prefer tools that are installable via MSYS2 pacman (`mingw-w64-x86_64-librsvg` for SVG → PNG) or that ship with the Python/Node toolchain we already require, both because they're version-pinnable and because they survive runner-image churn.

## python-windows test step: SQLite fsync is off in the suite — KAMP-853

The Windows test step was ~700 s (spike `docs/spikes/kamp-829-windows-ci.md`, median of 3, varying ~30%) because every SQLite commit fsyncs (~20 ms on the runner's disk). `tests/conftest.py` now sets `KAMP_TEST_SQLITE_SYNCHRONOUS=OFF` in `pytest_configure` and wraps `sqlite3.connect` to apply `PRAGMA synchronous=OFF`. **Expect the python-windows "Run tests" step at roughly 4-5 min (spike measured 203 s with the same change); a step back above ~8 min means the seam broke.**
- **Re-measure with the median of 3 runs**, never one: `gh run view <run-id> --json jobs` and diff the "Run tests" step `startedAt`/`completedAt`; rerun the job twice. Linux and macOS are unchanged by this, so don't compare against them.
- **What stays at the build default, and why:** production (the override is the only thing that changes `synchronous`; `_make_conn` sets nothing otherwise, so the user's DB keeps its platform default, NORMAL on a macOS build); and tests marked `@pytest.mark.sqlite_synchronous_full`, which get neither the env var nor the connect wrapper (raw db/-wal byte tests: `test_credential_bytes.py`, `TestByteLevelErasure`, `test_clear_session_truncates_wal`, plus `test_wal_journal_mode_enabled` and `test_persistence_survives_reopen`). They need no durability, but they read the files directly, so they run as production does.
- **The override honours only the literal `OFF`** and is read per connection, so spawn workers inherit it from `os.environ` (a patched function would not reach them). A test asserts the name appears in no module but `kamp_core/library.py`.
- **A test that depended on slow commits was hiding in the suite.** `test_wishlisting_and_un_wishlisting_nets_out` failed with `0 == 1` once commits got fast: `discovery_stats` compares `MAX(at)` strictly, `at` defaults to `time.time()`, and Windows' tick is ~15.6 ms, so three toggles in one tick tie. The fix is explicit `at=` in the test, not a change to the strict `>`. Any new test that records two events and relies on their order must pass `at=`.

## Cross-platform bundled-asset filename divergence

When bundled binaries land at different on-disk names per platform (e.g. `<resourcesPath>/node` on macOS vs `<resourcesPath>\node.exe` on Windows, per `electron-builder.yml` `extraResources` and `scripts/fetch_node.*`), every runtime consumer that constructs a path to those assets needs a platform branch. `child_process.execFile` with an absolute path on Windows does **not** auto-resolve `.exe` via PATHEXT — that only applies when the executable is on PATH and resolved via shell. With `shell: false` (the `execFile` default) and an absolute path, the explicit `.exe` suffix is required.

KAMP-287 shipped a Windows installer where `bundledNodeAndNpm()` in `kamp_ui/src/main/extensions.ts` looked for `<resourcesPath>\node`, returned null, and silently fell back to a bare `npm` on PATH — breaking community-extension install on any machine without Node preinstalled. The bug went unnoticed because `kamp_ui` has no unit-test runner; nothing exercised the bundled path during build. When adding any new platform to the packaging matrix, audit every `process.resourcesPath` / `path.join` site that names a bundled binary.
