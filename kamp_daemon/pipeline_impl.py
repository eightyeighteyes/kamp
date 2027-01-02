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
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast

if TYPE_CHECKING:
    from kamp_core.album_evidence import (
        AlbumDecision,
        AlbumEvidence,
        LookupOutcome,
        MatchSource,
    )
    from kamp_core.album_tags import TrackTags
    from kamp_core.library import (
        DownloadOverrides,
        LibraryIndex,
        PendingIngest,
        Track,
    )

# Imported as modules and read at call time, so the tag-compare evidence
# child's spies on decide/build_album_evidence fire (KAMP-862).
from kamp_core import album_evidence
from kamp_core.album_normalizer import copy_key, effective_release_date
from kamp_core.tag_provenance import CORE_TAG_FIELDS, TagSource, from_patch_field
from kamp_core.tag_reader import read_album_tags
from kamp_core.tag_writer import apply_patches_to_files

from .artwork import ArtworkError, _detect_mime, _embed, find_local_artwork
from .config import Config
from .ext.builtin.coverart import KampCoverArtArchive
from .ext.builtin.musicbrainz import KampMusicBrainzTagger, Resolution
from .ext.context import KampGround, PlaybackSnapshot
from .ext.types import ArtworkQuery, ArtworkResult, TrackMetadata
from .extractor import ExtractionError, extract, find_audio_files
from .mover import MoveError, move_to_library
from .tagger import (
    LookupRefusedError,
    LookupUnavailableError,
    NoReleaseFoundError,
    TaggingError,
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


def read_indexable_track(path: Path) -> "Track | None":
    """The scanner's own read of *path* (``library.read_indexable_track``).

    Imported at call time, like LibraryIndex below: the pipeline module
    stays importable without the library module (KAMP-862).
    """
    from kamp_core.library import read_indexable_track as read  # noqa: PLC0415

    return read(path)


def _changed_fields(
    before: "Track | None", after: "Track | None", fields: Sequence[str]
) -> list[str]:
    """The *fields* whose DB-form value differs between two reads of a file.

    KAMP-862: provenance notes and review changes both come from reading
    the file back (``read_indexable_track``, the scanner's own read), never
    from what a writer meant to write, so a no-op write records nothing.
    An unreadable read on either side compares as no change.
    """
    if before is None or after is None:
        return []
    return [f for f in fields if getattr(before, f) != getattr(after, f)]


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
    # path. The parameter alone does not keep tests off the live DB, since
    # pipeline.run_in_subprocess derives it; tests/conftest.py does that.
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
        # KAMP-862: every non-Bandcamp import is decided by evidence: fix,
        # fix and flag, or hold. A lookup that fails holds the album (it is
        # imported as dropped, plus the local repair), never quarantines it.
        emit("Tagging")
        decided: _Decided | None = None
        if provenance is not None:
            # KAMP-523: we already own this release's identity and metadata.
            # Keep the file's Bandcamp tags, overlay the user's display edits,
            # stamp the provenance tag, and record an MBID best-effort — never
            # let MusicBrainz rewrite the names (that divergence is the bug).
            # The evidence decision and the local repair never run on it.
            mbid, rg_mbid, title = _tag_known_bandcamp(
                audio_files, provenance, overrides, ctx, sources=sources
            )
        else:
            try:
                # Before any write, and outside the lookup's own except, so
                # `kamp test-notify --type tagging` still quarantines the
                # item exactly as dropped and notifies "Tagging failed".
                if _TEST_INJECT["tagging"] in directory.name:
                    raise TaggingError("Injected by test-notify --type tagging")
            except TaggingError as exc:
                logger.error("Tagging failed: %s", exc)
                _notify(notify_callback, "Tagging failed", path.name)
                _quarantine(directory, watch_folder)
                return
            decided = _tag_by_evidence(
                ctx,
                directory,
                audio_files,
                sources=sources,
                # test-notify's artwork and move items carry a fake MBID: they
                # never reach MusicBrainz, so they hold with no_match_found.
                skip_lookup=any(
                    _TEST_INJECT[k] in directory.name for k in ("artwork", "move")
                ),
            )
            mbid, rg_mbid, title = decided.mbid, decided.rg_mbid, decided.title

        # --- 3. Artwork -------------------------------------------------------
        # Always run: even if art is already embedded, a higher-quality image may
        # be available (e.g. a bundled cover.jpg in the ZIP that beats the art the
        # original files shipped with).
        emit("Updating artwork")
        cover_art_result: tuple[bytes, str] | None = None
        # KAMP-862: a held (or exempt) album keeps the artwork it came with;
        # only a written match may fetch from the Cover Art Archive.
        held = decided is not None and not decided.decision.writes_musicbrainz
        skip_log = None
        if decided is not None and held:
            skip_log = (
                "Held album: skipping the Cover Art Archive"
                if decided.decision.outcome == "hold"
                else "Album written by no lookup: skipping the Cover Art Archive"
            )
        art_from: list[str] = []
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
                    skip_network=provenance is not None or held,
                    skip_log=skip_log,
                    art_from=art_from,
                )
        except ArtworkError as exc:
            # Artwork failure is non-fatal: log and continue.
            logger.warning("Artwork step failed: %s", exc)
            _notify(notify_callback, "Artwork warning", str(exc)[:120])
        if decided is not None and "caa" in art_from:
            decided.not_undoable.insert(0, "artwork")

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

        # KAMP-862: the pending review row of a flagged or held album, so the
        # move's stayed members can be discarded on a MoveError.
        pending_review: list[int] = []

        def _on_planned(pairs: list[tuple[Path, Path]]) -> None:
            planned.extend(pairs)
            kept: dict[Path, dict[str, TagSource]] = {}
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
            # After the overlay, so the review records the files as they
            # will land; before the move, so the scan the move triggers
            # finds it (it waits for its members to be indexed).
            if decided is not None and index is not None:
                pid = _pending_review(index, decided, pairs, kept)
                if pid is not None:
                    pending_review.append(pid)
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
                # KAMP-862: a member that stayed in the watch folder is not
                # part of the review (the quarantine keeps it out of the
                # library); a row left with no member is deleted.
                for pid in pending_review:
                    try:
                        index.discard_pending_review_members(pid, stayed)
                    except Exception:
                        logger.warning(
                            "Dropping a pending review failed", exc_info=True
                        )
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
    directory: Path,
    audio_files: list[Path],
    *,
    tags: "Sequence[TrackTags] | None" = None,
    sources: TagSources | None = None,
) -> None:
    """Make one watch item's album-level tags agree, in the files (KAMP-836).

    Runs KAMP-835's normaliser over the item and writes its patches field by
    field, before MusicBrainz, so the repair lands whatever the decision
    (a fix, a flag or a hold). Never raises: a repair that fails must not
    stop the import, and the files are then imported as dropped, as before
    KAMP-836.

    KAMP-862: the patches are the ones the evidence decision allows
    (``album_evidence.writable_local_patches``), from *tags*, the snapshot
    read before any write. A watch-folder file has no provenance, so that is
    every import patch today; the filter is what keeps a user field out
    once one can reach here.

    Loop guard: the normaliser is a fixed point and the writer never rewrites
    a satisfied field, so a second pass over the output writes nothing.

    KAMP-840: each field a file actually got is noted in *sources* as
    ``heuristic``, from the writer's report (not the plan), so a refused or
    satisfied field is not claimed.
    """
    try:
        snapshot = (
            list(tags) if tags is not None else read_album_tags(directory, audio_files)
        )
        evidence = album_evidence.build_album_evidence(snapshot, None)
        result = evidence.normalization
        if result.exempt:
            logger.info("Local repair: skipped (%s)", result.exempt)
            return
        patches = album_evidence.writable_local_patches(evidence)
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


#: What an import can write that undo never restores (KAMP-862), in the
#: order the review's wording lists them. ``artwork`` is the Cover Art
#: Archive's image, embedded or written as a cover file.
NOT_UNDOABLE: tuple[str, ...] = (
    "artwork",
    "release_group_mbid",
    "totals",
    "original_date",
)

#: Evidence fields (decision values, local patches) -> their NOT_UNDOABLE name.
_NOT_UNDOABLE_FIELD: dict[str, str] = {
    "release_group_mbid": "release_group_mbid",
    "track_total": "totals",
    "disc_total": "totals",
    "original_date": "original_date",
}


@dataclass
class _Decided:
    """One import's evidence decision, and what its review row needs."""

    decision: "AlbumDecision"
    evidence: "AlbumEvidence"
    #: Each file as the scanner would have indexed it before any write.
    baseline: dict[Path, "Track | None"]
    mbid: str
    rg_mbid: str
    title: str
    #: What this import wrote that undo can't restore (NOT_UNDOABLE names);
    #: the artwork step adds ``artwork`` when the Cover Art Archive's was used.
    not_undoable: list[str] = field(default_factory=list)
    #: The top ranked releases for the review (KAMP-845, evidence version 2).
    candidates: list[dict[str, Any]] = field(default_factory=list)


def _lookup_outcome(exc: BaseException) -> "LookupOutcome":
    """How a failed lookup ended, logged at its level (KAMP-862).

    The one mapping from what ``resolve`` raised to the hold's reason. A
    broker ``ValueError`` is a programming error (only allowlisted functions
    cross the process boundary), so it logs ERROR with its traceback; a
    ``RuntimeError`` is an unexpected broker reply. Both hold the album as
    ``lookup_failed``: MusicBrainz did not answer this import.
    """
    if isinstance(exc, NoReleaseFoundError):
        logger.info("MusicBrainz lookup found no release: %s", exc)
        return "none"
    if isinstance(exc, LookupRefusedError):
        logger.warning("MusicBrainz refused the lookup: %s", exc)
        return "refused"
    if isinstance(exc, LookupUnavailableError):
        logger.warning("MusicBrainz could not be reached: %s", exc)
        return "failed"
    if isinstance(exc, ValueError):
        logger.error("MusicBrainz lookup failed in the broker: %s", exc, exc_info=exc)
        return "failed"
    if isinstance(exc, RuntimeError):
        logger.warning("MusicBrainz lookup failed in the broker: %s", exc)
        return "failed"
    logger.error("MusicBrainz lookup failed: %s", exc)
    return "failed"


def _claimed_mbids(
    audio_files: list[Path], baseline: dict[Path, "Track | None"]
) -> list[str] | None:
    """The release MBIDs to rank, when every readable file claims one.

    ``None`` (search instead) when any readable file carries none, or when
    no file is readable at all.
    """
    readable = [f for f in audio_files if baseline.get(f) is not None]
    mbids = [read_release_mbids(f)[0] for f in readable]
    if not mbids or not all(mbids):
        return None
    return mbids


@dataclass(frozen=True)
class MatchInputs:
    """What a lookup gives the evidence model (KAMP-862, shared since KAMP-863).

    All empty when there was no usable lookup: the album is then held.
    """

    ranking: Any = None
    release: "album_evidence.ReleaseValues | None" = None
    source: "MatchSource" = ""
    pairing: dict[str, tuple[int, int]] | None = None


def _match_inputs(resolution: Resolution | None, rels: Sequence[str]) -> MatchInputs:
    """The ranking, release values, source and pairing of one *resolution*.

    The one reading of a ``Resolution`` for ``album_evidence`` (KAMP-863):
    the import and Re-check's lookup child both call it, so a lookup
    weighs the same in either. *rels* are the files' paths in the order
    ``resolve`` was given them.
    """
    if resolution is None:
        return MatchInputs()
    ranking = resolution.choice.ranking
    raw = resolution.choice.best_raw
    if ranking is None or raw is None:
        # A choice with no ranking is not evidence (only a hand-built one
        # lacks it since KAMP-861): nothing to weigh, so hold.
        logger.warning("MusicBrainz returned a release with no ranking; holding")
        return MatchInputs()
    return MatchInputs(
        ranking=ranking,
        release=album_evidence.release_values(raw),
        source=cast("MatchSource", resolution.choice.source),
        pairing={
            rel: (m.disc, m.number)
            for rel, m in zip(rels, resolution.matches)
            if m is not None
        },
    )


def _tag_by_evidence(
    ctx: KampGround,
    directory: Path,
    audio_files: list[Path],
    *,
    sources: TagSources | None = None,
    skip_lookup: bool = False,
) -> _Decided:
    """Snapshot, repair, look up, decide and write one watch item (KAMP-862).

    1. **Snapshot**, once, before any write: the evidence reader's tags, the
       lookup's hints, and the scanner's DB-form read (the review's
       baseline).
    2. **Repair** locally with the patches the decision allows.
    3. **Resolve**: by the files' release MBIDs when every readable file
       claims one (``rank_by_mbid``), else the search; nothing for
       *skip_lookup* (test-notify's fake items). The hints are as dropped,
       with the repaired positions (KAMP-837), so the queries and the
       offline harness cache are unchanged.
    4. **Decide** with ``album_evidence.decide`` (read through the module,
       so the tag-compare spies fire), and log it.
    5. **Write** exactly the decided MusicBrainz values (none on a hold).

    Never raises for a lookup failure: that is a hold (``_lookup_outcome``).
    """
    snapshot = read_album_tags(directory, audio_files)
    hints = [read_track_metadata_from_file(f) for f in audio_files]
    baseline = {f: read_indexable_track(f) for f in audio_files}
    claimed = _claimed_mbids(audio_files, baseline)

    _repair_locally(directory, audio_files, tags=snapshot, sources=sources)
    hints = _with_repaired_positions(hints, audio_files)

    resolution: Resolution | None = None
    lookup: LookupOutcome = "none"
    if not skip_lookup:
        try:
            resolution = KampMusicBrainzTagger(ctx).resolve(
                hints,
                copy_keys=[
                    copy_key(f.relative_to(directory).as_posix()) for f in audio_files
                ],
                claimed_mbids=claimed,
            )
        except (TaggingError, ValueError, RuntimeError) as exc:
            lookup = _lookup_outcome(exc)

    rels = [f.relative_to(directory).as_posix() for f in audio_files]
    match = _match_inputs(resolution, rels)
    ranking = match.ranking
    evidence = album_evidence.build_album_evidence(
        snapshot,
        ranking,
        release=match.release,
        source=match.source,
        lookup=lookup,
        pairing=match.pairing,
    )
    decision = album_evidence.decide(evidence)
    # Read by the harnesses (tag-compare's child, the KAMP-862 daemon
    # harness); keep the wording or update them with it.
    logger.info(
        "Evidence decision: outcome=%s reasons=%s source=%s",
        decision.outcome,
        ",".join(r.value for r in decision.reasons) or "none",
        evidence.match.source or "none",
    )

    not_undoable = sorted(
        {
            _NOT_UNDOABLE_FIELD[name]
            for name in [f for _, f in decision.mb_values]
            + [p.field for p in decision.local_patches]
            if name in _NOT_UNDOABLE_FIELD
        },
        key=NOT_UNDOABLE.index,
    )
    mbid = rg_mbid = ""
    title = directory.name
    if decision.writes_musicbrainz and resolution is not None:
        _write_decision(directory, audio_files, decision, sources=sources)
        release = resolution.choice.release
        mbid, rg_mbid, title = release.mbid, release.release_group_mbid, release.title
    return _Decided(
        decision=decision,
        evidence=evidence,
        baseline=baseline,
        mbid=mbid,
        rg_mbid=rg_mbid,
        title=title or directory.name,
        not_undoable=list(not_undoable),
        candidates=(
            _candidates(resolution.choice, ranking)
            if resolution is not None and ranking is not None
            else []
        ),
    )


def _candidates(choice: Any, ranking: Any) -> list[dict[str, Any]]:
    """The ranked releases the review keeps (KAMP-845), best first.

    Each with its KAMP-76 score and its values, so the Review API can show
    and re-diff any of them without a MusicBrainz request. A choice built
    without ``top_raws`` (a hand-built one) keeps its best release only.
    Never raises: a candidate list is bookkeeping, like the review.
    """
    from kamp_core.curation_proposal import candidates_json  # noqa: PLC0415

    try:
        scores = {c.mbid: c for c in ranking.ranked}
        raws = list(choice.top_raws) or [choice.best_raw]
        ranked = []
        for raw in raws:
            if not raw:
                continue
            score = scores.get(str(raw.get("id", "")))
            ranked.append(
                (
                    album_evidence.release_values(raw),
                    str(raw.get("country") or (score.country if score else "")),
                    score.score if score else None,
                    score.evidence if score else None,
                )
            )
        return candidates_json(ranked)
    except Exception:
        logger.warning("Recording the review's candidates failed", exc_info=True)
        return []


def _write_decision(
    directory: Path,
    audio_files: list[Path],
    decision: "AlbumDecision",
    *,
    sources: TagSources | None = None,
) -> None:
    """Write exactly the decided MusicBrainz values into each file (KAMP-862).

    written = writable ∩ decided: ``write_tags_from_track_metadata`` takes
    the names, dates, numbers, totals and ids, and the label goes through
    ``write_meta_tags_to_file``; ``compilation`` has no writer and is not
    written. A field the decision leaves out keeps the file's current value
    (the writer rewrites it unchanged, and a 0 or "" writes nothing).

    KAMP-840's ``mb`` notes come from reading the file back, so only a
    value MusicBrainz actually changed is claimed (the title over-claim
    KAMP-866 left is gone).
    """
    by_rel: dict[str, dict[str, Any]] = {}
    for (rel, name), value in decision.mb_values.items():
        by_rel.setdefault(rel, {})[name] = value
    for path in audio_files:
        values = by_rel.get(path.relative_to(directory).as_posix())
        if not values:
            continue
        before = read_indexable_track(path)
        current = read_track_metadata_from_file(path)
        track = dataclasses.replace(
            current,
            title=str(values.get("title", current.title)),
            artist=str(values.get("artist", current.artist)),
            album=str(values.get("album", current.album)),
            album_artist=str(values.get("album_artist", current.album_artist)),
            release_date=str(values.get("date", "")) or current.release_date,
            original_date=str(values.get("original_date", "")),
            release_mbid=str(values.get("release_mbid", "")),
            release_group_mbid=str(values.get("release_group_mbid", "")),
            mbid=str(values.get("recording_mbid", "")),
            track_number=int(values.get("track_number", current.track_number)),
            disc_number=int(values.get("disc_number", current.disc_number)),
            total_tracks=int(values.get("track_total", 0)),
            total_discs=int(values.get("disc_total", 0)),
        )
        try:
            write_tags_from_track_metadata(path, track)
            if "label" in values:
                from kamp_core.library import write_meta_tags_to_file  # noqa: PLC0415

                write_meta_tags_to_file(path, label=str(values["label"]))
        except Exception:
            # A write that fails leaves the file as the repair left it; the
            # read-back below records only what actually changed.
            logger.warning("Writing MusicBrainz tags to %s failed", path, exc_info=True)
        after = read_indexable_track(path)
        _note(
            sources,
            path,
            {name: "mb" for name in _changed_fields(before, after, CORE_TAG_FIELDS)},
        )


def _pending_review(
    index: "LibraryIndex",
    decided: _Decided,
    pairs: list[tuple[Path, Path]],
    kept: Mapping[Path, Mapping[str, TagSource]],
) -> int | None:
    """Leave the review of a flagged or held album for the scan (KAMP-862).

    Written in ``_on_planned``, after KAMP-868's overlay and before the
    move. Each member is the destination uri, with ``readable`` from the
    final file (after the repair, the MusicBrainz write and the overlay):
    an unreadable file is never indexed, so the claim must not wait for it.
    The changes are ``diff(baseline, final)`` over ``UNDOABLE_FIELDS``
    only, minus the fields KAMP-868 kept (the user's, not this import's).
    What the import wrote outside them is listed as ``not_undoable``.

    Never raises: a review is bookkeeping, and the import must not fail
    over it. Returns the pending row's id, or None (auto-fix, exempt, or a
    failed write).
    """
    if decided.decision.outcome not in ("fix_and_flag", "hold"):
        return None
    try:
        from kamp_core import curation_review as cr  # noqa: PLC0415

        members: list[tuple[Path, bool]] = []
        changes: list[tuple[Path, str, Any, Any]] = []
        for src, dest in pairs:
            final = read_indexable_track(src)
            members.append((dest, final is not None))
            before = decided.baseline.get(src)
            for name in _changed_fields(before, final, cr.UNDOABLE_FIELDS):
                if kept.get(src, {}).get(name) == "user":
                    # KAMP-868 kept the user's value: not this import's.
                    continue
                changes.append(
                    (dest, name, getattr(before, name), getattr(final, name))
                )
        payload = {
            "decision": decided.decision.to_json(),
            "evidence": cr.to_jsonable(decided.evidence),
            "not_undoable": list(decided.not_undoable),
            "candidate_mbid": decided.mbid,
            "candidates": list(decided.candidates),
        }
        return index.add_pending_review(payload, members, changes)
    except Exception:
        logger.warning("Recording the album's review failed (non-fatal)", exc_info=True)
        return None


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
    skip_log: str | None = None,
    art_from: list[str] | None = None,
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
    one. KAMP-862: a held album skips it too, logging *skip_log* instead.

    *art_from*, when given, gets ``"caa"`` appended when the image used
    came from the Cover Art Archive (embedded or returned for a cover file):
    the review records that undo can't remove it (KAMP-862).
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
            skip_log
            or "Bandcamp download: no bundled art found — skipping Cover Art Archive"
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
            if art_from is not None:
                art_from.append("caa")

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
