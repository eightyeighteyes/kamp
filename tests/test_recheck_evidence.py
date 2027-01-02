"""KAMP-863: Re-check decides by evidence.

Real files, the real lookup child (``recheck_lookup.lookup_unit``) with the
MusicBrainz seam stubbed (``tests/mb_stubs``), the real planner and writer.
Nothing reaches MusicBrainz: ``_mb_call`` raises in an autouse fixture.
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path
from typing import Any, Callable, Iterator
from unittest.mock import patch

import pytest

from kamp_core.library import (
    read_indexable_track,
    write_album_tags_to_file,
    write_meta_tags_to_file,
    write_title_to_file,
)
from kamp_core.recheck import (
    MB_FIELDS,
    LibraryTrackRow,
    RecheckUnit,
    apply_unit,
    build_units,
    mark_user_edits,
    plan_unit,
    review_payload,
    to_json,
)
from kamp_core.recheck_lookup_types import RecheckLookup
from kamp_core.tag_reader import read_track_tags
from kamp_core.tag_writer import write_track_fields
from kamp_daemon.recheck_lookup import lookup_unit
from kamp_daemon.tagger import (
    LookupUnavailableError,
    NoReleaseFoundError,
    ReleaseNotFoundError,
)
from tests.mb_stubs import raw_release, stub_resolve

MakeAudio = Callable[[Path], Path]
TITLES = ("Alpha", "Bravo", "Charlie", "Delta", "Echo")
FIXTURE_S = 0.2  # tests/fixtures/audio/blank.ogg


@pytest.fixture(autouse=True)
def offline() -> Iterator[None]:
    def blocked(*_a: object, **_k: object) -> None:
        raise ReleaseNotFoundError("blocked in tests: MusicBrainz is offline")

    with patch("kamp_daemon.tagger._mb_call", blocked):
        yield


def _album(
    make_audio: MakeAudio,
    folder: Path,
    *,
    n: int = 5,
    dates: tuple[str, ...] = (),
    titles: tuple[str, ...] = TITLES,
    mbid: str = "",
) -> RecheckUnit:
    """*n* OGG tracks of "Clean Album" by "The Band", lightly damaged:
    lower-case titles (MusicBrainz's spelling wins) and no recording ids."""
    for i in range(1, n + 1):
        f = make_audio(folder / f"{i:02d} - {titles[i - 1]}.ogg")
        write_title_to_file(f, titles[i - 1].lower())
        write_album_tags_to_file(f, "Clean Album", "The Band", artist="The Band")
        write_meta_tags_to_file(
            f,
            release_date=dates[i - 1] if dates else "2001",
            mb_release_id=mbid or None,
        )
        write_track_fields(f, {"track_number": i, "track_total": n})
    files = tuple(sorted(p.name for p in folder.iterdir()))
    return RecheckUnit(
        root=str(folder), files=files, albums=(("The Band", "Clean Album"),)
    )


def _release(
    n: int = 5, *, mbid: str = "rel-clean", length: float = FIXTURE_S
) -> dict[str, Any]:
    return raw_release(
        mbid,
        title="Clean Album",
        artist="The Band",
        date="2001",
        rg_mbid="rg-clean",
        media=[[{"title": TITLES[i], "length": length} for i in range(n)]],
    )


def _lookup(unit: RecheckUnit, **stub: Any) -> RecheckLookup:
    with stub_resolve(**stub):
        return lookup_unit(unit, plan_unit(unit))


def _mb(data: dict[str, Any]) -> list[tuple[str, str, Any, Any]]:
    return [
        (f["path"], c["field"], c["old"], c["new"])
        for f in data["files"]
        for c in f["changes"]
        if c.get("source") == "musicbrainz"
    ]


# ---------------------------------------------------------------- outcomes


def test_a_confident_match_is_an_auto_fix_with_musicbrainz_changes(
    tmp_path: Path, make_audio: MakeAudio
) -> None:
    unit = _album(make_audio, tmp_path / "A")
    data = to_json(plan_unit(unit, _lookup(unit, release=_release())))
    assert data["outcome"] == "auto_fix" and data["reasons"] == []
    assert data["creates_review"] is False
    assert data["release"]["mbid"] == "rel-clean"
    changes = _mb(data)
    assert ("01 - Alpha.ogg", "title", "alpha", "Alpha") in changes
    assert ("01 - Alpha.ogg", "release_mbid", "", "rel-clean") in changes
    assert ("05 - Echo.ogg", "recording_mbid", "", "rec-5") in changes
    # Re-check writes only what undo can restore (KAMP-863 review F7).
    assert {c[1] for c in changes} <= {
        "title",
        "artist",
        "album",
        "album_artist",
        "date",
        "label",
        "release_mbid",
        "recording_mbid",
        "track_number",
        "disc_number",
    }
    assert data["musicbrainz"] == {"available": True, "retry_after": 0.0}


def test_a_year_conflict_is_fixed_and_flagged_with_the_reason(
    tmp_path: Path, make_audio: MakeAudio
) -> None:
    unit = _album(
        make_audio, tmp_path / "A", dates=("2001", "2001", "1987", "2001", "2001")
    )
    data = to_json(plan_unit(unit, _lookup(unit, release=_release())))
    assert data["outcome"] == "fix_and_flag"
    assert {"code": "year_conflict", "text": "Tracks disagree on year"} in data[
        "reasons"
    ]
    assert data["creates_review"] is True
    # MusicBrainz's date wins over the local year repair: one change, from MB.
    dated = [
        c
        for f in data["files"]
        for c in f["changes"]
        if f["path"] == "03 - Charlie.ogg" and c["field"] == "date"
    ]
    assert dated == [
        {"field": "date", "old": "1987", "new": "2001", "source": "musicbrainz"}
    ]


def test_no_match_is_a_hold_with_local_repairs_and_no_musicbrainz_change(
    tmp_path: Path, make_audio: MakeAudio
) -> None:
    unit = _album(
        make_audio, tmp_path / "A", dates=("2001", "2001", "1987", "2001", "2001")
    )
    data = to_json(
        plan_unit(unit, _lookup(unit, raises=NoReleaseFoundError("nothing")))
    )
    assert data["outcome"] == "hold"
    assert "no_match_found" in [r["code"] for r in data["reasons"]]
    assert data["release"] is None and _mb(data) == []
    assert [
        (f["path"], c["field"], c["source"])
        for f in data["files"]
        for c in f["changes"]
    ] == [("03 - Charlie.ogg", "date", "local")]


def test_musicbrainz_unreachable_is_a_hold_saying_so(
    tmp_path: Path, make_audio: MakeAudio
) -> None:
    unit = _album(make_audio, tmp_path / "A")
    lookup = _lookup(unit, raises=LookupUnavailableError("503"))
    assert lookup.lookup == "failed" and not lookup.musicbrainz_available
    data = to_json(plan_unit(unit, lookup))
    assert data["outcome"] == "hold"
    assert {"code": "lookup_failed", "text": "MusicBrainz could not be reached"} in (
        data["reasons"]
    )
    assert data["musicbrainz"]["available"] is False


def test_the_cooldown_stand_in_holds_and_asks_nothing(
    tmp_path: Path, make_audio: MakeAudio
) -> None:
    unit = _album(make_audio, tmp_path / "A")
    data = to_json(plan_unit(unit, RecheckLookup.unavailable(42.0)))
    assert data["outcome"] == "hold" and _mb(data) == []
    assert data["musicbrainz"] == {"available": False, "retry_after": 42.0}


def test_every_file_claiming_an_mbid_is_looked_up_by_it(
    tmp_path: Path, make_audio: MakeAudio
) -> None:
    unit = _album(make_audio, tmp_path / "A", mbid="rel-clean")
    with stub_resolve(release=_release(), source="mbid") as resolve:
        lookup = lookup_unit(unit, plan_unit(unit))
    assert resolve.call_args.kwargs["claimed_mbids"] == ["rel-clean"] * 5
    assert lookup.source == "mbid"
    assert to_json(plan_unit(unit, lookup))["release"]["source"] == "mbid"


def test_one_file_without_an_mbid_makes_it_search(
    tmp_path: Path, make_audio: MakeAudio
) -> None:
    unit = _album(make_audio, tmp_path / "A", mbid="rel-clean")
    write_meta_tags_to_file(Path(unit.root) / unit.files[0], mb_release_id="")
    with stub_resolve(release=_release()) as resolve:
        lookup_unit(unit, plan_unit(unit))
    assert resolve.call_args.kwargs["claimed_mbids"] is None


def test_the_hints_carry_the_repaired_numbers_without_writing_them(
    tmp_path: Path, make_audio: MakeAudio
) -> None:
    folder = tmp_path / "A"
    unit = _album(make_audio, folder)
    # Track 3 lost its number; the file name gives it back (KAMP-835).
    import mutagen

    f = mutagen.File(folder / "03 - Charlie.ogg")
    del f["tracknumber"]
    f.save()
    before = (folder / "03 - Charlie.ogg").read_bytes()
    seen: list[list[int]] = []

    def spy(_self: Any, tracks: Any, _keys: Any) -> list[Any]:
        seen.append([t.track_number for t in tracks])
        return []

    with stub_resolve(side_effect=spy):
        lookup_unit(unit, plan_unit(unit))
    assert seen == [[1, 2, 3, 4, 5]]
    assert (folder / "03 - Charlie.ogg").read_bytes() == before


def test_a_skip_is_planned_without_any_lookup(tmp_path: Path) -> None:
    unit = RecheckUnit(root=str(tmp_path), files=("a.ogg",), albums=(), skip="bandcamp")
    data = to_json(plan_unit(unit, RecheckLookup()))
    assert data["skip"] == "bandcamp" and "outcome" not in data


# ---------------------------------------------------------------- token


def test_without_a_lookup_the_plan_is_the_local_one_unchanged(
    tmp_path: Path, make_audio: MakeAudio
) -> None:
    unit = _album(
        make_audio, tmp_path / "A", dates=("2001", "2001", "1987", "2001", "2001")
    )
    data = to_json(plan_unit(unit))
    assert "outcome" not in data and "musicbrainz" not in data
    assert data["files"][0]["changes"] == [
        {"field": "date", "old": "1987", "new": "2001"}
    ]


def test_the_token_names_the_release_and_the_outcome(
    tmp_path: Path, make_audio: MakeAudio
) -> None:
    unit = _album(make_audio, tmp_path / "A")
    a = plan_unit(unit, _lookup(unit, release=_release(mbid="rel-a")))
    b = plan_unit(unit, _lookup(unit, release=_release(mbid="rel-b")))
    local = plan_unit(unit)
    held = plan_unit(unit, RecheckLookup.unavailable(1.0))
    assert len({a.token, b.token, local.token, held.token}) == 4
    assert plan_unit(unit, a.lookup).token == a.token  # deterministic


# ---------------------------------------------------------------- apply


def test_apply_writes_exactly_the_preview_and_reads_it_back(
    tmp_path: Path, make_audio: MakeAudio
) -> None:
    unit = _album(make_audio, tmp_path / "A")
    lookup = _lookup(unit, release=_release())
    plan = plan_unit(unit, lookup)
    result = apply_unit(unit, expected_token=plan.token, lookup=lookup)
    assert result.status == "applied" and not result.failed
    tags = [read_track_tags(Path(unit.root) / rel) for rel in unit.files]
    assert [t.title for t in tags] == list(TITLES)
    assert {t.release_mbid for t in tags} == {"rel-clean"}
    assert [t.recording_mbid for t in tags] == [f"rec-{i}" for i in range(1, 6)]
    assert set(result.mb_written["01 - Alpha.ogg"]) == {
        "title",
        "release_mbid",
        "recording_mbid",
    }
    # Baselines are the files before the write, re-reads after (DB form).
    assert result.baselines["01 - Alpha.ogg"].title == "alpha"
    assert result.rereads["01 - Alpha.ogg"].title == "Alpha"
    data = to_json(result)
    assert data["written"][0]["mb_fields"]
    # A second Re-check over the result finds nothing left to change.
    again = plan_unit(unit, lookup)
    assert again.mb_changes == () and again.changes == ()


def test_a_hold_writes_no_musicbrainz_data(
    tmp_path: Path, make_audio: MakeAudio
) -> None:
    unit = _album(
        make_audio, tmp_path / "A", dates=("2001", "2001", "1987", "2001", "2001")
    )
    lookup = _lookup(unit, raises=NoReleaseFoundError("nothing"))
    plan = plan_unit(unit, lookup)
    result = apply_unit(unit, expected_token=plan.token, lookup=lookup)
    assert result.status == "applied" and result.mb_written == {}
    tags = [read_track_tags(Path(unit.root) / rel) for rel in unit.files]
    assert {t.release_mbid for t in tags} == {""}
    assert {t.recording_mbid for t in tags} == {""}
    assert [t.title for t in tags] == [t.lower() for t in TITLES]
    assert tags[2].date == "2001"  # the local repair landed


def test_apply_with_another_lookup_is_stale_and_writes_nothing(
    tmp_path: Path, make_audio: MakeAudio
) -> None:
    unit = _album(make_audio, tmp_path / "A")
    plan = plan_unit(unit, _lookup(unit, release=_release(mbid="rel-a")))
    other = _lookup(unit, release=_release(mbid="rel-b"))
    before = [(Path(unit.root) / r).read_bytes() for r in unit.files]
    result = apply_unit(unit, expected_token=plan.token, lookup=other)
    assert result.status == "stale"
    assert [(Path(unit.root) / r).read_bytes() for r in unit.files] == before


def test_a_file_that_fails_fails_alone_and_records_what_landed(
    tmp_path: Path, make_audio: MakeAudio
) -> None:
    unit = _album(make_audio, tmp_path / "A")
    lookup = _lookup(unit, release=_release())
    plan = plan_unit(unit, lookup)
    from kamp_core import recheck_write

    real = recheck_write.write_files

    def flaky(path: Path, writes: Any) -> None:
        if path.name == "02 - Bravo.ogg":
            raise OSError("disk full")
        real(path, writes)

    with patch.object(recheck_write, "write_files", flaky):
        result = apply_unit(unit, expected_token=plan.token, lookup=lookup)
    assert "02 - Bravo.ogg" in result.failed and len(result.failed) == 1
    assert "02 - Bravo.ogg" not in result.mb_written
    assert read_track_tags(Path(unit.root) / "02 - Bravo.ogg").release_mbid == ""
    assert read_track_tags(Path(unit.root) / "03 - Charlie.ogg").release_mbid == (
        "rel-clean"
    )


def test_a_partly_landed_write_records_only_what_landed(
    tmp_path: Path, make_audio: MakeAudio
) -> None:
    unit = _album(make_audio, tmp_path / "A")
    lookup = _lookup(unit, release=_release())
    plan = plan_unit(unit, lookup)
    from kamp_core import recheck_write

    real = recheck_write.write_files

    def half(path: Path, writes: Any) -> None:
        # Only the title lands; then the writer fails.
        real(path, {k: v for k, v in writes.items() if k == "title"})
        raise ValueError("bad frame")

    with patch.object(recheck_write, "write_files", half):
        result = apply_unit(unit, expected_token=plan.token, lookup=lookup)
    assert result.mb_written["01 - Alpha.ogg"] == ("title",)
    assert "01 - Alpha.ogg" in result.failed


def test_the_review_payload_is_a_flagged_or_held_albums_only(
    tmp_path: Path, make_audio: MakeAudio
) -> None:
    unit = _album(make_audio, tmp_path / "A")
    fixed = _lookup(unit, release=_release())
    plan = plan_unit(unit, fixed)
    assert (
        review_payload(apply_unit(unit, expected_token=plan.token, lookup=fixed))
        is None
    )
    held = RecheckLookup.unavailable(5.0)
    plan = plan_unit(unit, held)
    payload = review_payload(apply_unit(unit, expected_token=plan.token, lookup=held))
    assert payload is not None
    assert payload["decision"]["outcome"] == "hold"
    assert payload["decision"]["reasons"] == ["lookup_failed"]
    assert payload["candidate_mbid"] == "" and payload["not_undoable"] == []
    json.dumps(payload)  # storable as is


# ---------------------------------------------------------------- units


def test_track_ids_follow_their_files_through_reordering_and_gaps(
    tmp_path: Path, make_audio: MakeAudio
) -> None:
    folder = tmp_path / "B" / "X"
    for name in ("02 - b.ogg", "01 - a.ogg", "03 - unindexed.ogg"):
        make_audio(folder / name)
    rows = [
        LibraryTrackRow(20, 1, "B", "X", str(folder / "02 - b.ogg")),
        LibraryTrackRow(10, 1, "B", "X", str(folder / "01 - a.ogg")),
        # A DB row whose file is gone keeps its id on its own path.
        LibraryTrackRow(30, 1, "B", "X", str(folder / "04 - gone.ogg")),
    ]
    (unit,) = build_units(rows)
    assert unit.files == (
        "01 - a.ogg",
        "02 - b.ogg",
        "03 - unindexed.ogg",
        "04 - gone.ogg",
    )
    assert unit.track_ids == (10, 20, None, 30)
    assert unit.track_id_of("02 - b.ogg") == 20
    assert unit.track_id_of("nope.ogg") is None


def test_changes_to_fields_the_user_edited_are_marked(
    tmp_path: Path, make_audio: MakeAudio
) -> None:
    unit = _album(make_audio, tmp_path / "A")
    data = to_json(plan_unit(unit, _lookup(unit, release=_release())))
    mark_user_edits(data, {"01 - Alpha.ogg": {"title": "user", "artist": "mb"}})
    first = next(f for f in data["files"] if f["path"] == "01 - Alpha.ogg")
    marked = {c["field"]: c.get("user", False) for c in first["changes"]}
    assert marked["title"] is True and marked["release_mbid"] is False


def test_recheck_writes_only_what_undo_restores() -> None:
    """KAMP-850 gave totals and dates provenance; that must not add a write."""
    assert MB_FIELDS == (
        "title",
        "artist",
        "album_artist",
        "album",
        "label",
        "date",
        "release_mbid",
        "recording_mbid",
        "track_number",
        "disc_number",
    )


# ---------------------------------------------------------------- imports

_CHILD = """
import json, sys
import kamp_core.recheck, kamp_core.recheck_write, kamp_core.recheck_lookup_types
print(json.dumps("musicbrainzngs" in sys.modules))
"""


def test_the_core_modules_never_load_musicbrainzngs() -> None:
    out = subprocess.run(
        [sys.executable, "-c", _CHILD],
        capture_output=True,
        text=True,
        check=True,
        timeout=60,
    )
    assert json.loads(out.stdout.strip().splitlines()[-1]) is False


def test_the_db_form_baseline_matches_the_scanner(
    tmp_path: Path, make_audio: MakeAudio
) -> None:
    unit = _album(make_audio, tmp_path / "A")
    lookup = _lookup(unit, release=_release())
    plan = plan_unit(unit, lookup)
    expected = read_indexable_track(Path(unit.root) / "01 - Alpha.ogg")
    result = apply_unit(unit, expected_token=plan.token, lookup=lookup)
    assert result.baselines["01 - Alpha.ogg"] == expected


def test_the_pending_sources_name_each_change_by_who_wrote_it(
    tmp_path: Path, make_audio: MakeAudio
) -> None:
    from kamp_core.tag_provenance import recheck_plan_sources, recheck_written_sources

    unit = _album(
        make_audio, tmp_path / "A", dates=("2001", "2001", "1987", "2001", "2001")
    )
    lookup = _lookup(unit, release=_release())
    plan = plan_unit(unit, lookup)
    data = to_json(plan)
    planned = recheck_plan_sources(data)
    assert ("01 - Alpha.ogg", "title", "mb") in planned
    assert ("01 - Alpha.ogg", "mb_release_id", "mb") in planned
    # The year conflict is repaired by MusicBrainz's date, not locally.
    assert ("03 - Charlie.ogg", "release_date", "mb") in planned
    written = recheck_written_sources(
        to_json(apply_unit(unit, expected_token=plan.token, lookup=lookup))
    )
    assert written[("01 - Alpha.ogg", "mb_recording_id")] == "mb"
    assert set(written) == {(rel, name) for rel, name, _ in planned}
    held = RecheckLookup.unavailable(1.0)
    local = to_json(plan_unit(unit, held))
    assert recheck_written_sources({"status": "stale", "written": []}) == {}
    assert all(s == "heuristic" for _, _, s in recheck_plan_sources(local))
