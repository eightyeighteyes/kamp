"""One way to stub the MusicBrainz lookup in tests (KAMP-874).

The pipeline reaches MusicBrainz through ``KampMusicBrainzTagger.resolve``
(choose a release, pair the files, apply it). Tests stub one of two layers:

- :func:`stub_resolve` replaces the whole seam, for pipeline tests that only
  need "the lookup returned these tracks" (or raised).
- :func:`stub_choose` replaces only ``tagger.choose_release``, so the real
  pairing and apply run on the release it returns.

``tests/test_no_stale_mb_stubs.py`` fails on any other stub of the lookup,
because a stub of a method the pipeline no longer calls passes vacuously.
"""

from __future__ import annotations

from typing import Any, Callable, ContextManager, Sequence
from unittest.mock import MagicMock, patch

from kamp_daemon.ext.builtin.musicbrainz import (
    KampMusicBrainzTagger,
    Resolution,
    _apply_release,
    match_release_tracks,
)
from kamp_daemon.ext.types import TrackMetadata
from kamp_daemon.tagger import ReleaseChoice, ReleaseInfo, _parse_release


def _choice_for(enriched: Sequence[TrackMetadata]) -> ReleaseChoice:
    """A minimal choice naming the release the stubbed tracks carry."""
    first = enriched[0] if enriched else TrackMetadata("", "", "", "", "", 0, "")
    return ReleaseChoice(
        ReleaseInfo(
            mbid=first.release_mbid,
            release_group_mbid=first.release_group_mbid,
            title=first.album,
            artist=first.album_artist,
            album_artist=first.album_artist,
            release_date=first.release_date,
            tracks={},
        )
    )


def stub_resolve(
    *,
    enriched: Sequence[TrackMetadata] | None = None,
    raises: BaseException | None = None,
    choice: ReleaseChoice | None = None,
    side_effect: Callable[..., Resolution | list[TrackMetadata]] | None = None,
) -> ContextManager[MagicMock]:
    """Patch ``KampMusicBrainzTagger.resolve``; the mock records each call.

    By default it returns a real :class:`Resolution` of *enriched* (which may
    be ``[]``), with *choice* or a minimal choice and no matches. *raises*
    raises instead. *side_effect* is called with ``(self, tracks,
    copy_keys)`` and returns a Resolution or a list of tracks (wrapped), for
    a spy that must see the tracks as they were at call time.
    """
    given = list(enriched or [])

    def fake(
        self: KampMusicBrainzTagger,
        tracks: list[TrackMetadata],
        copy_keys: Sequence[str] | None = None,
    ) -> Resolution:
        if raises is not None:
            raise raises
        if side_effect is not None:
            out = side_effect(self, tracks, copy_keys)
            if isinstance(out, Resolution):
                return out
            return Resolution(choice or _choice_for(out), [None] * len(out), list(out))
        return Resolution(choice or _choice_for(given), [None] * len(given), given)

    return patch.object(
        KampMusicBrainzTagger, "resolve", autospec=True, side_effect=fake
    )


def stub_choose(
    release: ReleaseInfo | None = None,
    *,
    choice: ReleaseChoice | None = None,
    side_effect: Callable[..., ReleaseChoice | ReleaseInfo] | None = None,
) -> ContextManager[MagicMock]:
    """Patch ``tagger.choose_release``, the lookup ``resolve`` calls.

    Returns *choice*, or ``ReleaseChoice(release)``. *side_effect* is called
    with the observed tracks and returns a ReleaseChoice or a ReleaseInfo
    (wrapped), for a spy on the lookup's arguments.
    """
    if (release is None) == (choice is None) and side_effect is None:
        raise ValueError("stub_choose takes a release, a choice or a side_effect")

    def fake(tracks: Any) -> ReleaseChoice:
        if side_effect is not None:
            out = side_effect(tracks)
            return out if isinstance(out, ReleaseChoice) else ReleaseChoice(out)
        if choice is not None:
            return choice
        assert release is not None
        return ReleaseChoice(release)

    return patch("kamp_daemon.tagger.choose_release", side_effect=fake)


def resolution_for(
    raw_release: dict[str, Any],
    tracks: Sequence[TrackMetadata],
    copy_keys: Sequence[str] | None = None,
) -> Resolution:
    """A fully real Resolution of *tracks* against a hydrated release dict,
    for a test that needs real matches (KAMP-862's evidence step)."""
    release = _parse_release(raw_release)
    matches = match_release_tracks(tracks, release, copy_keys)
    return Resolution(
        ReleaseChoice(release, best_raw=raw_release),
        matches,
        [_apply_release(t, release, m) for t, m in zip(tracks, matches)],
    )
