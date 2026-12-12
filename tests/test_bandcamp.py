"""Tests for kamp_daemon.bandcamp."""

from __future__ import annotations

import html as html_lib
import json
import logging
import time
from pathlib import Path
from collections.abc import Callable
from typing import Any
from unittest.mock import MagicMock, patch

import pytest
from pytest_mock import MockerFixture

from kamp_daemon.bandcamp_ratelimit import cooldowns
from kamp_daemon.bandcamp import (
    BandcampAPIError,
    CookieError,
    NeedsLoginError,
    _cdn_download_session,
    _download_file,
    _download_item,
    _parse_content_length,
    _parse_size_mb,
    PrefetchState,
    _ensure_session,
    _extract_pagedata,
    _fetch_collection,
    _get_cdn_url,
    _get_download_links,
    _get_fan_info,
    _make_requests_session,
    _paginate,
    _session_from_cookie_file,
    _username_from_logout_cookie,
    _validate_session,
    backfill_download_sizes,
    download_single_album,
    fetch_album_art_bytes,
    fetch_album_tracks,
    fetch_stream_url,
    mark_collection_synced,
    parse_album_keywords,
    parse_tralbum,
    prefetch_redownload_urls,
    probe_download_size,
    refresh_stream_url,
    RateLimited,
    SizeProbe,
    SizeProbeState,
    sync_collection_stream,
    sync_new_purchases,
)
from kamp_daemon.config import BandcampConfig

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _bc_config(tmp_path: Path) -> BandcampConfig:
    return BandcampConfig(
        format="mp3-v0",
        poll_interval_minutes=0,
    )


def _make_pagedata_html(blob: dict[str, Any]) -> str:
    encoded = html_lib.escape(json.dumps(blob), quote=True)
    return f'<div id="pagedata" data-blob="{encoded}"></div>'


def _collection_response(
    items: list[dict[str, Any]],
    last_token: str = "",
    redownload_urls: dict[str, str] | None = None,
) -> dict[str, Any]:
    resp: dict[str, Any] = {"items": items, "last_token": last_token}
    if redownload_urls is not None:
        resp["redownload_urls"] = redownload_urls
    return resp


def _redownload_urls_for(items: list[dict[str, Any]]) -> dict[str, str]:
    """Build a redownload_urls dict matching what the Bandcamp API returns."""
    return {
        f"p{item['sale_item_id']}": f"https://bandcamp.com/download?sitem_id={item['sale_item_id']}&sig=fake"
        for item in items
    }


def _item(
    sale_item_id: int,
    band: str = "Band",
    title: str = "Album",
    item_url: str = "",
    tralbum_id: int = 0,
    purchased: str = "01 Jan 2024 00:00:00 GMT",
) -> dict[str, Any]:
    return {
        "sale_item_type": "p",
        "sale_item_id": sale_item_id,
        "band_name": band,
        "item_title": title,
        "item_url": item_url
        or f"https://{band.lower().replace(' ', '')}.bandcamp.com/album/{title.lower().replace(' ', '-')}",
        "tralbum_id": tralbum_id or sale_item_id * 10,
        "purchased": purchased,
    }


def _mock_index() -> MagicMock:
    """A MagicMock LibraryIndex with the lookups the sync reads up front stubbed.

    `unfetchable_pages()` (KAMP-738) must yield a real mapping: a bare
    MagicMock returns a truthy MagicMock from `.get()`, which the sync then
    compares against a timestamp — so every album would look recently
    unfetchable and the page fetch would be skipped everywhere.
    """
    index = MagicMock()
    index.unfetchable_pages.return_value = {}
    return index


def _stream_album_page_html(
    tracks: list[dict[str, Any]] | None = None,
    release_date: str | None = "01 Jan 2020 00:00:00 GMT",
    item_type: str | None = None,
    current: dict[str, Any] | None = None,
) -> str:
    """Build fake album page HTML with data-tralbum for fetch_album_tracks tests.

    ``item_type='track'`` plus ``current`` model a standalone single-track page,
    where ``trackinfo`` carries one entry with ``track_num=None`` and the release
    date lives in ``current.release_date`` rather than ``album_release_date``.
    """
    import html as _html
    import json as _json

    if tracks is None:
        tracks = [
            {"title": f"Track {i}", "track_num": i, "artist": None, "duration": 200.0}
            for i in range(1, 4)
        ]
    tralbum: dict[str, Any] = {
        "trackinfo": tracks,
        "album_release_date": release_date,
    }
    if item_type is not None:
        tralbum["item_type"] = item_type
    if current is not None:
        tralbum["current"] = current
    encoded = _html.escape(_json.dumps(tralbum), quote=True)
    return f'<html><body data-tralbum="{encoded}"></body></html>'


def _collection_page_html(items: list[dict[str, Any]]) -> str:
    """Build fake collection page HTML with one download link per item."""
    links = " ".join(
        f'<a href="https://bandcamp.com/download?sitem_id={item["sale_item_id"]}">'
        for item in items
    )
    return f"<html><body>{links}</body></html>"


def _download_page_html(sale_item_id: int, fmt: str = "mp3-v0") -> str:
    """Build fake download page HTML with a pre-signed CDN URL in pagedata."""
    blob = {
        "download_items": [
            {
                "sale_id": sale_item_id,
                "title": "Album",
                "downloads": {
                    "mp3-v0": {
                        "url": f"https://popplers5.bandcamp.com/download/album?enc=mp3-v0&sitem_id={sale_item_id}",
                        "encoding_name": "mp3-v0",
                    },
                    "flac": {
                        "url": f"https://popplers5.bandcamp.com/download/album?enc=flac&sitem_id={sale_item_id}",
                        "encoding_name": "flac",
                    },
                },
            }
        ]
    }
    return _make_pagedata_html(blob)


def _make_session_data() -> dict[str, Any]:
    """Return a fake session dict with valid-looking cookies."""
    future = int(time.time()) + 86400
    return {
        "cookies": [
            {
                "name": "js_logged_in",
                "value": "1",
                "domain": ".bandcamp.com",
                "path": "/",
                "expires": future,
                "httpOnly": False,
                "secure": True,
            },
            {
                "name": "client_id",
                "value": "abc123",
                "domain": ".bandcamp.com",
                "path": "/",
                "expires": future,
                "httpOnly": False,
                "secure": True,
            },
        ],
        "origins": [],
    }


def _make_requests_mock(
    items: list[dict[str, Any]],
    fan_id: int = 12345,
) -> MagicMock:
    """Build a mock requests.Session that serves collection + download-page responses."""
    session = MagicMock()

    collection_resp = MagicMock()
    collection_resp.status_code = 200
    collection_resp.json.return_value = _collection_response(
        items, redownload_urls=_redownload_urls_for(items)
    )
    collection_resp.raise_for_status = MagicMock()

    hidden_resp = MagicMock()
    hidden_resp.status_code = 200
    hidden_resp.json.return_value = _collection_response([])
    hidden_resp.raise_for_status = MagicMock()

    collection_page_resp = MagicMock()
    collection_page_resp.text = _collection_page_html(items)
    collection_page_resp.status_code = 200
    collection_page_resp.raise_for_status = MagicMock()

    def get_side_effect(url: str, **kwargs: Any) -> MagicMock:
        if "api/fan/2" in url:
            r = MagicMock()
            r.status_code = 200
            r.json.return_value = {"fan_id": fan_id, "collection_summary": {}}
            r.raise_for_status = MagicMock()
            return r
        if "/download?" in url:
            # Download page for an individual item
            sid = int(
                next(
                    p.split("=")[1]
                    for p in url.split("?")[1].split("&")
                    if p.startswith("sitem_id=")
                )
            )
            r = MagicMock()
            r.text = _download_page_html(sid)
            r.status_code = 200
            r.raise_for_status = MagicMock()
            return r
        return collection_page_resp

    def post_side_effect(url: str, **kwargs: Any) -> MagicMock:
        return hidden_resp if "hidden_items" in url else collection_resp

    session.get.side_effect = get_side_effect
    session.post.side_effect = post_side_effect
    return session


# ---------------------------------------------------------------------------
# State helpers
# ---------------------------------------------------------------------------


class TestState:
    """Placeholder — _load_state/_save_state removed in KAMP-381.
    Collection state tests are in test_library.py::TestBandcampCollection."""


# ---------------------------------------------------------------------------
# _validate_session
# ---------------------------------------------------------------------------


class TestValidateSession:
    def test_empty_cookies_returns_false(self) -> None:
        assert not _validate_session({"cookies": [], "origins": []})

    def test_missing_js_logged_in_returns_false(self) -> None:
        assert not _validate_session({"cookies": [], "origins": []})

    def test_expired_cookie_returns_false(self) -> None:
        past = int(time.time()) - 1
        data = {
            "cookies": [{"name": "js_logged_in", "value": "1", "expires": past}],
            "origins": [],
        }
        assert not _validate_session(data)

    def test_session_cookie_expires_minus_one_is_valid(self) -> None:
        """Session cookies with expires=-1 must be treated as valid."""
        data = {
            "cookies": [{"name": "js_logged_in", "value": "1", "expires": -1}],
            "origins": [],
        }
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        with patch("kamp_daemon.bandcamp._requests.get", return_value=mock_resp):
            assert _validate_session(data)

    def test_valid_cookies_but_api_401_returns_false(self) -> None:
        mock_resp = MagicMock()
        mock_resp.status_code = 401
        with patch("kamp_daemon.bandcamp._requests.get", return_value=mock_resp):
            assert not _validate_session(_make_session_data())

    def test_valid_cookies_and_api_200_returns_true(self) -> None:
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        with patch("kamp_daemon.bandcamp._requests.get", return_value=mock_resp):
            assert _validate_session(_make_session_data())

    def test_network_error_treated_as_valid(self) -> None:
        """If the live API check fails with a network error, trust the cookies."""
        with patch(
            "kamp_daemon.bandcamp._requests.get", side_effect=OSError("network error")
        ):
            assert _validate_session(_make_session_data())


# ---------------------------------------------------------------------------
# _extract_pagedata
# ---------------------------------------------------------------------------


class TestExtractPagedata:
    def test_extracts_json_blob(self) -> None:
        html = _make_pagedata_html({"fan_data": {"fan_id": 99}})
        blob = _extract_pagedata(html, "https://example.com")
        assert blob["fan_data"]["fan_id"] == 99

    def test_raises_when_missing(self) -> None:
        with pytest.raises(BandcampAPIError, match="Could not find pagedata"):
            _extract_pagedata("<html><body>no data here</body></html>", "https://x.com")

    def test_html_entities_unescaped(self) -> None:
        # Bandcamp HTML-escapes the JSON blob; quotes become &quot; etc.
        blob = {"key": "value with 'quotes' & ampersands"}
        html = _make_pagedata_html(blob)
        result = _extract_pagedata(html, "https://example.com")
        assert result["key"] == blob["key"]


# ---------------------------------------------------------------------------
# parse_tralbum (KAMP-647)
# ---------------------------------------------------------------------------


class TestParseTralbum:
    """The blob three call sites used to parse identically.

    It returns None rather than raising because those callers disagree about what
    an absent blob means — two surface an error, one treats it as "no art".
    """

    @staticmethod
    def _html(blob: dict) -> str:
        escaped = html_lib.escape(json.dumps(blob), quote=True)
        return f'<html><script data-tralbum="{escaped}"></script></html>'

    def test_extracts_and_unescapes(self) -> None:
        blob = {"item_type": "album", "art_id": 123, "trackinfo": [{"track_num": 1}]}
        parsed = parse_tralbum(self._html(blob))
        assert parsed is not None
        assert parsed["art_id"] == 123
        assert parsed["trackinfo"][0]["track_num"] == 1

    def test_returns_none_when_absent(self) -> None:
        assert parse_tralbum("<html><body>nothing here</body></html>") is None

    def test_returns_none_on_malformed_json(self) -> None:
        """A truncated or challenge-page response is practically the same outcome
        as a missing blob, and must not raise out of a caller that only expects
        None."""
        assert parse_tralbum('<div data-tralbum="{not valid json"></div>') is None


# ---------------------------------------------------------------------------
# _get_fan_info
# ---------------------------------------------------------------------------


class TestUsernameFromLogoutCookie:
    def test_extracts_username_from_logout_cookie(self) -> None:
        import urllib.parse

        value = urllib.parse.quote('{"username":"tedd-e-terry"}')
        cookies = [{"name": "logout", "value": value, "domain": ".bandcamp.com"}]
        assert _username_from_logout_cookie(cookies) == "tedd-e-terry"

    def test_returns_empty_when_no_logout_cookie(self) -> None:
        cookies = [{"name": "js_logged_in", "value": "1", "domain": ".bandcamp.com"}]
        assert _username_from_logout_cookie(cookies) == ""

    def test_returns_empty_on_malformed_value(self) -> None:
        cookies = [{"name": "logout", "value": "not-json", "domain": ".bandcamp.com"}]
        assert _username_from_logout_cookie(cookies) == ""

    def test_returns_empty_when_username_key_absent(self) -> None:
        import urllib.parse

        value = urllib.parse.quote('{"other":"data"}')
        cookies = [{"name": "logout", "value": value, "domain": ".bandcamp.com"}]
        assert _username_from_logout_cookie(cookies) == ""


class TestGetFanInfo:
    def test_returns_fan_id_and_username_from_collection_summary(self) -> None:
        session = MagicMock()
        resp = MagicMock()
        resp.status_code = 200
        resp.json.return_value = {
            "fan_id": 42,
            "username": "testuser",
            "collection_summary": {},
        }
        resp.raise_for_status = MagicMock()
        session.get.return_value = resp
        fan_id, username = _get_fan_info(session)
        assert fan_id == 42
        assert username == "testuser"

    def test_falls_back_to_url_hints_subdomain(self) -> None:
        session = MagicMock()
        resp = MagicMock()
        resp.status_code = 200
        resp.json.return_value = {
            "fan_id": 42,
            "username": "",
            "url_hints": {"subdomain": "testuser"},
        }
        resp.raise_for_status = MagicMock()
        session.get.return_value = resp
        fan_id, username = _get_fan_info(session)
        assert fan_id == 42
        assert username == "testuser"

    def test_returns_empty_username_when_absent(self) -> None:
        session = MagicMock()
        resp = MagicMock()
        resp.status_code = 200
        resp.json.return_value = {"fan_id": 42, "collection_summary": {}}
        resp.raise_for_status = MagicMock()
        session.get.return_value = resp
        fan_id, username = _get_fan_info(session)
        assert fan_id == 42
        assert username == ""

    def test_raises_needs_login_on_401(self) -> None:
        session = MagicMock()
        resp = MagicMock()
        resp.status_code = 401
        session.get.return_value = resp
        with pytest.raises(NeedsLoginError):
            _get_fan_info(session)

    def test_raises_needs_login_on_302(self) -> None:
        session = MagicMock()
        resp = MagicMock()
        resp.status_code = 302
        session.get.return_value = resp
        with pytest.raises(NeedsLoginError):
            _get_fan_info(session)


# ---------------------------------------------------------------------------
# _get_download_links
# ---------------------------------------------------------------------------


class TestGetDownloadLinks:
    def test_finds_links_in_html(self) -> None:
        session = MagicMock()
        items = [_item(10), _item(20)]
        resp = MagicMock()
        resp.text = _collection_page_html(items)
        resp.raise_for_status = MagicMock()
        session.get.return_value = resp

        links = _get_download_links("testuser", {10, 20}, session)

        assert 10 in links
        assert 20 in links
        assert "sitem_id=10" in links[10]
        assert "sitem_id=20" in links[20]

    def test_only_returns_requested_ids(self) -> None:
        session = MagicMock()
        items = [_item(10), _item(20), _item(30)]
        resp = MagicMock()
        resp.text = _collection_page_html(items)
        resp.raise_for_status = MagicMock()
        session.get.return_value = resp

        links = _get_download_links("testuser", {10}, session)

        assert 10 in links
        assert 20 not in links
        assert 30 not in links

    def test_returns_empty_when_no_links_found(self) -> None:
        session = MagicMock()
        resp = MagicMock()
        resp.text = "<html><body>no links</body></html>"
        resp.raise_for_status = MagicMock()
        session.get.return_value = resp
        assert _get_download_links("testuser", {99}, session) == {}


# ---------------------------------------------------------------------------
# _get_cdn_url
# ---------------------------------------------------------------------------


class TestGetCdnUrl:
    def test_returns_url_for_requested_format(self) -> None:
        session = MagicMock()
        resp = MagicMock()
        resp.text = _download_page_html(42, fmt="mp3-v0")
        resp.raise_for_status = MagicMock()
        session.get.return_value = resp

        url = _get_cdn_url(
            "https://bandcamp.com/download?sitem_id=42", "mp3-v0", session
        )

        assert "enc=mp3-v0" in url
        assert "sitem_id=42" in url

    def test_raises_for_unknown_format(self) -> None:
        session = MagicMock()
        resp = MagicMock()
        resp.text = _download_page_html(42)
        resp.raise_for_status = MagicMock()
        session.get.return_value = resp

        with pytest.raises(BandcampAPIError, match="not available"):
            _get_cdn_url("https://bandcamp.com/download?sitem_id=42", "wav", session)

    def test_raises_when_downloads_empty(self) -> None:
        """Item still being transcoded — no download URLs yet."""
        session = MagicMock()
        blob = {"download_items": [{"sale_id": 1, "title": "Album", "downloads": {}}]}
        resp = MagicMock()
        resp.text = _make_pagedata_html(blob)
        resp.raise_for_status = MagicMock()
        session.get.return_value = resp

        with pytest.raises(BandcampAPIError, match="no download URLs"):
            _get_cdn_url("https://bandcamp.com/download?sitem_id=1", "mp3-v0", session)

    def test_raises_when_no_download_items(self) -> None:
        session = MagicMock()
        resp = MagicMock()
        resp.text = _make_pagedata_html({"other": "data"})
        resp.raise_for_status = MagicMock()
        session.get.return_value = resp

        with pytest.raises(BandcampAPIError, match="No download_items"):
            _get_cdn_url("https://bandcamp.com/download?sitem_id=1", "mp3-v0", session)


# ---------------------------------------------------------------------------
# sync_new_purchases
# ---------------------------------------------------------------------------


class TestSyncNewPurchases:
    def _run(
        self,
        tmp_path: Path,
        items: list[dict[str, Any]],
        known_ids: list[str] | None = None,
    ) -> tuple[list[Path], MagicMock]:
        watch_folder = tmp_path / "watch"
        config = _bc_config(tmp_path)
        mock_session = _make_requests_mock(items)
        index = _mock_index()
        # get_collection_state returns {sale_item_id: mode}; known IDs are 'local'.
        index.get_collection_state.return_value = {
            k: "local" for k in (known_ids or [])
        }

        def fake_download(
            item: dict[str, Any],
            bc_config: BandcampConfig,
            watch_dir: Path,
            session: Any,
        ) -> Path:
            watch_dir.mkdir(parents=True, exist_ok=True)
            path = watch_dir / f"{item['sale_item_id']}.zip"
            path.write_bytes(b"fake zip")
            return path

        with (
            patch(
                "kamp_daemon.bandcamp._ensure_session",
                return_value=_make_session_data(),
            ),
            patch(
                "kamp_daemon.bandcamp._make_requests_session", return_value=mock_session
            ),
            patch("kamp_daemon.bandcamp._download_item", side_effect=fake_download),
        ):
            return sync_new_purchases(config, watch_folder, index), index

    def test_enqueues_new_items(self, tmp_path: Path) -> None:
        # Regular purchases are enqueued for the persistent queue (KAMP-565),
        # not downloaded inline — so nothing is downloaded synchronously.
        items = [_item(1, "Artist A", "Album 1"), _item(2, "Artist B", "Album 2")]
        paths, index = self._run(tmp_path, items)
        assert paths == []
        assert index.enqueue_download.call_count == 2
        enqueued_ids = {c.args[0] for c in index.enqueue_download.call_args_list}
        assert enqueued_ids == {"1", "2"}

    def test_skips_known_items(self, tmp_path: Path) -> None:
        items = [_item(1), _item(2)]
        paths, index = self._run(tmp_path, items, known_ids=["1", "2"])
        assert paths == []
        index.enqueue_download.assert_not_called()

    def test_enqueues_only_new_items(self, tmp_path: Path) -> None:
        items = [_item(1), _item(2), _item(3)]
        paths, index = self._run(tmp_path, items, known_ids=["1"])
        assert paths == []
        assert index.enqueue_download.call_count == 2

    def test_state_updated_after_enqueue(self, tmp_path: Path) -> None:
        # A regular new purchase is recorded 'remote' (owned, not yet local) and
        # enqueued with its album snapshot; the worker flips it to 'local' later.
        items = [_item(99, "Band X", "Rec Y")]
        paths, index = self._run(tmp_path, items)
        assert paths == []
        index.upsert_collection_item.assert_called_once()
        call = index.upsert_collection_item.call_args
        assert call.args[0] == "99"
        assert call.kwargs["mode"] == "remote"
        index.enqueue_download.assert_called_once()
        eq = index.enqueue_download.call_args
        assert eq.args[0] == "99"
        assert eq.kwargs["album_name"] == "Rec Y"
        assert eq.kwargs["album_artist"] == "Band X"

    def test_state_persists_across_calls(self, tmp_path: Path) -> None:
        watch_folder = tmp_path / "watch"
        config = _bc_config(tmp_path)
        call_num = 0

        def fake_download(
            item: dict[str, Any],
            bc_config: BandcampConfig,
            watch_dir: Path,
            session: Any,
        ) -> Path:
            nonlocal call_num
            call_num += 1
            watch_dir.mkdir(parents=True, exist_ok=True)
            path = watch_dir / f"{item['sale_item_id']}_{call_num}.zip"
            path.write_bytes(b"fake")
            return path

        # First call: item 42 is new — gets downloaded.
        index1 = MagicMock()
        index1.get_collection_state.return_value = {}
        mock1 = _make_requests_mock([_item(42)])
        with (
            patch(
                "kamp_daemon.bandcamp._ensure_session",
                return_value=_make_session_data(),
            ),
            patch("kamp_daemon.bandcamp._make_requests_session", return_value=mock1),
            patch("kamp_daemon.bandcamp._download_item", side_effect=fake_download),
        ):
            sync_new_purchases(config, watch_folder, index1)

        # Second call: item 42 is already local — nothing downloaded.
        index2 = MagicMock()
        index2.get_collection_state.return_value = {"42": "local"}
        mock2 = _make_requests_mock([_item(42)])
        with (
            patch(
                "kamp_daemon.bandcamp._ensure_session",
                return_value=_make_session_data(),
            ),
            patch("kamp_daemon.bandcamp._make_requests_session", return_value=mock2),
            patch("kamp_daemon.bandcamp._download_item", side_effect=fake_download),
        ):
            paths = sync_new_purchases(config, watch_folder, index2)

        assert paths == []

    def test_one_item_failing_does_not_abort_enqueue_of_others(
        self, tmp_path: Path
    ) -> None:
        # A per-item error during discovery/enqueue must not stop the rest of the
        # batch (the loop's try/except). Make the first enqueue raise; the second
        # item must still be enqueued.
        watch_folder = tmp_path / "watch"
        config = _bc_config(tmp_path)
        items = [_item(1), _item(2)]
        mock_session = _make_requests_mock(items)
        index = _mock_index()
        index.get_collection_state.return_value = {}
        call_num = 0

        def flaky_enqueue(provider_item_id: str, **_kw: Any) -> None:
            nonlocal call_num
            call_num += 1
            if call_num == 1:
                raise RuntimeError("simulated enqueue failure")

        index.enqueue_download.side_effect = flaky_enqueue

        with (
            patch(
                "kamp_daemon.bandcamp._ensure_session",
                return_value=_make_session_data(),
            ),
            patch(
                "kamp_daemon.bandcamp._make_requests_session", return_value=mock_session
            ),
        ):
            paths = sync_new_purchases(config, watch_folder, index)

        assert paths == []  # regular purchases are enqueued, not downloaded
        assert index.enqueue_download.call_count == 2  # both attempted despite one fail

    def test_warns_when_item_missing_from_redownload_urls(self, tmp_path: Path) -> None:
        """Items absent from the API redownload_urls dict are warned and skipped."""
        watch_folder = tmp_path / "watch"
        config = _bc_config(tmp_path)
        items = [_item(1), _item(2)]

        mock_session = MagicMock()

        summary_resp = MagicMock()
        summary_resp.status_code = 200
        summary_resp.json.return_value = {"fan_id": 12345, "collection_summary": {}}
        summary_resp.raise_for_status = MagicMock()

        # API returns redownload_url only for item 2, not item 1.
        collection_resp = MagicMock()
        collection_resp.status_code = 200
        collection_resp.json.return_value = _collection_response(
            items, redownload_urls=_redownload_urls_for([_item(2)])
        )
        collection_resp.raise_for_status = MagicMock()

        hidden_resp = MagicMock()
        hidden_resp.status_code = 200
        hidden_resp.json.return_value = _collection_response([])
        hidden_resp.raise_for_status = MagicMock()

        mock_session.get.side_effect = lambda url, **kw: summary_resp
        mock_session.post.side_effect = lambda url, **kw: (
            hidden_resp if "hidden_items" in url else collection_resp
        )

        def fake_download(
            item: dict[str, Any],
            bc_config: BandcampConfig,
            watch_dir: Path,
            session: Any,
        ) -> Path:
            watch_dir.mkdir(parents=True, exist_ok=True)
            path = watch_dir / f"{item['sale_item_id']}.zip"
            path.write_bytes(b"fake")
            return path

        index = _mock_index()
        index.get_collection_state.return_value = {}
        with (
            patch(
                "kamp_daemon.bandcamp._ensure_session",
                return_value=_make_session_data(),
            ),
            patch(
                "kamp_daemon.bandcamp._make_requests_session", return_value=mock_session
            ),
            patch("kamp_daemon.bandcamp._download_item", side_effect=fake_download),
        ):
            paths = sync_new_purchases(config, watch_folder, index)

        assert paths == []  # item 1 skipped (no url), item 2 enqueued (not downloaded)
        index.enqueue_download.assert_called_once()
        assert index.enqueue_download.call_args.args[0] == "2"

    def test_refreshes_metadata_for_existing_items(self, tmp_path: Path) -> None:
        """Existing items get band_name/album_url/tralbum_id refreshed even if not downloaded."""
        items = [
            _item(
                1,
                "The Artist",
                "The Album",
                item_url="https://theartist.bandcamp.com/album/the-album",
                tralbum_id=42,
            )
        ]
        paths, _ = self._run(tmp_path, items, known_ids=["1"])

        # No downloads — item was already known.
        assert paths == []

        # upsert_collection_item should have been called once for the metadata refresh.
        index = _mock_index()
        index.get_collection_state.return_value = {"1": "local"}

        with (
            patch(
                "kamp_daemon.bandcamp._ensure_session",
                return_value=_make_session_data(),
            ),
            patch(
                "kamp_daemon.bandcamp._make_requests_session",
                return_value=_make_requests_mock(items),
            ),
        ):
            sync_new_purchases(_bc_config(tmp_path), tmp_path / "watch", index)

        index.upsert_collection_item.assert_called_once()
        call_kwargs = index.upsert_collection_item.call_args[1]
        assert call_kwargs["band_name"] == "The Artist"
        assert (
            call_kwargs["album_url"] == "https://theartist.bandcamp.com/album/the-album"
        )
        assert call_kwargs["tralbum_id"] == "42"
        assert call_kwargs["synced_at"] is None  # preserved via COALESCE

    def test_passes_purchased_as_added_at_on_download(self, tmp_path: Path) -> None:
        """Downloaded items get added_at set to the parsed purchase timestamp."""
        purchased_str = "15 Mar 2025 10:00:00 GMT"
        items = [_item(1, purchased=purchased_str)]
        watch_folder = tmp_path / "watch"
        index = _mock_index()
        index.get_collection_state.return_value = {}

        zip_path = watch_folder / "1.zip"
        zip_path.parent.mkdir(parents=True, exist_ok=True)
        zip_path.write_bytes(b"PK\x03\x04")

        with (
            patch(
                "kamp_daemon.bandcamp._ensure_session",
                return_value=_make_session_data(),
            ),
            patch(
                "kamp_daemon.bandcamp._make_requests_session",
                return_value=_make_requests_mock(items),
            ),
            patch(
                "kamp_daemon.bandcamp._download_item",
                return_value=zip_path,
            ),
        ):
            sync_new_purchases(_bc_config(tmp_path), watch_folder, index)

        call_kwargs = index.upsert_collection_item.call_args[1]
        from kamp_daemon.bandcamp import _parse_purchased

        expected = _parse_purchased(purchased_str)
        assert call_kwargs["added_at"] == expected
        assert call_kwargs["added_at"] is not None

    def test_passes_purchased_as_added_at_on_refresh(self, tmp_path: Path) -> None:
        """Existing items refreshed during sync get added_at from the purchase date."""
        purchased_str = "20 Feb 2023 12:00:00 GMT"
        items = [_item(1, purchased=purchased_str)]
        index = _mock_index()
        index.get_collection_state.return_value = {"1": "local"}

        with (
            patch(
                "kamp_daemon.bandcamp._ensure_session",
                return_value=_make_session_data(),
            ),
            patch(
                "kamp_daemon.bandcamp._make_requests_session",
                return_value=_make_requests_mock(items),
            ),
        ):
            sync_new_purchases(_bc_config(tmp_path), tmp_path / "watch", index)

        call_kwargs = index.upsert_collection_item.call_args[1]
        from kamp_daemon.bandcamp import _parse_purchased

        assert call_kwargs["added_at"] == _parse_purchased(purchased_str)


def _preorder_item(
    sale_item_id: int,
    band: str = "Band",
    title: str = "Album",
    num_streamable_tracks: int = 2,
    with_redownload_url: bool = True,
) -> dict[str, Any]:
    """Build a collection item with is_preorder=True."""
    item = _item(sale_item_id, band, title)
    item["is_preorder"] = True
    item["num_streamable_tracks"] = num_streamable_tracks
    if with_redownload_url:
        item["redownload_url"] = (
            f"https://bandcamp.com/download?sitem_id={sale_item_id}&sig=fake"
        )
    return item


class TestSyncNewPurchasesPreorder:
    """Pre-order handling in sync_new_purchases (KAMP-424).

    Bandcamp returns is_preorder=True on collection items whose release
    is not yet complete. The downloaded ZIP contains only the currently
    available tracks. kamp stores these as mode='preorder' and re-downloads
    when num_streamable_tracks increases or is_preorder flips to False.
    """

    def _run(
        self,
        tmp_path: Path,
        items: list[dict[str, Any]],
        existing_state: dict[str, str] | None = None,
        existing_streamable_counts: dict[str, int] | None = None,
        fake_download: Any = None,
    ) -> "MagicMock":
        watch_folder = tmp_path / "watch"

        def _default_download(
            item: Any, bc_config: Any, watch_dir: Any, session: Any
        ) -> Any:
            watch_dir.mkdir(parents=True, exist_ok=True)
            p = watch_dir / f"{item['sale_item_id']}.zip"
            p.write_bytes(b"zip")
            return p

        index = _mock_index()
        index.get_collection_state.return_value = existing_state or {}
        index.get_collection_streamable_counts.return_value = (
            existing_streamable_counts or {}
        )

        with (
            patch(
                "kamp_daemon.bandcamp._ensure_session",
                return_value=_make_session_data(),
            ),
            patch(
                "kamp_daemon.bandcamp._make_requests_session",
                return_value=_make_requests_mock(items),
            ),
            patch(
                "kamp_daemon.bandcamp._download_item",
                side_effect=fake_download or _default_download,
            ),
        ):
            sync_new_purchases(_bc_config(tmp_path), watch_folder, index)

        return index

    def test_preorder_is_downloaded_and_set_to_preorder_mode(
        self, tmp_path: Path
    ) -> None:
        """is_preorder=True items are downloaded and stored as mode='preorder'."""
        items = [_preorder_item(1, num_streamable_tracks=2)]
        index = self._run(tmp_path, items)

        assert (tmp_path / "watch" / "1.zip").exists()
        calls = index.upsert_collection_item.call_args_list
        preorder_calls = [c for c in calls if c[1].get("mode") == "preorder"]
        assert len(preorder_calls) == 1
        assert preorder_calls[0][0][0] == "1"

    def test_preorder_stores_num_streamable_tracks(self, tmp_path: Path) -> None:
        """num_streamable_tracks from the API is persisted after download."""
        items = [_preorder_item(1, num_streamable_tracks=3)]
        index = self._run(tmp_path, items)

        calls = index.upsert_collection_item.call_args_list
        preorder_call = next(c for c in calls if c[1].get("mode") == "preorder")
        assert preorder_call[1].get("num_streamable_tracks") == 3

    def test_preorder_skips_redownload_when_count_unchanged(
        self, tmp_path: Path
    ) -> None:
        """No re-download when is_preorder=True and num_streamable_tracks unchanged."""
        items = [_preorder_item(1, num_streamable_tracks=2)]
        mock_dl = MagicMock(return_value=tmp_path / "1.zip")
        self._run(
            tmp_path,
            items,
            existing_state={"1": "preorder"},
            existing_streamable_counts={"1": 2},  # same as API
            fake_download=mock_dl,
        )

        mock_dl.assert_not_called()

    def test_preorder_redownloads_when_count_increases(self, tmp_path: Path) -> None:
        """Re-downloads when num_streamable_tracks in API > stored value."""

        def fake_dl(item: Any, bc_config: Any, watch_dir: Any, session: Any) -> Any:
            watch_dir.mkdir(parents=True, exist_ok=True)
            p = watch_dir / f"{item['sale_item_id']}.zip"
            p.write_bytes(b"zip")
            return p

        items = [_preorder_item(1, num_streamable_tracks=4)]
        self._run(
            tmp_path,
            items,
            existing_state={"1": "preorder"},
            existing_streamable_counts={"1": 2},  # API says 4, stored was 2
            fake_download=fake_dl,
        )

        assert (tmp_path / "watch" / "1.zip").exists()

    def test_released_preorder_is_enqueued_not_downloaded_inline(
        self, tmp_path: Path
    ) -> None:
        """When is_preorder flips to False the item is a regular purchase: it is
        enqueued (recorded 'remote' pre-download) and the worker later flips it to
        'local' — no inline download in the sync pass (KAMP-565)."""
        item = _item(1, "Band", "Released Album")
        item["is_preorder"] = False
        item["num_streamable_tracks"] = 10
        item["redownload_url"] = "https://bandcamp.com/download?sitem_id=1&sig=fake"

        def fake_dl(i: Any, bc_config: Any, watch_dir: Any, session: Any) -> Any:
            watch_dir.mkdir(parents=True, exist_ok=True)
            p = watch_dir / f"{i['sale_item_id']}.zip"
            p.write_bytes(b"zip")
            return p

        index = self._run(
            tmp_path,
            [item],
            existing_state={"1": "preorder"},
            existing_streamable_counts={"1": 5},
            fake_download=fake_dl,
        )

        assert not (tmp_path / "watch" / "1.zip").exists()  # not downloaded inline
        index.enqueue_download.assert_called_once()
        assert index.enqueue_download.call_args.args[0] == "1"
        calls = index.upsert_collection_item.call_args_list
        assert [c for c in calls if c[1].get("mode") == "remote"]  # recorded remote

    def test_no_redownload_url_falls_back_to_warning(self, tmp_path: Path) -> None:
        """Items with no redownload_url at all get a warning (genuine edge case)."""
        item = _item(1)
        item["is_preorder"] = True
        item["num_streamable_tracks"] = 0
        # Remove any redownload_url that _make_requests_mock injected
        item.pop("redownload_url", None)

        mock_dl = MagicMock()
        index = _mock_index()
        index.get_collection_state.return_value = {}
        index.get_collection_streamable_counts.return_value = {}

        session = MagicMock()
        collection_resp = MagicMock()
        collection_resp.json.return_value = _collection_response(
            [item], redownload_urls={}
        )
        collection_resp.raise_for_status = MagicMock()
        hidden_resp = MagicMock()
        hidden_resp.json.return_value = _collection_response([])
        hidden_resp.raise_for_status = MagicMock()
        fan_page = MagicMock()
        fan_page.text = _collection_page_html([item])

        def _side(url: str, **_kw: Any) -> MagicMock:
            if "collection_items" in url:
                return collection_resp
            if "hidden_items" in url:
                return hidden_resp
            return fan_page

        session.get.side_effect = _side
        session.post.side_effect = _side

        with (
            patch(
                "kamp_daemon.bandcamp._ensure_session",
                return_value=_make_session_data(),
            ),
            patch("kamp_daemon.bandcamp._make_requests_session", return_value=session),
            patch("kamp_daemon.bandcamp._download_item", mock_dl),
        ):
            sync_new_purchases(_bc_config(tmp_path), tmp_path / "watch", index)

        mock_dl.assert_not_called()


# ---------------------------------------------------------------------------
# mark_collection_synced
# ---------------------------------------------------------------------------


class TestMarkCollectionSynced:
    def test_marks_all_items_without_downloading(self, tmp_path: Path) -> None:
        config = _bc_config(tmp_path)
        items = [_item(1, "Artist A", "Album 1"), _item(2, "Artist B", "Album 2")]
        mock_session = _make_requests_mock(items)
        index = _mock_index()
        index.get_collection_state.return_value = {}

        with (
            patch(
                "kamp_daemon.bandcamp._ensure_session",
                return_value=_make_session_data(),
            ),
            patch(
                "kamp_daemon.bandcamp._make_requests_session", return_value=mock_session
            ),
        ):
            count = mark_collection_synced(config, index)

        assert count == 2
        assert index.upsert_collection_item.call_count == 2
        assert not any(tmp_path.rglob("*.zip"))

    def test_skips_already_recorded_items(self, tmp_path: Path) -> None:
        config = _bc_config(tmp_path)
        items = [_item(1), _item(2)]
        mock_session = _make_requests_mock(items)
        index = _mock_index()
        index.get_collection_state.return_value = {"1": "local"}

        with (
            patch(
                "kamp_daemon.bandcamp._ensure_session",
                return_value=_make_session_data(),
            ),
            patch(
                "kamp_daemon.bandcamp._make_requests_session", return_value=mock_session
            ),
        ):
            count = mark_collection_synced(config, index)

        assert count == 1
        # upsert called for both (to keep metadata current), but only 1 was newly
        # marked. KAMP-737: "metadata" is now explicitly title/artist/url/
        # tralbum_id/synced_at — the already-recorded row keeps its mode,
        # added_at and watermark, asserted in
        # TestMarkCollectionSyncedPreservesExistingRows.
        assert index.upsert_collection_item.call_count == 2

    def test_subsequent_sync_downloads_nothing(self, tmp_path: Path) -> None:
        watch_folder = tmp_path / "watch"
        config = _bc_config(tmp_path)
        items = [_item(1), _item(2)]

        # mark_collection_synced: both items become 'local'
        index1 = MagicMock()
        index1.get_collection_state.return_value = {}
        mock1 = _make_requests_mock(items)
        with (
            patch(
                "kamp_daemon.bandcamp._ensure_session",
                return_value=_make_session_data(),
            ),
            patch("kamp_daemon.bandcamp._make_requests_session", return_value=mock1),
        ):
            mark_collection_synced(config, index1)

        # sync_new_purchases: state shows both already local → nothing downloaded
        index2 = MagicMock()
        index2.get_collection_state.return_value = {"1": "local", "2": "local"}
        mock2 = _make_requests_mock(items)
        with (
            patch(
                "kamp_daemon.bandcamp._ensure_session",
                return_value=_make_session_data(),
            ),
            patch("kamp_daemon.bandcamp._make_requests_session", return_value=mock2),
            patch("kamp_daemon.bandcamp._download_item"),
        ):
            paths = sync_new_purchases(config, watch_folder, index2)

        assert paths == []


# ---------------------------------------------------------------------------
# NeedsLoginError
# ---------------------------------------------------------------------------


class TestNeedsLoginError:
    def test_raised_when_no_session_in_db(self, tmp_path: Path) -> None:
        config = _bc_config(tmp_path)
        index = _mock_index()
        index.get_session.return_value = None
        with pytest.raises(NeedsLoginError):
            sync_new_purchases(config, tmp_path / "watch", index)

    def test_raised_when_session_expired(self, tmp_path: Path) -> None:
        config = _bc_config(tmp_path)
        past = int(time.time()) - 1
        expired_data = {
            "cookies": [{"name": "js_logged_in", "value": "1", "expires": past}]
        }
        index = _mock_index()
        index.get_session.return_value = expired_data
        with pytest.raises(NeedsLoginError):
            sync_new_purchases(config, tmp_path / "watch", index)


# ---------------------------------------------------------------------------
# _make_requests_session
# ---------------------------------------------------------------------------


class TestMakeRequestsSession:
    """Direct ``requests.Session`` path — exercised on macOS / Linux dev.

    Force ``sys.platform`` to ``"linux"`` so the path runs identically on
    every CI runner including Windows (where ``_needs_proxy_session`` would
    otherwise return ``_ProxySession`` and these assertions about
    ``session.cookies`` would no longer apply).  See KAMP-290.
    """

    @pytest.fixture(autouse=True)
    def force_direct_path(self, mocker: MockerFixture) -> None:
        mocker.patch("kamp_daemon.bandcamp.sys.platform", "linux")

    def test_loads_cookies_from_session_data(self) -> None:
        session = _make_requests_session(_make_session_data())
        assert session.cookies.get("js_logged_in", domain=".bandcamp.com") == "1"

    def test_user_agent_header_set(self) -> None:
        session = _make_requests_session(_make_session_data())
        assert "User-Agent" in session.headers

    def test_empty_cookies_list(self) -> None:
        session = _make_requests_session({"cookies": [], "origins": []})
        assert len(list(session.cookies)) == 0


# ---------------------------------------------------------------------------
# _ensure_session
# ---------------------------------------------------------------------------


class TestEnsureSession:
    def _mock_index(self, session_data: dict[str, Any] | None) -> MagicMock:
        index = _mock_index()
        index.get_session.return_value = session_data
        return index

    def test_returns_session_data_when_valid(self, tmp_path: Path) -> None:
        data = _make_session_data()
        index = self._mock_index(data)
        config = _bc_config(tmp_path)
        with patch("kamp_daemon.bandcamp._validate_session", return_value=True):
            result = _ensure_session(config, index)
        assert result == data

    def test_raises_and_clears_session_when_invalid(self, tmp_path: Path) -> None:
        data = _make_session_data()
        index = self._mock_index(data)
        config = _bc_config(tmp_path)
        with patch("kamp_daemon.bandcamp._validate_session", return_value=False):
            with pytest.raises(NeedsLoginError):
                _ensure_session(config, index)
        index.clear_session.assert_called_once_with("bandcamp")

    def test_raises_when_no_session_in_db(self, tmp_path: Path) -> None:
        index = self._mock_index(None)
        config = _bc_config(tmp_path)
        with pytest.raises(NeedsLoginError):
            _ensure_session(config, index)
        index.clear_session.assert_not_called()


# ---------------------------------------------------------------------------
# _session_from_cookie_file
# ---------------------------------------------------------------------------


class TestSessionFromCookieFile:
    def _netscape_line(self, name: str, value: str, expires: int = -1) -> str:
        exp = str(expires) if expires >= 0 else "0"
        return f".bandcamp.com\tTRUE\t/\tTRUE\t{exp}\t{name}\t{value}\n"

    def test_parses_valid_cookies(self, tmp_path: Path) -> None:
        future = int(time.time()) + 86400
        cookie_file = tmp_path / "cookies.txt"
        cookie_file.write_text(
            self._netscape_line("js_logged_in", "1", future)
            + self._netscape_line("client_id", "abc123", future)
        )
        state = _session_from_cookie_file(cookie_file)
        names = {c["name"] for c in state["cookies"]}
        assert names == {"js_logged_in", "client_id"}

    def test_ignores_comment_and_blank_lines(self, tmp_path: Path) -> None:
        future = int(time.time()) + 86400
        cookie_file = tmp_path / "cookies.txt"
        cookie_file.write_text(
            "# Netscape HTTP Cookie File\n"
            "\n" + self._netscape_line("js_logged_in", "1", future)
        )
        state = _session_from_cookie_file(cookie_file)
        assert len(state["cookies"]) == 1

    def test_ignores_non_bandcamp_cookies(self, tmp_path: Path) -> None:
        future = int(time.time()) + 86400
        cookie_file = tmp_path / "cookies.txt"
        cookie_file.write_text(
            f".example.com\tTRUE\t/\tTRUE\t{future}\ttoken\tXXX\n"
            + self._netscape_line("js_logged_in", "1", future)
        )
        state = _session_from_cookie_file(cookie_file)
        assert all(
            c["domain"] == "bandcamp.com" or c["domain"].endswith(".bandcamp.com")
            for c in state["cookies"]
        )

    def test_rejects_domain_substring_bypass(self, tmp_path: Path) -> None:
        # evil-bandcamp.com and notbandcamp.com must not pass the domain check
        future = int(time.time()) + 86400
        cookie_file = tmp_path / "cookies.txt"
        cookie_file.write_text(
            f"evil-bandcamp.com\tTRUE\t/\tTRUE\t{future}\ttoken\tEVIL\n"
            f"notbandcamp.com\tTRUE\t/\tTRUE\t{future}\ttoken\tEVIL\n"
            + self._netscape_line("js_logged_in", "1", future)
        )
        state = _session_from_cookie_file(cookie_file)
        assert len(state["cookies"]) == 1
        assert state["cookies"][0]["name"] == "js_logged_in"

    def test_raises_cookie_error_on_missing_file(self, tmp_path: Path) -> None:
        with pytest.raises(CookieError, match="Could not read"):
            _session_from_cookie_file(tmp_path / "nonexistent.txt")

    def test_raises_cookie_error_when_no_bandcamp_cookies(self, tmp_path: Path) -> None:
        cookie_file = tmp_path / "cookies.txt"
        cookie_file.write_text("# empty\n")
        with pytest.raises(CookieError, match="No Bandcamp cookies"):
            _session_from_cookie_file(cookie_file)

    def test_handles_non_numeric_expires(self, tmp_path: Path) -> None:
        """Non-numeric expires value in cookies.txt should fall back to -1."""
        cookie_file = tmp_path / "cookies.txt"
        cookie_file.write_text(
            ".bandcamp.com\tTRUE\t/\tTRUE\tnot-a-number\tjs_logged_in\t1\n"
        )
        state = _session_from_cookie_file(cookie_file)
        assert state["cookies"][0]["expires"] == -1.0


# ---------------------------------------------------------------------------
# _paginate (error and multi-page paths)
# ---------------------------------------------------------------------------


class TestPaginate:
    def _make_post_mock(self, pages: list[list[dict[str, Any]]]) -> MagicMock:
        """Return a mock post() that yields successive pages with redownload_urls."""
        responses = []
        for i, items in enumerate(pages):
            resp = MagicMock()
            resp.status_code = 200
            resp.raise_for_status = MagicMock()
            last_token = f"token_{i + 1}" if i < len(pages) - 1 else ""
            resp.json.return_value = _collection_response(
                items,
                last_token=last_token,
                redownload_urls=_redownload_urls_for(items),
            )
            responses.append(resp)
        session = MagicMock()
        session.post.side_effect = responses
        return session

    def test_single_page(self) -> None:
        items = [_item(1), _item(2)]
        session = self._make_post_mock([items])
        index = _mock_index()
        result = _paginate(
            "https://bandcamp.com/fancollection/1/collection_items", 123, session, index
        )
        assert [r["sale_item_id"] for r in result] == [1, 2]

    def test_multiple_pages(self) -> None:
        page1 = [_item(i) for i in range(1, 6)]  # 5 items — matches batch size
        page2 = [_item(6)]
        session = self._make_post_mock([page1, page2])
        index = _mock_index()
        with patch("kamp_daemon.bandcamp._COLLECTION_PAGE_BATCH", 5):
            result = _paginate(
                "https://bandcamp.com/fancollection/1/collection_items",
                123,
                session,
                index,
            )
        assert [r["sale_item_id"] for r in result] == [1, 2, 3, 4, 5, 6]

    def test_page_size_keeps_a_walk_cheap(self) -> None:
        """KAMP-639: a collection walk's request cost is ceil(size / batch).

        This is the biggest single lever on Bandcamp request volume. At the old
        batch of 20 an 800-album collection cost ~40 POSTs against the endpoint
        Bandcamp rate-limits hardest — every single walk. Verified against the
        live API that count=100 is honoured (returning 100 items and their 100
        redownload_urls), so guard the constant against drifting back down.
        """
        from kamp_daemon.bandcamp import _COLLECTION_PAGE_BATCH

        assert _COLLECTION_PAGE_BATCH >= 100
        # An 800-album collection must not cost more than 10 requests to walk.
        assert -(-800 // _COLLECTION_PAGE_BATCH) <= 10

    def test_requests_the_configured_page_size(self) -> None:
        """The batch constant is what actually goes on the wire as `count`."""
        session = self._make_post_mock([[_item(1)]])
        index = _mock_index()
        with patch("kamp_daemon.bandcamp._COLLECTION_PAGE_BATCH", 100):
            _paginate(
                "https://bandcamp.com/fancollection/1/collection_items",
                123,
                session,
                index,
            )
        assert session.post.call_args[1]["json"]["count"] == 100

    def test_raises_on_session_expired_401(self) -> None:
        session = MagicMock()
        resp = MagicMock()
        resp.status_code = 401
        resp.raise_for_status = MagicMock()
        resp.json.return_value = {"items": [], "last_token": ""}
        session.post.return_value = resp
        index = _mock_index()
        with pytest.raises(BandcampAPIError, match="session expired"):
            _paginate(
                "https://bandcamp.com/fancollection/1/collection_items",
                123,
                session,
                index,
            )
        index.clear_session.assert_called_once_with("bandcamp")

    def test_raises_on_api_error_field(self) -> None:
        session = MagicMock()
        resp = MagicMock()
        resp.status_code = 200
        resp.raise_for_status = MagicMock()
        resp.json.return_value = {
            "error": True,
            "error_message": "bad request",
            "items": [],
        }
        session.post.return_value = resp
        index = _mock_index()
        with pytest.raises(BandcampAPIError, match="Collection API error"):
            _paginate(
                "https://bandcamp.com/fancollection/1/collection_items",
                123,
                session,
                index,
            )

    def test_embeds_redownload_url_from_api_response(self) -> None:
        """redownload_url is extracted from per-page redownload_urls and set on each item."""
        page1 = [_item(1), _item(2)]
        page2 = [_item(3)]
        session = self._make_post_mock([page1, page2])
        index = _mock_index()
        with patch("kamp_daemon.bandcamp._COLLECTION_PAGE_BATCH", 2):
            result = _paginate(
                "https://bandcamp.com/fancollection/1/collection_items",
                123,
                session,
                index,
            )
        for item in result:
            assert "redownload_url" in item
            assert f"sitem_id={item['sale_item_id']}" in item["redownload_url"]

    def test_items_without_redownload_url_are_unchanged(self) -> None:
        """Items absent from redownload_urls dict are left without redownload_url."""
        items = [_item(1), _item(2)]
        resp = MagicMock()
        resp.status_code = 200
        resp.raise_for_status = MagicMock()
        # redownload_urls only has item 1
        resp.json.return_value = _collection_response(
            items,
            redownload_urls={"p1": "https://bandcamp.com/download?sitem_id=1&sig=x"},
        )
        session = MagicMock()
        session.post.return_value = resp
        index = _mock_index()
        result = _paginate(
            "https://bandcamp.com/fancollection/1/collection_items", 123, session, index
        )
        assert (
            result[0].get("redownload_url")
            == "https://bandcamp.com/download?sitem_id=1&sig=x"
        )
        assert "redownload_url" not in result[1]

    def test_breaks_when_last_token_missing(self) -> None:
        """If the server returns a full page but no last_token, stop paginating."""
        page = [_item(i) for i in range(1, 6)]
        session = MagicMock()
        resp = MagicMock()
        resp.status_code = 200
        resp.raise_for_status = MagicMock()
        resp.json.return_value = {"items": page, "last_token": ""}
        session.post.return_value = resp
        index = _mock_index()
        with patch("kamp_daemon.bandcamp._COLLECTION_PAGE_BATCH", 5):
            result = _paginate(
                "https://bandcamp.com/fancollection/1/collection_items",
                123,
                session,
                index,
            )
        assert len(result) == 5
        assert session.post.call_count == 1


# ---------------------------------------------------------------------------
# _fetch_collection deduplication
# ---------------------------------------------------------------------------


class TestFetchCollection:
    def test_deduplicates_items_across_collection_and_hidden(self) -> None:
        """Items appearing in both collection and hidden endpoints are returned once."""
        shared = _item(99, title="Album A")
        unique_hidden = _item(100, title="Album B")

        session = MagicMock()

        def post_side(url: str, **kw: Any) -> MagicMock:
            resp = MagicMock()
            resp.status_code = 200
            resp.raise_for_status = MagicMock()
            if "hidden_items" in url:
                resp.json.return_value = {
                    "items": [shared, unique_hidden],
                    "last_token": "",
                }
            else:
                resp.json.return_value = {"items": [shared], "last_token": ""}
            return resp

        session.post.side_effect = post_side
        index = _mock_index()
        result = _fetch_collection(12345, session, index)
        ids = [r["sale_item_id"] for r in result]
        assert ids.count(99) == 1
        assert 100 in ids

    def test_deduplicates_p_and_c_same_title(self) -> None:
        """When two items share (band_name, item_title), the p-typed entry wins."""
        p_item = _item(293211292, band="Derya Yıldırım", title="Dost 1 & 2")
        c_item = {
            **_item(626315711, band="Derya Yıldırım", title="Dost 1 & 2"),
            "sale_item_type": "c",
        }

        session = MagicMock()
        resp = MagicMock()
        resp.status_code = 200
        resp.raise_for_status = MagicMock()
        resp.json.return_value = {"items": [p_item, c_item], "last_token": ""}
        session.post.return_value = resp

        result = _fetch_collection(12345, session, MagicMock())
        ids = [r["sale_item_id"] for r in result]
        assert ids == [293211292]


# ---------------------------------------------------------------------------
# _download_item and _download_file
# ---------------------------------------------------------------------------


class TestDownloadItem:
    _CDN = "https://popplers5.bandcamp.com/download/album?enc=mp3-v0"
    _ITEM = {
        "sale_item_id": 42,
        "band_name": "Test Band",
        "item_title": "Test Album",
        "redownload_url": "https://bandcamp.com/download?sitem_id=42",
    }

    def _capture_download(self, tmp_path: Path, session: Any) -> list[tuple[str, Any]]:
        """Run _download_item with _download_file stubbed; return its (url, session) args."""
        watch_folder = tmp_path / "watch"
        watch_folder.mkdir()
        calls: list[tuple[str, Any]] = []

        with patch("kamp_daemon.bandcamp._get_cdn_url", return_value=self._CDN):
            with patch(
                "kamp_daemon.bandcamp._download_file",
                side_effect=lambda url, dest, sess, fmt, on_progress=None: (
                    calls.append((url, sess)) or dest.with_name(dest.name + ".zip")
                ),
            ):
                _download_item(self._ITEM, _bc_config(tmp_path), watch_folder, session)
        return calls

    def test_dev_mode_uses_authenticated_session(self, tmp_path: Path) -> None:
        """Dev mode passes the authenticated requests.Session to _download_file directly."""
        import requests as _req

        session = _req.Session()
        calls = self._capture_download(tmp_path, session)

        assert len(calls) == 1
        assert calls[0][0] == self._CDN
        assert calls[0][1] is session

    def test_proxy_mode_downloads_cdn_with_cookie_bearing_session(
        self, tmp_path: Path
    ) -> None:
        """KAMP-636: proxy mode downloads the CDN URL directly, with the cookies.

        popplers5 is not Cloudflare-protected, so ``requests`` handles the CDN
        leg fine — but cookieless it bounces to bandcamp.com and we save the
        challenge page.  The download session must carry the Bandcamp cookies.
        """
        import requests as _req

        from kamp_daemon.bandcamp import _ProxySession

        proxy = _ProxySession(_make_session_data())
        calls = self._capture_download(tmp_path, proxy)

        assert len(calls) == 1
        # No laundered bcbits URL — the popplers5 CDN URL is fetched as-is.
        assert calls[0][0] == self._CDN
        dl_session = calls[0][1]
        assert isinstance(dl_session, _req.Session)
        assert dl_session is not proxy
        assert dl_session.cookies.get("js_logged_in", domain=".bandcamp.com") == "1"

    def test_raises_when_no_redownload_url(self, tmp_path: Path) -> None:
        watch_folder = tmp_path / "watch"
        watch_folder.mkdir()
        item = {
            "sale_item_id": 42,
            "band_name": "Band",
            "item_title": "Album",
            "redownload_url": None,
        }
        with pytest.raises(BandcampAPIError, match="No redownload URL"):
            _download_item(item, _bc_config(tmp_path), watch_folder, MagicMock())

    def test_sanitises_unsafe_characters_in_filename(self, tmp_path: Path) -> None:
        watch_folder = tmp_path / "watch"
        watch_folder.mkdir()
        item = {
            "sale_item_id": 1,
            "band_name": 'Band/With:Slashes"',
            "item_title": "Album<>",
            "redownload_url": "https://bandcamp.com/download?sitem_id=1",
        }
        with patch(
            "kamp_daemon.bandcamp._get_cdn_url",
            return_value="https://cdn.example.com/f",
        ):
            with patch(
                "kamp_daemon.bandcamp._download_file",
                side_effect=lambda url, dest, sess, fmt, on_progress=None: dest.with_name(
                    dest.name + ".zip"
                ),
            ):
                path = _download_item(
                    item,
                    _bc_config(tmp_path),
                    watch_folder,
                    _make_requests_session(_make_session_data()),
                )
        assert "/" not in path.name
        assert ":" not in path.name


_ZIP_MAGIC = b"PK\x03\x04"
_FAKE_ZIP = _ZIP_MAGIC + b"\x00" * 20


class TestParseContentLength:
    """KAMP-436: only a positive, parseable Content-Length yields a total."""

    def test_valid_positive(self) -> None:
        assert _parse_content_length("1024") == 1024

    def test_none(self) -> None:
        assert _parse_content_length(None) is None

    def test_empty_string(self) -> None:
        assert _parse_content_length("") is None

    def test_unparseable(self) -> None:
        assert _parse_content_length("not-a-number") is None

    def test_zero_is_none(self) -> None:
        assert _parse_content_length("0") is None


class TestDownloadFile:
    def _make_resp(
        self,
        chunks: list[bytes],
        content_type: str = "application/zip",
        url: str = "",
    ) -> MagicMock:
        resp = MagicMock()
        resp.__enter__ = lambda s: s
        resp.__exit__ = MagicMock(return_value=False)
        resp.raise_for_status = MagicMock()
        resp.headers = {"Content-Type": content_type}
        resp.iter_content.return_value = chunks
        resp.url = url  # requests reports the post-redirect URL here
        return resp

    def test_writes_chunked_response_to_dest(self, tmp_path: Path) -> None:
        dest_base = tmp_path / "album"
        session = MagicMock()
        session.get.return_value = self._make_resp([_FAKE_ZIP])

        final = _download_file(
            "https://cdn.example.com/f.zip", dest_base, session, "mp3-v0"
        )

        assert final == tmp_path / "album.zip"
        assert final.read_bytes() == _FAKE_ZIP
        session.get.assert_called_once_with(
            "https://cdn.example.com/f.zip",
            stream=True,
            timeout=300,
            allow_redirects=True,
        )

    def test_renames_from_part_file(self, tmp_path: Path) -> None:
        """Download writes to .part first, then renames — no partial file visible."""
        dest_base = tmp_path / "album"
        session = MagicMock()
        session.get.return_value = self._make_resp([_FAKE_ZIP])

        _download_file("https://cdn.example.com/f.zip", dest_base, session, "mp3-v0")

        assert (tmp_path / "album.zip").exists()
        assert not (tmp_path / "album.part").exists()

    def test_single_track_saved_as_audio_file(self, tmp_path: Path) -> None:
        """A bare audio response (single-track purchase) is saved with an audio
        extension, not .zip (KAMP-526)."""
        dest_base = tmp_path / "Ohm Foam - Gush"
        session = MagicMock()
        session.get.return_value = self._make_resp(
            [b"ID3\x03\x00\x00\x00" + b"\x00" * 16], content_type="audio/mpeg"
        )

        final = _download_file(
            "https://cdn.example.com/track?enc=mp3-v0", dest_base, session, "mp3-v0"
        )

        assert final == tmp_path / "Ohm Foam - Gush.mp3"
        assert final.exists()
        assert not (tmp_path / "Ohm Foam - Gush.part").exists()

    def test_single_track_extension_from_format_when_content_type_generic(
        self, tmp_path: Path
    ) -> None:
        """When the audio Content-Type is unrecognised, the configured format
        drives the extension (KAMP-526)."""
        dest_base = tmp_path / "Artist - Song"
        session = MagicMock()
        session.get.return_value = self._make_resp(
            [b"fLaC\x00\x00\x00\x22"], content_type="application/octet-stream"
        )

        final = _download_file(
            "https://cdn.example.com/track?enc=flac", dest_base, session, "flac"
        )

        assert final == tmp_path / "Artist - Song.flac"

    def test_cleans_up_part_file_on_error(self, tmp_path: Path) -> None:
        """On download failure the .part file is removed."""
        dest_base = tmp_path / "album"
        resp = MagicMock()
        resp.__enter__ = lambda s: s
        resp.__exit__ = MagicMock(return_value=False)
        resp.headers = {}
        resp.raise_for_status.side_effect = RuntimeError("network error")
        session = MagicMock()
        session.get.return_value = resp

        with pytest.raises(RuntimeError):
            _download_file(
                "https://cdn.example.com/f.zip", dest_base, session, "mp3-v0"
            )

        assert not (tmp_path / "album.zip").exists()
        assert not (tmp_path / "album.part").exists()

    def test_raises_when_cdn_returns_neither_zip_nor_audio(
        self, tmp_path: Path
    ) -> None:
        """An HTML error page (neither ZIP nor audio) raises BandcampAPIError."""
        dest_base = tmp_path / "album"
        html_body = b"<html>Error: access denied</html>"
        session = MagicMock()
        session.get.return_value = self._make_resp(
            [html_body], content_type="text/html"
        )

        with pytest.raises(BandcampAPIError, match="neither a ZIP nor audio"):
            _download_file(
                "https://cdn.example.com/f.zip", dest_base, session, "mp3-v0"
            )

        assert not (tmp_path / "album.zip").exists()
        assert not (tmp_path / "album.part").exists()

    def test_error_names_the_host_that_actually_served_the_body(
        self, tmp_path: Path
    ) -> None:
        """KAMP-636: a CDN request bounced to bandcamp.com must say so.

        Reporting only the requested popplers5 URL hid the redirect and made a
        cookie problem look like a CDN fault.
        """
        dest_base = tmp_path / "album"
        cdn = "https://popplers5.bandcamp.com/download/album?enc=mp3-v0&id=1"
        session = MagicMock()
        session.get.return_value = self._make_resp(
            [b"<!DOCTYPE html><html>challenge</html>"],
            content_type="text/html; charset=utf-8",
            url="https://bandcamp.com/login",
        )

        with pytest.raises(
            BandcampAPIError, match="served by https://bandcamp.com/login"
        ):
            _download_file(cdn, dest_base, session, "mp3-v0")

    def test_error_omits_served_by_when_no_redirect(self, tmp_path: Path) -> None:
        """No redirect → no redundant 'served by' clause."""
        dest_base = tmp_path / "album"
        cdn = "https://popplers5.bandcamp.com/download/album?enc=mp3-v0&id=1"
        session = MagicMock()
        session.get.return_value = self._make_resp(
            [b"<html>nope</html>"], content_type="text/html", url=cdn
        )

        with pytest.raises(BandcampAPIError) as excinfo:
            _download_file(cdn, dest_base, session, "mp3-v0")

        assert "served by" not in str(excinfo.value)

    # -- byte-progress reporting (KAMP-436) ---------------------------------

    def _make_resp_with_length(
        self, chunks: list[bytes], total: int, content_type: str = "application/zip"
    ) -> MagicMock:
        resp = self._make_resp(chunks, content_type=content_type)
        resp.headers = {"Content-Type": content_type, "Content-Length": str(total)}
        return resp

    def test_reports_progress_when_content_length_present(self, tmp_path: Path) -> None:
        """With a Content-Length header, on_progress fires with non-decreasing
        (downloaded, total) byte pairs terminating at (total, total) (KAMP-436/566)."""
        from itertools import count

        dest_base = tmp_path / "album"
        chunks = [_ZIP_MAGIC + b"\x00" * 21] + [b"\x00" * 25] * 3  # 4 x 25 = 100 bytes
        total = sum(len(c) for c in chunks)
        session = MagicMock()
        session.get.return_value = self._make_resp_with_length(chunks, total)

        progress: list[tuple[int, int]] = []
        # Advance monotonic time past the throttle interval on every chunk so
        # each step is emitted, letting us assert the full progression.
        with patch(
            "kamp_daemon.bandcamp.time.monotonic", side_effect=count(1000.0, 1.0)
        ):
            _download_file(
                "https://cdn.example.com/f.zip",
                dest_base,
                session,
                "mp3-v0",
                on_progress=lambda dl, tot: progress.append((dl, tot)),
            )

        assert progress, "expected at least one progress callback"
        assert progress[-1] == (total, total)
        assert all(0 <= dl <= total and tot == total for dl, tot in progress)
        assert [dl for dl, _ in progress] == sorted(dl for dl, _ in progress)

    def test_no_progress_when_content_length_absent(self, tmp_path: Path) -> None:
        """Without Content-Length the total is unknowable, so on_progress is
        never called and the UI keeps its indeterminate pulse (KAMP-436)."""
        dest_base = tmp_path / "album"
        session = MagicMock()
        session.get.return_value = self._make_resp([_FAKE_ZIP])  # no Content-Length

        progress: list[tuple[int, int]] = []
        _download_file(
            "https://cdn.example.com/f.zip",
            dest_base,
            session,
            "mp3-v0",
            on_progress=lambda dl, tot: progress.append((dl, tot)),
        )

        assert progress == []

    def test_progress_throttled_but_final_always_emitted(self, tmp_path: Path) -> None:
        """Rapid chunks within the throttle window are coalesced, but a terminal
        (total, total) is always delivered (KAMP-436/566)."""
        dest_base = tmp_path / "album"
        chunks = [_ZIP_MAGIC + b"\x00" * 21] + [b"\x00" * 25] * 3
        total = sum(len(c) for c in chunks)
        session = MagicMock()
        session.get.return_value = self._make_resp_with_length(chunks, total)

        progress: list[tuple[int, int]] = []
        # Time never advances → every intermediate emit is throttled away.
        with patch("kamp_daemon.bandcamp.time.monotonic", side_effect=lambda: 1000.0):
            _download_file(
                "https://cdn.example.com/f.zip",
                dest_base,
                session,
                "mp3-v0",
                on_progress=lambda dl, tot: progress.append((dl, tot)),
            )

        assert progress == [(total, total)]


# ---------------------------------------------------------------------------
# status_callback in sync_new_purchases
# ---------------------------------------------------------------------------


class TestSyncStatusCallback:
    def test_status_callback_called_per_item(self, tmp_path: Path) -> None:
        watch_folder = tmp_path / "watch"
        config = _bc_config(tmp_path)
        items = [_item(1, "Band A", "Album A"), _item(2, "Band B", "Album B")]
        mock_session = _make_requests_mock(items)
        index = _mock_index()
        index.get_collection_state.return_value = {}

        statuses: list[str] = []

        def fake_download(
            item: dict[str, Any],
            bc_config: BandcampConfig,
            watch_dir: Path,
            session: Any,
        ) -> Path:
            watch_dir.mkdir(parents=True, exist_ok=True)
            p = watch_dir / f"{item['sale_item_id']}.zip"
            p.write_bytes(b"x")
            return p

        with (
            patch(
                "kamp_daemon.bandcamp._ensure_session",
                return_value=_make_session_data(),
            ),
            patch(
                "kamp_daemon.bandcamp._make_requests_session", return_value=mock_session
            ),
            patch("kamp_daemon.bandcamp._download_item", side_effect=fake_download),
        ):
            sync_new_purchases(
                config, watch_folder, index, status_callback=statuses.append
            )

        assert len(statuses) == 2
        assert any("Band A" in s for s in statuses)
        assert any("Band B" in s for s in statuses)


# ---------------------------------------------------------------------------
# _is_frozen / _ProxySession
# ---------------------------------------------------------------------------


class TestIsFrozen:
    def test_returns_false_in_normal_interpreter(self) -> None:
        from kamp_daemon.bandcamp import _is_frozen

        assert _is_frozen() is False

    def test_returns_true_when_sys_frozen_is_set(self) -> None:
        import sys

        from kamp_daemon.bandcamp import _is_frozen

        with patch.object(sys, "frozen", True, create=True):
            assert _is_frozen() is True


class TestMakeRequestsSessionFrozen:
    def test_returns_proxy_session_when_frozen(self, mocker: MockerFixture) -> None:
        import sys

        from kamp_daemon.bandcamp import _ProxySession, _make_requests_session

        # Pin platform to linux so we are isolating the frozen-only signal.
        mocker.patch("kamp_daemon.bandcamp.sys.platform", "linux")
        with patch.object(sys, "frozen", True, create=True):
            sess = _make_requests_session({"cookies": []})

        assert isinstance(sess, _ProxySession)

    def test_returns_requests_session_when_not_frozen(
        self, mocker: MockerFixture
    ) -> None:
        import requests

        from kamp_daemon.bandcamp import _make_requests_session

        # Pin platform to linux so this exercises the dev/non-Windows path.
        mocker.patch("kamp_daemon.bandcamp.sys.platform", "linux")
        sess = _make_requests_session({"cookies": []})
        assert isinstance(sess, requests.Session)


class TestMakeRequestsSessionWindowsDev:
    """KAMP-290: Windows dev must use the proxy too, not bare requests.

    The Python 3.11 .venv on Windows ships an OpenSSL whose JA3/JA4
    fingerprint Cloudflare flags for ``bandcamp.com``, returning an HTML
    anti-bot interstitial instead of the JSON API body.  We force the same
    Electron proxy path used in the bundled app so the request goes out
    with Chromium's TLS handshake.  Linux / macOS dev are unaffected.
    """

    def test_windows_dev_returns_proxy_session(self, mocker: MockerFixture) -> None:
        from kamp_daemon.bandcamp import _ProxySession, _make_requests_session

        # sys.frozen is False (the default for an interpreter); we are only
        # toggling sys.platform here.  This is the dev-mode signal.
        mocker.patch("kamp_daemon.bandcamp.sys.platform", "win32")

        sess = _make_requests_session(_make_session_data())
        assert isinstance(sess, _ProxySession)

    def test_macos_dev_returns_direct_session(self, mocker: MockerFixture) -> None:
        import requests

        from kamp_daemon.bandcamp import _make_requests_session

        mocker.patch("kamp_daemon.bandcamp.sys.platform", "darwin")
        sess = _make_requests_session(_make_session_data())
        assert isinstance(sess, requests.Session)

    def test_linux_dev_returns_direct_session(self, mocker: MockerFixture) -> None:
        import requests

        from kamp_daemon.bandcamp import _make_requests_session

        mocker.patch("kamp_daemon.bandcamp.sys.platform", "linux")
        sess = _make_requests_session(_make_session_data())
        assert isinstance(sess, requests.Session)


class TestProxySession:
    """Unit tests for _ProxySession — mock the proxy-fetch HTTP endpoint."""

    def _make_proxy_response(
        self, status: int, body: str, content_type: str = "application/json"
    ) -> MagicMock:
        """Build a mock for the requests.post() call inside _ProxySession._fetch."""
        m = MagicMock()
        m.raise_for_status.return_value = None
        m.json.return_value = {
            "status": status,
            "body": body,
            "content_type": content_type,
        }
        return m

    def test_get_calls_proxy_fetch_endpoint(self) -> None:
        from kamp_daemon.bandcamp import _PROXY_FETCH_URL, _ProxySession

        sess = _ProxySession()
        mock_post = self._make_proxy_response(200, '{"fan_id": 7}')

        with patch(
            "kamp_daemon.bandcamp._requests.post", return_value=mock_post
        ) as patched:
            resp = sess.get(
                "https://bandcamp.com/api/fan/2/collection_summary", timeout=20
            )

        patched.assert_called_once()
        call_kwargs = patched.call_args
        assert call_kwargs[0][0] == _PROXY_FETCH_URL
        payload = call_kwargs[1]["json"]
        assert payload["url"] == "https://bandcamp.com/api/fan/2/collection_summary"
        assert payload["method"] == "GET"
        assert payload["body"] is None

        assert resp.status_code == 200
        assert resp.json() == {"fan_id": 7}
        assert resp.ok is True

    def test_post_sends_json_body(self) -> None:
        from kamp_daemon.bandcamp import _ProxySession

        sess = _ProxySession()
        mock_post = self._make_proxy_response(200, '{"items": []}')

        with patch(
            "kamp_daemon.bandcamp._requests.post", return_value=mock_post
        ) as patched:
            sess.post(
                "https://bandcamp.com/api/fancollection/1/collection_items",
                json={"fan_id": 99, "count": 20},
                timeout=30,
            )

        payload = patched.call_args[1]["json"]
        assert payload["method"] == "POST"
        assert '"fan_id": 99' in payload["body"]
        assert payload["headers"]["Content-Type"] == "application/json"

    def test_post_sends_form_encoded_body(self) -> None:
        """A form body reaches the relay urlencoded, with the matching content type.

        Bandcamp's ``collect_item_cb`` accepts only form encoding — the identical
        call with a JSON body answers HTTP 200 carrying an ``InsistError``. Before
        KAMP-653 a ``data=`` kwarg fell into ``**_kwargs`` and vanished, so the
        request went out with an empty body and the wishlist write was dead in
        every packaged build.
        """
        from kamp_daemon.bandcamp import _ProxySession

        sess = _ProxySession()
        mock_post = self._make_proxy_response(200, '{"ok":true}')

        with patch(
            "kamp_daemon.bandcamp._requests.post", return_value=mock_post
        ) as patched:
            sess.post(
                "https://bandcamp.com/collect_item_cb",
                data={"fan_id": 7, "item_id": 42, "crumb": "|collect|1|abc="},
                timeout=30,
            )

        payload = patched.call_args[1]["json"]
        assert payload["method"] == "POST"
        assert payload["headers"]["Content-Type"] == "application/x-www-form-urlencoded"
        # Percent-encoded, not JSON: the pipes and '=' in a crumb must survive.
        assert payload["body"] == "fan_id=7&item_id=42&crumb=%7Ccollect%7C1%7Cabc%3D"

    def test_form_body_does_not_clobber_a_caller_supplied_content_type(self) -> None:
        """``headers=`` is applied before the body branch, so the branch must defer.

        Only matters because the same dict is built in one pass; a caller that
        knows better should keep its own content type.
        """
        from kamp_daemon.bandcamp import _ProxySession

        sess = _ProxySession()
        mock_post = self._make_proxy_response(200, "{}")

        with patch(
            "kamp_daemon.bandcamp._requests.post", return_value=mock_post
        ) as patched:
            sess.post(
                "https://bandcamp.com/collect_item_cb",
                data={"a": "b"},
                headers={"Content-Type": "text/plain"},
            )

        assert patched.call_args[1]["json"]["headers"]["Content-Type"] == "text/plain"

    def test_json_still_wins_when_both_are_given(self) -> None:
        """Not a shape any caller should use, but it must not send both bodies."""
        from kamp_daemon.bandcamp import _ProxySession

        sess = _ProxySession()
        mock_post = self._make_proxy_response(200, "{}")

        with patch(
            "kamp_daemon.bandcamp._requests.post", return_value=mock_post
        ) as patched:
            sess.post("https://bandcamp.com/x", json={"a": 1}, data={"b": 2})

        payload = patched.call_args[1]["json"]
        assert payload["headers"]["Content-Type"] == "application/json"
        assert payload["body"] == '{"a": 1}'

    def test_raise_for_status_on_error_response(self) -> None:
        import requests

        from kamp_daemon.bandcamp import _ProxySession

        sess = _ProxySession()
        mock_post = self._make_proxy_response(403, "Forbidden", "text/html")

        with patch("kamp_daemon.bandcamp._requests.post", return_value=mock_post):
            resp = sess.get("https://bandcamp.com/something")

        assert resp.ok is False
        with pytest.raises(requests.HTTPError):
            resp.raise_for_status()

    def test_user_agent_header_is_forwarded(self) -> None:
        from kamp_daemon.bandcamp import _UA, _ProxySession

        sess = _ProxySession()
        mock_post = self._make_proxy_response(200, "{}")

        with patch(
            "kamp_daemon.bandcamp._requests.post", return_value=mock_post
        ) as patched:
            sess.get("https://bandcamp.com/u/")

        payload = patched.call_args[1]["json"]
        assert payload["headers"]["User-Agent"] == _UA

    def test_includes_auth_token_header(self, tmp_path: Path) -> None:
        from kamp_daemon.bandcamp import _ProxySession

        token_file = tmp_path / ".token"
        token_file.write_text("mysecret")

        sess = _ProxySession()
        mock_post = self._make_proxy_response(200, "{}")

        with (
            patch(
                "kamp_daemon.bandcamp._requests.post", return_value=mock_post
            ) as patched,
            patch("kamp_daemon.bandcamp.token_path", return_value=token_file),
        ):
            sess.get("https://bandcamp.com/api/test")

        assert patched.call_args[1]["headers"] == {"X-Kamp-Token": "mysecret"}

    def test_no_auth_header_when_token_missing(self, tmp_path: Path) -> None:
        from kamp_daemon.bandcamp import _ProxySession

        missing = tmp_path / ".token"  # does not exist

        sess = _ProxySession()
        mock_post = self._make_proxy_response(200, "{}")

        with (
            patch(
                "kamp_daemon.bandcamp._requests.post", return_value=mock_post
            ) as patched,
            patch("kamp_daemon.bandcamp.token_path", return_value=missing),
        ):
            sess.get("https://bandcamp.com/api/test")

        assert patched.call_args[1]["headers"] is None


# ---------------------------------------------------------------------------
# _cdn_download_session
# ---------------------------------------------------------------------------


class TestCdnDownloadSession:
    """KAMP-636: the CDN leg always downloads with cookies, never through the proxy."""

    def test_returns_the_dev_session_unchanged(self) -> None:
        import requests

        session = requests.Session()
        assert _cdn_download_session(session) is session

    def test_proxy_session_yields_cookie_bearing_plain_session(self) -> None:
        import requests

        from kamp_daemon.bandcamp import _ProxySession

        result = _cdn_download_session(_ProxySession(_make_session_data()))

        assert isinstance(result, requests.Session)
        assert result.cookies.get("js_logged_in", domain=".bandcamp.com") == "1"

    def test_proxy_session_without_session_data(self) -> None:
        """A cookie-less _ProxySession still yields a usable (empty) session."""
        from kamp_daemon.bandcamp import _ProxySession

        result = _cdn_download_session(_ProxySession())

        assert len(list(result.cookies)) == 0


# ---------------------------------------------------------------------------
# fetch_stream_url
# ---------------------------------------------------------------------------


def _album_page_html(tracks: list[dict], item_type: str | None = None) -> str:
    """Build fake Bandcamp album page HTML with data-tralbum attribute.

    Pass ``item_type='track'`` to model a standalone single-track page, whose
    lone ``trackinfo`` entry carries ``track_num=None``.
    """
    import html as html_lib
    import json

    tralbum: dict[str, Any] = {"trackinfo": tracks}
    if item_type is not None:
        tralbum["item_type"] = item_type
    encoded = html_lib.escape(json.dumps(tralbum))
    return f'<html><body><div data-tralbum="{encoded}"></div></body></html>'


class TestFetchStreamUrl:
    _album_url = "https://artist.bandcamp.com/album/my-album"

    def test_returns_stream_url_for_track(self) -> None:
        track_data = [
            {"track_num": 1, "file": {"mp3-128": "https://cdn.example.com/1.mp3"}},
            {"track_num": 2, "file": {"mp3-128": "https://cdn.example.com/2.mp3"}},
        ]
        html = _album_page_html(track_data)
        sess = MagicMock()
        sess.get.return_value = MagicMock(status_code=200, text=html)
        sess.get.return_value.raise_for_status = MagicMock()

        url, expires_at = fetch_stream_url(self._album_url, 2, sess)

        assert url == "https://cdn.example.com/2.mp3"
        import time

        assert expires_at > time.time() + 86000

    def test_falls_back_to_mp3_v0(self) -> None:
        track_data = [
            {"track_num": 1, "file": {"mp3-v0": "https://cdn.example.com/v0.mp3"}},
        ]
        html = _album_page_html(track_data)
        sess = MagicMock()
        sess.get.return_value = MagicMock(status_code=200, text=html)
        sess.get.return_value.raise_for_status = MagicMock()

        url, _ = fetch_stream_url(self._album_url, 1, sess)

        assert url == "https://cdn.example.com/v0.mp3"

    def test_prefers_mp3_v0_when_both_available(self) -> None:
        track_data = [
            {
                "track_num": 1,
                "file": {
                    "mp3-128": "https://cdn.example.com/128.mp3",
                    "mp3-v0": "https://cdn.example.com/v0.mp3",
                },
            },
        ]
        html = _album_page_html(track_data)
        sess = MagicMock()
        sess.get.return_value = MagicMock(status_code=200, text=html)
        sess.get.return_value.raise_for_status = MagicMock()

        url, _ = fetch_stream_url(self._album_url, 1, sess)

        assert url == "https://cdn.example.com/v0.mp3"

    def test_raises_when_no_data_tralbum(self) -> None:
        sess = MagicMock()
        sess.get.return_value = MagicMock(
            status_code=200, text="<html>no data here</html>"
        )
        sess.get.return_value.raise_for_status = MagicMock()

        with pytest.raises(BandcampAPIError, match="no data-tralbum"):
            fetch_stream_url(self._album_url, 1, sess)

    def test_raises_when_track_not_found(self) -> None:
        track_data = [
            {"track_num": 1, "file": {"mp3-128": "https://cdn.example.com/1.mp3"}}
        ]
        html = _album_page_html(track_data)
        sess = MagicMock()
        sess.get.return_value = MagicMock(status_code=200, text=html)
        sess.get.return_value.raise_for_status = MagicMock()

        with pytest.raises(BandcampAPIError, match="track_num=99 not found"):
            fetch_stream_url(self._album_url, 99, sess)

    def test_resolves_single_track_page_with_null_track_num(self) -> None:
        """A standalone /track/ page's lone entry has track_num=None; playing the
        track (indexed as number 1) must still resolve its CDN URL (KAMP-526)."""
        track_data = [
            {"track_num": None, "file": {"mp3-v0": "https://cdn.example.com/gush.mp3"}}
        ]
        html = _album_page_html(track_data, item_type="track")
        sess = MagicMock()
        sess.get.return_value = MagicMock(status_code=200, text=html)
        sess.get.return_value.raise_for_status = MagicMock()

        url, _ = fetch_stream_url("https://ohmfoam.bandcamp.com/track/gush", 1, sess)

        assert url == "https://cdn.example.com/gush.mp3"

    def test_uses_ts_plus_24h_as_expires_at(self) -> None:
        """ts= is the URL creation time; expiry is ts + 86400 (Bandcamp's ~24h window)."""
        creation_ts = int(time.time())
        stream_url = f"https://t4.bcbits.com/stream/abc/mp3-v0/123?p=1&ts={creation_ts}&token={creation_ts}_abc"
        track_data = [
            {"track_num": 1, "file": {"mp3-v0": stream_url}},
        ]
        html = _album_page_html(track_data)
        sess = MagicMock()
        sess.get.return_value = MagicMock(status_code=200, text=html)
        sess.get.return_value.raise_for_status = MagicMock()

        _, expires_at = fetch_stream_url(self._album_url, 1, sess)

        assert expires_at == creation_ts + 86400

    def test_falls_back_to_24h_when_ts_param_absent(self) -> None:
        """URLs without a ts= param default to +24h expiry."""
        track_data = [
            {"track_num": 1, "file": {"mp3-v0": "https://cdn.example.com/1.mp3"}},
        ]
        html = _album_page_html(track_data)
        sess = MagicMock()
        sess.get.return_value = MagicMock(status_code=200, text=html)
        sess.get.return_value.raise_for_status = MagicMock()

        _, expires_at = fetch_stream_url(self._album_url, 1, sess)

        assert expires_at > time.time() + 86000


class TestMarkCollectionSyncedStoresAlbumUrl:
    """mark_collection_synced now passes album_url and tralbum_id from the API response."""

    def test_mark_collection_synced_stores_album_url(self, tmp_path: Path) -> None:
        config = _bc_config(tmp_path)
        items = [
            _item(
                1,
                "Artist",
                "Album",
                item_url="https://artist.bandcamp.com/album/album",
                tralbum_id=100,
            )
        ]
        mock_session = _make_requests_mock(items)
        index = _mock_index()
        index.get_collection_state.return_value = {}

        with (
            patch(
                "kamp_daemon.bandcamp._ensure_session",
                return_value=_make_session_data(),
            ),
            patch(
                "kamp_daemon.bandcamp._make_requests_session", return_value=mock_session
            ),
        ):
            mark_collection_synced(config, index)

        call_kwargs = index.upsert_collection_item.call_args[1]
        assert call_kwargs["album_url"] == "https://artist.bandcamp.com/album/album"


# ---------------------------------------------------------------------------
# _parse_purchased
# ---------------------------------------------------------------------------


class TestParsePurchased:
    def test_parses_gmt_string(self) -> None:
        from kamp_daemon.bandcamp import _parse_purchased

        ts = _parse_purchased("01 Jan 2024 00:00:00 GMT")
        assert ts is not None
        assert abs(ts - 1704067200.0) < 2  # 2024-01-01 UTC

    def test_returns_none_for_none(self) -> None:
        from kamp_daemon.bandcamp import _parse_purchased

        assert _parse_purchased(None) is None

    def test_returns_none_for_garbage(self) -> None:
        from kamp_daemon.bandcamp import _parse_purchased

        assert _parse_purchased("not a date") is None


# ---------------------------------------------------------------------------
# mark_collection_synced — added_at suppression
# ---------------------------------------------------------------------------


class TestMarkCollectionSyncedAddedAt:
    """mark_collection_synced must pass added_at=0 so items never appear as new arrivals."""

    def test_passes_added_at_zero(self, tmp_path: Path) -> None:
        config = _bc_config(tmp_path)
        items = [_item(1, purchased="01 Jan 2024 00:00:00 GMT")]
        mock_session = _make_requests_mock(items)
        index = _mock_index()
        index.get_collection_state.return_value = {}

        with (
            patch(
                "kamp_daemon.bandcamp._ensure_session",
                return_value=_make_session_data(),
            ),
            patch(
                "kamp_daemon.bandcamp._make_requests_session", return_value=mock_session
            ),
        ):
            mark_collection_synced(config, index)

        call_kwargs = index.upsert_collection_item.call_args[1]
        assert call_kwargs["added_at"] == 0


class TestMarkCollectionSyncedPreservesExistingRows:
    """mark_collection_synced must never damage a row it did not create (KAMP-737).

    A dev build invoked this against a production DB and flattened 833 rows:
    every mode became 'local', every added_at became 0, and every
    num_streamable_tracks watermark became 0 — because upsert_collection_item
    assigns mode and num_streamable_tracks unconditionally and floors added_at
    through MIN(). The streaming sync then skips mode='local' rows
    (bandcamp.py), so a pre-order flattened this way can never recover.

    The invariant lives in this function rather than at its call site because
    mark_synced is public extension API (kamp_daemon/ext/abc.py) — it cannot
    trust its caller.

    These assert on kwargs, not call_count: the pre-existing
    `call_count == 2` assertion is exactly what let this ship.
    """

    def _run(self, tmp_path: Path, items: list[dict[str, Any]], state: dict[str, str]):
        config = _bc_config(tmp_path)
        mock_session = _make_requests_mock(items)
        index = _mock_index()
        index.get_collection_state.return_value = state

        with (
            patch(
                "kamp_daemon.bandcamp._ensure_session",
                return_value=_make_session_data(),
            ),
            patch(
                "kamp_daemon.bandcamp._make_requests_session", return_value=mock_session
            ),
        ):
            mark_collection_synced(config, index)

        return {str(c[0][0]): c[1] for c in index.upsert_collection_item.call_args_list}

    def test_existing_rows_keep_their_mode(self, tmp_path: Path) -> None:
        """A row already recorded keeps whatever mode it had."""
        calls = self._run(
            tmp_path,
            [_item(1), _item(2), _item(3)],
            {"1": "preorder", "2": "remote", "3": "local"},
        )

        assert calls["1"]["mode"] == "preorder"
        assert calls["2"]["mode"] == "remote"
        assert calls["3"]["mode"] == "local"

    def test_existing_rows_do_not_have_added_at_floored(self, tmp_path: Path) -> None:
        """added_at=None leaves the stored value alone.

        upsert_collection_item merges with MIN(added_at, COALESCE(excluded, added_at)),
        so None is a no-op while 0 is permanent.
        """
        calls = self._run(tmp_path, [_item(1)], {"1": "local"})

        assert calls["1"]["added_at"] is None

    def test_new_rows_still_get_added_at_zero(self, tmp_path: Path) -> None:
        """0 stays the deliberate "you already owned this at first run" marker.

        Discovery Crate purchase attribution keys on added_at == 0 exactly
        (see kamp_core/library.py and test_discovery.py), so new rows must
        keep it.
        """
        calls = self._run(tmp_path, [_item(1)], {})

        assert calls["1"]["added_at"] == 0
        assert calls["1"]["mode"] == "local"

    def test_existing_rows_keep_their_watermark(self, tmp_path: Path) -> None:
        """An existing row's num_streamable_tracks is left alone.

        It is the KAMP-544 watermark that sync_new_purchases compares with
        `api_streamable <= stored_streamable` to decide whether a pre-order
        gained tracks. Raising it here — without downloading anything — would
        mask a genuine incremental release and the pre-order would never
        re-download. Zeroing it causes the opposite: a re-download every sync.
        None leaves it untouched.
        """
        calls = self._run(
            tmp_path,
            [_preorder_item(1, num_streamable_tracks=4)],
            {"1": "preorder"},
        )

        assert calls["1"]["num_streamable_tracks"] is None

    def test_a_new_preorder_is_not_recorded_as_owned(self, tmp_path: Path) -> None:
        """An unreleased pre-order cannot have been "already downloaded"."""
        calls = self._run(tmp_path, [_preorder_item(1, num_streamable_tracks=3)], {})

        assert calls["1"]["mode"] == "preorder"
        assert calls["1"]["num_streamable_tracks"] == 3

    def test_added_at_survives_against_a_real_index(self, tmp_path: Path) -> None:
        """End-to-end against LibraryIndex, not a MagicMock.

        Every other test in this area mocks the index, which is precisely why
        the MIN(added_at, ...) interaction was never exercised and the bug
        shipped. This one writes and reads the real column.
        """
        from kamp_core.library import LibraryIndex

        index = LibraryIndex(tmp_path / "library.db")
        index.upsert_collection_item(
            "1", mode="preorder", added_at=12345.0, num_streamable_tracks=7
        )

        config = _bc_config(tmp_path)
        mock_session = _make_requests_mock([_item(1)])
        with (
            patch(
                "kamp_daemon.bandcamp._ensure_session",
                return_value=_make_session_data(),
            ),
            patch(
                "kamp_daemon.bandcamp._make_requests_session", return_value=mock_session
            ),
        ):
            mark_collection_synced(config, index)

        row = index._conn.execute(
            "SELECT mode, added_at, num_streamable_tracks"
            " FROM bandcamp_collection WHERE sale_item_id = '1'"
        ).fetchone()
        index.close()

        assert row["added_at"] == 12345.0
        assert row["mode"] == "preorder"
        assert row["num_streamable_tracks"] == 7

    def test_marking_a_preorder_synced_does_not_then_download_it(
        self, tmp_path: Path
    ) -> None:
        """mark-synced then sync must not download the pre-order it just recorded.

        Both halves run against a real LibraryIndex so the watermark actually
        round-trips through the column and the real
        get_collection_streamable_counts() -- which filters mode='preorder' --
        does the comparing. With the watermark left at 0, sync_new_purchases'
        `api_streamable <= stored_streamable` is false and the inline
        pre-order download fires, inverting this function's own promise that
        "future sync runs will only download new purchases".
        """
        from kamp_core.library import LibraryIndex

        index = LibraryIndex(tmp_path / "library.db")
        items = [_preorder_item(1, num_streamable_tracks=2)]
        config = _bc_config(tmp_path)

        with (
            patch(
                "kamp_daemon.bandcamp._ensure_session",
                return_value=_make_session_data(),
            ),
            patch(
                "kamp_daemon.bandcamp._make_requests_session",
                return_value=_make_requests_mock(items),
            ),
        ):
            mark_collection_synced(config, index)

        mock_dl = MagicMock(return_value=tmp_path / "1.zip")
        with (
            patch(
                "kamp_daemon.bandcamp._ensure_session",
                return_value=_make_session_data(),
            ),
            patch(
                "kamp_daemon.bandcamp._make_requests_session",
                return_value=_make_requests_mock(items),
            ),
            patch("kamp_daemon.bandcamp._download_item", mock_dl),
        ):
            sync_new_purchases(config, tmp_path / "watch", index)

        index.close()

        mock_dl.assert_not_called()


# ---------------------------------------------------------------------------
# fetch_album_art_bytes
# ---------------------------------------------------------------------------


def _tralbum_html(art_id: int) -> str:
    payload = html_lib.escape(json.dumps({"id": 99, "art_id": art_id, "tracks": []}))
    return f'<html><div data-tralbum="{payload}"></div></html>'


class TestFetchAlbumArtBytes:
    """fetch_album_art_bytes downloads and returns raw JPEG art bytes."""

    _SESSION_DATA: dict[str, Any] = {"cookies": []}

    def test_returns_jpeg_on_success(self) -> None:
        jpeg = b"\xff\xd8\xff\xe0" + b"\x00" * 20
        album_page = MagicMock()
        album_page.raise_for_status = MagicMock()
        album_page.text = _tralbum_html(art_id=42424242)

        cdn_resp = MagicMock()
        cdn_resp.raise_for_status = MagicMock()
        cdn_resp.content = jpeg

        with (
            patch(
                "kamp_daemon.bandcamp._make_requests_session"
            ) as mock_session_builder,
            patch("kamp_daemon.bandcamp._requests.get", return_value=cdn_resp),
        ):
            mock_session = MagicMock()
            mock_session.get.return_value = album_page
            mock_session_builder.return_value = mock_session

            result = fetch_album_art_bytes(
                "https://artist.bandcamp.com/album/foo", self._SESSION_DATA
            )

        assert result == jpeg
        mock_session.get.assert_called_once_with(
            "https://artist.bandcamp.com/album/foo", timeout=30
        )

    def test_returns_none_on_missing_data_tralbum(self) -> None:
        page = MagicMock()
        page.raise_for_status = MagicMock()
        page.text = "<html>no tralbum here</html>"

        with patch("kamp_daemon.bandcamp._make_requests_session") as mock_sb:
            mock_sess = MagicMock()
            mock_sess.get.return_value = page
            mock_sb.return_value = mock_sess

            result = fetch_album_art_bytes(
                "https://artist.bandcamp.com/album/foo", self._SESSION_DATA
            )

        assert result is None

    def test_returns_none_on_missing_art_id(self) -> None:
        payload = html_lib.escape(json.dumps({"id": 99, "tracks": []}))
        html = f'<html><div data-tralbum="{payload}"></div></html>'
        page = MagicMock()
        page.raise_for_status = MagicMock()
        page.text = html

        with patch("kamp_daemon.bandcamp._make_requests_session") as mock_sb:
            mock_sess = MagicMock()
            mock_sess.get.return_value = page
            mock_sb.return_value = mock_sess

            result = fetch_album_art_bytes(
                "https://artist.bandcamp.com/album/foo", self._SESSION_DATA
            )

        assert result is None

    def test_returns_none_on_http_error(self) -> None:
        import requests as _req

        with patch("kamp_daemon.bandcamp._make_requests_session") as mock_sb:
            mock_sess = MagicMock()
            mock_sess.get.side_effect = _req.HTTPError("500 Server Error")
            mock_sb.return_value = mock_sess

            result = fetch_album_art_bytes(
                "https://artist.bandcamp.com/album/foo", self._SESSION_DATA
            )

        assert result is None

    def test_cdn_url_uses_art_id_from_tralbum(self) -> None:
        jpeg = b"\xff\xd8\xff"
        page = MagicMock()
        page.raise_for_status = MagicMock()
        page.text = _tralbum_html(art_id=777888999)

        cdn_resp = MagicMock()
        cdn_resp.raise_for_status = MagicMock()
        cdn_resp.content = jpeg

        with (
            patch("kamp_daemon.bandcamp._make_requests_session") as mock_sb,
            patch(
                "kamp_daemon.bandcamp._requests.get", return_value=cdn_resp
            ) as mock_get,
        ):
            mock_sess = MagicMock()
            mock_sess.get.return_value = page
            mock_sb.return_value = mock_sess

            result = fetch_album_art_bytes(
                "https://artist.bandcamp.com/album/foo", self._SESSION_DATA
            )

        assert result == jpeg
        # Verify CDN URL is constructed from art_id (not tralbum id=99).
        mock_get.assert_called_once_with(
            "https://f4.bcbits.com/img/a777888999_0.jpg", timeout=30
        )


# ---------------------------------------------------------------------------
# refresh_stream_url
# ---------------------------------------------------------------------------


class TestRefreshStreamUrl:
    _album_url = "https://artist.bandcamp.com/album/my-album"
    _session_data: dict = {"cookies": []}

    def test_returns_tuple_on_success(self) -> None:
        """Returns (url, expires_at) when fetch_stream_url succeeds."""
        expected = ("https://cdn.bcbits.com/stream/track.mp3", 9999999.0)
        with (
            patch("kamp_daemon.bandcamp._make_requests_session"),
            patch(
                "kamp_daemon.bandcamp.fetch_stream_url", return_value=expected
            ) as mock_fetch,
        ):
            result = refresh_stream_url(self._album_url, 3, self._session_data)

        assert result == expected
        mock_fetch.assert_called_once()

    def test_returns_none_on_exception(self) -> None:
        """Returns None (never raises) when fetch_stream_url raises."""
        with (
            patch("kamp_daemon.bandcamp._make_requests_session"),
            patch(
                "kamp_daemon.bandcamp.fetch_stream_url",
                side_effect=BandcampAPIError("not found"),
            ),
        ):
            result = refresh_stream_url(self._album_url, 99, self._session_data)

        assert result is None


class TestUnfetchablePrivateRelease:
    """A private release whose album page 404s must still reach the library (KAMP-738).

    A release gifted to pre-order buyers is in the collection, but its public
    item_url 404s even for the fan who owns it, so fetch_album_tracks raises
    and the stream sync's catch-all skips the album. The result is a
    bandcamp_collection row with no albums row, no tracks and no UI presence:
    the user owns music kamp will not admit exists. There is no route to the
    track list short of downloading (the album page 404s, mobile
    tralbum_details returns tracks: [], and the download page carries only a
    track_count), so the album cannot be made playable — but it can be made
    visible, with the existing "Download this album" action.

    Real LibraryIndex throughout: every defect this guards against is at the
    SQL layer, and the MagicMock-based tests elsewhere in this file cannot see
    any of them.
    """

    def _sync(self, tmp_path: Path, index: Any, items: list[dict[str, Any]]) -> Any:
        with (
            patch(
                "kamp_daemon.bandcamp._ensure_session",
                return_value=_make_session_data(),
            ),
            patch(
                "kamp_daemon.bandcamp._make_requests_session",
                return_value=_make_requests_mock(items),
            ),
            patch(
                "kamp_daemon.bandcamp.fetch_album_tracks",
                side_effect=BandcampAPIError("404 Client Error for album page"),
            ),
        ):
            return sync_collection_stream(
                _bc_config(tmp_path),
                tmp_path / "watch",
                index,
                sleep=lambda _seconds: None,
            )

    def _album_row(self, index: Any, sale_item_id: str) -> Any:
        return index._conn.execute(
            "SELECT id, album_artist, album, source, sale_item_id"
            " FROM albums WHERE sale_item_id = ?",
            (sale_item_id,),
        ).fetchone()

    def test_a_wishlisted_purchase_syncs_onto_its_wishlist_tracks(
        self, tmp_path: Path
    ) -> None:
        """KAMP-812 through the real sync: the wishlist tracks the user played
        become the owned album's tracks, with the same ids, over two syncs."""
        from kamp_core.library import LibraryIndex, Track

        index = LibraryIndex(tmp_path / "lib.db")
        wish_ids = index.materialize_wishlist_tracks(
            {"tralbum_id": "88", "tralbum_type": "a", "item_title": "The Record"},
            [
                {"position": p, "track_num": p, "title": f"W{p}", "status": "playable"}
                for p in (1, 2)
            ],
        )

        def owned(*_a: Any, **_k: Any) -> list[Any]:
            return [
                Track(
                    file_path=Path(f"bandcamp://9088/{n}"),
                    title=f"Owned {n}",
                    artist="The Band",
                    album_artist="The Band",
                    album="The Record",
                    release_date="2024",
                    track_number=n,
                    disc_number=1,
                    ext="mp3",
                    embedded_art=False,
                    mb_release_id="",
                    mb_recording_id="",
                    source="bandcamp",
                    is_available=True,
                )
                for n in (1, 2)
            ]

        items = [_item(9088, "The Band", "The Record", tralbum_id=88)]
        for _sync in range(2):
            with (
                patch(
                    "kamp_daemon.bandcamp._ensure_session",
                    return_value=_make_session_data(),
                ),
                patch(
                    "kamp_daemon.bandcamp._make_requests_session",
                    return_value=_make_requests_mock(items),
                ),
                patch("kamp_daemon.bandcamp.fetch_album_tracks", side_effect=owned),
            ):
                sync_collection_stream(
                    _bc_config(tmp_path),
                    tmp_path / "watch",
                    index,
                    sleep=lambda _seconds: None,
                )
        ids = [r[0] for r in index._conn.execute("SELECT id FROM tracks ORDER BY id")]
        album = self._album_row(index, "9088")
        index.close()
        assert ids == wish_ids
        assert album is not None

    def test_unfetchable_album_still_gets_an_albums_row(self, tmp_path: Path) -> None:
        from kamp_core.library import LibraryIndex

        index = LibraryIndex(tmp_path / "lib.db")
        self._sync(tmp_path, index, [_item(1, "Caroline Rose", "demos")])

        row = self._album_row(index, "1")
        index.close()

        assert row is not None, "a collection item we cannot fetch is still owned music"
        assert row["album_artist"] == "Caroline Rose"
        assert row["album"] == "demos"

    def test_stub_is_bandcamp_sourced(self, tmp_path: Path) -> None:
        """source drives has_art and which context menu renders.

        The column defaults to 'local'. A defaulted stub would be shown with
        has_art=0 (so the art element is never rendered at all) and the local
        context menu — "Reveal in Finder" on an album with no files.
        """
        from kamp_core.library import LibraryIndex

        index = LibraryIndex(tmp_path / "lib.db")
        self._sync(tmp_path, index, [_item(1, "Caroline Rose", "demos")])

        row = self._album_row(index, "1")
        index.close()

        assert row["source"] == "bandcamp"

    def test_stub_carries_sale_item_id_so_the_prune_spares_it(
        self, tmp_path: Path
    ) -> None:
        """prune_empty_albums guards on `sale_item_id IS NULL`.

        Without the id the next scan that removes any track anywhere deletes
        the stub, and the bug comes back silently.
        """
        from kamp_core.library import LibraryIndex

        index = LibraryIndex(tmp_path / "lib.db")
        self._sync(tmp_path, index, [_item(1, "Caroline Rose", "demos")])

        assert index.prune_empty_albums() == 0
        row = self._album_row(index, "1")
        index.close()

        assert row is not None
        assert row["sale_item_id"] == "1"

    def test_creating_a_stub_notifies_the_ui(self, tmp_path: Path) -> None:
        """A new stub must reach the running UI, not just the database.

        batch_indexed_callback is what broadcasts "library changed" (it feeds
        on_tracks_indexed -> notify_library_changed), and it lived inside
        `if tracks:`. A stub creates no tracks, so the album appeared in the DB
        and the open app never refetched: synced, present on disk, invisible
        until a restart. That is indistinguishable from the bug this ticket
        fixes, which is how it got missed.
        """
        from kamp_core.library import LibraryIndex

        index = LibraryIndex(tmp_path / "lib.db")
        notified: list[bool] = []

        with (
            patch(
                "kamp_daemon.bandcamp._ensure_session",
                return_value=_make_session_data(),
            ),
            patch(
                "kamp_daemon.bandcamp._make_requests_session",
                return_value=_make_requests_mock([_item(1, "Caroline Rose", "demos")]),
            ),
            patch(
                "kamp_daemon.bandcamp.fetch_album_tracks",
                side_effect=BandcampAPIError("404 Client Error for album page"),
            ),
        ):
            sync_collection_stream(
                _bc_config(tmp_path),
                tmp_path / "watch",
                index,
                batch_indexed_callback=lambda: notified.append(True),
                sleep=lambda _seconds: None,
            )

        index.close()

        assert notified, "the UI was never told the library changed"

    def test_second_sync_does_not_refetch_the_dead_page(self, tmp_path: Path) -> None:
        """One retry per window, not one per sync (KAMP-738).

        A trackless album always satisfies `is_new_album`, so without a record
        of the refusal the sync spends a paced album-page request re-failing on
        every run, forever — against the endpoint family CLAUDE.md identifies
        as the scarce resource. Asserts the call count, because the outcome is
        identical either way and would give a false green.
        """
        from kamp_core.library import LibraryIndex

        index = LibraryIndex(tmp_path / "lib.db")
        items = [_item(1, "Caroline Rose", "demos")]

        calls: list[str] = []

        def _fetch(*_a: Any, **kwargs: Any) -> Any:
            calls.append(kwargs.get("album_url", ""))
            raise BandcampAPIError("404 Client Error for album page")

        for _ in range(2):
            with (
                patch(
                    "kamp_daemon.bandcamp._ensure_session",
                    return_value=_make_session_data(),
                ),
                patch(
                    "kamp_daemon.bandcamp._make_requests_session",
                    return_value=_make_requests_mock(items),
                ),
                patch("kamp_daemon.bandcamp.fetch_album_tracks", side_effect=_fetch),
            ):
                sync_collection_stream(
                    _bc_config(tmp_path),
                    tmp_path / "watch",
                    index,
                    sleep=lambda _seconds: None,
                )

        index.close()

        assert len(calls) == 1, f"page re-fetched on the second sync: {calls}"

    def test_a_page_that_recovers_is_fetched_again(self, tmp_path: Path) -> None:
        """A release made public again must not stay written off forever."""
        from kamp_core.library import LibraryIndex

        index = LibraryIndex(tmp_path / "lib.db")
        items = [_item(1, "Caroline Rose", "demos")]
        self._sync(tmp_path, index, items)

        # Age the refusal past the retry window.
        index._conn.execute(
            "UPDATE bandcamp_collection SET page_unfetchable_at = ?",
            (time.time() - (8 * 24 * 60 * 60),),
        )
        index._conn.commit()

        with (
            patch(
                "kamp_daemon.bandcamp._ensure_session",
                return_value=_make_session_data(),
            ),
            patch(
                "kamp_daemon.bandcamp._make_requests_session",
                return_value=_make_requests_mock(items),
            ),
            patch("kamp_daemon.bandcamp.fetch_album_tracks", return_value=[]) as fetch,
        ):
            sync_collection_stream(
                _bc_config(tmp_path),
                tmp_path / "watch",
                index,
                sleep=lambda _seconds: None,
            )

        index.close()

        assert fetch.called

    def test_stub_surfaces_in_albums_with_no_tracks(self, tmp_path: Path) -> None:
        """End to end through the real albums() query the UI reads."""
        from kamp_core.library import LibraryIndex

        index = LibraryIndex(tmp_path / "lib.db")
        self._sync(tmp_path, index, [_item(1, "Caroline Rose", "demos")])

        albums = [a for a in index.albums() if a.album == "demos"]
        index.close()

        assert len(albums) == 1
        assert albums[0].track_count == 0
        assert albums[0].source == "bandcamp"
        # has_art gates the <img> in AlbumCard; a bandcamp-sourced album always
        # has CDN art even with no local files.
        assert albums[0].has_art


class TestSyncCollectionStream:
    """Tests for sync_collection_stream — album-level collection indexing."""

    def _run(
        self,
        tmp_path: Path,
        items: list[dict[str, Any]],
        *,
        already_have_tracks: bool = True,
        fake_tracks: list[Any] | None = None,
        existing_state: dict[str, str] | None = None,
        apply_bandcamp_genres: bool | None = True,
    ) -> tuple[tuple[int, int], MagicMock]:
        # None omits the kwarg, so a test can pin the function's own default
        # rather than this helper's (KAMP-642).
        genre_kwargs: dict[str, bool] = (
            {}
            if apply_bandcamp_genres is None
            else {"apply_bandcamp_genres": apply_bandcamp_genres}
        )
        watch_folder = tmp_path / "watch"
        config = _bc_config(tmp_path)
        mock_session = _make_requests_mock(items)
        index = _mock_index()
        index.get_collection_state.return_value = existing_state or {}
        # By default pretend tracks already exist so fetch_album_tracks is skipped.
        index.has_remote_album_tracks.return_value = already_have_tracks

        fake_tracks = fake_tracks or []
        with (
            patch(
                "kamp_daemon.bandcamp._ensure_session",
                return_value=_make_session_data(),
            ),
            patch(
                "kamp_daemon.bandcamp._make_requests_session", return_value=mock_session
            ),
            patch("kamp_daemon.bandcamp.fetch_album_tracks", return_value=fake_tracks),
        ):
            result = sync_collection_stream(
                config,
                watch_folder,
                index,
                **genre_kwargs,
                # The walk spaces album-page requests at the measured 1.5s
                # (KAMP-729); tests must not actually wait it out.
                sleep=lambda _seconds: None,
            )

        return result, index

    def test_repurchased_release_is_not_fetched_twice(self, tmp_path: Path) -> None:
        """A release bought twice ingests one track set, not two (KAMP-682).

        Two sale items share one tralbum_id. The first owns the tracks; the
        second is the re-purchase and must not be fetched, or upsert_many
        creates a duplicate set and the album shows 2x its tracks.
        """
        items = [
            _item(1, "Helado Tropical", "Helado Tropical", tralbum_id=3498893942),
            _item(2, "Helado Tropical", "Helado Tropical", tralbum_id=3498893942),
        ]
        owned = {"1"}

        def _has_tracks(sale_item_id: str, tralbum_id: str = "") -> bool:
            if sale_item_id in owned:
                return True
            # The release-wide check sees the sibling that does own them.
            return bool(tralbum_id) and tralbum_id == "3498893942"

        index = _mock_index()
        index.get_collection_state.return_value = {}
        index.has_remote_album_tracks.side_effect = _has_tracks
        index.has_remote_tracks_needing_date_backfill.return_value = False

        with (
            patch(
                "kamp_daemon.bandcamp._ensure_session",
                return_value=_make_session_data(),
            ),
            patch(
                "kamp_daemon.bandcamp._make_requests_session",
                return_value=_make_requests_mock(items),
            ),
            patch("kamp_daemon.bandcamp.fetch_album_tracks", return_value=[]) as fetch,
        ):
            sync_collection_stream(
                _bc_config(tmp_path),
                tmp_path / "watch",
                index,
                sleep=lambda _seconds: None,
            )

        # Neither is fetched: sale item 1 already owns its tracks, and sale
        # item 2 is the duplicate the guard exists to stop.
        assert fetch.call_count == 0
        # Both still get a collection row — the ledger keeps both purchases.
        assert index.upsert_collection_item.call_count == 2

    def test_repurchase_guard_does_not_block_a_genuinely_new_album(
        self, tmp_path: Path
    ) -> None:
        """The guard must not suppress albums that merely lack a tralbum_id.

        Two of 837 real collection rows carry a blank tralbum_id, and the
        writers can also produce 'None' or '0'. If any of those were treated as
        a shared release identity the sync would silently stop ingesting.
        """
        items = [
            _item(1, "Band A", "Album A", tralbum_id=0),
            _item(2, "Band B", "Album B", tralbum_id=0),
        ]
        index = _mock_index()
        index.get_collection_state.return_value = {}
        index.has_remote_album_tracks.return_value = False
        index.has_remote_tracks_needing_date_backfill.return_value = False

        with (
            patch(
                "kamp_daemon.bandcamp._ensure_session",
                return_value=_make_session_data(),
            ),
            patch(
                "kamp_daemon.bandcamp._make_requests_session",
                return_value=_make_requests_mock(items),
            ),
            patch("kamp_daemon.bandcamp.fetch_album_tracks", return_value=[]) as fetch,
        ):
            sync_collection_stream(
                _bc_config(tmp_path),
                tmp_path / "watch",
                index,
                sleep=lambda _seconds: None,
            )

        assert fetch.call_count == 2

    def test_upserts_all_items_as_remote(self, tmp_path: Path) -> None:
        items = [_item(1, "Artist A", "Album 1"), _item(2, "Artist B", "Album 2")]
        (album_count, _track_count, _keys), index = self._run(tmp_path, items)
        assert album_count == 2
        calls = index.upsert_collection_item.call_args_list
        assert len(calls) == 2
        assert all(c[1]["mode"] == "remote" for c in calls)

    def test_returns_album_count(self, tmp_path: Path) -> None:
        items = [_item(10), _item(20), _item(30)]
        (album_count, _, _), _ = self._run(tmp_path, items)
        assert album_count == 3

    def test_fetches_tracks_for_new_albums(self, tmp_path: Path) -> None:
        """Albums not yet in tracks table trigger a fetch_album_tracks call."""
        from kamp_core.library import Track
        from pathlib import Path as _Path

        fake_track = Track(
            file_path=_Path("bandcamp://1/1"),
            title="T",
            artist="A",
            album_artist="A",
            album="Album",
            release_date="2020",
            track_number=1,
            disc_number=1,
            ext="mp3",
            embedded_art=False,
            mb_release_id="",
            mb_recording_id="",
            source="bandcamp",
        )
        items = [_item(1)]
        (album_count, track_count, new_keys), index = self._run(
            tmp_path, items, already_have_tracks=False, fake_tracks=[fake_track]
        )
        assert album_count == 1
        assert track_count == 1
        index.upsert_many.assert_called_once()
        # KAMP-618: a first-time-indexed album is reported (by its collection
        # band_name/item_title) for genre enrichment.
        assert new_keys == [("Band", "Album")]

    def test_skips_track_fetch_for_existing_albums(self, tmp_path: Path) -> None:
        """Albums already in tracks table do not trigger fetch_album_tracks."""
        items = [_item(1), _item(2)]
        (_counts, _, _), index = self._run(tmp_path, items, already_have_tracks=True)
        index.upsert_many.assert_not_called()

    def test_re_upserts_already_remote_item(self, tmp_path: Path) -> None:
        """Idempotent: collection row is always refreshed even if tracks exist."""
        items = [_item(99)]
        (_counts, _, _), index = self._run(tmp_path, items, already_have_tracks=True)
        index.upsert_collection_item.assert_called_once()
        assert index.upsert_collection_item.call_args[1]["mode"] == "remote"

    def test_skips_local_mode_items(self, tmp_path: Path) -> None:
        """Items already mode='local' are not overwritten with mode='remote'."""
        items = [
            _item(1, "Downloaded Band", "Downloaded Album"),
            _item(2, "New Band", "New Album"),
        ]
        # Item 1 was already downloaded; item 2 is new.
        (album_count, _, _), index = self._run(
            tmp_path,
            items,
            existing_state={"1": "local"},
        )
        assert album_count == 1  # only the new item counted
        calls = index.upsert_collection_item.call_args_list
        assert len(calls) == 1
        assert calls[0][0][0] == "2"  # only item 2 upserted

    def test_no_files_downloaded(self, tmp_path: Path) -> None:
        """Stream sync must not touch the watch folder."""
        items = [_item(5), _item(6)]
        self._run(tmp_path, items)
        assert not (tmp_path / "watch").exists()

    def test_warns_and_continues_on_fetch_error(self, tmp_path: Path) -> None:
        """A failed fetch_album_tracks is logged as a warning; other albums continue."""
        items = [_item(1), _item(2)]
        watch_folder = tmp_path / "watch"
        config = _bc_config(tmp_path)
        mock_session = _make_requests_mock(items)
        index = _mock_index()
        index.get_collection_state.return_value = {}
        index.has_remote_album_tracks.return_value = False

        with (
            patch(
                "kamp_daemon.bandcamp._ensure_session",
                return_value=_make_session_data(),
            ),
            patch(
                "kamp_daemon.bandcamp._make_requests_session", return_value=mock_session
            ),
            patch(
                "kamp_daemon.bandcamp.fetch_album_tracks",
                side_effect=BandcampAPIError("rate limited"),
            ),
        ):
            album_count, track_count, _keys = sync_collection_stream(
                config, watch_folder, index, sleep=lambda _seconds: None
            )

        assert album_count == 2  # both albums counted in bandcamp_collection
        assert track_count == 0  # no tracks indexed (fetch failed)

    def test_caches_album_keywords_after_indexing(self, tmp_path: Path) -> None:
        # KAMP-588: after a streamed album is indexed, its Bandcamp tags (carried
        # on the tracks' genres) are cached on the collection row for downloads.
        from pathlib import Path as _Path

        from kamp_core.library import Track

        track = Track(
            file_path=_Path("bandcamp://1/1"),
            title="T",
            artist="A",
            album_artist="A",
            album="Album",
            release_date="2020",
            track_number=1,
            disc_number=1,
            ext="mp3",
            embedded_art=False,
            mb_release_id="",
            mb_recording_id="",
            source="bandcamp",
            genres=["shoegaze", "dream pop"],
        )
        _result, index = self._run(
            tmp_path, [_item(1)], already_have_tracks=False, fake_tracks=[track]
        )
        index.set_collection_keywords.assert_called_once_with(
            "1", ["shoegaze", "dream pop"]
        )
        # The helper passes apply_bandcamp_genres=True, so the tracks keep their genres.
        upserted = index.upsert_many.call_args[0][0]
        assert upserted[0].genres == ["shoegaze", "dream pop"]

    def test_bandcamp_genres_default_off_when_caller_omits_flag(
        self, tmp_path: Path
    ) -> None:
        # KAMP-642: the function's own default must match the config default
        # (off), so a direct caller that forgets the flag doesn't spray
        # free-text Bandcamp labels into the genre list. Labels are still cached.
        from pathlib import Path as _Path

        from kamp_core.library import Track

        track = Track(
            file_path=_Path("bandcamp://1/1"),
            title="T",
            artist="A",
            album_artist="A",
            album="Album",
            release_date="2020",
            track_number=1,
            disc_number=1,
            ext="mp3",
            embedded_art=False,
            mb_release_id="",
            mb_recording_id="",
            source="bandcamp",
            genres=["shoegaze", "dream pop"],
        )
        _result, index = self._run(
            tmp_path,
            [_item(1)],
            already_have_tracks=False,
            fake_tracks=[track],
            apply_bandcamp_genres=None,
        )
        index.set_collection_keywords.assert_called_once_with(
            "1", ["shoegaze", "dream pop"]
        )
        upserted = index.upsert_many.call_args[0][0]
        assert upserted[0].genres == []

    def test_disabled_bandcamp_genres_caches_but_strips_from_tracks(
        self, tmp_path: Path
    ) -> None:
        # With the toggle off, the labels are still cached on the collection row,
        # but stripped from the tracks so they never reach the library.
        from pathlib import Path as _Path

        from kamp_core.library import Track

        track = Track(
            file_path=_Path("bandcamp://1/1"),
            title="T",
            artist="A",
            album_artist="A",
            album="Album",
            release_date="2020",
            track_number=1,
            disc_number=1,
            ext="mp3",
            embedded_art=False,
            mb_release_id="",
            mb_recording_id="",
            source="bandcamp",
            genres=["shoegaze", "dream pop"],
        )
        _result, index = self._run(
            tmp_path,
            [_item(1)],
            already_have_tracks=False,
            fake_tracks=[track],
            apply_bandcamp_genres=False,
        )
        # Cache still holds the labels...
        index.set_collection_keywords.assert_called_once_with(
            "1", ["shoegaze", "dream pop"]
        )
        # ...but the upserted track has no genres.
        upserted = index.upsert_many.call_args[0][0]
        assert upserted[0].genres == []

    def _genre_track(self, genres: list[str], n: int = 1) -> Any:
        from pathlib import Path as _Path

        from kamp_core.library import Track

        return Track(
            file_path=_Path(f"bandcamp://1/{n}"),
            title=f"T{n}",
            artist="A",
            album_artist="A",
            album="Album",
            release_date="2020",
            track_number=n,
            disc_number=1,
            ext="mp3",
            embedded_art=False,
            mb_release_id="",
            mb_recording_id="",
            source="bandcamp",
            genres=genres,
        )

    def test_preorder_resync_preserves_user_genre_edits(self, tmp_path: Path) -> None:
        # KAMP-604 (headline red-before-green): a pre-order first-indexed with the
        # toggle on gets its Bandcamp labels as genres; after the user edits those
        # genres, a later re-sync (still a pre-order, is_new_album False) must NOT
        # clobber the edit. Real LibraryIndex so upsert_many's empty-incoming skip
        # is exercised end to end.
        from kamp_core.library import LibraryIndex

        item = _preorder_item(1)
        watch_folder = tmp_path / "watch"
        config = _bc_config(tmp_path)
        index = LibraryIndex(tmp_path / "lib.db")

        def _sync() -> None:
            with (
                patch(
                    "kamp_daemon.bandcamp._ensure_session",
                    return_value=_make_session_data(),
                ),
                patch(
                    "kamp_daemon.bandcamp._make_requests_session",
                    return_value=_make_requests_mock([item]),
                ),
                patch(
                    "kamp_daemon.bandcamp.fetch_album_tracks",
                    side_effect=lambda *a, **k: [
                        self._genre_track(["shoegaze", "dream pop"])
                    ],
                ),
            ):
                sync_collection_stream(
                    config, watch_folder, index, apply_bandcamp_genres=True
                )

        # First index (is_new_album True): Bandcamp labels applied.
        _sync()
        tid = index._conn.execute("SELECT id FROM tracks").fetchone()["id"]
        assert set(index.genres_for_track(tid)) == {"shoegaze", "dream pop"}

        # User removes a genre.
        index.apply_genres([tid], ["shoegaze"], mode="replace")
        assert index.genres_for_track(tid) == ["shoegaze"]

        # Re-sync of the same pre-order must preserve the edit, not revert it.
        _sync()
        result = index.genres_for_track(tid)
        index.close()
        assert result == ["shoegaze"]

    def test_preorder_resync_strips_bandcamp_genres(self, tmp_path: Path) -> None:
        # KAMP-604: re-sync of an already-indexed pre-order (is_new_album False)
        # strips the fetched Bandcamp genres before upsert (so upsert_many's
        # empty-incoming skip preserves the user's edits) while still refreshing
        # the keyword cache. This is the (apply=True, is_new=False) strip branch.
        track = self._genre_track(["shoegaze", "dream pop"])
        _result, index = self._run(
            tmp_path,
            [_item(1)],
            already_have_tracks=True,
            fake_tracks=[track],
            existing_state={"1": "preorder"},
            apply_bandcamp_genres=True,
        )
        index.set_collection_keywords.assert_called_once_with(
            "1", ["shoegaze", "dream pop"]
        )
        assert index.upsert_many.call_args[0][0][0].genres == []

    def test_date_backfill_resync_does_not_reapply_genres(self, tmp_path: Path) -> None:
        # KAMP-604: the strip generalizes beyond pre-orders — a non-pre-order album
        # re-fetched only for year-only date backfill (is_new_album False) also
        # stops re-applying Bandcamp genres, preserving the stored set.
        track = self._genre_track(["shoegaze"])
        _result, index = self._run(
            tmp_path,
            [_item(1)],
            already_have_tracks=True,  # existing album -> is_new_album False
            fake_tracks=[track],  # fetch triggers via needs_backfill (MagicMock)
            apply_bandcamp_genres=True,
        )
        index.upsert_many.assert_called_once()
        assert index.upsert_many.call_args[0][0][0].genres == []

    def test_graduated_preorder_new_track_lands_genreless(self, tmp_path: Path) -> None:
        # KAMP-604 Q3 (deliberate): when a re-inspected pre-order gains a newly
        # released track, is_new_album is album-granular, so ALL fetched tracks
        # (the pre-existing ones and the new one) are stripped. Album-mates keep
        # their user-edited genres via the empty-incoming skip; the new track
        # lands genre-less. Accepted trade-off — the album genre union is
        # unchanged (union with the empty set is a no-op).
        tracks = [
            self._genre_track(["shoegaze"], n=1),
            self._genre_track(["shoegaze"], n=2),  # the newly-released track
        ]
        _result, index = self._run(
            tmp_path,
            [_item(1)],
            already_have_tracks=True,
            fake_tracks=tracks,
            existing_state={"1": "preorder"},
            apply_bandcamp_genres=True,
        )
        upserted = index.upsert_many.call_args[0][0]
        assert [t.genres for t in upserted] == [[], []]

    def test_batch_indexed_callback_fires_per_new_batch(self, tmp_path: Path) -> None:
        """batch_indexed_callback fires once per album batch that has new tracks."""
        from kamp_core.library import Track
        from pathlib import Path as _Path

        def _fake_track(n: int) -> Track:
            return Track(
                file_path=_Path(f"bandcamp://1/{n}"),
                title=f"Track {n}",
                artist="A",
                album_artist="A",
                album="Album",
                release_date="2020",
                track_number=n,
                disc_number=1,
                ext="mp3",
                embedded_art=False,
                mb_release_id="",
                mb_recording_id="",
                source="bandcamp",
            )

        items = [_item(1), _item(2), _item(3)]
        watch_folder = tmp_path / "watch"
        config = _bc_config(tmp_path)
        mock_session = _make_requests_mock(items)
        index = _mock_index()
        index.get_collection_state.return_value = {}
        index.has_remote_album_tracks.return_value = False

        fired: list[bool] = []

        with (
            patch(
                "kamp_daemon.bandcamp._ensure_session",
                return_value=_make_session_data(),
            ),
            patch(
                "kamp_daemon.bandcamp._make_requests_session", return_value=mock_session
            ),
            patch(
                "kamp_daemon.bandcamp.fetch_album_tracks",
                side_effect=[
                    [_fake_track(1)],
                    [_fake_track(2)],
                    [_fake_track(3)],
                ],
            ),
        ):
            sync_collection_stream(
                config,
                watch_folder,
                index,
                batch_indexed_callback=lambda: fired.append(True),
                sleep=lambda _seconds: None,
            )

        assert len(fired) == 3  # one call per album with new tracks

    def test_batch_indexed_callback_not_called_when_no_new_tracks(
        self, tmp_path: Path
    ) -> None:
        """batch_indexed_callback is not called when albums already have tracks."""
        items = [_item(1), _item(2)]
        watch_folder = tmp_path / "watch"
        config = _bc_config(tmp_path)
        mock_session = _make_requests_mock(items)
        index = _mock_index()
        index.get_collection_state.return_value = {}
        # Tracks already exist — fetch_album_tracks path is skipped entirely.
        index.has_remote_album_tracks.return_value = True

        fired: list[bool] = []

        with (
            patch(
                "kamp_daemon.bandcamp._ensure_session",
                return_value=_make_session_data(),
            ),
            patch(
                "kamp_daemon.bandcamp._make_requests_session", return_value=mock_session
            ),
            patch("kamp_daemon.bandcamp.fetch_album_tracks", return_value=[]),
        ):
            sync_collection_stream(
                config,
                watch_folder,
                index,
                batch_indexed_callback=lambda: fired.append(True),
                sleep=lambda _seconds: None,
            )

        assert fired == []

    def test_passes_purchased_as_added_at(self, tmp_path: Path) -> None:
        """sync_collection_stream passes the parsed purchase date as added_at."""
        purchased_str = "10 Jun 2023 08:00:00 GMT"
        items = [_item(1, purchased=purchased_str)]
        _result, index = self._run(tmp_path, items)

        call_kwargs = index.upsert_collection_item.call_args[1]
        from kamp_daemon.bandcamp import _parse_purchased

        assert call_kwargs["added_at"] == _parse_purchased(purchased_str)
        assert call_kwargs["added_at"] is not None

    def test_calls_update_remote_track_date_added(self, tmp_path: Path) -> None:
        """sync_collection_stream corrects existing remote tracks' date_added."""
        purchased_str = "10 Jun 2023 08:00:00 GMT"
        items = [_item(1, purchased=purchased_str)]
        _result, index = self._run(tmp_path, items)

        from kamp_daemon.bandcamp import _parse_purchased

        index.update_remote_track_date_added.assert_called_once_with(
            "1", _parse_purchased(purchased_str)
        )

    def test_skips_update_when_purchased_missing(self, tmp_path: Path) -> None:
        """Items without a purchased field don't call update_remote_track_date_added."""
        item = _item(1)
        item.pop("purchased")
        _result, index = self._run(tmp_path, [item])

        index.update_remote_track_date_added.assert_not_called()

    def _run_with_counts(
        self, tmp_path: Path, item: dict[str, Any], counts: list[int]
    ) -> MagicMock:
        """Run a stream sync for one item, stubbing the available-track counts.

        *counts* is [before, after] returned by count_available_remote_tracks
        (called once before the fetch and once after the upsert).
        """
        from kamp_core.library import Track
        from pathlib import Path as _Path

        fake_track = Track(
            file_path=_Path("bandcamp://1/1"),
            title="T",
            artist="A",
            album_artist="A",
            album="Album",
            release_date="2026",
            track_number=1,
            disc_number=1,
            ext="mp3",
            embedded_art=False,
            mb_release_id="",
            mb_recording_id="",
            source="bandcamp",
        )
        watch_folder = tmp_path / "watch"
        config = _bc_config(tmp_path)
        mock_session = _make_requests_mock([item])
        index = _mock_index()
        index.get_collection_state.return_value = {}
        index.has_remote_album_tracks.return_value = False  # force the fetch branch
        index.count_available_remote_tracks.side_effect = counts

        with (
            patch(
                "kamp_daemon.bandcamp._ensure_session",
                return_value=_make_session_data(),
            ),
            patch(
                "kamp_daemon.bandcamp._make_requests_session", return_value=mock_session
            ),
            patch("kamp_daemon.bandcamp.fetch_album_tracks", return_value=[fake_track]),
        ):
            sync_collection_stream(
                config, watch_folder, index, sleep=lambda _seconds: None
            )
        return index

    def test_bumps_new_content_when_available_count_increases(
        self, tmp_path: Path
    ) -> None:
        """An album that gained a streamable track is re-surfaced (KAMP-544)."""
        index = self._run_with_counts(tmp_path, _item(1), counts=[1, 2])
        index.bump_album_new_content.assert_called_once()
        sid, ts = index.bump_album_new_content.call_args[0]
        assert sid == "1"
        assert isinstance(ts, float)

    def test_no_bump_when_available_count_unchanged(self, tmp_path: Path) -> None:
        """A re-sync that adds no new streamable track does not bump (KAMP-544)."""
        index = self._run_with_counts(tmp_path, _item(1), counts=[2, 2])
        index.bump_album_new_content.assert_not_called()

    def test_no_bump_on_first_index_when_before_zero(self, tmp_path: Path) -> None:
        """The first index of an album (0 -> N available) does not bump (KAMP-544).

        A brand-new album is already 'new' by its date_added; only a *subsequent*
        increase counts as a re-arrival, so the before>0 guard skips this case.
        """
        index = self._run_with_counts(tmp_path, _item(1), counts=[0, 3])
        index.bump_album_new_content.assert_not_called()


class TestStreamSyncBackoff:
    """The walk retries a rate-limited album rather than dropping it (KAMP-729).

    A 429 used to fall into the blanket `except Exception` that logs "skipping
    tracks", so a stale-library catch-up silently lost roughly half its albums
    and hit the same wall on every later poll.
    """

    def _run(self, tmp_path: Path, items: list[dict[str, Any]], **kw: Any) -> MagicMock:
        index = _mock_index()
        index.get_collection_state.return_value = {}
        index.has_remote_album_tracks.return_value = False
        index.has_remote_tracks_needing_date_backfill.return_value = False
        index.count_available_remote_tracks.return_value = 0
        with (
            patch(
                "kamp_daemon.bandcamp._ensure_session",
                return_value=_make_session_data(),
            ),
            patch(
                "kamp_daemon.bandcamp._make_requests_session",
                return_value=_make_requests_mock(items),
            ),
            patch("kamp_daemon.bandcamp.fetch_album_tracks", **kw) as fetch,
        ):
            sync_collection_stream(
                _bc_config(tmp_path),
                tmp_path / "watch",
                index,
                sleep=lambda _seconds: None,
            )
        return fetch

    def test_a_429_retries_the_same_album_instead_of_skipping_it(
        self, tmp_path: Path
    ) -> None:
        """The limit is account-wide, so moving on just burns the next album."""
        fetch = self._run(
            tmp_path,
            [_item(1, tralbum_id=11)],
            side_effect=[RateLimited("429"), []],
        )
        assert fetch.call_count == 2

    def test_a_non_429_failure_still_skips_that_album(self, tmp_path: Path) -> None:
        """Only rate limits retry — a broken album must not block the walk."""
        fetch = self._run(
            tmp_path,
            [_item(1, tralbum_id=11), _item(2, tralbum_id=22)],
            side_effect=[BandcampAPIError("bad page"), []],
        )
        # One attempt each: the first was skipped, the second proceeded.
        assert fetch.call_count == 2

    def test_a_persistent_429_stops_the_walk_with_partial_progress(
        self, tmp_path: Path
    ) -> None:
        """Aborting beats skipping.

        Upserted albums persist and the next poll resumes from there, whereas a
        skip drops the album until something else marks it new again.
        """
        fetch = self._run(
            tmp_path,
            [_item(n, tralbum_id=n * 11) for n in range(1, 6)],
            side_effect=RateLimited("429"),
        )
        # Bounded by the ladder rather than attempting all five albums.
        assert fetch.call_count <= len(cooldowns()) + 1


class TestStreamSyncArtPrefetch:
    """Art prefetch behaviour in sync_collection_stream."""

    def _run_with_art(
        self,
        tmp_path: Path,
        items: list[dict[str, Any]],
        art_cache_dir: Path | None,
        mock_art: bytes | None = b"\xff\xd8\xff" * 10,
    ) -> MagicMock:
        watch_folder = tmp_path / "watch"
        config = _bc_config(tmp_path)
        mock_session = _make_requests_mock(items)
        index = _mock_index()
        index.get_collection_state.return_value = {}
        index.has_remote_album_tracks.return_value = True

        with (
            patch(
                "kamp_daemon.bandcamp._ensure_session",
                return_value=_make_session_data(),
            ),
            patch(
                "kamp_daemon.bandcamp._make_requests_session", return_value=mock_session
            ),
            patch("kamp_daemon.bandcamp.fetch_album_tracks", return_value=[]),
            patch(
                "kamp_daemon.bandcamp.fetch_album_art_bytes", return_value=mock_art
            ) as mock_fetch_art,
        ):
            sync_collection_stream(
                config,
                watch_folder,
                index,
                art_cache_dir=art_cache_dir,
                sleep=lambda _seconds: None,
            )
            return mock_fetch_art

    def test_art_prefetch_writes_cache(self, tmp_path: Path) -> None:
        """When art_cache_dir is provided and no cache file exists, art is fetched and written."""
        art_cache = tmp_path / "art_cache"
        items = [_item(1, tralbum_id=10)]
        mock_fetch = self._run_with_art(tmp_path, items, art_cache_dir=art_cache)
        mock_fetch.assert_called_once()
        assert (art_cache / "10.jpg").exists()

    def test_art_prefetch_skips_cached(self, tmp_path: Path) -> None:
        """Albums whose cache file already exists do not trigger a fetch."""
        art_cache = tmp_path / "art_cache"
        art_cache.mkdir()
        (art_cache / "10.jpg").write_bytes(b"\xff\xd8\xff")
        items = [_item(1, tralbum_id=10)]
        mock_fetch = self._run_with_art(tmp_path, items, art_cache_dir=art_cache)
        mock_fetch.assert_not_called()

    def test_art_prefetch_tolerates_failure(self, tmp_path: Path) -> None:
        """A None return from fetch_album_art_bytes does not raise; sync completes normally."""
        art_cache = tmp_path / "art_cache"
        items = [_item(1, tralbum_id=10), _item(2, tralbum_id=20)]
        mock_fetch = self._run_with_art(
            tmp_path, items, art_cache_dir=art_cache, mock_art=None
        )
        # Both albums attempted; neither succeeded; no files written; no exception.
        assert mock_fetch.call_count == 2
        assert not any(art_cache.glob("*.jpg")) if art_cache.exists() else True

    def test_art_prefetch_skipped_without_cache_dir(self, tmp_path: Path) -> None:
        """When art_cache_dir is None (default), fetch_album_art_bytes is never called."""
        items = [_item(1), _item(2)]
        mock_fetch = self._run_with_art(tmp_path, items, art_cache_dir=None)
        mock_fetch.assert_not_called()

    def test_art_cache_key_uses_sid_fallback(self, tmp_path: Path) -> None:
        """When tralbum_id is empty the cache key falls back to sid_<sale_item_id>."""
        art_cache = tmp_path / "art_cache"
        # Empty tralbum_id (as stored in DB when absent) triggers the fallback.
        item = {
            "sale_item_type": "p",
            "sale_item_id": 7,
            "band_name": "Band",
            "item_title": "Album",
            "item_url": "https://band.bandcamp.com/album/album",
            "tralbum_id": "",
        }
        self._run_with_art(tmp_path, [item], art_cache_dir=art_cache)
        assert (art_cache / "sid_7.jpg").exists()


class TestFetchAlbumTracks:
    """Tests for fetch_album_tracks — parses data-tralbum into Track objects."""

    def _make_session(self, html: str) -> MagicMock:
        session = MagicMock()
        resp = MagicMock()
        resp.text = html
        resp.raise_for_status = MagicMock()
        session.get.return_value = resp
        return session

    def test_returns_tracks_for_each_trackinfo_entry(self) -> None:
        tracks = [
            {"title": "Song One", "track_num": 1, "artist": None, "duration": 200.0},
            {"title": "Song Two", "track_num": 2, "artist": None, "duration": 180.0},
        ]
        html = _stream_album_page_html(tracks=tracks)
        session = self._make_session(html)

        result = fetch_album_tracks(
            "https://band.bandcamp.com/album/x", 12345, "Band", "Album", session
        )

        assert len(result) == 2
        assert result[0].title == "Song One"
        assert result[0].track_number == 1
        assert result[0].duration == 200.0
        assert result[1].title == "Song Two"
        assert result[1].track_number == 2
        assert result[1].duration == 180.0

    @pytest.mark.parametrize(
        "track, unreleased",
        [
            # The artist turned streaming off: no stream, but not a pre-order.
            ({"file": None, "streaming": None, "unreleased_track": False}, False),
            ({"file": None, "unreleased_track": True}, True),
            ({"file": {"mp3-128": "https://t4/x"}}, False),
        ],
    )
    def test_page_out_says_whether_a_track_is_unreleased(
        self, track: dict[str, Any], unreleased: bool
    ) -> None:
        """KAMP-814 (KAMP-805): the sync decides pre-order mode from this."""
        html = _stream_album_page_html(
            tracks=[{"title": "T", "track_num": 1, "artist": None, **track}]
        )
        page: dict[str, Any] = {}
        fetch_album_tracks(
            "https://b.bandcamp.com/album/x",
            1,
            "B",
            "A",
            self._make_session(html),
            page_out=page,
        )
        assert page["has_unreleased"] is unreleased

    def test_source_is_bandcamp(self) -> None:
        html = _stream_album_page_html()
        result = fetch_album_tracks(
            "https://x.bandcamp.com/album/y", 1, "B", "A", self._make_session(html)
        )
        assert all(t.source == "bandcamp" for t in result)

    def test_sets_genres_from_bandcamp_tags(self) -> None:
        # KAMP-588: artist tags in the page HTML become Track.genres (format words
        # dropped); applied to every track on the album.
        html = _stream_album_page_html(
            tracks=[{"title": "T", "track_num": 1, "artist": None, "duration": 100.0}]
        ).replace(
            "</body>",
            '<a class="tag" href="/tag/shoegaze">shoegaze</a>'
            '<a class="tag" href="/tag/vinyl">vinyl</a></body>',
        )
        result = fetch_album_tracks(
            "https://b.bandcamp.com/album/x", 1, "B", "A", self._make_session(html)
        )
        assert result[0].genres == ["shoegaze"]  # vinyl dropped

    def test_no_tags_leaves_genres_empty(self) -> None:
        result = fetch_album_tracks(
            "https://b.bandcamp.com/album/x",
            1,
            "B",
            "A",
            self._make_session(_stream_album_page_html()),
        )
        assert all(t.genres == [] for t in result)

    def test_no_stream_url(self) -> None:
        html = _stream_album_page_html()
        result = fetch_album_tracks(
            "https://x.bandcamp.com/album/y", 1, "B", "A", self._make_session(html)
        )
        assert all(t.stream_url is None for t in result)

    def test_date_added_defaults_to_current_time(self) -> None:
        """Without an explicit date_added, tracks default to the current time."""
        before = time.time()
        html = _stream_album_page_html()
        result = fetch_album_tracks(
            "https://x.bandcamp.com/album/y", 1, "B", "A", self._make_session(html)
        )
        after = time.time()
        assert all(t.date_added is not None for t in result)
        assert all(before <= t.date_added <= after for t in result)  # type: ignore[operator]

    def test_date_added_uses_provided_value(self) -> None:
        """A caller-supplied date_added is used verbatim on every track."""
        html = _stream_album_page_html()
        result = fetch_album_tracks(
            "https://x.bandcamp.com/album/y",
            1,
            "B",
            "A",
            self._make_session(html),
            date_added=12345.0,
        )
        assert all(t.date_added == 12345.0 for t in result)

    def test_file_path_contains_sale_item_id_and_track_num(self) -> None:
        tracks = [{"title": "T", "track_num": 3, "artist": None}]
        html = _stream_album_page_html(tracks=tracks)
        result = fetch_album_tracks(
            "https://x.bandcamp.com/album/y", 999, "B", "A", self._make_session(html)
        )
        assert len(result) == 1
        assert "999" in str(result[0].file_path)
        assert "3" in str(result[0].file_path)

    def test_iso_date_parsed_from_release_date(self) -> None:
        html = _stream_album_page_html(release_date="15 Mar 2018 00:00:00 GMT")
        result = fetch_album_tracks(
            "https://x.bandcamp.com/album/y", 1, "B", "A", self._make_session(html)
        )
        assert all(t.release_date == "2018-03-15" for t in result)

    def test_per_track_artist_used_when_present(self) -> None:
        tracks = [{"title": "T", "track_num": 1, "artist": "Guest Artist"}]
        html = _stream_album_page_html(tracks=tracks)
        result = fetch_album_tracks(
            "https://x.bandcamp.com/album/y", 1, "Band", "A", self._make_session(html)
        )
        assert result[0].artist == "Guest Artist"
        assert result[0].album_artist == "Band"

    def test_falls_back_to_band_name_when_no_per_track_artist(self) -> None:
        tracks = [{"title": "T", "track_num": 1, "artist": None}]
        html = _stream_album_page_html(tracks=tracks)
        result = fetch_album_tracks(
            "https://x.bandcamp.com/album/y", 1, "Band", "A", self._make_session(html)
        )
        assert result[0].artist == "Band"

    def test_raises_on_missing_data_tralbum(self) -> None:
        session = self._make_session("<html><body>no tralbum here</body></html>")
        with pytest.raises(BandcampAPIError, match="no data-tralbum"):
            fetch_album_tracks("https://x.bandcamp.com/album/y", 1, "B", "A", session)

    def test_skips_tracks_without_track_num(self) -> None:
        tracks = [
            {"title": "Good", "track_num": 1, "artist": None},
            {"title": "Hidden", "track_num": None, "artist": None},
        ]
        html = _stream_album_page_html(tracks=tracks)
        result = fetch_album_tracks(
            "https://x.bandcamp.com/album/y", 1, "B", "A", self._make_session(html)
        )
        assert len(result) == 1
        assert result[0].title == "Good"

    def test_single_track_page_indexes_one_track_as_number_1(self) -> None:
        """A standalone /track/ page (item_type='track') has one trackinfo entry
        with track_num=None; it must be indexed as track_number 1, not skipped
        (KAMP-526)."""
        tracks = [
            {
                "title": "Gush",
                "track_num": None,
                "artist": None,
                "duration": 410.9,
                "file": {"mp3-128": "https://cdn.example.com/gush.mp3"},
            }
        ]
        html = _stream_album_page_html(
            tracks=tracks,
            release_date=None,
            item_type="track",
            current={"release_date": "29 Jun 2026 00:00:00 GMT"},
        )
        result = fetch_album_tracks(
            "https://ohmfoam.bandcamp.com/track/gush",
            390616303,
            "Ohm Foam",
            "Gush",
            self._make_session(html),
        )
        assert len(result) == 1
        assert result[0].title == "Gush"
        assert result[0].track_number == 1
        # Virtual path carries sale_item_id and the normalised track number.
        # Path renders bandcamp://.../1 with backslashes on Windows, which
        # resolve_playback_uri also normalises before parsing — do the same here.
        normalised_fp = str(result[0].file_path).replace("\\", "/")
        assert "390616303" in normalised_fp
        assert normalised_fp.endswith("/1")
        assert result[0].is_available is True

    def test_single_track_release_date_falls_back_to_current(self) -> None:
        """When album_release_date is absent, the date comes from
        current.release_date (KAMP-526)."""
        tracks = [
            {"title": "Gush", "track_num": None, "artist": None, "file": {"x": "y"}}
        ]
        html = _stream_album_page_html(
            tracks=tracks,
            release_date=None,
            item_type="track",
            current={"release_date": "29 Jun 2026 00:00:00 GMT"},
        )
        result = fetch_album_tracks(
            "https://x.bandcamp.com/track/gush",
            1,
            "B",
            "Gush",
            self._make_session(html),
        )
        assert result[0].release_date == "2026-06-29"

    def test_is_available_true_when_file_present(self) -> None:
        """Tracks with a file entry are marked available (KAMP-423)."""
        tracks = [
            {
                "title": "Released",
                "track_num": 1,
                "artist": None,
                "file": {"mp3-128": "https://cdn.example.com/track1.mp3"},
            }
        ]
        html = _stream_album_page_html(tracks=tracks)
        result = fetch_album_tracks(
            "https://x.bandcamp.com/album/y", 1, "B", "A", self._make_session(html)
        )
        assert len(result) == 1
        assert result[0].is_available is True

    def test_is_available_false_when_file_is_null(self) -> None:
        """Tracks with file=null (unreleased pre-order tracks) are unavailable (KAMP-423)."""
        tracks = [
            {
                "title": "Released",
                "track_num": 1,
                "artist": None,
                "file": {"mp3-128": "https://cdn.example.com/t1.mp3"},
            },
            {"title": "Unreleased", "track_num": 2, "artist": None, "file": None},
        ]
        html = _stream_album_page_html(tracks=tracks)
        result = fetch_album_tracks(
            "https://x.bandcamp.com/album/y", 1, "B", "A", self._make_session(html)
        )
        assert len(result) == 2
        assert result[0].is_available is True
        assert result[1].is_available is False

    def test_is_available_false_when_file_absent(self) -> None:
        """Tracks with no file key at all are also unavailable (KAMP-423)."""
        tracks = [{"title": "Unreleased", "track_num": 1, "artist": None}]
        html = _stream_album_page_html(tracks=tracks)
        result = fetch_album_tracks(
            "https://x.bandcamp.com/album/y", 1, "B", "A", self._make_session(html)
        )
        assert result[0].is_available is False

    def test_all_available_when_no_file_key_by_default(self) -> None:
        """The default _stream_album_page_html fixture omits 'file'; confirm False."""
        html = _stream_album_page_html()
        result = fetch_album_tracks(
            "https://x.bandcamp.com/album/y", 1, "B", "A", self._make_session(html)
        )
        # Default fixture tracks have no 'file' key → all unavailable
        assert all(t.is_available is False for t in result)


class TestSyncCollectionStreamPreorder:
    """Pre-order-aware sync behaviour in sync_collection_stream (KAMP-423)."""

    def _make_track(
        self, sale_item_id: str, track_num: int, available: bool = True
    ) -> "Track":
        from kamp_core.library import Track
        from pathlib import Path as _Path

        t = Track(
            file_path=_Path(f"bandcamp://{sale_item_id}/{track_num}"),
            title=f"Track {track_num}",
            artist="A",
            album_artist="A",
            album="Album",
            release_date="2020",
            track_number=track_num,
            disc_number=1,
            ext="mp3",
            embedded_art=False,
            mb_release_id="",
            mb_recording_id="",
            source="bandcamp",
        )
        t.is_available = available
        return t

    def _run(
        self,
        tmp_path: Path,
        items: list[dict[str, Any]],
        fake_tracks: list[Any],
        existing_state: dict[str, str] | None = None,
        has_remote_tracks: bool = False,
    ) -> "MagicMock":
        watch_folder = tmp_path / "watch"
        config = _bc_config(tmp_path)
        mock_session = _make_requests_mock(items)
        index = _mock_index()
        index.get_collection_state.return_value = existing_state or {}
        index.has_remote_album_tracks.return_value = has_remote_tracks

        with (
            patch(
                "kamp_daemon.bandcamp._ensure_session",
                return_value=_make_session_data(),
            ),
            patch(
                "kamp_daemon.bandcamp._make_requests_session", return_value=mock_session
            ),
            patch("kamp_daemon.bandcamp.fetch_album_tracks", return_value=fake_tracks),
        ):
            sync_collection_stream(
                config, watch_folder, index, sleep=lambda _seconds: None
            )

        return index

    def test_sets_preorder_mode_when_unavailable_tracks_present(
        self, tmp_path: Path
    ) -> None:
        """When fetched tracks include unavailable ones, mode is set to 'preorder'."""
        items = [_item(1)]
        tracks = [
            self._make_track("1", 1, available=True),
            self._make_track("1", 2, available=False),
        ]
        index = self._run(tmp_path, items, tracks, has_remote_tracks=False)

        index.set_collection_item_mode.assert_called_once_with("1", "preorder")

    def test_tracks_the_artist_wont_stream_dont_make_it_a_preorder(
        self, tmp_path: Path
    ) -> None:
        """KAMP-814 (KAMP-805): an owned album with streaming turned off on
        some tracks is not a pre-order, whatever its missing streams suggest."""
        items = [_item(1)]
        tracks = [
            self._make_track("1", 1, available=True),
            self._make_track("1", 2, available=False),
        ]

        def fetch(*_a: Any, page_out: dict[str, Any] | None = None, **_k: Any) -> Any:
            if page_out is not None:
                page_out["has_unreleased"] = False
            return tracks

        watch_folder = tmp_path / "watch"
        index = _mock_index()
        index.get_collection_state.return_value = {}
        index.has_remote_album_tracks.return_value = False
        with (
            patch(
                "kamp_daemon.bandcamp._ensure_session",
                return_value=_make_session_data(),
            ),
            patch(
                "kamp_daemon.bandcamp._make_requests_session",
                return_value=_make_requests_mock(items),
            ),
            patch("kamp_daemon.bandcamp.fetch_album_tracks", side_effect=fetch),
        ):
            sync_collection_stream(
                _bc_config(tmp_path), watch_folder, index, sleep=lambda _s: None
            )
        index.set_collection_item_mode.assert_not_called()

    def test_does_not_call_set_mode_when_all_tracks_available_and_not_preorder(
        self, tmp_path: Path
    ) -> None:
        """Fully available albums (not previously preorder) leave mode unchanged."""
        items = [_item(1)]
        tracks = [self._make_track("1", 1, available=True)]
        index = self._run(tmp_path, items, tracks, has_remote_tracks=False)

        index.set_collection_item_mode.assert_not_called()

    def test_reverts_to_remote_when_all_tracks_become_available(
        self, tmp_path: Path
    ) -> None:
        """A previously-preorder album whose tracks are all now available reverts to 'remote'."""
        items = [_item(1)]
        tracks = [
            self._make_track("1", 1, available=True),
            self._make_track("1", 2, available=True),
        ]
        index = self._run(
            tmp_path,
            items,
            tracks,
            existing_state={"1": "preorder"},
            has_remote_tracks=True,
        )

        index.set_collection_item_mode.assert_called_once_with("1", "remote")

    def test_preorder_album_bypasses_has_remote_tracks_short_circuit(
        self, tmp_path: Path
    ) -> None:
        """Pre-order albums are always re-fetched even if tracks already exist in DB."""
        items = [_item(1)]
        tracks = [self._make_track("1", 1, available=False)]
        index = self._run(
            tmp_path,
            items,
            tracks,
            existing_state={"1": "preorder"},
            has_remote_tracks=True,  # would normally skip fetch
        )

        index.upsert_many.assert_called_once()

    def test_non_preorder_album_still_skips_when_tracks_exist(
        self, tmp_path: Path
    ) -> None:
        """Regular remote albums with existing tracks are still short-circuited."""
        items = [_item(1)]
        index = self._run(
            tmp_path,
            items,
            fake_tracks=[],
            existing_state={"1": "remote"},
            has_remote_tracks=True,
        )

        index.upsert_many.assert_not_called()

    def test_upsert_collection_item_preserves_preorder_mode(
        self, tmp_path: Path
    ) -> None:
        """When existing mode is 'preorder', upsert_collection_item is called with mode='preorder'
        (not 'remote') so the mode survives the initial upsert before track re-inspection.
        """
        items = [_item(1)]
        tracks = [self._make_track("1", 1, available=False)]
        index = self._run(
            tmp_path,
            items,
            tracks,
            existing_state={"1": "preorder"},
            has_remote_tracks=True,
        )

        upsert_calls = index.upsert_collection_item.call_args_list
        assert len(upsert_calls) == 1
        assert upsert_calls[0][1]["mode"] == "preorder"


class TestDownloadSingleAlbum:
    """Tests for download_single_album()."""

    def _collection_item(
        self, sale_item_id: str = "42", with_url: bool = True
    ) -> dict[str, Any]:
        item: dict[str, Any] = {
            "sale_item_id": int(sale_item_id),
            "sale_item_type": "p",
            "band_name": "Test Band",
            "item_title": "Test Album",
        }
        if with_url:
            item["redownload_url"] = f"https://bandcamp.com/download?id={sale_item_id}"
        return item

    def _run(
        self,
        tmp_path: Path,
        sale_item_id: str = "42",
        collection: list[dict[str, Any]] | None = None,
    ) -> Path:
        config = _bc_config(tmp_path)
        watch_folder = tmp_path / "watch"
        index = _mock_index()
        # No stored redownload_url → exercise the fallback (collection re-fetch)
        # path. The fast path is covered separately (KAMP-575).
        index.get_download_item.return_value = None

        def fake_download_item(
            item: dict,
            bc_config: object,
            watch_dir: Path,
            session: object,
            on_progress: object = None,
        ) -> Path:
            watch_dir.mkdir(parents=True, exist_ok=True)
            dest = watch_dir / f"{item['sale_item_id']}.zip"
            dest.write_bytes(b"zip")
            return dest

        fake_collection = (
            collection
            if collection is not None
            else [self._collection_item(sale_item_id)]
        )

        with (
            patch(
                "kamp_daemon.bandcamp._ensure_session",
                return_value=_make_session_data(),
            ),
            patch(
                "kamp_daemon.bandcamp._make_requests_session", return_value=MagicMock()
            ),
            patch("kamp_daemon.bandcamp._get_fan_info", return_value=(123, "testuser")),
            patch(
                "kamp_daemon.bandcamp._fetch_collection", return_value=fake_collection
            ),
            patch(
                "kamp_daemon.bandcamp._download_item", side_effect=fake_download_item
            ),
        ):
            return download_single_album(config, watch_folder, index, sale_item_id)

    def test_downloads_zip_to_watch_folder(self, tmp_path: Path) -> None:
        dest = self._run(tmp_path)
        assert dest.exists()
        assert dest.suffix == ".zip"

    def test_updates_collection_mode_and_track_source(self, tmp_path: Path) -> None:
        config = _bc_config(tmp_path)
        index = _mock_index()
        index.get_download_item.return_value = None  # fallback path
        fake_collection = [self._collection_item("42")]

        with (
            patch(
                "kamp_daemon.bandcamp._ensure_session",
                return_value=_make_session_data(),
            ),
            patch(
                "kamp_daemon.bandcamp._make_requests_session", return_value=MagicMock()
            ),
            patch("kamp_daemon.bandcamp._get_fan_info", return_value=(1, "user")),
            patch(
                "kamp_daemon.bandcamp._fetch_collection", return_value=fake_collection
            ),
            patch(
                "kamp_daemon.bandcamp._download_item", return_value=tmp_path / "a.zip"
            ),
        ):
            download_single_album(config, tmp_path / "watch", index, "42")

        index.set_collection_item_mode.assert_called_once_with("42", "local")
        index.set_track_source_for_item.assert_not_called()

    def test_raises_when_item_not_in_collection(self, tmp_path: Path) -> None:
        with pytest.raises(BandcampAPIError, match="No download link"):
            self._run(tmp_path, collection=[])

    def test_raises_when_redownload_url_missing(self, tmp_path: Path) -> None:
        with pytest.raises(BandcampAPIError, match="No download link"):
            self._run(
                tmp_path, collection=[self._collection_item("42", with_url=False)]
            )

    def test_fast_path_uses_stored_url_without_collection_fetch(
        self, tmp_path: Path
    ) -> None:
        """KAMP-575: a queue row with a stored redownload_url downloads WITHOUT any
        collection fetch or fan-info call — reconstructing the item from local DB.
        This is the regression fix: no per-item collection re-fetch → no 429 storm.
        """
        config = _bc_config(tmp_path)
        index = _mock_index()
        index.get_download_item.return_value = {
            "redownload_url": "https://bandcamp.com/download?id=42&sig=xyz",
            "album_artist": "Test Band",
            "album_name": "Test Album",
        }
        index.get_collection_item.return_value = {"tralbum_id": "tr-99"}

        captured: dict[str, Any] = {}

        def fake_download_item(item: dict, *_a: object, **_k: object) -> Path:
            captured.update(item)
            dest = tmp_path / "42.zip"
            dest.write_bytes(b"zip")
            return dest

        with (
            patch(
                "kamp_daemon.bandcamp._ensure_session",
                return_value=_make_session_data(),
            ),
            patch(
                "kamp_daemon.bandcamp._make_requests_session", return_value=MagicMock()
            ),
            patch("kamp_daemon.bandcamp._get_fan_info") as fan,
            patch("kamp_daemon.bandcamp._fetch_collection") as fetch,
            patch(
                "kamp_daemon.bandcamp._download_item", side_effect=fake_download_item
            ),
        ):
            dest = download_single_album(config, tmp_path / "watch", index, "42")

        assert dest.exists()
        fetch.assert_not_called()  # the whole point: no collection walk
        fan.assert_not_called()  # nor a collection_summary hit
        # Item reconstructed from local DB: URL + band/title from the row, tralbum
        # from the ledger.
        assert (
            captured["redownload_url"] == "https://bandcamp.com/download?id=42&sig=xyz"
        )
        assert captured["band_name"] == "Test Band"
        assert captured["item_title"] == "Test Album"
        index.set_collection_item_mode.assert_called_once_with("42", "local")
        index.add_pending_ingest.assert_called_once_with(str(dest), "42", "tr-99")

    def test_no_stored_url_falls_back_to_collection_fetch(self, tmp_path: Path) -> None:
        """No stored redownload_url → the collection is fetched to resolve it."""
        config = _bc_config(tmp_path)
        index = _mock_index()
        index.get_download_item.return_value = {"redownload_url": None}

        with (
            patch(
                "kamp_daemon.bandcamp._ensure_session",
                return_value=_make_session_data(),
            ),
            patch(
                "kamp_daemon.bandcamp._make_requests_session", return_value=MagicMock()
            ),
            patch("kamp_daemon.bandcamp._get_fan_info", return_value=(1, "u")) as fan,
            patch(
                "kamp_daemon.bandcamp._fetch_collection",
                return_value=[self._collection_item("42")],
            ) as fetch,
            patch(
                "kamp_daemon.bandcamp._download_item", return_value=tmp_path / "a.zip"
            ),
        ):
            download_single_album(config, tmp_path / "watch", index, "42")

        fetch.assert_called_once()  # fell back to the collection re-fetch
        fan.assert_called_once()

    def test_fallback_walk_stores_urls_for_the_rest_of_the_queue(
        self, tmp_path: Path
    ) -> None:
        """KAMP-637: the fallback walks the WHOLE collection, then kept one URL.
        After a failed prefetch (relay timeout or 429) every item took this path,
        so every item paid a full walk and the size backfill, which only probes
        rows with a stored URL, never had anything to size."""
        from kamp_core.library import LibraryIndex

        index = LibraryIndex(tmp_path / "library.db")
        for sid in ("42", "43", "44"):
            index.enqueue_download(sid)
        collection = [self._collection_item(s) for s in ("42", "43", "44")]

        with (
            patch(
                "kamp_daemon.bandcamp._ensure_session",
                return_value=_make_session_data(),
            ),
            patch(
                "kamp_daemon.bandcamp._make_requests_session", return_value=MagicMock()
            ),
            patch("kamp_daemon.bandcamp._get_fan_info", return_value=(1, "u")),
            patch("kamp_daemon.bandcamp._fetch_collection", return_value=collection),
            patch(
                "kamp_daemon.bandcamp._download_item", return_value=tmp_path / "a.zip"
            ),
        ):
            download_single_album(_bc_config(tmp_path), tmp_path / "w", index, "42")

        urls = index.download_redownload_urls()
        assert urls["43"] == "https://bandcamp.com/download?id=43"
        assert urls["44"] == "https://bandcamp.com/download?id=44"


class TestParseSizeMb:
    """_parse_size_mb: Bandcamp download-page size string → bytes (KAMP-574)."""

    def test_mb_with_decimal(self) -> None:
        assert _parse_size_mb("81.2MB") == 81_200_000

    def test_mb_whole(self) -> None:
        assert _parse_size_mb("259MB") == 259_000_000

    def test_gb(self) -> None:
        assert _parse_size_mb("1.2GB") == 1_200_000_000

    def test_bare_number_is_mb(self) -> None:
        assert _parse_size_mb("57") == 57_000_000

    def test_whitespace_and_case(self) -> None:
        assert _parse_size_mb("  92.5 mb ") == 92_500_000

    def test_none_and_garbage(self) -> None:
        assert _parse_size_mb(None) is None
        assert _parse_size_mb("") is None
        assert _parse_size_mb("unknown") is None


class TestProbeDownloadSize:
    """probe_download_size: size_mb from the download page, or why not (KAMP-574/637).

    Every failure carries a reason. The backfill logs it, so "no size" can be told
    apart from a relay timeout or a page with no download_items.
    """

    def _session(self, blob: dict[str, Any], status: int = 200) -> MagicMock:
        session = MagicMock()
        resp = MagicMock()
        resp.status_code = status
        resp.text = _make_pagedata_html(blob)
        resp.raise_for_status = MagicMock()
        session.get.return_value = resp
        return session

    def _probe(self, session: MagicMock, fmt: str = "flac") -> SizeProbe:
        return probe_download_size("https://bc/download?x", fmt, session)

    def test_returns_bytes_for_format(self) -> None:
        blob = {
            "download_items": [
                {"downloads": {"flac": {"url": "x", "size_mb": "252.2MB"}}}
            ]
        }
        assert self._probe(self._session(blob)) == SizeProbe(252_200_000, None)

    def test_format_absent_names_what_is_available(self) -> None:
        blob = {"download_items": [{"downloads": {"mp3-v0": {"size_mb": "81MB"}}}]}
        probe = self._probe(self._session(blob))
        assert probe.size is None
        assert probe.reason is not None
        assert "flac" in probe.reason and "mp3-v0" in probe.reason

    def test_no_downloads_yet(self) -> None:
        probe = self._probe(self._session({"download_items": [{"downloads": {}}]}))
        assert probe.size is None and probe.reason

    def test_no_download_items(self) -> None:
        probe = self._probe(self._session({"download_items": []}))
        assert probe == SizeProbe(None, "no download_items")

    def test_unusable_size_mb_is_named(self) -> None:
        blob = {"download_items": [{"downloads": {"flac": {"size_mb": "lots"}}}]}
        probe = self._probe(self._session(blob))
        assert probe.size is None
        assert probe.reason is not None and "lots" in probe.reason

    def test_relay_failure_is_named(self) -> None:
        """The relay POST raising (Electron never answering) was the silent case."""
        session = MagicMock()
        session.get.side_effect = RuntimeError("Read timed out")
        probe = self._probe(session)
        assert probe.size is None
        assert probe.reason is not None and "Read timed out" in probe.reason

    def test_http_error_is_named(self) -> None:
        session = self._session({}, status=503)
        session.get.return_value.raise_for_status.side_effect = RuntimeError("HTTP 503")
        probe = self._probe(session)
        assert probe.size is None
        assert probe.reason is not None and "503" in probe.reason

    def test_rate_limit_raises(self) -> None:
        """A 429 is account-wide; the caller must see it to back off."""
        with pytest.raises(RateLimited):
            self._probe(self._session({}, status=429))


def _advancing_clock(step: float = 3600.0) -> Callable[[], float]:
    """A monotonic clock that jumps a full step on every read.

    The prefetch coalesces walks inside a quiet window (KAMP-639). Tests that
    exercise the *attempted-set* guard across several calls need each call to
    fall outside that window, so the behaviour under test is the one that
    decides — not the window.
    """
    ticks = iter(range(1, 10_000))
    return lambda: next(ticks) * step


class TestPrefetchRedownloadUrls:
    """prefetch_redownload_urls: fill missing queue URLs with one fetch (KAMP-575)."""

    def test_populates_missing_urls_with_one_fetch(self, mocker: MockerFixture) -> None:
        index = _mock_index()
        index.download_redownload_urls.return_value = {"111": None, "222": None}
        mocker.patch("kamp_daemon.bandcamp._get_fan_info", return_value=(1, "u"))
        fetch = mocker.patch(
            "kamp_daemon.bandcamp._fetch_collection",
            return_value=[
                {"sale_item_id": 111, "redownload_url": "https://dl/111"},
                {"sale_item_id": 222, "redownload_url": "https://dl/222"},
            ],
        )
        n = prefetch_redownload_urls(index, MagicMock())
        assert n == 2
        fetch.assert_called_once()  # ONE collection fetch for the whole batch
        index.set_download_redownload_url.assert_any_call("111", "https://dl/111")
        index.set_download_redownload_url.assert_any_call("222", "https://dl/222")

    def test_noop_when_no_missing_urls(self, mocker: MockerFixture) -> None:
        """All queued rows already have URLs → no network I/O, nothing written."""
        index = _mock_index()
        index.download_redownload_urls.return_value = {"111": "https://dl/111"}
        fetch = mocker.patch("kamp_daemon.bandcamp._fetch_collection")
        n = prefetch_redownload_urls(index, MagicMock())
        assert n == 0
        fetch.assert_not_called()
        index.set_download_redownload_url.assert_not_called()

    def test_skips_items_not_in_collection(self, mocker: MockerFixture) -> None:
        """A queued id absent from the collection is left unfilled (per-item
        fallback will resolve it)."""
        index = _mock_index()
        index.download_redownload_urls.return_value = {"111": None, "999": None}
        mocker.patch("kamp_daemon.bandcamp._get_fan_info", return_value=(1, "u"))
        mocker.patch(
            "kamp_daemon.bandcamp._fetch_collection",
            return_value=[{"sale_item_id": 111, "redownload_url": "https://dl/111"}],
        )
        n = prefetch_redownload_urls(index, MagicMock())
        assert n == 1
        index.set_download_redownload_url.assert_called_once_with(
            "111", "https://dl/111"
        )

    def test_stores_urls_for_items_queued_during_the_walk(
        self, tmp_path: Path, mocker: MockerFixture
    ) -> None:
        """KAMP-637: a relayed walk takes ~40 s on Windows, and albums queued one
        at a time from the UI land WHILE it runs. Filling only the ids that were
        missing when the walk started threw their URLs away, so the very next item
        bought a second full walk — a 40 s stall per item and nothing for the size
        backfill to probe. The walk must serve every row queued when it finishes."""
        from kamp_core.library import LibraryIndex

        index = LibraryIndex(tmp_path / "library.db")
        index.enqueue_download("111")

        def walk(*_args: object) -> list[dict[str, Any]]:
            index.enqueue_download("222")  # queued from the UI mid-walk
            index.enqueue_download("333")
            return [
                {"sale_item_id": int(s), "redownload_url": f"https://dl/{s}"}
                for s in ("111", "222", "333")
            ]

        mocker.patch("kamp_daemon.bandcamp._get_fan_info", return_value=(1, "u"))
        fetch = mocker.patch("kamp_daemon.bandcamp._fetch_collection", side_effect=walk)
        state = PrefetchState()

        n = prefetch_redownload_urls(index, MagicMock(), state=state)
        # The prepare for the next item: everything is resolved, so no walk.
        again = prefetch_redownload_urls(index, MagicMock(), state=state)

        assert n == 3
        assert again == 0
        assert fetch.call_count == 1
        assert index.download_redownload_urls() == {
            s: f"https://dl/{s}" for s in ("111", "222", "333")
        }

    # -- attempted-set guard (KAMP-637) -------------------------------------
    # The prefetch now runs before every item, not once per drain. Bandcamp's
    # collection endpoint is the rate-limited one, and some queued items simply
    # have no redownload_url there — so an unresolvable item must not buy a
    # fresh collection fetch on every single item. That is the 429 storm.

    def test_unresolvable_item_is_not_refetched(self, mocker: MockerFixture) -> None:
        index = _mock_index()
        index.download_redownload_urls.return_value = {"999": None}
        mocker.patch("kamp_daemon.bandcamp._get_fan_info", return_value=(1, "u"))
        fetch = mocker.patch("kamp_daemon.bandcamp._fetch_collection", return_value=[])
        state = PrefetchState()
        clock = _advancing_clock()

        first = prefetch_redownload_urls(index, MagicMock(), state=state, now=clock)
        second = prefetch_redownload_urls(index, MagicMock(), state=state, now=clock)

        assert (first, second) == (0, 0)
        fetch.assert_called_once()  # the second call must not hit the network

    def test_newly_queued_item_earns_a_fetch(self, mocker: MockerFixture) -> None:
        """An id we have never tried is exactly what justifies another fetch —
        that is how items enqueued mid-drain get their URL."""
        index = _mock_index()
        index.download_redownload_urls.return_value = {"999": None}
        mocker.patch("kamp_daemon.bandcamp._get_fan_info", return_value=(1, "u"))
        fetch = mocker.patch(
            "kamp_daemon.bandcamp._fetch_collection",
            return_value=[{"sale_item_id": 222, "redownload_url": "https://dl/222"}],
        )
        state = PrefetchState()
        clock = _advancing_clock()

        prefetch_redownload_urls(index, MagicMock(), state=state, now=clock)
        index.download_redownload_urls.return_value = {"999": None, "222": None}
        n = prefetch_redownload_urls(index, MagicMock(), state=state, now=clock)

        assert n == 1
        assert fetch.call_count == 2

    # -- collection-walk coalescing (KAMP-639) ------------------------------
    # A walk covers the ENTIRE collection, so one from moments ago already
    # contains every purchase. Walking again for an id enqueued since then
    # cannot find anything the last walk missed — it only costs another trip to
    # the endpoint Bandcamp rate-limits hardest. Adding albums one at a time
    # from the UI otherwise buys a full walk per album, which is what put the
    # queue back into 429 after KAMP-640 fixed the auth race.

    def test_burst_of_new_ids_shares_one_walk(self, mocker: MockerFixture) -> None:
        """Clicking three albums into a queue that is already draining.

        The head is resolved and downloading, so the new ids can ride the next
        walk instead of buying one each.
        """
        from kamp_daemon.bandcamp import PrefetchState

        index = _mock_index()
        index.download_redownload_urls.return_value = {"1": None}
        index.next_queued_download.return_value = "1"
        mocker.patch("kamp_daemon.bandcamp._get_fan_info", return_value=(1, "u"))
        fetch = mocker.patch(
            "kamp_daemon.bandcamp._fetch_collection",
            return_value=[{"sale_item_id": 1, "redownload_url": "https://dl/1"}],
        )
        clock = [1000.0]
        state = PrefetchState(min_walk_interval=60.0)

        # First walk resolves the head.
        prefetch_redownload_urls(index, MagicMock(), state=state, now=lambda: clock[0])
        index.download_redownload_urls.return_value = {"1": "https://dl/1"}

        # Three more albums clicked in over the next few seconds.
        for i, new_id in enumerate(("2", "3", "4"), start=1):
            clock[0] += 3
            index.download_redownload_urls.return_value = {
                "1": "https://dl/1",
                **{str(n): None for n in range(2, 2 + i)},
            }
            _ = new_id
            prefetch_redownload_urls(
                index, MagicMock(), state=state, now=lambda: clock[0]
            )

        fetch.assert_called_once()  # the burst rode the first walk

    def test_window_never_blocks_the_item_about_to_download(
        self, mocker: MockerFixture
    ) -> None:
        """KAMP-639: coalescing must not starve the head of the queue.

        Skipping the walk for a newly queued id is only free while that id is
        still waiting. Once the drain is about to claim it, a skip sends it down
        the per-item fallback, which walks the whole collection *by itself* —
        so the window would trade one prefetch walk for several fallback walks.
        A walk here resolves every queued row at once, so it pays for itself.
        """
        index = _mock_index()
        index.download_redownload_urls.return_value = {"1": "https://dl/1", "2": None}
        index.next_queued_download.return_value = "2"  # head has no URL
        mocker.patch("kamp_daemon.bandcamp._get_fan_info", return_value=(1, "u"))
        fetch = mocker.patch("kamp_daemon.bandcamp._fetch_collection", return_value=[])
        clock = [1000.0]
        state = PrefetchState(min_walk_interval=60.0, last_walk_at=999.0)

        prefetch_redownload_urls(index, MagicMock(), state=state, now=lambda: clock[0])

        fetch.assert_called_once()  # inside the window, but the head needs it

    def test_window_still_coalesces_when_the_head_is_resolved(
        self, mocker: MockerFixture
    ) -> None:
        """The item about to download already has its URL, so the ids queued
        behind it can wait for the window — that is the whole saving."""
        index = _mock_index()
        index.download_redownload_urls.return_value = {"1": "https://dl/1", "2": None}
        index.next_queued_download.return_value = "1"  # head is resolved
        mocker.patch("kamp_daemon.bandcamp._get_fan_info", return_value=(1, "u"))
        fetch = mocker.patch("kamp_daemon.bandcamp._fetch_collection", return_value=[])
        state = PrefetchState(min_walk_interval=60.0, last_walk_at=999.0)

        n = prefetch_redownload_urls(
            index, MagicMock(), state=state, now=lambda: 1000.0
        )

        assert n == 0
        fetch.assert_not_called()

    def test_walk_allowed_again_after_the_interval(self, mocker: MockerFixture) -> None:
        from kamp_daemon.bandcamp import PrefetchState

        index = _mock_index()
        index.download_redownload_urls.return_value = {"1": None}
        mocker.patch("kamp_daemon.bandcamp._get_fan_info", return_value=(1, "u"))
        fetch = mocker.patch("kamp_daemon.bandcamp._fetch_collection", return_value=[])
        clock = [1000.0]
        state = PrefetchState(min_walk_interval=60.0)

        prefetch_redownload_urls(index, MagicMock(), state=state, now=lambda: clock[0])
        clock[0] += 61
        index.download_redownload_urls.return_value = {"1": None, "2": None}
        prefetch_redownload_urls(index, MagicMock(), state=state, now=lambda: clock[0])

        assert fetch.call_count == 2

    def test_first_walk_is_never_delayed(self, mocker: MockerFixture) -> None:
        """A fresh state must not sit out the window before its first walk."""
        from kamp_daemon.bandcamp import PrefetchState

        index = _mock_index()
        index.download_redownload_urls.return_value = {"1": None}
        mocker.patch("kamp_daemon.bandcamp._get_fan_info", return_value=(1, "u"))
        fetch = mocker.patch("kamp_daemon.bandcamp._fetch_collection", return_value=[])

        prefetch_redownload_urls(
            index, MagicMock(), state=PrefetchState(), now=lambda: 5.0
        )

        fetch.assert_called_once()

    def test_failed_walk_does_not_start_the_window(self, mocker: MockerFixture) -> None:
        """A 429'd walk must not count as a recent walk — otherwise one failure
        silences the prefetch for the whole window."""
        from kamp_daemon.bandcamp import PrefetchState

        index = _mock_index()
        index.download_redownload_urls.return_value = {"1": None}
        mocker.patch("kamp_daemon.bandcamp._get_fan_info", return_value=(1, "u"))
        fetch = mocker.patch(
            "kamp_daemon.bandcamp._fetch_collection",
            side_effect=BandcampAPIError("HTTP 429"),
        )
        state = PrefetchState(min_walk_interval=60.0)
        clock = [1000.0]

        with pytest.raises(BandcampAPIError):
            prefetch_redownload_urls(
                index, MagicMock(), state=state, now=lambda: clock[0]
            )
        assert state.last_walk_at == 0.0

        clock[0] += 1
        with pytest.raises(BandcampAPIError):
            prefetch_redownload_urls(
                index, MagicMock(), state=state, now=lambda: clock[0]
            )
        assert fetch.call_count == 2

    def test_failed_fetch_leaves_ids_retryable(self, mocker: MockerFixture) -> None:
        """A 429 is transient — it must not burn the ids and strand them on the
        slow per-item path for the rest of the drain."""
        index = _mock_index()
        index.download_redownload_urls.return_value = {"999": None}
        mocker.patch("kamp_daemon.bandcamp._get_fan_info", return_value=(1, "u"))
        fetch = mocker.patch(
            "kamp_daemon.bandcamp._fetch_collection",
            side_effect=BandcampAPIError("HTTP 429"),
        )
        state = PrefetchState()
        clock = _advancing_clock()

        with pytest.raises(BandcampAPIError):
            prefetch_redownload_urls(index, MagicMock(), state=state, now=clock)
        assert state.attempted == set()

        with pytest.raises(BandcampAPIError):
            prefetch_redownload_urls(index, MagicMock(), state=state, now=clock)
        assert fetch.call_count == 2

    def test_attempted_forgets_ids_that_left_the_queue(
        self, mocker: MockerFixture
    ) -> None:
        """A row that leaves the queue and comes back (retry) is tried again."""
        index = _mock_index()
        index.download_redownload_urls.return_value = {"999": None}
        mocker.patch("kamp_daemon.bandcamp._get_fan_info", return_value=(1, "u"))
        fetch = mocker.patch("kamp_daemon.bandcamp._fetch_collection", return_value=[])
        state = PrefetchState()
        clock = _advancing_clock()

        prefetch_redownload_urls(index, MagicMock(), state=state, now=clock)
        index.download_redownload_urls.return_value = {}  # drained
        prefetch_redownload_urls(index, MagicMock(), state=state, now=clock)
        assert state.attempted == set()

        index.download_redownload_urls.return_value = {"999": None}  # re-queued
        prefetch_redownload_urls(index, MagicMock(), state=state, now=clock)
        assert fetch.call_count == 2


def _probes(*sizes: int | None) -> list[SizeProbe]:
    """Probe results for the given sizes; a None size carries a failure reason."""
    return [SizeProbe(s, None if s is not None else "no size") for s in sizes]


class TestBackfillDownloadSizes:
    """backfill_download_sizes: estimate File Size on queued items (KAMP-574)."""

    def test_sizes_queued_items_as_estimates(self, mocker: MockerFixture) -> None:
        index = _mock_index()
        index.queued_downloads_missing_size.return_value = ["a", "b"]
        index.download_redownload_urls.return_value = {
            "a": "https://bc/download?sid=a",
            "b": "https://bc/download?sid=b",
        }
        mocker.patch(
            "kamp_daemon.bandcamp.probe_download_size",
            side_effect=_probes(81_000_000, 252_000_000),
        )
        updated: list[str] = []
        slept: list[float] = []

        n = backfill_download_sizes(
            index,
            "flac",
            MagicMock(),
            on_updated=updated.append,
            sleep=slept.append,
        )

        assert n == 2
        index.set_download_size.assert_any_call("a", 81_000_000, is_estimate=True)
        index.set_download_size.assert_any_call("b", 252_000_000, is_estimate=True)
        assert updated == ["a", "b"]
        assert slept == [1.0]  # throttle between the two fetches (not before the first)

    def test_skips_items_without_resolvable_size(self, mocker: MockerFixture) -> None:
        index = _mock_index()
        index.queued_downloads_missing_size.return_value = ["a", "b"]
        index.download_redownload_urls.return_value = {
            "a": "https://bc/download?sid=a",
            "b": "https://bc/download?sid=b",
        }
        # 'a' has no size_mb (None); 'b' resolves.
        mocker.patch(
            "kamp_daemon.bandcamp.probe_download_size",
            side_effect=_probes(None, 100_000_000),
        )
        n = backfill_download_sizes(index, "flac", MagicMock(), sleep=lambda _s: None)
        assert n == 1
        index.set_download_size.assert_called_once_with(
            "b", 100_000_000, is_estimate=True
        )

    def test_noop_when_nothing_queued(self, mocker: MockerFixture) -> None:
        index = _mock_index()
        index.queued_downloads_missing_size.return_value = []
        size = mocker.patch("kamp_daemon.bandcamp.probe_download_size")
        n = backfill_download_sizes(index, "flac", MagicMock())
        assert n == 0
        size.assert_not_called()  # nothing to size
        index.set_download_size.assert_not_called()

    def test_skips_item_without_stored_url(self, mocker: MockerFixture) -> None:
        """An item without a stored URL is skipped — the backfill NEVER fetches the
        collection to resolve it (the prefetch fills it in on a later cycle)."""
        index = _mock_index()
        index.queued_downloads_missing_size.return_value = ["a", "nourl"]
        index.download_redownload_urls.return_value = {"a": "https://bc/download?sid=a"}
        fetch = mocker.patch("kamp_daemon.bandcamp._fetch_collection")
        fan = mocker.patch("kamp_daemon.bandcamp._get_fan_info")
        mocker.patch(
            "kamp_daemon.bandcamp.probe_download_size",
            return_value=SizeProbe(50_000_000, None),
        )
        n = backfill_download_sizes(index, "flac", MagicMock(), sleep=lambda _s: None)
        assert n == 1
        index.set_download_size.assert_called_once_with(
            "a", 50_000_000, is_estimate=True
        )
        fetch.assert_not_called()  # never touches the rate-limited collection endpoint
        fan.assert_not_called()

    def test_never_fetches_collection(self, mocker: MockerFixture) -> None:
        """KAMP-575: the backfill sizes items via stored URLs only and never hits
        the collection endpoint (which is what tripped the 429s)."""
        index = _mock_index()
        index.queued_downloads_missing_size.return_value = ["a", "b"]
        index.download_redownload_urls.return_value = {
            "a": "https://bc/download?sid=a",
            "b": "https://bc/download?sid=b",
        }
        fan = mocker.patch("kamp_daemon.bandcamp._get_fan_info")
        fetch = mocker.patch("kamp_daemon.bandcamp._fetch_collection")
        mocker.patch(
            "kamp_daemon.bandcamp.probe_download_size",
            side_effect=_probes(81_000_000, 252_000_000),
        )
        n = backfill_download_sizes(index, "flac", MagicMock(), sleep=lambda _s: None)
        assert n == 2
        fetch.assert_not_called()
        fan.assert_not_called()

    # -- visibility (KAMP-637) ----------------------------------------------
    # The daemon logs at INFO, and every probe failure used to log at DEBUG, so
    # "no sizes, ever" on Windows left nothing in daemon.log to diagnose it by.
    # A failure is now a WARNING, once per (item, reason): the loop runs every
    # 8 s and would otherwise fill the rotating log with the same line.

    def _one_item(self) -> MagicMock:
        index = _mock_index()
        index.queued_downloads_missing_size.return_value = ["a"]
        index.download_redownload_urls.return_value = {"a": "https://bc/download?a"}
        return index

    def _warnings(self, caplog: pytest.LogCaptureFixture) -> list[str]:
        return [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]

    def test_failure_warns_once_per_item_and_reason(
        self, mocker: MockerFixture, caplog: pytest.LogCaptureFixture
    ) -> None:
        index = self._one_item()
        probe = mocker.patch(
            "kamp_daemon.bandcamp.probe_download_size",
            return_value=SizeProbe(None, "format 'flac' absent"),
        )
        state = SizeProbeState()

        with caplog.at_level(logging.DEBUG, logger="kamp_daemon.bandcamp"):
            backfill_download_sizes(index, "flac", MagicMock(), state=state)
            backfill_download_sizes(index, "flac", MagicMock(), state=state)
            first = self._warnings(caplog)
            probe.return_value = SizeProbe(None, "relay error: timed out")
            backfill_download_sizes(index, "flac", MagicMock(), state=state)

        assert len(first) == 1
        assert "a" in first[0] and "format 'flac' absent" in first[0]
        # A different reason is new information, so it warns again.
        assert len(self._warnings(caplog)) == 2
        assert "relay error: timed out" in self._warnings(caplog)[1]

    def test_requeued_item_warns_again(
        self, mocker: MockerFixture, caplog: pytest.LogCaptureFixture
    ) -> None:
        """The dedupe is pruned to the queue, so it can't grow without bound and an
        item that left and came back is reported afresh."""
        index = self._one_item()
        mocker.patch(
            "kamp_daemon.bandcamp.probe_download_size",
            return_value=SizeProbe(None, "no download_items"),
        )
        state = SizeProbeState()

        with caplog.at_level(logging.WARNING, logger="kamp_daemon.bandcamp"):
            backfill_download_sizes(index, "flac", MagicMock(), state=state)
            index.queued_downloads_missing_size.return_value = []
            index.download_redownload_urls.return_value = {}
            backfill_download_sizes(index, "flac", MagicMock(), state=state)
            assert state.warned == set()
            index.queued_downloads_missing_size.return_value = ["a"]
            index.download_redownload_urls.return_value = {"a": "https://bc/x"}
            backfill_download_sizes(index, "flac", MagicMock(), state=state)

        assert len(self._warnings(caplog)) == 2

    def test_rate_limit_reaches_the_worker(self, mocker: MockerFixture) -> None:
        """The worker backs off on a 429, but only if the probe lets it through.
        Swallowing it meant a rate-limited probe retried every 8 s."""
        index = self._one_item()
        mocker.patch(
            "kamp_daemon.bandcamp.probe_download_size",
            side_effect=RateLimited("HTTP 429 for https://bc/download?a"),
        )
        with pytest.raises(RateLimited, match="429"):
            backfill_download_sizes(index, "flac", MagicMock(), state=SizeProbeState())

    def test_waiting_for_urls_logged_only_when_the_count_changes(
        self, mocker: MockerFixture, caplog: pytest.LogCaptureFixture
    ) -> None:
        """Separates "no URL yet" (prefetch starvation) from a failing probe, without
        an INFO line every 8 s."""
        index = _mock_index()
        index.queued_downloads_missing_size.return_value = ["a", "b"]
        index.download_redownload_urls.return_value = {"a": None, "b": None}
        mocker.patch("kamp_daemon.bandcamp.probe_download_size")
        state = SizeProbeState()

        def waiting_lines() -> list[str]:
            return [
                r.getMessage()
                for r in caplog.records
                if "waiting for a download URL" in r.getMessage()
            ]

        with caplog.at_level(logging.INFO, logger="kamp_daemon.bandcamp"):
            backfill_download_sizes(index, "flac", MagicMock(), state=state)
            backfill_download_sizes(index, "flac", MagicMock(), state=state)
            assert len(waiting_lines()) == 1
            assert "2" in waiting_lines()[0]
            index.queued_downloads_missing_size.return_value = ["a"]
            index.download_redownload_urls.return_value = {"a": None}
            backfill_download_sizes(index, "flac", MagicMock(), state=state)

        assert len(waiting_lines()) == 2
        assert "1" in waiting_lines()[1]


class TestParseAlbumKeywords:
    """Bandcamp album-page tag extraction → genre names (KAMP-588)."""

    def test_extracts_tag_links(self) -> None:
        html = (
            '<div class="tralbum-tags">'
            '<a class="tag" href="/tag/shoegaze">shoegaze</a>'
            '<a class="tag" href="/tag/dream-pop">dream pop</a>'
            "</div>"
        )
        assert parse_album_keywords(html) == ["shoegaze", "dream pop"]

    def test_tolerates_attribute_order(self) -> None:
        # href before class, extra attributes.
        html = '<a href="/tag/noise" data-x="1" class="tag" rel="tag">noise</a>'
        assert parse_album_keywords(html) == ["noise"]

    def test_unescapes_entities(self) -> None:
        html = '<a class="tag" href="/tag/drum-bass">drum &amp; bass</a>'
        assert parse_album_keywords(html) == ["drum & bass"]

    def test_case_insensitive_dedupe_order_preserving(self) -> None:
        html = (
            '<a class="tag" href="/tag/techno">Techno</a>'
            '<a class="tag" href="/tag/house">house</a>'
            '<a class="tag" href="/tag/techno">techno</a>'
        )
        # first-seen casing wins; order preserved; no duplicate.
        assert parse_album_keywords(html) == ["Techno", "house"]

    def test_drops_format_words(self) -> None:
        html = (
            '<a class="tag" href="/tag/ambient">ambient</a>'
            '<a class="tag" href="/tag/vinyl">vinyl</a>'
            '<a class="tag" href="/tag/cassette">Cassette</a>'
        )
        assert parse_album_keywords(html) == ["ambient"]

    def test_keeps_location_tags(self) -> None:
        # Locations are unbounded — left in for the user to prune.
        html = (
            '<a class="tag" href="/tag/post-punk">post-punk</a>'
            '<a class="tag" href="/tag/seattle">seattle</a>'
        )
        assert parse_album_keywords(html) == ["post-punk", "seattle"]

    def test_ldjson_fallback_when_no_tag_links(self) -> None:
        html = (
            '<script type="application/ld+json">'
            '{"@type": "MusicAlbum", "keywords": ["jazz", "fusion"]}'
            "</script>"
        )
        assert parse_album_keywords(html) == ["jazz", "fusion"]

    def test_ldjson_comma_string_keywords(self) -> None:
        html = (
            '<script type="application/ld+json">'
            '{"keywords": "jazz, fusion, vinyl"}'
            "</script>"
        )
        # comma-split, format word dropped.
        assert parse_album_keywords(html) == ["jazz", "fusion"]

    def test_tag_links_preferred_over_ldjson(self) -> None:
        html = (
            '<a class="tag" href="/tag/metal">metal</a>'
            '<script type="application/ld+json">{"keywords": ["pop"]}</script>'
        )
        assert parse_album_keywords(html) == ["metal"]

    def test_empty_when_no_tags(self) -> None:
        assert parse_album_keywords("<html><body>no tags here</body></html>") == []
