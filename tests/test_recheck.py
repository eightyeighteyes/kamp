"""KAMP-838: Re-check plans and applies the local repair to library albums.

Every format round-trips through the real reader and writer. "Preview
writes nothing" is checked on bytes and mtime; "apply = preview" through
the token.
"""

from __future__ import annotations

import builtins
import os
import sys
from pathlib import Path
from typing import Any, Callable
from unittest.mock import patch

import mutagen.id3 as id3
import pytest

from kamp_core.recheck import (
    FILE_PLAYING,
    SKIP_BANDCAMP,
    SKIP_MISSING_FILES,
    SKIP_NO_TRACK_NUMBERS,
    SKIP_SEVERAL_ALBUMS,
    SKIP_UNKNOWN_ALBUM,
    SKIP_UNREADABLE,
    LibraryTrackRow,
    RecheckUnit,
    apply_unit,
    build_units,
    plan_unit,
    reason_text,
    to_json,
)
from kamp_core.tag_reader import read_track_tags
from kamp_core.tag_writer import write_track_fields

MakeAudio = Callable[[Path], Path]
FORMATS = [".mp3", ".flac", ".ogg", ".m4a"]


def _track(make_audio: MakeAudio, path: Path, **fields: Any) -> Path:
    make_audio(path)
    if fields:
        write_track_fields(path, fields)
    return path


def _damaged(
    make_audio: MakeAudio, folder: Path, suffix: str, n: int = 4
) -> list[Path]:
    """One album: a stray year on track 2, a blank album on track 4."""
    return [
        _track(
            make_audio,
            folder / f"{i:02d} - Song {i}{suffix}",
            album="" if i == 4 else "Real Album",
            album_artist="The Band",
            date="1987" if i == 2 else "2001",
            track_number=i,
        )
        for i in range(1, n + 1)
    ]


def _unit_of(files: list[Path], album_id: int = 1, **kw: bool) -> RecheckUnit:
    rows = [
        LibraryTrackRow(
            track_id=i,
            album_id=album_id,
            album_artist="The Band",
            album="Real Album",
            path=str(p),
            **kw,
        )
        for i, p in enumerate(files)
    ]
    units = build_units(rows)
    assert len(units) == 1
    return units[0]


def _snapshot(files: list[Path]) -> list[tuple[bytes, int]]:
    return [(p.read_bytes(), p.stat().st_mtime_ns) for p in files]


@pytest.mark.parametrize("suffix", FORMATS)
def test_preview_writes_nothing_and_lists_old_to_new(
    tmp_path: Path, make_audio: MakeAudio, suffix: str
) -> None:
    files = _damaged(make_audio, tmp_path / "The Band" / "2001 - Real Album", suffix)
    before = _snapshot(files)
    plan = plan_unit(_unit_of(files))
    assert _snapshot(files) == before
    got = {(p.rel_path, p.field, p.old, p.new) for p in plan.changes}
    assert (f"02 - Song 2{suffix}", "date", "1987", "2001") in got
    assert (f"04 - Song 4{suffix}", "album", "", "Real Album") in got
    # File-count totals for every file: 4 tracks.
    assert sum(1 for p in plan.changes if p.field == "track_total") == 4
    assert plan.album_after == ("The Band", "Real Album")


@pytest.mark.parametrize("suffix", FORMATS)
def test_apply_writes_exactly_the_preview_and_a_second_plan_is_empty(
    tmp_path: Path, make_audio: MakeAudio, suffix: str
) -> None:
    files = _damaged(make_audio, tmp_path / "X", suffix)
    unit = _unit_of(files)
    plan = plan_unit(unit)
    result = apply_unit(unit, expected_token=plan.token)
    assert result.status == "applied" and not result.failed
    planned: dict[str, set[str]] = {}
    for p in plan.changes:
        planned.setdefault(p.rel_path, set()).add(p.field)
    assert {k: set(v) for k, v in result.written.items()} == planned
    for p in plan.changes:
        assert getattr(read_track_tags(tmp_path / "X" / p.rel_path), p.field) == p.new

    again = plan_unit(unit)
    assert again.changes == () and again.skip == ""
    before = _snapshot(files)
    assert apply_unit(unit, expected_token=again.token).written == {}
    assert _snapshot(files) == before


def test_a_file_touched_after_the_preview_makes_the_apply_stale(
    tmp_path: Path, make_audio: MakeAudio
) -> None:
    files = _damaged(make_audio, tmp_path / "X", ".mp3")
    unit = _unit_of(files)
    plan = plan_unit(unit)
    write_track_fields(files[0], {"album": "Edited Elsewhere"})
    before = _snapshot(files)
    result = apply_unit(unit, expected_token=plan.token)
    assert result.status == "stale"
    assert _snapshot(files) == before


def test_a_playing_file_is_left_alone_and_reported(
    tmp_path: Path, make_audio: MakeAudio
) -> None:
    files = _damaged(make_audio, tmp_path / "X", ".mp3")
    unit = _unit_of(files)
    plan = plan_unit(unit)
    locked = files[1]  # the stray-year track
    before = locked.read_bytes()
    result = apply_unit(unit, expected_token=plan.token, locked_paths=[str(locked)])
    assert result.skipped_files == {locked.name: FILE_PLAYING}
    assert locked.read_bytes() == before
    assert locked.name not in result.written
    assert len(result.written) == len(files) - 1
    assert to_json(result)["skipped"] == [
        {"path": locked.name, "reason": reason_text(FILE_PLAYING)}
    ]


@pytest.mark.parametrize("damage", ["zero_byte", "garbage"])
def test_an_unreadable_file_skips_the_whole_unit(
    tmp_path: Path, make_audio: MakeAudio, damage: str
) -> None:
    files = _damaged(make_audio, tmp_path / "X", ".flac")
    bad = tmp_path / "X" / "05 - Bad.flac"
    bad.write_bytes(b"" if damage == "zero_byte" else b"not a flac at all")
    unit = _unit_of(files)
    assert "05 - Bad.flac" in unit.files  # joined through the folder
    before = _snapshot(files)
    plan = plan_unit(unit)
    assert plan.skip == SKIP_UNREADABLE and plan.changes == ()
    assert apply_unit(unit, expected_token=plan.token).status == "skipped"
    assert _snapshot(files) == before


def test_a_file_deleted_between_plan_and_apply_is_not_recreated(
    tmp_path: Path, make_audio: MakeAudio
) -> None:
    files = _damaged(make_audio, tmp_path / "X", ".mp3")
    unit = _unit_of(files)
    plan = plan_unit(unit)
    files[3].unlink()
    result = apply_unit(unit, expected_token=plan.token)
    assert result.status == "skipped" and result.plan.skip == SKIP_MISSING_FILES
    assert not files[3].exists()


def test_a_file_deleted_during_the_write_is_reported_per_track(
    tmp_path: Path, make_audio: MakeAudio
) -> None:
    files = _damaged(make_audio, tmp_path / "X", ".mp3")
    unit = _unit_of(files)
    plan = plan_unit(unit)
    from kamp_core import tag_writer

    real = tag_writer.write_track_fields

    def vanish_then_write(path: Path, fields: Any) -> Any:
        if path.name.startswith("04"):
            path.unlink()
        return real(path, fields)

    with patch.object(tag_writer, "write_track_fields", vanish_then_write):
        result = apply_unit(unit, expected_token=plan.token)
    assert result.status == "applied"
    assert list(result.failed) == [files[3].name]
    assert "FileNotFoundError" in result.failed[files[3].name]
    assert not files[3].exists()
    assert len(result.written) == 3
    assert to_json(result)["failed"][0]["path"] == files[3].name


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX file modes (KAMP-281)")
@pytest.mark.skipif(
    hasattr(os, "geteuid") and os.geteuid() == 0, reason="root ignores file modes"
)
def test_a_read_only_file_fails_alone(tmp_path: Path, make_audio: MakeAudio) -> None:
    files = _damaged(make_audio, tmp_path / "X", ".mp3")
    unit = _unit_of(files)
    plan = plan_unit(unit)
    files[1].chmod(0o444)
    try:
        result = apply_unit(unit, expected_token=plan.token)
    finally:
        files[1].chmod(0o644)
    assert list(result.failed) == [files[1].name]
    # mutagen wraps the OS error in a MutagenError; the errno stays visible.
    assert "Permission denied" in result.failed[files[1].name]
    assert len(result.written) == 3


def test_a_year_split_across_two_folders_is_joined(
    tmp_path: Path, make_audio: MakeAudio
) -> None:
    # The pre-836 mover filed one stray-year track under its own folder.
    a = [
        _track(
            make_audio,
            tmp_path / "B" / "2001 - X" / f"0{i} - s.mp3",
            album="X",
            album_artist="B",
            date="2001",
            track_number=i,
        )
        for i in (1, 2, 4)
    ]
    b = [
        _track(
            make_audio,
            tmp_path / "B" / "1987 - X" / "03 - s.mp3",
            album="X",
            album_artist="B",
            date="1987",
            track_number=3,
        )
    ]
    unit = _unit_of(a + b)
    assert unit.folders == 2
    plan = plan_unit(unit)
    assert [(p.rel_path, p.field, p.new) for p in plan.changes] == [
        ("1987 - X/03 - s.mp3", "date", "2001")
    ]


def test_two_same_named_releases_in_two_folders_are_never_joined(
    tmp_path: Path, make_audio: MakeAudio
) -> None:
    # One DB album (UNIQUE album_artist, album), two real releases: both
    # folders hold a track 1, so the 1994 one must keep its year.
    old = [
        _track(
            make_audio,
            tmp_path / "W" / "1994 - W" / f"0{i}.mp3",
            album="W",
            album_artist="W",
            date="1994",
            track_number=i,
        )
        for i in (1, 2)
    ]
    new = [
        _track(
            make_audio,
            tmp_path / "W" / "2001 - W" / f"0{i}.mp3",
            album="W",
            album_artist="W",
            date="2001",
            track_number=i,
        )
        for i in (1, 2, 3)
    ]
    unit = _unit_of(old + new)
    before = _snapshot(old + new)
    plan = plan_unit(unit)
    assert plan.skip == SKIP_SEVERAL_ALBUMS and plan.changes == ()
    assert apply_unit(unit, expected_token=plan.token).status == "skipped"
    assert _snapshot(old + new) == before
    assert to_json(plan)["skip_reason"] == "Looks like more than one album"


def test_a_split_with_a_numberless_track_is_refused(
    tmp_path: Path, make_audio: MakeAudio
) -> None:
    a = _track(
        make_audio,
        tmp_path / "B" / "2001 - X" / "01.mp3",
        album="X",
        album_artist="B",
        date="2001",
        track_number=1,
    )
    b = _track(
        make_audio,
        tmp_path / "B" / "1987 - X" / "00 - s.mp3",
        album="X",
        album_artist="B",
        date="1987",
    )
    assert plan_unit(_unit_of([a, b])).skip == SKIP_NO_TRACK_NUMBERS


def test_a_folder_holding_duplicate_numbers_gets_no_year_patch(
    tmp_path: Path, make_audio: MakeAudio
) -> None:
    files = [
        _track(
            make_audio,
            tmp_path / "X" / f"{name}.mp3",
            album="X",
            album_artist="B",
            date=date,
            track_number=n,
        )
        for name, n, date in [("a", 1, "2001"), ("b", 1, "1994"), ("c", 2, "2001")]
    ]
    plan = plan_unit(_unit_of(files))
    assert not any(p.field == "date" for p in plan.changes)


def test_numberless_00_files_get_no_number(
    tmp_path: Path, make_audio: MakeAudio
) -> None:
    # The pre-836 mover names a numberless track "00 - Title" (KAMP-838
    # review F4), so the file name cannot give its number back.
    files = [
        _track(
            make_audio,
            tmp_path / "X" / "01 - a.mp3",
            album="X",
            album_artist="B",
            track_number=1,
        ),
        _track(make_audio, tmp_path / "X" / "00 - b.mp3", album="X", album_artist="B"),
    ]
    plan = plan_unit(_unit_of(files))
    assert not any(p.field == "track_number" for p in plan.changes)
    assert "No track numbers" in {r["reason"] for r in to_json(plan)["refused"]}


def test_an_unknown_album_in_the_tags_is_skipped(
    tmp_path: Path, make_audio: MakeAudio
) -> None:
    files = [
        _track(
            make_audio,
            tmp_path / "A" / f"0{i}.mp3",
            album_artist="A",
            date=d,
            track_number=i,
        )
        for i, d in ((1, "2001"), (2, "1999"), (3, "2001"))
    ]
    before = _snapshot(files)
    plan = plan_unit(_unit_of(files))
    assert plan.skip == SKIP_UNKNOWN_ALBUM and plan.changes == ()
    assert _snapshot(files) == before


def test_a_tag_visible_sale_id_skips_the_unit(
    tmp_path: Path, make_audio: MakeAudio
) -> None:
    files = _damaged(make_audio, tmp_path / "X", ".mp3")
    tags = id3.ID3(str(files[0]))
    tags.add(id3.TXXX(encoding=3, desc="KAMP_SALE_ITEM_ID", text=["123"]))
    tags.save(str(files[0]))
    assert plan_unit(_unit_of(files)).skip == SKIP_BANDCAMP


def test_a_db_provenance_sign_skips_without_reading(
    tmp_path: Path, make_audio: MakeAudio
) -> None:
    files = _damaged(make_audio, tmp_path / "X", ".mp3")
    unit = _unit_of(files, bandcamp=True)
    with patch("kamp_core.recheck.read_album_tags") as read:
        assert plan_unit(unit).skip == SKIP_BANDCAMP
    read.assert_not_called()


def test_recheck_never_reaches_musicbrainz(
    tmp_path: Path, make_audio: MakeAudio
) -> None:
    # Patched at the import boundary (review F11): any attempt to import
    # musicbrainzngs during a plan or an apply raises, and both succeed.
    files = _damaged(make_audio, tmp_path / "X", ".mp3")
    unit = _unit_of(files)
    real_import = builtins.__import__

    def guarded(name: str, *args: Any, **kwargs: Any) -> Any:
        if name.split(".")[0] == "musicbrainzngs":
            raise AssertionError("Re-check imported musicbrainzngs")
        return real_import(name, *args, **kwargs)

    saved = sys.modules.pop("musicbrainzngs", None)
    try:
        with patch.object(builtins, "__import__", guarded):
            plan = plan_unit(unit)
            result = apply_unit(unit, expected_token=plan.token)
    finally:
        if saved is not None:
            sys.modules["musicbrainzngs"] = saved
    assert result.status == "applied" and result.written


def test_to_json_groups_changes_by_file_and_names_reasons(
    tmp_path: Path, make_audio: MakeAudio
) -> None:
    files = _damaged(make_audio, tmp_path / "X", ".mp3")
    out = to_json(plan_unit(_unit_of(files)))
    assert out["skip"] is None and out["file_count"] == 4
    assert out["albums"] == [{"album_artist": "The Band", "album": "Real Album"}]
    song2 = next(f for f in out["files"] if f["path"] == "02 - Song 2.mp3")
    assert {"field": "date", "old": "1987", "new": "2001"} in song2["changes"]
    assert out["change_count"] == sum(len(f["changes"]) for f in out["files"])
    assert len(out["token"]) == 64


def test_an_unsatisfiable_total_is_listed_as_not_changed(
    tmp_path: Path, make_audio: MakeAudio
) -> None:
    from kamp_core.album_normalizer import TagPatch
    from kamp_core.recheck import RecheckPlan

    plan = RecheckPlan(
        unit=RecheckUnit(root=str(tmp_path), files=("a.mp3",), albums=()),
        changes=(TagPatch("a.mp3", "album", "", "X", "r", "consensus"),),
        unsatisfiable=(("a.mp3", "track_total"),),
        refused=(
            ("year_conflict", "date"),
            ("no_track_numbers", "track_number"),
            ("filename_numbers_ambiguous", "track_number"),
        ),
    )
    out = to_json(plan)
    assert out["files"][0]["not_changed"] == [
        {"field": "track_total", "reason": "No number to attach it to"}
    ]
    # Two codes with one user string are listed once.
    assert [r["reason"] for r in out["refused"]] == [
        "Tracks disagree on year",
        "No track numbers",
    ]
    assert reason_text("made_up") == "made_up"
