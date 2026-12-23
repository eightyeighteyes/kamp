"""Read a file's tags the way a player would, into a TrackTags (KAMP-834/836).

The one reader behind the import-time local repair (KAMP-836) and the
tag-compare harness (KAMP-834), so the harness measures exactly what the
pipeline decides on. Kamp's scanner reader (``library._read_*_tags``) keeps
its own shape: it reads "5/12" as 5, has no totals, no raw album artist and
no compilation flag, which is what album-level reconciliation is about.

MP3 goes through ``mutagen.id3.ID3`` only, never ``mutagen.File``, which
parses the audio stream and raises on test files (root CLAUDE.md). A file
with no ID3 header is readable and blank; a file that can't be opened or
parsed is ``read_ok=False`` (unknown, never blank). A 0-byte file (a cloud
sync placeholder) is unknown too (the KAMP-798 rule): it has no header, but
it is not "untagged", and writing a tag into it would destroy the download.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any, Callable, Sequence

import mutagen.flac
import mutagen.id3 as id3
import mutagen.mp3
import mutagen.mp4
import mutagen.oggvorbis

from .album_tags import TrackTags

#: The suffixes Kamp ingests and this reader understands.
AUDIO_SUFFIXES = (".mp3", ".flac", ".ogg", ".m4a")

_NUM = re.compile(r"^\s*(\d+)\s*(?:/\s*(\d+))?")


def num_pair(value: str) -> tuple[int | None, int | None]:
    """``"5/12"`` -> (5, 12); ``"5"`` -> (5, None); junk -> (None, None)."""
    m = _NUM.match(value or "")
    if not m:
        return None, None
    return int(m.group(1)), (int(m.group(2)) if m.group(2) else None)


def _int(value: str) -> int | None:
    return num_pair(value)[0]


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

    track, track_total = num_pair(text("TRCK"))
    disc, disc_total = num_pair(text("TPOS"))
    ufid = tags.get("UFID:http://musicbrainz.org")
    recording = (
        ufid.data.decode("utf-8", errors="replace") if ufid is not None else ""
    ) or (text("TXXX:MusicBrainz Recording Id") or text("TXXX:MusicBrainz Track Id"))
    try:
        duration: float | None = float(mutagen.mp3.MP3(str(path)).info.length)
    except Exception:
        duration = None  # fake or damaged audio: tags still count
    return {
        "album": text("TALB"),
        "album_artist": text("TPE2"),
        "artist": text("TPE1"),
        "title": text("TIT2"),
        "track_number": track,
        "track_total": track_total,
        "disc_number": disc,
        "disc_total": disc_total,
        "date": text("TDRC"),
        "original_date": text("TDOR") or text("TXXX:originaldate"),
        "release_mbid": text("TXXX:MusicBrainz Album Id")
        or text("TXXX:MusicBrainz Release Id"),
        "release_group_mbid": text("TXXX:MusicBrainz Release Group Id"),
        "recording_mbid": recording,
        "duration": duration or None,
        "compilation": (text("TCMP") == "1") if text("TCMP") else None,
        "sale_item_id": text("TXXX:KAMP_SALE_ITEM_ID"),
        "harness_id": text(f"TXXX:{id_tag}") if id_tag else "",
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

    track, track_total = num_pair(get("tracknumber"))
    disc, disc_total = num_pair(get("discnumber"))
    length = getattr(audio.info, "length", 0) or None
    comp = get("compilation")
    return {
        "album": get("album"),
        "album_artist": get("albumartist", "album artist"),
        "artist": get("artist"),
        "title": get("title"),
        "track_number": track,
        "track_total": track_total or _int(get("tracktotal", "totaltracks")),
        "disc_number": disc,
        "disc_total": disc_total or _int(get("disctotal", "totaldiscs")),
        "date": get("date"),
        "original_date": get("originaldate", "originalyear"),
        "release_mbid": get("musicbrainz_albumid"),
        "release_group_mbid": get("musicbrainz_releasegroupid"),
        "recording_mbid": get("musicbrainz_trackid", "musicbrainz_recordingid"),
        "duration": float(length) if length else None,
        "compilation": (comp == "1") if comp else None,
        "sale_item_id": get("kamp_sale_item_id"),
        "harness_id": get(id_tag) if id_tag else "",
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
        "track_total": trkn[0][1] or None,
        "disc_number": disk[0][0] or None,
        "disc_total": disk[0][1] or None,
        "date": text("\xa9day"),
        "original_date": free("ORIGINALDATE"),
        "release_mbid": free("MusicBrainz Album Id"),
        "release_group_mbid": free("MusicBrainz Release Group Id"),
        "recording_mbid": free("MusicBrainz Track Id"),
        "duration": float(length) if length else None,
        "compilation": bool(tags.get("cpil")) if "cpil" in tags else None,
        "sale_item_id": free("KAMP_SALE_ITEM_ID"),
        "harness_id": free(id_tag) if id_tag else "",
    }
