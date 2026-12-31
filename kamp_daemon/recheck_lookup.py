"""Re-check's MusicBrainz lookup, in the preview child only (KAMP-863).

The import's lookup, over files already in the library: the same seam
(``KampMusicBrainzTagger.resolve``, by the files' release MBIDs when every
file claims one, else the search), the same failure mapping
(``pipeline_impl._lookup_outcome``) and the same reading of the result
(``pipeline_impl._match_inputs``), so a Re-check weighs a release exactly as
an import of the same files would.

Only the preview child imports this module (it loads musicbrainzngs). The
API process and the apply child never do: the apply re-plans from the
:class:`~kamp_core.recheck_lookup_types.RecheckLookup` this returns.

The hints are the files' own tags, with the track and disc numbers the
local repair would write applied in memory (KAMP-837's
``_with_repaired_positions``, without writing anything first): a preview
writes nothing.
"""

from __future__ import annotations

import dataclasses
from pathlib import Path

from kamp_core.album_normalizer import copy_key
from kamp_core.recheck import RecheckPlan, RecheckUnit
from kamp_core.recheck_lookup_types import RecheckLookup

from . import pipeline_impl
from .ext.builtin.musicbrainz import KampMusicBrainzTagger, Resolution
from .ext.context import KampGround, PlaybackSnapshot
from .ext.types import TrackMetadata
from .tagger import TaggingError, read_release_mbids, read_track_metadata_from_file

_POSITION_FIELDS = ("track_number", "disc_number")


def _hints(unit: RecheckUnit, local: RecheckPlan) -> list[TrackMetadata]:
    """Each file's tags, with the local plan's track and disc numbers."""
    root = Path(unit.root)
    positions: dict[str, dict[str, int]] = {}
    for p in local.changes:
        if p.field in _POSITION_FIELDS and isinstance(p.new, int):
            positions.setdefault(p.rel_path, {})[p.field] = p.new
    out = []
    for rel in unit.files:
        hint = read_track_metadata_from_file(root / rel)
        mine = positions.get(rel, {})
        out.append(
            dataclasses.replace(
                hint,
                track_number=mine.get("track_number", hint.track_number),
                disc_number=mine.get("disc_number", hint.disc_number),
            )
        )
    return out


def _claimed(unit: RecheckUnit) -> list[str] | None:
    """The files' release MBIDs when every file claims one, else None."""
    root = Path(unit.root)
    mbids = [read_release_mbids(root / rel)[0] for rel in unit.files]
    return mbids if mbids and all(mbids) else None


def lookup_unit(unit: RecheckUnit, local: RecheckPlan) -> RecheckLookup:
    """Ask MusicBrainz about *unit*; *local* is its local-only plan.

    Never raises for a lookup failure: that is a hold, with how it ended
    (``none``, ``failed`` or ``refused``), as for an import.
    """
    resolution: Resolution | None = None
    try:
        resolution = KampMusicBrainzTagger(
            KampGround(playback=PlaybackSnapshot(), library_tracks=[])
        ).resolve(
            _hints(unit, local),
            copy_keys=[copy_key(rel) for rel in unit.files],
            claimed_mbids=_claimed(unit),
        )
    except (TaggingError, ValueError, RuntimeError) as exc:
        outcome = pipeline_impl._lookup_outcome(exc)
        return RecheckLookup(lookup=outcome, musicbrainz_available=outcome != "failed")
    match = pipeline_impl._match_inputs(resolution, list(unit.files))
    if match.ranking is None:
        return RecheckLookup()
    return RecheckLookup(
        ranking=match.ranking,
        release=match.release,
        source=match.source,
        pairing=match.pairing,
        candidates=tuple(pipeline_impl._candidates(resolution.choice, match.ranking)),
    )
