"""KAMP-838: the Re-check API.

Real scratch DB and files; the spawn worker is swapped for an inline runner
(``app.state.recheck_runner``) except in one round trip, so the routes'
own logic is what is under test.
"""

from __future__ import annotations

import threading
from pathlib import Path
from typing import Any, Callable
from unittest.mock import MagicMock

import pytest
from fastapi.testclient import TestClient

from kamp_core.library import LibraryIndex, LibraryScanner
from kamp_core.playback import PlaybackState
from kamp_core.recheck import RecheckUnit, apply_unit, plan_unit, to_json
from kamp_core.server import create_app
from kamp_core.tag_reader import read_track_tags
from kamp_core.tag_writer import write_track_fields

MakeAudio = Callable[[Path], Path]
PREVIEW = "/api/v1/albums/recheck/preview"
APPLY = "/api/v1/albums/recheck/apply"


def _inline(op: str, unit: RecheckUnit, **kw: Any) -> dict[str, Any]:
    if op == "plan":
        return to_json(plan_unit(unit))
    return to_json(
        apply_unit(unit, expected_token=kw["token"], locked_paths=kw["locked"])
    )


@pytest.fixture
def setup(tmp_path: Path, make_audio: MakeAudio) -> Any:
    lib = tmp_path / "lib"
    files = []
    for folder, i, date in (
        ("2001 - X", 1, "2001"),
        ("2001 - X", 2, "2001"),
        ("1987 - X", 3, "1987"),
    ):
        p = make_audio(lib / "B" / folder / f"0{i} - s.mp3")
        write_track_fields(
            p, {"album": "X", "album_artist": "B", "date": date, "track_number": i}
        )
        files.append(p)
    db = LibraryIndex(tmp_path / "db.sqlite")
    LibraryScanner(db).scan(lib)
    engine = MagicMock()
    engine.state = PlaybackState()
    queue = MagicMock()
    queue.current.return_value = None
    queue.peek_next.return_value = None
    queue.is_finished = False
    queue.queue_tracks.return_value = ([], -1)
    app = create_app(index=db, engine=engine, queue=queue, library_path=lib)
    app.state.recheck_runner = _inline
    rescans: list[list[Path]] = []
    app.state.on_tags_rewritten = lambda paths: rescans.append(paths)
    client = TestClient(app, raise_server_exceptions=False)
    yield client, app, db, files, queue, rescans
    db.close()


def test_preview_lists_the_change_and_writes_nothing(setup: Any) -> None:
    client, _, _, files, _, rescans = setup
    before = [p.read_bytes() for p in files]
    resp = client.post(PREVIEW, params={"album_artist": "b", "album": "x"})
    assert resp.status_code == 200
    body = resp.json()
    assert body["change_count"] == 1
    assert body["files"][0]["path"] == "1987 - X/03 - s.mp3"
    assert body["files"][0]["changes"] == [
        {"field": "date", "old": "1987", "new": "2001"}
    ]
    assert [p.read_bytes() for p in files] == before and rescans == []


def test_apply_writes_and_asks_for_exactly_one_rescan(setup: Any) -> None:
    client, _, _, files, _, rescans = setup
    token = client.post(PREVIEW, params={"album_artist": "B", "album": "X"}).json()[
        "token"
    ]
    resp = client.post(APPLY, json={"album_artist": "B", "album": "X", "token": token})
    assert resp.status_code == 200
    assert resp.json()["status"] == "applied"
    assert read_track_tags(files[2]).date == "2001"
    assert rescans == [[files[2]]]


def test_a_stale_token_is_409_and_writes_nothing(setup: Any) -> None:
    client, _, _, files, _, rescans = setup
    before = [p.read_bytes() for p in files]
    resp = client.post(APPLY, json={"album_artist": "B", "album": "X", "token": "x"})
    assert resp.status_code == 409
    assert "changed since the preview" in resp.json()["detail"]
    assert [p.read_bytes() for p in files] == before and rescans == []


def test_the_playing_file_is_left_alone(setup: Any) -> None:
    client, _, db, files, queue, rescans = setup
    queue.current.return_value = db.get_track_by_path(files[2])
    token = client.post(PREVIEW, params={"album_artist": "B", "album": "X"}).json()[
        "token"
    ]
    before = files[2].read_bytes()
    resp = client.post(APPLY, json={"album_artist": "B", "album": "X", "token": token})
    body = resp.json()
    assert body["skipped"] == [{"path": "1987 - X/03 - s.mp3", "reason": "Playing now"}]
    assert files[2].read_bytes() == before
    assert rescans == []  # nothing written, nothing to scan


def test_an_unknown_album_is_404_and_a_stream_only_album_422(setup: Any) -> None:
    client, _, db, _, _, _ = setup
    assert (
        client.post(PREVIEW, params={"album_artist": "N", "album": "N"}).status_code
        == 404
    )
    db._conn.execute(  # type: ignore[attr-defined]
        "INSERT INTO albums (album_artist, album) VALUES ('S', 'Streamed')"
    )
    db._conn.commit()  # type: ignore[attr-defined]
    resp = client.post(PREVIEW, params={"album_artist": "S", "album": "Streamed"})
    assert resp.status_code == 422


def _post_in_thread(fn: Callable[[], int], out: list[int]) -> threading.Thread:
    t = threading.Thread(target=lambda: out.append(fn()))
    t.start()
    return t


def test_two_previews_at_once_both_succeed(setup: Any) -> None:
    # React StrictMode (dev) and a double click send the same preview twice;
    # a preview writes nothing, so neither may be refused. The runner blocks
    # until BOTH have started, so this only passes if they truly overlap.
    client, app, _, _, _, _ = setup
    both_started = threading.Barrier(2, timeout=5)

    def overlapping(op: str, unit: RecheckUnit, **kw: Any) -> dict[str, Any]:
        both_started.wait()
        return _inline(op, unit, **kw)

    app.state.recheck_runner = overlapping
    params = {"album_artist": "B", "album": "X"}
    codes: list[int] = []
    threads = [
        _post_in_thread(lambda: client.post(PREVIEW, params=params).status_code, codes)
        for _ in range(2)
    ]
    for t in threads:
        t.join(10)
    assert codes == [200, 200]


def test_an_apply_while_a_preview_is_in_flight_still_works(setup: Any) -> None:
    client, app, _, files, _, _ = setup
    params = {"album_artist": "B", "album": "X"}
    token = client.post(PREVIEW, params=params).json()["token"]
    entered, release = threading.Event(), threading.Event()

    def slow_preview(op: str, unit: RecheckUnit, **kw: Any) -> dict[str, Any]:
        if op == "plan":
            entered.set()
            release.wait(5)
        return _inline(op, unit, **kw)

    app.state.recheck_runner = slow_preview
    preview: list[int] = []
    t = _post_in_thread(
        lambda: client.post(PREVIEW, params=params).status_code, preview
    )
    assert entered.wait(5)
    resp = client.post(APPLY, json={**params, "token": token})
    release.set()
    t.join(5)
    assert resp.status_code == 200 and preview == [200]
    assert read_track_tags(files[2]).date == "2001"


def test_an_apply_while_another_apply_runs_is_409(setup: Any) -> None:
    # Two applies over one unit would each pass the token check and race on
    # the same files, so applies stay exclusive.
    client, app, _, _, _, _ = setup
    params = {"album_artist": "B", "album": "X"}
    token = client.post(PREVIEW, params=params).json()["token"]
    entered, release = threading.Event(), threading.Event()

    def slow_apply(op: str, unit: RecheckUnit, **kw: Any) -> dict[str, Any]:
        if op == "apply":
            entered.set()
            release.wait(5)
        return _inline(op, unit, **kw)

    app.state.recheck_runner = slow_apply
    first: list[int] = []
    t = _post_in_thread(
        lambda: client.post(APPLY, json={**params, "token": token}).status_code, first
    )
    assert entered.wait(5)
    second = client.post(APPLY, json={**params, "token": token})
    release.set()
    t.join(5)
    assert second.status_code == 409 and first == [200]


def test_without_a_daemon_hook_the_server_scans_itself(setup: Any) -> None:
    client, app, db, files, _, _ = setup
    app.state.on_tags_rewritten = None
    token = client.post(PREVIEW, params={"album_artist": "B", "album": "X"}).json()[
        "token"
    ]
    client.post(APPLY, json={"album_artist": "B", "album": "X", "token": token})
    assert {t.release_date for t in db.tracks_for_album("B", "X")} == {"2001"}


def test_a_failing_hook_falls_back_to_a_scan(setup: Any) -> None:
    client, app, db, _, _, _ = setup

    def broken(paths: list[Path]) -> None:
        raise RuntimeError("watcher gone")

    app.state.on_tags_rewritten = broken
    token = client.post(PREVIEW, params={"album_artist": "B", "album": "X"}).json()[
        "token"
    ]
    client.post(APPLY, json={"album_artist": "B", "album": "X", "token": token})
    assert {t.release_date for t in db.tracks_for_album("B", "X")} == {"2001"}


@pytest.mark.parametrize("broken", [False, True])
def test_watcher_events_are_suppressed_before_the_write(
    setup: Any, broken: bool
) -> None:
    # An MP3 whose tag grows is rewritten: its created + dir-modified events
    # arrive during the write, so suppressing afterwards would be too late
    # and the watcher would schedule a second scan (harness B found this).
    client, app, _, files, _, _ = setup
    order: list[str] = []

    def before(paths: list[Path]) -> None:
        order.append("suppress")
        assert sorted(paths) == sorted(files)
        if broken:
            raise RuntimeError("watcher gone")

    def runner(op: str, unit: RecheckUnit, **kw: Any) -> dict[str, Any]:
        order.append(op)
        return _inline(op, unit, **kw)

    app.state.before_tags_rewrite = before
    app.state.recheck_runner = runner
    token = client.post(PREVIEW, params={"album_artist": "B", "album": "X"}).json()[
        "token"
    ]
    resp = client.post(APPLY, json={"album_artist": "B", "album": "X", "token": token})
    assert resp.status_code == 200 and resp.json()["written"]
    assert order == ["plan", "suppress", "apply"]


def test_the_default_runner_is_the_spawn_worker(setup: Any) -> None:
    client, app, _, _, _, _ = setup
    app.state.recheck_runner = None
    resp = client.post(PREVIEW, params={"album_artist": "B", "album": "X"})
    assert resp.status_code == 200 and resp.json()["change_count"] == 1
