"""KAMP-847 harness child: what the synthetic files say, for the Node driver.

    python -m scripts.harness.examples.kamp847_files tags <album dir>
    python -m scripts.harness.examples.kamp847_files title <file> <new title>

``tags`` prints one JSON object per track file, in name order: the tags Kamp's
own scanner reads, the detail fields a batch edit writes (KAMP-851), a hash of
the bytes, and the mtime. ``title`` edits one file
the way another tagger would, behind Kamp's back.
"""

from __future__ import annotations

import hashlib
import json
import sys
from pathlib import Path
from typing import Any


def read(path: Path) -> dict[str, Any]:
    from kamp_core.library import _read_tags
    from kamp_core.tag_reader import read_track_tags

    track = _read_tags(path)
    if track is None:
        raise SystemExit(f"{path} can't be read")
    return {
        "tags": {
            "title": track.title,
            "artist": track.artist,
            "album": track.album,
            "album_artist": track.album_artist,
            "date": track.release_date,
            "release": track.mb_release_id,
            "recording": track.mb_recording_id,
            "number": track.track_number,
            "disc": track.disc_number,
        },
        # Apart from "tags", which other drivers compare whole.
        "details": {
            # The tag itself: the scanner reads a missing disc as 1.
            "disc_tag": read_track_tags(path).disc_number,
            "disc_total": track.disc_total,
            "track_total": track.track_total,
            "original_date": track.original_date,
            "compilation": track.compilation,
            "release_group": track.mb_release_group_id,
            "artist_ids": track.mb_artist_ids,
            "composer": track.composer,
        },
        # As text: a 64-bit mtime does not survive a JavaScript number.
        "mtime": str(path.stat().st_mtime_ns),
        "sha": hashlib.sha256(path.read_bytes()).hexdigest(),
    }


def main(argv: list[str]) -> int:
    if argv[0] == "title":
        from kamp_core.library import write_title_to_file

        write_title_to_file(Path(argv[1]), argv[2])
        return 0
    print(json.dumps([read(p) for p in sorted(Path(argv[1]).glob("*.mp3"))]))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
