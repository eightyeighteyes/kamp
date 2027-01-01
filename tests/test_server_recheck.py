"""KAMP-838 / KAMP-863: the Re-check API.

Real scratch DB and files; the spawn worker is swapped for an inline runner
(``app.state.recheck_runner``) that runs the worker's own plan and apply
ops in process, with the MusicBrainz seam stubbed (``tests/mb_stubs``):
nothing reaches MusicBrainz (``_mb_call`` raises in an autouse fixture).
One round trip goes through the real spawn worker, local-only.
"""

from __future__ import annotations

import logging
import threading
from pathlib import Path
from typing import Any, Callable, Iterator
from unittest.mock import MagicMock, patch

import pytest
from fastapi.testclient import TestClient

from kamp_core import curation_undo
from kamp_core.library import LibraryIndex, LibraryScanner
from kamp_core.playback import PlaybackState
from kamp_core.recheck import RecheckUnit
from kamp_core.server import create_app
from kamp_core.tag_reader import read_track_tags
from kamp_core.tag_writer import write_track_fields
from kamp_daemon.recheck_worker import _apply, _plan
from kamp_daemon.tagger import (
    LookupUnavailableError,
    NoReleaseFoundError,
    ReleaseNotFoundError,
)
from tests.mb_stubs import stub_resolve
from tests.test_recheck_evidence import TITLES, _album, _release

MakeAudio = Callable[[Path], Path]
PREVIEW = "/api/v1/albums/recheck/preview"
APPLY = "/api/v1/albums/recheck/apply"
CLEAN = {"album_artist": "The Band", "album": "Clean Album"}
BX = {"album_artist": "B", "album": "X"}


@pytest.fixture(autouse=True)
def offline() -> Iterator[None]:
    def blocked(*_a: object, **_k: object) -> None:
        raise ReleaseNotFoundError("blocked in tests: MusicBrainz is offline")

    with patch("kamp_daemon.tagger._mb_call", blocked):
        yield


class Runner:
    """The worker's ops in process; counts the lookups it was asked for."""

    def __init__(self) -> None:
        self.calls: list[str] = []

    def __call__(self, op: str, unit: RecheckUnit, **kw: Any) -> Any:
        self.calls.append(op)
        if op == "plan":
            return _plan(
                unit,
                kw.get("lookup"),
                local_only=kw.get("local_only", False),
                mb_endpoint=None,
                priority=kw.get("priority", "interactive"),
            )
        return _apply(unit, kw["token"], kw["locked"], kw.get("lookup"))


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
    clean = _album(make_audio, lib / "The Band" / "Clean Album")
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
    runner = Runner()
    app.state.recheck_runner = runner
    app.state.review_accept_writer = curation_undo.write_accept
    app.state.review_undo_writer = curation_undo.write_undo
    rescans: list[list[Path]] = []
    app.state.on_tags_rewritten = lambda paths: rescans.append(paths)
    client = TestClient(app, raise_server_exceptions=False)
    yield client, app, db, files, queue, rescans, runner, clean
    db.close()


def _no_match() -> Any:
    return stub_resolve(raises=NoReleaseFoundError("nothing"))


def _reviews(db: LibraryIndex) -> list[Any]:
    return [r for r in db.review_summaries("open")]


def _pending(db: LibraryIndex) -> list[tuple[str, str, str]]:
    return [
        (Path(r[0]).name, r[1], r[2])
        for r in db._conn.execute(  # type: ignore[attr-defined]
            "SELECT uri, field, source FROM pending_tag_sources"
        )
    ]


def _preview_apply(client: TestClient, params: dict[str, str]) -> Any:
    body = client.post(PREVIEW, params=params).json()
    return body, client.post(APPLY, json={**params, "token": body["token"]})


# ---------------------------------------------------------------- KAMP-838


def test_preview_lists_the_change_and_writes_nothing(setup: Any) -> None:
    client, _, db, files, _, rescans, _, _ = setup
    before = [p.read_bytes() for p in files]
    with _no_match():
        resp = client.post(PREVIEW, params={"album_artist": "b", "album": "x"})
    assert resp.status_code == 200
    body = resp.json()
    assert body["change_count"] == 1
    assert body["files"][0]["path"] == "1987 - X/03 - s.mp3"
    assert body["files"][0]["changes"] == [
        {"field": "date", "old": "1987", "new": "2001", "source": "local"}
    ]
    assert body["outcome"] == "hold"
    assert [p.read_bytes() for p in files] == before and rescans == []
    assert _reviews(db) == []  # a preview never records a review


def test_apply_writes_and_asks_for_exactly_one_rescan(setup: Any) -> None:
    client, _, _, files, _, rescans, _, _ = setup
    with _no_match():
        _, resp = _preview_apply(client, BX)
    assert resp.status_code == 200
    assert resp.json()["status"] == "applied"
    assert read_track_tags(files[2]).date == "2001"
    assert rescans == [[files[2]]]


def test_an_unknown_token_is_409_preview_expired_and_writes_nothing(
    setup: Any,
) -> None:
    client, _, _, files, _, rescans, _, _ = setup
    before = [p.read_bytes() for p in files]
    resp = client.post(APPLY, json={**BX, "token": "x"})
    assert resp.status_code == 409
    assert resp.json()["detail"]["code"] == "preview_expired"
    assert [p.read_bytes() for p in files] == before and rescans == []


def test_a_file_changed_since_the_preview_is_409(setup: Any) -> None:
    client, _, _, files, _, _, _, _ = setup
    with _no_match():
        token = client.post(PREVIEW, params=BX).json()["token"]
    write_track_fields(files[0], {"album": "Touched"})
    resp = client.post(APPLY, json={**BX, "token": token})
    assert resp.status_code == 409
    assert "changed since the preview" in resp.json()["detail"]


def test_the_playing_file_is_left_alone(setup: Any) -> None:
    client, _, db, files, queue, rescans, _, _ = setup
    queue.current.return_value = db.get_track_by_path(files[2])
    before = files[2].read_bytes()
    with _no_match():
        _, resp = _preview_apply(client, BX)
    body = resp.json()
    assert body["skipped"] == [{"path": "1987 - X/03 - s.mp3", "reason": "Playing now"}]
    assert files[2].read_bytes() == before
    assert rescans == []  # nothing written, nothing to scan


def test_an_unknown_album_is_404_and_a_stream_only_album_422(setup: Any) -> None:
    client, _, db, _, _, _, _, _ = setup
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


def test_two_ui_previews_at_once_both_succeed(setup: Any) -> None:
    # React StrictMode (dev) and a double click send the same preview twice;
    # a preview writes nothing, so neither may be refused. The runner blocks
    # until BOTH have started, so this only passes if they truly overlap.
    client, app, _, _, _, _, runner, _ = setup
    both_started = threading.Barrier(2, timeout=5)

    def overlapping(op: str, unit: RecheckUnit, **kw: Any) -> Any:
        both_started.wait()
        return runner(op, unit, **kw)

    app.state.recheck_runner = overlapping
    codes: list[int] = []
    with _no_match():
        threads = [
            _post_in_thread(lambda: client.post(PREVIEW, params=BX).status_code, codes)
            for _ in range(2)
        ]
        for t in threads:
            t.join(10)
    assert codes == [200, 200]


def test_a_second_cli_preview_is_409_while_a_ui_preview_still_runs(
    setup: Any,
) -> None:
    client, app, _, _, _, _, runner, _ = setup
    entered, release = threading.Event(), threading.Event()

    def slow(op: str, unit: RecheckUnit, **kw: Any) -> Any:
        if kw.get("priority") == "batch":
            entered.set()
            release.wait(5)
        return runner(op, unit, **kw)

    app.state.recheck_runner = slow
    first: list[int] = []
    with _no_match():
        t = _post_in_thread(
            lambda: client.post(PREVIEW, params={**BX, "origin": "cli"}).status_code,
            first,
        )
        assert entered.wait(5)
        second = client.post(PREVIEW, params={**BX, "origin": "cli"})
        ui = client.post(PREVIEW, params=CLEAN)
        release.set()
        t.join(5)
    assert second.status_code == 409
    assert second.json()["detail"]["code"] == "cli_preview_running"
    assert ui.status_code == 200 and first == [200]


def test_an_apply_while_a_preview_is_in_flight_still_works(setup: Any) -> None:
    client, app, _, files, _, _, runner, _ = setup
    with _no_match():
        token = client.post(PREVIEW, params=BX).json()["token"]
    entered, release = threading.Event(), threading.Event()

    def slow_preview(op: str, unit: RecheckUnit, **kw: Any) -> Any:
        if op == "plan":
            entered.set()
            release.wait(5)
        return runner(op, unit, **kw)

    app.state.recheck_runner = slow_preview
    preview: list[int] = []
    with _no_match():
        t = _post_in_thread(
            lambda: client.post(PREVIEW, params=CLEAN).status_code, preview
        )
        assert entered.wait(5)
        resp = client.post(APPLY, json={**BX, "token": token})
        release.set()
        t.join(5)
    assert resp.status_code == 200 and preview == [200]
    assert read_track_tags(files[2]).date == "2001"


def test_an_apply_while_another_apply_of_the_unit_runs_is_409(setup: Any) -> None:
    # Two applies over one unit would each pass the token check and race on
    # the same files, so applies of one unit stay exclusive.
    client, app, _, _, _, _, runner, _ = setup
    with _no_match():
        token = client.post(PREVIEW, params=BX).json()["token"]
    entered, release = threading.Event(), threading.Event()

    def slow_apply(op: str, unit: RecheckUnit, **kw: Any) -> Any:
        if op == "apply":
            entered.set()
            release.wait(5)
        return runner(op, unit, **kw)

    app.state.recheck_runner = slow_apply
    first: list[int] = []
    t = _post_in_thread(
        lambda: client.post(APPLY, json={**BX, "token": token}).status_code, first
    )
    assert entered.wait(5)
    second = client.post(APPLY, json={**BX, "token": token})
    release.set()
    t.join(5)
    assert second.status_code == 409 and first == [200]


def test_an_apply_of_another_album_is_not_blocked(setup: Any) -> None:
    client, app, _, _, _, _, runner, _ = setup
    with _no_match():
        token_bx = client.post(PREVIEW, params=BX).json()["token"]
        token_clean = client.post(PREVIEW, params=CLEAN).json()["token"]
    entered, release = threading.Event(), threading.Event()

    def slow_apply(op: str, unit: RecheckUnit, **kw: Any) -> Any:
        if op == "apply" and unit.albums == (("B", "X"),):
            entered.set()
            release.wait(5)
        return runner(op, unit, **kw)

    app.state.recheck_runner = slow_apply
    first: list[int] = []
    t = _post_in_thread(
        lambda: client.post(APPLY, json={**BX, "token": token_bx}).status_code, first
    )
    assert entered.wait(5)
    other = client.post(APPLY, json={**CLEAN, "token": token_clean})
    release.set()
    t.join(5)
    assert other.status_code == 200 and first == [200]


def test_without_a_daemon_hook_the_server_scans_itself(setup: Any) -> None:
    client, app, db, _, _, _, _, _ = setup
    app.state.on_tags_rewritten = None
    with _no_match():
        _preview_apply(client, BX)
    assert {t.release_date for t in db.tracks_for_album("B", "X")} == {"2001"}


@pytest.mark.parametrize("broken", [False, True])
def test_watcher_events_are_suppressed_before_the_write(
    setup: Any, broken: bool
) -> None:
    # An MP3 whose tag grows is rewritten: its created + dir-modified events
    # arrive during the write, so suppressing afterwards would be too late
    # and the watcher would schedule a second scan (harness B found this).
    client, app, _, files, _, _, runner, _ = setup
    order: list[str] = []

    def before(paths: list[Path]) -> None:
        order.append("suppress")
        assert sorted(paths) == sorted(files)
        if broken:
            raise RuntimeError("watcher gone")

    def spy(op: str, unit: RecheckUnit, **kw: Any) -> Any:
        order.append(op)
        return runner(op, unit, **kw)

    app.state.before_tags_rewrite = before
    app.state.recheck_runner = spy
    with _no_match():
        _, resp = _preview_apply(client, BX)
    assert resp.status_code == 200 and resp.json()["written"]
    assert order == ["plan", "suppress", "apply"]


def test_the_default_runner_is_the_spawn_worker(setup: Any) -> None:
    # Local only, through the real spawn child (a lookup there could not be
    # stubbed): the --local-only apply path, end to end.
    client, app, db, files, _, _, _, _ = setup
    app.state.recheck_runner = None
    from kamp_core.recheck import build_units, plan_unit, to_json, unit_for_album

    unit = unit_for_album(build_units(db.recheck_rows()), "B", "X")
    assert unit is not None
    token = to_json(plan_unit(unit))["token"]
    resp = client.post(APPLY, json={**BX, "token": token, "local_only": True})
    assert resp.status_code == 200 and resp.json()["status"] == "applied"
    assert read_track_tags(files[2]).date == "2001"


def test_a_local_only_apply_with_a_stale_token_is_409(setup: Any) -> None:
    client, _, _, _, _, _, _, _ = setup
    resp = client.post(APPLY, json={**BX, "token": "nope", "local_only": True})
    assert resp.status_code == 409


# ---------------------------------------------------------------- KAMP-863


def test_apply_writes_the_cached_lookup_and_asks_musicbrainz_nothing(
    setup: Any,
) -> None:
    client, _, db, _, _, _, _, clean = setup
    with stub_resolve(release=_release()) as resolve:
        body, resp = _preview_apply(client, CLEAN)
    assert resolve.call_count == 1  # the preview's; apply made none
    assert body["outcome"] == "auto_fix" and resp.status_code == 200
    root = Path(clean.root)
    tags = [read_track_tags(root / rel) for rel in clean.files]
    assert [t.title for t in tags] == list(TITLES)
    assert {t.release_mbid for t in tags} == {"rel-clean"}
    # The DB holds the re-reads at once, and the provenance says MusicBrainz.
    track = db.get_track_by_path(root / clean.files[0])
    assert track is not None and track.title == "Alpha"
    assert db.tag_sources(track.id)["title"] == "mb"
    assert db.tag_sources(track.id)["mb_release_id"] == "mb"
    assert _reviews(db) == []  # an auto-fix records no review
    assert _pending(db) == []


def test_an_applied_preview_is_gone_from_the_cache(setup: Any) -> None:
    client, _, _, _, _, _, _, _ = setup
    with stub_resolve(release=_release()):
        body, _ = _preview_apply(client, CLEAN)
    again = client.post(APPLY, json={**CLEAN, "token": body["token"]})
    assert again.status_code == 409
    assert again.json()["detail"]["code"] == "preview_expired"


def test_a_flagged_album_gets_a_review_with_candidates_and_undo_restores(
    setup: Any,
) -> None:
    client, _, db, _, _, _, _, clean = setup
    root = Path(clean.root)
    # Track 3's year disagrees: fix and flag.
    write_track_fields(root / clean.files[2], {"date": "1987"})
    LibraryScanner(db).scan(root.parent.parent)
    with stub_resolve(release=_release()):
        body, resp = _preview_apply(client, CLEAN)
    assert body["outcome"] == "fix_and_flag" and body["creates_review"] is True
    assert resp.status_code == 200
    (summary,) = _reviews(db)
    assert summary.outcome == "fix_and_flag" and "year_conflict" in summary.reasons
    item = client.get(f"/api/v1/reviews/{summary.id}").json()
    assert [c["mbid"] for c in item["candidates"]] == ["rel-clean"]
    changed = {(c["field"], c["previous"], c["new"]) for c in item["changes"]}
    assert ("title", "alpha", "Alpha") in changed
    assert ("release_date", "1987", "2001") in changed
    undo = client.post(f"/api/v1/reviews/{summary.id}/undo")
    assert undo.status_code == 200, undo.json()
    tags = [read_track_tags(root / rel) for rel in clean.files]
    assert [t.title for t in tags] == [t.lower() for t in TITLES]
    assert {t.release_mbid for t in tags} == {""}
    assert tags[2].date == "1987"


def test_a_held_album_with_nothing_to_repair_still_gets_a_review(
    setup: Any,
) -> None:
    # KAMP-863 review F1: the common "no match" case has no local repair.
    client, _, db, _, _, _, _, clean = setup
    with _no_match():
        body, resp = _preview_apply(client, CLEAN)
    assert body["change_count"] == 0 and body["outcome"] == "hold"
    assert resp.status_code == 200
    (summary,) = _reviews(db)
    assert summary.outcome == "hold" and list(summary.reasons) == ["no_match_found"]
    assert summary.track_count == len(clean.files)


# ---------------------------------------------------------------- KAMP-884


def _dismissed_hold(client: TestClient, db: LibraryIndex) -> int:
    """Hold Clean Album through a Re-check, then dismiss its review."""
    with _no_match():
        _preview_apply(client, CLEAN)
    (summary,) = _reviews(db)
    assert client.post(f"/api/v1/reviews/{summary.id}/dismiss").status_code == 200
    return int(summary.id)


def test_an_apply_says_the_album_is_in_needs_review(setup: Any) -> None:
    client, *_ = setup
    with _no_match():
        body, resp = _preview_apply(client, CLEAN)
    assert "review_dismissed" not in body
    assert resp.json()["review"] == "open"


def test_an_apply_that_needs_no_review_says_nothing_about_one(setup: Any) -> None:
    client, *_ = setup
    with stub_resolve(release=_release()):
        body, resp = _preview_apply(client, CLEAN)
    assert body["creates_review"] is False
    assert resp.json()["status"] == "applied" and "review" not in resp.json()


def test_a_dismissed_album_with_the_same_tags_is_said_to_stay_dismissed(
    setup: Any,
) -> None:
    client, _, db, *_ = setup
    _dismissed_hold(client, db)
    with _no_match():
        body, resp = _preview_apply(client, CLEAN)
    # The outcome still asks for a review; the album's owner already said no.
    assert body["creates_review"] is True and body["review_dismissed"] is True
    assert resp.json()["review"] == "dismissed"
    assert _reviews(db) == []


def test_a_dismissed_album_the_apply_changes_is_flagged_again(setup: Any) -> None:
    client, _, db, _, _, _, _, clean = setup
    root = Path(clean.root)
    write_track_fields(root / clean.files[2], {"date": "1987"})
    LibraryScanner(db).scan(root.parent.parent)
    with _no_match():
        client.post(PREVIEW, params=CLEAN)
    from kamp_core.recheck import build_units, unit_for_album

    # Dismissed as it is on disk, before any repair.
    unit = unit_for_album(build_units(db.recheck_rows()), "The Band", "Clean Album")
    assert unit is not None
    rid = db.save_recheck_review(
        [t for t in unit.track_ids if t is not None],
        {
            "decision": {"outcome": "hold", "reasons": ["no_match_found"]},
            "evidence": {},
        },
    )
    assert client.post(f"/api/v1/reviews/{rid}/dismiss").status_code == 200
    with _no_match():
        body, resp = _preview_apply(client, CLEAN)
    assert body["change_count"] > 0 and "review_dismissed" not in body
    assert resp.json()["review"] == "open"
    assert len(_reviews(db)) == 1


def test_a_review_that_could_not_be_saved_is_reported(setup: Any) -> None:
    client, _, db, *_ = setup
    with (
        _no_match(),
        patch.object(db, "save_recheck_review", side_effect=RuntimeError("full")),
    ):
        _, resp = _preview_apply(client, CLEAN)
    assert resp.status_code == 200
    assert resp.json()["review"] == "not_saved"


def test_an_album_with_no_indexed_track_reports_its_review_as_not_saved() -> None:
    from types import SimpleNamespace

    from kamp_core.recheck_apply import REVIEW_NOT_SAVED, _save_review

    unit: Any = SimpleNamespace(root="/x", track_ids=(None, None))
    index = MagicMock()
    assert _save_review(index, unit, {}, {}) == REVIEW_NOT_SAVED
    index.save_recheck_review.assert_not_called()


def test_a_preview_survives_a_failed_look_at_the_albums_review(setup: Any) -> None:
    client, _, db, *_ = setup
    with (
        _no_match(),
        patch.object(db, "stays_dismissed", side_effect=RuntimeError("locked")),
    ):
        resp = client.post(PREVIEW, params=CLEAN)
    assert resp.status_code == 200 and "review_dismissed" not in resp.json()


def test_a_new_review_supersedes_the_old_and_carries_its_previous(
    setup: Any,
) -> None:
    client, _, db, _, _, _, _, clean = setup
    root = Path(clean.root)
    ids = [db.get_track_by_path(root / rel).id for rel in clean.files]  # type: ignore[union-attr]
    old = db.save_review(
        ids,
        decision={"outcome": "hold", "reasons": ["no_match_found"]},
        changes=[
            {"track_id": ids[0], "field": "title", "previous": "zulu", "new": "alpha"}
        ],
    )
    write_track_fields(root / clean.files[2], {"date": "1987"})
    LibraryScanner(db).scan(root.parent.parent)
    with stub_resolve(release=_release()):
        _preview_apply(client, CLEAN)
    assert db.get_review(old).resolution == "superseded"  # type: ignore[union-attr]
    (summary,) = _reviews(db)
    item = client.get(f"/api/v1/reviews/{summary.id}").json()
    first = [
        c for c in item["changes"] if c["track_id"] == ids[0] and c["field"] == "title"
    ]
    assert first == [
        {
            "track_id": ids[0],
            "field": "title",
            "previous": "zulu",
            "new": "Alpha",
            "undoable": True,
        }
    ]


def test_changes_to_user_edited_fields_are_marked_and_still_written(
    setup: Any,
) -> None:
    client, _, db, _, _, _, _, clean = setup
    root = Path(clean.root)
    tid = db.get_track_by_path(root / clean.files[0]).id  # type: ignore[union-attr]
    db._record_tag_sources({tid: {"title": "user"}})  # type: ignore[attr-defined]
    db._conn.commit()  # type: ignore[attr-defined]
    with stub_resolve(release=_release()):
        body, resp = _preview_apply(client, CLEAN)
    first = next(f for f in body["files"] if f["path"] == clean.files[0])
    title = next(c for c in first["changes"] if c["field"] == "title")
    assert title["user"] is True
    assert all(not c.get("user") for c in first["changes"] if c["field"] != "title")
    assert resp.status_code == 200
    assert read_track_tags(root / clean.files[0]).title == "Alpha"
    assert db.tag_sources(tid)["title"] == "mb"


def test_musicbrainz_down_starts_the_cooldown_and_the_next_preview_asks_nothing(
    setup: Any,
) -> None:
    client, app, _, _, _, _, _, _ = setup
    with stub_resolve(raises=LookupUnavailableError("503")) as resolve:
        first = client.post(PREVIEW, params=CLEAN).json()
        second = client.post(PREVIEW, params=CLEAN).json()
    assert resolve.call_count == 1
    assert first["musicbrainz"]["available"] is False
    assert first["musicbrainz"]["retry_after"] >= 60
    assert second["musicbrainz"]["available"] is False
    assert (
        0 < second["musicbrainz"]["retry_after"] <= first["musicbrainz"]["retry_after"]
    )
    assert app.state.musicbrainz_gate.retry_after() > 0


def test_a_preview_during_the_cooldown_does_not_extend_it(setup: Any) -> None:
    client, app, _, _, _, _, _, _ = setup
    gate = app.state.musicbrainz_gate
    now = [1000.0]
    gate.clock = lambda: now[0]
    gate.start_cooldown(None)
    now[0] += 30
    with stub_resolve(release=_release()) as resolve:
        body = client.post(PREVIEW, params=CLEAN).json()
    resolve.assert_not_called()
    assert body["outcome"] == "hold" and body["musicbrainz"]["retry_after"] == 30
    assert gate.retry_after() == 30


def test_a_slow_child_that_times_out_does_not_start_the_cooldown(
    setup: Any,
) -> None:
    client, app, _, _, _, _, _, _ = setup

    def stuck(op: str, unit: RecheckUnit, **kw: Any) -> Any:
        raise RuntimeError("Re-check timed out after 900 s")

    app.state.recheck_runner = stuck
    assert client.post(PREVIEW, params=CLEAN).status_code == 500
    assert app.state.musicbrainz_gate.retry_after() == 0


def test_the_review_api_and_recheck_share_one_cooldown(setup: Any) -> None:
    client, app, _, _, _, _, _, _ = setup
    with stub_resolve(raises=LookupUnavailableError("503")):
        client.post(PREVIEW, params=CLEAN)
    # The Review API's own gate is the same object.
    from kamp_core.review_api import CoolingDown

    with pytest.raises(CoolingDown):
        app.state.musicbrainz_gate.fetch(lambda _m: None, "x")


def test_an_apply_while_musicbrainz_is_down_writes_local_repairs_and_a_hold(
    setup: Any,
) -> None:
    client, _, db, files, _, _, _, _ = setup
    with stub_resolve(raises=LookupUnavailableError("503")):
        body, resp = _preview_apply(client, BX)
    assert body["musicbrainz"]["available"] is False
    assert resp.status_code == 200
    assert read_track_tags(files[2]).date == "2001"
    (summary,) = _reviews(db)
    assert summary.outcome == "hold" and "lookup_failed" in summary.reasons
    tid = db.get_track_by_path(files[2]).id  # type: ignore[union-attr]
    assert db.tag_sources(tid)["release_date"] == "heuristic"


def test_a_held_album_gets_no_musicbrainz_tags(setup: Any) -> None:
    client, _, _, _, _, _, _, clean = setup
    root = Path(clean.root)
    with _no_match():
        _preview_apply(client, CLEAN)
    tags = [read_track_tags(root / rel) for rel in clean.files]
    assert {t.release_mbid for t in tags} == {""}
    assert {t.recording_mbid for t in tags} == {""}


def test_unwritten_heuristic_rows_are_dropped(setup: Any) -> None:
    # The local-repair branch of the pending sources: the playing file's
    # date row must not survive for a later, unrelated scan (KAMP-840).
    client, _, db, files, queue, _, _, _ = setup
    queue.current.return_value = db.get_track_by_path(files[2])
    with _no_match():
        _preview_apply(client, BX)
    assert _pending(db) == []


def test_unwritten_mb_rows_are_dropped(setup: Any) -> None:
    # The MusicBrainz branch: the playing file's mb rows go too.
    client, _, db, _, queue, _, _, clean = setup
    root = Path(clean.root)
    queue.current.return_value = db.get_track_by_path(root / clean.files[0])
    with stub_resolve(release=_release()):
        _, resp = _preview_apply(client, CLEAN)
    assert resp.json()["skipped"][0]["path"] == clean.files[0]
    assert _pending(db) == []
    assert read_track_tags(root / clean.files[0]).release_mbid == ""


def test_a_failed_child_drops_every_pending_row(setup: Any) -> None:
    client, app, db, _, _, _, runner, _ = setup
    with stub_resolve(release=_release()):
        token = client.post(PREVIEW, params=CLEAN).json()["token"]

    def broken(op: str, unit: RecheckUnit, **kw: Any) -> Any:
        assert _pending(db)  # left before the write
        raise RuntimeError("child died")

    app.state.recheck_runner = broken
    assert client.post(APPLY, json={**CLEAN, "token": token}).status_code == 500
    assert _pending(db) == []


def test_an_apply_while_a_review_write_holds_the_album_is_409(setup: Any) -> None:
    client, _, db, _, _, _, _, clean = setup
    root = Path(clean.root)
    ids = [db.get_track_by_path(root / rel).id for rel in clean.files]  # type: ignore[union-attr]
    rid = db.save_review(ids, decision={"outcome": "hold", "reasons": []})
    assert db._take_write_claim(rid, "undo") or True  # type: ignore[attr-defined]
    db._conn.commit()  # type: ignore[attr-defined]
    before = [(root / r).read_bytes() for r in clean.files]
    with stub_resolve(release=_release()):
        _, resp = _preview_apply(client, CLEAN)
    assert resp.status_code == 409
    assert resp.json()["detail"]["code"] == "review_write_running"
    assert [(root / r).read_bytes() for r in clean.files] == before
    assert _pending(db) == []


def test_a_review_undo_during_a_recheck_apply_is_refused(setup: Any) -> None:
    client, app, db, _, _, _, runner, clean = setup
    root = Path(clean.root)
    ids = [db.get_track_by_path(root / rel).id for rel in clean.files]  # type: ignore[union-attr]
    rid = db.save_review(
        ids,
        decision={"outcome": "hold", "reasons": []},
        changes=[
            {"track_id": ids[0], "field": "title", "previous": "zulu", "new": "alpha"}
        ],
    )
    with stub_resolve(release=_release()):
        token = client.post(PREVIEW, params=CLEAN).json()["token"]
    seen: list[Any] = []

    def during(op: str, unit: RecheckUnit, **kw: Any) -> Any:
        if op == "apply":
            seen.append(client.post(f"/api/v1/reviews/{rid}/undo"))
        return runner(op, unit, **kw)

    app.state.recheck_runner = during
    assert client.post(APPLY, json={**CLEAN, "token": token}).status_code == 200
    assert seen[0].status_code == 409
    assert seen[0].json()["code"] == "recheck_in_progress"
    # The claim was released. (An auto-fix leaves the old review in place,
    # now stale: a known follow-up.)
    row = db._conn.execute(  # type: ignore[attr-defined]
        "SELECT undo_claimed_at, write_claim FROM curation_reviews WHERE id = ?",
        (rid,),
    ).fetchone()
    assert tuple(row) == (None, None)
    again = client.post(f"/api/v1/reviews/{rid}/undo")
    assert again.json().get("code") != "recheck_in_progress"


def test_the_preview_logs_its_latency(
    setup: Any, caplog: pytest.LogCaptureFixture
) -> None:
    client, _, _, _, _, _, _, _ = setup
    with stub_resolve(release=_release()), caplog.at_level(logging.INFO):
        client.post(PREVIEW, params={**CLEAN, "origin": "cli"})
    lines = [r.getMessage() for r in caplog.records if "Re-check preview of" in r.msg]
    assert len(lines) == 1
    assert "origin=cli, outcome=auto_fix, musicbrainz=asked" in lines[0]


def test_a_ui_preview_survives_a_long_cli_run(setup: Any) -> None:
    client, app, _, _, _, _, _, _ = setup
    with stub_resolve(release=_release()):
        ui = client.post(PREVIEW, params=CLEAN).json()["token"]
    cache = app.state.recheck_cache
    entry = cache.get(ui)
    for i in range(40):
        cache.put(f"cli-{i}", unit=entry.unit, lookup=None, plan={}, origin="cli")
    assert cache.get(ui) is not None
    assert client.post(APPLY, json={**CLEAN, "token": ui}).status_code == 200
