# Sprint 1462 "Library Curation 1: Fix the files": recap

Run as a factory (foreman and crew). Final recap; it replaces the interim one.

## Merged

| Issue | Estimate | PR | What |
|---|---|---|---|
| KAMP-798 | Side | #933 | Tag-read failures never become blank tracks. |
| KAMP-789 | Side | #934 | Tag writers never create files; `_upsert_many` begins IMMEDIATE. |
| KAMP-834 | 2xLP | #935 | Tag-compare harness with an offline MusicBrainz stand-in. |
| KAMP-835 | LP | #936 | Pure album normalizer. |
| KAMP-836 | 2xLP | #937 | Local repair on import, before MusicBrainz (MusicBrainz behaviour unchanged). |
| KAMP-853 | Side | #938 | Windows CI test step 701 s to about 237 s (job 13m12s to about 4m53s). Production sync mode unchanged. |
| KAMP-837 | 2xLP | #939 | Disc numbers, per-disc totals, original date, folder discs, "(Disc N)" titles, mover collision rule. |
| KAMP-838 | 2xLP | #940, #941 | Scanner fix (ghost album, NOT NULL crash) and Re-check (CLI, API, album-page pill and modal; local-only). |
| KAMP-838 (fix) | n/a | #943 | Re-check previews run side by side: preview no longer takes the apply lock. |
| KAMP-803 (docs) | n/a | #944 | Sprint recaps live in `docs/sprints`. |
| KAMP-854 | LP | #942 | Beets comparison in the tag-compare harness (see below). |

## Beets comparison (KAMP-854)

Real beets 2.15.0, in an isolated venv, behind the harness cache server. n = 105 of 132 albums that beets decided on its own, with Kamp on the same albums. 15 albums failed upstream (MusicBrainz 503) and 12 were never reached; they are excluded and listed in the PR. Albums were reached in folder order, so the subset may be biased.

- Release ID agrees with the reference: beets 52, Kamp 8.
- Original date: beets 59, Kamp 16. Disc total: beets 75, Kamp 18.
- Strong matches: beets picked the reference edition in 49 of 76 (64%).
- Below strong, the top candidate was the reference in 14 of 26.
- The runner-up gap does not separate right from wrong.
- Not measured: releases of 3 tracks or fewer; releases without track lengths.
- Kamp makes about 46 MusicBrainz requests per album, beets about 6.

Tickets from it: KAMP-856 (speed up the tagging pipeline), KAMP-857 (write release and recording IDs, date, disc total on a confident match), KAMP-858 (define "confident"), KAMP-859 (harness follow-ups).

## For you to check

- Re-check pill and modal (edit mode, local albums): look, wording, readability on a 30-track album; refusal wording.
- `kamp recheck --all` (preview only) on your library; apply on one album; one album card, one "Library change detected", no repeating rescans.
- Copy a few repaired albums (missing numbers, two discs, a compilation) into a Symfonium test folder.
- Drop a two-disc album with Disc 1 and Disc 2 subfolders into the watch folder.
- Re-check cut its MusicBrainz step (moves to KAMP-842).

## Open decisions

Recorded: MusicBrainz wins if confident; same song overwrites, a different song gets a suffix; strip "(Disc N)" from titles. Still open (KAMP-836 comment): overwrite on a clear match with differing names; fill blanks when the match is unclear; releases with no track lengths. KAMP-858 defines "confident".

## Follow-ups

- KAMP-855: the `sandbox-macos` runner is often never acquired, so main CI is red after most merges. Also a macOS `test_harness_process` PermissionError flake.
- Flake: `test_two_writers_upserting_one_new_uri_leave_one_track` ("no such table: tracks_with_stats" init race), once on #939.
- "109 - Clandestino" got one year despite duplicate track numbers; album 087 crashes on an empty MusicBrainz query (also on main).
- Recording MBID frame mismatch: fixing it fills `mb_recording_id` for every imported MP3 and switches on move-reconcile; needs the reconcile fix first.
- Compilation artists and the compilation flag on MusicBrainz writes; title-only matching; discs forced to 1 for albums MusicBrainz skips; album-artist splits across folders; numberless tracks are named "00 - Title" and Re-check cannot restore those numbers.
- KAMP-803 epic is still To Do.

## Process notes

- A dev daemon runs code from whichever checkout started it. Test a fix by running the fixed daemon from its worktree and the normal UI from the main checkout.
- Models: opus for 834 to 838 and 854 plans, reviews and builds; sonnet for 798, 789, 853 and CI fixes.
