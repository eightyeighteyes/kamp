"""Move tagged audio files into the library using a configurable path template."""

from __future__ import annotations

import logging
import os
import shutil
import unicodedata
from collections.abc import Callable, Collection
from pathlib import Path

import mutagen.flac
import mutagen.id3 as _id3
import mutagen.mp4
import mutagen.oggvorbis

from kamp_core.album_tags import TrackTags, normalize_text
from kamp_core.path_utils import (
    make_path_vars,
    render_destination,
    sanitize_path_component as _sanitize,
)
from kamp_core.tag_reader import read_track_tags

logger = logging.getLogger(__name__)


class MoveError(Exception):
    pass


def move_to_library(
    audio_files: list[Path],
    watch_dir: Path,
    library_root: Path,
    path_template: str,
    on_planned: Callable[[list[tuple[Path, Path]]], None] | None = None,
    user_fields: Callable[[Path], frozenset[str]] | None = None,
) -> list[Path]:
    """Move all *audio_files* into *library_root* using *path_template*.

    Returns a list of destination paths.  Raises MoveError if any individual
    move fails after the others have already completed.

    *on_planned* gets the final (source, destination) pairs before the
    first move. KAMP-840 uses it to leave each file's tag sources for the
    scan that the move triggers, keyed by where the file will be. A
    destination that already exists when it is called is a same-song
    replacement (nothing has moved yet).

    *user_fields* (KAMP-868) maps an existing library file to its track's
    ``user`` fields, which the same-song check ignores. The mover knows
    nothing of the index; the pipeline passes it.
    """
    destinations: list[Path] = []
    errors: list[str] = []

    planned: list[tuple[Path, Path]] = []
    for src in audio_files:
        try:
            planned.append((src, _destination(src, library_root, path_template)))
        except Exception as exc:
            errors.append(f"{src}: {exc}")

    final = _unique_within_batch(planned, user_fields)
    if on_planned is not None:
        on_planned(final)
    for src, dest in final:
        try:
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.move(str(src), dest)
            logger.info("Moved %s → %s", src, dest)
            destinations.append(dest)
        except Exception as exc:
            errors.append(f"{src}: {exc}")

    if errors:
        raise MoveError("Some files could not be moved:\n" + "\n".join(errors))

    _cleanup_watch_folder(watch_dir)
    return destinations


def _path_key(path: Path) -> str:
    """One key per file the filesystem would see as the same name.

    APFS and NTFS (the defaults) are case-insensitive, and macOS stores
    names decomposed, so "Intro" / "INTRO" / an NFD "Café" are one file.
    """
    return unicodedata.normalize("NFC", str(path)).casefold()


#: Two reads of one recording: encoders and padding differ by well under this.
SAME_SONG_SECONDS = 2.0


def _same_song(
    existing: TrackTags,
    incoming: TrackTags,
    ignore: Collection[str] = frozenset(),
) -> bool:
    """Whether *incoming* may replace *existing* at one library path (KAMP-837).

    Narrow on purpose, because a wrong "yes" deletes a song. The same
    recording MBID when both carry one. Otherwise the same artist and
    title (case, spacing and NFC aside), and lengths within
    :data:`SAME_SONG_SECONDS`, or both unreadable. An unreadable file or a
    blank title is never the same song.

    *ignore* (KAMP-868) names the library track's fields recorded as
    ``user`` (``artist``, ``mb_recording_id``): the user's value says
    nothing about which recording the file is, so that comparison is
    skipped. The match stays bounded by the path (album artist, year,
    album, number and title), the title check and the length check.
    """
    if not (existing.read_ok and incoming.read_ok):
        return False
    if (
        "mb_recording_id" not in ignore
        and existing.recording_mbid
        and incoming.recording_mbid
    ):
        return existing.recording_mbid.lower() == incoming.recording_mbid.lower()
    title = normalize_text(incoming.title)
    if not title or title != normalize_text(existing.title):
        return False
    if "artist" not in ignore and normalize_text(
        existing.artist or existing.album_artist
    ) != normalize_text(incoming.artist or incoming.album_artist):
        return False
    if existing.duration is None or incoming.duration is None:
        return existing.duration is None and incoming.duration is None
    return abs(existing.duration - incoming.duration) <= SAME_SONG_SECONDS


def real_name(path: Path) -> Path:
    """*path* as the filesystem spells it, or *path* itself when it isn't there.

    KAMP-868: on APFS and NTFS "Intro" and "INTRO", or an NFC and an NFD
    "Café", are one file, but the library stores the spelling the scanner
    listed. A replacement that moved to the rendered spelling could leave
    the scanner a new uri: a new track id, with its stats and playlists
    lost. Each component is matched by :func:`_path_key` in its parent's
    listing, and an exact name wins, so on a case-sensitive volume where
    both spellings exist the rendered one is kept.
    """
    if not path.exists():
        return path
    out = Path(path.anchor)
    for part in path.parts[len(Path(path.anchor).parts) :]:
        try:
            names = os.listdir(out)
        except OSError:
            return path
        if part not in names:
            key = _path_key(Path(part))
            match = sorted(n for n in names if _path_key(Path(n)) == key)
            if match:
                part = match[0]
        out = out / part
    return out


def _unique_within_batch(
    planned: list[tuple[Path, Path]],
    user_fields: Callable[[Path], frozenset[str]] | None = None,
) -> list[tuple[Path, Path]]:
    """Give a source a " (2)", " (3)" name instead of overwriting another song.

    KAMP-837: the default template has no ``{disc}``, so "01 - Intro" on
    disc 1 and disc 2 rendered to one path and the second move overwrote
    the first. Two files of one batch never share a path. A file already in
    the library is replaced only when it is the same song
    (:func:`_same_song`, the user's rule: a re-import overwrites as it
    always has); a different or unreadable one is kept and the newcomer
    takes the next free suffix. Re-importing a suffixed song lands on its
    own earlier copy, so a repeat import adds nothing. Sources keep their
    order, so the names are deterministic.

    KAMP-868: a replaced file is planned at its on-disk spelling
    (:func:`real_name`), and *user_fields* (given that spelling) names the
    library track's ``user`` fields that :func:`_same_song` ignores.
    """
    seen: set[str] = set()
    out = []
    for src, dest in planned:
        final, n = dest, 1
        incoming: TrackTags | None = None
        while True:
            if _path_key(final) not in seen:
                if not final.exists():
                    break
                if incoming is None:
                    incoming = read_track_tags(src)
                real = real_name(final)
                ignore = user_fields(real) if user_fields is not None else frozenset()
                if _same_song(read_track_tags(real), incoming, ignore=ignore):
                    final = real
                    break
            n += 1
            final = dest.with_name(_sanitize(f"{dest.stem} ({n})") + dest.suffix)
        # Compared by key: the on-disk spelling of the same name is no rename.
        if _path_key(final) != _path_key(dest):
            logger.warning(
                "%s renders to the same library path as %s (%s); moving it to %s"
                " instead",
                src,
                (
                    "an earlier file of this import"
                    if _path_key(dest) in seen
                    else "a different song already in the library"
                ),
                dest.name,
                final.name,
            )
        seen.add(_path_key(final))
        out.append((src, final))
    return out


def _destination(src: Path, library_root: Path, path_template: str) -> Path:
    tags = _read_tags(src)
    try:
        return render_destination(tags, library_root, path_template)
    except ValueError as exc:
        raise MoveError(f"Path template error for {src}: {exc}") from exc


def _read_tags(path: Path) -> dict[str, object]:
    """Extract template variables from the file's current tags."""
    ext = path.suffix.lstrip(".")
    artist = ""
    album_artist = ""
    album = ""
    release_date = ""
    track = 0
    disc = 1
    title = path.stem

    try:
        suffix = path.suffix.lower()
        if suffix == ".mp3":
            t = _id3.ID3(str(path))
            artist = str(t.get("TPE1")) if t.get("TPE1") else ""
            album_artist = str(t.get("TPE2")) if t.get("TPE2") else artist
            album = str(t.get("TALB")) if t.get("TALB") else ""
            release_date = str(t.get("TDRC")) if t.get("TDRC") else ""
            trck_tag = t.get("TRCK")
            trck = str(trck_tag).split("/")[0] if trck_tag else "0"
            track = int(trck) if trck.isdigit() else 0
            tpos_tag = t.get("TPOS")
            tpos = str(tpos_tag).split("/")[0] if tpos_tag else "1"
            disc = int(tpos) if tpos.isdigit() else 1
            title = str(t.get("TIT2")) if t.get("TIT2") else path.stem
        elif suffix == ".m4a":
            mp4 = mutagen.mp4.MP4(str(path))
            if mp4.tags is not None:
                t4 = mp4.tags
                art_v = t4.get("\xa9ART")
                artist = str(art_v[0]) if art_v else ""
                aar_v = t4.get("aART")
                album_artist = str(aar_v[0]) if aar_v else artist
                alb_v = t4.get("\xa9alb")
                album = str(alb_v[0]) if alb_v else ""
                day_v = t4.get("\xa9day")
                release_date = str(day_v[0]) if day_v else ""
                trkn_v = t4.get("trkn")
                track = trkn_v[0][0] if trkn_v else 0  # type: ignore[index]
                disk_v = t4.get("disk")
                disc = disk_v[0][0] if disk_v else 1  # type: ignore[index]
                nam_v = t4.get("\xa9nam")
                title = str(nam_v[0]) if nam_v else path.stem
        elif suffix == ".flac":
            flac = mutagen.flac.FLAC(str(path))
            if flac.tags is not None:

                def _get(key: str) -> str:
                    vals = flac.tags.get(key)  # type: ignore[union-attr]
                    return vals[0] if vals else ""

                artist = _get("ARTIST")
                album_artist = _get("ALBUMARTIST") or artist
                album = _get("ALBUM")
                release_date = _get("DATE")
                trck_s = _get("TRACKNUMBER").split("/")[0]
                track = int(trck_s) if trck_s.isdigit() else 0
                disc_s = _get("DISCNUMBER").split("/")[0]
                disc = int(disc_s) if disc_s.isdigit() else 1
                title = _get("TITLE") or path.stem
        elif suffix == ".ogg":
            ogg = mutagen.oggvorbis.OggVorbis(str(path))
            if ogg.tags is not None:

                def _oget(key: str) -> str:
                    vals = ogg.tags.get(key)  # type: ignore[union-attr]
                    return vals[0] if vals else ""

                artist = _oget("ARTIST")
                album_artist = _oget("ALBUMARTIST") or artist
                album = _oget("ALBUM")
                release_date = _oget("DATE")
                trck_s = _oget("TRACKNUMBER").split("/")[0]
                track = int(trck_s) if trck_s.isdigit() else 0
                disc_s = _oget("DISCNUMBER").split("/")[0]
                disc = int(disc_s) if disc_s.isdigit() else 1
                title = _oget("TITLE") or path.stem
    except Exception:
        pass

    return make_path_vars(
        artist, album_artist, album, release_date, track, disc, title, ext
    )


def _cleanup_watch_folder(watch_dir: Path) -> None:
    """Remove the watch folder item and any remaining non-audio files."""
    try:
        shutil.rmtree(watch_dir)
        logger.info("Removed watch folder item %s", watch_dir)
    except OSError:
        logger.debug("Could not remove watch folder item: %s", watch_dir)
