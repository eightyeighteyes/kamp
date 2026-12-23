"""The Re-check side of a ``--recheck`` run: one guarded child (KAMP-838).

Started as ``python recheck_child.py <config.json>`` under ``harness_env``,
with the branch tree under test first on the path. Re-check is local only,
so this child allows **no** network port at all (``child.py``'s guards with
an empty allowlist) and proves it with the same self-test before any Kamp
code runs.

For each library in the config (``name``, ``library``, ``db``): build the
units from the scratch DB, plan every unit, apply each plan's token (unless
``preview``), rescan, dump ``tracks``/``albums``; then bump every audio
file's mtime, rescan, and dump again (KAMP-759: the two dumps must match);
then plan every unit again (a second pass must propose nothing). Results go
to ``<out>/recheck-<name>.json``.
"""

from __future__ import annotations

import importlib
import json
import os
import sqlite3
import sys
from pathlib import Path
from typing import Any

# child.py sits beside this script (run by path, so its folder is on
# sys.path): one copy of the guards and the self-test.
_child: Any = importlib.import_module("child")

_AUDIO = (".mp3", ".flac", ".ogg", ".m4a")


def _dump(db: Path) -> dict[str, Any]:
    """Tag-derived columns only: file_mtime and art_version move with mtime."""
    conn = sqlite3.connect(db)
    try:
        tracks = conn.execute(
            "SELECT id, album_id, title, artist, album_artist, album,"
            " release_date, track_number, disc_number FROM tracks ORDER BY id"
        ).fetchall()
        albums = conn.execute(
            "SELECT id, album_artist, album, release_date, favorite"
            " FROM albums ORDER BY id"
        ).fetchall()
        empty = conn.execute(
            "SELECT COUNT(*) FROM albums a WHERE a.sale_item_id IS NULL AND NOT"
            " EXISTS (SELECT 1 FROM tracks t WHERE t.album_id = a.id)"
        ).fetchone()[0]
    finally:
        conn.close()
    return {"tracks": tracks, "albums": albums, "empty_albums": empty}


def _bump_mtimes(root: Path) -> int:
    count = 0
    for path in sorted(root.rglob("*")):
        if path.is_file() and path.suffix.lower() in _AUDIO:
            st = path.stat()
            os.utime(path, ns=(st.st_atime_ns, st.st_mtime_ns + 2_000_000_000))
            count += 1
    return count


def recheck_library(lib: dict[str, Any], preview: bool) -> dict[str, Any]:
    from kamp_core.library import LibraryIndex, LibraryScanner
    from kamp_core.recheck import apply_unit, build_units, plan_unit, to_json

    library, db = Path(lib["library"]), Path(lib["db"])
    index = LibraryIndex(db)
    try:
        scanner = LibraryScanner(index)
        scanner.scan(library)  # in place: the first index; imported: a no-op
        before = _dump(db)
        units = []
        for unit in build_units(index.recheck_rows()):
            plan = plan_unit(unit)
            entry: dict[str, Any] = {"plan": to_json(plan)}
            if plan.changes and not preview:
                entry["result"] = to_json(apply_unit(unit, expected_token=plan.token))
            units.append(entry)
        scanner.scan(library)
        first = _dump(db)
        bumped = _bump_mtimes(library)
        scanner.scan(library)
        second = _dump(db)
        again = [to_json(plan_unit(u)) for u in build_units(index.recheck_rows())]
    finally:
        index.close()
    return {
        "name": lib["name"],
        "units": units,
        "albums_before": len(before["albums"]),
        "albums_after": len(first["albums"]),
        "empty_albums_after": first["empty_albums"],
        "db_stable_after_mtime_bump": first == second,
        "files_bumped": bumped,
        "second_pass_changes": sum(p["change_count"] for p in again),
    }


def main(config_path: str) -> int:
    cfg = json.loads(Path(config_path).read_text(encoding="utf-8"))
    if os.environ.get("KAMP_HARNESS") != "1" or not _child._marker_present():
        _child._fatal("the harness guard (sitecustomize) is not active in this process")
    # No port at all: Re-check never talks to anything.
    _child.install_port_guard(set())
    _child.install_requests_guard(0)
    leaks = _child.self_test(int(cfg["probe_port"]))
    if leaks:
        _child._fatal(f"network self-test failed, not refused: {leaks}")
    out = Path(cfg["out"])
    out.mkdir(parents=True, exist_ok=True)
    for lib in cfg["libraries"]:
        result = recheck_library(lib, bool(cfg.get("preview")))
        result["musicbrainzngs_loaded"] = "musicbrainzngs" in sys.modules
        (out / f"recheck-{lib['name']}.json").write_text(
            json.dumps(result, indent=1, default=str), encoding="utf-8"
        )
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1]))
