# Sprint 1457 ("test harness") factory report

Run date: 2026-12-23. Merge method: squash. Usage was readable (5h window 32%, 7d 31% at the end).

## Merged

| Key | Summary | PR | Estimate |
|---|---|---|---|
| KAMP-815 | Harness library for driving the real daemon and engine (`scripts/harness/`) | #927 `test(KAMP-815)` | 2xLP |
| KAMP-817 | Electron/CDP driver added to the harness library | #929 `test(KAMP-817)` | LP |
| KAMP-829 | Spike: why `python-windows` CI takes 12-20 min (write-up `docs/spikes/kamp-829-windows-ci.md`) | #931 `docs(KAMP-829)` | Side |

Also merged before the run: #926 (CLAUDE.md lazy-loading chore).

KAMP-829 verdict: uniform per-test overhead from SQLite fsync (WAL, `synchronous=FULL`), not a few slow tests. Top-10 tests are 6.7% of the step; remainder 68.9%; largest test 1.2%. Windows is about 4.1x Linux (705 s vs 171 s, no coverage). Same-commit reruns spread 30%. Defender is already excluded and xdist gave no speedup. A test-only `synchronous=OFF` cut the step from about 701 s to about 208 s in one run, but one test failed under it (`test_wishlisting_and_un_wishlisting_nets_out`, cause not examined). The throwaway draft PR #930 was closed unmerged and its branch deleted. KAMP-829 was already Done in Jira.

## Parked

None.

## For you to check

Windows machine (CI can't cover these):
- Harness smoke, guard tests, the KAMP-793 example, `kamp795_playlists --controls` with Kamp closed, and the refusal path with Kamp running.

macOS (no e2e was run on this Mac because Kamp holds port 47483):
- Run the Electron harness e2e with Kamp closed.

Visual / by hand:
- Read through `scripts/harness/README.md` and the CLAUDE.md edits.
- Ctrl+Tab still cycles views (CDP cannot send it).

Your files (I don't edit `~/.claude/`):
- Apply the proposed Step 7a (work-jira) and Step 3a (estimate-jira) text to `~/.claude/commands/work-jira.md` and `estimate-jira.md`. The text is in `scripts/harness/README.md` and PR #927/#929.
- The estimate-jira Step 6a field shape is wrong. `editJiraIssue` needs `[{"id":"customfield_10071","value":{"id":"10021"}}]`. Option ids: Single 10020, Side 10021, LP 10022, 2xLP 10023, Box Set 10024, Discography 10025.

Decision for you: keep or remove `.github/workflows/harness-electron.yml` (Linux e2e, not a required check; flagged removable in PR #929).

## Follow-ups (not filed)

1. Stop fsyncing SQLite in the test suite (test-only `synchronous=OFF`; explain the failing test first). About 8 min per Windows run. Side.
2. Re-measure Windows CI after that and record a budget. Single.
3. Port `measure_size_backfill` onto the harness (needs DPAPI decode and a network-guard lift; Windows).
4. Migrate `kamp_harness_server.py` / `harness_playback.py`; port `drive_gpu_measure.mjs` and `verify_wishlist_view.mjs` onto `electron.mjs`.
5. Product-side port override for the renderer (your call).
6. Extend the `harness-electron.yml` paths filter to `kamp_ui/src/**`.
7. Network guard gaps (uvloop, mpv).
8. Tidy the KAMP-806 section of `scripts/CLAUDE.md`.
9. Epic KAMP-803 is still To Do though its work shipped. Sprint 1457 has no goal set.
10. Seen on one run and not investigated: a prettier diff reported for `kamp_ui/src/main/index.ts`; `sandbox-macos` failed on several of the spike's runs.

## Sides

Planned: 2xLP (4) + LP (2) + Side (about 1) = about 7 sides. All three merged.

## Models

- KAMP-815 and KAMP-817: opus for plan, review and build.
- KAMP-829: sonnet.
- CI-fix agents: sonnet. These were needed twice on #927 (Windows guard pid, clock granularity) and once on #929 (Windows `fileURLToPath`).
