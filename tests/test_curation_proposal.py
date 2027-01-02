"""What the Review API proposes for a flagged album (KAMP-845): pure rules."""

from __future__ import annotations

import subprocess
import sys
from typing import Any

import pytest

from kamp_core import album_evidence as ae
from kamp_core import curation_proposal as cp
from kamp_core import curation_review as cr
from kamp_core.tag_provenance import CORE_TAG_FIELDS

MBID = "11111111-1111-1111-1111-111111111111"


def release(
    n: int = 3,
    *,
    mbid: str = MBID,
    title: str = "Real Album",
    discs: int = 1,
    label: str = "Real Label",
) -> ae.ReleaseValues:
    media = tuple(
        ae.ReleaseMedium(
            position=d,
            format="CD",
            track_count=n,
            tracks=tuple(
                ae.ReleaseTrack(
                    disc=d,
                    position=i,
                    title=f"Real Song {d}-{i}",
                    artist="Real Artist",
                    recording_mbid=f"rec-{d}-{i}",
                    length=200.0,
                )
                for i in range(1, n + 1)
            ),
        )
        for d in range(1, discs + 1)
    )
    return ae.ReleaseValues(
        mbid=mbid,
        title=title,
        album_artist="Real Artist",
        date="2010-06-01",
        original_date="2009",
        label=label,
        release_group_mbid="rg-1",
        media=media,
    )


def member(tid: int, number: int, **values: Any) -> cp.MemberTrack:
    base: dict[str, Any] = {f: "" for f in CORE_TAG_FIELDS}
    base.update(
        title=f"Song {number}",
        artist="Artist",
        album_artist="Artist",
        album="Album",
        release_date="2001",
        track_number=number,
        disc_number=None,
    )
    sources = values.pop("sources", {})
    base.update(values)
    return cp.MemberTrack(
        track_id=tid, values=base, sources=sources, state_hash=f"h{tid}"
    )


class TestPropose:
    def test_only_undoable_fields_that_differ_are_proposed(self) -> None:
        p = cp.propose(7, release(), [member(1, 1), member(2, 2)])
        changes = dict(p.tracks[0].changes)
        assert set(changes) == {
            "title",
            "artist",
            "album_artist",
            "album",
            "label",
            "release_date",
            "mb_release_id",
            "mb_recording_id",
        }
        assert changes["title"] == ("Song 1", "Real Song 1-1")
        assert changes["release_date"] == ("2001", "2010-06-01")
        assert set(changes) <= set(cr.UNDOABLE_FIELDS)
        # Totals, the original date, the release group: never proposed.
        assert all(t.placed for t in p.tracks)

    def test_a_user_field_is_kept_never_proposed(self) -> None:
        m = member(1, 1, sources={"title": "user", "album": "mb"})
        p = cp.propose(7, release(), [m])
        assert "title" not in p.tracks[0].changes
        assert p.tracks[0].kept == ("title",)
        # mb may be corrected by a better match.
        assert "album" in p.tracks[0].changes

    def test_a_matching_album_proposes_nothing(self) -> None:
        r = release(1)
        m = member(
            1,
            1,
            title="Real Song 1-1",
            artist="Real Artist",
            album_artist="Real Artist",
            album="Real Album",
            label="Real Label",
            release_date="2010-06-01",
            mb_release_id=MBID,
            mb_recording_id="rec-1-1",
        )
        p = cp.propose(7, r, [m])
        assert p.empty and p.writes == {}

    def test_matches_are_fields_the_release_has_and_agrees_with(self) -> None:
        m = member(
            1,
            1,
            title="Real Song 1-1",
            album="Real Album",
            sources={"artist": "user"},
        )
        p = cp.propose(7, release(1, label=""), [m])
        t = p.tracks[0]
        # No label on the release, no disc on the file ("disc 1 of 1"), a kept
        # edit and the genre are not matches: only agreeing values are.
        assert t.matches == ("album", "title", "track_number")
        assert t.kept == ("artist",)
        assert not set(t.matches) & (set(t.changes) | set(t.kept))
        out = cp.proposal_json(p)
        assert out["tracks"][0]["matches"] == ["album", "title", "track_number"]

    def test_no_release_matches_nothing(self) -> None:
        assert cp.propose(7, None, [member(1, 1)]).tracks[0].matches == ()

    def test_musicbrainz_ids_count_as_one_differing_field(self) -> None:
        p = cp.propose(7, release(), [member(1, 1), member(2, 2)])
        # title, artist, album_artist, album, label, release_date + the IDs.
        assert cp.differing_fields(p) == 7
        assert cp.differing_fields(cp.propose(7, None, [member(1, 1)])) == 0

    def test_a_case_only_difference_is_a_change(self) -> None:
        m = member(1, 1, album="real album")
        assert "album" in cp.propose(7, release(), [m]).tracks[0].changes

    def test_disc_one_of_one_is_not_written_to_a_file_without_a_disc(self) -> None:
        p = cp.propose(7, release(), [member(1, 1)])
        assert "disc_number" not in p.tracks[0].changes

    def test_a_multi_disc_release_places_by_disc(self) -> None:
        r = release(2, discs=2)
        p = cp.propose(7, r, [member(1, 1, disc_number=2)])
        assert p.tracks[0].changes["title"][1] == "Real Song 2-1"
        # Without a disc on a two-disc release: release-level values only.
        q = cp.propose(7, r, [member(1, 1)])
        assert not q.tracks[0].placed
        assert "title" not in q.tracks[0].changes
        assert "mb_release_id" in q.tracks[0].changes

    def test_an_unplaced_track_gets_release_level_values_only(self) -> None:
        p = cp.propose(7, release(2), [member(1, 9)])
        changes = p.tracks[0].changes
        assert not p.tracks[0].placed
        assert {"title", "artist", "mb_recording_id", "track_number"}.isdisjoint(
            changes
        )
        assert {"album", "mb_release_id"} <= set(changes)

    def test_no_release_is_an_empty_proposal(self) -> None:
        p = cp.propose(7, None, [member(1, 1)])
        assert p.empty and p.release_mbid == ""

    def test_the_token_names_the_state_the_release_and_the_writes(self) -> None:
        m = [member(1, 1)]
        a = cp.propose(7, release(), m)
        assert a.token == cp.propose(7, release(), m).token
        # Only hashes and writes: a shown-only field (KAMP-846's matches)
        # must not move the token.
        assert a.token == cp.proposal_token(7, MBID, a.hashes, a.writes)
        assert a.token != cp.propose(8, release(), m).token
        assert a.token != cp.propose(7, release(mbid="other"), m).token
        assert a.token != cp.propose(7, release(label="Other"), m).token
        moved = [cp.MemberTrack(1, m[0].values, {}, "changed")]
        assert a.token != cp.propose(7, release(), moved).token


class TestCandidates:
    def test_stored_candidates_round_trip(self) -> None:
        values = [release(mbid=f"m{i}", title=f"T{i}") for i in range(4)]
        stored = cp.candidates_json(
            (v, "GB", 0.9 - i / 10, 0.8 - i / 10) for i, v in enumerate(values)
        )
        assert len(stored) == cp.MAX_CANDIDATES
        got = cp.stored_candidates({"evidence": {"candidates": stored}})
        assert [c.mbid for c, _ in got] == ["m0", "m1", "m2"]
        first, first_values = got[0]
        assert first_values == values[0]
        assert (first.title, first.track_count, first.year) == ("T0", 3, "2010")
        assert (first.label, first.country, first.score) == ("Real Label", "GB", 0.9)

    def test_a_version_1_row_falls_back_to_the_best_release(self) -> None:
        best = release()
        evidence = {
            "evidence": {
                "album": {
                    "match": {
                        "release": cr.to_jsonable(best),
                        "best": {"mbid": MBID, "score": 0.7, "evidence": 0.65},
                        "runner_up": {
                            "mbid": "m2",
                            "score": 0.6,
                            "evidence": 0.55,
                            "release_track_count": 4,
                            "date": "2011-01-01",
                            "country": "US",
                        },
                    }
                }
            }
        }
        got = cp.stored_candidates(evidence)
        assert [c.mbid for c, _ in got] == [MBID, "m2"]
        assert got[0][1] == best
        assert got[1][1] is None
        assert (got[1][0].track_count, got[1][0].year) == (4, "2011")
        assert cp.confidence(evidence) == 0.65

    def test_no_match_has_no_candidate_and_no_confidence(self) -> None:
        evidence = {"evidence": {"album": {"match": {"tier": "none"}}}}
        assert cp.stored_candidates(evidence) == []
        assert cp.confidence(evidence) is None
        assert cp.stored_candidates({}) == []

    def test_release_values_json_round_trip(self) -> None:
        values = release(2, discs=2)
        assert ae.release_values_from_json(ae.release_values_to_json(values)) == values
        # The to_jsonable form the evidence stored since KAMP-862 reads too.
        assert ae.release_values_from_json(cr.to_jsonable(values)) == values


class TestGrouping:
    def _item(self, rid: int, reasons: list[str], **kw: Any) -> dict[str, Any]:
        return {"id": rid, "reasons": reasons, "outcome": "fix_and_flag", **kw}

    def test_groups_by_primary_reason_most_severe_first(self) -> None:
        items = [
            self._item(1, ["year_conflict"], confidence=0.9),
            self._item(2, ["no_match_found"], outcome="hold", confidence=None),
            self._item(3, ["year_conflict", "low_confidence_match"], confidence=0.7),
            self._item(4, ["year_conflict"], confidence=0.5),
        ]
        groups = cp.group_items(items)
        assert [g["reason"] for g in groups] == [
            "no_match_found",
            "low_confidence_match",
            "year_conflict",
        ]
        assert groups[0]["text"] == "No match found"
        # Least confident first within a group.
        assert [i["id"] for i in groups[2]["items"]] == [4, 1]

    def test_holds_sort_before_flags_within_a_group(self) -> None:
        items = [
            self._item(1, ["low_confidence_match"], confidence=0.5),
            self._item(2, ["low_confidence_match"], outcome="hold", confidence=0.55),
        ]
        assert [i["id"] for i in cp.group_items(items)[0]["items"]] == [2, 1]

    def test_local_reasons_drop_musicbrainz_ones(self) -> None:
        reasons = ["low_confidence_match", "year_conflict", "no_track_numbers"]
        assert cp.local_reasons(reasons) == ["year_conflict", "no_track_numbers"]

    def test_every_current_reason_has_a_severity(self) -> None:
        assert {r.value for r in ae.Reason} == set(cr.REASON_SEVERITY)
        assert cr.LOCAL_REASONS <= set(cr.REASON_SEVERITY)

    def test_a_retired_code_reads_as_its_successor(self) -> None:
        assert cp.reason_text("unranked_match") == "Matched by album name only"
        assert cp.reason_text("from_the_future") == "from_the_future"


class TestClaims:
    @pytest.mark.parametrize(
        "kind,code",
        [
            (cr.CLAIM_ACCEPT, cr.ACCEPT_IN_PROGRESS),
            (cr.CLAIM_UNDO, cr.UNDO_IN_PROGRESS),
            (None, cr.UNDO_IN_PROGRESS),
        ],
    )
    def test_a_refusal_names_the_writer_holding_the_claim(
        self, kind: str | None, code: str
    ) -> None:
        assert cr.claim_refusal(kind).code == code

    def test_accept_is_complete_only_when_no_track_failed(self) -> None:
        ok = cr.AcceptTrackResult(1, "a", cr.ACCEPT_WRITTEN)
        bad = cr.AcceptTrackResult(2, "b", cr.ACCEPT_FAILED, code=cr.WRITE_FAILED)
        assert cr.accept_complete([ok])
        assert not cr.accept_complete([ok, bad])
        assert set(cr.ACCEPT_FAILURES) <= set(cr.UNDO_FAILURES)
        assert cr.CANNOT_CLEAR_NUMBER not in cr.ACCEPT_FAILURES


def test_the_module_loads_no_sqlite_mutagen_or_musicbrainz() -> None:
    code = (
        "import sys, kamp_core.curation_proposal;"
        "bad = {'sqlite3', 'mutagen', 'musicbrainzngs'} & set(sys.modules);"
        "print(sorted(bad))"
    )
    out = subprocess.run(
        [sys.executable, "-c", code], capture_output=True, text=True, check=True
    )
    assert out.stdout.strip() == "[]"
