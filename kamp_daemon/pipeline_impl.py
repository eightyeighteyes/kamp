"""Orchestrate the ingest pipeline: extract → tag → artwork → move.

Extension wrappers (KampMusicBrainzTagger, KampCoverArtArchive) are invoked
in-process here rather than via invoke_extension() because the outer
pipeline.py subprocess is already the isolation boundary and return values
need to flow directly back to the host.
"""

from __future__ import annotations

import dataclasses
import json
import logging
import shutil
from collections.abc import Callable
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from kamp_core.library import DownloadOverrides, LibraryIndex, PendingIngest

from kamp_core.album_normalizer import (
    assess_album,
    copy_key,
    effective_release_date,
    patches_for_import,
)
from kamp_core.tag_provenance import TagSource, from_patch_field
from kamp_core.tag_reader import read_album_tags
from kamp_core.tag_writer import apply_patches_to_files

from .artwork import ArtworkError, _detect_mime, _embed, find_local_artwork
from .config import Config
from .ext.builtin.coverart import KampCoverArtArchive
from .ext.builtin.musicbrainz import KampMusicBrainzTagger
from .ext.context import KampGround, PlaybackSnapshot
from .ext.types import ArtworkQuery, ArtworkResult, TrackMetadata
from .extractor import ExtractionError, extract, find_audio_files
from .mover import MoveError, move_to_library
from .tagger import (
    TaggingError,
    is_tagged,
    read_release_mbids,
    read_track_metadata_from_file,
    write_sale_item_id,
    write_tags_from_track_metadata,
)

logger = logging.getLogger(__name__)

# Marker embedded in a watch folder item's name to inject a failure at a specific
# pipeline stage.  Used exclusively by `kamp test-notify` so the full
# IPC notification path (pipeline_impl → stage_q → notification_callback) can
# be exercised without a real audio file or network access.
_TEST_INJECT = {
    "extraction": "__test_extraction_error",
    "tagging": "__test_tagging_error",
    "artwork": "__test_artwork_error",
    "move": "__test_move_error",
}

# Sentinel prefix must match pipeline.py — imported lazily to avoid a circular
# dependency; duplicated as a string literal here so pipeline_impl stays usable
# standalone (e.g. in tests that call run() directly).
_NOTIFY_SENTINEL = "__notify__:"


#: KAMP-840: what wrote each field of each watch-folder file, by source path.
#: The move hands it to the library scan as pending rows at the destination.
TagSources = dict[Path, dict[str, TagSource]]


def _note(sources: TagSources | None, path: Path, fields: dict[str, TagSource]) -> None:
    """Record *fields* for *path*; a later step (MusicBrainz after repair) wins."""
    if sources is not None and fields:
        sources.setdefault(path, {}).update(fields)


def _mb_asserted(track: TrackMetadata, hint: TrackMetadata) -> dict[str, TagSource]:
    """The fields an approved MusicBrainz overwrite writes into a file.

    Mirrors ``write_tags_from_track_metadata``: the names, a date, number
    or id only when MusicBrainz knows it (a 0 or "" leaves the file's own
    value, which is then not MusicBrainz's).

    KAMP-866: ``artist`` is ``mb`` only when a credit changed the file's
    value (*hint* is the track as dropped). ``mb`` means MusicBrainz changed
    the value; a credit equal to the file's artist, or no credit (the file's
    artist kept), leaves the value as the file delivered it, ``import``,
    like KAMP-840's rule that a no-op edit records nothing. The title note
    stays unconditional, as before: that over-claims on an unmatched track,
    which KAMP-862 fixes by deriving the notes from the written values.
    """
    out: dict[str, TagSource] = {
        "title": "mb",
        "album": "mb",
        "album_artist": "mb",
    }
    if track.artist != hint.artist:
        out["artist"] = "mb"
    if track.release_date:
        out["release_date"] = "mb"
    if track.track_number:
        out["track_number"] = "mb"
    if track.disc_number:
        out["disc_number"] = "mb"
    if track.release_mbid:
        out["mb_release_id"] = "mb"
    if track.mbid:
        out["mb_recording_id"] = "mb"
    return out


def _leave_tag_sources(
    index: "LibraryIndex | None",
    sources: TagSources,
    pairs: list[tuple[Path, Path]],
) -> list[tuple[Path, str]]:
    """Write pending rows at each destination; the (dest, field) pairs written.

    Never raises: provenance is bookkeeping, and an import must not fail
    over it. A row that never lands means the scan records import.
    """
    if index is None:
        return []
    entries = [
        (dest, name, source)
        for src, dest in pairs
        for name, source in sources.get(src, {}).items()
    ]
    try:
        index.add_pending_tag_sources(entries)
    except Exception:
        logger.warning("Recording tag sources failed (non-fatal)", exc_info=True)
        return []
    return [(dest, name) for dest, name, _ in entries]


def _notify(
    notify_callback: Callable[[str], None] | None,
    subtitle: str,
    message: str,
) -> None:
    """Emit a notification payload via notify_callback using the __notify__: sentinel.

    notify_callback receives an already-serialised sentinel string so
    pipeline_impl stays decoupled from how the parent delivers the notification.
    The caller (pipeline_worker) wires it to stage_q.put, same as stage_callback.
    """
    if notify_callback is None:
        return
    payload = json.dumps({"title": "Kamp", "subtitle": subtitle, "message": message})
    notify_callback(f"{_NOTIFY_SENTINEL}{payload}")


def run(
    path: Path,
    config: Config,
    _on_directory: Callable[[Path], None] | None = None,
    stage_callback: Callable[[str, str | None, bool, str], None] | None = None,
    notify_callback: Callable[[str], None] | None = None,
    index_path: Path | None = None,
) -> None:
    """Process a single watch folder item (ZIP or directory) end-to-end.

    On per-step failure the item is moved to <watch-folder>/errors/ so the watcher
    does not trigger on it again.  *stage_callback* (if provided) is called with
    ``(stage, sale_item_id, committed, album)`` — the current stage name
    ("Extracting", "Tagging", etc.), the Bandcamp ``sale_item_id`` for this
    artifact (KAMP-562; ``None`` for non-download drops), whether the item has
    been committed to the library, and a human-readable album label (KAMP-558;
    the extracted directory name, ``""`` before extraction). It is also called
    with an empty stage string in a finally block so the caller can reset its
    display; that terminal call carries the final *committed* value so a
    per-album UI can tell success (rescan coming → hold) from quarantine (no
    rescan → clear now).
    *notify_callback* (if provided) receives __notify__: sentinel strings that
    the parent process routes to rumps.notification().
    """
    logger.info("Pipeline started for %s", path)
    # Both paths must be set before any pipeline run — the caller (Watcher) is
    # only started after the user completes onboarding.
    assert config.paths.watch_folder is not None
    assert config.paths.library is not None
    watch_folder: Path = config.paths.watch_folder
    library: Path = config.paths.library

    # KAMP-523: if the downloader recorded this artifact's Bandcamp identity, we
    # own its metadata and must re-attach it to its streaming origin. Look the
    # handoff up now, on the original artifact path, before extraction mutates
    # it. Best-effort: any failure falls back to the normal MusicBrainz path.
    # index_path is None for a bare directory drop or in unit tests — provenance
    # only applies to downloads recorded by the daemon, which passes the real DB
    # path. Keeping it a parameter (rather than deriving _state_dir() here) keeps
    # the pipeline from ever touching the live DB under test.
    index: "LibraryIndex | None" = None
    provenance: "PendingIngest | None" = None
    overrides: "DownloadOverrides | None" = None
    if index_path is not None:
        try:
            from kamp_core.library import LibraryIndex  # noqa: PLC0415

            index = LibraryIndex(index_path)
            provenance = index.pending_ingest_for_path(str(path))
            if provenance is not None:
                overrides = index.download_overrides_for_sale_item(
                    provenance.sale_item_id
                )
                # When applying Bandcamp labels as genres is disabled, drop the
                # cached labels so they're not stamped onto the downloaded files
                # (the collection-row cache still holds them for a toggle-on).
                if overrides is not None and not config.tagging.bandcamp_genres:
                    overrides.genres = []
        except Exception as exc:  # pragma: no cover - defensive
            logger.warning("Provenance lookup failed (non-fatal): %s", exc)

    # KAMP-562: carry the album identity (and, on the terminal reset, whether the
    # item reached the library) alongside every stage so a per-album UI can show
    # a "processing" badge on the right card. `emit` reads `committed` at call
    # time (Python closure), so the finally-block reset reflects the real outcome.
    sale_item_id: str | None = (
        provenance.sale_item_id if provenance is not None else None
    )
    committed = False
    # KAMP-558: a human-readable album label for the pipeline indicator's
    # tooltip ("Copying {album}…" / "Tagging {album}…"). Empty until extraction
    # gives us the on-disk album folder name; cosmetic only — never a key. `emit`
    # reads it at call time (Python closure) so later stages carry the resolved
    # name while the pre-extraction "Extracting" tooltip stays generic.
    album = ""

    def emit(stage: str) -> None:
        if stage_callback:
            stage_callback(stage, sale_item_id, committed, album)

    try:
        # --- 1. Extract -------------------------------------------------------
        emit("Extracting")
        try:
            if _TEST_INJECT["extraction"] in path.name:
                raise ExtractionError("Injected by test-notify --type extraction")
            directory = extract(path)
        except ExtractionError as exc:
            logger.error("Extraction failed: %s", exc)
            _notify(notify_callback, "Extraction failed", path.name)
            _quarantine(path, watch_folder)
            return

        # KAMP-558: now that extraction succeeded, the on-disk album folder name
        # is the best display label for the indicator tooltip. Subsequent emits
        # (Tagging/Updating artwork/Moving) carry it via the `album` closure var.
        album = directory.name

        # Notify the watcher of the watch folder directory as early as possible so it
        # can cancel any pending debounce timer for this directory.  Without this,
        # extracting a ZIP creates the directory, the watcher schedules it for a
        # second pipeline run, and that run races the first.
        if _on_directory is not None:
            _on_directory(directory)

        audio_files = find_audio_files(directory)
        if not audio_files:
            logger.error("No audio files found in %s", directory)
            _notify(
                notify_callback, "Extraction failed", f"No audio files in {path.name}"
            )
            _quarantine(directory, watch_folder)
            return

        # Build a shared KampGround context for this pipeline invocation.
        # library_tracks is empty because the pipeline acts on watch folder files
        # (not yet in the library); playback snapshot is a default.
        ctx = KampGround(playback=PlaybackSnapshot(), library_tracks=[])
        # KAMP-840: filled by the tag steps, handed to the scan by the move.
        sources: TagSources = {}

        # --- 2. Tag -----------------------------------------------------------
        # Skip the MusicBrainz lookup (and its tag writes) when every file already
        # has an MBID — the most expensive operation in the pipeline.  If even one
        # file is untagged, run the full pass for the whole directory to stay
        # consistent. KAMP-836: neither the skip nor a conflict skips the local
        # repair, which runs first on every non-Bandcamp import.
        emit("Tagging")
        if provenance is not None:
            # KAMP-523: we already own this release's identity and metadata.
            # Keep the file's Bandcamp tags, overlay the user's display edits,
            # stamp the provenance tag, and record an MBID best-effort — never
            # let MusicBrainz rewrite the names (that divergence is the bug).
            # This branch wins over the is_tagged skip below by design, and the
            # local repair never runs on it.
            mbid, rg_mbid, title = _tag_known_bandcamp(
                audio_files, provenance, overrides, ctx, sources=sources
            )
        else:
            try:
                # Before any write, so `kamp test-notify --type tagging`
                # quarantines the item exactly as dropped.
                if _TEST_INJECT["tagging"] in directory.name:
                    raise TaggingError("Injected by test-notify --type tagging")
                all_tagged = all(is_tagged(f) for f in audio_files)
                # MusicBrainz gets the hints as dropped, read BEFORE the local
                # repair: its queries (and so release choice, the rate-limit
                # footprint and the harness's offline cache) stay exactly as
                # they were. Changing what MB is asked is KAMP-76's decision.
                tracks = (
                    []
                    if all_tagged
                    else [read_track_metadata_from_file(f) for f in audio_files]
                )
                _repair_locally(directory, audio_files, sources=sources)
                if not all_tagged:
                    # KAMP-837: place each file on the release by the disc
                    # and track numbers the repair just wrote (a disc from
                    # its "Disc 2" folder, a number from its file name).
                    # MB is never queried by these, so the queries above
                    # are unchanged.
                    tracks = _with_repaired_positions(tracks, audio_files)
                if all_tagged:
                    logger.info(
                        "All files already tagged — skipping MusicBrainz lookup"
                    )
                    mbid, rg_mbid = read_release_mbids(audio_files[0])
                    title = "(already tagged)"
                else:
                    mbid, rg_mbid, title = _tag_with_musicbrainz(
                        ctx, audio_files, tracks, directory, sources=sources
                    )
            except TaggingError as exc:
                # Local repairs already written stay on the quarantined files
                # (KAMP-836 open question 3); the quarantine itself is unchanged.
                logger.error("Tagging failed: %s", exc)
                _notify(notify_callback, "Tagging failed", path.name)
                _quarantine(directory, watch_folder)
                return

        # --- 3. Artwork -------------------------------------------------------
        # Always run: even if art is already embedded, a higher-quality image may
        # be available (e.g. a bundled cover.jpg in the ZIP that beats the art the
        # original files shipped with).
        emit("Updating artwork")
        cover_art_result: tuple[bytes, str] | None = None
        try:
            if _TEST_INJECT["artwork"] in directory.name:
                raise ArtworkError("Injected by test-notify --type artwork")
            elif _TEST_INJECT["move"] not in directory.name:
                # Skip network artwork fetch when testing the move stage so it
                # doesn't raise its own ArtworkError before we reach the move
                # injection point.
                cover_art_result = _fetch_and_embed_via_extension(
                    ctx=ctx,
                    audio_files=audio_files,
                    release_mbid=mbid,
                    release_group_mbid=rg_mbid,
                    directory=directory,
                    min_dimension=config.artwork.min_dimension,
                    max_bytes=config.artwork.max_bytes,
                    save_format=config.artwork.save_format,
                    # KAMP-523: for a Bandcamp download, prefer the artwork we
                    # already have (the cover bundled in the ZIP) and don't reach
                    # out to the MusicBrainz Cover Art Archive.
                    skip_network=provenance is not None,
                )
        except ArtworkError as exc:
            # Artwork failure is non-fatal: log and continue.
            logger.warning("Artwork step failed: %s", exc)
            _notify(notify_callback, "Artwork warning", str(exc)[:120])

        # --- 4. Move ----------------------------------------------------------
        emit("Moving")
        # KAMP-840: rows are left before the first move (the scan the move
        # triggers must find them), and dropped again for files that stayed.
        planned: list[tuple[Path, Path]] = []
        left: list[tuple[Path, str]] = []
        # KAMP-868: a same-song replacement keeps the track's user fields.
        # Never for a KAMP-523 download (guard a): Bandcamp owns its
        # metadata, and the drop replaces exactly as before. Without an
        # index (a bare drop, unit tests) there is nothing to keep.
        # Imported here, like LibraryIndex above: the module reads the DB.
        user_fields: Callable[[Path], frozenset[str]] | None = None
        if provenance is None and index is not None:
            from . import replacement  # noqa: PLC0415

            user_fields = partial(replacement.user_fields_at, index)

        def _on_planned(pairs: list[tuple[Path, Path]]) -> None:
            planned.extend(pairs)
            if user_fields is not None and index is not None:
                # Nothing has moved yet, so an existing destination is a
                # same-song replacement (the mover never plans over anything
                # else).
                replacing = [(s, d) for s, d in pairs if d.exists()]
                if replacing:
                    kept = replacement.keep_user_fields(
                        index,
                        replacing,
                        [s for s, d in pairs if not d.exists()],
                        sources=sources,
                    )
                    for src, fields in kept.items():
                        _note(sources, src, fields)
            left.extend(_leave_tag_sources(index, sources, pairs))

        try:
            if _TEST_INJECT["move"] in directory.name:
                raise MoveError("Injected by test-notify --type move")
            destinations = move_to_library(
                audio_files=audio_files,
                watch_dir=directory,
                library_root=library,
                path_template=config.library.path_template,
                on_planned=_on_planned,
                user_fields=user_fields,
            )
            # KAMP-562: the item is now in the library. A rescan will flip its
            # card to local; the terminal reset emits committed=True so the UI
            # holds the badge until then instead of clearing (and flickering).
            committed = True
        except MoveError as exc:
            stayed = {dest for src, dest in planned if src.exists()}
            if index is not None and stayed:
                try:
                    index.discard_pending_tag_sources(
                        [(d, n) for d, n in left if d in stayed]
                    )
                except Exception:
                    logger.warning("Dropping tag sources failed", exc_info=True)
            logger.error("Move failed: %s", exc)
            _notify(notify_callback, "Move failed", path.name)
            _quarantine(directory, watch_folder)
            return

        logger.info(
            "Pipeline complete: %d file(s) moved to library for release %r",
            len(destinations),
            title,
        )

        # Write cover file after a successful move so the path is the final
        # library location, not the transient watch-folder directory.
        if isinstance(cover_art_result, tuple):
            from .artwork import write_cover_file  # noqa: PLC0415

            cover_bytes, cover_mime = cover_art_result
            write_cover_file(cover_bytes, cover_mime, destinations[0].parent)

    finally:
        # Always clear the stage so the caller's display resets on success,
        # quarantine, or unexpected error. The terminal reset carries the final
        # `committed` value (KAMP-562) so the UI distinguishes success from
        # quarantine. `provenance` is an in-memory local, unaffected by the
        # clear_pending_ingest below, so `sale_item_id` is still valid here.
        emit("")
        # KAMP-523: drop the provenance handoff whether we succeeded or
        # quarantined — it has served its purpose and must never be replayed
        # against a later, unrelated file at the same path.
        if index is not None:
            try:
                if provenance is not None:
                    index.clear_pending_ingest(str(path))
            finally:
                index.close()


def _repair_locally(
    directory: Path, audio_files: list[Path], *, sources: TagSources | None = None
) -> None:
    """Make one watch item's album-level tags agree, in the files (KAMP-836).

    Runs KAMP-835's normaliser over the item and writes its patches field by
    field, before MusicBrainz, so the repair lands even when the lookup is
    skipped (every file carries a release MBID), conflicts, or finds nothing.
    Never raises: a repair that fails must not stop the import, and the
    files are then imported as dropped, as before KAMP-836.

    Loop guard: the normaliser is a fixed point and the writer never rewrites
    a satisfied field, so a second pass over the output writes nothing.

    KAMP-840: each field a file actually got is noted in *sources* as
    ``heuristic``, from the writer's report (not the plan), so a refused or
    satisfied field is not claimed.
    """
    try:
        result = assess_album(read_album_tags(directory, audio_files))
        if result.exempt:
            logger.info("Local repair: skipped (%s)", result.exempt)
            return
        patches = patches_for_import(result, file_count=len(audio_files))
        report = apply_patches_to_files(directory, patches)
    except Exception:
        logger.warning("Local repair failed (non-fatal)", exc_info=True)
        return
    for rel, written in report.results.items():
        names = (from_patch_field(n) for n in written.written)
        _note(sources, directory / rel, {n: "heuristic" for n in names if n})
    codes = sorted(
        {f"{u.code}:{u.field}" if u.field else u.code for u in result.undecidable}
    )
    logger.info(
        "Local repair: %d change(s) to %d file(s)%s%s",
        report.changes,
        report.files_written,
        f"; {len(report.failed)} file(s) skipped" if report.failed else "",
        f"; not guessed: {', '.join(codes)}" if codes else "",
    )


def _with_repaired_positions(
    hints: list[TrackMetadata], audio_files: list[Path]
) -> list[TrackMetadata]:
    """*hints* with the disc and track numbers the files now carry (KAMP-837).

    Artist, title and album stay as dropped: they are the MusicBrainz query.
    """
    out = []
    for hint, path in zip(hints, audio_files):
        now = read_track_metadata_from_file(path)
        out.append(
            dataclasses.replace(
                hint, track_number=now.track_number, disc_number=now.disc_number
            )
        )
    return out


def _tag_with_musicbrainz(
    ctx: KampGround,
    audio_files: list[Path],
    tracks: list[TrackMetadata],
    directory: Path,
    *,
    sources: TagSources | None = None,
) -> tuple[str, str, str]:
    """Look the release up and write it unless it conflicts.

    KAMP-840: an approved overwrite notes its fields as ``mb`` in
    *sources*; a conflict writes nothing, so it notes nothing.

    The conflict gate and "no conflict -> overwrite" are unchanged
    (KAMP-836; MusicBrainz precedence is the user's policy). KAMP-837
    changes only what an approved overwrite writes: each file's own disc,
    its medium's track total and the original date, and nothing for a
    number it doesn't know. Raises ``TaggingError`` (a subclass since
    KAMP-874) when no release is found or MusicBrainz fails. Returns (release MBID, release-group MBID, title for the log).
    """
    tagger = KampMusicBrainzTagger(ctx)
    # KAMP-874: the resolve seam, identical in effect to tag_release; KAMP-862
    # decides from its choice and matches.
    enriched = tagger.resolve(
        tracks,
        copy_keys=[copy_key(f.relative_to(directory).as_posix()) for f in audio_files],
    ).enriched
    if _mb_tags_conflict(tracks, enriched):
        # MB returned different artist/album than the existing file
        # tags — likely a mis-match for a release not yet in the DB.
        # Keep the existing ID3 tags but still use the MB MBID for
        # artwork: the MBID is valid even if the name strings differ.
        # KAMP-589 removed the trust-MB override, so this is always
        # the conflict path.
        first = tracks[0] if tracks else None
        logger.warning(
            "MusicBrainz tags conflict with existing file tags "
            "(existing: %r / %r, MB: %r / %r) — skipping ID3 write",
            first.artist if first else "",
            first.album if first else "",
            # The gate's comparand: the release artist (KAMP-866).
            enriched[0].album_artist if enriched else "",
            enriched[0].album if enriched else "",
        )
        mbid = enriched[0].release_mbid if enriched else ""
        rg_mbid = enriched[0].release_group_mbid if enriched else ""
        return mbid, rg_mbid, first.album if first else directory.name
    # The file count is a track total only for a single-disc drop, and only
    # where neither the release nor the file knows one (an unmatched track).
    multi_disc = any(t.disc_number > 1 for t in enriched)
    fallback = 0 if multi_disc else len(audio_files)
    for audio_file, track, hint in zip(audio_files, enriched, tracks):
        write_tags_from_track_metadata(
            audio_file, track, fallback_total_tracks=fallback
        )
        _note(sources, audio_file, _mb_asserted(track, hint))
    # Use the first enriched track to carry release-level IDs forward.
    mbid = enriched[0].release_mbid if enriched else ""
    rg_mbid = enriched[0].release_group_mbid if enriched else ""
    return mbid, rg_mbid, enriched[0].album if enriched else directory.name


def _effective_release_date(file_date: str, known_date: str) -> str:
    """Pick the release date to write onto a Bandcamp download (KAMP-759).

    Bandcamp's download files carry the year only, while the stream sync stored
    the full date. The bug was that the date changed after download, so the date
    Kamp already knows wins, including a user edit with a different year. There
    is no "edited" flag to tell an edit from a synced value. The file's date is
    kept only when nothing is known, or when it extends the known date (it is
    the same date at a finer precision). The rule itself lives in
    ``kamp_core.album_normalizer.effective_release_date`` (KAMP-836).
    """
    chosen = effective_release_date(file_date, known_date)
    if file_date and file_date != known_date and not known_date.startswith(file_date):
        if chosen == known_date:
            logger.debug(
                "Download release date %r disagrees with known %r; using known",
                file_date,
                known_date,
            )
    return chosen


def _tag_known_bandcamp(
    audio_files: list[Path],
    provenance: "PendingIngest",
    overrides: "DownloadOverrides | None",
    ctx: KampGround,
    *,
    sources: TagSources | None = None,
) -> tuple[str, str, str]:
    """Tag a Bandcamp download from metadata we already own (KAMP-523).

    Keeps each file's Bandcamp-provided tags, overlays the user's display edits
    (renamed album/artist/tracks), stamps the KAMP_SALE_ITEM_ID provenance tag,
    and records a release MBID best-effort. The MusicBrainz name output is never
    applied — that divergence is exactly what forks a downloaded album from its
    streaming origin. Returns (release_mbid, release_group_mbid, title).

    KAMP-840 notes in *sources*: ``mb`` for a found release MBID, and
    ``user`` for a title or artist taken from the stream's display edit.
    The album names and date are not noted: ``overrides`` holds the
    effective value, which is the user's or Bandcamp's, and can't say which
    (import is the safe reading; see the build report's follow-ups).
    """
    tracks = [read_track_metadata_from_file(f) for f in audio_files]

    # Best-effort MBID only: run the tagger but ignore its names, and never let
    # a lookup failure quarantine the download (Bandcamp self-releases are often
    # absent from MusicBrainz).
    mbid, rg_mbid = "", ""
    try:
        enriched = KampMusicBrainzTagger(ctx).tag_release(tracks)
        if enriched:
            mbid = enriched[0].release_mbid
            rg_mbid = enriched[0].release_group_mbid
    except Exception as exc:
        logger.warning("MBID lookup for Bandcamp download failed (non-fatal): %s", exc)

    total = len(audio_files)
    for audio_file, track in zip(audio_files, tracks):
        # A standalone single ships with no track number (track_number == 0),
        # but KAMP-526 numbers the streaming single as track 1. Align them so the
        # scanner's favorite/play-count inheritance and the title override below —
        # all keyed on (album_id, track_number, disc_number) — actually match.
        if total == 1 and track.track_number == 0:
            track.track_number = 1
        if overrides is not None:
            if overrides.album_artist:
                track.album_artist = overrides.album_artist
            if overrides.album:
                track.album = overrides.album
            edited_title = overrides.titles.get(track.track_number)
            if edited_title:
                track.title = edited_title
                _note(sources, audio_file, {"title": "user"})
            # KAMP-582: user display_artist edits on the streaming version
            # carry into the downloaded files, like title edits.
            edited_artist = overrides.artists.get(track.track_number)
            if edited_artist:
                track.artist = edited_artist
                _note(sources, audio_file, {"artist": "user"})
            # KAMP-759: keep the album's known (full) date instead of the
            # file's year-only one, or a later rescan downgrades the album.
            track.release_date = _effective_release_date(
                track.release_date, overrides.release_date
            )
        track.release_mbid = mbid
        track.release_group_mbid = rg_mbid
        # Explicit 1/1, as before KAMP-837: a Bandcamp release is one disc,
        # and its files' tags are what we own.
        write_tags_from_track_metadata(
            audio_file, track, total_tracks=total, disc_number=1, total_discs=1
        )
        if mbid:
            _note(sources, audio_file, {"mb_release_id": "mb"})
        write_sale_item_id(audio_file, provenance.sale_item_id)
        # KAMP-588: stamp the album's cached Bandcamp tags as native multi-value
        # genres so the downloaded files carry them; the watch-folder scan then
        # round-trips them into track_genres. Replace-semantics, so it doesn't
        # duplicate any genre frame write_tags_from_track_metadata left.
        if overrides is not None and overrides.genres:
            from kamp_core.library import write_meta_tags_to_file  # noqa: PLC0415

            write_meta_tags_to_file(audio_file, genres=overrides.genres)

    if overrides is not None and overrides.album:
        title = overrides.album
    else:
        title = tracks[0].album if tracks else ""
    return mbid, rg_mbid, title


def _fetch_and_embed_via_extension(
    ctx: KampGround,
    audio_files: list[Path],
    release_mbid: str,
    release_group_mbid: str,
    directory: Path,
    min_dimension: int,
    max_bytes: int,
    save_format: str = "embedded",
    skip_network: bool = False,
) -> tuple[bytes, str] | None:
    """Fetch cover art via KampCoverArtArchive extension and embed in audio files.

    Checks *directory* for a bundled image first (local-first; host responsibility
    because it requires file path access).  If no qualifying local image is found,
    delegates to KampCoverArtArchive to fetch from the MusicBrainz Cover Art Archive.
    Embedding is performed by the host — the extension only returns image bytes.

    When *save_format* is ``"cover-file"``, art is not embedded; instead the raw
    ``(image_bytes, mime_type)`` tuple is returned so the caller can write a
    cover file after the audio files have been moved to the library.
    Returns ``None`` when no qualifying art was found or when art was embedded.

    When *skip_network* is True (Bandcamp downloads, KAMP-523), only the bundled
    local image is used — the MusicBrainz Cover Art Archive is never queried, so
    we keep the artwork we already own rather than fetching a possibly-different
    one.
    """
    from .artwork import _load_local_artwork, has_embedded_art

    image_bytes: bytes | None = None
    mime_type = "image/jpeg"

    # Local-first: check for a bundled cover image in the watch folder item directory.
    local = find_local_artwork(directory)
    if local is not None:
        image_bytes = _load_local_artwork(local, min_dimension, max_bytes)
        if image_bytes is not None:
            logger.info("Using bundled artwork from %s", local)
            mime_type = _detect_mime(image_bytes)

    if image_bytes is None and skip_network:
        logger.info(
            "Bandcamp download: no bundled art found — skipping Cover Art Archive"
        )
        return None

    if image_bytes is None:
        # Skip the Cover Art Archive network call when all files already have
        # qualifying embedded art — cheaper to keep what we have.
        if audio_files and all(
            has_embedded_art(f, min_dimension, max_bytes) for f in audio_files
        ):
            logger.info(
                "All %d file(s) have qualifying embedded art — skipping Cover Art Archive fetch",
                len(audio_files),
            )
            return None

        query = ArtworkQuery(
            mbid=release_mbid,
            release_group_mbid=release_group_mbid,
            album="",
            artist="",
            min_dimension=min_dimension,
            max_bytes=max_bytes,
        )
        result: ArtworkResult | None = KampCoverArtArchive(ctx).fetch(query)
        if result is not None:
            image_bytes = result.image_bytes
            mime_type = result.mime_type

    if image_bytes is None:
        logger.warning(
            "No qualifying cover art found for release %s "
            "(min %dpx, max %d bytes) — skipping artwork",
            release_mbid,
            min_dimension,
            max_bytes,
        )
        return None

    if save_format == "cover-file":
        logger.info(
            "Deferring cover art (%d bytes) to cover file after move",
            len(image_bytes),
        )
        return image_bytes, mime_type

    logger.info(
        "Embedding cover art (%d bytes) into %d file(s)",
        len(image_bytes),
        len(audio_files),
    )
    for audio_file in audio_files:
        _embed(audio_file, image_bytes)
    return None


def _mb_tags_conflict(
    original: list[TrackMetadata],
    enriched: list[TrackMetadata],
) -> bool:
    """Return True if MB's release artist or album differs from track 1's tags.

    Only flags a conflict when the file already has non-empty artist/album tags
    — files with no tags at all can't conflict, only be filled in.
    Comparison is case-insensitive and whitespace-normalised.
    """
    if not original or not enriched:
        return False
    orig = original[0]
    enr = enriched[0]

    def _norm(s: str) -> str:
        return s.strip().lower()

    # KAMP-866: the comparand is the release artist (_parse_release sets
    # album_artist = artist, and _apply_release writes the release's album
    # artist on every track). Before KAMP-866 the enriched track artist *was*
    # the release artist, so every decision is unchanged; comparing the
    # track's own credit instead would newly gate a "feat." on track 1 and
    # drop the whole release, titles and MBIDs included.
    if (
        orig.artist
        and enr.album_artist
        and _norm(orig.artist) != _norm(enr.album_artist)
    ):
        return True
    if orig.album and enr.album and _norm(orig.album) != _norm(enr.album):
        return True
    return False


def _quarantine(item: Path, watch_root: Path) -> None:
    """Move *item* to <watch-folder>/errors/ to prevent reprocessing."""
    errors_dir = watch_root / "errors"
    errors_dir.mkdir(exist_ok=True)
    dest = errors_dir / item.name
    try:
        shutil.move(str(item), dest)
        logger.info("Quarantined %s → %s", item, dest)
    except Exception as exc:
        logger.error("Failed to quarantine %s: %s", item, exc)
