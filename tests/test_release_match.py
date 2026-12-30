"""KAMP-834: the Picard-rule reference — choose a release, map files to tracks.

Releases come from the committed synthetic catalogue, rendered as MusicBrainz
XML by the harness stand-in and parsed by musicbrainzngs, so the dicts have
exactly the shape the product's own lookups see. No network.
"""

from __future__ import annotations

from typing import Any

import musicbrainzngs.mbxml as mbxml
import pytest

from kamp_core.album_tags import TrackTags
from kamp_core.release_match import (
    CLUSTER_LOOKUP_THRESHOLD,
    astrcmp,
    cluster_metadata,
    match_files_to_tracks,
    pick_release,
    reference_tags,
    score_release,
    similarity2,
)
from scripts.harness.tagcompare.reference import LOOKUP_INCLUDES
from scripts.harness.tagcompare.standin import Catalogue

CLEAN = "00000000-0000-4000-8000-000000000101"
CLEAN_DELUXE = "00000000-0000-4000-8000-000000000102"
TWO_DISC = "00000000-0000-4000-8000-000000000103"
SAMPLER = "00000000-0000-4000-8000-000000000104"
UNNUMBERED = "00000000-0000-4000-8000-000000000105"


@pytest.fixture(scope="module")
def catalogue() -> Catalogue:
    return Catalogue.load()


def _release(catalogue: Catalogue, mbid: str) -> dict[str, Any]:
    # The Picard reference's own includes: since KAMP-866 the stand-in
    # credits tracks only for a lookup that asks for artist-credits.
    body = catalogue.release_xml(mbid, inc=LOOKUP_INCLUDES)
    assert body is not None
    release: dict[str, Any] = mbxml.parse_message(body)["release"]
    return release


def _search(catalogue: Catalogue, artist: str, album: str) -> list[dict[str, Any]]:
    query = f"artist:({artist.lower()}) release:({album.lower()})"
    found: list[dict[str, Any]] = mbxml.parse_message(
        catalogue.search_releases_xml(query)
    )["release-list"]
    return found


def _files(album: str, artist: str, titles: list[str], **kw: Any) -> list[TrackTags]:
    return [
        TrackTags(
            rel_path=f"{i:02d}.mp3",
            harness_id=f"h{i}",
            album=album,
            album_artist=artist,
            artist=artist,
            title=t,
            track_number=kw.get("numbers", list(range(1, len(titles) + 1)))[i - 1],
        )
        for i, t in enumerate(titles, start=1)
    ]


# ---------------------------------------------------------------- strings


def test_astrcmp_is_one_minus_normalised_edit_distance() -> None:
    assert astrcmp("abc", "abc") == 1.0
    assert astrcmp("abc", "abd") == pytest.approx(2 / 3)
    assert astrcmp("", "abc") == 0.0


def test_similarity2_is_word_based_and_case_blind() -> None:
    assert similarity2("Clean Single Disc", "clean single disc") == 1.0
    assert similarity2("Disc Single Clean", "Clean Single Disc") == 1.0
    assert similarity2("", "anything") == 0.0
    assert similarity2("Opening Lines", "Closing Time") < 0.5


# ---------------------------------------------------------------- releases


def test_a_folder_without_an_album_tag_is_unmatched() -> None:
    cluster = cluster_metadata(_files("", "Synthetic Band", ["a", "b"]))
    assert cluster.unmatched_reason == "no album tag"


def test_cluster_takes_the_most_common_album_and_artist() -> None:
    files = _files("Clean Single Disc", "Synthetic Band", ["a", "b", "c"])
    files[0] = TrackTags(rel_path="x", album="Typo", album_artist="Someone")
    cluster = cluster_metadata(files)
    assert (cluster.album, cluster.albumartist) == (
        "Clean Single Disc",
        "Synthetic Band",
    )
    assert cluster.totaltracks == 3


def test_matching_track_count_beats_a_longer_edition(catalogue: Catalogue) -> None:
    titles = ["Opening Lines", "Second Thoughts", "Don't Look Back", "Closing Time"]
    cluster = cluster_metadata(_files("Clean Single Disc", "Synthetic Band", titles))
    candidates = _search(catalogue, "Synthetic Band", "Clean Single Disc")
    scores = {c["id"]: score_release(cluster, c) for c in candidates}
    assert scores[CLEAN].score > scores[CLEAN_DELUXE].score
    assert scores[CLEAN].parts["totaltracks"] == 1.0
    assert scores[CLEAN_DELUXE].parts["totaltracks"] == pytest.approx(0.3)
    chosen, score, reason = pick_release(cluster, candidates)
    assert chosen is not None and chosen["id"] == CLEAN
    assert score >= CLUSTER_LOOKUP_THRESHOLD and reason == ""


def test_no_candidates_or_a_weak_best_is_unmatched(catalogue: Catalogue) -> None:
    cluster = cluster_metadata(_files("Nothing Like It", "Nobody", ["a"]))
    assert pick_release(cluster, [])[2] == "no candidates"
    weak = _search(catalogue, "Synthetic Band", "Clean Single Disc")
    chosen, score, reason = pick_release(cluster, weak)
    assert chosen is None
    assert score < CLUSTER_LOOKUP_THRESHOLD
    assert "below" in reason


# ---------------------------------------------------------------- tracks


def test_multi_disc_files_map_to_their_own_disc(catalogue: Catalogue) -> None:
    release = _release(catalogue, TWO_DISC)
    titles = [
        "Disc One Start",
        "Middle Piece",
        "Disc One End",
        "Disc Two Start",
        "Middle Piece Reprise",
        "Disc Two End",
    ]
    # Numbers restart per disc and no file carries a disc number: the old
    # "1-{n}" lookup would put every disc-2 file on disc 1.
    files = _files("Two Disc Set", "Duo Example", titles, numbers=[1, 2, 3, 1, 2, 3])
    mapping = match_files_to_tracks(files, release)
    assert [mapping[f"h{i}"][:2] for i in range(1, 7)] == [
        (1, 1),
        (1, 2),
        (1, 3),
        (2, 1),
        (2, 2),
        (2, 3),
    ]
    ref = {t.harness_id: t for t in reference_tags(files, release)}
    assert (ref["h4"].disc_number, ref["h4"].disc_total) == (2, 2)
    assert ref["h4"].track_total == 3
    assert ref["h5"].title == "Middle Piece Reprise"


def test_unnumbered_files_get_numbers_from_their_titles(catalogue: Catalogue) -> None:
    release = _release(catalogue, UNNUMBERED)
    files = _files(
        "Unnumbered Files",
        "Loose Tracks Collective",
        ["Night", "Morning", "Evening", "Afternoon"],
        numbers=[None, None, None, None],
    )
    ref = {t.harness_id: t for t in reference_tags(files, release)}
    assert [ref[f"h{i}"].track_number for i in range(1, 5)] == [4, 1, 3, 2]
    assert all(t.track_total == 4 for t in ref.values())


def test_a_compilation_credits_each_track_artist(catalogue: Catalogue) -> None:
    release = _release(catalogue, SAMPLER)
    files = _files(
        "Sampler Volume One",
        "Various Artists",
        ["First Contribution", "Second Contribution", "Third Contribution"],
    )
    ref = {t.harness_id: t for t in reference_tags(files, release)}
    assert ref["h1"].album_artist == "Various Artists"
    assert ref["h2"].artist == "Beta Act feat. Gamma Guest"
    assert ref["h1"].date == "1999"


def test_reference_tags_carry_release_level_values(catalogue: Catalogue) -> None:
    release = _release(catalogue, CLEAN)
    titles = ["Opening Lines", "Second Thoughts", "Don't Look Back", "Closing Time"]
    ref = reference_tags(_files("Clean Single Disc", "Synthetic Band", titles), release)
    first = ref[0]
    assert first.album == "Clean Single Disc"
    assert first.date == "2004-05-17"
    assert first.original_date == "2003-11-02"
    assert first.release_mbid == CLEAN
    assert first.release_group_mbid == "00000000-0000-4000-8000-000000000201"
    assert first.recording_mbid == "00000000-0000-4000-8000-000000001011"
    assert (first.disc_number, first.disc_total, first.track_total) == (1, 1, 4)


def test_a_full_release_counts_tracks_across_media(catalogue: Catalogue) -> None:
    # A lookup result has no search-only "medium-track-count"; the total
    # comes from the media's track lists instead.
    release = _release(catalogue, TWO_DISC)
    cluster = cluster_metadata(_files("Two Disc Set", "Duo Example", ["a"] * 6))
    assert score_release(cluster, release).parts["totaltracks"] == 1.0
    more = cluster_metadata(_files("Two Disc Set", "Duo Example", ["a"] * 7))
    assert score_release(more, release).parts["totaltracks"] == 0.0


def test_length_tells_apart_files_with_no_other_clue(catalogue: Catalogue) -> None:
    release = _release(catalogue, UNNUMBERED)
    # Lengths 180..183 s in the release; untitled, unnumbered files.
    files = [
        TrackTags(rel_path=f"{i}.mp3", harness_id=f"h{i}", duration=d)
        for i, d in enumerate((183.0, 180.0), start=1)
    ]
    mapping = match_files_to_tracks(files, release)
    assert mapping["h1"][:2] == (1, 4)
    assert mapping["h2"][:2] == (1, 1)


def test_a_file_that_matches_no_track_gets_no_reference_values(
    catalogue: Catalogue,
) -> None:
    release = _release(catalogue, CLEAN)
    files = _files("Clean Single Disc", "Synthetic Band", ["Opening Lines", "zzzz"])
    files[1] = TrackTags(
        rel_path="02.mp3", harness_id="h2", album="Clean Single Disc", title="zzzz"
    )
    ref = {t.harness_id: t for t in reference_tags(files, release)}
    assert ref["h1"].title == "Opening Lines"
    assert ref["h2"].title == "" and ref["h2"].release_mbid == ""
