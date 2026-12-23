"""The harness id stamped on every working copy (KAMP-834).

Kamp moves and renames files, so the harness tells which library file came
from which source file by a tag it writes before Kamp runs: ``TXXX:
KAMP_HARNESS_ID`` (MP3), ``KAMP_HARNESS_ID`` (Vorbis comments) or a
freeform atom (M4A). Kamp's writers keep unknown frames, so the stamp
survives tagging; a file whose stamp is gone is reported as lost.

Only the working copy handed to Kamp is stamped. Saving through mutagen can
rewrite the tag (an ID3v2.3 tag keeps its version here, but frame order and
padding change, and an ID3v1-only file gains a v2 tag holding the same
values), so the ``original`` state is read from a separate, unstamped copy.

Standalone on purpose: the Kamp child imports this file as a top-level
module from a tree that may predate the harness, so it imports only
mutagen and the standard library.
"""

from __future__ import annotations

from pathlib import Path

import mutagen.flac
import mutagen.id3 as id3
import mutagen.mp4
import mutagen.oggvorbis

#: The tag name, in every format.
STAMP = "KAMP_HARNESS_ID"
_M4A_KEY = f"----:com.apple.iTunes:{STAMP}"


def read_stamp(path: Path) -> str:
    """The harness id on *path*, or "" when it has none or can't be read."""
    suffix = path.suffix.lower()
    try:
        if suffix == ".mp3":
            frame = id3.ID3(str(path)).get(f"TXXX:{STAMP}")
            return str(frame.text[0]) if frame is not None and frame.text else ""
        if suffix in (".flac", ".ogg"):
            audio: mutagen.flac.FLAC | mutagen.oggvorbis.OggVorbis = (
                mutagen.flac.FLAC(str(path))
                if suffix == ".flac"
                else mutagen.oggvorbis.OggVorbis(str(path))
            )
            values = audio.tags.get(STAMP) if audio.tags is not None else None
            return str(values[0]) if values else ""
        if suffix == ".m4a":
            mp4 = mutagen.mp4.MP4(str(path))
            raw = mp4.tags.get(_M4A_KEY) if mp4.tags is not None else None
            return bytes(raw[0]).decode("utf-8") if raw else ""
    except Exception:
        # Unreadable or tagless: the caller reports it as unstamped.
        return ""
    return ""


def write_stamp(path: Path, harness_id: str) -> None:
    """Stamp *path* with *harness_id*, keeping an ID3v2.3 tag at v2.3."""
    suffix = path.suffix.lower()
    if suffix == ".mp3":
        try:
            tags = id3.ID3(str(path))
        except Exception:
            # No ID3 header (ID3NoHeaderError is missing from the stubs).
            tags = id3.ID3()
        version = 3 if tags.version[:2] == (2, 3) else 4
        tags.add(id3.TXXX(encoding=3, desc=STAMP, text=[harness_id]))
        tags.save(str(path), v2_version=version)
    elif suffix in (".flac", ".ogg"):
        audio: mutagen.flac.FLAC | mutagen.oggvorbis.OggVorbis = (
            mutagen.flac.FLAC(str(path))
            if suffix == ".flac"
            else mutagen.oggvorbis.OggVorbis(str(path))
        )
        if audio.tags is None:
            audio.add_tags()
        assert audio.tags is not None
        audio.tags[STAMP] = [harness_id]
        audio.save()
    elif suffix == ".m4a":
        mp4 = mutagen.mp4.MP4(str(path))
        if mp4.tags is None:
            mp4.add_tags()
        assert mp4.tags is not None
        mp4.tags[_M4A_KEY] = [mutagen.mp4.MP4FreeForm(harness_id.encode("utf-8"))]
        mp4.save()
    else:
        raise ValueError(f"cannot stamp {path.suffix} files")
