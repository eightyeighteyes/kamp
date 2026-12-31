"""Re-check records ``heuristic`` for exactly what it wrote (KAMP-840).

Since KAMP-863 the server's apply writes the cached preview, so it leaves
exactly the plan's rows (``heuristic`` local, ``mb`` MusicBrainz), drops
the unwritten ones, and upserts the child's re-reads, which consumes the
rest. The CLI's local-only path leaves exactly its plan's fields and its
scan records them. Either way what was written is recorded and nothing else.
"""

from __future__ import annotations

import io
import os
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

from kamp_core.library import LibraryIndex, LibraryScanner
from kamp_daemon import recheck_cli
from kamp_daemon.recheck_cli import RecheckOptions, run_recheck
from tests.test_server_recheck import (  # noqa: F401 (fixtures)
    APPLY,
    PREVIEW,
    offline,
    setup,
)


def _pending(db: LibraryIndex) -> list[tuple[str, str, str]]:
    rows = db._conn.execute(
        "SELECT uri, field, source FROM pending_tag_sources ORDER BY uri, field"
    ).fetchall()
    return [(os.path.basename(r[0]), r[1], r[2]) for r in rows]


def _rescan(db: LibraryIndex, files: list[Path]) -> None:
    for p in files:
        st = p.stat()
        os.utime(p, (st.st_atime, st.st_mtime + 2))
    LibraryScanner(db).scan(files[0].parents[2])


def _not_import(db: LibraryIndex, path: Path) -> dict[str, str]:
    track = db.get_track_by_path(path)
    assert track is not None
    return {f: s for f, s in db.tag_sources(track.id).items() if s != "import"}


def _token(client: Any) -> str:
    resp = client.post(PREVIEW, params={"album_artist": "B", "album": "X"})
    return str(resp.json()["token"])


def _apply(client: Any, token: str) -> Any:
    return client.post(APPLY, json={"album_artist": "B", "album": "X", "token": token})


def test_an_apply_leaves_only_what_it_wrote_and_the_scan_records_it(
    setup: Any,
) -> None:
    client, _, db, files, *_ = setup
    assert _apply(client, _token(client)).status_code == 200
    # The apply's own upsert consumed the row it left and recorded it.
    assert _pending(db) == []
    assert _not_import(db, files[2]) == {"release_date": "heuristic"}
    _rescan(db, files)
    assert _not_import(db, files[2]) == {"release_date": "heuristic"}
    assert _not_import(db, files[0]) == {}
    assert _pending(db) == []


def test_a_stale_apply_leaves_nothing(setup: Any) -> None:
    client, _, db, _, *_ = setup
    assert _apply(client, "not-the-token").status_code == 409
    assert _pending(db) == []


def test_a_skipped_playing_file_leaves_nothing(setup: Any) -> None:
    client, _, db, files, queue, *_ = setup
    queue.current.return_value = db.get_track_by_path(files[2])
    assert _apply(client, _token(client)).status_code == 200
    assert _pending(db) == []


def test_a_runner_that_raises_leaves_nothing(setup: Any) -> None:
    client, app, db, _, *_ = setup
    token = _token(client)

    def boom(op: str, unit: Any, **kw: Any) -> dict[str, Any]:
        raise RuntimeError("child died")

    app.state.recheck_runner = boom
    assert _apply(client, token).status_code == 500
    assert _pending(db) == []


def test_a_recording_failure_never_stops_the_repair(setup: Any) -> None:
    client, _, db, files, *_ = setup
    token = _token(client)
    with patch.object(
        LibraryIndex, "add_pending_tag_sources", side_effect=RuntimeError("db")
    ):
        resp = _apply(client, token)
    assert resp.status_code == 200 and resp.json()["status"] == "applied"
    _rescan(db, files)
    assert _not_import(db, files[2]) == {}  # lost row reads as import


# ---------------------------------------------------------------- CLI


def _cli(
    db: LibraryIndex, files: list[Path], tmp_path: Path, *, scan: bool = True
) -> int:
    return run_recheck(
        RecheckOptions(album_artist="B", album="X", apply=True, local_only=True),
        index=db,
        library_path=files[0].parents[2],
        state_dir=tmp_path / "state",
        post=None,
        auth_token=None,
        scan=(lambda p: _rescan(db, files)) if scan else None,
        out=io.StringIO(),
        err=io.StringIO(),
    )


def test_the_cli_without_a_daemon_records_its_plan(setup: Any, tmp_path: Path) -> None:
    _, _, db, files, *_ = setup
    assert _cli(db, files, tmp_path) == 0
    assert _not_import(db, files[2]) == {"release_date": "heuristic"}
    assert _not_import(db, files[0]) == {}
    assert _pending(db) == []


def test_the_cli_drops_its_rows_when_the_unit_went_stale(
    setup: Any, tmp_path: Path
) -> None:
    _, _, db, files, *_ = setup
    # No scan here: the CLI's own scan would consume the rows anyway, and
    # this is about the drop (a stale unit in --all is followed by others).
    with patch.object(
        recheck_cli, "apply_unit", side_effect=lambda unit, **kw: _stale(unit)
    ):
        assert _cli(db, files, tmp_path, scan=False) == 1
    assert _pending(db) == []


def test_the_cli_drops_its_rows_when_the_apply_raises(
    setup: Any, tmp_path: Path
) -> None:
    _, _, db, files, *_ = setup
    with (
        patch.object(recheck_cli, "apply_unit", side_effect=OSError("disk")),
        pytest.raises(OSError),
    ):
        _cli(db, files, tmp_path)
    assert _pending(db) == []


def _stale(unit: Any) -> Any:
    from kamp_core.recheck import RecheckResult, plan_unit

    return RecheckResult(plan=plan_unit(unit), status="stale")
