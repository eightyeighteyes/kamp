"""Read a file's tags the way a player would, into a TrackTags (KAMP-834).

The reader itself lives in ``kamp_core.tag_reader`` since KAMP-836, which
repairs album tags on import from the same reads, so the harness measures
exactly what the pipeline decides on. Kamp's scanner reader drops what this
comparison is about: it reads "5/12" as 5, never reads disc numbers on the
pipeline path, and has two spellings of the recording id (KAMP-834 F5, F9,
F10).

The Kamp child never imports this module (it must run against a Kamp tree
that predates ``kamp_core.tag_reader``); only the harness parent does.
"""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path
from typing import Sequence

import mutagen.id3 as id3

from kamp_core.album_tags import TrackTags
from kamp_core.tag_reader import AUDIO_SUFFIXES, read_track_tags

from .stamp import STAMP

__all__ = [
    "AUDIO_SUFFIXES",
    "audio_files",
    "read_tags",
    "write_fake_mp3",
    "write_mp3_tags",
    "write_silent_mp3",
]


def read_tags(path: Path, rel_path: str, harness_id: str = "") -> TrackTags:
    """*path*'s tags; *rel_path* and *harness_id* name it in the report.

    *harness_id* defaults to the stamp on the file itself.
    """
    tags = read_track_tags(path, rel_path, id_tag=STAMP)
    return replace(tags, harness_id=harness_id) if harness_id else tags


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


#: MPEG-1 Layer III, 32 kbit/s, 44.1 kHz, mono: the smallest common CBR.
_SILENT_BITRATE = 32000
_SILENT_RATE = 44100
_SAMPLES_PER_FRAME = 1152


def write_silent_mp3(path: Path, length_ms: int) -> None:
    """A real CBR MP3 of silence, *length_ms* long (to one 26 ms frame).

    For beets (KAMP-854): it reads through mediafile, which uses
    ``mutagen.File`` and refuses :func:`write_fake_mp3`'s missing MPEG
    stream, and its matcher compares track lengths. Pure Python, no encoder:
    every frame is a header plus zeroed side info and data (silence), with
    the padding bit spread the way an encoder spreads it, so the average
    frame size gives mutagen's CBR length estimate the exact duration.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    frames = max(1, round(length_ms * _SILENT_RATE / (1000 * _SAMPLES_PER_FRAME)))
    numerator = 144 * _SILENT_BITRATE  # bytes per frame * sample rate
    base, step = divmod(numerator, _SILENT_RATE)
    out = bytearray()
    rest = 0
    for _ in range(frames):
        rest += step
        pad = 0
        if rest >= _SILENT_RATE:
            rest -= _SILENT_RATE
            pad = 1
        # FF FB: sync, MPEG-1, Layer III, no CRC. 0x10: bitrate index 1
        # (32 kbit/s), 44.1 kHz, padding bit. 0xC0: mono.
        header = bytes((0xFF, 0xFB, 0x10 | (pad << 1), 0xC0))
        out += header + bytes(base + pad - len(header))
    path.write_bytes(bytes(out))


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
