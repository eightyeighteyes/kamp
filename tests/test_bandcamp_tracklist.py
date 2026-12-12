"""parse_tracklist: one definition of a track's playable status (KAMP-808).

Status evidence comes from KAMP-805's captured album pages:
docs/spikes/kamp-805-streaming-limits.md.
"""

from __future__ import annotations

from typing import Any

from kamp_daemon.bandcamp import AlbumTrack, parse_tracklist


def _t(**fields: Any) -> dict[str, Any]:
    return fields


def test_a_track_with_an_mp3_is_playable_and_keeps_its_stream() -> None:
    tracks = parse_tracklist(
        {
            "trackinfo": [
                _t(
                    track_num=1,
                    title="One",
                    duration=60.5,
                    file={"mp3-128": "https://cdn/1.mp3?ts=1000"},
                )
            ]
        }
    )
    assert tracks == [
        AlbumTrack(
            track_num=1,
            title="One",
            duration=60.5,
            stream_url="https://cdn/1.mp3?ts=1000",
            status="playable",
            position=1,
        )
    ]


def test_position_is_page_order_and_distinct_even_when_numbers_repeat() -> None:
    """KAMP-809 keys wishlist URIs on position: track_num can repeat
    ([None, 1] numbers both as 1), position never does."""
    tracks = parse_tracklist(
        {"trackinfo": [_t(track_num=None), _t(track_num=1), _t(track_num=1)]}
    )
    assert [t.position for t in tracks] == [1, 2, 3]
    assert [t.track_num for t in tracks] == [1, 1, 1]


def test_mp3_v0_counts_as_a_stream_when_mp3_128_is_absent() -> None:
    (track,) = parse_tracklist(
        {"trackinfo": [_t(track_num=1, file={"mp3-v0": "https://cdn/v0.mp3"})]}
    )
    assert track.status == "playable"
    assert track.stream_url == "https://cdn/v0.mp3"


def test_artist_disabled_streaming_is_not_streamable_not_a_preorder() -> None:
    """file null, streaming null, unreleased_track false: the artist turned
    streaming off (Bandcamp Pro). KAMP-805 found today's code calls this a
    pre-order."""
    (track,) = parse_tracklist(
        {
            "trackinfo": [
                _t(track_num=1, file=None, streaming=None, unreleased_track=False)
            ]
        }
    )
    assert track.status == "not_streamable"
    assert track.stream_url is None


def test_an_unreleased_track_is_unreleased() -> None:
    (track,) = parse_tracklist(
        {"trackinfo": [_t(track_num=1, file=None, unreleased_track=True)]}
    )
    assert track.status == "unreleased"


def test_a_preorder_album_marks_its_streamless_tracks_unreleased() -> None:
    """Some pre-order pages leave unreleased_track unset; the album flag says it."""
    tracks = parse_tracklist(
        {
            "album_is_preorder": True,
            "trackinfo": [
                _t(track_num=1, file={"mp3-128": "https://cdn/1.mp3"}),
                _t(track_num=2, file=None),
            ],
        }
    )
    assert [t.status for t in tracks] == ["playable", "unreleased"]


def test_an_empty_file_dict_has_no_stream() -> None:
    (track,) = parse_tracklist({"trackinfo": [_t(track_num=1, file={})]})
    assert track.status == "not_streamable"


def test_a_single_track_page_is_numbered_one() -> None:
    (track,) = parse_tracklist(
        {"item_type": "track", "trackinfo": [_t(track_num=None, title="Lone")]}
    )
    assert track.track_num == 1


def test_missing_numbers_fall_back_to_position_so_tracks_never_collide() -> None:
    """The old expression mapped every missing track_num to 1."""
    tracks = parse_tracklist(
        {"trackinfo": [_t(track_num=None), _t(track_num=None), _t(track_num=0)]}
    )
    assert [t.track_num for t in tracks] == [1, 2, 3]


def test_order_follows_the_page() -> None:
    tracks = parse_tracklist(
        {"trackinfo": [_t(track_num=1, title="A"), _t(track_num=2, title="B")]}
    )
    assert [t.title for t in tracks] == ["A", "B"]


def test_junk_is_tolerated() -> None:
    assert parse_tracklist({}) == []
    assert parse_tracklist({"trackinfo": None}) == []
    (track,) = parse_tracklist(
        {"trackinfo": [_t(track_num="3", title=None, duration=None)]}
    )
    assert (track.track_num, track.title, track.duration) == (3, "", 0.0)


# KAMP-814: the per-release play cap and per-track free downloads, read from the
# page exactly as Bandcamp's own player reads them (KAMP-805).


def test_the_play_cap_is_the_page_limit_when_limits_are_on() -> None:
    tracks = parse_tracklist(
        {
            "play_cap_data": {"streaming_limits_enabled": True, "streaming_limit": 5},
            "trackinfo": [_t(track_num=1, file={"mp3-128": "u"})],
        }
    )
    assert tracks[0].play_cap == 5


def test_limits_turned_off_is_a_cap_of_zero() -> None:
    """Artists can turn limits off: 0 means no cap, never 'capped at zero'."""
    tracks = parse_tracklist(
        {
            "play_cap_data": {"streaming_limits_enabled": False, "streaming_limit": 3},
            "trackinfo": [_t(track_num=1, file={"mp3-128": "u"})],
        }
    )
    assert tracks[0].play_cap == 0


def test_a_page_without_cap_data_is_unknown() -> None:
    tracks = parse_tracklist({"trackinfo": [_t(track_num=1, file={"mp3-128": "u"})]})
    assert tracks[0].play_cap is None


def test_a_free_download_track_is_flagged() -> None:
    tracks = parse_tracklist(
        {
            "trackinfo": [
                _t(track_num=1, file={"mp3-128": "u"}, has_free_download=True),
                _t(track_num=2, file={"mp3-128": "u"}),
            ]
        }
    )
    assert [t.free_download for t in tracks] == [True, False]


def test_a_junk_limit_is_unknown_rather_than_a_cap() -> None:
    tracks = parse_tracklist(
        {
            "play_cap_data": {"streaming_limits_enabled": True, "streaming_limit": "x"},
            "trackinfo": [_t(track_num=1, file={"mp3-128": "u"})],
        }
    )
    assert tracks[0].play_cap is None
