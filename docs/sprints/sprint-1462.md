# Sprint 1462 "Library Curation 1: Fix the files": factory report

**Status: interim (2026-12-23).** KAMP-854 (beets comparison) was still being finished when this was committed, and #943 (Re-check preview lock fix, merged after this was drafted) is not listed below. The final recap replaces this file when the sprint closes.

**Merged (10 PRs, 7 issues):**
- KAMP-798 (Side) #933: tag-read failures never become blank tracks.
- KAMP-789 (Side) #934: tag writers never create files; `_upsert_many` begins IMMEDIATE.
- KAMP-834 (2xLP) #935: tag-compare harness with an offline MusicBrainz stand-in.
- KAMP-835 (LP) #936: pure album normalizer.
- KAMP-836 (2xLP) #937: local repair on import, before MusicBrainz (MB behaviour unchanged).
- KAMP-853 (Side, added by you, ranked first) #938: Windows CI test step 701 s -> ~237 s (job 13m12s -> ~4m53s). Production sync mode unchanged.
- KAMP-837 (2xLP) #939: disc numbers, per-disc totals, original date, folder discs, (Disc N) titles, mover collision rule.
- KAMP-838 (2xLP) #940 scanner fix (ghost album, NOT NULL crash found by review) + #941 Re-check (CLI, API, album-page pill and modal; local-only).

**Parked:** KAMP-854 (beets comparison, 2xLP): draft PR #942; waiting on your beets venv install (commands in the Jira comment 13108). Jira status moved to Parked.

**For you to check (visual / on your machine):**
- #941: "Re-check tags" pill (edit mode, local albums) and the preview/result modal: look, wording, readability on a 30-track album; draft refusal wording ("Tracks disagree on album", "Looks like more than one album", etc.).
- #941: run `kamp recheck --all` (preview only) on your own library; apply on ONE album from the page; confirm one album card, one "Library change detected" in daemon.log, no repeating rescans.
- #937/#939/#941: copy a few harness-repaired albums (one with missing numbers, a two-disc album, a compilation) into a Symfonium test folder: one album each, discs in order.
- #939: drop a copy of a two-disc album with Disc 1/Disc 2 subfolders into your watch folder.
- Beets: run the install, then `pytest -m harness` for #942; later the online fill under your own `--user-agent`.
- Ack needed: KAMP-838 cut the MusicBrainz step from Re-check (moves to KAMP-842).
- Windows machine checks listed in the sprint 1457 report still stand.

**Your decisions on record:** MB disc count wins when matcher+gate applied; same song overwrites, different song gets (2); strip (Disc N) in titles (Jira 13105). STILL OPEN (KAMP-836 comment 13100): overwrite on a clear match with differing names? fill blanks when the match is unclear? releases with no track lengths? (Your "MusicBrainz wins if confident" is a hint but 'confident' is not yet defined.)

**Follow-ups (no tickets created except KAMP-853/854/855 at your request):**
- KAMP-855 (filed, backlog): sandbox-macos runner never acquired (15-min silent wait, blocked #933-#941; main CI red on every merge for this); plus the test_harness_process macOS PermissionError flake.
- Flake: test_two_writers_upserting_one_new_uri_leave_one_track ('no such table: tracks_with_stats' init race), once on #939's CI; passed on rerun.
- 109 - Clandestino got one year despite duplicate_track_numbers (question in #937); album 087 crashes on an empty MB query (also on main).
- Recording MBID frame mismatch (F9): fixing it populates mb_recording_id for every imported MP3 and switches on move-reconcile; needs the reconcile fix first.
- VA per-track artists / compilation flag on MB writes; title-only matching; repair of discs forced to 1 for albums MB skips (needs by-MBID lookup = MB policy); album-artist splits across folders not merged by Re-check; mover names numberless tracks '00 - Title' (Re-check cannot restore those numbers).
- Harness: histogram/transform leftovers; sprint 1457 follow-ups (test-only sync mode DONE as KAMP-853).
- Sprint 1462 end date (2026-12-30) was chosen by me; KAMP-803 epic still To Do.

**Sides:** planned about 16 (+Side 853, +LP 854); done ~17 (798 1, 789 1, 834 4, 835 2, 836 4, 853 1, 837 4, 838 5 incl. scanner fix) with 854 ~half built.

**Models:** opus for 834-838 plans/reviews/builds and 854; sonnet for 798/789 and 853 build/review and CI/CodeQL fixes. Usage readable throughout; peaked 89% (paused once 09:1x-09:5x), ended 1%.
