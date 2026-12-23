"""Read a file's tags the way a player would, into a TrackTags (KAMP-834).

The harness has its own reader because Kamp's drops what this comparison
is about: it reads "5/12" as 5, never reads disc numbers on the pipeline
path, and has two spellings of the recording id (KAMP-834 F5, F9, F10).

MP3 goes through ``mutagen.id3.ID3`` only, never ``mutagen.File``, which
parses the audio stream and raises on test files (root CLAUDE.md). A file
with no tag is readable and blank; a file that can't be opened or parsed is
``read_ok=False`` (unknown, never blank).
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

from kamp_core.album_tags import TrackTags

from .stamp import STAMP

AUDIO_SUFFIXES = (".mp3", ".flac", ".ogg", ".m4a")

_NUM = re.compile(r"^\s*(\d+)\s*(?:/\s*(\d+))?")


def _num_pair(value: str) -> tuple[int | None, int | None]:
    """``"5/12"`` -> (5, 12); ``"5"`` -> (5, None); junk -> (None, None)."""
    m = _NUM.match(value or "")
    if not m:
        return None, None
    return int(m.group(1)), (int(m.group(2)) if m.group(2) else None)


def _int(value: str) -> int | None:
    return _num_pair(value)[0]


def _first_str(values: Any) -> str:
    if not values:
        return ""
    return str(values[0])


def read_tags(path: Path, rel_path: str, harness_id: str = "") -> TrackTags:
    """*path*'s tags; *rel_path* and *harness_id* name it in the report.

    *harness_id* defaults to the stamp on the file itself.
    """
    readers: dict[str, Callable[[Path], dict[str, Any]]] = {
        ".mp3": _read_mp3,
        ".flac": _read_vorbis,
        ".ogg": _read_vorbis,
        ".m4a": _read_m4a,
    }
    reader = readers.get(path.suffix.lower())
    if reader is None:
        return TrackTags(rel_path=rel_path, harness_id=harness_id, read_ok=False)
    try:
        fields = reader(path)
    except Exception:
        return TrackTags(rel_path=rel_path, harness_id=harness_id, read_ok=False)
    stamp = fields.pop("stamp", "")
    return TrackTags(
        rel_path=rel_path,
        harness_id=harness_id or stamp,
        filename_stem=path.stem,
        **fields,
    )


def _read_mp3(path: Path) -> dict[str, Any]:
    try:
        tags = id3.ID3(str(path))
    except Exception as exc:
        # A file with no ID3 header is readable and untagged; anything else
        # (missing file, unreadable bytes) propagates as a failed read.
        if type(exc).__name__ != "ID3NoHeaderError":
            raise
        tags = id3.ID3()

    def text(key: str) -> str:
        frame = tags.get(key)
        return str(frame.text[0]) if frame is not None and frame.text else ""

    track, track_total = _num_pair(text("TRCK"))
    disc, disc_total = _num_pair(text("TPOS"))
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
        "stamp": text(f"TXXX:{STAMP}"),
    }


def _read_vorbis(path: Path) -> dict[str, Any]:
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

    track, track_total = _num_pair(get("tracknumber"))
    disc, disc_total = _num_pair(get("discnumber"))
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
        "stamp": get(STAMP),
    }


def _read_m4a(path: Path) -> dict[str, Any]:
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
        "stamp": free(STAMP),
    }


def audio_files(root: Path) -> list[Path]:
    """Audio files under *root*, sorted, the suffixes Kamp ingests."""
    return sorted(
        p for p in root.rglob("*") if p.is_file() and p.suffix.lower() in AUDIO_SUFFIXES
    )


# ---------------------------------------------------------------- writing


def write_fake_mp3(path: Path) -> None:
    """A valid ID3 container without real MPEG frames (root CLAUDE.md)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"\xff\xfb" * 64)
    id3.ID3().save(str(path))


def write_mp3_tags(path: Path, tags: TrackTags, drop: Sequence[str] = ()) -> None:
    """Write *tags* as Picard would (v2.4), omitting the fields in *drop*.

    Used to build the control albums; the reader above is its inverse.
    """
    frames = id3.ID3()

    def want(name: str, value: object) -> bool:
        return name not in drop and value not in (None, "")

    def pair(n: int | None, total: int | None) -> str:
        return f"{n}/{total}" if total else str(n)

    if want("album", tags.album):
        frames.add(id3.TALB(encoding=3, text=[tags.album]))
    if want("album_artist", tags.album_artist):
        frames.add(id3.TPE2(encoding=3, text=[tags.album_artist]))
    if want("artist", tags.artist):
        frames.add(id3.TPE1(encoding=3, text=[tags.artist]))
    if want("title", tags.title):
        frames.add(id3.TIT2(encoding=3, text=[tags.title]))
    if want("track_number", tags.track_number):
        frames.add(
            id3.TRCK(encoding=3, text=[pair(tags.track_number, tags.track_total)])
        )
    if want("disc_number", tags.disc_number):
        frames.add(id3.TPOS(encoding=3, text=[pair(tags.disc_number, tags.disc_total)]))
    if want("date", tags.date):
        frames.add(id3.TDRC(encoding=3, text=[tags.date]))
    if want("original_date", tags.original_date):
        frames.add(id3.TDOR(encoding=3, text=[tags.original_date]))
    if want("compilation", tags.compilation):
        frames.add(id3.TCMP(encoding=3, text=["1" if tags.compilation else "0"]))
    txxx = {
        "MusicBrainz Album Id": ("release_mbid", tags.release_mbid),
        "MusicBrainz Release Group Id": ("release_group_mbid", tags.release_group_mbid),
        # Kamp's Bandcamp provenance stamp (KAMP-523).
        "KAMP_SALE_ITEM_ID": ("sale_item_id", tags.sale_item_id),
    }
    for desc, (name, value) in txxx.items():
        if want(name, value):
            frames.add(id3.TXXX(encoding=3, desc=desc, text=[value]))
    if want("recording_mbid", tags.recording_mbid):
        frames.add(
            id3.UFID(owner="http://musicbrainz.org", data=tags.recording_mbid.encode())
        )
    frames.save(str(path), v2_version=4)
