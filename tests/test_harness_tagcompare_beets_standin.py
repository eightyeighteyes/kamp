"""KAMP-854: the MusicBrainz stand-in speaks beets' JSON, and the cache logs.

beets >= 2.6 talks to MusicBrainz through its own JSON client (``fmt=json``
on every request), so the stand-in grows a JSON renderer next to its XML
one, and the cache server records every request so a beets pass can prove
it asked MusicBrainz at all, and only for JSON.

CI has no beets: the "beets reads these keys" table below is a hand copy
from beets 2.15.0's public source (``beetsplug/musicbrainz.py``,
``beetsplug/_utils/musicbrainz.py``). Re-check it on a beets bump; only
the local e2e (``-m harness``) proves the stand-in conforms.
"""

from __future__ import annotations

import json
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

from scripts.harness.tagcompare.control_albums import CONTROLS, control_catalogue
from scripts.harness.tagcompare.mbcache import CacheServer, MusicBrainzCache
from scripts.harness.tagcompare.standin import Catalogue, StandInMusicBrainz

UA = "kamp-tagcompare-test/0 ( harness-test )"
_INC = (
    "artists+media+recordings+release-groups+labels+artist-credits+aliases"
    "+recording-level-rels+work-rels+work-level-rels+artist-rels+isrcs"
    "+url-rels+release-rels+genres+tags"
)


def _beets_normalize(data: Any) -> Any:
    """beets 2.15.0 ``MusicBrainzAPI._normalize_data``, re-typed here.

    Dashes become underscores; ``relations`` is grouped by ``target-type``
    into ``<target>_relations``.
    """
    if isinstance(data, list):
        return [_beets_normalize(v) for v in data]
    if not isinstance(data, dict):
        return data
    out: dict[str, Any] = {}
    for k, v in data.items():
        if k == "relations":
            for rel in v:
                rel = dict(rel)
                target = rel.pop("target-type").replace("-", "_")
                out.setdefault(f"{target}_relations", []).append(_beets_normalize(rel))
            continue
        out[k.replace("-", "_")] = _beets_normalize(v)
    return out


#: Keys beets 2.15.0 reads with ``[]`` (a KeyError fails the import).
_RELEASE_REQUIRED = {
    "id",
    "media",
    "artist_credit",
    "title",
    "text_representation",
    "asin",
    "status",
    "disambiguation",
    "release_group",
    "label_info",
}
_GROUP_REQUIRED = {
    "primary_type",
    "first_release_date",
    "secondary_types",
    "id",
    "disambiguation",
    "title",
}
_MEDIUM_REQUIRED = {"position", "title", "format", "tracks"}
_TRACK_REQUIRED = {
    "recording",
    "length",
    "artist_credit",
    "title",
    "position",
    "id",
    "number",
}
_RECORDING_REQUIRED = {
    "id",
    "length",
    "disambiguation",
    "artist_credit",
    "title",
    "aliases",
    "video",
}


def _credit_ok(credit: list[dict[str, Any]]) -> bool:
    return bool(credit) and all(
        {"name", "joinphrase", "artist"} <= set(c)
        and {"id", "name", "sort_name"} <= set(c["artist"])
        for c in credit
    )


def _get(url: str) -> tuple[int, str, bytes]:
    try:
        with urllib.request.urlopen(url, timeout=5) as resp:
            return resp.status, resp.headers["Content-Type"], resp.read()
    except urllib.error.HTTPError as exc:
        return exc.code, exc.headers["Content-Type"], exc.read()


def test_a_json_release_lookup_carries_every_key_beets_reads() -> None:
    spec = CONTROLS[0]
    with StandInMusicBrainz(control_catalogue()) as up:
        status, ctype, body = _get(
            f"{up.url}/ws/2/release/{spec.release_id}?inc={_INC}&fmt=json"
        )
    assert status == 200 and ctype.startswith("application/json")
    raw = json.loads(body)
    # Real MusicBrainz JSON, dashed keys; beets normalises them itself.
    assert "artist-credit" in raw and "release-group" in raw
    rel = _beets_normalize(raw)
    assert _RELEASE_REQUIRED <= set(rel)
    assert {"script", "language"} <= set(rel["text_representation"])
    assert _GROUP_REQUIRED <= set(rel["release_group"])
    assert _credit_ok(rel["artist_credit"])
    assert rel["title"] == spec.album
    assert [len(m["tracks"]) for m in rel["media"]] == [4]
    for medium in rel["media"]:
        assert _MEDIUM_REQUIRED <= set(medium)
        for track in medium["tracks"]:
            assert _TRACK_REQUIRED <= set(track)
            assert _RECORDING_REQUIRED <= set(track["recording"])
            assert _credit_ok(track["artist_credit"])
            assert _credit_ok(track["recording"]["artist_credit"])
            assert track["length"] == track["recording"]["length"] > 0
    # Track positions are 1-based integers, numbers are strings.
    first = rel["media"][0]["tracks"][0]
    assert first["position"] == 1 and first["number"] == "1"


def test_a_json_release_search_lists_releases_with_ids() -> None:
    with StandInMusicBrainz(control_catalogue()) as up:
        # beets lower-cases, Lucene-escapes and space-joins field:(term).
        q = "release:(harness control untouched) artist:(harness control band)"
        url = f"{up.url}/ws/2/release?query={urllib.parse.quote(q)}&limit=5&fmt=json"
        status, ctype, body = _get(url)
        assert status == 200 and ctype.startswith("application/json")
        hits = json.loads(body)["releases"]
        assert [h["id"] for h in hits] == [CONTROLS[0].release_id]
        assert hits[0]["score"] == 100
        # Various Artists: beets searches arid:<VA id> instead of artist.
        va = "release:(harness control untouched) arid:(89ad4ac3\\-39f7\\-470e)"
        status, _, body = _get(
            f"{up.url}/ws/2/release?query={urllib.parse.quote(va)}&fmt=json"
        )
        assert status == 200 and len(json.loads(body)["releases"]) == 1


def test_json_answers_never_change_the_xml_ones() -> None:
    cat = Catalogue.load()
    mbid = next(iter(cat.releases))
    with StandInMusicBrainz(cat) as up:
        status, ctype, body = _get(f"{up.url}/ws/2/release/{mbid}?inc=media")
        assert status == 200 and ctype.startswith("application/xml")
        assert body == cat.release_xml(mbid)
        status, ctype, body = _get(
            f"{up.url}/ws/2/release/00000000-0000-4000-9000-999999999999?fmt=json"
        )
        assert status == 404 and ctype.startswith("application/json")
        assert "error" in json.loads(body)


def test_the_cache_server_logs_every_request_with_its_user_agent(
    tmp_path: Path,
) -> None:
    with (
        StandInMusicBrainz(control_catalogue()) as up,
        MusicBrainzCache(
            tmp_path / "cache", upstream=up.url, user_agent=UA, min_interval=0.0
        ) as cache,
        CacheServer(cache) as server,
    ):
        path = f"/ws/2/release/{CONTROLS[1].release_id}?fmt=json"
        req = urllib.request.Request(
            f"http://127.0.0.1:{server.port}{path}",
            headers={"User-Agent": "beets/2.15.0 https://beets.io/"},
        )
        for _ in range(2):  # a miss, then a hit: both are logged
            urllib.request.urlopen(req, timeout=5).read()
        mark = len(server.requests)
        urllib.request.urlopen(
            f"http://127.0.0.1:{server.port}/ws/2/release/{CONTROLS[2].release_id}",
            timeout=5,
        ).read()
    assert [r.path for r in server.requests[:mark]] == [path, path]
    assert {r.user_agent for r in server.requests[:mark]} == {
        "beets/2.15.0 https://beets.io/"
    }
    assert server.requests[0].fmt == "json"
    assert server.requests[mark].fmt == ""
    assert server.requests_since(mark) == server.requests[mark:]
    # The client's identity never goes upstream: the cache sends its own.
    assert set(up.user_agents) == {UA}
