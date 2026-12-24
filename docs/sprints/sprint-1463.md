# Sprint 1463 "Library Curation 2: Trust and the dialog": recap

Run as a factory (foreman and crew). Goal: replace the binary "trusted file" rule with a per-album evidence model that fixes, fixes-and-flags, or holds each album; add "Use all local / Use all MusicBrainz" and the missing fields to the MusicBrainz dialog.

## Merged

| Issue | Estimate | PR | What |
|---|---|---|---|
| KAMP-76 | n/a | #946 | Release selection: pick the MusicBrainz edition by track layout and lengths. |
| KAMP-840 | n/a | #947 | Record where each tag came from (`tag_source`). |
| KAMP-839 | n/a | #948 | Per-album evidence model: fix, fix-and-flag, or hold, with reason codes. |
| KAMP-841 | n/a | #949 | Flagged albums are stored by their tracks, not their names (schema v68, undo restores tag values). |
| KAMP-855 (slice) | n/a | #950 | `sandbox-macos` is skipped on PRs that cannot affect it (docs, project files, markdown outside scripts and tests). The ticket stays open for its other bullets. |
| KAMP-843 | n/a | #952 | The MusicBrainz dialog's shared comparison components, with a contrast test. |
| KAMP-856 | LP | #953 | MusicBrainz request counting in the tag-compare harness, and two small cuts. About 17 requests per looked-up album, not 46; the cuts save nothing measurable on the fixture. |
| KAMP-844 | 2xLP | #954 | Bulk choice (All local / Mixed / All MusicBrainz), differences-only, and more fields in the MusicBrainz dialog; every key stops at the dialog. |

## Parked

- **KAMP-842** (pipeline decides by evidence): the plan review found blockers (compilations and "feat." tracks, no MusicBrainz-free Re-check writer, a hold with an unreadable file, the preview cache). Needs splitting into tickets.
- **KAMP-858** (define "confident"): about 24 albums can be judged at release-group level, so an offline gate is near-vacuous; needs the online cache refill first. `1 - evidence` is already a weighted distance.
- **KAMP-857** (write MBIDs, date, disc total on a confident match): depends on 858 and 842.
- KAMP-854 (beets comparison) stays Parked from the previous sprint.

## For you to check

- KAMP-843 dialog list: the brighter reason-chip text, the new keyboard ring on the segmented toggle.
- KAMP-844: the wider dialog and bulk bars; the loud-row accent and "Disc differs" flag in each palette; keyboard rings and no ring after a mouse click; tooltips; Space, arrows, Q, C and `?` do not reach the app while the dialog is open.
- The sprint 1462 visual checks in `sprint-1462.md` are still open.
- The first launch on your real library after the v67 and v68 migrations makes one backup.
- Optional: drop two or three albums in the watch folder and confirm they import tagged as before (KAMP-856).

## Open decisions

- KAMP-844 product questions: P1 (the library does not store original date, totals or release group, so the local side reads "not stored"; `read_album_tags` could supply real values) and P2 (Apply writes MusicBrainz IDs even after "All local").
- Wording of the internal reason codes from KAMP-839 ("Some files could not be read", "Matched by album name only", "Kept your edits").
- Whether Re-check should refuse to overwrite `user` fields.
- KAMP-836's three open policy questions.
- KAMP-842: the split into tickets. KAMP-858: whether the existing evidence-based confidence is enough, and edition versus release group.

## Follow-ups (nothing filed)

- A cross-process 1 request/second MusicBrainz limiter; no outer retry after musicbrainzngs exhausts its own (a persistent 503 costs up to 32 requests); a persistent request cache; fewer per-track searches (after 842).
- Review store: record file paths for undo, cross-process review notifications, size in `files_changed`, route the KAMP-523 heal's backup through `_backup_db`.
- MP3 recording-id frame mismatch (`Recording Id` written, `Track Id` read).
- Lift `textDim` and text-on-accent contrast in the failing palettes (a shrink-only list in `contrast.test.ts`).
- `kamp76_release_choice --controls` "main" expectations are stale since KAMP-76.

## Steps for you

- The online cache refill (stop the real daemon first; about 530 requests, about ten minutes, under your own identity) so KAMP-76 and KAMP-839 constants can be calibrated and the KAMP-856 numbers completed.
- Confirm the first docs-only PR to `main` shows `sandbox-macos` skipped and mergeable: the ruleset's acceptance of a skipped required check is not yet proven (rollback is reverting the `if:` in the workflow).
- KAMP-855 is still open for its other bullets. KAMP-803 epic is still To Do.

## Process notes

- `sandbox-macos` capacity failures: PR #949 needed six attempts and PR #954 needed eight; none of the failed attempts ran a test. KAMP-855 remains the fix.
- A harness driver that clicks with real mouse events must wait for the app's splash screen to clear (about 1.5 s after the daemon connects); a plain `el.click()` goes through it.
- Models: opus for the 839, 841, 843, 844, 856 and 858 plans, reviews and builds; sonnet for small items.
