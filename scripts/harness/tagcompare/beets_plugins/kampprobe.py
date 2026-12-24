"""kampprobe: record what beets decided for each album (KAMP-854).

Loaded by beets from a scratch copy (``pluginpath``), inside the beets
venv, never by the harness. On ``import_task_choice`` (sent for every task
once the choice is made, quiet mode included) it appends one JSON line to
``$KAMP_BEETS_PROBE_LOG``: the task's source folders, the recommendation,
the action, the chosen release, and the top candidates with their distance
and penalty names, so Q1/Q2/Q3 of the KAMP-854 findings can be measured
after the user's online fill.

Attribute names are from beets 2.15.0's public source
(``beets/importer/tasks.py``: ``candidates``, ``rec``, ``match``,
``choice_flag``, ``paths``; ``beets/autotag/match.py``: ``AlbumMatch``
``distance``/``info``/``extra_items``/``extra_tracks``, ``Distance.keys()``,
``Recommendation``), checked against the installed 2.15.0 and its e2e
(a record per control album). Every read is defensive, so an attribute a
future beets renames shows up as a null, not a crash.
"""

from __future__ import annotations

import json
import os
import time
from typing import Any

from beets.plugins import BeetsPlugin

#: Candidates recorded per task (beets' default search_limit is 5).
TOP_N = 5


def _name(value: Any) -> str | None:
    if value is None:
        return None
    return str(getattr(value, "name", value))


def _distance(match: Any) -> float | None:
    try:
        return float(match.distance)
    except Exception:  # noqa: BLE001 - defensive, see module docstring
        return None


def _penalties(match: Any) -> list[str]:
    try:
        return sorted(str(k) for k in match.distance.keys())
    except Exception:  # noqa: BLE001
        return []


def _candidate(match: Any) -> dict[str, Any]:
    info = getattr(match, "info", None)
    tracks = getattr(info, "tracks", None) or []
    return {
        "id": getattr(info, "album_id", None),
        "album": getattr(info, "album", None),
        "distance": _distance(match),
        "penalties": _penalties(match),
        "tracks": len(tracks),
        # Q3: a release with no track lengths gets no length penalty or
        # credit, which shifts the weight onto the other fields.
        "tracks_without_length": sum(
            1 for t in tracks if not getattr(t, "length", None)
        ),
        "extra_items": len(getattr(match, "extra_items", None) or []),
        "extra_tracks": len(getattr(match, "extra_tracks", None) or []),
    }


class KampProbe(BeetsPlugin):  # type: ignore[misc]
    def __init__(self) -> None:
        super().__init__()
        self.register_listener("import_task_choice", self.on_choice)

    def on_choice(self, session: Any, task: Any) -> None:
        candidates = list(getattr(task, "candidates", None) or [])[:TOP_N]
        match = getattr(task, "match", None)
        record = {
            "event": "choice",
            "task_paths": [os.fsdecode(p) for p in getattr(task, "paths", [])],
            "items": len(getattr(task, "items", None) or []),
            "rec": _name(getattr(task, "rec", None)),
            "choice": _name(getattr(task, "choice_flag", None)),
            "chosen": getattr(getattr(match, "info", None), "album_id", None),
            "distance": _distance(match) if match is not None else None,
            "candidates": [_candidate(c) for c in candidates],
            # Wall clock, to line the album up with the cache server's
            # request log: a 5xx before this record belongs to this album.
            "t": time.time(),
        }
        path = os.environ.get("KAMP_BEETS_PROBE_LOG")
        if path:
            with open(path, "a", encoding="utf-8") as fh:
                fh.write(json.dumps(record, sort_keys=True) + "\n")
