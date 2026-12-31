"""KAMP-863: ``kamp recheck`` decides by evidence.

The daemon is the real API (``create_app`` behind a TestClient, with the
worker's ops inline and the MusicBrainz seam stubbed), so the CLI's
preview-then-apply loop runs against the real preview cache. The no-daemon
path uses the same inline worker as its spawn runner. Nothing reaches
MusicBrainz or a port.
"""

from __future__ import annotations

import io
from pathlib import Path
from typing import Any, Callable, Iterator
from unittest.mock import MagicMock, patch

import pytest
from fastapi.testclient import TestClient

from kamp_core.library import LibraryIndex, LibraryScanner
from kamp_core.playback import PlaybackState
from kamp_core.server import create_app
from kamp_core.tag_reader import read_track_tags
from kamp_core.tag_writer import write_track_fields
from kamp_daemon.recheck_cli import APPLY_PATH, RecheckOptions, run_recheck
from kamp_daemon.tagger import (
    LookupUnavailableError,
    NoReleaseFoundError,
    ReleaseNotFoundError,
)
from tests.mb_stubs import stub_resolve
from tests.test_recheck_evidence import TITLES, _album, _release
from tests.test_server_recheck import Runner

MakeAudio = Callable[[Path], Path]
URL = "http://daemon"


@pytest.fixture(autouse=True)
def offline() -> Iterator[None]:
    def blocked(*_a: object, **_k: object) -> None:
        raise ReleaseNotFoundError("blocked in tests: MusicBrainz is offline")

    with patch("kamp_daemon.tagger._mb_call", blocked):
        yield


@pytest.fixture
def world(tmp_path: Path, make_audio: MakeAudio) -> Any:
    lib = tmp_path / "lib"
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
    app.state.recheck_runner = Runner()
    app.state.on_tags_rewritten = lambda paths: None
    client = TestClient(app, raise_server_exceptions=False)
    yield db, lib, clean, client, app
    db.close()


class Daemon:
    """``post`` for the CLI, answered by the real API; records each path."""

    def __init__(self, client: TestClient) -> None:
        self.client = client
        self.paths: list[str] = []
        self.codes: list[int] = []

    def __call__(self, url: str, **kw: Any) -> Any:
        kw.pop("timeout", None)
        path = url.removeprefix(URL)
        self.paths.append(path)
        resp = self.client.post(path, **kw)
        self.codes.append(resp.status_code)
        return resp


def _run(
    world: Any,
    tmp_path: Path,
    post: Any,
    scans: list[Path] | None = None,
    runner: Any = None,
    **opts: Any,
) -> tuple[int, str, str]:
    db, lib, *_ = world
    out, err = io.StringIO(), io.StringIO()
    code = run_recheck(
        RecheckOptions(daemon_url=URL, **opts),
        index=db,
        library_path=lib,
        state_dir=tmp_path / "state",
        post=post,
        auth_token=None,
        scan=(lambda p: scans.append(p)) if scans is not None else None,
        out=out,
        err=err,
        runner=runner,
    )
    return code, out.getvalue(), err.getvalue()


def _refused(*_a: Any, **_k: Any) -> Any:
    raise ConnectionError("connection refused")


def test_a_preview_prints_the_outcome_and_writes_nothing(
    world: Any, tmp_path: Path
) -> None:
    _, _, clean, client, _ = world
    root = Path(clean.root)
    before = [(root / r).read_bytes() for r in clean.files]
    daemon = Daemon(client)
    with stub_resolve(release=_release()):
        code, out, _ = _run(
            world, tmp_path, daemon, album_artist="The Band", album="Clean Album"
        )
    assert code == 0, out
    assert "Fixed  [MusicBrainz: Clean Album (rel-clean)]" in out
    assert "title: alpha -> Alpha  [MusicBrainz]" in out
    assert "Add --apply" in out
    assert [(root / r).read_bytes() for r in clean.files] == before
    assert daemon.paths == ["/api/v1/albums/recheck/preview"]


def test_apply_goes_through_the_daemon_and_flags_a_held_album(
    world: Any, tmp_path: Path
) -> None:
    db, _, clean, client, _ = world
    daemon = Daemon(client)
    with stub_resolve(raises=NoReleaseFoundError("nothing")):
        code, out, _ = _run(
            world,
            tmp_path,
            daemon,
            album_artist="The Band",
            album="Clean Album",
            apply=True,
        )
    # A hold with nothing to repair is still applied: it records the review.
    assert code == 0, out
    assert daemon.paths[-1] == APPLY_PATH and daemon.codes[-1] == 200
    (summary,) = db.review_summaries("open")
    assert summary.outcome == "hold"
    assert "1 held" in out


def test_a_long_apply_run_never_meets_an_expired_preview(
    tmp_path: Path, make_audio: MakeAudio, world: Any
) -> None:
    db, lib, _, client, _ = world
    for n in range(40):
        folder = lib / f"Artist {n}" / f"Album {n}"
        for i in (1, 2):
            p = make_audio(folder / f"0{i} - s.mp3")
            write_track_fields(
                p,
                {
                    "album": f"Album {n}",
                    "album_artist": f"Artist {n}",
                    "date": "2001" if i == 1 else "1999",
                    "track_number": i,
                },
            )
    LibraryScanner(db).scan(lib)
    daemon = Daemon(client)
    with stub_resolve(raises=NoReleaseFoundError("nothing")):
        code, out, err = _run(world, tmp_path, daemon, all=True, apply=True)
    assert code == 0, out
    assert "409" not in "".join(str(c) for c in daemon.codes)
    assert daemon.paths.count(APPLY_PATH) == 41
    assert "41 album group(s) to check" in err and "--local-only" in err


def test_an_expired_preview_is_previewed_once_more_and_applied_if_unchanged(
    world: Any, tmp_path: Path
) -> None:
    _, _, clean, client, app = world
    daemon = Daemon(client)
    real = daemon.__call__
    expired = [True]

    def forgetful(url: str, **kw: Any) -> Any:
        if url.endswith(APPLY_PATH) and expired[0]:
            expired[0] = False
            app.state.recheck_cache.pop(kw["json"]["token"])  # a daemon restart
        return real(url, **kw)

    with stub_resolve(release=_release()):
        code, out, _ = _run(
            world,
            tmp_path,
            forgetful,
            album_artist="The Band",
            album="Clean Album",
            apply=True,
        )
    assert code == 0, out
    assert daemon.codes == [200, 409, 200, 200]
    assert read_track_tags(Path(clean.root) / clean.files[0]).title == "Alpha"


def test_an_expired_preview_that_changed_is_not_applied(
    world: Any, tmp_path: Path
) -> None:
    _, _, clean, client, app = world
    daemon = Daemon(client)
    mbids = iter(["rel-a", "rel-b"])

    def forgetful(url: str, **kw: Any) -> Any:
        if url.endswith(APPLY_PATH):
            app.state.recheck_cache.pop(kw["json"]["token"])
        return daemon(url, **kw)

    def each_time(_self: Any, tracks: Any, keys: Any) -> Any:
        from tests.mb_stubs import resolution_for

        return resolution_for(
            _release(mbid=next(mbids)), tracks, keys, source="recordings"
        )

    with stub_resolve(side_effect=each_time):
        code, out, _ = _run(
            world,
            tmp_path,
            forgetful,
            album_artist="The Band",
            album="Clean Album",
            apply=True,
        )
    assert code == 1 and "changed since the preview" in out
    assert read_track_tags(Path(clean.root) / clean.files[0]).title == "alpha"


def test_musicbrainz_unreachable_stops_the_run_before_writing(
    world: Any, tmp_path: Path
) -> None:
    _, _, clean, client, _ = world
    root = Path(clean.root)
    before = [(root / r).read_bytes() for r in clean.files]
    daemon = Daemon(client)
    with stub_resolve(raises=LookupUnavailableError("503")):
        code, out, _ = _run(world, tmp_path, daemon, all=True, apply=True)
    assert code == 1
    assert "MusicBrainz could not be reached" in out and "--local-only" in out
    assert APPLY_PATH not in daemon.paths
    assert [(root / r).read_bytes() for r in clean.files] == before


def test_without_a_daemon_the_lookup_runs_in_the_spawn_runner_and_reviews_land(
    world: Any, tmp_path: Path
) -> None:
    db, lib, clean, _, _ = world
    root = Path(clean.root)
    write_track_fields(root / clean.files[2], {"date": "1987"})
    LibraryScanner(db).scan(lib)
    runner = Runner()
    scans: list[Path] = []
    with stub_resolve(release=_release()):
        code, out, _ = _run(
            world,
            tmp_path,
            _refused,
            scans=scans,
            runner=runner,
            all=True,
            apply=True,
        )
    assert code == 0, out
    assert "not running" in out
    assert runner.calls == ["plan", "apply"]  # the lookup never ran here
    assert scans == [lib]
    tags = [read_track_tags(root / rel) for rel in clean.files]
    assert [t.title for t in tags] == list(TITLES)
    (summary,) = db.review_summaries("open")
    assert summary.outcome == "fix_and_flag"
    track = db.get_track_by_path(root / clean.files[0])
    assert track is not None and db.tag_sources(track.id)["title"] == "mb"
    assert "1 fixed and flagged" in out


def test_a_user_edit_is_shown_in_the_preview(world: Any, tmp_path: Path) -> None:
    db, _, clean, client, _ = world
    tid = db.get_track_by_path(Path(clean.root) / clean.files[0]).id  # type: ignore[union-attr]
    db._record_tag_sources({tid: {"title": "user"}})  # type: ignore[attr-defined]
    db._conn.commit()  # type: ignore[attr-defined]
    with stub_resolve(release=_release()):
        _, out, _ = _run(
            world,
            tmp_path,
            Daemon(client),
            album_artist="The Band",
            album="Clean Album",
        )
    assert "title: alpha -> Alpha  [MusicBrainz]  (you edited this)" in out
