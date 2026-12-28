# Code Style
- Follow PEP8 and use black for formatting
- Use typing declarations
- Write meaningful behavioral tests
- The API should be expressive

# Workflow
- After cloning, run `git config core.hooksPath .githooks` to enable the pre-commit hook (black + mypy).
- Start work with a new branch created from a clean, updated main branch. Do not create files before creating a new branch.
- One fix or feature per branch / PR.
- Use red/green TDD
- Before opening a PR, run all CI steps (testing, linting, type checks, etc) locally
- Before opening a PR, scan through README.md to make sure it's still valid (nothing it says has drifted from what the application does)
- When merging a branch, squash commits.
- Title every PR, and every commit on a single-commit branch, as a conventional commit with the ticket as scope: `feat(KAMP-NNN): …`, `fix(KAMP-NNN): …`, `perf`, `deps` (runtime dependency), or a hidden type (`chore`, `ci`, `build`, `docs`, `refactor`, `test`). Release-please builds the version and changelog from these subjects alone. `pr-title.yml` enforces it.
- Task lifecycle: task management is done through Jira. When work begins on a task, move it to In Progress. When the user confirms it is tested and complete, squash merge the PR and move the task to Done.
- Prefer running single tests, and not the whole test suite, for performance; use `--no-cov` when running a single file to skip the coverage threshold check (e.g. `poetry run pytest tests/test_foo.py -v --no-cov`)
- Update documentation (README.md) after new features are validated
- Document rationale in comments: succinctly explain *why* decisions are made
- After completing a feature, before closing a pull request, retrospect about the development experience and add lessons learned to the nearest CLAUDE.md for the code they concern (see Lessons Learned below), or to this file if they are cross-cutting. Stage this root file as `claude.md` (see KAMP-784).

## Coverage
`fail_under` in `pyproject.toml` is set to **93%**. Keep actual coverage at or above **94%** — the gap exists to accommodate OS-specific branches (case-only renames, format-specific tag writes) that are legitimately untestable in CI. Do not let coverage slip below 94% in practice; do not chase the last few platform-only lines.

# Agents
- When designing a plan, query your available agents and interrogate all relevant agents for enhancements to your plan.

# Lessons Learned
Cross-cutting lessons are below. Area-specific lessons live next to the code and load only when you work there:
- `kamp_core/CLAUDE.md`: library DB and migrations, queue and playback engine, credentials and keychain, macOS integration.
- `kamp_daemon/CLAUDE.md`: Bandcamp relay, downloads, sync, daemon startup.
- `kamp_ui/CLAUDE.md`: renderer views, Electron main, key handling, Windows helpers, npm overrides.
- `kamp_ui/src/renderer/src/components/nowplaying/CLAUDE.md`: shader and particle backgrounds.
- `scripts/CLAUDE.md`: mpv build scripts, signing, renderer and daemon harnesses.
- `.github/CLAUDE.md`: workflow and release-please gotchas.

## Mutagen
- **Never use `mutagen.File(path)` for MP3s** — use `mutagen.id3.ID3(str(path))` directly. `mutagen.File` parses the full MPEG audio stream and raises on files with minimal/fake audio data (common in tests).
- `ID3NoHeaderError` and frame classes (`TPE1`, `TALB`, etc.) exist at runtime but not in type stubs — use `except Exception:` not `except id3.ID3NoHeaderError:`.
- APIC frames are keyed `"APIC:Cover"`, not `"APIC:"` — check with `any(k.startswith("APIC") for k in tags)`.
- `mp4.tags.get(key)` returns `None | value` — always check for None before indexing.

## mypy is platform-sensitive — check `--platform linux` before pushing

CI runs mypy on Linux; dev runs it on macOS. mypy prunes `sys.platform` branches and resolves some stubs per target platform, so **the same code, the same mypy and the same config can disagree between the two** — and the divergence shows up as `Unused "type: ignore" comment [unused-ignore]`, which is the one error class a *correct* local run cannot predict. KAMP-749 pushed a green local `mypy kamp_daemon/ kamp_core/` that failed CI on exactly that, in `macos_keychain.py`.

- Reproduce CI locally with the platform flag and nothing else: `poetry run mypy --platform linux kamp_daemon/ kamp_core/`. Verified against this failure — `--platform darwin` passes and `--platform linux` reports the error, same binary, same config, so the flag is a faithful proxy. Worth running on any change to a platform-guarded module (`macos_keychain.py`, `win_credential.py`, `playback.py`).
- **Prefer a shape that needs no `type: ignore`** over one platform's narrow ignore. The error came from returning `dict[str, Any]` out of a function declared `-> _T`: darwin needed `# type: ignore[no-any-return]` and linux called it unused. Replacing the `dict[str, Any]` accumulator with two typed one-element lists (`list[_T]` and `list[BaseException]`) removed the `Any`, so no ignore is needed anywhere. A one-element list also keeps an appended `None` distinguishable from "never ran", which a truthiness check would conflate.
- The pre-commit hook runs the native-platform mypy only, so it cannot catch this either.

## A feature that repairs old damage needs a harness that builds the old damage
KAMP-838's Re-check is for libraries that earlier releases already imported. The tag-compare harness runs the import from a pre-836 worktree (`--import-code-dir`) and Re-check from the branch, so the controls start from damage a user actually has. That showed two limits that no test on synthetic input could. The old mover renamed numberless files `00 - Title`, so their numbers are gone from the files for good. And the old import flattened disc folders. Write these down as expected outcomes before the first run, so a limit reads as a limit and not as a bug. Pair the harness with a scratch-daemon run of the real write path. Here, only that run counted the duplicate rescan.

## Subprocess isolation
- Any global state set in the parent process (e.g. `musicbrainzngs.set_useragent`) is NOT inherited by `spawn`-mode subprocesses — re-apply it inside the worker function.
- Worker functions must clean up any handlers/state they add to shared objects (logging, signals) so the parent process is unaffected when the worker runs inline in tests.

## Skip/optimization logic
Before implementing "skip if already done," define precisely what *correct* means for the skip condition. "Present ≠ best available" — skipping based on presence alone can degrade quality (e.g., skipping artwork fetch because art is embedded, when embedded art is lower quality than what the Archive would return). Validate skip conditions against the regression case explicitly.

## macOS system integration
Budget at least a Side for any feature touching osacompile, Spotlight registration, or macOS app bundles. Corporate MDM/EDR (Falcon, Jamf) can silently block registration in ways that are hard to diagnose.

## Scope discipline
If the same sub-problem fails twice in a row, stop and check in before attempting a third approach. Two failures signal a wrong level of abstraction or an environment constraint — not a fixable bug. This applies especially to test fixtures and dev-environment workarounds, which have no user value on their own.

**Concrete example (TASK-9 media keys):** next/prev media keys failed six times across multiple sessions because each attempt looked like a fixable bug. The real constraint — `MPRemoteCommandCenter` requires a CFRunLoop on the main thread; asyncio/uvicorn does not run one — was architectural and unfixable by implementation tweaks. Stopping after the second failure, diagnosing the root cause, and creating a task would have saved a full week of token spend. When a sub-problem fails twice: write up what was tried, name the constraint, create a backlog task, and move on.

## Diagnosis discipline: ask before assuming
Before proposing or implementing a fix, verify the actual failure mode from logs or a direct question. In TASK-173 multiple sessions were spent fixing things that were not broken (downloads, onboarding completion, the watch-folder/library wiring) because the diagnosis was assumed rather than confirmed. The cost: rewrites of working components, regressions introduced and then reverted, and a much longer path to the real two-line fix.

**Rule:** if you cannot point to a specific log line, error message, or user-confirmed observation that proves X is broken, do not fix X. Ask instead.

## Daemon runtime config and closure variables
Variables captured at daemon startup (e.g. `lib_path`, `lib_watcher`) are NOT automatically updated when the user changes config at runtime (e.g. during onboarding). The callbacks wired to `on_library_path_set` etc. only write to the DB by default. To propagate a runtime config change through the daemon:
- Use `nonlocal` in the callback to reassign the closure variable.
- Stop and restart any dependent objects (e.g. `LibraryWatcher`) that were initialized with the old value.
- Also call `core.reload(Config.load(index))` if the change should reach `DaemonCore` (see `_on_config_set` for the existing pattern).

## UI config refresh after config-changing events
The server does NOT push config changes over WebSocket. After any event that changes server-side config (Bandcamp login, library path set, etc.), the UI store must explicitly call `loadConfig()` to pick up the new state. Without this, fields like `bandcamp.connected` stay stale from the initial mount, hiding UI elements that depend on them (e.g. the sync button).

## Python regex pitfall: backslash escapes in re.subn replacement

`re.sub`/`re.subn` interpret backslash escapes in the **replacement string** as regex backreferences. When rewriting code that contains `\xNN` byte literals (e.g. `b"\x00\x18..."` for AcoustID encoded keys), passing the literal as the replacement raises `re.error: bad escape \x at position N`. Use the callback form: `pattern.subn(lambda _m: replacement, src, count=1)` — callbacks bypass backreference interpretation.
