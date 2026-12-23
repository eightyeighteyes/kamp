# KAMP-829: Why does the python-windows CI job take 12-20 minutes?

**Decision:** The time is **uniform per-test overhead, and it is SQLite's fsync on the Windows runner**, not a few slow tests, not Defender, not CPU and not process spawning.
- Under the rule fixed before any per-test table was read, the verdict is **uniform** (see "Decision rule"). The ten slowest tests are 6.7% of the Windows test step and no test is above 1.2%. About 69% of the step is spread over the ~4,100 tests that each take under 0.5 s.
- Windows is about **4x** the like-for-like Linux step (median 705 s against 171 s, same suite, no coverage, same commit), and that factor shows up per test, not in a handful of tests.
- A direct probe on the same runner class commits 300 SQLite rows in **6.3 s on Windows against 0.20 s on Linux (31x)**. The app's library DB runs in WAL with `synchronous=FULL`, so every commit is an fsync, and the suite builds and migrates a fresh DB in thousands of tests.
- The experiment that confirms it: a throwaway `conftest.py` patch setting `PRAGMA synchronous=OFF` on every connection took the Windows test step from a median of **701 s to 203 s (-71%, about 8 minutes)**. On Linux the same patch changed nothing measurable.
- The remaining spread is **runner variance**: four runs of the same job on the same commit took 590 s to 803 s (a 30% spread). Report it as a spread, not a cause.

The headline fix is a test-only change worth about 8 minutes per Windows run. One test failed under the patch and must be explained before it ships (see Proposed follow-ups).

**Evidence:**
- 91 successful `python` and 91 successful `python-windows` runs of `ci.yml`, 2026-12-11 to 2026-12-23 (step wall times from `gh run view --json jobs`).
- 4 same-commit reruns of the Windows job (commit `cf690863`) and 5 other Windows jobs on 5 further commits (one probe-only), with `--durations` tables and a timed `--collect-only` step.
- 6 Linux jobs on the same suite, with and without coverage.
- Windows and Linux micro-probes (small files, process spawn, SQLite commits, fsync, CPU scaling).
- Three experiments on the Windows job: Defender exclusions, 4-worker xdist, and `synchronous=OFF`.

All measurements are CI runs on 2026-12-23 unless a date is given. Nothing was run on the local macOS machine (Python 3.13 and a newer SQLite are not a valid control for CI's Python 3.11). No production code or merged CI config was changed. The measurement branch is `kamp-829-windows-ci-spike`, draft PR #930, never merged.

## Decision rule (written first)

This section was written, and the draft saved, before any `--durations` output from the instrumented runs was read. Only the history table below (step wall time, not per-test data) had been pulled at that point. The thresholds were not changed afterwards.

- **A few slow tests:** the ten slowest listed tests are at least 40% of the Windows "Run tests" step.
- **Uniform overhead:** the unlisted remainder (step total minus listed rows minus collection time) is at least 60% of the step, and no single test is above 5% of the step.
- **Mixed:** anything else, reported with the percentages.
- **Runner variance (a spread, not a cause):** the same commit and the same job rerun differs by more than 20% in step total.
- **Validity limit:** the remainder inference holds only if every test over the reporting threshold is listed. A table that stops at its row cap with its last row above the threshold (the 50th row above 1 s) cannot be used for the remainder, only for the top-10 share.

## What the history says

Successful runs only (a failed run stops early and reads as a fast one), the "Run tests" step of each job, as `completedAt - startedAt` of the step. Pulled 2026-12-23 from `gh run list --workflow ci.yml --limit 100` (the 100 newest runs, 91 of which were successful with both jobs present), then `gh run view <id> --json jobs` for each.

| Job | Runs | Median | Range | p90 | Spread (max-min)/median |
|---|---|---|---|---|---|
| python-windows ("Run tests (no-cov)") | 91 | 9.9 min | 6.9 - 17.4 min | 12.3 min | 105% |
| python (Linux, with coverage) | 91 | 3.5 min | 2.4 - 4.9 min | 4.0 min | 69% |

Split by date and by whether the KAMP-815 harness tests were in the suite (first harness PR run 2026-12-23 05:04 UTC):

| Window | python-windows | python (Linux) |
|---|---|---|
| 2026-12-11 / 12-12 (n=79) | median 9.9 min, 6.9 - 17.4 | median 3.6 min, 2.4 - 4.9 |
| 2026-12-13 (n=8) | median 10.9 min, 9.8 - 13.2 | median 2.7 min, 2.4 - 3.8 |
| 2026-12-23 (n=4) | median 11.5 min, 9.5 - 13.4 | median 4.1 min, 3.2 - 4.2 |
| Before harness tests (n=88) | median 9.9 min, 6.9 - 17.4 | median 3.5 min, 2.4 - 4.9 |
| With harness tests (n=3) | median 13.2 min, 9.8 - 13.4 | median 4.2 min, 4.0 - 4.2 |

- **The ticket's "12-20 minutes" is the top of the range, not the middle.** The median is 9.9 minutes and the successful maximum 17.4. The job itself adds about a minute of setup.
- **The harness tests are not the cause.** Three runs are too few to say they added time, and their own listed rows are 19-25 s of a 590-800 s step (about 3%).
- A single run says little: the history spread is 105%, so four fresh same-commit runs were taken (the plan's cap).

## What was measured

Instrumented workflow changes (throwaway branch only): `--durations=N --durations-min=M` on the test step, a timed `pytest --collect-only -q --no-cov` step, and a Linux `--no-cov` pass for a like-for-like comparison. Windows step times below are the step's wall time from the API; "pytest" is pytest's own total.

### Windows, same commit `cf690863` (the control for variance)

| Attempt | Job id | Step | pytest | Collect-only | Rows listed | Last row |
|---|---|---|---|---|---|---|
| 1 | 158378354068 | 661 s | 656.4 s | 12.2 s | 25 | 1.02 s |
| 2 | 158386869943 | 750 s | 745.0 s | 10.1 s | 50 (capped) | 1.05 s |
| 3 | 158395985000 | 808 s | 803.4 s | 11.0 s | 50 (capped) | 1.07 s |
| 4 | 158404891953 | 594 s | 590.7 s | 11.6 s | 27 | 1.14 s |

All four are run id 51271872823 (reruns by `gh run rerun --job`; each attempt got a new job id). All four ran 4307 passed, 84 skipped, 9 deselected.

- Median 705.5 s, range 594 - 808 s: a **30% spread on identical code**, above the 20% threshold. This is runner variance. The runners were in different Azure regions (eastus, westus3, eastus for attempts 1-3), all on image `windows-2025-vs2026` version 20261213.340.1.
- Attempts 2 and 3 hit the 50-row cap with the last row above 1 s, so their remainder is not valid under the rule (only their top-10 shares are, 6.3% and 6.2%).
- **The same test is stable across runs even when the total is not.** Eleven test ids appear in the listings of all six Windows runs that have a durations table at the same or lower threshold (the four reruns, the Defender run and the 0.5 s run): the harness daemon tests vary 1.04x-1.14x, `test_login_propagates_storage_error` 1.01x, while the three slowest-varying (`test_node_accepts_the_handoff_python_writes`, two `test_discovery_builder` tests) are 1.5x-1.8x. The 30% total spread is therefore not a few tests being slow in one run: it is in the bulk.

### Windows, other instrumented jobs

| Run id | Commit | Job id | What differs | Step | pytest | Rows (min) | Remainder valid |
|---|---|---|---|---|---|---|---|
| 51275153816 | f6097746 | 158389107072 | Defender exclusions added (probe below) | 683 s | 679.6 s | 34 (1 s) | yes |
| 51277375929 | a3d07112 | 158396388121 | `--durations=300 --durations-min=0.5` | 690 s | 685.9 s | 187 (0.5 s) | yes, complete |
| 51277806851 | 7bb1ed21 | 158397805623 | xdist, 4 workers | 730 s | 726.8 s | 50 (capped) | no |
| 51282403851 | e7229001 | 158413032524 | `synchronous=OFF` conftest patch | 208 s | 203.4 s | 70 (0.5 s) | yes, complete |

### Linux, like-for-like (same suite, 4322 passed, 62 skipped)

| Run id | Commit | Job id | With coverage (step) | No coverage (step) |
|---|---|---|---|---|
| 51271872823 | cf690863 | 158378354176 | 182 s (pytest 176.0 s) | 143 s (pytest 139.8 s) |
| 51275153816 | f6097746 | 158389106982 | 243 s | 171 s (pytest 168.2 s) |
| 51277375929 | a3d07112 | 158396388738 | 243 s | 171 s |
| 51277806851 | 7bb1ed21 | 158397805010 | 288 s | 211 s |
| 51280683376 | 43da8d20 | 158407323138 | 204 s | 149 s (pytest 145.7 s) |
| 51282403851 | e7229001 | 158413033020 | 203 s (patched) | 137 s (patched) |

Linux no-cov median over the five unpatched runs is **171 s**, range 143 - 211 s. Coverage costs Linux about 40-80 s, so the Windows no-cov job is compared against Linux no-cov, not against the 3.5-minute figure in the history.

The comparison: Windows same-commit median 705.5 s over Linux no-cov median 171 s = **4.1x** (2.8x to 5.6x across the extremes). Per test, outside the listed rows: Windows run 1 spends (656.4 - 55.9 - 12.2) / 4307 = **0.137 s** per test, Linux no-cov run 1 spends (139.8 - 3.5 - 8) / 4322 = **0.030 s**, a 4.6x ratio.

## Verdict against the rule

The complete table is the 187-row `--durations-min=0.5` listing (run 51277375929, job 158396388121, pasted in full below). Every test of 0.5 s or more is in it (the "113 durations < 0.5s hidden" line shows the cap was not binding).

| Measure (run 51277375929) | Value | Threshold | Result |
|---|---|---|---|
| Top-10 listed rows | 45.9 s of 685.9 s = **6.7%** | at least 40% for "few slow tests" | not met |
| All 187 listed rows | 198.7 s = 29.0% | | |
| Collection (timed step) | 14.7 s = 2.1% | | |
| Unlisted remainder | 685.9 - 198.7 - 14.7 = 472.5 s = **68.9%** | at least 60% for "uniform" | met |
| Largest single row | 8.55 s = **1.2%** | at most 5% | met |

The other valid tables agree:

| Run (job) | Step pytest | Top-10 | Remainder | Largest row |
|---|---|---|---|---|
| 51271872823 att.1 (158378354068) | 656.4 s | 4.9% | 89.6% | 0.6% |
| 51271872823 att.4 (158404891953) | 590.7 s | 7.2% | 84.8% | 0.9% |
| 51275153816 (158389107072) | 679.6 s | 6.9% | 86.7% | 1.2% |
| 51277375929 (158396388121) | 685.9 s | 6.7% | 68.9% | 1.2% |

(Remainders for the 1 s tables are upper bounds on the share of tests that are individually small; the 0.5 s table is the strictest, at 68.9%.)

**Verdict: uniform.** No one test and no small group explains the step. The listed tests that do wait are real, but small and stable: the harness daemon and Electron-handoff tests (about 15-25 s together, 3% of the step) spawn processes and sockets, and `test_login_propagates_storage_error` takes 2.0 s on every run.

Windows against Linux, the same test id: `test_stand_in_with_the_guard_is_accepted` 3.44 s / 1.18 s (2.9x), `test_free_port_is_the_default` 2.92 s / 1.18 s (2.5x), `test_log_tail_wait_for_line` teardown 1.24 s / 1.15 s (1.1x). The four tests Linux lists above 1 s are all at or below the suite-wide factor of about 4, so there are no Windows-only multi-second waits. The hypothesis list from the ticket (named pipes, `_wait_for_ipc`, `join(timeout)`) is not supported: none of those tests reach the top of the Windows table.

### Where the bulk is

Of the 198.7 s in the complete table, by file (rows are call, setup, teardown):

| File | Listed time | Rows |
|---|---|---|
| tests/test_library.py | 78.8 s | 75 |
| tests/test_server.py | 25.4 s | 39 |
| tests/test_pipeline.py | 16.8 s | 8 |
| tests/test_manual_transport_cap.py | 16.3 s | 7 |
| tests/test_harness_daemon.py | 15.4 s | 8 |
| tests/test_discovery_builder.py | 9.3 s | 4 |
| tests/test_daemon_core.py | 8.4 s | 14 |

By phase: call 171.4 s, setup 22.8 s, teardown 4.5 s. The library tests are DB creation and migration (`test_migration_v*` fill the 0.8-1.0 s band), and the `test_server.py` rows are mostly `setup` of a fixture that builds a library index (0.6-0.7 s each).

## Why: the probes and the experiments

### Probes (same steps on both platforms, GitHub-hosted runners, 4 vCPUs each)

| Probe | Windows | Linux | Ratio |
|---|---|---|---|
| 300 SQLite commits, `synchronous=FULL` | 6.30 s, 4.88 s | 0.200 s | 31x, 24x |
| 300 SQLite commits, `synchronous=NORMAL` | 4.23 s, 3.18 s | 0.175 s | 24x, 18x |
| 300 SQLite commits, `synchronous=OFF` | 0.73 s, 0.76 s | 0.019 s | 39x, 40x |
| 300 small files, write + fsync | 2.32 s, 1.58 s | 0.167 s | 14x, 9x |
| 2000 small files, create + delete (no fsync) | 0.92 s, 1.18 s | 0.15 s | 6x, 8x |
| 50 `python -c pass` spawns | 1.19 s, 1.61 s | 0.56 s | 2.1x, 2.9x |
| CPU loop, one process | 0.140 s, 0.164 s | 0.128 s | 1.1x, 1.3x |
| CPU loop, four processes (each) | 0.28 s, 0.33 s | 0.22 s | 1.3x, 1.5x |

(Two Windows values are two runs: job 158407322888 and job 158413032524; Linux is job 158407323138. The probe script is `scripts/probe_829.py` on the throwaway branch. The "3 package imports" probe came back at 0.07 s for 3 imports, which is too fast to be a real import of the daemon, and its output was not checked for errors, so it is not used.)

- **CPU is at parity** (1.1x - 1.3x). It is not the Windows runner being a slower machine.
- **Process spawn is 2-3x**, small in absolute terms: 24-32 ms per spawn. The suite's per-test cost (137 ms) cannot be spawn.
- **fsync is 14-31x**: 21 ms per commit under `synchronous=FULL` on Windows against 0.67 ms on Linux. With the fsync removed (`OFF`) Windows commits drop to 2.5 ms. The library DB is WAL with `synchronous=FULL` (`kamp_core/library.py`, and the comments in `kamp_daemon/queue_state.py`), so a test that builds a DB and commits through a migration pays that on every commit.
- A pure filesystem cost without fsync (2000 file create and delete) is 6-8x but only about a second.

### Experiment 1: Defender exclusions (no effect)

Run 51275153816 added the C:, D:, temp, workspace and Python paths to Defender's exclusion list before the tests. The runner's list **already contained `C:\` and `D:\`** (job 158389107072, "Defender exclusions: C:\;D:\"), so the probes before and after are identical (0.92 s vs 0.91 s for 2000 files, 1.19 s vs 1.15 s for 50 spawns) and the step took 683 s, inside the baseline range. Defender is not the cause on this runner image.

### Experiment 2: xdist (no speedup)

Run 51277806851 installed `pytest-xdist` into the CI venv only and ran `-n auto` (4 workers, `NUMBER_OF_PROCESSORS: 4`). The step took **730 s**, the same as serial (594 - 808 s). Per-test durations inflated several-fold (the slowest rows went from 3-8 s to 5-25 s, almost all `test_library.py` migration tests), and 4307 tests still passed. Four workers sharing one disk's fsync queue do not make fsyncs faster, so parallelism does not help while the cost is fsync. xdist is not worth a ticket on its own.

### Experiment 3: `synchronous=OFF` (the fix, measured)

Run 51282403851 added a throwaway patch at the top of `tests/conftest.py` so every `sqlite3.connect` sets `PRAGMA synchronous=OFF`:

| | pytest | Step |
|---|---|---|
| Windows serial baseline (4 same-commit reruns, median) | 700.7 s | 705.5 s |
| Windows with `synchronous=OFF` | **203.4 s** | **208 s** |
| Linux no-cov, median unpatched | 139.8 - 168.2 s | 171 s |
| Linux no-cov, patched | 137 s | 137 s (inside the unpatched range) |

- **-71%** on Windows (about 8.3 minutes off the 11.8-minute step). One sample, against a 30% spread: a 71% drop is outside the variance, but the exact figure is not.
- The patched Windows step (208 s) is now **1.2x** the Linux no-cov step (171 s): the platform gap is gone.
- On Linux the patch does nothing measurable, which matches the 0.67 ms commit cost there.
- **One test failed under the patch**: `tests/test_discovery.py::TestDiggingHistory::test_wishlisting_and_un_wishlisting_nets_out` (`assert 0 == 1` on `discovery_stats()["wishlisted"]`). It passed in every unpatched run of the same suite. The cause was not investigated (a failing test is data, not something to fix here). Plausible but unproven: the test records events in quick succession and its ordering depends on a timestamp tie that a faster machine now hits; or the patch changed behaviour. This has to be explained before the change ships.

## Not measured

- **The failing test's cause** (above), and whether it is caused by the patch or only exposed by speed.
- **Linux effects of a real (non-patched) change** and the production cost of `synchronous=FULL` on Windows (user-visible latency of library writes, queue saves): a separate question, with a production risk the CI patch does not have. This spike changes tests only.
- **Which tests commit how often.** The fix is measured end to end, not attributed per test; the file table above covers only the 29% of the step above 0.5 s.
- **Tests under 0.5 s** are inferred (69% of the step) not listed, and per-test setup versus call split is known only for the listed rows.
- **Why the Windows CPU scales about 2x on four processes** (and about 1.7x on Linux): both platforms are similar, the probe is 0.1-0.3 s, and it was not explored.
- **The `kamp_daemon`/`kamp_core` import-time probe** (see above, output not checked).
- **Windows with coverage**, `python-windows` runs with coverage disabled in production, so it is not part of this question.
- **Setup cost** (`poetry install` is 5-16 s on Windows, 3-5 s on Linux) and the runner-acquisition queue time (the Windows and macOS jobs sometimes wait minutes to start) are outside the 12-20 minutes and were not studied.
- **Whether the ticket's 20-minute figure** came from a queued or retried run: the largest successful step in 100 runs is 17.4 minutes.
- **Runner-image drift:** every instrumented run used image 20261213.340.1. Other images were not compared.

## Proposed follow-ups

None filed (Jira tickets are not created from the spike).

| Title | What | Expected saving | Estimate |
|---|---|---|---|
| ci(KAMP-NNN): stop fsyncing SQLite in the test suite | Add a test-only setting so test DBs use `synchronous=OFF` (a conftest hook or a `LibraryIndex` test parameter; production keeps FULL). First explain `test_wishlisting_and_un_wishlisting_nets_out`, which failed under the throwaway patch, and keep FULL for any test that asserts durability or crash recovery. Measure again on Windows. | About 8 min per `python-windows` run (700 s to about 205 s measured once); about 0 on Linux. | Side |
| ci(KAMP-NNN): re-measure after the change and set a per-job budget | After the change, pull the history table again and, if the median stays near 4-5 min, say so in `.github/CLAUDE.md` (a regression there is now visible). | 0 min, protects the saving | Single |
| (Not recommended) xdist on Windows | Measured: no speedup while fsync dominates. Revisit only after the follow-up above, when CPU becomes the limit. | 0 min measured | - |
| (Not recommended) Defender exclusions | The runner already excludes `C:\` and `D:\`. | 0 min measured | - |

If the first follow-up does not hold up (the failing test cannot be explained, or tests must keep FULL), the next lever is the cost of building a migrated DB per test: copying a pre-migrated template file instead of running every migration. That was not measured here and is not claimed.

## Raw data

All logs were read on 2026-12-23 and the job logs expire after 90 days, so the tables are kept here.

### Windows, run 51271872823 attempt 1, job 158378354068 (25 rows, `--durations=50 --durations-min=1`; pytest 656.38 s)

```
3.82s call     tests/test_server.py::TestSearchEndpoint::test_search_direction_reverses_real_index_order
3.82s call     tests/test_discovery_builder.py::TestCrateShape::test_a_weight_cannot_pin_the_front_of_the_crate
3.64s call     tests/test_discovery_builder.py::TestOrdering::test_group_order_varies_between_crates
3.49s call     tests/test_harness_electron.py::test_node_accepts_the_handoff_python_writes
3.45s call     tests/test_library.py::TestDownloadOverrides::test_ambiguous_artist_track_number_is_dropped
3.44s call     tests/test_harness_daemon.py::test_stand_in_with_the_guard_is_accepted
2.93s call     tests/test_library.py::TestLooseSingleAttach::test_no_attach_when_album_artist_blank
2.92s call     tests/test_harness_daemon.py::test_free_port_is_the_default
2.49s call     tests/test_library.py::TestSearch::test_v1_database_migrated_to_current
2.41s call     tests/test_main.py::TestBuildConfigValues::test_reflects_bandcamp_session_presence
2.39s call     tests/test_harness_daemon.py::test_foreign_daemon_answering_401_is_refused
2.12s call     tests/test_harness_daemon.py::test_daemon_without_the_guard_is_refused
2.04s call     tests/test_bandcamp_cookies.py::TestFailClosedCallers::test_login_propagates_storage_error
1.95s call     tests/test_library.py::TestStatsReadFromTrackStats::test_view_falls_back_to_legacy_when_no_stats_row
1.88s call     tests/test_harness_daemon.py::test_log_line_from_another_tree_is_refused
1.79s call     tests/test_pipeline.py::TestKnownBandcampBranch::test_writes_cached_bandcamp_genres_to_files
1.72s call     tests/test_library.py::TestStatsReadFromTrackStats::test_top_tracks_and_album_read_track_stats
1.69s call     tests/test_harness_daemon.py::test_daemon_that_exits_early_reports_its_output
1.28s call     tests/test_deferred_ops.py::TestExecuteOp::test_execute_op_unknown_op_type_raises
1.24s teardown tests/test_harness_api.py::test_log_tail_wait_for_line
1.15s call     tests/test_library.py::TestLooseSingleAttach::test_v42_migration_relinks_preexisting_loose_single
1.08s call     tests/test_library.py::TestLooseSingleAttach::test_prefix_titled_streaming_single_still_matches
1.08s call     tests/test_library.py::TestLooseSingleAttach::test_v43_migration_restamps_attached_but_unstamped_single
1.06s call     tests/test_library.py::TestPendingIngest::test_add_get_clear_roundtrip
1.02s call     tests/test_mb_lookup_endpoint.py::TestGetAlbumMusicBrainz::test_stored_release_id_pinned_first_and_current
(25 durations < 1s hidden.)
```

### Linux, run 51271872823, job 158378354176 (cf690863)

With coverage (4 rows, pytest 176.00 s):

```
1.38s call     tests/test_extension_invoker.py::TestSingleInvocationPerTrack::test_track_with_empty_mbid_is_skipped
1.18s call     tests/test_harness_daemon.py::test_stand_in_with_the_guard_is_accepted
1.18s call     tests/test_harness_daemon.py::test_free_port_is_the_default
1.15s teardown tests/test_harness_api.py::test_log_tail_wait_for_line
(46 durations < 1s hidden.)
```

No coverage (3 rows, pytest 139.84 s):

```
1.17s call     tests/test_harness_daemon.py::test_free_port_is_the_default
1.17s call     tests/test_harness_daemon.py::test_stand_in_with_the_guard_is_accepted
1.11s teardown tests/test_harness_api.py::test_log_tail_wait_for_line
(47 durations < 1s hidden.)
```

### Windows, run 51277375929, job 158396388121 (complete listing, `--durations=300 --durations-min=0.5`; pytest 685.86 s; "113 durations < 0.5s hidden")

The `tests/` prefix is dropped to save space.

<details>
<summary>187 rows (198.7 s)</summary>

```
8.55s call test_pipeline.py::TestStageCallback::test_stage_payload_carries_sale_item_id_and_committed_on_success
8.36s setup test_manual_transport_cap.py::test_resuming_a_finished_queue_skips_a_capped_first_track
4.60s call test_library.py::TestLibraryIndex::test_stats_write_to_track_stats_only
3.89s call test_discovery_builder.py::TestCrateShape::test_a_weight_cannot_pin_the_front_of_the_crate
3.82s call test_discovery_builder.py::TestOrdering::test_group_order_varies_between_crates
3.67s call test_pipeline.py::TestStageCallback::test_stage_payload_committed_false_on_quarantine
3.61s call test_library.py::TestLibraryIndex::test_preferred_source_prefers_file_then_available
3.42s call test_harness_daemon.py::test_stand_in_with_the_guard_is_accepted
3.17s call test_harness_electron.py::test_node_accepts_the_handoff_python_writes
2.84s call test_library.py::TestLibraryIndex::test_v45_backfill_guard_skips_partial_schema
2.82s call test_harness_daemon.py::test_free_port_is_the_default
2.70s call test_library.py::TestKamp552DropColumns::test_v51_rebuild_preserves_fk_children
2.69s call test_library.py::TestLibraryIndex::test_v46_collapse_quarantines_ambiguous_bucket
2.39s call test_library_repurchase_heal.py::test_heal_ignores_unusable_tralbum_ids[0]
2.32s call test_harness_daemon.py::test_foreign_daemon_answering_401_is_refused
2.26s teardown test_manual_transport_cap.py::test_previous_does_not_restart_a_capped_current_track
2.21s call test_harness_daemon.py::test_daemon_without_the_guard_is_refused
2.06s setup test_manual_transport_cap.py::test_play_playlist_never_starts_a_capped_track
2.01s call test_bandcamp_cookies.py::TestFailClosedCallers::test_login_propagates_storage_error
1.82s call test_library_repurchase_heal.py::test_heal_skips_tracks_with_no_positional_counterpart
1.75s call test_harness_daemon.py::test_log_line_from_another_tree_is_refused
1.72s call test_library.py::TestHealForkedAlbums::test_canonical_rename_collision_does_not_brick_db
1.68s call test_harness_daemon.py::test_daemon_that_exits_early_reports_its_output
1.67s call test_library.py::TestKamp552DropColumns::test_v51_rebuild_repairs_dangling_album_id
1.54s call test_diagnostics.py::test_write_sample_creates_the_output_directory
1.48s call test_library.py::TestLibraryIndex::test_upsert_maintains_children_without_resetting_stats
1.39s call test_pipeline.py::TestKnownBandcampBranch::test_writes_known_metadata_and_provenance_without_musicbrainz
1.19s teardown test_harness_api.py::test_log_tail_wait_for_line
1.13s call test_library.py::TestLibraryIndex::test_v46_collapse_derives_missing_source_and_dedupes_deferred_op
1.12s call test_library.py::TestHealForkedAlbums::test_heal_is_idempotent
1.06s call test_mb_lookup_endpoint.py::TestGetAlbumMusicBrainz::test_stored_release_id_pinned_first_and_current
1.06s call test_library.py::TestLooseSingleAttach::test_v43_migration_restamps_attached_but_unstamped_single
1.05s setup test_manual_transport_cap.py::test_previous_does_not_restart_a_capped_current_track
1.04s teardown test_manual_transport_cap.py::test_resuming_a_finished_queue_skips_a_capped_first_track
1.04s call test_library.py::TestLooseSingleAttach::test_v42_migration_relinks_preexisting_loose_single
1.03s call test_library.py::TestTopArtists::test_v36_migration_backfills_play_time
1.00s call test_library.py::TestMagicPlaylistReactivity::test_upsert_many_fires_on_fields_changed
1.00s call test_library.py::TestFavorite::test_migration_v3_to_v4_adds_favorite_column
0.99s call test_library.py::TestLibraryIndex::test_v46_collapse_merges_siblings_and_repoints
0.97s call test_library.py::TestSearch::test_v1_database_migrated_to_current
0.97s call test_library.py::TestLibraryIndex::test_sources_for_track_ids_batches_preferred_first
0.97s call test_library.py::TestMigrationV12ToV13::test_migration_leaves_row_when_dpapi_fails
0.97s call test_library.py::TestSearch::test_v2_database_migrated_to_v3
0.94s call test_library.py::TestMigrationV25::test_migration_adds_is_available_column
0.94s call test_library.py::TestRemoteTrackSchema::test_migration_v20_adds_stream_columns
0.94s call test_tag_edit.py::TestPatchTrackArtistEndpoint::test_returns_500_and_keeps_db_when_file_write_fails
0.94s call test_library.py::TestMigrationV12ToV13::test_migration_wraps_plaintext_row_with_dpapi
0.94s call test_discovery_builder.py::TestVarietyAcrossSessions::test_ten_consecutive_crates_are_full_and_share_no_records
0.94s call test_library.py::TestMigrationV11ToV12::test_migration_leaves_db_intact_when_no_keyring
0.93s call test_library.py::TestMigrationV27::test_migration_adds_duration_column
0.92s call test_library.py::TestRecordPlayed::test_migration_v4_to_v5_adds_play_count_column
0.91s call test_library.py::TestKamp552DropColumns::test_streaming_resync_preserves_user_edited_metadata
0.91s call test_library.py::TestMigrationV16ToV17::test_migration_existing_rows_get_empty_defaults
0.91s call test_tag_edit.py::TestPatchTrackTagsEndpoint::test_second_edit_while_locked_coalesces_row
0.91s call test_library.py::TestMigrationV11ToV12::test_migration_moves_credentials_to_keychain
0.91s call test_library.py::TestAlbumFavorite::test_migration_v13_to_current_absorbs_album_favorites
0.90s call test_library.py::TestMigrationV24::test_migration_absorbs_album_favorites
0.90s call test_library.py::TestMtimeReindex::test_migration_v5_to_v6_adds_file_mtime_column
0.89s call test_library.py::TestLibraryIndex::test_remove_track_deletes_sourceless_track
0.89s call test_library.py::TestHealForkedAlbums::test_whitespace_fork_with_sale_item_id_collapses
0.89s call test_library.py::TestMigrationV26::test_migration_defaults_existing_rows_to_zero
0.89s call test_library.py::TestBandcampCollection::test_migration_v19_imports_state_file
0.88s call test_library.py::TestMigrationV25::test_migration_defaults_existing_rows_to_available
0.88s call test_library.py::TestMigrationV12ToV13::test_migration_skips_already_wrapped_rows
0.88s call test_library.py::TestMigrationV24::test_migration_links_sale_item_id
0.87s call test_library.py::TestLibraryIndex::test_remove_track_keeps_track_with_surviving_stream
0.85s call test_library.py::TestMigrationV16ToV17::test_migration_nulls_file_mtime_for_rescan
0.85s call test_pipeline.py::TestKnownBandcampBranch::test_disabled_bandcamp_genres_not_written_to_files
0.85s call test_library.py::TestLibraryIndex::test_v47_heals_collapse_art
0.85s call test_library.py::TestMigrationV24::test_migration_creates_albums_table
0.85s call test_library.py::TestMigrationV26::test_migration_adds_num_streamable_tracks_column
0.85s call test_library.py::TestLibraryIndex::test_collapse_heal_works_without_preexisting_view
0.84s call test_library.py::TestRemoteTrackSchema::test_migration_v21_renames_remote_source_to_bandcamp
0.84s call test_library.py::TestMigrationV16ToV17::test_migration_bumps_schema_version_to_17
0.84s call test_library.py::TestMigrationV22::test_migration_normalises_bandcamp_single_slash
0.84s call test_library.py::TestMagicPlaylists::test_migration_v33_creates_magic_criteria_table
0.84s call test_library.py::TestSessionManagement::test_migration_v8_to_v9_nulls_flac_ogg_mtimes
0.84s call test_library.py::TestMigrationV24::test_migration_collapses_case_variant_duplicates
0.84s call test_library.py::TestMigrationV16ToV17::test_migration_adds_label_column
0.84s call test_library.py::TestMigrationV27::test_migration_defaults_existing_rows_to_zero
0.83s call test_library.py::TestPlaylists::test_migration_v29_replaces_file_path_with_track_id
0.83s call test_library.py::TestBandcampCollection::test_migration_v41_backfills_album_provenance_to_tracks
0.83s call test_library.py::TestMigrationV16ToV17::test_migration_adds_genre_column
0.82s call test_library.py::TestMigrationV23::test_migration_creates_download_queue_table
0.82s call test_library.py::TestBandcampCollection::test_migration_v19_skips_missing_state_file
0.81s call test_library.py::TestSessionManagement::test_migration_v9_to_v10_nulls_missing_album_artist_mtimes
0.81s call test_library.py::TestPlaylists::test_migration_v28_creates_playlist_tables
0.81s call test_library.py::TestPlaylists::test_migration_v30_adds_last_played_at_to_playlists
0.80s call test_library.py::TestLibraryIndex::test_v48_heals_sync_forked_stream_duplicate
0.80s call test_library.py::TestMigrationV28::test_migration_nulls_mtime_for_zero_duration_local_tracks
0.79s call test_library.py::TestMigrationV38::test_migration_nulls_mtime_for_local_year_only_tracks
0.79s call test_discovery_api.py::TestServerWiring::test_purchase_notification_broadcasts_the_album_not_just_an_id
0.79s call test_library_wishlist.py::test_upsert_drops_rows_with_no_id_and_tolerates_an_empty_page
0.79s call test_library.py::TestLibraryIndex::test_v45_backfill_populates_children
0.79s call test_server.py::TestConfigEndpoints::test_patch_config_coerces_int_values_in_state
0.78s setup test_manual_transport_cap.py::test_play_by_id_refuses_a_capped_track
0.77s call test_server.py::TestQueueEndpoint::test_returns_tracks_with_position
0.77s call test_library.py::TestPlaylists::test_migration_v31_creates_playlists_fts
0.75s setup test_manual_transport_cap.py::test_play_files_start_index_addresses_the_list_as_sent
0.75s call test_library.py::TestLibraryIndex::test_sources_for_track_ids_empty
0.73s setup test_server.py::TestMagicPlaylistEndpoints::test_put_criteria_not_magic_returns_400
0.73s call test_server.py::TestGenreBackfillEndpoints::test_progress_snapshot
0.73s call test_library.py::TestLibraryIndex::test_v49_drops_legacy_columns_and_derives_from_children
0.72s setup test_server.py::TestPlaylistEndpoints::test_add_album_tracks
0.70s call test_discovery_builder.py::TestOrdering::test_ordering_is_deterministic_for_a_given_seed
0.70s call test_server.py::TestAlbumUrlField::test_album_url_empty_string_by_default
0.69s setup test_server.py::TestBandcampSyncAll::test_sync_all_returns_503_when_no_trigger_configured
0.69s setup test_server.py::TestPlaylistEndpoints::test_record_playlist_played_endpoint_404
0.69s setup test_server.py::TestFetchAlbumGenresEndpoint::test_503_when_fetch_fn_not_wired
0.68s call test_library.py::TestHealForkedAlbums::test_two_rows_sharing_sale_item_id_collapse
0.68s call test_server.py::TestSearchEndpoint::test_returns_matching_tracks_and_albums
0.68s call test_mb_lookup_endpoint.py::TestPatchAlbumMetaMbReleaseId::test_returns_400_when_only_mb_release_id_absent_alongside_other_nones
0.68s call test_library.py::TestMigrationV38::test_migration_renames_year_to_release_date_in_tracks
0.67s call test_server.py::TestScanProgressEndpoint::test_progress_resets_to_idle_after_scan
0.67s call test_library_conn_lifecycle.py::test_index_is_collectable_after_close
0.67s call test_library_wishlist.py::test_upsert_defaults_missing_metadata_rather_than_raising
0.67s call test_server.py::TestBandcampStatus::test_disconnect_returns_503_when_no_callback
0.67s call test_server.py::TestBandcampRemoveDownload::test_returns_422_when_no_session_for_materialization
0.67s setup test_server.py::TestMagicPlaylistReactivity::test_field_index_rebuilt_after_create_magic_playlist
0.66s call test_pipeline.py::TestKnownBandcampReleaseDate::test_full_date_survives_ingest_and_rescan
0.66s call test_notifications.py::TestSyncerErrorCallback::test_error_callback_called_on_sync_failure
0.66s call test_daemon_core.py::TestWait::test_returns_after_shutdown
0.66s call test_server.py::TestPlayerWebSocket::test_websocket_sends_initial_state
0.66s setup test_server.py::TestAlbumQueueEndpoints::test_insert_album_calls_queue_method
0.66s setup test_server.py::TestPlayerControlEndpoints::test_resume
0.66s call test_harness_daemon.py::test_wrong_tree_is_refused_before_any_spawn
0.65s setup test_server.py::TestUiStateEndpoints::test_set_active_view_invalid_returns_422
0.65s call test_server.py::TestDualAcceptId::test_favorite_by_id
0.65s call test_server.py::TestSearchEndpoint::test_search_returns_playlists_containing_matched_tracks
0.64s call test_server.py::TestPatchAlbumDisplayEndpoint::test_returns_updated_album
0.64s call test_server.py::TestAlbumsEndpoint::test_album_includes_art_version
0.64s setup test_server.py::TestBandcampProxyEndpoints::test_proxy_fetch_rejects_non_bandcamp_urls[http://bandcamp.com/api]
0.64s call test_server.py::TestSetLibraryPathEndpoint::test_nonexistent_path_returns_422
0.64s call test_server.py::TestBandcampSessionCookiesMainToken::test_forbidden_even_when_no_session_callback
0.64s call test_server.py::TestDownloadQueueEndpoints::test_downloads_reports_a_rate_limit_pause
0.63s call test_daemon_core.py::TestWait::test_removes_pidfile_on_exit
0.63s call test_library.py::TestHealForkedAlbums::test_string_only_fork_without_id_left_untouched
0.63s setup test_server.py::TestQueueMutationEndpoints::test_remove_from_queue_calls_remove_at_with_indices
0.62s setup test_server.py::TestBandcampProxyEndpoints::test_proxy_fetch_allows_bandcamp_urls[https://music.acampbellpayne.com/album/trails-stations]
0.62s call test_server.py::TestFinishedQueue::test_inserting_into_an_empty_queue_plays_it
0.62s call test_daemon_core.py::TestShutdown::test_sets_done_event
0.62s setup test_server.py::TestMergeGenres::test_list_genre_merges
0.62s call test_album_rename.py::TestPatchAlbumTagsEndpoint::test_empty_artist_dir_removed_after_artist_rename
0.61s call test_server.py::TestArbitratedTransport::test_leaving_the_crate_hands_the_keys_back_to_the_queue
0.61s call test_server.py::TestAlbumArtEndpoint::test_returns_404_when_extract_returns_none
0.61s call test_pipeline.py::TestKnownBandcampBranch::test_writes_cached_bandcamp_genres_to_files
0.61s call test_daemon_core.py::TestStop::test_state_becomes_paused
0.61s call test_daemon_core.py::TestStart::test_exposes_watcher_after_start
0.61s call test_daemon_core.py::TestStart::test_starts_watcher_and_syncer
0.61s call test_daemon_core.py::TestStart::test_writes_pidfile
0.60s call test_daemon_core.py::TestStop::test_pauses_watcher_and_syncer
0.60s call test_daemon_core.py::TestResume::test_resumes_watcher_and_syncer
0.60s call test_server.py::TestApplyLocalAlbumArt::test_happy_path_returns_album_out
0.59s call test_daemon_core.py::TestStart::test_state_becomes_running
0.59s call test_server.py::TestPrevRestartsOrSteps::test_repeat_single_always_restarts[30.0]
0.59s call test_server.py::TestItunesArtSearchEndpoint::test_returns_candidates_from_itunes
0.58s call test_server.py::TestPatchAlbumMetaEndpoint::test_patch_genre_writes_tag_and_returns_updated_tracks
0.58s setup test_queue_state.py::TestRestoreResolves::test_single_track_fallback_also_resolves
0.58s call test_library.py::TestLibraryIndex::test_v45_backfill_is_idempotent
0.58s call test_server.py::TestResolvePlaybackRemote::test_buffering_true_after_remote_play_cleared_by_play_state_change
0.58s call test_daemon_core.py::TestStart::test_exposes_syncer_after_start
0.57s call test_album_rename.py::TestPatchAlbumTagsEndpoint::test_returns_409_on_collision_without_overwrite
0.57s call test_daemon_core.py::TestShutdown::test_stops_watcher_and_syncer
0.56s call test_daemon_core.py::TestShutdown::test_state_becomes_stopped
0.55s call test_pipeline.py::TestKnownBandcampReleaseDate::test_single_gets_full_date
0.56s setup test_server.py::TestArtEndpointRemoteAlbums::test_windows_backslash_uri_serves_art
0.56s call test_daemon_core.py::TestResume::test_state_becomes_running_again
0.55s call test_server.py::TestAuthToken::test_request_with_correct_token_succeeds
0.55s call test_album_rename.py::TestPatchAlbumTagsEndpoint::test_rename_album_moves_all_files
0.55s call test_library_repurchase_heal.py::test_heal_collapses_a_repurchased_release
0.54s call test_harness_site.py::test_network_control_without_the_harness_is_not_blocked
0.54s call test_library_wishlist.py::test_upsert_then_read_back_album_ids
0.53s call test_pipeline.py::TestKnownBandcampBranch::test_nameless_single_gets_album_name_and_provenance
0.52s call test_library.py::TestLibraryIndex::test_v50_reunites_case_variant_artist_split
0.52s call test_library.py::TestLibraryIndex::test_v50_uses_most_albums_when_no_band_name_column
0.52s call test_library_conn_lifecycle.py::test_thread_conn_retired_when_thread_exits
0.52s call test_harness_media.py::test_slow_server_expires_urls_past_ttl
0.51s call test_harness_media.py::test_slow_server_honours_range_requests
0.51s call test_harness_media.py::test_slow_server_injects_latency_and_serves_bytes
0.51s call test_library.py::TestLibraryIndex::test_v49_rolls_back_and_keeps_version_when_a_drop_fails
0.51s call test_harness_daemon.py::test_production_seed_needs_opt_in
0.50s call test_harness_media.py::test_slow_server_control_without_latency_is_fast
0.50s call test_harness_media.py::test_slow_server_404s_under_missing
0.50s call test_harness_isolation.py::test_occupied_port_is_refused
0.50s call test_watcher.py::TestDuplicateRunPrevention::test_claim_callback_cancels_pending_dir_timer
0.50s call test_harness_isolation.py::test_port_in_use_tracks_a_bound_socket
0.50s call test_watcher.py::TestDuplicateRunPrevention::test_claim_callback_blocks_in_flight_scheduling
```

</details>

The other run logs (attempts 2 to 4, the Defender, xdist and `synchronous=OFF` runs) were read from CI on 2026-12-23. Their figures above come from those logs; the full tables are not repeated.
