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
Keep actual coverage at or above **94%**, even though `fail_under` in `pyproject.toml` is set lower — the gap exists to accommodate OS-specific branches (case-only renames, format-specific tag writes) that are legitimately untestable in CI. Do not let coverage slip below 94% in practice; do not chase the last few platform-only lines.

# Agents
- When designing a plan, query your available agents and interrogate all relevant agents for enhancements to your plan.

# Lessons Learned
Cross-cutting lessons are below. Area-specific lessons live in the `CLAUDE.md` next to the code (`kamp_core/`, `kamp_daemon/`, `kamp_ui/`, `scripts/`, `tests/`, `.github/`) and load only when you work there.

## Mutagen
- **Never use `mutagen.File(path)` for MP3s** — use `mutagen.id3.ID3(str(path))` directly. `mutagen.File` parses the full MPEG audio stream and raises on files with minimal/fake audio data (common in tests).
- `ID3NoHeaderError` and frame classes (`TPE1`, `TALB`, etc.) exist at runtime but not in type stubs — use `except Exception:` not `except id3.ID3NoHeaderError:`.
- APIC frames are keyed `"APIC:Cover"`, not `"APIC:"` — check with `any(k.startswith("APIC") for k in tags)`.
- `mp4.tags.get(key)` returns `None | value` — always check for None before indexing.

## mypy is platform-sensitive — check `--platform linux` before pushing
CI runs mypy on Linux; dev runs it on macOS, and the same code can disagree between the two — typically as `Unused "type: ignore" comment [unused-ignore]`, which a correct local run cannot predict (KAMP-749). The pre-commit hook checks the native platform only.
- Before pushing a change to a platform-guarded module (`macos_keychain.py`, `win_credential.py`, `playback.py`), run `poetry run mypy --platform linux kamp_daemon/ kamp_core/`.
- **Prefer a shape that needs no `type: ignore`** over one platform's narrow ignore (e.g. typed accumulators instead of returning `dict[str, Any]` from a `-> _T` function).

## Skip/optimization logic
Before implementing "skip if already done," define precisely what *correct* means for the skip condition. "Present ≠ best available" — skipping based on presence alone can degrade quality (e.g., skipping artwork fetch because art is embedded, when embedded art is lower quality than what the Archive would return). Validate skip conditions against the regression case explicitly.

## Scope discipline
If the same sub-problem fails twice in a row, stop and check in before attempting a third approach. Two failures signal a wrong level of abstraction or an environment constraint — not a fixable bug. This applies especially to test fixtures and dev-environment workarounds, which have no user value on their own. When it happens: write up what was tried, name the constraint, create a Jira ticket, and move on. (TASK-9 media keys: six failed attempts at what was an architectural constraint, not a bug.)

## Diagnosis discipline: ask before assuming
Before proposing or implementing a fix, verify the actual failure mode from logs or a direct question. If you cannot point to a specific log line, error message, or user-confirmed observation that proves X is broken, do not fix X. Ask instead. (TASK-173 burned multiple sessions rewriting working components because the diagnosis was assumed.)
