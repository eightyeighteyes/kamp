"""KAMP-838: ``kamp recheck --local-only`` (KAMP-863 kept it as is).

Real scratch DB and files; the daemon is a fake ``post`` (no test ever
connects to a port). Preview writes nothing; --apply hands off to the
daemon when it answers, else writes in process and scans once; every apply
journals the old values.
"""

from __future__ import annotations

import argparse
import io
import json
from pathlib import Path
from typing import Any, Callable

import pytest

from kamp_core.library import LibraryIndex, LibraryScanner
from kamp_core.recheck import apply_unit, build_units, unit_for_album
from kamp_core.tag_reader import read_track_tags
from kamp_core.tag_writer import write_track_fields
from kamp_daemon.recheck_cli import (
    APPLY_PATH,
    JOURNAL_DIR,
    RecheckOptions,
    add_parser,
    options_from_args,
    run_recheck,
)

MakeAudio = Callable[[Path], Path]


@pytest.fixture
def library(tmp_path: Path, make_audio: MakeAudio) -> tuple[LibraryIndex, Path]:
    lib = tmp_path / "lib"
    for i, date in ((1, "2001"), (2, "1987"), (3, "2001")):
        p = make_audio(lib / "B" / "2001 - X" / f"0{i} - s.mp3")
        write_track_fields(
            p, {"album": "X", "album_artist": "B", "date": date, "track_number": i}
        )
    for i in (1, 2):
        p = make_audio(lib / "C" / "Y" / f"0{i}.mp3")
        write_track_fields(p, {"album": "Y", "album_artist": "C", "track_number": i})
    index = LibraryIndex(tmp_path / "library.db")
    LibraryScanner(index).scan(lib)
    yield index, lib
    index.close()


def _run(
    library: tuple[LibraryIndex, Path],
    tmp_path: Path,
    post: Any = None,
    scans: list[Path] | None = None,
    **opts: Any,
) -> tuple[int, str, str]:
    index, lib = library
    out, err = io.StringIO(), io.StringIO()
    code = run_recheck(
        RecheckOptions(**{"local_only": True, **opts}),
        index=index,
        library_path=lib,
        state_dir=tmp_path / "state",
        post=post,
        auth_token="tok",
        scan=(lambda p: scans.append(p)) if scans is not None else None,
        out=out,
        err=err,
    )
    return code, out.getvalue(), err.getvalue()


def _bytes(lib: Path) -> dict[str, bytes]:
    return {str(p): p.read_bytes() for p in sorted(lib.rglob("*.mp3"))}


def test_preview_prints_old_to_new_and_writes_nothing(
    library: tuple[LibraryIndex, Path], tmp_path: Path
) -> None:
    before = _bytes(library[1])
    code, out, _ = _run(library, tmp_path, album_artist="b", album="x")
    assert code == 0
    assert "02 - s.mp3" in out and "date: 1987 -> 2001" in out
    assert "Add --apply" in out
    assert _bytes(library[1]) == before
    assert not (tmp_path / "state").exists()  # no journal for a preview


def test_an_unknown_album_is_exit_2(
    library: tuple[LibraryIndex, Path], tmp_path: Path
) -> None:
    code, _, err = _run(library, tmp_path, album_artist="Nope", album="Never")
    assert code == 2 and "No local album" in err


def test_apply_without_a_daemon_writes_journals_and_scans_once(
    library: tuple[LibraryIndex, Path], tmp_path: Path
) -> None:
    def refused(*_a: Any, **_k: Any) -> Any:
        raise ConnectionError("connection refused")

    scans: list[Path] = []
    code, out, _ = _run(
        library, tmp_path, post=refused, scans=scans, all=True, apply=True
    )
    assert code == 0, out
    assert "not running" in out
    lib = library[1]
    assert read_track_tags(lib / "B" / "2001 - X" / "02 - s.mp3").date == "2001"
    assert scans == [lib]  # exactly one scan, after every write
    journals = list((tmp_path / "state" / JOURNAL_DIR).glob("*.json"))
    assert len(journals) == 1
    entries = json.loads(journals[0].read_text())
    assert {
        "path": str(lib / "B" / "2001 - X" / "02 - s.mp3"),
        "field": "date",
        "old": "1987",
        "new": "2001",
    } in entries


def test_apply_with_a_daemon_hands_off_with_the_preview_token(
    library: tuple[LibraryIndex, Path], tmp_path: Path
) -> None:
    index, lib = library
    calls: list[tuple[str, dict[str, Any], dict[str, str]]] = []

    class _Resp:
        status_code = 200

        def __init__(self, body: Any) -> None:
            self.body = body

        def json(self) -> Any:
            return self.body

    def daemon(url: str, *, json: Any, headers: Any, timeout: float) -> _Resp:
        calls.append((url, json, headers))
        # The fake daemon applies what it is asked to, as the API does.
        unit = unit_for_album(
            build_units(index.recheck_rows()), json["album_artist"], json["album"]
        )
        assert unit is not None
        from kamp_core.recheck import to_json

        return _Resp(to_json(apply_unit(unit, expected_token=json["token"])))

    scans: list[Path] = []
    code, out, _ = _run(
        library,
        tmp_path,
        post=daemon,
        scans=scans,
        album_artist="B",
        album="X",
        apply=True,
        daemon_url="http://127.0.0.1:1/",
    )
    assert code == 0, out
    assert [c[0] for c in calls] == ["http://127.0.0.1:1" + APPLY_PATH]
    assert calls[0][2] == {"X-Kamp-Token": "tok"}
    assert len(calls[0][1]["token"]) == 64
    assert scans == []  # the daemon scans; the CLI must not
    assert read_track_tags(lib / "B" / "2001 - X" / "02 - s.mp3").date == "2001"
    assert list((tmp_path / "state" / JOURNAL_DIR).glob("*.json"))


@pytest.mark.parametrize(
    ("status", "body", "expect"),
    [
        (409, {"detail": "Files changed since the preview"}, "409"),
        (401, None, "401"),
    ],
)
def test_a_daemon_refusal_is_reported_and_exits_1(
    library: tuple[LibraryIndex, Path],
    tmp_path: Path,
    status: int,
    body: Any,
    expect: str,
) -> None:
    class _Resp:
        status_code = status

        def json(self) -> Any:
            if body is None:
                raise ValueError("no JSON")
            return body

    before = _bytes(library[1])
    code, out, _ = _run(
        library,
        tmp_path,
        post=lambda *a, **k: _Resp(),
        album_artist="B",
        album="X",
        apply=True,
    )
    assert code == 1 and expect in out
    assert _bytes(library[1]) == before


def test_apply_reports_a_stale_unit_and_a_failed_file(
    library: tuple[LibraryIndex, Path], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from kamp_daemon import recheck_cli

    real_apply = recheck_cli.apply_unit
    results = iter(["stale", "failed"])

    def fake_apply(unit: Any, *, expected_token: str) -> Any:
        result = real_apply(unit, expected_token=expected_token)
        kind = next(results)
        if kind == "stale":
            return type(result)(plan=result.plan, status="stale")
        return type(result)(
            plan=result.plan, status="applied", failed={"01 - s.mp3": "OSError: x"}
        )

    monkeypatch.setattr(recheck_cli, "apply_unit", fake_apply)
    code, out, _ = _run(library, tmp_path, all=True, apply=True)
    assert code == 1
    assert "changed since the preview" in out
    assert "Not written: 01 - s.mp3: OSError: x" in out


def test_a_skipped_album_says_why(
    library: tuple[LibraryIndex, Path], tmp_path: Path
) -> None:
    index, _ = library
    track = index.recheck_rows()[0]
    index.queue_deferred_op("album_retag", track.track_id, "{}")
    code, out, _ = _run(library, tmp_path, album_artist="B", album="X")
    assert code == 0 and "Skipped: A tag edit is still waiting to finish" in out


def test_an_album_with_nothing_to_change_says_so(
    library: tuple[LibraryIndex, Path], tmp_path: Path
) -> None:
    _run(library, tmp_path, album_artist="B", album="X", apply=True)
    code, out, _ = _run(library, tmp_path, album_artist="B", album="X")
    assert code == 0 and "Nothing to change." in out


@pytest.mark.parametrize(
    ("argv", "ok"),
    [
        (["recheck", "--all"], True),
        (["recheck", "--album-artist", "A", "--album", "B", "--apply"], True),
        (["recheck"], False),
        (["recheck", "--album", "B"], False),
        (["recheck", "--all", "--album", "B"], False),
    ],
)
def test_the_selector_is_required_and_exclusive(argv: list[str], ok: bool) -> None:
    parser = argparse.ArgumentParser()
    add_parser(parser.add_subparsers(dest="command"))
    options = options_from_args(parser.parse_args(argv))
    assert (options is not None) == ok
