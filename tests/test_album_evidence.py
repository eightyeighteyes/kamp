"""KAMP-839: the per-album evidence model (fix, fix-and-flag, or hold).

Pure: hand-built TrackTags and real ``rank_releases`` output over release
dicts rendered by the harness stand-in and parsed by musicbrainzngs, the
shape the product's own lookups see. No mocks, no network.
"""

from __future__ import annotations

import random
import subprocess
import sys
from dataclasses import replace
from typing import Any, Mapping, Sequence

import musicbrainzngs.mbxml as mbxml
import pytest

from kamp_core import album_evidence as ae
from kamp_core.album_normalizer import PATCH_FIELDS
from kamp_core.album_tags import COMPARED_FIELDS, TrackTags
from kamp_core.recheck import REASONS as RECHECK_REASONS
from kamp_core.release_scoring import ObservedTrack, ReleaseRanking, rank_releases
from kamp_core.tag_provenance import TAG_FIELDS, from_patch_field
from scripts.harness.isolation import REPO_ROOT
from scripts.harness.tagcompare.standin import Catalogue

ARTIST = "Evidence Ensemble"
ALBUM = "Weighing Scales"
TITLES = ["Alpha Weight", "Bravo Weight", "Charlie Weight", "Delta Weight", "Echo"]
LENGTHS_S = [201, 187, 240, 305, 222]
DATE = "2012-04-01"


def _mbid(n: int) -> str:
    return f"00000000-0000-4000-8000-{n:012d}"


Medium = tuple[str, Sequence[tuple[str, int | None]]]


def _raw(
    n: int,
    *,
    media: Sequence[Medium] | None = None,
    title: str = ALBUM,
    artist: str = ARTIST,
    date: str = DATE,
    recordings: Sequence[int] | None = None,
) -> dict[str, Any]:
    """One release as musicbrainzngs parses the stand-in's XML.

    *media* is ``[(format, [(title, length_ms or None), ...]), ...]``;
    *recordings* overrides the recording id of each track, in order (a
    release that lists one recording twice).
    """
    if media is None:
        media = [("Digital Media", [(t, s * 1000) for t, s in zip(TITLES, LENGTHS_S)])]
    k = 0
    built = []
    for i, (fmt, tracks) in enumerate(media, start=1):
        rows = []
        for j, (t, length) in enumerate(tracks):
            rec = recordings[k] if recordings is not None else n * 100 + k
            k += 1
            row: dict[str, Any] = {
                "number": str(j + 1),
                "title": t,
                "recording_id": _mbid(rec),
            }
            if length is not None:
                row["length"] = length
            rows.append(row)
        built.append({"position": i, "format": fmt, "tracks": rows})
    rel: dict[str, Any] = {
        "id": _mbid(n),
        "title": title,
        "artist_credit": [
            {"name": artist, "artist_id": _mbid(9000), "sort_name": artist}
        ],
        "date": date,
        "country": "XW",
        "status": "Official",
        "release_group": {
            "id": _mbid(8000 + n),
            "primary_type": "Album",
            "first_release_date": date[:4],
        },
        "media": built,
    }
    body = Catalogue.of([rel]).release_xml(rel["id"])
    assert body is not None
    parsed: dict[str, Any] = mbxml.parse_message(body)["release"]
    return parsed


def _track(
    i: int,
    title: str | None = None,
    *,
    album: str = ALBUM,
    artist: str = ARTIST,
    date: str = DATE,
    number: int | None = -1,
    disc: int | None = None,
    duration: float | None = None,
    rel: str | None = None,
    read_ok: bool = True,
) -> TrackTags:
    """Track *i* of the album; *number* -1 (the default) means *i*."""
    title = TITLES[i - 1] if title is None else title
    stem = f"{i:02d} - {title}"
    return TrackTags(
        rel_path=rel or f"{stem}.mp3",
        album=album,
        album_artist=artist,
        artist=artist,
        title=title,
        track_number=i if number == -1 else number,
        disc_number=disc,
        date=date,
        duration=float(LENGTHS_S[(i - 1) % 5]) if duration is None else duration,
        filename_stem=(rel or stem).rsplit("/", 1)[-1].rsplit(".", 1)[0],
        read_ok=read_ok,
    )


def _album(n: int = 5, **kw: Any) -> list[TrackTags]:
    return [_track(i, **kw) for i in range(1, n + 1)]


def _unreadable(rel: str) -> TrackTags:
    return TrackTags(rel_path=rel, read_ok=False)


def _observed(tracks: Sequence[TrackTags]) -> list[ObservedTrack]:
    # What the pipeline's hints carry (tagger.read_track_metadata_from_file).
    return [
        ObservedTrack(
            title=t.title,
            artist=t.artist,
            album=t.album,
            album_artist=t.shown_album_artist,
            track_number=t.track_number or 0,
            disc_number=t.disc_number or 0,
            duration=t.duration or 0.0,
        )
        for t in tracks
    ]


def _ranked(
    tracks: Sequence[TrackTags], *raws: dict[str, Any]
) -> tuple[ReleaseRanking, ae.ReleaseValues]:
    ranking = rank_releases(_observed(tracks), list(raws))
    best = next(r for r in raws if r["id"] == ranking.best.mbid)
    return ranking, ae.release_values(best)


def _evidence(
    tracks: Sequence[TrackTags], *raws: dict[str, Any], **kw: Any
) -> ae.AlbumEvidence:
    if not raws:
        return ae.build_album_evidence(tracks, None, **kw)
    ranking, release = _ranked(tracks, *raws)
    return ae.build_album_evidence(tracks, ranking, release=release, **kw)


# ------------------------------------------------------------ vocabulary


def test_the_seven_reasons_are_the_tickets_words_in_its_order() -> None:
    assert [ae.REASON_TEXT[r] for r in ae.REASONS] == [
        "No track numbers",
        "Tracks disagree on year",
        "Low-confidence match",
        "No match found",
        "Several close matches",
        "Missing artist or album title",
        "Incomplete tracklist",
    ]
    # Stable codes (what KAMP-841 stores), not the words.
    assert all(r.value == r.value.lower() and " " not in r.value for r in ae.Reason)


def test_internal_codes_sort_after_the_seven_and_have_words() -> None:
    assert ae.REASON_ORDER[: len(ae.REASONS)] == ae.REASONS
    assert set(ae.REASON_ORDER) == set(ae.Reason)
    assert set(ae.INTERNAL_REASONS) == set(ae.Reason) - set(ae.REASONS)
    assert ae.INTERNAL_REASONS  # unreadable files, an unranked match, a user edit
    assert set(ae.REASON_TEXT) == set(ae.Reason)
    assert all(ae.REASON_TEXT[r] for r in ae.Reason)


def test_codes_shared_with_recheck_keep_recheck_s_words() -> None:
    # Drift guard: the same code must not read two ways in two features.
    shared = {r for r in ae.Reason if r.value in RECHECK_REASONS}
    assert {r.value for r in shared} >= {
        "no_track_numbers",
        "year_conflict",
        "missing_artist_or_album",
        "unknown_tracks_present",
    }
    for r in shared:
        assert ae.REASON_TEXT[r] == RECHECK_REASONS[r.value], r


def test_never_touched_is_apart_from_both_writers() -> None:
    assert not ae.NEVER_TOUCHED & ae.LOCAL_REPAIRABLE
    assert not ae.NEVER_TOUCHED & ae.MB_OVERWRITE
    assert ae.LOCAL_REPAIRABLE == frozenset(PATCH_FIELDS)
    # The two writers overlap: a field the normaliser repairs is still one a
    # confident match overwrites (review F1).
    assert ae.LOCAL_REPAIRABLE <= ae.MB_OVERWRITE


def test_every_known_field_has_a_class() -> None:
    classified = ae.LOCAL_REPAIRABLE | ae.MB_OVERWRITE | ae.NEVER_TOUCHED
    assert set(COMPARED_FIELDS) <= classified
    assert set(PATCH_FIELDS) <= classified
    for name in TAG_FIELDS:
        assert ae.EVIDENCE_FIELD[name] in classified, name
    assert "genre" in ae.NEVER_TOUCHED and "label" in ae.MB_OVERWRITE
    for name, classes in ae.FIELD_CLASSES.items():
        assert classes, name
        assert ("never" in classes) == (classes == frozenset({"never"})), name


def test_provenance_names_map_both_ways() -> None:
    # 840 stores release_date and mb_*_id; the classes say date and *_mbid.
    assert set(ae.EVIDENCE_FIELD) == set(TAG_FIELDS)
    assert {v: k for k, v in ae.EVIDENCE_FIELD.items()} == ae.PROVENANCE_FIELD
    assert ae.PROVENANCE_FIELD["date"] == "release_date"
    assert ae.PROVENANCE_FIELD["release_mbid"] == "mb_release_id"
    # A normaliser patch field records provenance under the same name 840 does.
    for name in PATCH_FIELDS:
        assert ae.PROVENANCE_FIELD.get(name) == from_patch_field(name), name


def test_fields_without_provenance_can_never_be_protected() -> None:
    assert ae.UNPROTECTABLE == frozenset(
        {
            "track_total",
            "disc_total",
            "compilation",
            "original_date",
            "release_group_mbid",
        }
    )
    assert not ae.UNPROTECTABLE & set(ae.PROVENANCE_FIELD)


# ------------------------------------------------------------ the release's values


def test_release_values_read_what_the_scorer_reads() -> None:
    two = _raw(
        1,
        media=[("CD", [("A", 1000), ("B", 2000)]), ("CD", [("C", None)])],
        date="2001-02-03",
    )
    values = ae.release_values(two)
    assert (values.mbid, values.title, values.album_artist) == (
        _mbid(1),
        ALBUM,
        ARTIST,
    )
    assert (values.date, values.original_date) == ("2001-02-03", "2001")
    assert values.release_group_mbid == _mbid(8001)
    assert [m.track_count for m in values.media] == [2, 1]
    assert values.track_count == 3
    track = values.track_at(2, 1)
    assert track is not None and track.title == "C" and track.length == 0.0
    assert values.track_at(1, 2) is not None and values.track_at(1, 3) is None


def test_a_video_medium_is_not_counted_as_tracks() -> None:
    # A CD+DVD edition: the DVD's chapters are not audio files to look for.
    cd_dvd = _raw(
        1,
        media=[
            ("CD", [(t, s * 1000) for t, s in zip(TITLES, LENGTHS_S)]),
            ("DVD-Video", [("Making Of", 900000), ("Live Clip", 300000)]),
        ],
    )
    values = ae.release_values(cd_dvd)
    assert [m.position for m in values.audio_media] == [1]
    assert values.track_count == 5
    ev = _evidence(_album(), cd_dvd)
    assert ev.match.track_count_agrees


# ------------------------------------------------------------ completeness


def test_completeness_shares_count_each_of_the_five_facts() -> None:
    tracks = [
        _track(1),
        _track(2, album=""),
        _track(3, number=None),
        _track(4, date=""),
        # A title copied from a numbered file name says nothing.
        replace(_track(5), title="05 - Echo"),
    ]
    c = _evidence(tracks).completeness
    assert (c.known_tracks, c.unknown_tracks) == (5, 0)
    assert c.album == c.track_number == c.year == c.title == pytest.approx(0.8)
    assert c.album_artist == 1.0
    assert c.all_five == pytest.approx(0.2)


def test_a_title_equal_to_an_unnumbered_file_name_counts_as_a_title() -> None:
    # "Echo.mp3" titled "Echo" is a correctly tagged file (review F18).
    t = replace(_track(5), rel_path="Echo.mp3", filename_stem="Echo")
    assert _evidence([t]).completeness.title == 1.0


def test_unreadable_tracks_are_unknown_not_empty() -> None:
    whole = _album(4)
    with_ghost = whole + [_unreadable("05 - Echo.mp3")]
    a = _evidence(whole).completeness
    b = _evidence(with_ghost).completeness
    assert b.unknown_tracks == 1 and b.known_tracks == 4
    assert replace(b, unknown_tracks=0) == a


# ------------------------------------------------------------ consistency


def test_consistency_reads_the_normaliser_s_dominant_values() -> None:
    tracks = _album()
    tracks[1] = replace(tracks[1], album="Weighing Scale")
    tracks[2] = replace(tracks[2], date="1987")
    con = _evidence(tracks).consistency
    assert con.field_stats["album"].dominant == ALBUM
    assert con.field_stats["album"].deviating == 1
    assert con.field_stats["date"].dominant == "2012"
    assert con.distinct_years == ("1987", "2012")


def test_duplicate_and_gapped_numbers_are_counted_per_disc() -> None:
    tracks = [
        _track(1, disc=1, rel="d1/01.mp3"),
        _track(2, disc=1, rel="d1/02.mp3"),
        _track(3, disc=1, number=2, rel="d1/02b.mp3"),
        _track(4, disc=1, rel="d1/04.mp3"),
        _track(1, disc=2, rel="d2/01.mp3"),
        _track(2, disc=2, rel="d2/02.mp3"),
    ]
    con = _evidence(tracks).consistency
    assert con.duplicate_numbers == 2  # both tracks on disc 1, position 2
    assert con.gapped_numbers == 1  # disc 1 has no 3; disc 2 has no gap


def test_a_flac_and_mp3_copy_is_one_track_not_a_duplicate() -> None:
    mp3 = _album()
    flac = [replace(t, rel_path=t.rel_path[:-4] + ".flac") for t in mp3]
    ev = _evidence(mp3 + flac, _raw(1))
    assert ev.consistency.duplicate_numbers == 0
    assert ev.match.files == 5 and ev.match.track_count_agrees


def test_filename_numbering_passes_through() -> None:
    assert _evidence(_album()).consistency.filename_numbering == "matches"


# ------------------------------------------------------------ MusicBrainz agreement


def test_the_ranking_passes_through() -> None:
    tracks = _album()
    twin = _raw(2, date="2013-01-01")
    ev = _evidence(tracks, _raw(1), twin)
    m = ev.match
    assert m.tier == "ranked" and m.candidates == 2
    assert m.best is not None and m.best.mbid == _mbid(1)
    assert m.runner_up is not None and m.runner_up.mbid == _mbid(2)
    assert m.margin == 0.0 and m.close_runner_up
    assert m.release is not None and m.release.mbid == _mbid(1)
    assert m.release_track_count == 5 and m.files == 5
    assert m.durations_agree is True


def test_no_ranking_is_tier_none_or_unranked() -> None:
    assert _evidence(_album()).match.tier == "none"
    ev = ae.build_album_evidence(_album(), None, unranked=True)
    assert ev.match.tier == "unranked" and ev.match.best is None


def test_durations_are_unknown_for_three_tracks_or_no_lengths() -> None:
    three = [(t, s * 1000) for t, s in zip(TITLES[:3], LENGTHS_S)]
    ev = _evidence(_album(3), _raw(1, media=[("CD", three)]))
    assert ev.match.durations_agree is None
    no_lengths = _album(duration=0.0)
    assert _evidence(no_lengths, _raw(1)).match.durations_agree is None


def test_durations_far_off_disagree() -> None:
    late = [replace(t, duration=(t.duration or 0) + 40) for t in _album()]
    assert _evidence(late, _raw(1)).match.durations_agree is False


def test_fewer_files_than_the_release_are_missing_tracks() -> None:
    eight = [(f"Track {i}", 100000) for i in range(1, 9)]
    six = [_track(i, f"Track {i}", duration=100) for i in range(1, 7)]
    m = _evidence(six, _raw(1, media=[("CD", eight)])).match
    assert (m.missing_tracks, m.extra_files, m.missing_media) == (2, 0, ())
    assert not m.track_count_agrees


def test_more_files_than_the_release_are_extra_files() -> None:
    four = [(t, s * 1000) for t, s in zip(TITLES[:4], LENGTHS_S)]
    m = _evidence(_album(), _raw(1, media=[("CD", four)])).match
    assert (m.missing_tracks, m.extra_files) == (0, 1)


def test_discs_are_compared_per_medium_when_every_file_names_one() -> None:
    six = [(f"Track {i}", 100000) for i in range(1, 7)]
    two_cd = _raw(1, media=[("CD", six[:3]), ("CD", six[3:])])
    disc_one = [_track(i, f"Track {i}", disc=1, duration=100) for i in range(1, 4)]
    m = _evidence(disc_one, two_cd).match
    # One whole disc dropped alone: the present disc is complete.
    assert m.per_medium and (m.missing_tracks, m.missing_media) == (0, (2,))
    # Same total, wrong split: disc 1 has 4 of 3, disc 2 has 2 of 3.
    split = [
        _track(i, f"Track {i}", disc=1 if i <= 4 else 2, number=i if i <= 4 else i - 4)
        for i in range(1, 7)
    ]
    m = _evidence(split, two_cd).match
    assert (m.missing_tracks, m.extra_files, m.missing_media) == (1, 1, ())


def test_a_release_listing_one_recording_twice_still_counts_its_tracks() -> None:
    reprise = _raw(1, recordings=[1, 2, 3, 4, 1])
    assert ae.release_values(reprise).track_count == 5
    assert _evidence(_album(), reprise).match.track_count_agrees


def test_the_fingerprint_is_carried_unused() -> None:
    prints = {"01 - Alpha Weight.mp3": "acoustid:abc"}
    assert _evidence(_album(), fingerprint=prints).fingerprint == prints


def test_input_order_does_not_matter() -> None:
    tracks = _album()
    tracks[2] = replace(tracks[2], date="1999")
    # One ranking: the scorer's own order-independence is KAMP-76's test.
    ranking, release = _ranked(tracks, _raw(1), _raw(2))
    want = ae.build_album_evidence(tracks, ranking, release=release)
    rng = random.Random(839)
    for _ in range(10):
        shuffled = tracks[:]
        rng.shuffle(shuffled)
        got = ae.build_album_evidence(shuffled, ranking, release=release)
        assert got == want


def test_the_ranking_needs_the_best_candidate_s_values() -> None:
    tracks = _album()
    ranking, release = _ranked(tracks, _raw(1), _raw(2, title="Other"))
    with pytest.raises(ValueError):
        ae.build_album_evidence(tracks, ranking)
    with pytest.raises(ValueError):
        ae.build_album_evidence(
            tracks, ranking, release=ae.release_values(_raw(2, title="Other"))
        )
    with pytest.raises(ValueError):
        ae.build_album_evidence(tracks, ranking, release=release, unranked=True)


def test_provenance_is_keyed_by_kamp_840_s_names() -> None:
    # "date" is the evidence name; 840 stores "release_date" (review F9).
    rel = _album()[0].rel_path
    with pytest.raises(ValueError):
        _evidence(_album(), provenance={rel: {"date": "user"}})
    ev = _evidence(_album(), provenance={rel: {"release_date": "user"}})
    assert ev.provenance[rel]["release_date"] == "user"


def test_the_module_loads_no_io_library() -> None:
    code = (
        "import sys, kamp_core.album_evidence;"
        "print(sorted(m for m in ('musicbrainzngs', 'mutagen', 'sqlite3')"
        " if m in sys.modules))"
    )
    out = subprocess.run(
        [sys.executable, "-c", code],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        check=True,
    )
    assert out.stdout.strip() == "[]"
