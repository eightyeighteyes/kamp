"""KAMP-847: undo that returns the album, reopen, retry and dismiss.

The Review API over a real index and real files, as in ``test_review_api``.
The rules here protect the user's tags: an undo from the Needs Review view
takes back what that accept wrote and nothing the import wrote before it.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path
from typing import Any, Callable, Iterator

import pytest

from kamp_core import curation_review as cr
from kamp_core import curation_undo
from kamp_core.library import _read_tags
from tests.test_curation_review_apply import MBID, OTHER, release
from tests.test_curation_review_db import bump, scan
from tests.test_curation_review_undo import apply_fix
from tests.test_review_api import UNSTORED, Env, _album, _decision, _evidence

MakeAudio = Callable[[Path], Path]

posix_modes = pytest.mark.skipif(
    sys.platform == "win32", reason="chmod is POSIX here (KAMP-281)"
)


@pytest.fixture
def env(tmp_path: Path, make_audio: MakeAudio) -> Iterator[Env]:
    e = Env(tmp_path, make_audio)
    yield e
    e.index.close()


def _undo(env: Env, rid: int, **body: Any) -> Any:
    return env.client.post(
        f"/api/v1/reviews/{rid}/undo", json={"return_to_list": True, **body}
    )


def _reopen(env: Env, rid: int) -> Any:
    return env.client.post(f"/api/v1/reviews/{rid}/reopen")


def _open_ids(env: Env) -> list[int]:
    body = env.client.get("/api/v1/reviews").json()
    return [i["id"] for g in body["groups"] for i in g["items"]]


def _state(paths: list[Path]) -> list[tuple[bytes, int]]:
    return [(p.read_bytes(), p.stat().st_mtime_ns) for p in paths]


def _tags(path: Path) -> tuple[str, str, str]:
    t = _read_tags(path)
    assert t is not None
    return t.album, t.release_date, t.title


def _imported(env: Env, *values: Any) -> int:
    """A fix-and-flag album: the import's own fix is on disk and recorded."""
    changes = apply_fix(
        env.index,
        env.root,
        env.paths,
        env.ids,
        {t: {"album": "Import Fix", "release_date": "2001-05-06"} for t in env.ids},
    )
    return env.index.save_review(
        env.ids,
        decision=_decision("fix_and_flag", "year_conflict"),
        evidence=_evidence(*(values or (release(),))),
        changes=changes,
    )


def _partial(env: Env, rid: int, locked: list[Path], **kw: Any) -> dict[str, Any]:
    token = kw.pop("token", None) or env.item(rid)["proposal_token"]
    for p in locked:
        os.chmod(p, 0o444)
    try:
        resp = env.accept(rid, token, **kw)
    finally:
        for p in locked:
            os.chmod(p, 0o644)
    assert resp.status_code == 200, resp.text
    body: dict[str, Any] = resp.json()
    return body


# ---------------------------------------------------------------- undo returns it


def test_undo_lists_the_album_again_and_it_can_be_accepted_again(env: Env) -> None:
    rid = env.hold(release())
    for _ in range(2):
        item = env.item(rid)
        assert item["status"] == cr.OPEN and item["check"]["ok"]
        assert env.accept(rid, item["proposal_token"]).status_code == 200
        assert _open_ids(env) == []
        resp = _undo(env, rid)
        assert resp.status_code == 200, resp.text
        body = resp.json()
        assert body["status"] == cr.OPEN
        assert {r["status"] for r in body["results"]} == {cr.UNDO_RESTORED}
        assert body["item"]["last_apply"] is None
        assert body["item"]["resolution"] is None
        assert all(_album(p) == "Album" for p in env.paths)
        assert _open_ids(env) == [rid]
        # A rescan reads back Kamp's own write: the album stays listed.
        scan(env.index, env.root)
        assert env.item(rid)["status"] == cr.OPEN


def test_undo_of_an_accept_keeps_the_imports_fix(env: Env) -> None:
    rid = _imported(env)
    before = [_tags(p) for p in env.paths]
    item = env.item(rid)
    imported = item["changes"]
    assert env.accept(rid, item["proposal_token"]).status_code == 200
    assert all(_album(p) == "Real Album" for p in env.paths)
    resp = _undo(env, rid)
    assert resp.status_code == 200, resp.text
    assert [_tags(p) for p in env.paths] == before
    assert before[0][0] == "Import Fix"
    # The import's record is as it was, so its own undo still works.
    assert resp.json()["item"]["changes"] == imported
    plain = env.client.post(f"/api/v1/reviews/{rid}/undo")
    assert plain.json()["status"] == cr.RESOLVED
    assert all(_album(p) == "Album" for p in env.paths)


def test_undo_restores_a_fix_the_accept_had_put_back_to_its_original(
    env: Env,
) -> None:
    # The accept writes the pre-import value, so the change row is dropped:
    # there is nothing pre-import left to undo, but the import's fix is.
    rid = _imported(env, release(title="Album"))
    assert env.accept(rid, env.item(rid)["proposal_token"]).status_code == 200
    assert all(_album(p) == "Album" for p in env.paths)
    assert _undo(env, rid).json()["status"] == cr.OPEN
    assert all(_album(p) == "Import Fix" for p in env.paths)
    assert {
        (c.previous, c.new)
        for c in env.index.get_review(rid).changes  # type: ignore[union-attr]
        if c.field == "album"
    } == {("Album", "Import Fix")}


@posix_modes
def test_undo_after_an_accept_that_wrote_nothing_is_refused(env: Env) -> None:
    rid = _imported(env)
    body = _partial(env, rid, env.paths)
    assert body["status"] == cr.OPEN and body["failed"] == 3
    assert not any(r["written"] for r in body["results"])
    before = _state(env.paths)
    resp = _undo(env, rid)
    assert resp.status_code == 409 and resp.json()["code"] == cr.NOTHING_TO_UNDO
    assert _state(env.paths) == before


@posix_modes
def test_undo_after_a_retry_takes_back_both_writes(env: Env) -> None:
    rid = _imported(env)
    before = [_tags(p) for p in env.paths]
    item = _partial(env, rid, [env.paths[1]])["item"]
    retried = env.accept(
        rid, item["proposal_token"], release_mbid=item["selected_mbid"]
    )
    assert retried.json()["status"] == cr.RESOLVED
    assert _undo(env, rid).json()["status"] == cr.OPEN
    assert [_tags(p) for p in env.paths] == before


@posix_modes
def test_a_partial_undo_stays_open_and_the_rest_can_be_undone(env: Env) -> None:
    rid = env.hold(release())
    env.accept(rid, env.item(rid)["proposal_token"])
    os.chmod(env.paths[1], 0o444)
    try:
        body = _undo(env, rid).json()
    finally:
        os.chmod(env.paths[1], 0o644)
    assert body["status"] == cr.OPEN
    assert [_album(p) for p in env.paths] == ["Album", "Real Album", "Album"]
    assert _open_ids(env) == [rid]
    again = _undo(env, rid).json()
    assert [r["track_id"] for r in again["results"]] == [env.ids[1]]
    assert again["status"] == cr.OPEN
    assert all(_album(p) == "Album" for p in env.paths)


def _retag(env: Env, i: int, **fields: Any) -> None:
    curation_undo.write_files(env.paths[i], fields)
    bump(env.paths[i])
    scan(env.index, env.root)


def test_undo_leaves_an_outside_edit_and_the_album_stays_listed(env: Env) -> None:
    rid = env.hold(release())
    env.accept(rid, env.item(rid)["proposal_token"])
    _retag(env, 0, title="Mine")
    body = _undo(env, rid).json()
    by_id = {r["track_id"]: r for r in body["results"]}
    assert by_id[env.ids[0]]["conflicts"] == ["title"]
    assert _tags(env.paths[0])[:1] == ("Album",) and _tags(env.paths[0])[2] == "Mine"
    assert body["status"] == cr.OPEN
    # Not only for this reply: the next read must not drop it.
    assert env.item(rid)["status"] == cr.OPEN and _open_ids(env) == [rid]


def test_an_album_put_right_outside_is_listed_and_survives_the_next_read(
    env: Env,
) -> None:
    rid = env.hold(release())
    token = env.item(rid)["proposal_token"]
    original = _read_tags(env.paths[0])
    assert original is not None
    env.accept(rid, token)
    # The user puts one track back by hand: every field reads "already".
    curation_undo.write_files(
        env.paths[0],
        {
            f: getattr(original, f)
            for f in ("title", "artist", "album_artist", "album", "release_date")
        }
        | {"label": original.label, "mb_release_id": "", "mb_recording_id": ""},
    )
    bump(env.paths[0])
    scan(env.index, env.root)
    body = _undo(env, rid).json()
    assert body["status"] == cr.OPEN, body["results"]
    assert env.item(rid)["check"]["ok"]


def test_undo_of_an_album_that_lost_a_track_does_not_list_it(env: Env) -> None:
    rid = env.hold(release())
    env.accept(rid, env.item(rid)["proposal_token"])
    env.paths[2].unlink()
    scan(env.index, env.root)
    body = _undo(env, rid).json()
    assert body["status"] != cr.OPEN
    assert _open_ids(env) == []
    assert _album(env.paths[0]) == "Album"


def test_undo_under_a_newer_review_restores_the_tags_and_stays_undone(
    env: Env,
) -> None:
    rid = env.hold(release())
    env.accept(rid, env.item(rid)["proposal_token"])
    newer = env.hold(release(mbid=OTHER, title="Second"))
    assert _undo(env, rid).json()["status"] == cr.RESOLVED
    review = env.index.get_review(rid)
    assert review is not None and review.resolution == cr.UNDONE
    assert all(_album(p) == "Album" for p in env.paths)
    assert rid not in _open_ids(env)
    assert env.index.get_review(newer) is not None


# ---------------------------------------------------------------- reopen


def test_reopen_takes_back_a_no_write_accept_and_touches_no_file(env: Env) -> None:
    # The import already wrote this release, so accepting only files it.
    first = env.hold(release())
    env.accept(first, env.item(first)["proposal_token"])
    done = env.index.get_review(first)
    assert done is not None
    rid = env.index.save_review(
        env.ids,
        decision=_decision("fix_and_flag", "year_conflict"),
        evidence=_evidence(release()),
        changes=done.changes,
    )
    before = _state(env.paths)
    accepted = env.accept(rid, env.item(rid)["proposal_token"]).json()
    assert accepted["status"] == cr.RESOLVED and accepted["results"] == []
    # /undo is the wrong call for it, and must not touch the import's fix.
    wrong = _undo(env, rid)
    assert wrong.status_code == 409 and wrong.json()["code"] == cr.NOTHING_TO_UNDO
    n = env.notices
    resp = _reopen(env, rid)
    assert resp.status_code == 200, resp.text
    assert resp.json()["status"] == cr.OPEN and resp.json()["item"]["id"] == rid
    assert env.notices > n
    assert _state(env.paths) == before
    assert _open_ids(env) == [rid] and env.item(rid)["check"]["ok"]


def test_reopen_takes_only_an_accepted_review(env: Env) -> None:
    rid = env.hold(release())
    assert _reopen(env, rid).json()["code"] == cr.REVIEW_NOT_OPEN
    env.client.post(f"/api/v1/reviews/{rid}/dismiss")
    assert _reopen(env, rid).status_code == 409
    env.client.post(f"/api/v1/reviews/{rid}/restore")
    env.accept(rid, env.item(rid)["proposal_token"])
    env.client.post(f"/api/v1/reviews/{rid}/undo")
    assert _reopen(env, rid).json()["code"] == cr.REVIEW_NOT_OPEN
    assert _reopen(env, 999).status_code == 404


def test_reopen_refuses_an_accept_that_wrote_tags(env: Env) -> None:
    # Reopening it would list the album with the writes left in place.
    rid = env.hold(release())
    env.accept(rid, env.item(rid)["proposal_token"])
    resp = _reopen(env, rid)
    assert resp.status_code == 409 and resp.json()["code"] == cr.TAGS_WRITTEN
    assert env.index.get_review(rid).status == cr.RESOLVED  # type: ignore[union-attr]


def test_reopen_is_refused_when_a_newer_review_or_a_missing_track_is_in_the_way(
    env: Env,
) -> None:
    rid = env.hold(release())
    assert env.index.resolve_review(rid).ok
    newer = env.hold(release())
    resp = _reopen(env, rid)
    assert resp.status_code == 409 and resp.json()["code"] == cr.REVIEW_SUPERSEDED
    assert env.index.resolve_review(newer).ok
    env.paths[2].unlink()
    scan(env.index, env.root)
    gone = _reopen(env, rid)
    assert gone.status_code == 409 and gone.json()["code"] == cr.REVIEW_DROPPED
    assert gone.json()["reason"] == cr.TRACKS_MISSING


# ---------------------------------------------------------------- retry


@posix_modes
def test_a_retry_after_a_restart_writes_the_picked_release(env: Env) -> None:
    rid = env.hold(release())
    picked = env.client.post(
        f"/api/v1/reviews/{rid}/pick", json={"release_mbid": UNSTORED}
    ).json()
    body = _partial(
        env,
        rid,
        [env.paths[1]],
        token=picked["proposal_token"],
        release_mbid=UNSTORED,
    )
    assert body["item"]["selected_mbid"] == UNSTORED
    # A new process has an empty release cache; MusicBrainz is away too.
    fetch = env.fetch
    fetch.calls.clear()
    fetch.error = cr.ReleaseUnavailable("down")
    env.restart()
    item = env.item(rid)
    assert item["selected_mbid"] == UNSTORED
    chosen = [c for c in item["candidates"] if c["mbid"] == UNSTORED]
    assert len(chosen) == 1
    assert chosen[0]["stored"] is True and chosen[0]["country"] == "US"
    assert [t["track_id"] for t in item["proposal"]["tracks"] if t["changes"]] == [
        env.ids[1]
    ]
    rows = env.client.get("/api/v1/reviews").json()["groups"][0]["items"]
    assert rows[0]["differing_fields"] == item["differing_fields"]
    resp = env.accept(rid, item["proposal_token"], release_mbid=UNSTORED)
    assert resp.status_code == 200 and resp.json()["status"] == cr.RESOLVED
    assert all(_album(p) == "Fetched" for p in env.paths)
    assert fetch.calls == []
    # Undone, the album is as it was: its first proposal is the default again.
    undone = _undo(env, rid).json()["item"]
    assert undone["selected_mbid"] == MBID


@posix_modes
def test_an_undone_retry_gives_back_the_first_proposal(env: Env) -> None:
    # The first attempt wrote nothing, so only the retry has anything to undo.
    rid = env.index.save_review(
        env.ids,
        decision=_decision("hold", "low_confidence_match"),
        evidence=_evidence(release(), release(mbid=OTHER, title="Second")),
        candidate_mbid=MBID,
    )
    url = f"/api/v1/reviews/{rid}/pick"
    token = env.client.post(url, json={"release_mbid": OTHER}).json()["proposal_token"]
    item = _partial(env, rid, env.paths, token=token, release_mbid=OTHER)["item"]
    assert item["selected_mbid"] == OTHER
    env.accept(rid, item["proposal_token"], release_mbid=OTHER)
    assert _undo(env, rid).json()["item"]["selected_mbid"] == MBID


def test_a_v69_list_of_results_still_reads(env: Env) -> None:
    rid = env.hold(release())
    env.index._conn.execute(
        "UPDATE curation_reviews SET last_apply_json = ? WHERE id = ?",
        ('[{"track_id": 1, "status": "failed", "written": []}]', rid),
    )
    env.index._conn.commit()
    item = env.item(rid)
    assert item["last_apply"][0]["status"] == "failed"
    assert item["selected_mbid"] == MBID


# ---------------------------------------------------------------- dismiss


def _payload() -> dict[str, Any]:
    ev = _evidence(release())
    return {
        "decision": _decision("hold", "low_confidence_match"),
        "evidence": ev["album"],
        "candidates": ev["candidates"],
    }


def test_a_recheck_never_reflags_a_dismissed_album_with_the_same_tags(
    env: Env,
) -> None:
    rid = env.hold(release())
    env.client.post(f"/api/v1/reviews/{rid}/dismiss")
    n = env.notices
    assert env.index.save_recheck_review(env.ids, _payload()) == rid
    assert env.notices == n
    assert _open_ids(env) == []
    assert env.index.get_review(rid).status == cr.DISMISSED  # type: ignore[union-attr]


def test_a_recheck_flags_a_dismissed_album_whose_tags_changed(env: Env) -> None:
    rid = env.hold(release())
    env.client.post(f"/api/v1/reviews/{rid}/dismiss")
    _retag(env, 0, title="Mine")
    new = env.index.save_recheck_review(env.ids, _payload())
    assert new != rid and _open_ids(env) == [new]


def test_a_recheck_of_more_than_the_dismissed_tracks_flags(env: Env) -> None:
    rid = env.hold(release(), ids=env.ids[:2])
    env.client.post(f"/api/v1/reviews/{rid}/dismiss")
    new = env.index.save_recheck_review(env.ids, _payload())
    assert new != rid and _open_ids(env) == [new]
