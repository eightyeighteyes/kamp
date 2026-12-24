"""KAMP-76: the tag-compare harness carries Kamp's release scores.

The stand-in renders what the scorer reads (dates in recording hits, no
element for an unknown format or length), the child parses the
"Release scoring" log line, and the report adds a score histogram only
when a Kamp tree logged one, so a pre-KAMP-76 run's report is unchanged.
"""

from __future__ import annotations

from typing import Any

import musicbrainzngs.mbxml as mbxml

from kamp_core.album_tags import TrackTags
from kamp_core.tag_compare import ReferenceInfo
from scripts.harness.tagcompare.child import _release_score
from scripts.harness.tagcompare.report import (
    AlbumResult,
    build_summary,
    summary_markdown,
)
from scripts.harness.tagcompare.standin import Catalogue

PRESSING = [f"00000000-0000-4000-8000-{n:012d}" for n in (301, 302, 303)]
MISSING_FACTS = "00000000-0000-4000-8000-000000000331"


def _parse(body: bytes | None) -> dict[str, Any]:
    assert body is not None
    parsed: dict[str, Any] = mbxml.parse_message(body)
    return parsed


def test_the_multi_edition_fixture_shares_recordings_across_editions() -> None:
    cat = Catalogue.load()
    recs = [
        [t["recording_id"] for m in cat.releases[mbid]["media"] for t in m["tracks"]]
        for mbid in PRESSING
    ]
    assert recs[0] == recs[1] == recs[2]
    # So one recording search lists all three editions, as on MusicBrainz.
    hit = _parse(cat.search_recordings_xml("recording:(pressed flowers)"))
    (recording,) = hit["recording-list"]
    assert [r["id"] for r in recording["release-list"]] == PRESSING


def test_recording_hits_carry_each_release_date_and_country() -> None:
    hit = _parse(Catalogue.load().search_recordings_xml("recording:(lacquer cut)"))
    rels = hit["recording-list"][0]["release-list"]
    assert [(r["date"], r["country"]) for r in rels] == [
        ("2019-03-01", "XW"),
        ("2019-03-01", "XE"),
        ("2019-05-01", "GB"),
    ]


def test_an_unknown_format_and_length_are_omitted_not_sent_empty() -> None:
    cat = Catalogue.load()
    body = cat.release_xml(MISSING_FACTS)
    assert body is not None and b"<format>" not in body and b"<length>" not in body
    medium = _parse(body)["release"]["medium-list"][0]
    assert "format" not in medium
    assert all("length" not in t for t in medium["track-list"])
    # The JSON shape (beets) says null, as MusicBrainz does.
    assert b'"length": null' in (cat.release_json(MISSING_FACTS) or b"")


def test_the_child_parses_the_release_scoring_line() -> None:
    line = (
        "Release scoring: chose 00000000-0000-4000-8000-000000000302"
        " score=0.990 margin=0.010 candidates=3 close-runner-up"
    )
    assert _release_score(["Pipeline complete", line]) == {
        "mbid": "00000000-0000-4000-8000-000000000302",
        "score": 0.99,
        "margin": 0.01,
        "candidates": 3,
        "close_runner_up": True,
    }
    single = "Release scoring: chose abc score=0.700 margin=none candidates=1"
    assert _release_score([single]) == {
        "mbid": "abc",
        "score": 0.7,
        "margin": None,
        "candidates": 1,
        "close_runner_up": False,
    }
    # A Kamp tree from before KAMP-76 logs no such line.
    assert _release_score(["Pipeline complete"]) is None


def _album(key: str, score: dict[str, Any] | None, control: str = "") -> AlbumResult:
    tracks = [TrackTags(rel_path="01.mp3")]
    return AlbumResult(
        key=key,
        states={"original": tracks, "kamp": tracks, "reference": tracks},
        reference=ReferenceInfo(True, 0.9, ""),
        outcome="tagged",
        control=control,
        release_score=score,
    )


def _score(score: float, margin: float | None, n: int = 2) -> dict[str, Any]:
    return {
        "mbid": "m",
        "score": score,
        "margin": margin,
        "candidates": n,
        "close_runner_up": margin is not None and margin < 0.05,
    }


def test_the_summary_has_no_score_section_without_scores() -> None:
    summary = build_summary([_album("001 - A", None)], 1)
    assert "release_scores" not in summary
    assert "Release scores" not in summary_markdown(summary)


def test_the_summary_histograms_scores_and_margins_of_real_albums() -> None:
    albums = [
        _album("001 - A", _score(0.995, 0.01)),
        _album("002 - B", _score(0.91, 0.3)),
        _album("003 - C", _score(0.42, None, 1)),
        _album("004 - D", None),  # tier 2 or skipped
        _album("C1 - Control", _score(0.1, 0.0), control="untouched"),
    ]
    section = build_summary(albums, 4)["release_scores"]
    assert section["albums_scored"] == 3
    assert section["close_runner_up"] == 1
    assert section["single_candidate"] == 1
    assert section["score_histogram"] == {
        "0.4-0.5": 1,
        "0.9-1.0": 2,
    }
    assert section["margin_histogram"] == {"0.00-0.02": 1, "0.20-1.00": 1}
    assert [a["album"] for a in section["albums"]] == ["001 - A", "002 - B", "003 - C"]
    md = summary_markdown(build_summary(albums, 4))
    assert "Release scores (KAMP-76): 3 albums scored" in md
