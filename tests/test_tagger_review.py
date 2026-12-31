"""The tagger's part in the Review API (KAMP-845): candidates and one fetch."""

from __future__ import annotations

from kamp_core.release_scoring import ObservedTrack
from kamp_daemon import tagger
from tests.mb_stubs import raw_release

TITLES = ["One", "Two", "Three", "Four"]


def _raw(mbid: str, titles: list[str]) -> dict[str, object]:
    return raw_release(
        mbid,
        title="Album",
        artist="Band",
        date="2001",
        media=[[{"title": t, "length": 200.0} for t in titles]],
    )


def test_a_choice_carries_the_top_three_ranked_raws_best_first() -> None:
    observed = [
        ObservedTrack(title=t, artist="Band", album="Album", track_number=i)
        for i, t in enumerate(TITLES, start=1)
    ]
    # Fewer matching titles rank lower, so the order is known.
    raws = [
        _raw("m-two", TITLES[:2] + ["X", "Y"]),
        _raw("m-all", TITLES),
        _raw("m-none", ["P", "Q", "R", "S"]),
        _raw("m-three", TITLES[:3] + ["Z"]),
    ]
    choice = tagger._ranked_choice(observed, raws, "recordings")
    assert choice.ranking is not None
    assert [r["id"] for r in choice.top_raws] == [
        c.mbid for c in choice.ranking.ranked[:3]
    ]
    assert len(choice.top_raws) == 3
    assert choice.top_raws[0] is choice.best_raw
    assert choice.top_raws[0]["id"] == "m-all"
