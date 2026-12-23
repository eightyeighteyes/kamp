"""Find, copy and hash the read-only source fixture (KAMP-834).

The source (the user's Soulseek test set by default) is only ever read. The
run copies each album folder twice: an untouched ``original`` copy (the
"original" state is read from it) and a ``watch`` copy that is stamped and
handed to Kamp. Every source file is hashed while it is copied and hashed
again at the end; any difference fails the run.

Finder rewrites ``.DS_Store`` while the user browses, so it and
``Thumbs.db`` are left out of the strict manifest (and not copied).

Album keys are ``NNN - <album folder>``: never the uploader folder, so no
uploader name reaches a report.
"""

from __future__ import annotations

import fnmatch
import hashlib
from dataclasses import dataclass
from pathlib import Path

#: The fixture KAMP-834 measured: album folders at depth 2 and audio files.
FIXTURE_IDENTITY = {"items": 132, ".mp3": 1662, ".flac": 22}

#: Files the OS rewrites on its own; outside the strict manifest.
VOLATILE_NAMES = frozenset({".DS_Store", "Thumbs.db"})

DEFAULT_SOURCE = Path.home() / "Soulseek Downloads" / "__kamp-tag-test"

#: (sha256, size, mtime_ns) per file, keyed by path relative to the source.
Manifest = dict[str, tuple[str, int, int]]


class SourceChanged(AssertionError):
    """The read-only source differs from its manifest at the start."""


@dataclass(frozen=True)
class AlbumItem:
    """One album folder of the source and where its copies go."""

    index: int
    source: Path  # absolute
    rel: str  # relative to the source root ("uploader/album")

    @property
    def key(self) -> str:
        return f"{self.index:03d} - {self.source.name}"


def find_albums(root: Path, pattern: str = "", limit: int = 0) -> list[AlbumItem]:
    """Album folders at depth 2 (uploader/album), sorted, optionally filtered.

    A disc subfolder stays inside its album (Kamp's extractor walks the item
    recursively). *pattern* is an fnmatch glob over the album folder name.
    """
    albums: list[Path] = []
    for uploader in sorted(p for p in root.iterdir() if p.is_dir()):
        albums.extend(sorted(p for p in uploader.iterdir() if p.is_dir()))
    items = [
        AlbumItem(i, a, a.relative_to(root).as_posix())
        for i, a in enumerate(albums, start=1)
    ]
    if pattern:
        items = [it for it in items if fnmatch.fnmatch(it.source.name, pattern)]
    return items[:limit] if limit else items


def _hash_copy(src: Path, dests: list[Path]) -> tuple[str, int, int]:
    st = src.stat()
    digest = hashlib.sha256()
    outs = []
    for d in dests:
        d.parent.mkdir(parents=True, exist_ok=True)
        outs.append(open(d, "wb"))
    try:
        with open(src, "rb") as fh:
            while chunk := fh.read(1 << 20):
                digest.update(chunk)
                for out in outs:
                    out.write(chunk)
    finally:
        for out in outs:
            out.close()
    return digest.hexdigest(), st.st_size, st.st_mtime_ns


def copy_album(item: AlbumItem, original: Path, watch: Path | None) -> Manifest:
    """Copy one album to ``original/<key>`` and ``watch/<key>``, hashing.

    *watch* None makes only the untouched copy (the ``--transform`` mode
    never runs Kamp, so it has no working copy). Returns the manifest of
    what was read, keyed by source-relative path.
    """
    roots = [original] if watch is None else [original, watch]
    manifest: Manifest = {}
    for path in sorted(item.source.rglob("*")):
        if not path.is_file() or path.name in VOLATILE_NAMES:
            continue
        inner = path.relative_to(item.source)
        manifest[f"{item.rel}/{inner.as_posix()}"] = _hash_copy(
            path, [root / item.key / inner for root in roots]
        )
    return manifest


def hash_tree(root: Path, items: list[AlbumItem]) -> Manifest:
    """The same manifest as :func:`copy_album`, from the source alone."""
    manifest: Manifest = {}
    for item in items:
        for path in sorted(item.source.rglob("*")):
            if not path.is_file() or path.name in VOLATILE_NAMES:
                continue
            st = path.stat()
            digest = hashlib.sha256()
            with open(path, "rb") as fh:
                while chunk := fh.read(1 << 20):
                    digest.update(chunk)
            rel = f"{item.rel}/{path.relative_to(item.source).as_posix()}"
            manifest[rel] = (digest.hexdigest(), st.st_size, st.st_mtime_ns)
    return manifest


def manifest_changes(before: Manifest, after: Manifest) -> list[str]:
    """Paths added, removed or changed (content, size or mtime)."""
    changes = [f"removed {p}" for p in sorted(before.keys() - after.keys())]
    changes += [f"added {p}" for p in sorted(after.keys() - before.keys())]
    changes += [
        f"changed {p}"
        for p in sorted(before.keys() & after.keys())
        if before[p] != after[p]
    ]
    return changes


def fixture_counts(items: list[AlbumItem]) -> dict[str, int]:
    """Album folders and audio files per suffix, for the identity check."""
    counts = {"items": len(items), ".mp3": 0, ".flac": 0}
    for item in items:
        for path in item.source.rglob("*"):
            suffix = path.suffix.lower()
            if suffix in counts and path.is_file():
                counts[suffix] += 1
    return counts
