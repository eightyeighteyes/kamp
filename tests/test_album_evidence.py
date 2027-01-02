"""KAMP-839: the per-album evidence model (fix, fix-and-flag, or hold).

Pure: hand-built TrackTags and real ``rank_releases`` output over release
dicts rendered by the harness stand-in and parsed by musicbrainzngs, the
shape the product's own lookups see. No mocks, no network.
"""

from __future__ import annotations

import json
import random
import subprocess
import sys
from dataclasses import replace
from typing import Any, Mapping, Sequence

import musicbrainzngs.mbxml as mbxml
import pytest

from kamp_core import album_evidence as ae
from kamp_core.album_normalizer import BANDCAMP_PROVENANCE, PATCH_FIELDS, apply_patches
from kamp_core.album_tags import COMPARED_FIELDS, TrackTags
from kamp_core.recheck import REASONS as RECHECK_REASONS
from kamp_core.release_scoring import ObservedTrack, ReleaseRanking, rank_releases
from kamp_core.tag_provenance import (
    CORE_TAG_FIELDS,
    TAG_FIELDS,
    from_patch_field,
)
from kamp_daemon.tagger import _RELEASE_INCLUDES
from scripts.harness.isolation import REPO_ROOT
from scripts.harness.tagcompare.standin import Catalogue
from tests.test_album_normalizer import random_album

R = ae.Reason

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
    # The body the product's own lookup gets: since KAMP-866 its includes
    # credit every track, which is where a proposed track artist comes from.
    body = Catalogue.of([rel]).release_xml(rel["id"], inc=_RELEASE_INCLUDES)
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
    # Unreadable files, a user edit, and KAMP-874's three lookup codes.
    assert ae.INTERNAL_REASONS
    assert "unranked_match" not in {r.value for r in ae.Reason}  # KAMP-874
    assert ae.REASON_TEXT[R.ALBUM_SEARCH_ONLY] == "Matched by album name only"
    assert ae.REASON_TEXT[R.LOOKUP_FAILED] == "MusicBrainz could not be reached"
    assert ae.REASON_TEXT[R.LOOKUP_REFUSED] == "MusicBrainz refused the request"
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
    for name in CORE_TAG_FIELDS:
        assert ae.EVIDENCE_FIELD[name] in classified, name
    assert "genre" in ae.NEVER_TOUCHED and "label" in ae.MB_OVERWRITE
    for name, classes in ae.FIELD_CLASSES.items():
        assert classes, name
        assert ("never" in classes) == (classes == frozenset({"never"})), name


def test_provenance_names_map_both_ways() -> None:
    # 840 stores release_date and mb_*_id; the classes say date and *_mbid.
    # The detail fields no decision writes (composer, sort names ...) have no
    # evidence name.
    assert set(CORE_TAG_FIELDS) <= set(ae.EVIDENCE_FIELD) <= set(TAG_FIELDS)
    assert {v: k for k, v in ae.EVIDENCE_FIELD.items()} == ae.PROVENANCE_FIELD
    assert ae.PROVENANCE_FIELD["date"] == "release_date"
    assert ae.PROVENANCE_FIELD["release_mbid"] == "mb_release_id"
    # A normaliser patch field records provenance under the same name 840 does.
    for name in PATCH_FIELDS:
        assert ae.PROVENANCE_FIELD.get(name) == from_patch_field(name), name


def test_every_field_musicbrainz_may_write_can_be_protected() -> None:
    """KAMP-850: these five had no column, so a user's value could not hold."""
    assert ae.UNPROTECTABLE == frozenset()


@pytest.mark.parametrize(
    "name,column",
    [
        ("track_total", "track_total"),
        ("disc_total", "disc_total"),
        ("compilation", "compilation"),
        ("original_date", "original_date"),
        ("release_group_mbid", "mb_release_group_id"),
    ],
)
def test_a_users_detail_value_is_kept_from_musicbrainz(name: str, column: str) -> None:
    album = _album()
    rel = album[0].rel_path
    free = ae.decide(_evidence(album, _raw(1)))
    kept = ae.decide(_evidence(album, _raw(1), provenance={rel: {column: "user"}}))
    other = album[1].rel_path

    assert (rel, name) in free.mb_values
    assert (rel, name) not in kept.mb_values
    assert (other, name) in kept.mb_values  # only the track the user edited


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


def test_no_ranking_is_tier_none() -> None:
    # KAMP-874 retired the "unranked" tier: since KAMP-861 every path ranks.
    m = _evidence(_album()).match
    assert (m.tier, m.best, m.source, m.lookup) == ("none", None, "", "none")


def test_the_source_and_the_lookup_are_carried() -> None:
    tracks = _album()
    ranking, release = _ranked(tracks, _raw(1))
    ev = ae.build_album_evidence(
        tracks, ranking, release=release, source="album_search"
    )
    assert (ev.match.tier, ev.match.source) == ("ranked", "album_search")
    for lookup in ("failed", "refused"):
        assert ae.build_album_evidence(tracks, None, lookup=lookup).match.lookup == (
            lookup
        )


def test_the_source_and_the_lookup_are_validated() -> None:
    tracks = _album()
    ranking, release = _ranked(tracks, _raw(1))
    with pytest.raises(ValueError):
        ae.build_album_evidence(tracks, ranking, release=release, source="guess")  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        ae.build_album_evidence(tracks, None, lookup="timeout")  # type: ignore[arg-type]
    with pytest.raises(ValueError):  # a source names the path that ranked
        ae.build_album_evidence(tracks, None, source="recordings")
    with pytest.raises(ValueError):  # a failed lookup ranked nothing
        ae.build_album_evidence(tracks, ranking, release=release, lookup="failed")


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


# ------------------------------------------------------------ decide


def _numbered(n: int, title: str = "Track {i}", **kw: Any) -> list[TrackTags]:
    kw.setdefault("duration", 100)
    return [_track(i, title.format(i=i), **kw) for i in range(1, n + 1)]


def _release_of(n: int, *, number: int = 1, **kw: Any) -> dict[str, Any]:
    tracks = [(f"Track {i}", 100000) for i in range(1, n + 1)]
    return _raw(number, media=[("CD", tracks)], **kw)


def _no_numbers(names: bool) -> list[TrackTags]:
    out = []
    for t in _album(number=None):
        stem = t.filename_stem if names else t.title
        out.append(replace(t, rel_path=f"{stem}.mp3", filename_stem=stem))
    return out


def _cases() -> dict[str, tuple[ae.AlbumEvidence, str, tuple[ae.Reason, ...]]]:
    twin = _raw(2, date="2013-01-01")
    year_off = _album()
    year_off[3] = replace(year_off[3], date="1987")
    late = [replace(t, duration=(t.duration or 0) + 40) for t in _album()]
    unread = _album(4) + [_unreadable("05 - Echo.mp3")]
    two_cd = _raw(
        1,
        media=[
            ("CD", [(f"Track {i}", 100000) for i in range(1, 5)]),
            ("CD", [(f"Track {i}", 100000) for i in range(5, 9)]),
        ],
    )
    four = [(t, s * 1000) for t, s in zip(TITLES[:4], LENGTHS_S)]
    first = _album()[0].rel_path
    return {
        "clean": (_evidence(_album(), _raw(1)), "auto_fix", ()),
        "twin editions": (
            _evidence(_album(), _raw(1), twin),
            "fix_and_flag",
            (R.SEVERAL_CLOSE_MATCHES,),
        ),
        "numbers from file names": (
            _evidence(_no_numbers(names=True), _raw(1)),
            "fix_and_flag",
            (R.NO_TRACK_NUMBERS,),
        ),
        "no numbers anywhere": (
            _evidence(_no_numbers(names=False), _raw(1)),
            "hold",
            (R.NO_TRACK_NUMBERS,),
        ),
        "one year off": (
            _evidence(year_off, _raw(1)),
            "fix_and_flag",
            (R.YEAR_CONFLICT,),
        ),
        "six of eight": (
            _evidence(_numbered(6), _release_of(8)),
            "hold",
            (R.INCOMPLETE_TRACKLIST,),
        ),
        "a whole disc missing": (
            _evidence(_numbered(4, disc=1), two_cd),
            "fix_and_flag",
            (R.INCOMPLETE_TRACKLIST,),
        ),
        "more files than tracks": (
            _evidence(_album(), _raw(1, media=[("CD", four)])),
            "hold",
            (R.LOW_CONFIDENCE_MATCH,),
        ),
        "lengths far off": (
            _evidence(late, _raw(1)),
            "hold",
            (R.LOW_CONFIDENCE_MATCH,),
        ),
        "a weak score": (
            _evidence(_album(), _raw(1, title="Another Record Entirely")),
            "fix_and_flag",
            (R.LOW_CONFIDENCE_MATCH,),
        ),
        # Titles and lengths alone carry 31 of 54 points (KAMP-76's weights),
        # so a release below the floor differs in its titles too.
        "a score below the floor": (
            _evidence(
                _album(),
                _raw(
                    1,
                    title="Another Record",
                    artist="Nobody",
                    media=[("CD", [(f"Unrelated {i}", 100000) for i in range(5)])],
                ),
            ),
            "hold",
            (R.LOW_CONFIDENCE_MATCH,),
        ),
        "three tracks": (
            _evidence(_numbered(3, duration=100), _release_of(3)),
            "fix_and_flag",
            (R.LOW_CONFIDENCE_MATCH,),
        ),
        "no match": (_evidence(_album()), "hold", (R.NO_MATCH_FOUND,)),
        # KAMP-862: how the lookup ended replaces "no match" on a hold.
        "musicbrainz unreachable": (
            _evidence(_album(), lookup="failed"),
            "hold",
            (R.LOOKUP_FAILED,),
        ),
        "musicbrainz refused": (
            _evidence(_album(), lookup="refused"),
            "hold",
            (R.LOOKUP_REFUSED,),
        ),
        # A confident album-name match is written, and flagged.
        "album search only": (
            _evidence(_album(), _raw(1), source="album_search"),
            "fix_and_flag",
            (R.ALBUM_SEARCH_ONLY,),
        ),
        # The files' own release MBID claim is not flagged.
        "claimed by mbid": (
            _evidence(_album(), _raw(1), source="mbid"),
            "auto_fix",
            (),
        ),
        # A tagged EP of three tracks or fewer is still weak (no lengths
        # compared), whatever the source.
        "a claimed three-track EP": (
            _evidence(_numbered(3, duration=100), _release_of(3), source="mbid"),
            "fix_and_flag",
            (R.LOW_CONFIDENCE_MATCH,),
        ),
        "an unreadable file": (
            _evidence(unread, _raw(1)),
            "hold",
            (R.UNREADABLE_TRACKS,),
        ),
        "a user title": (
            _evidence(_album(), _raw(1), provenance={first: {"title": "user"}}),
            "auto_fix",
            (),
        ),
        "a user title differing": (
            _evidence(
                [replace(_album()[0], title="My Name")] + _album()[1:],
                _raw(1),
                provenance={first: {"title": "user"}},
            ),
            "fix_and_flag",
            (R.USER_EDIT_KEPT,),
        ),
        # A hold and a flag together: the hold, with every reason (amendment 16).
        "twin editions, two files short": (
            _evidence(
                _numbered(6),
                _release_of(8),
                _release_of(8, number=2, date="2013-01-01"),
            ),
            "hold",
            (R.SEVERAL_CLOSE_MATCHES, R.INCOMPLETE_TRACKLIST),
        ),
    }


CASES = _cases()


@pytest.mark.parametrize("name", sorted(CASES))
def test_every_outcome_and_its_exact_reasons(name: str) -> None:
    evidence, outcome, reasons = CASES[name]
    decision = ae.decide(evidence)
    assert (decision.outcome, decision.reasons) == (outcome, reasons)
    if outcome == "hold":
        assert decision.mb_fields == frozenset()
        assert decision.writes_musicbrainz is False
    else:
        assert decision.writes_musicbrainz


def test_the_table_covers_every_outcome_and_reason() -> None:
    outcomes = {o for _, o, _ in CASES.values()}
    assert outcomes == {"auto_fix", "fix_and_flag", "hold"}
    seen = {r for _, _, rs in CASES.values() for r in rs}
    # Missing artist or album has its own tests below (MB must fill it).
    assert set(ae.Reason) - {R.MISSING_ARTIST_OR_ALBUM} <= seen


@pytest.mark.parametrize("name", sorted(CASES))
def test_only_an_album_search_source_changes_a_ranked_decision(name: str) -> None:
    # KAMP-862: "recordings" and "mbid" (and KAMP-894's "album") decide
    # exactly as an unnamed source;
    # "album_search" adds its flag and nothing else.
    evidence, _, _ = CASES[name]
    if evidence.match.tier != "ranked":
        return
    plain = ae.decide(replace(evidence, match=replace(evidence.match, source="")))
    for source in ("recordings", "album", "mbid"):
        varied = replace(evidence, match=replace(evidence.match, source=source))
        assert ae.decide(varied) == plain, source
    searched = ae.decide(
        replace(evidence, match=replace(evidence.match, source="album_search"))
    )
    assert set(searched.reasons) == set(plain.reasons) | {R.ALBUM_SEARCH_ONLY}
    assert searched.outcome == ("hold" if plain.outcome == "hold" else "fix_and_flag")
    assert searched.mb_values == plain.mb_values


def test_the_lookup_outcome_names_the_hold_reason() -> None:
    reasons = {
        lookup: ae.decide(_evidence(_album(), lookup=lookup)).reasons
        for lookup in ae.LOOKUP_OUTCOMES
    }
    assert reasons == {
        "none": (R.NO_MATCH_FOUND,),
        "failed": (R.LOOKUP_FAILED,),
        "refused": (R.LOOKUP_REFUSED,),
    }


def test_a_missing_album_tag_is_flagged() -> None:
    blank = _album(album="")
    decision = ae.decide(_evidence(blank, _raw(1)))
    assert decision.outcome == "fix_and_flag"
    assert R.MISSING_ARTIST_OR_ALBUM in decision.reasons
    # MusicBrainz fills it.
    assert (blank[0].rel_path, "album") in decision.mb_fields


def test_an_album_artist_guessed_from_track_artists_is_flagged() -> None:
    guessed = _album()
    guessed = [replace(t, album_artist="") for t in guessed]
    decision = ae.decide(_evidence(guessed, _raw(1)))
    assert decision.reasons == (R.MISSING_ARTIST_OR_ALBUM,)


def test_a_clean_match_writes_the_release_s_values() -> None:
    tracks = _album()
    decision = ae.decide(_evidence(tracks, _raw(1)))
    rel = tracks[0].rel_path
    for name in (
        "title",
        "artist",
        "album",
        "album_artist",
        "date",
        "original_date",
        "release_mbid",
        "release_group_mbid",
        "recording_mbid",
        "track_number",
        "disc_number",
        "track_total",
        "disc_total",
    ):
        assert (rel, name) in decision.mb_fields, name
    names = {f for _, f in decision.mb_fields}
    assert not names & ae.NEVER_TOUCHED
    # The stand-in carries no label: an empty value is never written.
    assert "label" not in names
    assert decision.mb_values[(rel, "recording_mbid")] == _mbid(100)


def test_a_user_field_equal_to_musicbrainz_has_no_effect() -> None:
    tracks = _album()
    rel = tracks[0].rel_path
    decision = ae.decide(
        _evidence(tracks, _raw(1), provenance={rel: {"title": "user"}})
    )
    assert decision.outcome == "auto_fix" and decision.kept_user_fields == frozenset()
    assert (rel, "title") not in decision.mb_fields


def test_a_differing_user_field_is_kept_out_of_both_writers() -> None:
    tracks = _album()
    tracks[3] = replace(tracks[3], date="1987")
    rel = tracks[3].rel_path
    decision = ae.decide(
        _evidence(tracks, _raw(1), provenance={rel: {"release_date": "user"}})
    )
    assert (rel, "date") in decision.kept_user_fields
    assert (rel, "date") not in decision.mb_fields
    assert rel not in [p.rel_path for p in decision.local_patches if p.field == "date"]
    # The normaliser did want it: the user's edit is why it is not written.
    assert any(
        p.rel_path == rel and p.field == "date"
        for p in _evidence(tracks, _raw(1)).local_patches
    )
    assert decision.reasons == (R.YEAR_CONFLICT, R.USER_EDIT_KEPT)


@pytest.mark.parametrize("source", ["mb", "heuristic", "import"])
def test_other_sources_may_be_overwritten(source: str) -> None:
    tracks = [replace(_album()[0], title="Old Name")] + _album()[1:]
    rel = tracks[0].rel_path
    decision = ae.decide(
        _evidence(tracks, _raw(1), provenance={rel: {"title": source}})
    )
    assert (rel, "title") in decision.mb_fields
    assert decision.kept_user_fields == frozenset()


def test_an_exempt_album_is_outside_the_model() -> None:
    bought = [replace(t, sale_item_id="12345") for t in _album()]
    decision = ae.decide(_evidence(bought, _raw(1)))
    assert decision.outcome == "exempt" and decision.exempt == BANDCAMP_PROVENANCE
    assert decision.reasons == () and decision.mb_fields == frozenset()
    assert decision.local_patches == () and not decision.writes_musicbrainz


def test_a_track_one_artist_difference_no_longer_skips_a_strong_match() -> None:
    # The old gate (_mb_tags_conflict) kept every tag when track 1's artist
    # differed from the release's; the evidence weighs the whole album.
    tracks = _album()
    tracks[0] = replace(tracks[0], artist="Guest Singer")
    decision = ae.decide(_evidence(tracks, _raw(1)))
    assert decision.writes_musicbrainz
    assert (tracks[0].rel_path, "artist") in decision.mb_fields


def test_files_that_all_carry_an_mbid_are_still_held_when_short() -> None:
    # The old gate trusted any file with a release MBID (is_tagged).
    tracks = [replace(t, release_mbid=_mbid(1)) for t in _numbered(6)]
    decision = ae.decide(_evidence(tracks, _release_of(8)))
    assert decision.outcome == "hold" and decision.mb_fields == frozenset()


def test_match_confidence_is_one_seam_over_the_match_evidence() -> None:
    assert ae.match_confidence(_evidence(_album(), _raw(1)).match) == "confident"
    assert ae.match_confidence(_evidence(_album()).match) == "reject"
    late = [replace(t, duration=(t.duration or 0) + 40) for t in _album()]
    assert ae.match_confidence(_evidence(late, _raw(1)).match) == "reject"
    three = _evidence(_numbered(3), _release_of(3)).match
    assert ae.match_confidence(three) == "weak"


def test_a_decision_round_trips_through_json() -> None:
    tracks = _album()
    tracks[3] = replace(tracks[3], date="1987")
    decision = ae.decide(_evidence(tracks, _raw(1), _raw(2, date="2013-01-01")))
    data = decision.to_json()
    # Codes, in the ticket's order, are what KAMP-841 stores.
    assert data["reasons"] == ["year_conflict", "several_close_matches"]
    assert json.loads(json.dumps(data)) == data
    assert ae.AlbumDecision.from_json(data) == decision


@pytest.mark.parametrize("code", sorted(ae.HISTORICAL_REASON_CODES))
def test_every_code_ever_stored_still_reads(code: str) -> None:
    # KAMP-862: a stored decision outlives its code. A retired code reads as
    # its replacement; a current one reads as itself.
    data = ae.AlbumDecision(outcome="fix_and_flag", reasons=(R.YEAR_CONFLICT,))
    stored = {**data.to_json(), "reasons": [code]}
    read = ae.AlbumDecision.from_json(stored)
    want = ae.RETIRED_REASONS.get(code) or ae.Reason(code)
    assert read.reasons == (want,)


def test_unranked_match_reads_as_album_search_only() -> None:
    assert ae.RETIRED_REASONS == {"unranked_match": R.ALBUM_SEARCH_ONLY}
    assert ae.HISTORICAL_REASON_CODES >= {r.value for r in ae.Reason}
    assert "unranked_match" in ae.HISTORICAL_REASON_CODES
    # A retired code is never a current one.
    assert not set(ae.RETIRED_REASONS) & {r.value for r in ae.Reason}


def test_an_unpaired_track_still_gets_the_release_level_values() -> None:
    # KAMP-862: written = decided. A track the release can't place keeps its
    # own title, artist and numbers, but takes the release's album-level
    # values, as the live writer always gave it.
    tracks = _album()
    tracks[4] = replace(tracks[4], track_number=9, title="Bonus Thing")
    decision = ae.decide(_evidence(tracks, _raw(1)))
    rel = tracks[4].rel_path
    names = {f for r, f in decision.mb_fields if r == rel}
    assert names >= {"album", "album_artist", "release_mbid", "release_group_mbid"}
    assert not names & {"title", "artist", "recording_mbid", "track_number"}
    assert not names & {"track_total", "disc_number"}


def test_writable_local_patches_drop_the_user_s_fields() -> None:
    tracks = _album()
    tracks[2] = replace(tracks[2], album="Weighing Scale")
    rel = tracks[2].rel_path
    free = ae.writable_local_patches(_evidence(tracks))
    assert (rel, "album") in {(p.rel_path, p.field) for p in free}
    owned = ae.writable_local_patches(
        _evidence(tracks, provenance={rel: {"album": "user"}})
    )
    assert (rel, "album") not in {(p.rel_path, p.field) for p in owned}
    # decide uses the same filter.
    decided = ae.decide(_evidence(tracks, provenance={rel: {"album": "user"}}))
    assert decided.local_patches == owned


# ------------------------------------------------------------ properties


def _fuzz_case(seed: int) -> tuple[list[TrackTags], dict[str, Any]]:
    """A damaged album (the normaliser's generator) and its clean release."""
    rng = random.Random(seed)
    tracks = [
        replace(t, duration=150.0 + i) if t.read_ok else t
        for i, t in enumerate(random_album(rng))
    ]
    count = sum(1 for t in tracks if t.read_ok)
    release = _raw(
        1,
        title="Album",
        artist="Artist",
        date="2001",
        media=[
            ("CD", [(f"Song {i}", (150 + i - 1) * 1000) for i in range(1, count + 1)])
        ],
    )
    return tracks, release


def _fuzz_decision(
    tracks: Sequence[TrackTags], raw: dict[str, Any]
) -> ae.AlbumDecision:
    ranking, release = _ranked(tracks, raw)
    return ae.decide(ae.build_album_evidence(tracks, ranking, release=release))


_SEVERITY = {"auto_fix": 0, "fix_and_flag": 1, "hold": 2, "exempt": 0}


@pytest.mark.parametrize("seed", range(200))
def test_decisions_are_safe_and_never_worse_after_local_repair(seed: int) -> None:
    tracks, raw = _fuzz_case(seed)
    decision = _fuzz_decision(tracks, raw)
    # A hold never writes MusicBrainz data; every non-auto-fix says why.
    if decision.outcome == "hold":
        assert decision.mb_fields == frozenset()
    assert bool(decision.reasons) == (decision.outcome in ("fix_and_flag", "hold"))
    assert list(decision.reasons) == sorted(decision.reasons, key=ae.REASON_ORDER.index)
    # Idempotence (amendment 2): after the local patches the outcome is never
    # worse, a hold stays a hold, and no MusicBrainz data appears from none.
    after = _fuzz_decision(apply_patches(tracks, decision.local_patches), raw)
    assert _SEVERITY[after.outcome] <= _SEVERITY[decision.outcome]
    if decision.outcome == "hold":
        assert after.outcome == "hold"
    if not decision.mb_fields:
        assert not after.mb_fields
