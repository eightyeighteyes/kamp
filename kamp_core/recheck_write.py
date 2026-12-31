"""Re-check's writer: local patches and MusicBrainz values into the files (KAMP-863).

Runs in the apply child (``kamp_daemon.recheck_worker``) or, for tests, in
process. It never imports musicbrainzngs: the MusicBrainz values come from
the preview's cached lookup, already decided, and go through Kamp's own
tag writers (``tag_writer`` for the local patches, ``curation_undo.write_files``
for the ``tracks`` columns, the same writer the Review API's accept uses),
so a Re-check's MusicBrainz write is exactly what an accept writes.

Imported lazily by ``recheck.apply_unit``, never at ``recheck`` import time:
this module imports ``library`` (and ``curation_undo``, which does too), and
``library`` imports ``recheck``.

Per file: read it as the scanner would (the review's previous values),
write the local patches, then the MusicBrainz values, and read it back.
``mb_written`` comes from that read-back, never from what was meant
(KAMP-862's rule), so a write that landed only partly records only what
landed. One missing, empty or unwritable file fails that file only.
"""

from __future__ import annotations

import logging
from collections import defaultdict
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any, Sequence

from mutagen._util import MutagenError

from .curation_proposal import same_value
from .curation_undo import write_files
from .library import read_indexable_track
from .tag_writer import TagWriteRefused, apply_patches_to_files

if TYPE_CHECKING:  # pragma: no cover - types only
    from .album_normalizer import TagPatch
    from .recheck import MbChange

logger = logging.getLogger(__name__)


@dataclass
class WriteReport:
    """What :func:`write_plan` did, per rel path."""

    written: dict[str, tuple[str, ...]] = field(default_factory=dict)
    mb_written: dict[str, tuple[str, ...]] = field(default_factory=dict)
    failed: dict[str, str] = field(default_factory=dict)
    #: Each touched file as the scanner read it before any write.
    baselines: dict[str, Any] = field(default_factory=dict)
    #: The same after the writes (None: unreadable now).
    rereads: dict[str, Any] = field(default_factory=dict)


def write_plan(
    root: Path, local: Sequence["TagPatch"], mb: Sequence["MbChange"]
) -> WriteReport:
    """Write *local* then *mb* under *root*; never raises for a file problem."""
    report = WriteReport()
    rels = sorted({p.rel_path for p in local} | {c.rel_path for c in mb})
    for rel in rels:
        report.baselines[rel] = read_indexable_track(root / rel)

    written: dict[str, list[str]] = defaultdict(list)
    applied = apply_patches_to_files(root, list(local))
    for rel, result in applied.results.items():
        written[rel].extend(result.written)
    report.failed.update(applied.failed)

    by_file: dict[str, list["MbChange"]] = defaultdict(list)
    for c in mb:
        by_file[c.rel_path].append(c)
    for rel, changes in sorted(by_file.items()):
        path = root / rel
        if rel in report.failed:
            continue  # the local write already refused this file
        try:
            write_files(path, {c.column: c.new for c in changes})
        except (FileNotFoundError, TagWriteRefused) as exc:
            report.failed[rel] = f"{type(exc).__name__}: {exc}"
        except (OSError, MutagenError, ValueError) as exc:
            # A write may have landed before the error: the read-back below
            # records what is on disk.
            logger.warning("Re-check: writing %s failed", path, exc_info=True)
            report.failed[rel] = f"{type(exc).__name__}: {exc}"
        reread = read_indexable_track(path)
        landed = tuple(
            c.field
            for c in changes
            if reread is not None
            and same_value(c.column, getattr(reread, c.column), c.new)
        )
        if landed:
            report.mb_written[rel] = landed
            written[rel].extend(landed)
        if len(landed) < len(changes) and rel not in report.failed:
            report.failed[rel] = "Some MusicBrainz values did not read back"

    for rel in rels:
        report.rereads[rel] = read_indexable_track(root / rel)
    report.written = {rel: tuple(fields) for rel, fields in written.items() if fields}
    return report
