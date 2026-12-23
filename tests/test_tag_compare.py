"""KAMP-834: how the harness diffs and classifies tag disagreements.

Every disagreement between Kamp and the reference gets exactly one of five
classes. The order the classes are tried in is the contract, so each test
pins one class and the case that must not fall through to the next.
"""

from __future__ import annotations

from dataclasses import replace

import pytest

from kamp_core.album_tags import TrackTags
from kamp_core.tag_compare import (
    CLASSES,
    DIVERGENCE_RULES,
    AlbumRow,
    ControlMismatchError,
    ReferenceInfo,
    check_control,
    classify_track,
    diff_album,
    differing_fields,
    rows_to_csv,
    summarize,
    track_rows_to_csv,
    values_summary,
)

CONFIDENT = ReferenceInfo(matched=True, score=0.95, reason="")


def _t(n: int, **kw: object) -> TrackTags:
    base = TrackTags(
        rel_path=f"{n:02d}.mp3",
        harness_id=f"h{n}",
        album="Foundation Ska",
        album_artist="The Skatalites",
        artist="The Skatalites",
        title=f"Song {n}",
        track_number=n,
        track_total=3,
        disc_number=1,
        disc_total=1,
        date="1997-03-11",
        original_date="1997-03-11",
        release_mbid="rel-1",
        release_group_mbid="rg-1",
        recording_mbid=f"rec-{n}",
    )
    return replace(base, **kw)  # type: ignore[arg-type]


def _album(**kw: object) -> list[TrackTags]:
    return [_t(n, **kw) for n in (1, 2, 3)]


# ---------------------------------------------------------------- rules


@pytest.mark.parametrize(
    "rule, field, kamp, ref",
    [
        ("artist_credit_style", "artist", "Ali & Charif", "Ali and Charif"),
        ("artist_credit_style", "artist", "A feat. B", "A ft. B"),
        ("various_artists", "album_artist", "Various", "Various Artists"),
        ("date_precision", "date", "1997", "1997-03-11"),
        ("punctuation_style", "title", "Don\u2019t Stop", "Don't Stop"),
        ("punctuation_style", "album", "Live\u2026", "Live..."),
    ],
)
def test_each_divergence_rule_absorbs_its_case(
    rule: str, field: str, kamp: str, ref: str
) -> None:
    k = _t(1, **{field: kamp})
    r = _t(1, **{field: ref})
    cls, got_rule, _ = classify_track(field, k, r, CONFIDENT)
    assert (cls, got_rule) == ("both_defensible", rule)


def test_release_vs_original_date_rule() -> None:
    k = _t(1, date="1964")
    r = _t(1, date="1997-03-11", original_date="1964")
    assert classify_track("date", k, r, CONFIDENT)[:2] == (
        "both_defensible",
        "release_vs_original_date",
    )


@pytest.mark.parametrize(
    "field, kamp, ref",
    [
        ("artist", "Ali & Charif", "Ali & Someone"),
        ("album_artist", "Various Artists", "The Skatalites"),
        ("date", "1987", "1997-03-11"),  # neither prefix nor original year
        ("title", "Dont Stop Me", "Don't Stop"),
    ],
)
def test_rules_do_not_absorb_real_differences(field: str, kamp: str, ref: str) -> None:
    cls, rule, _ = classify_track(
        field, _t(1, **{field: kamp}), _t(1, **{field: ref}), CONFIDENT
    )
    assert cls == "kamp_differs"
    assert rule == ""


def test_replaygain_is_never_a_compared_field() -> None:
    assert not any("replaygain" in r for r in DIVERGENCE_RULES)


# ---------------------------------------------------------------- classes


def test_equal_values_agree_after_normalisation() -> None:
    assert (
        classify_track("album", _t(1, album="FOUNDATION  ska"), _t(1), CONFIDENT)[0]
        == "agree"
    )


def test_unmatched_reference_is_reference_differs() -> None:
    ref = ReferenceInfo(matched=False, score=None, reason="no album tag")
    cls, _, reason = classify_track("album", _t(1, album="X"), _t(1, album=""), ref)
    assert cls == "reference_differs"
    assert "no album tag" in reason


def test_empty_reference_with_a_kamp_value_is_reference_differs() -> None:
    cls, _, _ = classify_track("title", _t(1), _t(1, title=""), CONFIDENT)
    assert cls == "reference_differs"


def test_reference_with_a_different_track_count_is_reference_differs() -> None:
    ref = ReferenceInfo(matched=True, score=0.9, reason="", track_count_matches=False)
    cls, _, _ = classify_track("title", _t(1, title="A"), _t(1, title="B"), ref)
    assert cls == "reference_differs"


def test_a_different_edition_needs_a_look() -> None:
    # Both carry a release MBID and they differ: two defensible editions, so
    # the harness can't say who is wrong.
    k = _t(1, release_mbid="rel-2", date="2005")
    cls, _, reason = classify_track("date", k, _t(1), CONFIDENT)
    assert cls == "needs_a_look"
    assert "release" in reason


def test_confident_reference_and_kamp_disagree_is_kamp_differs() -> None:
    cls, _, _ = classify_track(
        "track_number", _t(1, track_number=None), _t(1), CONFIDENT
    )
    assert cls == "kamp_differs"


def test_every_class_is_named() -> None:
    assert set(CLASSES) == {
        "agree",
        "both_defensible",
        "reference_differs",
        "needs_a_look",
        "kamp_differs",
    }


# ---------------------------------------------------------------- album diff


def _diff(kamp: list[TrackTags], ref: list[TrackTags] | None = None) -> list[AlbumRow]:
    original = _album()
    return diff_album(
        "001 - Foundation Ska",
        {"original": original, "kamp": kamp, "reference": ref or _album()},
        CONFIDENT,
    )


def test_an_untouched_album_has_no_differing_fields() -> None:
    assert differing_fields(_diff(_album())) == set()


def test_one_track_off_marks_the_album_field() -> None:
    kamp = _album()
    kamp[1] = replace(kamp[1], date="1987")
    rows = _diff(kamp)
    assert differing_fields(rows) == {"date"}
    date_row = next(r for r in rows if r.field == "date")
    assert date_row.cls == "kamp_differs"
    assert date_row.values["kamp"] == "1987 | 1997-03-11"


def test_unreadable_tracks_are_skipped_not_diffed() -> None:
    kamp = _album()
    kamp[0] = TrackTags(rel_path=kamp[0].rel_path, harness_id="h1", read_ok=False)
    rows = _diff(kamp)
    assert differing_fields(rows) == set()


def test_a_track_missing_after_kamp_needs_a_look() -> None:
    rows = _diff(_album()[:2])
    title = next(r for r in rows if r.field == "title")
    assert title.cls == "needs_a_look"
    assert "missing" in title.reason


def test_values_summary_is_sorted_and_bounded() -> None:
    assert values_summary(["b", "a", "b", ""]) == "(none) | a | b"
    many = [str(i) for i in range(10)]
    assert values_summary(many).endswith("(+5 more)")


# ---------------------------------------------------------------- output


def test_csv_rows_are_sorted_and_deterministic() -> None:
    kamp = _album()
    kamp[0] = replace(kamp[0], album_artist="Skatalites")
    rows_b = diff_album(
        "002 - B", {"original": kamp, "kamp": kamp, "reference": _album()}, CONFIDENT
    )
    rows_a = _diff(_album())
    once = rows_to_csv(rows_b + rows_a, states=("original", "kamp", "reference"))
    again = rows_to_csv(
        list(reversed(rows_a + rows_b)), states=("original", "kamp", "reference")
    )
    assert once == again
    lines = once.splitlines()
    assert lines[0].startswith("album_key,field,original,kamp,reference,class,rule")
    assert lines[1].startswith("001 - Foundation Ska,album,")


def test_track_csv_lists_only_disagreeing_track_fields() -> None:
    kamp = _album()
    kamp[2] = replace(kamp[2], track_number=None)
    text = track_rows_to_csv(_diff(kamp), states=("original", "kamp", "reference"))
    lines = text.splitlines()
    assert lines[0] == "album_key,file,field,original,kamp,reference,class,rule,reason"
    assert lines[1:] == ["001 - Foundation Ska,03.mp3,track_number,3,,3,kamp_differs,,"]


def test_summary_counts_fields_by_class() -> None:
    kamp = _album()
    kamp[0] = replace(kamp[0], date="1987")
    counts = summarize(_diff(kamp))
    assert counts["date"]["kamp_differs"] == 1
    assert counts["album"]["agree"] == 1


# ---------------------------------------------------------------- control


def test_check_control_accepts_the_exact_set() -> None:
    check_control("year", {"date"}, {"date"})


@pytest.mark.parametrize("observed", [set(), {"date", "album_artist"}])
def test_check_control_rejects_a_missing_or_extra_field(observed: set[str]) -> None:
    with pytest.raises(ControlMismatchError):
        check_control("year", observed, {"date"})


def test_a_diff_that_finds_nothing_fails_the_control() -> None:
    # The positive control for the control: a stub diff that never reports a
    # difference must not pass a damaged variant.
    def stub_diff(*_: object) -> list[AlbumRow]:
        return []

    with pytest.raises(ControlMismatchError):
        check_control("no-numbers", differing_fields(stub_diff()), {"track_number"})
