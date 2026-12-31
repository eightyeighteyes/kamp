"""KAMP-845: the Review API over a real index and real files.

``create_app`` with the real routes; the spawn writers are swapped for the
in-process ones (``app.state.review_*_writer``), and MusicBrainz is a
recording stand-in ``fetch``, so the routes' own logic is what is tested.
"""

from __future__ import annotations

import os
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any, Callable, Iterator
from unittest.mock import MagicMock, patch

import pytest
from fastapi.testclient import TestClient

from kamp_core import album_evidence as ae
from kamp_core import curation_proposal as cp
from kamp_core import curation_review as cr
from kamp_core import curation_undo
from kamp_core.library import LibraryIndex, ReviewStoreUnavailable, _read_tags
from kamp_core.playback import PlaybackState
from kamp_core.review_api import CoolingDown, MusicBrainzGate, ReleaseCache
from kamp_core.server import create_app
from tests.test_curation_review_apply import MBID, OTHER, release
from tests.test_curation_review_db import bump, ids_by_path, scan, tagged_album

MakeAudio = Callable[[Path], Path]
UNSTORED = "55555555-5555-5555-5555-555555555555"


def _decision(outcome: str, *reasons: str) -> dict[str, Any]:
    return {
        "outcome": outcome,
        "reasons": list(reasons),
        "mb_values": [],
        "local_patches": [],
        "kept_user_fields": [],
        "exempt": None,
    }


def _evidence(*values: ae.ReleaseValues, confidence: float = 0.5) -> dict[str, Any]:
    match: dict[str, Any] = {"tier": "none"}
    if values:
        match = {
            "tier": "ranked",
            "release": ae.release_values_to_json(values[0]),
            "best": {
                "mbid": values[0].mbid,
                "score": confidence,
                "evidence": confidence,
            },
        }
    return {
        "album": {"match": match},
        "not_undoable": ["totals"],
        "candidates": cp.candidates_json(
            (v, "GB", confidence - i / 10, confidence - i / 10)
            for i, v in enumerate(values)
        ),
    }


class Fetch:
    """A stand-in MusicBrainz fetch that records every request."""

    def __init__(self) -> None:
        self.calls: list[str] = []
        self.error: Exception | None = None

    def __call__(self, mbid: str) -> tuple[ae.ReleaseValues, str]:
        self.calls.append(mbid)
        if self.error is not None:
            raise self.error
        return release(mbid=mbid, title="Fetched"), "US"


class Env:
    def __init__(self, tmp_path: Path, make_audio: MakeAudio) -> None:
        self.root = tmp_path / "music"
        self.paths = tagged_album(self.root, make_audio)
        self.index = LibraryIndex(tmp_path / "library.db")
        scan(self.index, self.root)
        self.ids = ids_by_path(self.index, self.paths)
        self.fetch = Fetch()
        self.suppressed: list[list[Path]] = []
        self.notices = 0
        self._serve()

    def restart(self) -> None:
        """A new process over the same library: every in-memory cache is gone."""
        path = self.index._db_path
        self.index.close()
        self.index = LibraryIndex(path)
        self._serve()

    def _serve(self) -> None:
        engine = MagicMock()
        engine.state = PlaybackState()
        queue = MagicMock()
        queue.current.return_value = None
        queue.peek_next.return_value = None
        queue.is_finished = False
        queue.queue_tracks.return_value = ([], -1)
        self.app = create_app(
            index=self.index,
            engine=engine,
            queue=queue,
            library_path=self.root,
            review_fetch_release=self.fetch,
        )
        self.app.state.review_accept_writer = curation_undo.write_accept
        self.app.state.review_undo_writer = curation_undo.write_undo
        self.app.state.before_tags_rewrite = self.suppressed.append
        # library.changed: the store's notice, as create_app wires it.
        wired = self.index.on_review_changed

        def notice() -> None:
            self.notices += 1
            if wired is not None:
                wired()

        self.index.on_review_changed = notice
        self.client = TestClient(self.app, raise_server_exceptions=False)

    def hold(self, *values: ae.ReleaseValues, ids: list[int] | None = None) -> int:
        return self.index.save_review(
            ids or self.ids,
            decision=_decision("hold", "low_confidence_match"),
            evidence=_evidence(*values),
        )

    def item(self, rid: int) -> dict[str, Any]:
        resp = self.client.get(f"/api/v1/reviews/{rid}")
        assert resp.status_code == 200, resp.text
        body: dict[str, Any] = resp.json()
        return body

    def accept(self, rid: int, token: str, **kw: Any) -> Any:
        return self.client.post(
            f"/api/v1/reviews/{rid}/accept", json={"proposal_token": token, **kw}
        )


@pytest.fixture
def env(tmp_path: Path, make_audio: MakeAudio) -> Iterator[Env]:
    e = Env(tmp_path, make_audio)
    yield e
    e.index.close()


def _album(path: Path) -> str:
    t = _read_tags(path)
    assert t is not None
    return t.album


# ---------------------------------------------------------------- reads


def test_the_list_groups_by_severity_and_the_badge_counts_open(env: Env) -> None:
    held = env.hold(release(), ids=env.ids[:1])
    flagged = env.index.save_review(
        env.ids[1:2],
        decision=_decision("fix_and_flag", "year_conflict"),
        evidence=_evidence(release(), confidence=0.9),
    )
    dismissed = env.hold(ids=env.ids[2:])
    env.client.post(f"/api/v1/reviews/{dismissed}/dismiss")
    body = env.client.get("/api/v1/reviews").json()
    assert [g["reason"] for g in body["groups"]] == [
        "low_confidence_match",
        "year_conflict",
    ]
    first = body["groups"][0]["items"][0]
    assert first["id"] == held and first["confidence"] == 0.5
    assert first["reasons"] == [
        {"code": "low_confidence_match", "text": "Low-confidence match"}
    ]
    assert body["groups"][1]["items"][0]["id"] == flagged
    assert env.client.get("/api/v1/reviews/count").json() == {"open": 2}
    dis = env.client.get("/api/v1/reviews", params={"status": "dismissed"}).json()
    assert [i["id"] for g in dis["groups"] for i in g["items"]] == [dismissed]
    assert (
        env.client.get("/api/v1/reviews", params={"status": "nope"}).status_code == 422
    )


def test_an_item_shows_local_values_the_differing_fields_and_candidates(
    env: Env,
) -> None:
    rid = env.hold(release(), release(mbid=OTHER, title="Second"))
    item = env.item(rid)
    assert item["check"]["ok"] is True
    assert {t["id"] for t in item["tracks"]} == set(env.ids)
    assert item["tracks"][0]["album"] == "Album"
    assert [c["mbid"] for c in item["candidates"]] == [MBID, OTHER]
    assert item["candidates"][0] | {"stored": True} == item["candidates"][0]
    assert item["candidates"][0]["label"] == "Real Label"
    assert item["candidates"][0]["country"] == "GB"
    assert item["selected_mbid"] == MBID
    fields = {c["field"] for t in item["proposal"]["tracks"] for c in t["changes"]}
    assert "album" in fields and "genre" not in fields
    for t in item["proposal"]["tracks"]:
        for c in t["changes"]:
            assert c["current"] != c["proposed"]
    assert item["not_undoable"] == ["totals"]
    assert item["proposal_token"] == item["proposal"]["token"]


def test_a_read_revalidates_and_a_retagged_album_reads_stale(env: Env) -> None:
    rid = env.hold(release())
    # A change no hook saw (an older build, a tool that keeps mtimes).
    env.index._conn.execute(
        "UPDATE curation_review_tracks SET state_hash = 'x' WHERE review_id = ?",
        (rid,),
    )
    env.index._conn.commit()
    before = env.notices
    item = env.item(rid)
    assert item["status"] == cr.STALE
    assert item["check"]["code"] == cr.TAGS_CHANGED
    assert item["dropped_reason"] == cr.TAGS_CHANGED
    assert env.notices > before


def _open_items(env: Env) -> list[dict[str, Any]]:
    body = env.client.get("/api/v1/reviews").json()
    return [i for g in body["groups"] for i in g["items"]]


def test_a_list_row_carries_its_art_track_and_differing_fields(env: Env) -> None:
    rid = env.hold(release(), release(mbid=OTHER, title="Second"))
    (row,) = _open_items(env)
    # Any member shows the album's art, and ids don't follow track order.
    assert row["art_track_id"] in env.ids
    item = env.item(rid)
    fields = {c["field"] for t in item["proposal"]["tracks"] for c in t["changes"]}
    # The MusicBrainz IDs show as one row in the view (KAMP-846), so they
    # count as one here: the list and the detail give one number.
    assert {"mb_release_id", "mb_recording_id"} <= fields
    assert row["differing_fields"] == len(fields) - 1
    assert item["differing_fields"] == row["differing_fields"]


def test_a_list_row_with_no_release_or_a_landed_fix_differs_in_nothing(
    env: Env,
) -> None:
    env.hold(ids=env.ids[:1])
    fixed = env.hold(release(), ids=env.ids[1:])

    def differing() -> list[int]:
        rows = sorted(_open_items(env), key=lambda r: int(r["id"]))
        return [r["differing_fields"] for r in rows]

    assert differing()[0] == 0 and differing()[1] > 0
    env.accept(fixed, env.item(fixed)["proposal_token"])
    env.index.save_review(
        env.ids[1:],
        decision=_decision("fix_and_flag", "year_conflict"),
        evidence=_evidence(release()),
    )
    assert differing() == [0, 0]


def test_a_picked_release_is_what_the_item_counts(env: Env) -> None:
    rid = env.hold(release(), release(mbid=OTHER, title="Album"))
    first = env.item(rid)["differing_fields"]
    picked = env.client.post(
        f"/api/v1/reviews/{rid}/pick", json={"release_mbid": OTHER}
    ).json()
    assert picked["differing_fields"] == first - 1


def test_the_list_costs_the_same_queries_however_many_reviews(
    env: Env, make_audio: MakeAudio
) -> None:
    def add(n: int, start: int) -> None:
        for i in range(start, start + n):
            paths = tagged_album(env.root, make_audio, n=1, album=f"More {i}")
            scan(env.index, env.root)
            env.hold(release(), ids=ids_by_path(env.index, paths))

    def queries() -> int:
        seen: list[str] = []
        env.index._conn.set_trace_callback(seen.append)
        try:
            reviews = env.index.review_summaries(cr.OPEN)
            members = env.index.member_tracks_for({r.id: r.track_ids for r in reviews})
        finally:
            env.index._conn.set_trace_callback(None)
        assert [len(m) for m in members.values()] == [1] * len(reviews)
        return len(seen)

    add(2, 0)
    two = queries()
    add(18, 2)
    assert queries() == two
    # The route reads through the batched call only.
    with patch.object(
        env.index, "review_member_tracks", side_effect=AssertionError("per row")
    ):
        assert len(_open_items(env)) == 20


def test_reasons_are_most_severe_first(env: Env) -> None:
    rid = env.index.save_review(
        env.ids,
        decision=_decision("hold", "year_conflict", "low_confidence_match"),
        evidence=_evidence(release()),
    )
    for row in (_open_items(env)[0], env.item(rid)):
        assert [r["code"] for r in row["reasons"]] == [
            "low_confidence_match",
            "year_conflict",
        ]
        assert row["primary_reason"] == "low_confidence_match"


def test_a_fetched_runner_up_gains_its_names(env: Env) -> None:
    """A version 1 row's runner-up is a score with no title (KAMP-845)."""
    evidence = _evidence(release())
    del evidence["candidates"]
    evidence["album"]["match"]["runner_up"] = {
        "mbid": UNSTORED,
        "score": 0.4,
        "evidence": 0.4,
    }
    rid = env.index.save_review(
        env.ids, decision=_decision("hold", "several_close_matches"), evidence=evidence
    )
    assert env.item(rid)["candidates"][1]["title"] == ""
    picked = env.client.post(
        f"/api/v1/reviews/{rid}/pick", json={"release_mbid": UNSTORED}
    ).json()
    runner = picked["candidates"][1]
    assert (runner["title"], runner["evidence"]) == ("Fetched", 0.4)
    assert len(picked["candidates"]) == 2


def test_a_read_reports_the_musicbrainz_cooldown(env: Env) -> None:
    rid = env.index.save_review(
        env.ids,
        decision=_decision("hold", "low_confidence_match", "year_conflict"),
        evidence=_evidence(release(), release(mbid=OTHER, title="Second")),
    )
    assert env.item(rid)["musicbrainz"] == {"available": True, "retry_after": 0.0}
    env.fetch.error = cr.ReleaseUnavailable("503")
    env.client.post(f"/api/v1/reviews/{rid}/pick", json={"release_mbid": UNSTORED})
    item = env.item(rid)
    assert item["musicbrainz"]["available"] is False
    assert 55 < item["musicbrainz"]["retry_after"] <= 60
    # KAMP-808: local-only reasons, but the stored release is still shown.
    assert [r["code"] for r in item["reasons"]] == ["year_conflict"]
    assert item["selected_mbid"] == MBID and not item["proposal"]["empty"]
    # A stored candidate can still be picked, and says the same.
    picked = env.client.post(
        f"/api/v1/reviews/{rid}/pick", json={"release_mbid": OTHER}
    )
    assert picked.status_code == 200
    assert picked.json()["musicbrainz"]["available"] is False
    # Reading asked nothing and moved nothing.
    assert env.fetch.calls == [UNSTORED]


# ---------------------------------------------------------------- accept


def test_accept_writes_resolves_and_notifies(env: Env) -> None:
    rid = env.hold(release())
    token = env.item(rid)["proposal_token"]
    before = env.notices
    resp = env.accept(rid, token)
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["status"] == cr.RESOLVED
    assert (body["failed"], body["total"], body["message"]) == (0, 3, "")
    assert {r["status"] for r in body["results"]} == {cr.ACCEPT_WRITTEN}
    assert all(_album(p) == "Real Album" for p in env.paths)
    assert env.notices > before
    assert env.suppressed and {str(p) for p in env.suppressed[0]} == {
        str(p) for p in env.paths
    }
    assert env.fetch.calls == []
    assert env.client.get("/api/v1/reviews/count").json() == {"open": 0}


def test_a_stale_token_is_refused_with_the_re_diffed_item(env: Env) -> None:
    rid = env.hold(release())
    resp = env.accept(rid, "0" * 64)
    assert resp.status_code == 409
    body = resp.json()
    assert body["code"] == cr.PROPOSAL_CHANGED and body["message"]
    assert all(_album(p) == "Album" for p in env.paths)
    assert env.accept(rid, body["item"]["proposal_token"]).status_code == 200


def test_files_retagged_after_the_read_are_refused_then_re_diffed(env: Env) -> None:
    rid = env.hold(release())
    token = env.item(rid)["proposal_token"]
    curation_undo.write_files(env.paths[0], {"title": "Edited Elsewhere"})
    bump(env.paths[0])
    scan(env.index, env.root)
    resp = env.accept(rid, token)
    assert resp.status_code == 409
    body = resp.json()
    assert body["code"] == cr.PROPOSAL_CHANGED
    item = body["item"]
    assert item["status"] == cr.OPEN
    track = next(t for t in item["tracks"] if t["id"] == env.ids[0])
    assert track["title"] == "Edited Elsewhere"
    assert env.accept(rid, item["proposal_token"]).status_code == 200


def test_a_deleted_track_drops_the_item_with_a_reason(env: Env) -> None:
    rid = env.hold(release())
    token = env.item(rid)["proposal_token"]
    env.paths[2].unlink()
    scan(env.index, env.root)
    resp = env.accept(rid, token)
    assert resp.status_code == 409
    assert resp.json()["code"] == cr.REVIEW_DROPPED
    assert resp.json()["reason"] == cr.TRACKS_MISSING
    stale = env.client.get("/api/v1/reviews", params={"status": "stale"}).json()
    item = stale["groups"][0]["items"][0]
    assert (item["id"], item["dropped_reason"]) == (rid, cr.TRACKS_MISSING)
    assert env.client.get("/api/v1/reviews").json()["total"] == 0


@pytest.mark.skipif(sys.platform == "win32", reason="chmod is POSIX here (KAMP-281)")
def test_a_partial_failure_stays_open_and_a_retry_writes_only_the_failure(
    env: Env,
) -> None:
    rid = env.hold(release())
    token = env.item(rid)["proposal_token"]
    os.chmod(env.paths[1], 0o444)
    try:
        resp = env.accept(rid, token)
    finally:
        os.chmod(env.paths[1], 0o644)
    assert resp.status_code == 200
    body = resp.json()
    assert body["status"] == cr.OPEN
    assert body["message"] == "1 of 3 tracks failed"
    failed = [r for r in body["results"] if r["status"] == cr.ACCEPT_FAILED]
    assert [r["track_id"] for r in failed] == [env.ids[1]]
    item = body["item"]
    assert sum(r["status"] == cr.ACCEPT_FAILED for r in item["last_apply"]) == 1
    writes = [t for t in item["proposal"]["tracks"] if t["changes"]]
    assert [t["track_id"] for t in writes] == [env.ids[1]]
    others = {p: p.stat().st_mtime_ns for p in (env.paths[0], env.paths[2])}
    retry = env.accept(rid, item["proposal_token"])
    assert retry.status_code == 200 and retry.json()["status"] == cr.RESOLVED
    assert {p: p.stat().st_mtime_ns for p in others} == others
    assert _album(env.paths[1]) == "Real Album"


def test_a_hold_with_no_release_is_refused_no_proposal(env: Env) -> None:
    rid = env.hold()
    item = env.item(rid)
    assert item["candidates"] == [] and item["proposal"]["empty"]
    resp = env.accept(rid, item["proposal_token"])
    assert resp.status_code == 409 and resp.json()["code"] == cr.NO_PROPOSAL


def test_a_flag_whose_fix_already_landed_just_resolves(env: Env) -> None:
    rid = env.hold(release())
    env.accept(rid, env.item(rid)["proposal_token"])
    again = env.index.save_review(
        env.ids,
        decision=_decision("fix_and_flag", "year_conflict"),
        evidence=_evidence(release()),
    )
    item = env.item(again)
    assert item["proposal"]["empty"]
    mtimes = [p.stat().st_mtime_ns for p in env.paths]
    resp = env.accept(again, item["proposal_token"])
    assert resp.status_code == 200 and resp.json()["status"] == cr.RESOLVED
    assert resp.json()["results"] == []
    assert [p.stat().st_mtime_ns for p in env.paths] == mtimes


def test_accepting_a_resolved_review_is_refused(env: Env) -> None:
    rid = env.hold(release())
    token = env.item(rid)["proposal_token"]
    assert env.accept(rid, token).status_code == 200
    resp = env.accept(rid, token)
    assert resp.status_code == 409 and resp.json()["code"] == cr.REVIEW_NOT_OPEN


def test_a_running_undo_refuses_accept_in_its_own_words(env: Env) -> None:
    rid = env.hold(release())
    token = env.item(rid)["proposal_token"]
    env.index._conn.execute(
        "UPDATE curation_reviews SET undo_claimed_at = ?, write_claim = 'undo'"
        " WHERE id = ?",
        (time.time(), rid),
    )
    env.index._conn.commit()
    resp = env.accept(rid, token)
    assert resp.status_code == 409 and resp.json()["code"] == cr.UNDO_IN_PROGRESS


# ---------------------------------------------------------------- pick


def test_picking_a_stored_candidate_sends_nothing_and_writes_nothing(
    env: Env,
) -> None:
    rid = env.hold(release(), release(mbid=OTHER, title="Second"))
    mtimes = [p.stat().st_mtime_ns for p in env.paths]
    resp = env.client.post(f"/api/v1/reviews/{rid}/pick", json={"release_mbid": OTHER})
    assert resp.status_code == 200
    item = resp.json()
    assert item["selected_mbid"] == OTHER
    proposed = {
        c["proposed"]
        for t in item["proposal"]["tracks"]
        for c in t["changes"]
        if c["field"] == "album"
    }
    assert proposed == {"Second"}
    assert env.fetch.calls == []
    assert [p.stat().st_mtime_ns for p in env.paths] == mtimes
    resp = env.accept(rid, item["proposal_token"], release_mbid=OTHER)
    assert resp.status_code == 200
    assert all(_album(p) == "Second" for p in env.paths)


def test_picking_an_unstored_release_fetches_it_once_and_caches_it(
    env: Env,
) -> None:
    rid = env.hold(release())
    for _ in range(2):
        resp = env.client.post(
            f"/api/v1/reviews/{rid}/pick", json={"release_mbid": UNSTORED}
        )
        assert resp.status_code == 200
    assert env.fetch.calls == [UNSTORED]
    item = resp.json()
    assert item["selected_mbid"] == UNSTORED
    assert item["candidates"][-1]["mbid"] == UNSTORED
    assert item["candidates"][-1]["stored"] is False
    accepted = env.accept(rid, item["proposal_token"], release_mbid=UNSTORED)
    assert accepted.status_code == 200
    assert env.fetch.calls == [UNSTORED]
    assert all(_album(p) == "Fetched" for p in env.paths)


def test_an_unavailable_musicbrainz_cools_down_and_sends_nothing_more(
    env: Env,
) -> None:
    rid = env.index.save_review(
        env.ids,
        decision=_decision("hold", "low_confidence_match", "year_conflict"),
        evidence=_evidence(release()),
    )
    env.fetch.error = cr.ReleaseUnavailable("503")
    resp = env.client.post(
        f"/api/v1/reviews/{rid}/pick", json={"release_mbid": UNSTORED}
    )
    assert resp.status_code == 503
    body = resp.json()
    assert body["code"] == cr.MUSICBRAINZ_UNAVAILABLE
    assert 55 < body["retry_after"] <= 60
    assert int(resp.headers["Retry-After"]) >= 55
    # Local-only reasons, and no MusicBrainz-sourced change.
    assert [r["code"] for r in body["item"]["reasons"]] == ["year_conflict"]
    assert body["item"]["proposal"]["empty"]
    assert body["item"]["musicbrainz"]["available"] is False
    env.fetch.error = None
    again = env.client.post(
        f"/api/v1/reviews/{rid}/pick", json={"release_mbid": UNSTORED}
    )
    assert again.status_code == 503
    assert env.fetch.calls == [UNSTORED]
    # Accepting an unstored release in the cooldown is refused the same way.
    token = env.item(rid)["proposal_token"]
    assert env.accept(rid, token, release_mbid=UNSTORED).status_code == 503
    assert env.fetch.calls == [UNSTORED]
    # A stored release still works during the cooldown.
    assert env.accept(rid, token).status_code == 200


def test_an_unknown_release_is_404_and_starts_no_cooldown(env: Env) -> None:
    rid = env.hold(release())
    env.fetch.error = cr.ReleaseNotFound("404")
    resp = env.client.post(
        f"/api/v1/reviews/{rid}/pick", json={"release_mbid": UNSTORED}
    )
    assert resp.status_code == 404 and resp.json()["code"] == cr.RELEASE_NOT_FOUND
    env.fetch.error = None
    resp = env.client.post(
        f"/api/v1/reviews/{rid}/pick", json={"release_mbid": UNSTORED}
    )
    assert resp.status_code == 200


@pytest.mark.parametrize("mbid", ["not-a-uuid", "../../etc/passwd", ""])
def test_a_pick_validates_the_mbid(env: Env, mbid: str) -> None:
    rid = env.hold(release())
    resp = env.client.post(f"/api/v1/reviews/{rid}/pick", json={"release_mbid": mbid})
    assert resp.status_code == 422
    assert env.fetch.calls == []


# ---------------------------------------------------------------- ids (KAMP-554)


@pytest.mark.parametrize(
    "path,status",
    [
        ("/api/v1/reviews/abc", 422),
        ("/api/v1/reviews/0", 422),
        ("/api/v1/reviews/-1", 422),
        (f"/api/v1/reviews/{2**70}", 422),
        ("/api/v1/reviews/999", 404),
        # An encoded slash makes it another path, which no route matches.
        ("/api/v1/reviews/..%2F..%2Fetc", 404),
        ("/api/v1/reviews/1.5", 422),
    ],
)
def test_a_review_is_named_by_a_valid_integer_id_only(
    env: Env, path: str, status: int
) -> None:
    assert env.client.get(path).status_code == status


@pytest.mark.parametrize("action", ["accept", "pick", "dismiss", "restore", "undo"])
def test_every_action_404s_an_unknown_id(env: Env, action: str) -> None:
    body = {"proposal_token": "x", "release_mbid": MBID}
    resp = env.client.post(f"/api/v1/reviews/999/{action}", json=body)
    assert resp.status_code == 404


def test_a_client_supplied_path_is_ignored(env: Env) -> None:
    rid = env.hold(release())
    token = env.item(rid)["proposal_token"]
    resp = env.accept(rid, token, file_path="/etc/passwd", album="Other")
    assert resp.status_code == 200
    assert {str(p) for p in env.suppressed[0]} == {str(p) for p in env.paths}


# ---------------------------------------------------------------- the rest


def test_dismiss_restore_and_undo_notify_and_restore(env: Env) -> None:
    rid = env.hold(release())
    n = env.notices
    assert env.client.post(f"/api/v1/reviews/{rid}/dismiss").json() == {
        "status": cr.DISMISSED
    }
    assert env.notices == n + 1
    assert env.client.post(f"/api/v1/reviews/{rid}/restore").json() == {
        "status": cr.OPEN
    }
    assert env.notices == n + 2
    env.accept(rid, env.item(rid)["proposal_token"])
    n = env.notices
    resp = env.client.post(f"/api/v1/reviews/{rid}/undo")
    assert resp.status_code == 200, resp.text
    assert resp.json()["status"] == cr.RESOLVED
    assert {r["status"] for r in resp.json()["results"]} == {cr.UNDO_RESTORED}
    assert all(_album(p) == "Album" for p in env.paths)
    assert env.notices > n
    again = env.client.post(f"/api/v1/reviews/{rid}/undo")
    assert again.status_code == 409 and again.json()["code"] == cr.NOTHING_TO_UNDO


def test_a_missing_store_is_503(env: Env) -> None:
    with patch.object(
        env.index, "review_counts", side_effect=ReviewStoreUnavailable("no")
    ):
        assert env.client.get("/api/v1/reviews/count").status_code == 503


def test_the_module_loads_no_daemon_or_musicbrainz() -> None:
    code = (
        "import sys, kamp_core.review_api;"
        "bad = sorted(m for m in sys.modules"
        " if m == 'musicbrainzngs' or m.startswith('kamp_daemon'));"
        "print(bad)"
    )
    out = subprocess.run(
        [sys.executable, "-c", code], capture_output=True, text=True, check=True
    )
    assert out.stdout.strip() == "[]"


# ---------------------------------------------------------------- the gate


class _Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


def test_the_gate_cools_down_after_a_failure_and_never_extends_it() -> None:
    clock = _Clock()
    gate = MusicBrainzGate(cooldown=60, deadline=5, clock=clock)
    calls: list[str] = []

    def failing(mbid: str) -> Any:
        calls.append(mbid)
        raise cr.ReleaseUnavailable("503")

    with pytest.raises(CoolingDown) as info:
        gate.fetch(failing, MBID)
    assert info.value.retry_after == 60
    clock.now += 30
    with pytest.raises(CoolingDown) as info:
        gate.fetch(failing, MBID)
    assert info.value.retry_after == 30  # a refused click moved nothing
    assert calls == [MBID]
    clock.now += 31
    with pytest.raises(CoolingDown):
        gate.fetch(failing, MBID)
    assert calls == [MBID, MBID]


def test_the_gate_honours_a_longer_retry_after() -> None:
    gate = MusicBrainzGate(cooldown=60, deadline=5, clock=_Clock())

    def limited(mbid: str) -> Any:
        raise cr.ReleaseUnavailable("429", retry_after=300)

    with pytest.raises(CoolingDown) as info:
        gate.fetch(limited, MBID)
    assert info.value.retry_after == 300


def test_the_gate_abandons_a_fetch_past_its_deadline() -> None:
    gate = MusicBrainzGate(cooldown=60, deadline=0.05)
    release_it = threading.Event()

    def slow(mbid: str) -> Any:
        release_it.wait(5)
        return release(), ""

    start = time.monotonic()
    with pytest.raises(CoolingDown):
        gate.fetch(slow, MBID)
    assert time.monotonic() - start < 2
    assert gate.retry_after() > 50
    release_it.set()


def test_the_gate_refuses_a_second_fetch_while_one_runs() -> None:
    gate = MusicBrainzGate(cooldown=60, deadline=5)
    started, go = threading.Event(), threading.Event()
    calls: list[str] = []

    def slow(mbid: str) -> Any:
        calls.append(mbid)
        started.set()
        go.wait(5)
        return release(), ""

    worker = threading.Thread(target=lambda: gate.fetch(slow, MBID))
    worker.start()
    assert started.wait(5)
    with pytest.raises(CoolingDown):
        gate.fetch(slow, MBID)
    go.set()
    worker.join(5)
    assert calls == [MBID]


def test_the_cache_is_lru_and_expires() -> None:
    clock = _Clock()
    cache = ReleaseCache(size=2, ttl=10, clock=clock)
    a, b, c = (release(mbid=m) for m in ("a", "b", "c"))
    cache.put("a", a, "")
    cache.put("b", b, "")
    assert cache.get("a") == (a, "")
    cache.put("c", c, "")
    assert cache.get("b") is None
    assert cache.get("a") is not None
    clock.now += 11
    assert cache.get("a") is None
