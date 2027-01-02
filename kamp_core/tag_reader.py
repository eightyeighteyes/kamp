"""Read a file's tags the way a player would, into a TrackTags (KAMP-834/836).

The one reader behind the import-time local repair (KAMP-836) and the
tag-compare harness (KAMP-834), so the harness measures exactly what the
pipeline decides on. Kamp's scanner reader (``library._read_*_tags``) keeps
its own shape: it reads "5/12" as 5, a missing disc as 1 and a missing total
or flag as blank, and has no raw album artist. Album-level reconciliation needs
to tell missing from blank. Both take the detail fields from ``detail_tags``.

MP3 goes through ``mutagen.id3.ID3`` only, never ``mutagen.File``, which
parses the audio stream and raises on test files (root CLAUDE.md). A file
with no ID3 header is readable and blank; a file that can't be opened or
parsed is ``read_ok=False`` (unknown, never blank). A 0-byte file (a cloud
sync placeholder) is unknown too (the KAMP-798 rule): it has no header, but
it is not "untagged", and writing a tag into it would destroy the download.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Callable, Sequence

import mutagen.flac
import mutagen.id3 as id3
import mutagen.mp3
import mutagen.mp4
import mutagen.oggvorbis

from . import detail_tags
from .album_tags import TrackTags
from .detail_tags import num_pair
from .mp3_recording_mbid import read_recording_mbid

#: The suffixes Kamp ingests and this reader understands.
AUDIO_SUFFIXES = (".mp3", ".flac", ".ogg", ".m4a")


def _details(details: detail_tags.FileDetails) -> dict[str, Any]:
    """The TrackTags fields ``detail_tags`` reads, for every format (KAMP-850)."""
    return {
        "track_total": details.track_total,
        "disc_total": details.disc_total,
        "compilation": details.compilation,
        "original_date": details.texts["original_date"],
        "release_group_mbid": details.texts["mb_release_group_id"],
    }


def _first_str(values: Any) -> str:
    if not values:
        return ""
    return str(values[0])


def read_track_tags(path: Path, rel_path: str = "", *, id_tag: str = "") -> TrackTags:
    """*path*'s tags; *rel_path* names it (KAMP-835 patches key on it).

    *id_tag* is an optional private tag (``TXXX:<id_tag>``, a Vorbis comment
    or a freeform atom) read into ``harness_id``, so this module never names
    the harness stamp.
    """
    readers: dict[str, Callable[[Path, str], dict[str, Any]]] = {
        ".mp3": _read_mp3,
        ".flac": _read_vorbis,
        ".ogg": _read_vorbis,
        ".m4a": _read_m4a,
    }
    reader = readers.get(path.suffix.lower())
    if reader is None:
        return TrackTags(rel_path=rel_path, read_ok=False)
    try:
        if path.stat().st_size == 0:
            return TrackTags(rel_path=rel_path, read_ok=False)
        fields = reader(path, id_tag)
    except Exception:
        return TrackTags(rel_path=rel_path, read_ok=False)
    return TrackTags(rel_path=rel_path, filename_stem=path.stem, **fields)


def read_album_tags(directory: Path, files: Sequence[Path]) -> list[TrackTags]:
    """Every file's tags, ``rel_path`` relative to *directory* (POSIX)."""
    return [read_track_tags(f, f.relative_to(directory).as_posix()) for f in files]


def _read_mp3(path: Path, id_tag: str) -> dict[str, Any]:
    try:
        tags = id3.ID3(str(path))
    except Exception as exc:
        # A file with no ID3 header is readable and untagged; anything else
        # (missing file, unreadable bytes) propagates as a failed read.
        # ID3NoHeaderError is missing from mutagen's stubs (root CLAUDE.md).
        if type(exc).__name__ != "ID3NoHeaderError":
            raise
        tags = id3.ID3()

    def text(key: str) -> str:
        frame = tags.get(key)
        return str(frame.text[0]) if frame is not None and frame.text else ""

    recording = read_recording_mbid(tags)
    try:
        duration: float | None = float(mutagen.mp3.MP3(str(path)).info.length)
    except Exception:
        duration = None  # fake or damaged audio: tags still count
    return {
        "album": text("TALB"),
        "album_artist": text("TPE2"),
        "artist": text("TPE1"),
        "title": text("TIT2"),
        "track_number": num_pair(text("TRCK"))[0],
        "disc_number": num_pair(text("TPOS"))[0],
        "date": text("TDRC"),
        "release_mbid": text("TXXX:MusicBrainz Album Id")
        or text("TXXX:MusicBrainz Release Id"),
        "recording_mbid": recording,
        "duration": duration or None,
        "sale_item_id": text("TXXX:KAMP_SALE_ITEM_ID"),
        "harness_id": text(f"TXXX:{id_tag}") if id_tag else "",
        **_details(detail_tags.read_id3(tags)),
    }


def _read_vorbis(path: Path, id_tag: str) -> dict[str, Any]:
    audio: mutagen.flac.FLAC | mutagen.oggvorbis.OggVorbis = (
        mutagen.flac.FLAC(str(path))
        if path.suffix.lower() == ".flac"
        else mutagen.oggvorbis.OggVorbis(str(path))
    )
    tags: Any = audio.tags or {}

    def get(*keys: str) -> str:
        for key in keys:
            value = _first_str(tags.get(key))
            if value:
                return value
        return ""

    length = getattr(audio.info, "length", 0) or None
    return {
        "album": get("album"),
        "album_artist": get("albumartist", "album artist"),
        "artist": get("artist"),
        "title": get("title"),
        "track_number": num_pair(get("tracknumber"))[0],
        "disc_number": num_pair(get("discnumber"))[0],
        "date": get("date"),
        "release_mbid": get("musicbrainz_albumid"),
        "recording_mbid": get("musicbrainz_trackid", "musicbrainz_recordingid"),
        "duration": float(length) if length else None,
        "sale_item_id": get("kamp_sale_item_id"),
        "harness_id": get(id_tag) if id_tag else "",
        **_details(detail_tags.read_vorbis(tags)),
    }


def _read_m4a(path: Path, id_tag: str) -> dict[str, Any]:
    mp4 = mutagen.mp4.MP4(str(path))
    tags: Any = mp4.tags or {}

    def text(key: str) -> str:
        return _first_str(tags.get(key))

    def free(name: str) -> str:
        raw = tags.get(f"----:com.apple.iTunes:{name}")
        return bytes(raw[0]).decode("utf-8", errors="replace") if raw else ""

    trkn = tags.get("trkn") or [(None, None)]
    disk = tags.get("disk") or [(None, None)]
    length = getattr(mp4.info, "length", 0) or None
    return {
        "album": text("\xa9alb"),
        "album_artist": text("aART"),
        "artist": text("\xa9ART"),
        "title": text("\xa9nam"),
        "track_number": trkn[0][0] or None,
        "disc_number": disk[0][0] or None,
        "date": text("\xa9day"),
        "release_mbid": free("MusicBrainz Album Id"),
        "recording_mbid": free("MusicBrainz Track Id"),
        "duration": float(length) if length else None,
        "sale_item_id": free("KAMP_SALE_ITEM_ID"),
        "harness_id": free(id_tag) if id_tag else "",
        **_details(detail_tags.read_mp4(tags)),
    }
