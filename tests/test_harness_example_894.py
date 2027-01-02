"""The KAMP-894 harness's pure parts: the trap is buildable, the mutant
applies, and each check can fail. Running it starts Kamp's pipeline, so it
is not part of this suite."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import musicbrainzngs.mbxml as mbxml
import pytest

from kamp_core.release_match import similarity2
from kamp_core.release_scoring import is_conclusive, rank_releases
from kamp_daemon import tagger
from kamp_daemon.ext.builtin.musicbrainz import observed_tracks
from scripts.harness.examples import kamp894_album_first as k894
from scripts.harness.isolation import REPO_ROOT


def _served(mbid: int) -> dict[str, Any]:
    body = k894.catalogue().release_xml(k894._mbid(mbid), inc=tagger._RELEASE_INCLUDES)
    assert body is not None
    raw: dict[str, Any] = mbxml.parse_message(body)["release"]
    return raw


def test_the_trap_scores_what_it_was_designed_to(tmp_path: Path) -> None:
    # Both numbers from the bodies the stand-in serves and the files the
    # harness writes: the right release must win on the per-track path, and
    # the re-recording must look good enough to have been taken.
    k894.build_albums(tmp_path)
    paths = sorted((tmp_path / k894.TRAP.name).glob("*.mp3"))
    files = observed_tracks([tagger.read_track_metadata_from_file(p) for p in paths])
    right, wrong = _served(k894.TRAP.release), _served(k894.TRAP_RELEASE)
    ranking = rank_releases(files, [wrong, right])
    assert ranking.best.mbid == right["id"]
    evidence = tuple(
        rank_releases(files, [raw]).best.evidence for raw in (right, wrong)
    )
    assert evidence == pytest.approx(k894.TRAP_EVIDENCE, abs=0.0006)
    assert similarity2(str(k894.TRAP.album_tag), k894.TRAP.title) > 0.41
    assert not is_conclusive(files, wrong, rank_releases(files, [wrong]).best)
    # Only the re-recording answers a search by the files' album name.
    hits = k894.catalogue()._release_hits(
        f"release:({str(k894.TRAP.album_tag).lower()}) artist:({k894._BAND.lower()})"
    )
    assert [mbid for _, mbid in hits] == [wrong["id"]]


def test_the_mutant_s_edit_matches_exactly_once() -> None:
    path, old, _ = k894.MUTANT_EDIT
    assert (REPO_ROOT / path).read_text(encoding="utf-8").count(old) == 1


def _seen(album: k894.Album, **change: Any) -> k894.Seen:
    base: dict[str, Any] = dict(
        searches=0,
        recordings=album.tracks,
        lookups=1,
        release=k894._mbid(album.release),
        source="recordings",
        on_disk=[{"n": i} for i in range(album.tracks)],
        decision={"outcome": "auto_fix"},
    )
    return k894.Seen(**{**base, **change})


@pytest.mark.parametrize("album", k894.ALBUMS[1:], ids=lambda a: a.name)
def test_an_unchanged_album_passes_and_each_difference_fails(
    album: k894.Album,
) -> None:
    before = _seen(album)
    assert k894.check_album(album, before, before).passed
    for change in (
        {"release": k894._mbid(k894.TRAP_RELEASE)},
        {"recordings": 0},
        {"on_disk": []},
        {"decision": None},
    ):
        assert not k894.check_album(album, _seen(album, **change), before).passed
    # If main chose another release, "the same as before" proves nothing.
    wrong = _seen(album, release="other")
    assert not k894.check_album(album, wrong, wrong).passed


def test_the_well_tagged_album_must_cost_two_requests() -> None:
    album = k894.ALBUMS[0]
    before = _seen(album)
    after = _seen(album, searches=1, recordings=0, source="album")
    assert k894.check_album(album, after, before).passed
    assert not k894.check_album(album, before, before).passed
    assert not k894.check_album(
        album, _seen(album, searches=1, recordings=0, lookups=2), before
    ).passed
