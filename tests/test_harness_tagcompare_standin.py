"""KAMP-866: the tag-compare stand-in answers ``inc`` the way MusicBrainz does.

With ``artist-credits`` in a release lookup's ``inc``, MusicBrainz credits
*every* track (its own credit, or the release's when the track has none of
its own). Without it, no track carries a credit. A stand-in that sent only
the catalogue's own track credits would serve a shape MusicBrainz never
sends, and a control could pass for the wrong reason (review blocker 1).
"""

from __future__ import annotations

from typing import Any

import musicbrainzngs.mbxml as mbxml

from scripts.harness.tagcompare.standin import Catalogue, StandInMusicBrainz

_REL = "00000000-0000-4000-8000-000000086601"


def _catalogue() -> Catalogue:
    def credit(name: str, n: int, join: str = "") -> dict[str, str]:
        c = {"name": name, "artist_id": f"00000000-0000-4000-8000-{n:012d}"}
        if join:
            c["joinphrase"] = join
        return c

    return Catalogue.of(
        [
            {
                "id": _REL,
                "title": "Stand-in Credits",
                "artist_credit": [credit("Lead Act", 1)],
                "date": "2001",
                "release_group": {"id": "00000000-0000-4000-8000-000000086602"},
                "media": [
                    {
                        "position": 1,
                        "tracks": [
                            {"number": "1", "title": "Own", "recording_id": "r1"},
                            {
                                "number": "2",
                                "title": "Guest",
                                "recording_id": "r2",
                                "artist_credit": [
                                    credit("Lead Act", 1, " feat. "),
                                    credit("Guest Act", 2),
                                ],
                            },
                        ],
                    }
                ],
            }
        ]
    )


def _tracks(body: bytes | None) -> list[dict[str, Any]]:
    assert body is not None
    release = mbxml.parse_message(body)["release"]
    return list(release["medium-list"][0]["track-list"])


def test_without_artist_credits_no_track_is_credited() -> None:
    tracks = _tracks(_catalogue().release_xml(_REL))
    assert [t.get("artist-credit") for t in tracks] == [None, None]
    tracks = _tracks(_catalogue().release_xml(_REL, inc=["artists", "recordings"]))
    assert [t.get("artist-credit") for t in tracks] == [None, None]


def test_with_artist_credits_every_track_is_credited_own_or_the_release_s() -> None:
    tracks = _tracks(_catalogue().release_xml(_REL, inc=["artists", "artist-credits"]))
    assert [t.get("artist-credit-phrase") for t in tracks] == [
        "Lead Act",
        "Lead Act feat. Guest Act",
    ]


def test_the_server_reads_inc_from_the_lookup_url() -> None:
    standin = StandInMusicBrainz(_catalogue())
    path = f"/ws/2/release/{_REL}"
    status, plain, _ = standin.respond(f"{path}?inc=artists+recordings")
    assert status == 200 and [t.get("artist-credit") for t in _tracks(plain)] == [
        None,
        None,
    ]
    status, credited, _ = standin.respond(
        f"{path}?inc=artists+recordings+artist-credits"
    )
    assert status == 200
    assert [t.get("artist-credit-phrase") for t in _tracks(credited)] == [
        "Lead Act",
        "Lead Act feat. Guest Act",
    ]
