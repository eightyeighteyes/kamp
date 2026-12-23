"""Refuse any tag-compare path that could touch production (KAMP-834).

Runs first, before the harness creates anything. A run writes tags and moves
files, so a scratch dir that lands in the wrong place does real damage:

- under the state dir it shares the user's database;
- under the library it rewrites the user's music;
- under the watch folder the user's *running* daemon ingests it, moving the
  files into the real library and indexing them into the real database.

The library and watch folder come from ``--production-library`` /
``--production-watch``, or from the production ``settings`` table, read from
a byte copy that is deleted straight after (it may hold credentials). The
production database is never opened in place.

Comparison is on realpaths, case-folded on case-insensitive platforms
(macOS APFS, Windows): ``~/.Local/Share/Kamp`` is the production state dir
there, and a plain string check would let it through.
"""

from __future__ import annotations

import os
import sqlite3
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Mapping

from ..isolation import copy_state_files

#: Exit status of a guard refusal, matching the harness's other refusals.
EXIT_REFUSED = 3

#: Platforms whose default filesystem ignores case.
_CASE_INSENSITIVE = ("darwin", "win32")


@dataclass(frozen=True)
class ProductionPaths:
    """Where the user's real Kamp keeps state, music and incoming files.

    ``library`` and ``watch_folder`` are None when unknown (no production
    database yet); the state dir is always known.
    """

    state_dir: Path
    library: Path | None
    watch_folder: Path | None

    def named(self) -> list[tuple[str, Path]]:
        pairs: list[tuple[str, Path | None]] = [
            ("state dir", self.state_dir),
            ("library", self.library),
            ("watch folder", self.watch_folder),
        ]
        return [(label, p) for label, p in pairs if p is not None]


def _canon(path: Path, platform: str = sys.platform) -> Path:
    # realpath resolves every existing component, symlinks included, and
    # keeps a missing tail as typed, so a not-yet-created scratch dir under a
    # symlink into production still resolves into production.
    resolved = os.path.realpath(os.path.abspath(path))
    if platform in _CASE_INSENSITIVE:
        resolved = resolved.casefold()
    return Path(resolved)


def _relation(a: Path, b: Path) -> str | None:
    """How *a* overlaps *b*: "is", "is inside", "contains", or None."""
    ca, cb = _canon(a), _canon(b)
    if ca == cb:
        return "is"
    if ca.is_relative_to(cb):
        return "is inside"
    if cb.is_relative_to(ca):
        return "contains"
    return None


def check_run_paths(
    paths: Mapping[str, Path], production: ProductionPaths, source: Path
) -> list[str]:
    """Every reason the run's *paths* are unsafe; empty when they are safe.

    *paths* names each location the run will write (scratch root, cache,
    report). *source* is the read-only fixture; it must not live in the
    production library, and it must not overlap a path the run writes.
    """
    problems: list[str] = []
    for name, path in sorted(paths.items()):
        for label, prod in production.named():
            rel = _relation(path, prod)
            if rel is not None:
                problems.append(f"{name} {path} {rel} the production {label} {prod}")
        rel = _relation(path, source)
        if rel is not None:
            problems.append(f"{name} {path} {rel} the read-only source {source}")
    for label, prod in production.named():
        if label == "state dir":
            continue
        rel = _relation(source, prod)
        if rel is not None:
            problems.append(f"source {source} {rel} the production {label} {prod}")
    return problems


def read_production_paths(
    state_dir: Path, work: Path
) -> tuple[Path | None, Path | None]:
    """``(library, watch_folder)`` from the production settings, or Nones.

    Copies ``library.db`` and its sidecars as bytes into *work* (refused
    inside production by ``copy_state_files``), reads the two settings rows
    from the copy, and deletes the copy whatever happens.
    """
    if not (state_dir / "library.db").exists():
        return None, None
    copied = copy_state_files(state_dir, work)
    try:
        conn = sqlite3.connect(work / "library.db")
        try:
            rows = dict(
                conn.execute(
                    "SELECT key, value FROM settings WHERE key IN (?, ?)",
                    ("paths.library", "paths.watch_folder"),
                ).fetchall()
            )
        finally:
            conn.close()
    finally:
        # Only the files this function wrote, never a recursive delete: a
        # typo'd path must not become an rm -r (scripts/CLAUDE.md, KAMP-815).
        for path in [*copied, work / "library.db-journal"]:
            path.unlink(missing_ok=True)
        try:
            work.rmdir()
        except OSError:
            pass  # not empty: something else lives there; leave it
    library = rows.get("paths.library")
    watch = rows.get("paths.watch_folder")
    return (Path(library) if library else None, Path(watch) if watch else None)
