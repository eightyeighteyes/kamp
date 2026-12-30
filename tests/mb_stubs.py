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

from typing import Any, Callable, ContextManager, Mapping, Sequence
from unittest.mock import MagicMock, patch

from kamp_core.release_scoring import rank_releases
from kamp_daemon.ext.builtin.musicbrainz import (
    KampMusicBrainzTagger,
    Resolution,
    _apply_release,
    match_release_tracks,
    observed_tracks,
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
    release: dict[str, Any] | None = None,
    source: str = "recordings",
) -> ContextManager[MagicMock]:
    """Patch ``KampMusicBrainzTagger.resolve``; the mock records each call.

    By default it returns a real :class:`Resolution` of *enriched* (which may
    be ``[]``), with *choice* or a minimal choice and no matches. *raises*
    raises instead. *side_effect* is called with ``(self, tracks,
    copy_keys)`` and returns a Resolution or a list of tracks (wrapped), for
    a spy that must see the tracks as they were at call time. The mock
    records ``claimed_mbids`` (KAMP-862) in each call's kwargs.

    *release* (a hydrated release dict, e.g. :func:`raw_release`) returns
    the fully real :func:`resolution_for` of the tracks the pipeline asked
    with, ranked as *source* chose it: what KAMP-862's evidence decision
    needs. A Resolution with no ranking (the other modes) is held.
    """
    given = list(enriched or [])

    def fake(
        self: KampMusicBrainzTagger,
        tracks: list[TrackMetadata],
        copy_keys: Sequence[str] | None = None,
        *,
        claimed_mbids: Sequence[str] | None = None,
    ) -> Resolution:
        if raises is not None:
            raise raises
        if release is not None:
            return resolution_for(release, tracks, copy_keys, source=source)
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
    raw: dict[str, Any] | None = None,
    source: str = "recordings",
) -> ContextManager[MagicMock]:
    """Patch ``tagger.choose_release``, the lookup ``resolve`` calls.

    Returns *choice*, or ``ReleaseChoice(release)``. *side_effect* is called
    with the observed tracks and returns a ReleaseChoice or a ReleaseInfo
    (wrapped), for a spy on the lookup's arguments. *raw* (a hydrated
    release dict, e.g. :func:`raw_release`) returns :func:`ranked_choice`
    of it against the observed tracks: a choice KAMP-862's evidence decision
    can weigh (a bare ReleaseInfo has no ranking, so it is held).
    """
    given = [release is not None, choice is not None, raw is not None]
    if sum(given) != 1 and side_effect is None:
        raise ValueError(
            "stub_choose takes a release, a choice, a raw release or a side_effect"
        )

    def fake(tracks: Any) -> ReleaseChoice:
        if raw is not None:
            return ranked_choice(raw, tracks, source=source)
        if side_effect is not None:
            out = side_effect(tracks)
            return out if isinstance(out, ReleaseChoice) else ReleaseChoice(out)
        if choice is not None:
            return choice
        assert release is not None
        return ReleaseChoice(release)

    return patch("kamp_daemon.tagger.choose_release", side_effect=fake)


def ranked_choice(
    raw_release: dict[str, Any], observed: Any, *, source: str = "recordings"
) -> ReleaseChoice:
    """The choice a lookup path makes of one hydrated release: parsed, and
    ranked against the *observed* tracks, as ``_ranked_choice``
    builds it (KAMP-861)."""
    return ReleaseChoice(
        _parse_release(raw_release),
        rank_releases(list(observed), [raw_release]),
        source,
        raw_release,
    )


def resolution_for(
    raw_release: dict[str, Any],
    tracks: Sequence[TrackMetadata],
    copy_keys: Sequence[str] | None = None,
    *,
    source: str = "",
) -> Resolution:
    """A fully real Resolution of *tracks* against a hydrated release dict,
    for a test that needs real matches (KAMP-862's evidence step).

    With a *source* the choice also carries the real ranking of that one
    release against *tracks*, as every lookup path gives it (KAMP-861), so
    the pipeline's evidence step can decide from it."""
    release = _parse_release(raw_release)
    matches = match_release_tracks(tracks, release, copy_keys)
    ranking = rank_releases(observed_tracks(tracks), [raw_release]) if source else None
    return Resolution(
        ReleaseChoice(release, ranking, source, raw_release),
        matches,
        [_apply_release(t, release, m) for t, m in zip(tracks, matches)],
    )


def raw_release(
    mbid: str,
    *,
    title: str,
    artist: str,
    media: Sequence[Sequence[str | Mapping[str, Any]]],
    date: str = "",
    rg_mbid: str = "",
    original_date: str = "",
    label: str = "",
    fmt: str = "Digital Media",
) -> dict[str, Any]:
    """A hydrated release dict in musicbrainzngs's shape (KAMP-862).

    *media* is one list per disc; each track is its title, or a mapping
    with ``title`` and optionally ``length`` (seconds), ``artist``
    (the track's own credit) and ``recording`` (its id, default
    ``rec-<n>`` on a one-disc release, ``rec-<disc>-<n>`` otherwise).
    ``artist-credits`` is always included, as every product lookup asks
    (KAMP-866).
    """
    media_list = []
    for disc, tracks in enumerate(media, start=1):
        rows = []
        for n, spec in enumerate(tracks, start=1):
            t: Mapping[str, Any] = {"title": spec} if isinstance(spec, str) else spec
            rec_id = t.get("recording") or (
                f"rec-{n}" if len(media) == 1 else f"rec-{disc}-{n}"
            )
            recording: dict[str, Any] = {"id": rec_id, "title": t["title"]}
            row: dict[str, Any] = {
                "number": str(n),
                "position": str(n),
                "recording": recording,
            }
            if t.get("length") is not None:
                row["length"] = str(int(float(t["length"]) * 1000))
                recording["length"] = row["length"]
            credit = t.get("artist")
            if credit:
                row["artist-credit"] = [{"artist": {"name": credit}, "name": credit}]
                row["artist-credit-phrase"] = credit
            rows.append(row)
        media_list.append(
            {
                "position": str(disc),
                "format": fmt,
                "track-count": len(rows),
                "track-list": rows,
            }
        )
    raw: dict[str, Any] = {
        "id": mbid,
        "title": title,
        "date": date,
        "artist-credit": [{"artist": {"name": artist}, "name": artist}],
        "artist-credit-phrase": artist,
        "release-group": {"id": rg_mbid, "first-release-date": original_date},
        "medium-list": media_list,
    }
    if label:
        raw["label-info-list"] = [{"label": {"name": label}}]
    return raw
