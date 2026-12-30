"""KAMP-837: the builtin MusicBrainz tagger matches files by (disc, track).

Pure: ``tagger.choose_release`` is replaced with a fixed release
(``tests/mb_stubs.stub_choose``), so nothing here reaches MusicBrainz.
"""

from __future__ import annotations

import dataclasses
from typing import Any, Sequence, cast
from unittest.mock import call, patch

import pytest

from kamp_daemon import tagger
from kamp_daemon.ext.builtin.musicbrainz import (
    KampMusicBrainzTagger,
    _apply_release,
    match_release_tracks,
    observed_tracks,
)
from kamp_daemon.ext.context import KampGround, PlaybackSnapshot
from kamp_daemon.ext.types import TrackMetadata
from kamp_daemon.tagger import ReleaseChoice, ReleaseInfo, TrackInfo
from tests.mb_stubs import resolution_for, stub_choose


def _release(
    media: list[list[str]],
    *,
    artist: str = "Duo Example",
    title: str = "Two Disc Set",
    original_date: str = "1999-04-01",
) -> ReleaseInfo:
    tracks = {}
    for disc, titles in enumerate(media, start=1):
        for n, t in enumerate(titles, start=1):
            tracks[f"{disc}-{n}"] = TrackInfo(
                number=n,
                disc=disc,
                title=t,
                recording_mbid=f"rec-{disc}-{n}",
                total_tracks=len(titles),
            )
    return ReleaseInfo(
        mbid="rel",
        release_group_mbid="rg",
        title=title,
        artist=artist,
        album_artist=artist,
        release_date="2001-10-22",
        tracks=tracks,
        original_date=original_date,
        total_discs=len(media),
    )


TWO_DISCS = _release([["One A", "One B", "One C"], ["Two A", "Two B"]])
ONE_DISC = _release([["Solo A", "Solo B", "Solo C"]], title="Solo")


def _hint(n: int, disc: int = 0, **kw: Any) -> TrackMetadata:
    base: dict[str, Any] = {
        "title": kw.pop("title", f"file {disc}-{n}"),
        "artist": "Duo Example",
        "album": "Two Disc Set",
        "album_artist": "Duo Example",
        "release_date": "",
        "track_number": n,
        "mbid": "",
        "disc_number": disc,
    }
    base.update(kw)
    return TrackMetadata(**base)


def _tag(
    tracks: list[TrackMetadata],
    release: ReleaseInfo,
    copy_keys: list[str] | None = None,
) -> list[TrackMetadata]:
    ctx = KampGround(playback=PlaybackSnapshot(), library_tracks=[])
    with stub_choose(release):
        return KampMusicBrainzTagger(ctx).tag_release(tracks, copy_keys=copy_keys)


def _keys(matches: list[TrackInfo | None]) -> list[str | None]:
    return [f"{m.disc}-{m.number}" if m else None for m in matches]


# ---------------------------------------------------------------- red


def test_a_disc_two_track_takes_disc_two_metadata() -> None:
    # Red on main: disc 2's track 1 took disc 1's title and recording id.
    out = _tag([_hint(1, 1), _hint(1, 2), _hint(2, 2)], TWO_DISCS)
    assert [t.title for t in out] == ["One A", "Two A", "Two B"]
    assert [t.mbid for t in out] == ["rec-1-1", "rec-2-1", "rec-2-2"]
    assert [t.disc_number for t in out] == [1, 2, 2]
    assert [t.total_discs for t in out] == [2, 2, 2]
    # Per-disc totals, from the release medium.
    assert [t.total_tracks for t in out] == [3, 2, 2]


def test_a_disc_the_release_does_not_have_stays_unmatched() -> None:
    # Red on main (fell back to any disc with that number).
    (out,) = _tag([_hint(1, 3, title="Bonus")], TWO_DISCS)
    assert (out.title, out.mbid, out.disc_number, out.track_number) == (
        "Bonus",
        "",
        3,
        1,
    )
    # Unknown: the file keeps its own totals (never "3/2").
    assert (out.total_tracks, out.total_discs) == (0, 0)


def test_repeated_numbers_without_discs_are_left_unmatched() -> None:
    # Red on main: both files numbered 1 took disc 1's "One A". With no disc
    # to tell them apart, a wrong title is worse than none.
    out = _tag([_hint(1, title="x"), _hint(1, title="y")], TWO_DISCS)
    assert [(t.title, t.mbid) for t in out] == [("x", ""), ("y", "")]
    assert [t.disc_number for t in out] == [0, 0]
    assert [t.total_discs for t in out] == [0, 0]


def test_two_files_resolving_to_one_release_track_are_both_unmatched() -> None:
    # Red on main: both took "Solo A". Two different files on one release
    # position means at least one is wrong, and we can't tell which.
    out = _tag([_hint(1, title="a"), _hint(1, title="b")], ONE_DISC)
    assert [(t.title, t.mbid) for t in out] == [("a", ""), ("b", "")]


def test_the_release_supplies_original_date_and_totals() -> None:
    # Red on main: neither was carried past the extension boundary.
    (out,) = _tag([_hint(2, 1)], ONE_DISC)
    assert out.original_date == "1999-04-01"
    assert (out.total_tracks, out.total_discs, out.disc_number) == (3, 1, 1)


# ---------------------------------------------------------------- guards


def test_a_single_disc_rip_against_a_two_disc_release_keeps_disc_one() -> None:
    # Guard (passes on main): no file says a disc and the numbers are unique,
    # so this is the old disc-1 mapping (release choice is sprint 2's).
    out = _tag([_hint(1), _hint(2), _hint(3)], TWO_DISCS)
    assert [t.title for t in out] == ["One A", "One B", "One C"]
    # New (main never set a disc): the matched disc is carried.
    assert [t.disc_number for t in out] == [1, 1, 1]
    assert _keys(match_release_tracks([_hint(1), _hint(2)], TWO_DISCS)) == [
        "1-1",
        "1-2",
    ]


def test_an_odd_disc_tag_on_a_single_medium_release_still_matches() -> None:
    # Guard for the title (passes on main); new: the disc becomes the
    # release's disc 1 instead of the file's stray 2.
    (out,) = _tag([_hint(2, 2)], ONE_DISC)
    assert out.title == "Solo B"
    assert out.disc_number == 1


def test_flac_and_mp3_copies_of_one_track_both_match() -> None:
    # Guard (passes on main): copies share a path stem, so they are one
    # track twice, not two tracks claiming one position.
    hints = [_hint(1), _hint(1), _hint(2)]
    out = _tag(hints, ONE_DISC, copy_keys=["01 a", "01 a", "02 b"])
    assert [t.title for t in out] == ["Solo A", "Solo A", "Solo B"]
    # Without the copy keys the same input is a duplicate.
    assert _keys(match_release_tracks(hints, ONE_DISC)) == [None, None, "1-2"]


def test_an_unnumbered_track_is_never_matched_by_title() -> None:
    # Guard (passes on main): title-only matching is deferred.
    (out,) = _tag([_hint(0, title="Solo B")], ONE_DISC)
    assert (out.mbid, out.track_number) == ("", 0)


def test_a_track_artist_is_its_own_credit_else_the_files() -> None:
    # KAMP-866 (inverts KAMP-837's "still the release artist" guard): track 1
    # carries a credit and takes it; track 2 has none (a body without
    # credits) and keeps the file's artist, never "Various Artists".
    va = _release([["A", "B"]], artist="Various Artists", title="Mix")
    va.tracks["1-1"] = dataclasses.replace(va.tracks["1-1"], artist="Credited Act")
    out = _tag([_hint(1, artist="Alpha Act"), _hint(2, artist="Beta Act")], va)
    assert [t.artist for t in out] == ["Credited Act", "Beta Act"]
    assert {t.album_artist for t in out} == {"Various Artists"}


def test_copy_keys_must_line_up_with_the_tracks() -> None:
    with pytest.raises(ValueError):
        match_release_tracks([_hint(1)], ONE_DISC, copy_keys=["a", "b"])


# ---------------------------------------------------------------- album names


def _old_apply_release(original: TrackMetadata, release: ReleaseInfo) -> TrackMetadata:
    """The pre-837 ``_apply_release``, frozen."""
    track_info = release.tracks.get(f"1-{original.track_number}")
    if track_info is None:
        for info in release.tracks.values():
            if info.number == original.track_number:
                track_info = info
                break
    return dataclasses.replace(
        original,
        title=track_info.title if track_info and track_info.title else original.title,
        artist=release.artist,
        album=release.title,
        album_artist=release.album_artist,
        release_date=release.release_date,
        track_number=track_info.number if track_info else original.track_number,
        mbid=track_info.recording_mbid if track_info else "",
        release_mbid=release.mbid,
        release_group_mbid=release.release_group_mbid,
    )


VA = _release([["A", "B", "C"]], artist="Various Artists", title="Mix")
GATE_CASES = {
    "single artist, same names": ([_hint(1, 1), _hint(1, 2)], TWO_DISCS),
    "single artist, other album": ([_hint(1, album="Else")], ONE_DISC),
    "single artist, other artist": ([_hint(1, artist="Someone")], ONE_DISC),
    "tagged compilation": (
        [_hint(1, artist="Alpha Act", album="Mix"), _hint(2, artist="Beta Act")],
        VA,
    ),
    "compilation, blank track-1 artist": (
        [_hint(1, artist="", album="Mix"), _hint(2, artist="Beta Act")],
        VA,
    ),
    "empty tags": ([_hint(1, artist="", album="")], ONE_DISC),
    "no tracks": ([], ONE_DISC),
}


@pytest.mark.parametrize("name", sorted(GATE_CASES))
def test_the_album_level_names_are_the_releases_as_before(name: str) -> None:
    # KAMP-862 removed the conflict gate (the evidence decision replaced
    # it), but the enriched album-level names are still the pre-837 ones.
    # KAMP-866 changed the enriched *artist* (the track's credit, else the
    # file's; these releases carry no credits), asserted on its own.
    hints, release = GATE_CASES[name]
    old_enriched = [_old_apply_release(t, release) for t in hints]
    new_enriched = _tag(hints, release)
    for o, n, h in zip(old_enriched, new_enriched, hints):
        assert (n.album, n.album_artist) == (o.album, o.album_artist)
        assert o.artist == release.artist
        assert n.artist == h.artist


# ---------------------------------------------------------------- the seam


def _frozen_tag_release(
    tracks: list[TrackMetadata], copy_keys: Sequence[str] | None
) -> list[TrackMetadata]:
    """``tag_release``'s body before KAMP-874, frozen."""
    release = tagger.lookup_release_from_tracks(observed_tracks(tracks))
    matches = match_release_tracks(tracks, release, copy_keys)
    return [_apply_release(t, release, m) for t, m in zip(tracks, matches)]


SEAM_CASES: dict[str, tuple[list[TrackMetadata], ReleaseInfo, list[str] | None]] = {
    **{name: (hints, release, None) for name, (hints, release) in GATE_CASES.items()},
    "two discs": ([_hint(1, 1), _hint(1, 2), _hint(2, 2)], TWO_DISCS, None),
    "copies": ([_hint(1), _hint(1), _hint(2)], ONE_DISC, ["01 a", "01 a", "02 b"]),
    "duplicate numbers": ([_hint(1, title="x"), _hint(1, title="y")], TWO_DISCS, None),
}


@pytest.mark.parametrize("name", sorted(SEAM_CASES))
def test_resolve_is_the_lookup_the_pipeline_always_made(name: str) -> None:
    # KAMP-874: the choice is the lookup's own object, so a seam that
    # re-wraps the release and drops its ranking or source fails here.
    hints, release, keys = SEAM_CASES[name]
    ranking = cast(Any, object())  # identity is all this pin needs
    x = ReleaseChoice(release, ranking, "album_search", {"id": release.mbid})
    ctx = KampGround(playback=PlaybackSnapshot(), library_tracks=[])
    with stub_choose(choice=x) as chosen:
        got = KampMusicBrainzTagger(ctx).resolve(hints, keys)
        frozen = _frozen_tag_release(hints, keys)
        delegated = KampMusicBrainzTagger(ctx).tag_release(hints, keys)
    assert got.choice is x
    assert got.matches == match_release_tracks(hints, x.release, keys)
    assert got.enriched == frozen == delegated
    # The lookup is asked the same question: the observed tracks, once each.
    assert [c.args[0] for c in chosen.call_args_list] == [observed_tracks(hints)] * 3


def test_resolve_ranks_the_claimed_mbids_through_the_module() -> None:
    # KAMP-862: files that all claim a release are looked up by MBID, with
    # no search. Read through the module, so the evidence child's spy fires.
    hints = [_hint(1), _hint(2)]
    x = ReleaseChoice(ONE_DISC, None, "mbid", {"id": ONE_DISC.mbid})
    ctx = KampGround(playback=PlaybackSnapshot(), library_tracks=[])
    with (
        patch("kamp_daemon.tagger.rank_by_mbid", return_value=x) as ranked,
        stub_choose(ONE_DISC) as chosen,
    ):
        got = KampMusicBrainzTagger(ctx).resolve(hints, claimed_mbids=["m1", "m1"])
    assert got.choice is x
    assert ranked.call_args_list == [call(observed_tracks(hints), ["m1", "m1"])]
    chosen.assert_not_called()
    assert got.enriched == [
        _apply_release(t, ONE_DISC, m)
        for t, m in zip(hints, match_release_tracks(hints, ONE_DISC))
    ]


def test_resolve_without_a_claim_searches_as_before() -> None:
    hints = [_hint(1)]
    ctx = KampGround(playback=PlaybackSnapshot(), library_tracks=[])
    with (
        patch("kamp_daemon.tagger.rank_by_mbid") as ranked,
        stub_choose(ONE_DISC) as chosen,
    ):
        KampMusicBrainzTagger(ctx).resolve(hints, claimed_mbids=None)
    ranked.assert_not_called()
    assert chosen.call_count == 1


def test_resolution_for_is_what_resolve_returns_for_that_release() -> None:
    # tests/mb_stubs.resolution_for, for KAMP-862: a fully real Resolution.
    raw = {
        "id": "rel",
        "title": "Two Disc Set",
        "date": "2001",
        "artist-credit": [{"artist": {"name": "Duo Example"}}],
        "release-group": {"id": "rg"},
        "medium-list": [
            {
                "position": "1",
                "track-list": [
                    {"number": "1", "position": "1", "recording": {"title": "A"}},
                    {"number": "2", "position": "2", "recording": {"title": "B"}},
                ],
            }
        ],
    }
    hints = [_hint(1), _hint(2)]
    made = resolution_for(raw, hints)
    ctx = KampGround(playback=PlaybackSnapshot(), library_tracks=[])
    with stub_choose(choice=made.choice):
        got = KampMusicBrainzTagger(ctx).resolve(hints)
    assert got == made
    assert [t.title for t in made.enriched] == ["A", "B"]
    assert made.choice.best_raw is raw
