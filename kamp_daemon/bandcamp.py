"""Bandcamp collection sync and purchase downloader.

Uses the unofficial fancollection API (reverse-engineered from Bandcamp's web app)
and plain HTTP requests for all operations.  All API endpoints are undocumented
and may change without notice.

Authentication
--------------
Login is handled externally: the kamp Electron app opens a BrowserWindow for the
user to authenticate, writes the resulting cookies to ``bandcamp_session.json`` in
the kamp state directory, and the daemon picks them up here.  ``_ensure_session``
reads that file; it no longer launches a browser itself.  If no valid session exists,
``NeedsLoginError`` is raised and the caller is responsible for triggering the Electron
login flow (e.g. via the menu bar "Login" item).

Download URL discovery
----------------------
Bandcamp pre-generates signed CDN download URLs for every format and embeds them as
JSON in the ``<div id="pagedata">`` blob on the download page.  We read:

    ``pagedata["download_items"][0]["downloads"][enc]["url"]``

to obtain the direct download URL without any JavaScript execution.
"""

from __future__ import annotations

import email.utils
import html as html_lib
import json
import logging
import re
import sys
import time
import urllib.parse
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any, NamedTuple, Union

import requests as _requests

from .bandcamp_ratelimit import cooldowns, min_spacing
from .config import BandcampConfig, token_path
from .discovery import ALBUM_PAGE

if TYPE_CHECKING:
    from kamp_core.library import LibraryIndex, Track

logger = logging.getLogger(__name__)

_COLLECTION_URL = "https://bandcamp.com/api/fancollection/1/collection_items"
_HIDDEN_URL = "https://bandcamp.com/api/fancollection/1/hidden_items"
# Items per collection-API page. This is the single biggest lever on Bandcamp
# request volume: a "collection walk" is not one request, it is
# ceil(collection_size / this) POSTs against the endpoint Bandcamp rate-limits
# hardest — at 20, an 800-album collection cost ~40 POSTs *per walk*, which is
# the volume that kept the download queue in 429 (KAMP-639). Verified against
# the live API that it honours count=20/50/100/200, returning exactly that many
# items and their matching redownload_urls; 100 keeps responses small enough to
# stay well inside the proxy relay's body cap and timeout while cutting an
# 800-album walk from ~40 requests to 8.
_COLLECTION_PAGE_BATCH = 100

# How long to leave a release alone after its album page refused us (KAMP-738).
# A private release gifted to pre-order buyers 404s even for the fan who owns
# it, and because a trackless album always satisfies `is_new_album`, the stream
# sync would spend a paced album-page request re-confirming that on every sync
# forever. A week is long enough to stop being a cost and short enough that a
# release later made public is picked up without the user doing anything.
_UNFETCHABLE_RETRY_SECONDS = 7 * 24 * 60 * 60.0

# Realistic browser User-Agent — Bandcamp rejects obvious bot strings.
_UA = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/124.0.0.0 Safari/537.36"
)

# URL of the kamp server's Bandcamp HTTP proxy relay endpoint.
_PROXY_FETCH_URL = "http://127.0.0.1:47483/api/v1/bandcamp/proxy-fetch"


def _read_auth_token() -> str | None:
    """Return the shared-secret token written by the daemon on startup, or None."""
    try:
        return token_path().read_text().strip()
    except OSError:
        return None


def _is_frozen() -> bool:
    """Return True when running inside a PyInstaller bundle.

    PyInstaller sets sys.frozen = True in the bundled executable.  We use this
    to switch from direct requests (dev) to the Electron proxy relay (built app)
    so that bandcamp.com traffic goes through Chromium's TLS stack instead of
    PyInstaller's bundled OpenSSL, which Cloudflare flags.
    """
    return bool(getattr(sys, "frozen", False))


def _needs_proxy_session() -> bool:
    """Return True when bandcamp.com requests must route through Electron.

    Two situations require the proxy:

    * **Bundled app (any OS):** PyInstaller ships its own OpenSSL whose JA3/JA4
      fingerprint Cloudflare flags as non-browser.  See KAMP-127.
    * **Windows dev:** the Python 3.11 .venv on Windows links against an
      OpenSSL build whose fingerprint Cloudflare also flags.  This is **not**
      hypothetical -- the previous "dev mode is safe" assumption only held on
      macOS, where dev Python uses the system SecureTransport / LibreSSL.
      See KAMP-290.

    macOS and Linux dev continue to use a direct ``requests.Session``.
    """
    return _is_frozen() or sys.platform == "win32"


class _ProxyResponse:
    """Minimal requests.Response lookalike backed by a proxy-fetch result.

    Returned by _ProxySession so call sites in bandcamp.py work without
    modification regardless of whether we are in dev or bundled mode.
    """

    def __init__(
        self,
        status_code: int,
        text: str,
        content_type: str,
        url: str | None = None,
    ) -> None:
        self.status_code = status_code
        self.text = text
        self.content_type = content_type
        self.url = url
        self.ok = 200 <= status_code < 300

    def json(self) -> Any:
        return json.loads(self.text)

    def raise_for_status(self) -> None:
        if not self.ok:
            raise _requests.HTTPError(f"HTTP {self.status_code}")


class _ProxySession:
    """Drop-in replacement for requests.Session that routes via Electron's net module.

    Used when running inside the PyInstaller bundle, where the bundled OpenSSL
    has a different TLS fingerprint (JA3/JA4) that Cloudflare flags for
    bandcamp.com requests.  Requests are forwarded to the local kamp server's
    proxy-fetch endpoint; Electron picks them up, executes them via net.fetch
    (Chromium network stack, which holds cf_clearance), and posts results back.

    Only GET and POST are needed by bandcamp.py.  The ``stream`` and
    ``allow_redirects`` kwargs accepted by requests.Session are silently
    consumed — Electron follows redirects automatically.

    *session_data* is the stored Bandcamp session.  Electron does not need it
    (the proxy-fetch handler pulls cookies from the daemon on every call), but
    the CDN download leg does — see :func:`_cdn_download_session`.
    """

    def __init__(self, session_data: dict[str, Any] | None = None) -> None:
        self.headers: dict[str, str] = {"User-Agent": _UA}
        # cookies is not used — Electron's session.defaultSession holds them.
        self.cookies: Any = None
        self.session_data: dict[str, Any] = session_data or {}

    def _fetch(
        self,
        method: str,
        url: str,
        *,
        headers: dict[str, str] | None = None,
        json: Any = None,
        data: Any = None,
        timeout: int | float = 30,
        **_kwargs: Any,
    ) -> _ProxyResponse:
        req_headers = dict(self.headers)
        if headers:
            req_headers.update(headers)
        body: str | None = None
        if json is not None:
            req_headers.setdefault("Content-Type", "application/json")
            body = _json_dumps(json)
        elif data is not None:
            # Form encoding, which Bandcamp's collect_item_cb / uncollect_item_cb
            # require: the identical call with a JSON body answers HTTP 200
            # carrying an InsistError about a missing crumb (KAMP-644).
            #
            # The relay carries this fine — the wire format is
            # {url, method, headers, body} with the content type riding in
            # headers, and server.py, kampAPI.ts and index.ts all forward both
            # verbatim. Nothing else needed changing; the recon's claim that the
            # server model and the Electron handler also needed extending was
            # measured against a spike helper that had no form path at all.
            #
            # setdefault, not assignment: headers= was merged above, so a caller
            # that supplied its own content type should keep it.
            req_headers.setdefault("Content-Type", "application/x-www-form-urlencoded")
            body = _urlencode(data)

        # The proxy relay chain adds significant latency: the request goes
        # subprocess → server → WS → Electron → net.fetch(bandcamp.com) → back.
        # net.fetch on a real Bandcamp API call can take 10–20s on a slow
        # connection, so the outer timeout must be considerably larger than the
        # inner one.  2× + 10s gives ≥50s headroom for a 20s inner timeout.
        proxy_timeout = float(timeout) * 2 + 10
        kamp_token = _read_auth_token()
        post_headers = {"X-Kamp-Token": kamp_token} if kamp_token else None
        resp = _requests.post(
            _PROXY_FETCH_URL,
            json={"url": url, "method": method, "headers": req_headers, "body": body},
            headers=post_headers,
            timeout=proxy_timeout,
        )
        resp.raise_for_status()
        # Named `result`, not `data`: the request body kwarg is now called `data`,
        # the same shadowing hazard the _json_dumps alias above exists for.
        result: dict[str, Any] = resp.json()
        status = result["status"]
        if status >= 400:
            # Log what Bandcamp actually said. A 429 surfaced only as
            # "Album download failed: HTTP 429" tells us nothing about WHICH
            # limit was hit or whether a Retry-After was offered, which is how
            # rate-limit debugging kept turning into guesswork (KAMP-639).
            logger.warning(
                "relayed %s %s -> HTTP %d (%s) body=%.300r",
                method,
                url,
                status,
                result.get("content_type", "?"),
                result.get("body", ""),
            )
        return _ProxyResponse(
            status_code=status,
            text=result["body"],
            content_type=result.get("content_type", "text/html"),
            url=result.get("url"),
        )

    def get(self, url: str, **kwargs: Any) -> _ProxyResponse:
        return self._fetch("GET", url, **kwargs)

    def post(self, url: str, **kwargs: Any) -> _ProxyResponse:
        return self._fetch("POST", url, **kwargs)


# Aliased because _ProxySession._fetch shadows both names with its own kwargs.
_json_dumps = json.dumps
_urlencode = urllib.parse.urlencode

# Union type accepted by all internal helpers that take an HTTP session.
_AnySession = Union[_requests.Session, _ProxySession]


class CookieError(Exception):
    pass


class BandcampAPIError(Exception):
    pass


class RateLimited(BandcampAPIError):
    """Bandcamp answered 429 (KAMP-729).

    A subclass of BandcampAPIError so existing handlers keep catching it, but
    distinguishable so the stream sync can pause and retry the same album
    instead of skipping it. The limit is account-wide, not per-album, so
    skipping and moving on just burns the next album's attempt too.
    """


class NeedsLoginError(Exception):
    """Raised when no valid Bandcamp session exists.

    The caller should trigger the Electron BrowserWindow login flow and retry.
    """


def _parse_purchased(s: str | None) -> float | None:
    """Parse a Bandcamp 'purchased' GMT string to a Unix timestamp.

    Returns None on any parse failure so callers fall back to time.time().
    """
    if not s:
        return None
    try:
        return email.utils.parsedate_to_datetime(s).timestamp()
    except Exception:
        return None


def _int_or_none(value: Any) -> int | None:
    """Coerce a collection-payload field to int, or None when it is absent/junk.

    Bandcamp returns null for plenty of per-item fields, and a bad value must
    not take a sync down over something as peripheral as an art id.
    """
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


# ---------------------------------------------------------------------------
# Public entry points
# ---------------------------------------------------------------------------


def mark_collection_synced(
    bc_config: BandcampConfig,
    index: "LibraryIndex",
) -> int:
    """Record every item in the Bandcamp collection as already downloaded.

    Writes *new* sale_item_ids to bandcamp_collection with mode='local' and
    synced_at=now without downloading anything.  Returns the number of new items marked.

    Rows that already exist are refreshed (title, artist, url, tralbum_id,
    synced_at) but keep their mode, added_at and num_streamable_tracks. That
    is not politeness, it is the KAMP-737 invariant: this function cannot
    trust its caller, because ``mark_synced`` is public extension API
    (``kamp_daemon/ext/abc.py``) and any extension holding ``core.syncer``
    reaches it without passing sync_once's first-run guard. A dev build
    invoked it against a production DB and flattened 833 rows — every mode to
    'local', every added_at to 0, every watermark to 0 — and because the
    streaming sync skips mode='local' before it can reclassify anything, a
    pre-order flattened that way never recovers.
    """
    session_data = _ensure_session(bc_config, index)
    session = _make_requests_session(session_data)
    fan_id, username = _get_fan_info(session)
    if not username:
        # Read from the logout cookie at login; the cookie itself is not kept.
        username = str(session_data.get("username") or "")
    _store_username_in_session(username, session_data, index)
    collection = _fetch_collection(fan_id, session, index)

    state = index.get_collection_state()
    newly_marked = 0
    now = time.time()
    for item in collection:
        key = str(item["sale_item_id"])
        is_new = key not in state
        if is_new:
            newly_marked += 1
        if is_new:
            # An unreleased pre-order cannot have been "already downloaded", so
            # it is recorded as what it is rather than as owned.
            mode = "preorder" if item.get("is_preorder") else "local"
            # 0 is the deliberate, permanent "you already owned this at first
            # run" marker that Discovery Crate purchase attribution keys on
            # exactly (see _ATTRIBUTABLE_SQL's added_at > 0 clause).
            added_at: float | None = 0
            # KAMP-544 watermark: "this many tracks were streamable when we
            # last reconciled". Marking the collection synced asserts we are
            # current, so the API's count is the honest starting value.
            streamable: int | None = int(item.get("num_streamable_tracks") or 0)
        else:
            # Preserve, don't assert — all three columns. added_at=None makes
            # the MIN() merge a no-op where 0 would floor a real purchase date
            # permanently, and leaving the watermark alone matters twice over:
            # raising it here without downloading anything would mask a
            # genuine incremental release, so the pre-order would never
            # re-download.
            mode = state[key]
            added_at = None
            streamable = None
        index.upsert_collection_item(
            key,
            mode=mode,
            item_type=str(item.get("sale_item_type", "p")),
            band_name=str(item.get("band_name", "")),
            item_title=str(item.get("item_title", "")),
            album_url=str(item.get("item_url", "")),
            tralbum_id=str(item.get("tralbum_id", "")),
            synced_at=now,
            added_at=added_at,
            num_streamable_tracks=streamable,
        )

    logger.info(
        "Marked %d item(s) as synced (%d already recorded). "
        "Future `sync` runs will only download new purchases.",
        newly_marked,
        len(collection) - newly_marked,
    )
    return newly_marked


def sync_new_purchases(
    bc_config: BandcampConfig,
    watch_dir: Path,
    index: "LibraryIndex",
    status_callback: Callable[[str], None] | None = None,
) -> list[Path]:
    """Download any purchases not yet recorded in bandcamp_collection to *watch_dir*.

    An item is considered new if it has no row in bandcamp_collection, or its
    row has mode != 'local' (e.g. 'preorder' that has since become available).
    Items with mode='remote' are skipped (stream-only, not downloaded).
    Returns a list of paths to the downloaded ZIP files.
    """
    session_data = _ensure_session(bc_config, index)
    session = _make_requests_session(session_data)
    fan_id, username = _get_fan_info(session)
    if not username:
        # Read from the logout cookie at login; the cookie itself is not kept.
        username = str(session_data.get("username") or "")
    _store_username_in_session(username, session_data, index)
    logger.info("Fetched fan_id=%s for user %r", fan_id, username)

    state = index.get_collection_state()
    # Stored num_streamable_tracks for albums currently in preorder state, used to
    # detect when new tracks have been released without re-downloading unnecessarily.
    streamable_counts = index.get_collection_streamable_counts()
    collection = _fetch_collection(fan_id, session, index)

    new_items = [
        item
        for item in collection
        if state.get(str(item["sale_item_id"])) != "local"
        and state.get(str(item["sale_item_id"])) != "remote"
    ]

    # Refresh metadata (band_name, album_url, tralbum_id) for all fetched items,
    # not just new ones.  Existing rows may have been created before KAMP-382
    # started populating these fields; synced_at is preserved via COALESCE.
    for item in collection:
        sid = item.get("sale_item_id")
        if sid is None:
            continue
        key = str(sid)
        if key in state and key not in {str(i["sale_item_id"]) for i in new_items}:
            index.upsert_collection_item(
                key,
                mode=state[key],
                item_type=str(item.get("sale_item_type", "p")),
                band_name=str(item.get("band_name", "")),
                item_title=str(item.get("item_title", "")),
                album_url=str(item.get("item_url", "")),
                tralbum_id=str(item.get("tralbum_id", "")),
                synced_at=None,  # COALESCE preserves existing synced_at
                added_at=_parse_purchased(item.get("purchased")),
            )

    if not new_items:
        logger.info("No new purchases to download.")
        return []

    logger.info("%d new purchase(s) to download.", len(new_items))

    watch_dir.mkdir(parents=True, exist_ok=True)

    downloaded: list[Path] = []
    enqueued = 0  # regular purchases handed to the persistent download queue
    download_index = 0  # throttle counter for inline preorder download-page requests
    for item in new_items:
        sid = str(item.get("sale_item_id", ""))
        band_name = str(item.get("band_name", ""))
        item_title = str(item.get("item_title", ""))
        album_url = str(item.get("item_url", ""))
        is_preorder = bool(item.get("is_preorder"))
        api_streamable = int(item.get("num_streamable_tracks") or 0)
        stored_streamable = streamable_counts.get(sid, 0)

        if not item.get("redownload_url"):
            # No download URL at all — genuine edge case (not a normal pre-order).
            # Log a warning; nothing to download or index.
            logger.warning(
                "No redownload_url for %r by %r (sale_item_id=%s) — skipping.",
                item_title,
                band_name,
                sid,
            )
            continue

        if (
            is_preorder
            and state.get(sid) == "preorder"
            and api_streamable <= stored_streamable
        ):
            # Pre-order re-sync with no new tracks — skip download, just refresh metadata.
            logger.debug(
                "Pre-order %r by %r unchanged (num_streamable_tracks=%d) — skipping re-download.",
                item_title,
                band_name,
                api_streamable,
            )
            index.upsert_collection_item(
                sid,
                mode="preorder",
                item_type=str(item.get("sale_item_type", "p")),
                band_name=band_name,
                item_title=item_title,
                album_url=album_url,
                tralbum_id=str(item.get("tralbum_id", "")),
                synced_at=None,
                added_at=_parse_purchased(item.get("purchased")),
                num_streamable_tracks=api_streamable,
            )
            continue

        try:
            if is_preorder:
                # Pre-order with newly-released tracks: download inline and keep
                # 'preorder' mode. Kept off the persistent queue (KAMP-565) so the
                # KAMP-544 resurface bookkeeping — mode preservation and the
                # num_streamable_tracks watermark — stays exactly as-is; the generic
                # queue path (download_single_album) would flip it to 'local'.
                if download_index > 0:
                    time.sleep(1)  # throttle download-page requests vs 429s
                download_index += 1
                if status_callback:
                    status_callback(f"{item_title} by {band_name}")
                path = _download_item(item, bc_config, watch_dir, session)
                downloaded.append(path)
                index.upsert_collection_item(
                    sid,
                    mode="preorder",
                    item_type=str(item.get("sale_item_type", "p")),
                    band_name=band_name,
                    item_title=item_title,
                    album_url=album_url,
                    tralbum_id=str(item.get("tralbum_id", "")),
                    synced_at=time.time(),
                    added_at=_parse_purchased(item.get("purchased")),
                    num_streamable_tracks=api_streamable,
                )
                # KAMP-523: hand the download's identity to the ingest pipeline.
                index.add_pending_ingest(
                    str(path), str(sid), str(item.get("tralbum_id", ""))
                )
                logger.info(
                    "Downloaded pre-order: %s (streamable_tracks=%d)",
                    path.name,
                    api_streamable,
                )
            else:
                # Regular new purchase: enqueue for the persistent download queue
                # (KAMP-565). Record the collection row as 'remote' (owned, not yet
                # local) so a re-sync skips it while queued and the worker's
                # download_single_album can flip it to 'local' after downloading.
                index.upsert_collection_item(
                    sid,
                    mode="remote",
                    item_type=str(item.get("sale_item_type", "p")),
                    band_name=band_name,
                    item_title=item_title,
                    album_url=album_url,
                    tralbum_id=str(item.get("tralbum_id", "")),
                    synced_at=time.time(),
                    added_at=_parse_purchased(item.get("purchased")),
                    num_streamable_tracks=api_streamable,
                )
                index.enqueue_download(
                    sid,
                    album_name=item_title,
                    album_artist=band_name,
                    artwork_ref=str(item.get("item_art_url", "") or ""),
                    # KAMP-575: persist the download-page link (already embedded in
                    # this collection item) so the worker needn't re-fetch the whole
                    # collection per item at download time.
                    redownload_url=item.get("redownload_url"),
                )
                enqueued += 1
                if status_callback:
                    status_callback(f"Queued {item_title} by {band_name}")
                logger.info("Queued for download: %r by %r", item_title, band_name)
        except Exception as exc:
            logger.error(
                "Failed to handle %r by %r: %s",
                item_title,
                band_name,
                exc,
            )

    if enqueued:
        logger.info("Enqueued %d new purchase(s) for download.", enqueued)
    return downloaded


# Give up on a walk once the cumulative 429 pause passes this. The ladder alone
# is unbounded: a long walk hitting a limit every few albums could pause for
# hours, and the sync subprocess is NOT a daemon, so multiprocessing joins it at
# interpreter exit with no timeout — an unbounded pause is an unbounded quit
# hang. Partial progress persists and the next poll resumes (KAMP-729).
_MAX_TOTAL_PAUSE_SECONDS = 600.0


class _WalkAborted(Exception):
    """Internal: stop the collection walk and keep the progress made so far."""


class _Pacer:
    """Spaces album-page requests and backs off when Bandcamp answers 429.

    Spacing is not a guess: KAMP-644 measured album pages returning 429 after
    57 requests in 39s (~87/min), and bandcamp_ratelimit pins the safe rate at
    <=40/min with ~2x headroom. The stream sync used to run at roughly 120/min,
    above the measured ceiling, which is why it provoked the 429s it then
    silently skipped (KAMP-729).

    Waits on the stop event where one is available so a quitting daemon does
    not sit out a five-minute cooldown.
    """

    def __init__(
        self,
        *,
        stop_event: Any | None = None,
        status_callback: Callable[[str], None] | None = None,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self._spacing = min_spacing(ALBUM_PAGE)
        self._cooldowns = cooldowns()
        self._status_callback = status_callback
        self._stop_event = stop_event
        self._sleep = sleep
        self._strikes = 0
        self._total_paused = 0.0
        self._first = True

    @property
    def stopping(self) -> bool:
        return self._stop_event is not None and self._stop_event.is_set()

    def _wait(self, seconds: float) -> None:
        # The event's wait IS the sleep when we have one — it returns early on
        # shutdown instead of blocking the subprocess past the parent's exit.
        if self._stop_event is not None:
            self._stop_event.wait(seconds)
        else:
            self._sleep(seconds)

    def wait_turn(self) -> None:
        """Space this request from the previous one."""
        if self._first:
            self._first = False
            return
        self._wait(self._spacing)

    def report_ok(self) -> None:
        """A clean fetch resets the ladder.

        Without this, scattered 429s across a long walk would each cost the
        full escalated pause rather than starting over.
        """
        self._strikes = 0

    def report_rate_limited(self) -> bool:
        """Pause after a 429. False means the walk should give up."""
        if self._strikes >= len(self._cooldowns):
            return False
        pause = self._cooldowns[self._strikes]
        self._strikes += 1
        if self._total_paused + pause > _MAX_TOTAL_PAUSE_SECONDS:
            return False
        self._total_paused += pause
        logger.warning("Bandcamp rate limit hit; pausing the sync for %.0fs.", pause)
        if self._status_callback is not None:
            # A pause with no UI signal gets reported as a hang (KAMP-639).
            self._status_callback(
                f"Rate limited by Bandcamp, resuming in {int(pause)}s…"
            )
        self._wait(pause)
        return not self.stopping


def _fetch_tracks_paced(
    pacer: _Pacer,
    *,
    album_url: str,
    sale_item_id: int,
    band_name: str,
    item_title: str,
    session: "_AnySession",
    date_added: float | None,
    page_out: dict[str, Any],
) -> "list[Track] | None":
    """Fetch an album's tracks, spaced and retried on 429.

    Returns the tracks, or None when this album should be skipped for a reason
    that is actually about this album. Raises _WalkAborted when the rate limit
    is not clearing and the whole walk should stop.

    Retrying the SAME album rather than moving on is the point: a 429 is
    account-wide, so the next album would fail too — and skipping is what left
    roughly half a stale library unindexed (KAMP-729).
    """
    while True:
        pacer.wait_turn()
        if pacer.stopping:
            raise _WalkAborted
        try:
            tracks = fetch_album_tracks(
                album_url,
                sale_item_id,
                band_name,
                item_title,
                session,
                date_added=date_added,
                page_out=page_out,
            )
            pacer.report_ok()
            return tracks
        except RateLimited:
            if not pacer.report_rate_limited():
                raise _WalkAborted from None
        except Exception as exc:
            logger.warning(
                "fetch_album_tracks: skipping tracks for %r by %r (%s): %s",
                item_title,
                band_name,
                album_url,
                exc,
            )
            return None


def sync_collection_stream(
    bc_config: BandcampConfig,
    watch_dir: Path,
    index: "LibraryIndex",
    status_callback: Callable[[str], None] | None = None,
    art_cache_dir: Path | None = None,
    batch_indexed_callback: Callable[[], None] | None = None,
    # Off by default to match tagging.bandcamp_genres (KAMP-642): artist labels
    # are free text, so applying them must be an explicit opt-in.
    apply_bandcamp_genres: bool = False,
    stop_event: Any | None = None,
    sleep: Callable[[float], None] = time.sleep,
) -> tuple[int, int, list[tuple[str, str]]]:
    """Index all Bandcamp purchases as remote rows — no ZIP download.

    For each album, upserts a bandcamp_collection row and fetches the album
    page to create individual track records in the tracks table.  Albums that
    already have tracks in the DB are skipped (their collection row is still
    refreshed) so that incremental syncs remain fast.

    When *art_cache_dir* is provided, album art is prefetched and written to
    ``art_cache_dir/<cache_key>.jpg`` at sync time so the album grid never
    makes on-demand art requests.  The cache key matches the server endpoint's
    key (tralbum_id when available, else sid_<sale_item_id>).  Art fetch
    failures are best-effort — a warning is logged and sync continues.

    Returns (album_count, track_count, new_album_keys), where new_album_keys are the
    (album_artist, album) tuples of albums indexed for the first time this run
    (KAMP-618: the set to auto-enrich with Last.fm genres).
    """
    session_data = _ensure_session(bc_config, index)
    session = _make_requests_session(session_data)
    fan_id, username = _get_fan_info(session)
    if not username:
        # Read from the logout cookie at login; the cookie itself is not kept.
        username = str(session_data.get("username") or "")
    _store_username_in_session(username, session_data, index)
    logger.info("Fetched fan_id=%s for user %r", fan_id, username)

    collection = _fetch_collection(fan_id, session, index)
    # Load existing state so we never overwrite a locally-downloaded album
    # (mode='local') with mode='remote'.  Local albums were processed by the
    # download pipeline and already have their tracks in the tracks table.
    existing_state = index.get_collection_state()
    # KAMP-738: releases whose album page refused us recently. Re-fetching one
    # costs a paced request against the endpoint family that rate-limits
    # hardest and can only fail again, so they are skipped until the retry
    # window lapses.
    unfetchable = index.unfetchable_pages()
    album_count = 0
    track_count = 0
    # (album_artist, album) of albums newly indexed this run — the streaming-add
    # Last.fm genre-enrichment set (KAMP-618).
    new_album_keys: list[tuple[str, str]] = []
    pacer = _Pacer(stop_event=stop_event, status_callback=status_callback, sleep=sleep)
    for item in collection:
        sid = item.get("sale_item_id")
        if sid is None:
            continue

        # Skip albums the user already has locally — do not demote to remote.
        if existing_state.get(str(sid)) == "local":
            continue

        band_name = str(item.get("band_name", ""))
        item_title = str(item.get("item_title", ""))
        album_url = str(item.get("item_url", ""))
        current_mode = existing_state.get(str(sid))
        is_preorder_already = current_mode == "preorder"
        # Use is_preorder from the API as the authoritative signal when available.
        api_says_preorder = bool(item.get("is_preorder"))

        # Receives art_id from the album page when we fetch it, so the art
        # prefetch below does not have to fetch the same page again (KAMP-729).
        page_data: dict[str, Any] = {}

        if status_callback:
            status_callback(f"{item_title} by {band_name}")

        # Preserve 'preorder' mode; also respect API's is_preorder on first sync.
        upsert_mode = (
            "preorder" if (is_preorder_already or api_says_preorder) else "remote"
        )
        index.upsert_collection_item(
            str(sid),
            mode=upsert_mode,
            item_type=str(item.get("sale_item_type", "p")),
            band_name=band_name,
            item_title=item_title,
            album_url=album_url,
            tralbum_id=str(item.get("tralbum_id", "")),
            synced_at=time.time(),
            added_at=_parse_purchased(item.get("purchased")),
            # KAMP-738: the collection payload already carries the art id, and
            # storing it is the only way artwork survives for a release whose
            # album page 404s -- every other art path scrapes that page.
            art_id=_int_or_none(item.get("item_art_id")),
        )
        album_count += 1

        # Correct date_added for existing remote tracks so the purchase date —
        # not the sync timestamp — drives the new-arrival highlight.
        purchased_ts = _parse_purchased(item.get("purchased"))
        if purchased_ts is not None:
            index.update_remote_track_date_added(str(sid), purchased_ts)

        # Fetch track metadata for new albums, pre-order albums, or albums whose
        # remote tracks still carry year-only release_date strings (backfill for
        # tracks indexed before KAMP-513).  Pre-orders are always re-inspected so
        # newly released tracks and full-release transitions are caught.
        needs_backfill = index.has_remote_tracks_needing_date_backfill(str(sid))
        # KAMP-618: a truly new album (no prior remote tracks) is a candidate for
        # auto Last.fm genre enrichment; pre-order/backfill re-inspections of existing
        # albums are not (they're already in the library).
        is_new_album = not index.has_remote_album_tracks(str(sid))
        # KAMP-682: a release bought twice returns a second sale item for the
        # same tralbum_id. Keyed on sale_item_id alone that looks brand new, and
        # the fetch below ingests a whole duplicate track set. This gates the
        # FETCH rather than just is_new_album, because is_new_album is one of
        # four disjuncts — a re-purchased pre-order would sail straight past it
        # and upsert_many would run anyway.
        # is_new_album means this sale item has no tracks of its OWN, so if the
        # release-wide check still finds some, a sibling sale item owns them.
        # Scoping it this way keeps pre-order re-inspection and date backfill
        # working for the surviving sale item, which does have its own tracks.
        is_duplicate_release = is_new_album and index.has_remote_album_tracks(
            str(sid), tralbum_id=str(item.get("tralbum_id", ""))
        )
        # KAMP-738: a page that 404d recently gets one retry per window, not one
        # per sync. Without this a private release is re-fetched forever,
        # because a trackless album always satisfies is_new_album.
        failed_at = unfetchable.get(str(sid))
        page_known_bad = (
            failed_at is not None
            and (time.time() - failed_at) < _UNFETCHABLE_RETRY_SECONDS
        )
        if (
            album_url
            and not is_duplicate_release
            and not page_known_bad
            and (
                is_preorder_already
                or api_says_preorder
                or is_new_album
                or needs_backfill
            )
        ):
            # KAMP-544: snapshot how many streamable tracks this album has BEFORE
            # the re-sync. If it rises, a pre-order gained a newly-released track
            # (incremental release or full graduation) and the album should jump
            # back to the top of "date added" with the new-arrival highlight.
            # Read outside the retry: re-reading it after a partial write would
            # misfire the bump below.
            available_before = index.count_available_remote_tracks(str(sid))
            try:
                tracks = _fetch_tracks_paced(
                    pacer,
                    album_url=album_url,
                    sale_item_id=int(sid),
                    band_name=band_name,
                    item_title=item_title,
                    session=session,
                    date_added=purchased_ts,
                    page_out=page_data,
                )
                if tracks:
                    # The page answered, so forget any past refusal — a release
                    # made public again must not stay skipped.
                    index.clear_page_unfetchable(str(sid))
                else:
                    index.mark_page_unfetchable(str(sid), time.time())
                if not tracks and is_new_album:
                    # KAMP-738: the page gave us nothing and we hold no tracks
                    # for this release. For a private release gifted to
                    # pre-order buyers that is permanent — item_url 404s even
                    # for the fan who owns it, and no other route exposes the
                    # track list. Record the album from the collection metadata
                    # we already have so the user can at least see what they
                    # own and reach the download action, rather than the album
                    # silently not existing.
                    # No release_date: the collection payload carries none for
                    # these items (only `purchased` and `updated`), and the one
                    # place that would have it is the page we cannot read.
                    stub_id = index.ensure_album_stub(
                        str(sid),
                        album_artist=band_name,
                        album=item_title,
                    )
                    if stub_id is not None:
                        # Deliberately NOT added to new_album_keys: that list
                        # drives KAMP-618 Last.fm genre enrichment, and there
                        # are no tracks here to carry genres.
                        # Tell the running UI, exactly as an indexed batch does.
                        # Without this the stub reaches the database and the
                        # open app never refetches, so the album stays
                        # invisible until a restart -- which looks identical to
                        # the bug this is fixing.
                        if batch_indexed_callback:
                            batch_indexed_callback()
                if tracks:
                    # KAMP-588: cache the album's Bandcamp tags so a later download
                    # can stamp them into the files (and KAMP-591 has a fast path).
                    # All tracks share the album keywords. Cache BEFORE any strip
                    # below so the labels persist even when applying them is off.
                    index.set_collection_keywords(str(sid), tracks[0].genres)
                    # Apply Bandcamp labels as genres ONLY on an album's first index.
                    # When the toggle is off, or on any later re-sync (pre-order
                    # re-inspection / date backfill of an album we already have),
                    # strip them before upsert so upsert_many's empty-incoming skip
                    # preserves the user's genre edits (KAMP-604). The keyword cache
                    # above still holds the labels for an explicit re-trigger (the
                    # KAMP-591 genre backfill) or a later toggle-on.
                    if not apply_bandcamp_genres or not is_new_album:
                        for _t in tracks:
                            _t.genres = []
                    # KAMP-812: a release played from the wishlist before it
                    # was bought already has track rows. Move them onto the
                    # owned URIs first, so the upsert updates them (same ids,
                    # plays and playlist entries) instead of forking a twin.
                    # Only here, once the page answered: promoted tracks with
                    # no album to join would stop is_new_album firing again.
                    if is_new_album:
                        index.promote_wishlist_tracks(
                            str(sid),
                            str(item.get("tralbum_id", "")),
                            # The collection API's items share the wishlist's
                            # shape; an album unless it says otherwise.
                            str(item.get("tralbum_type") or "a"),
                            purchased_ts,
                        )
                    index.upsert_many(tracks)
                    track_count += len(tracks)
                    if is_new_album:
                        new_album_keys.append((band_name, item_title))
                    logger.debug(
                        "Indexed %d track(s) for %r by %r",
                        len(tracks),
                        item_title,
                        band_name,
                    )
                    if batch_indexed_callback:
                        batch_indexed_callback()
                    # Update pre-order mode from the tracks that aren't out yet.
                    # Not every unavailable track: one the artist won't stream
                    # is never coming, so it mustn't make the album a pre-order
                    # (KAMP-805). The page says which is which; a caller whose
                    # page_out wasn't filled falls back to the old reading.
                    has_unreleased = page_data.get(
                        "has_unreleased", any(not t.is_available for t in tracks)
                    )
                    if has_unreleased:
                        index.set_collection_item_mode(str(sid), "preorder")
                    elif is_preorder_already:
                        # All tracks are now released — graduate to normal remote.
                        index.set_collection_item_mode(str(sid), "remote")
                    # KAMP-544: re-surface the album when it gained streamable
                    # tracks. The `available_before > 0` guard skips the first-ever
                    # index of an album (0 -> N) — that album is already new by its
                    # date_added; only a *subsequent* increase is a re-arrival.
                    available_after = index.count_available_remote_tracks(str(sid))
                    if available_before > 0 and available_after > available_before:
                        index.bump_album_new_content(str(sid), time.time())
            except _WalkAborted:
                logger.warning(
                    "Stream sync stopped early: Bandcamp is still rate limiting. "
                    "%d album(s) indexed so far; the next sync resumes from here.",
                    album_count,
                )
                break
            except Exception as exc:
                logger.warning(
                    "fetch_album_tracks: skipping tracks for %r by %r (%s): %s",
                    item_title,
                    band_name,
                    album_url,
                    exc,
                )

        # Prefetch art into the local cache so the album grid renders without
        # on-demand Bandcamp requests.  Cache key matches the server endpoint.
        if album_url and art_cache_dir is not None:
            tralbum = str(item.get("tralbum_id", ""))
            cache_key = tralbum if tralbum else f"sid_{sid}"
            cache_path = art_cache_dir / f"{cache_key}.jpg"
            if not cache_path.exists():
                # Prefer the page's art_id when we parsed one, else the id the
                # collection payload already gave us (KAMP-738) — which is the
                # only one available for a private release whose page 404s, and
                # which also spares an album-page fetch for everything else.
                art_id = page_data.get("art_id")
                if art_id is None:
                    art_id = _int_or_none(item.get("item_art_id"))
                # With an art_id in hand the only request is to the art CDN,
                # which is a different host and not what rate-limits — so it
                # needs no album-page spacing. Without one we fall back to
                # fetching the page, which does.
                if art_id is None:
                    pacer.wait_turn()
                try:
                    data = fetch_album_art_bytes(album_url, session_data, art_id=art_id)
                    if data:
                        art_cache_dir.mkdir(parents=True, exist_ok=True)
                        cache_path.write_bytes(data)
                except RateLimited:
                    # Art is cosmetic and the endpoint serves it on demand
                    # later, so this does not retry — but it must still cost a
                    # strike, or the walk keeps provoking the limit.
                    logger.warning(
                        "art prefetch rate limited for %r by %r", item_title, band_name
                    )
                    if not pacer.report_rate_limited():
                        logger.warning(
                            "Stream sync stopped early: Bandcamp is still rate "
                            "limiting. %d album(s) indexed so far.",
                            album_count,
                        )
                        break
                except Exception as exc:
                    logger.warning(
                        "art prefetch failed for %r by %r: %s",
                        item_title,
                        band_name,
                        exc,
                    )

    logger.info(
        "Stream sync complete: %d album(s), %d track(s) indexed as remote.",
        album_count,
        track_count,
    )
    return album_count, track_count, new_album_keys


def download_single_album(
    bc_config: BandcampConfig,
    watch_dir: Path,
    index: "LibraryIndex",
    sale_item_id: str,
    status_callback: Callable[[str], None] | None = None,
    on_progress: Callable[[int, int], None] | None = None,
) -> Path:
    """Download one Bandcamp purchase to *watch_dir* by its *sale_item_id*.

    Authenticates, resolves the signed download URL for this specific item,
    downloads the ZIP, updates bandcamp_collection.mode to 'local', and sets
    tracks.source to 'local' on the existing remote track rows.

    Returns the path to the downloaded ZIP.  Raises ``BandcampAPIError`` if
    the item is not found in the collection or cannot be downloaded.
    """
    if status_callback:
        status_callback(f"Downloading album {sale_item_id}…")

    session_data = _ensure_session(bc_config, index)
    session = _make_requests_session(session_data)

    # KAMP-575 fast path: if the queue row carries the download-page link captured
    # at enqueue time, reuse it and skip the collection fetch entirely (the per-item
    # re-fetch was the 429 storm). No _get_fan_info either — that call hits
    # collection_summary, which we no longer need. The item dict is reconstructed
    # from local DB: band_name/item_title from the row's album snapshot (stored
    # verbatim at enqueue), tralbum_id from the collection ledger. On any failure
    # the item is marked failed (which NULLs the stored URL), so a retry re-fetches.
    queue_row = index.get_download_item(sale_item_id)
    stored_url = queue_row.get("redownload_url") if queue_row else None
    item: dict[str, Any] | None = None

    if stored_url:
        ledger = index.get_collection_item(sale_item_id) or {}
        item = {
            "sale_item_id": int(sale_item_id),
            "redownload_url": stored_url,
            "band_name": (queue_row or {}).get("album_artist")
            or ledger.get("band_name")
            or "Unknown Artist",
            "item_title": (queue_row or {}).get("album_name")
            or ledger.get("item_title")
            or "Unknown Album",
            "tralbum_id": ledger.get("tralbum_id", ""),
        }
    else:
        # Fallback (no stored URL — e.g. a REST-enqueued item, or a healed retry).
        # Use the same collection API path that sync_new_purchases uses.
        # _fetch_collection paginates the full collection and embeds redownload_url
        # (from each page's redownload_urls dict) directly into every item dict.
        # _get_download_links (HTML scrape) only shows recent purchases on the
        # profile page and misses items outside the visible scroll window.
        fan_id, _ = _get_fan_info(session)
        if status_callback:
            status_callback(f"Fetching collection for {sale_item_id}…")
        collection = _fetch_collection(fan_id, session, index)
        # The walk already holds every queued item's URL: keep them, so the rest
        # of the queue downloads via the fast path and the size backfill has
        # something to probe (KAMP-637).
        store_queued_redownload_urls(index, collection)

        target_id = int(sale_item_id)
        item = next((i for i in collection if i.get("sale_item_id") == target_id), None)
        if item is None or not item.get("redownload_url"):
            raise BandcampAPIError(
                f"No download link found for sale_item_id={sale_item_id} "
                f"(item not in collection or redownload_url missing)"
            )

    if status_callback:
        status_callback(f"Downloading album {sale_item_id}…")

    watch_dir.mkdir(parents=True, exist_ok=True)
    dest = _download_item(item, bc_config, watch_dir, session, on_progress=on_progress)

    # Mark the collection item as locally downloaded. The remote track rows
    # (bandcamp:// file_path) are left in place — a library rescan triggered
    # by the file watcher will add local tracks, and the albums/tracks queries
    # deduplicate by preferring non-bandcamp:// records when both exist.
    index.set_collection_item_mode(sale_item_id, "local")
    # KAMP-523: record the download → pipeline provenance handoff (see
    # sync_new_purchases for the rationale).
    index.add_pending_ingest(str(dest), sale_item_id, str(item.get("tralbum_id", "")))

    if status_callback:
        status_callback("")
    return dest


# ---------------------------------------------------------------------------
# Session management
# ---------------------------------------------------------------------------


def _ensure_session(bc_config: BandcampConfig, index: "LibraryIndex") -> dict[str, Any]:
    """Return valid session data for the Bandcamp account.

    Reads from the DB and validates; if absent or expired, raises
    ``NeedsLoginError`` so the caller can trigger the Electron BrowserWindow
    login flow.
    """
    data = index.get_session("bandcamp")
    if data is not None and _validate_session(data):
        return data

    if data is not None:
        logger.info("Bandcamp session expired — clearing session and prompting login.")
        index.clear_session("bandcamp")
    else:
        # get_session returns None for two distinct reasons: credentials are
        # genuinely absent, OR the keychain was unreachable (already logged as
        # WARNING by get_session). Either way, prompt for login.
        logger.info("No Bandcamp session available — login required.")

    raise NeedsLoginError(
        "No valid Bandcamp session. "
        "Click Login in the kamp menu bar to authenticate."
    )


def _make_requests_session(
    session_data: dict[str, Any],
) -> Union[_requests.Session, _ProxySession]:
    """Build an HTTP session authenticated with cookies from *session_data*.

    Returns a :class:`_ProxySession` (routing through Electron's ``net``
    module, i.e. Chromium TLS with a real browser fingerprint) when
    :func:`_needs_proxy_session` reports True -- that covers the
    PyInstaller bundle on every OS plus Windows dev, where the .venv
    Python's OpenSSL is also fingerprinted by Cloudflare.  Otherwise
    returns a plain :class:`requests.Session` with the cookies loaded
    directly from *session_data*.
    """
    if _needs_proxy_session():
        # Electron's session.defaultSession does *not* need to be pre-populated
        # with cookies: the proxy-fetch handler in kamp_ui/src/main/index.ts
        # pulls them from the daemon's session storage on every call.  The
        # session data still rides along for the CDN leg (_cdn_download_session).
        return _ProxySession(session_data)

    return _cookie_session(session_data)


#: The only Bandcamp cookies kamp persists (KAMP-746).  Anything else the login
#: window collected — analytics/ad pixels, consent and cart state, and any name
#: Bandcamp adds later — is dropped, so this is an allowlist, not a blocklist.
#:
#: Derived by scripts/probe_bandcamp_cookies.py, which replays a stored jar
#: with one cookie removed at a time against collection_summary, a count=1
#: collection_items page, a redownload page and a popplers5 CDN fetch:
#:
#:   identity      required — the only cookie the server checks; without it
#:                 collection_summary answers 200 with no fan_id.  It alone
#:                 passes all four legs.
#:   js_logged_in  not checked by Bandcamp, but _validate_session refuses a
#:                 jar without js_logged_in=1 before it touches the network,
#:                 so dropping it would log the user out silently.
#:
#: Deliberately excluded:
#:   logout        only ever a username source; the username is read from it
#:                 at login (store_login_session) and kept in session_data.
#:   BACKENDID3    backend affinity; the probe passed every leg without it.
#:   cf_clearance, __cf_bm
#:                 Cloudflare state bound to the browser that earned it (UA,
#:                 IP, TLS fingerprint), so useless to requests; __cf_bm is
#:                 stale within ~30 minutes.  Chromium keeps and refreshes its
#:                 own copies, and persisting them would make the relay inject
#:                 a stale value over the live one and then delete it.
#:
#: Re-run the probe before adding a name here: a list that is too tight fails
#: as a silent logout, not an error.
AUTH_COOKIE_NAMES: frozenset[str] = frozenset({"identity", "js_logged_in"})


def filter_session_cookies(session_data: dict[str, Any]) -> dict[str, Any]:
    """Return a copy of *session_data* holding only :data:`AUTH_COOKIE_NAMES`.

    Non-cookie keys (``username``, ``origins``) are carried over unchanged:
    callers persist the whole dict, so losing them would lose the username.
    """
    cookies = [
        dict(c)
        for c in session_data.get("cookies", [])
        if c.get("name") in AUTH_COOKIE_NAMES
    ]
    return {**session_data, "cookies": cookies}


def store_login_session(
    index: "LibraryIndex", payload: dict[str, Any]
) -> dict[str, Any]:
    """Persist the session the Electron login window collected (KAMP-746).

    The username is read from the *unfiltered* jar — the ``logout`` cookie that
    carries it is not itself kept.  The API fallback, by contrast, runs on the
    *filtered* jar: if it ran on the full one it could succeed while the jar we
    actually store is broken, hiding exactly the failure to watch for.
    """
    username = _username_from_logout_cookie(payload.get("cookies", []))
    session_data = filter_session_cookies(payload)
    if not username:
        try:
            _fan_id, username = _get_fan_info(_make_requests_session(session_data))
        except Exception as exc:
            logger.warning("Could not fetch Bandcamp username after login: %s", exc)
    if username:
        session_data["username"] = username
    index.set_session("bandcamp", session_data)
    return session_data


def prune_stored_session(
    index: "LibraryIndex", session_data: dict[str, Any] | None
) -> dict[str, Any] | None:
    """Drop non-allowlisted cookies from an already-stored session (KAMP-746).

    Sessions saved before the allowlist existed carry every cookie the login
    window saw.  Rewrites the stored row only when something was dropped, and
    never writes when there is no session — a ``None`` from get_session can
    also mean "keychain unreachable", and writing then would be destructive.
    Returns the filtered session either way, so a failed write still leaves
    this run serving the filtered jar.
    """
    if session_data is None:
        return None
    filtered = filter_session_cookies(session_data)
    if filtered == session_data:
        return session_data
    try:
        index.set_session("bandcamp", filtered)
        logger.info(
            "Pruned %d non-auth cookie(s) from the stored Bandcamp session.",
            len(session_data.get("cookies", [])) - len(filtered["cookies"]),
        )
    except Exception as exc:
        logger.warning("Could not prune the stored Bandcamp session: %s", exc)
    return filtered


def _cookie_session(session_data: dict[str, Any]) -> _requests.Session:
    """Build a plain ``requests.Session`` carrying the cookies from *session_data*."""
    session = _requests.Session()
    session.headers["User-Agent"] = _UA
    for cookie in session_data.get("cookies", []):
        session.cookies.set(
            cookie["name"],
            cookie["value"],
            domain=cookie.get("domain", ".bandcamp.com"),
            path=cookie.get("path", "/"),
        )
    return session


def _cdn_download_session(session: _AnySession) -> _requests.Session:
    """Return a ``requests.Session`` to fetch the CDN payload with (KAMP-636).

    The CDN host (popplers5.bandcamp.com) is plain nginx — it is *not* behind
    the Cloudflare bot management that forces bandcamp.com API/page traffic
    through Electron, so ``requests`` downloads it fine on every platform,
    frozen bundle included.  What it does require is the Bandcamp session
    cookies: without them popplers5 bounces the request to bandcamp.com, whose
    answer to a non-browser TLS fingerprint is a ~3 KB Cloudflare challenge
    page that then gets written to disk as the "ZIP".

    In proxy mode the caller holds a :class:`_ProxySession`, which cannot
    stream a large body (its payload round-trips through JSON), so build a
    cookie-bearing plain session from the session data it carries.
    """
    if isinstance(session, _requests.Session):
        return session
    return _cookie_session(session.session_data)


def _validate_session(session_data: dict[str, Any]) -> bool:
    """Return True if *session_data* represents a live Bandcamp session.

    Two-step check:
    1. Fast cookie inspection — no network round-trip.
    2. Live API probe — a definitive server-side confirmation.
       Network errors are treated optimistically (cookies look valid → True).
    """
    # Step 1: check for a non-expired js_logged_in=1 cookie.
    now = time.time()
    cookies: list[dict[str, Any]] = session_data.get("cookies", [])

    def _cookie_valid(c: dict[str, Any]) -> bool:
        if c.get("name") != "js_logged_in" or c.get("value") != "1":
            return False
        expires: float = float(c.get("expires", -1))
        return (
            expires < 0 or expires > now
        )  # expires < 0 means session cookie (never expires)

    logged_in = any(_cookie_valid(c) for c in cookies)
    if not logged_in:
        return False

    # Step 2: confirm with an authenticated API endpoint.
    try:
        cookie_dict = {c["name"]: c["value"] for c in cookies}
        resp = _requests.get(
            "https://bandcamp.com/api/fan/2/collection_summary",
            cookies=cookie_dict,
            timeout=10,
            allow_redirects=False,
        )
        if resp.status_code in (401, 403, 302):
            return False
    except Exception:
        pass  # network error — trust the cookie check

    return True


def _session_from_cookie_file(cookie_file: Path) -> dict[str, Any]:
    """Build session data from a Netscape cookies.txt file.

    Returns the session dict directly.  This is the escape hatch for users who
    manage cookies manually rather than using the interactive login flow.
    """
    cookies: list[dict[str, Any]] = []
    try:
        for line in cookie_file.read_text().splitlines():
            if line.startswith("#") or not line.strip():
                continue
            parts = line.split("\t")
            if len(parts) >= 7 and (
                parts[0] == "bandcamp.com" or parts[0].endswith(".bandcamp.com")
            ):
                try:
                    expires = float(parts[4])
                except ValueError:
                    expires = -1.0
                cookies.append(
                    {
                        "name": parts[5],
                        "value": parts[6],
                        "domain": parts[0],
                        "path": parts[2],
                        "expires": expires,
                        "httpOnly": False,
                        "secure": parts[3].upper() == "TRUE",
                    }
                )
    except OSError as exc:
        raise CookieError(f"Could not read cookie file {cookie_file}: {exc}") from exc

    if not cookies:
        raise CookieError(f"No Bandcamp cookies found in {cookie_file}")

    return {"cookies": cookies, "origins": []}


# ---------------------------------------------------------------------------
# Fan ID and collection
# ---------------------------------------------------------------------------


_COLLECTION_SUMMARY_URL = "https://bandcamp.com/api/fan/2/collection_summary"


def _get_fan_info(session: _AnySession) -> tuple[int, str]:
    """Return (fan_id, username) for the authenticated session.

    Uses the authenticated collection_summary API endpoint rather than scraping
    the profile page HTML.  The profile page is served behind Cloudflare's bot
    detection and returns a JS challenge to non-browser TLS fingerprints; the
    API endpoint is not subject to the same check because it requires valid
    session cookies to return a 200.
    """
    resp = session.get(_COLLECTION_SUMMARY_URL, timeout=20, allow_redirects=False)
    if resp.status_code in (401, 403, 302):
        raise NeedsLoginError(
            f"Bandcamp session rejected ({resp.status_code}) — please log in again."
        )
    resp.raise_for_status()
    try:
        data: dict[str, Any] = resp.json()
    except Exception as exc:
        logger.error(
            "_get_fan_info: JSON decode failed — status=%s response_head=%r",
            resp.status_code,
            resp.text[:500],
        )
        raise BandcampAPIError(f"collection_summary returned non-JSON: {exc}") from exc
    fan_id: int = data["fan_id"]
    # Bandcamp moved the username out of the top-level "username" key; fall
    # back to url_hints.subdomain (the URL slug used in collection page URLs).
    username: str = data.get("username", "") or data.get("url_hints", {}).get(
        "subdomain", ""
    )
    return fan_id, username


def _username_from_logout_cookie(cookies: list[dict[str, Any]]) -> str:
    """Extract username from the Bandcamp ``logout`` cookie.

    Bandcamp's ``logout`` cookie value is URL-encoded JSON: ``{"username":"…"}``.
    This is a reliable, zero-network-request source of the username that is
    always present right after login.  Used as a fallback when the API does not
    return the username field.
    """
    for c in cookies:
        if c.get("name") == "logout":
            try:
                payload = json.loads(urllib.parse.unquote(c["value"]))
                return str(payload.get("username", ""))
            except Exception:
                pass
    return ""


def _store_username_in_session(
    username: str,
    session_data: dict[str, Any],
    index: "LibraryIndex",
) -> None:
    """Persist *username* into the stored session row if it has changed.

    No-op when *username* is empty or already matches the stored value.

    A credential-store failure is swallowed (KAMP-750). All three sync entry
    points call this *before* walking the collection, so letting
    ``CredentialStorageError`` escape would abort an entire sync for the sake
    of a cosmetic field. The in-memory ``session_data`` is still updated, so
    this run uses the new name; the write is retried on the next sync.
    """
    from kamp_core.library import CredentialStorageError

    if username and session_data.get("username") != username:
        session_data["username"] = username
        try:
            index.set_session("bandcamp", session_data)
        except CredentialStorageError:
            logger.warning(
                "Could not save the updated Bandcamp username to the credential"
                " store; continuing the sync and retrying next time."
            )


def _extract_pagedata(html: str, url: str) -> dict[str, Any]:
    match = re.search(r'id="pagedata"[^>]*data-blob="([^"]+)"', html)
    if not match:
        # Log the start of the response to diagnose bot-detection pages or
        # unexpected redirects on download pages.
        logger.error(
            "_extract_pagedata: no pagedata in %s — response head: %r",
            url,
            html[:500],
        )
        raise BandcampAPIError(f"Could not find pagedata blob in {url}")
    result: dict[str, Any] = json.loads(html_lib.unescape(match.group(1)))
    return result


def parse_tralbum(html: str) -> dict[str, Any] | None:
    """Return the ``data-tralbum`` JSON blob from an album page, or None.

    Every Bandcamp album/track page embeds this attribute; it carries the track
    list (with signed ``mp3-128``/``mp3-v0`` URLs), ``item_type``, ``art_id`` and
    the release dates. It was parsed identically in three places before KAMP-647
    consolidated it here.

    Returns None rather than raising, because the three callers legitimately
    disagree about what an absent blob means: stream and track fetching treat it
    as an error worth surfacing (each with its own message), while art fetching
    treats it as "no art available" and moves on. Raising here would force one of
    those to catch-and-discard, which reads as an error being swallowed.
    """
    match = re.search(r'data-tralbum="([^"]+)"', html)
    if not match:
        return None
    try:
        blob: dict[str, Any] = json.loads(html_lib.unescape(match.group(1)))
    except json.JSONDecodeError:
        # Malformed JSON is the same practical outcome as a missing blob, and is
        # what a truncated or challenge-page response looks like.
        return None
    return blob


def _fetch_collection(
    fan_id: int, session: _AnySession, index: "LibraryIndex"
) -> list[dict[str, Any]]:
    """Fetch all collection items (visible + hidden), deduplicated by sale_item_id.

    A second pass deduplicates by (band_name, item_title): when the same album
    appears under two sale_item_ids (e.g. item_type=p for the purchase and
    item_type=c for a pre-order/compilation entry), the p-typed entry is kept
    and the c-typed entry is dropped to prevent duplicate tracks in the DB.
    """
    seen: set[int] = set()
    items: list[dict[str, Any]] = []
    for endpoint in (_COLLECTION_URL, _HIDDEN_URL):
        for item in _paginate(endpoint, fan_id, session, index):
            item_id: int = item["sale_item_id"]
            if item_id not in seen:
                seen.add(item_id)
                items.append(item)

    # Drop c-typed items that have a p-typed counterpart with the same (band, title).
    # This prevents duplicate tracks when Bandcamp returns the same album under two
    # sale_item_ids (one per item_type).  Two p-typed items with the same title are
    # kept as-is (they may be distinct editions or repurchases).
    p_titles: set[tuple[str, str]] = {
        (str(i.get("band_name", "")), str(i.get("item_title", "")))
        for i in items
        if i.get("sale_item_type") == "p"
    }
    return [
        i
        for i in items
        if i.get("sale_item_type") != "c"
        or (str(i.get("band_name", "")), str(i.get("item_title", ""))) not in p_titles
    ]


def _paginate(
    endpoint: str, fan_id: int, session: _AnySession, index: "LibraryIndex"
) -> list[dict[str, Any]]:
    """POST paginated requests to *endpoint* and return all items.

    Each API response contains a ``redownload_urls`` dict keyed by
    ``"{sale_item_type}{sale_item_id}"`` (e.g. ``"p380008227"``).  These
    signed download-page URLs are embedded directly into each item so that
    callers do not need a separate HTML-scraping step to obtain them.
    """
    items: list[dict[str, Any]] = []
    older_than_token = f"{int(time.time())}:0:a::"

    while True:
        payload = {
            "fan_id": fan_id,
            "count": _COLLECTION_PAGE_BATCH,
            "older_than_token": older_than_token,
        }
        resp = session.post(
            endpoint,
            json=payload,
            timeout=30,
            headers={"Content-Type": "application/json"},
        )

        if resp.status_code in (401, 403, 302):
            # Session expired mid-sync — clear keychain+DB so the next run re-prompts login.
            logger.info(
                "Bandcamp session rejected by API (HTTP %d) — clearing session.",
                resp.status_code,
            )
            index.clear_session("bandcamp")
            raise BandcampAPIError(
                f"Bandcamp session expired (HTTP {resp.status_code}) — "
                "session cleared. Click Login in the kamp menu bar to re-authenticate."
            )
        resp.raise_for_status()

        result: dict[str, Any] = resp.json()

        if result.get("error"):
            raise BandcampAPIError(
                f"Collection API error from {endpoint}: {result.get('error')}"
            )

        page_items: list[dict[str, Any]] = result.get("items", [])
        page_redownload_urls: dict[str, str] = result.get("redownload_urls", {})

        for item in page_items:
            sid = item.get("sale_item_id")
            stype = item.get("sale_item_type", "p")
            if sid is not None:
                url = page_redownload_urls.get(f"{stype}{sid}")
                if url:
                    item["redownload_url"] = url

        items.extend(page_items)

        if len(page_items) < _COLLECTION_PAGE_BATCH:
            break
        older_than_token = result.get("last_token", "")
        if not older_than_token:
            break

    return items


def _get_download_links(
    username: str,
    item_ids: set[int],
    session: _AnySession,
) -> dict[int, str]:
    """GET the fan collection page and parse download-page URLs from HTML.

    Returns a dict mapping sale_item_id → redownload_url.  Items not found
    in the HTML (hidden or recently purchased) are omitted from the result.
    """
    url = f"https://bandcamp.com/{username}/"
    resp = session.get(url, timeout=30)
    resp.raise_for_status()

    # Match: <a href="https://...bandcamp.com/download?...sitem_id=NNN...">
    pattern = re.compile(
        r'href="(https://[^"]*bandcamp\.com/download\?[^"]*sitem_id=(\d+)[^"]*)"'
    )
    found: dict[int, str] = {}
    for match in pattern.finditer(resp.text):
        sid = int(match.group(2))
        if sid in item_ids:
            found[sid] = html_lib.unescape(match.group(1))
    return found


# ---------------------------------------------------------------------------
# Stream URL resolution
# ---------------------------------------------------------------------------

#: How long Bandcamp honours a signed CDN URL, in seconds.
_STREAM_URL_TTL = 86400.0


def stream_url_expiry(url: str) -> float:
    """Unix time *url* stops working.

    ``ts=`` in the signed CDN URL is the creation timestamp; the token is
    hmac(ts + path + secret), so ts cannot be changed independently. Bandcamp
    rejects the URL once ts is older than ~24 hours, so the true expiry is
    ts + 86400. Reading the URL's own ts is more accurate than ``time.time()``
    because it reflects when Bandcamp signed it, not when we fetched the page --
    which may itself have come from a cache.

    Falls back to now + 24h for a URL with no ts, which is the conservative
    direction only if the URL is fresh; callers should treat it as a hint.
    """
    try:
        qs = urllib.parse.parse_qs(urllib.parse.urlparse(url).query)
        ts = qs.get("ts")
        if ts:
            return float(ts[0]) + _STREAM_URL_TTL
    except Exception:  # noqa: BLE001 - a malformed URL is not worth raising over
        pass
    return time.time() + _STREAM_URL_TTL


@dataclass(frozen=True)
class AlbumTrack:
    """One track on a Bandcamp album page, as the page describes it (KAMP-808).

    ``status`` is the one definition of whether a track can be streamed:

    * ``playable`` -- the page carries an ``mp3-128`` (or ``mp3-v0``) URL.
    * ``unreleased`` -- a pre-order track: ``unreleased_track`` is set, or the
      whole album is a pre-order.
    * ``not_streamable`` -- no stream and not a pre-order. The artist turned
      streaming off (Bandcamp Pro "Optional Streaming"). KAMP-805 found this
      shape (file null, streaming null, unreleased_track false) on a real page;
      treating it as a pre-order tells the user to wait for something that is
      not coming.

    ``stream_url`` is a signed CDN URL that expires in about a day
    (:func:`stream_url_expiry`). Never persist it, and never hand it to the
    renderer.
    """

    track_num: int
    title: str
    duration: float
    stream_url: str | None
    status: str  # 'playable' | 'unreleased' | 'not_streamable'
    #: 1-based page order. Distinct by construction, unlike ``track_num``,
    #: which a page can repeat; wishlist track URIs key on this (KAMP-809).
    position: int
    #: The release's streaming limit (KAMP-814), from ``play_cap_data``: the
    #: number of complete plays before Bandcamp asks you to buy, ``0`` when the
    #: artist turned limits off, ``None`` when the page didn't say. The same on
    #: every track of a page; carried per track so ``album_tracklist`` keeps
    #: its return type.
    play_cap: int | None = None
    #: A free-download track is never capped (Bandcamp's own rule, KAMP-805).
    free_download: bool = False


def _play_cap(tralbum: dict[str, Any]) -> int | None:
    """The page's streaming limit, per Bandcamp's player (KAMP-805).

    Read, never assumed: artists raise the limit or turn it off, so 3 is only
    Bandcamp's default. Anything unreadable is unknown, never a cap.
    """
    data = tralbum.get("play_cap_data")
    if not isinstance(data, dict):
        return None
    if not data.get("streaming_limits_enabled"):
        return 0
    raw: Any = data.get("streaming_limit")
    try:
        limit = int(raw)
    except (TypeError, ValueError):
        return None
    return limit if limit > 0 else None


def parse_tracklist(tralbum: dict[str, Any]) -> list[AlbumTrack]:
    """Every track on a parsed ``data-tralbum`` blob, in page order.

    Numbering: ``track_num`` when the page gives one, else the track's 1-based
    position. A single-track page exposes ``track_num=None`` (KAMP-526) and is
    #1 by position; an album page with missing numbers keeps distinct ones
    rather than collapsing every track onto #1.
    """
    preorder_album = bool(tralbum.get("album_is_preorder"))
    play_cap = _play_cap(tralbum)
    out: list[AlbumTrack] = []
    for position, track in enumerate(tralbum.get("trackinfo") or [], start=1):
        files = track.get("file") or {}
        stream = files.get("mp3-128") or files.get("mp3-v0") or None
        if stream:
            status = "playable"
        elif track.get("unreleased_track") or preorder_album:
            status = "unreleased"
        else:
            status = "not_streamable"
        try:
            number = int(track.get("track_num") or 0)
        except (TypeError, ValueError):
            number = 0
        out.append(
            AlbumTrack(
                track_num=number if number > 0 else position,
                title=str(track.get("title") or ""),
                duration=float(track.get("duration") or 0.0),
                stream_url=stream,
                status=status,
                position=position,
                play_cap=play_cap,
                free_download=bool(track.get("has_free_download")),
            )
        )
    return out


def fetch_stream_url(
    album_url: str,
    track_number: int,
    session: "_AnySession",
) -> tuple[str, float]:
    """Fetch the streaming URL for *track_number* from a Bandcamp album page.

    Scrapes the ``data-tralbum`` JSON attribute embedded in the album page HTML.
    Returns ``(stream_url, expires_at)`` where ``expires_at`` is
    ``time.time() + 86400`` (Bandcamp stream URLs are valid for ~24 hours).

    Raises ``BandcampAPIError`` if the page cannot be parsed or the track is
    not found.
    """
    resp = session.get(album_url, timeout=30)
    resp.raise_for_status()
    html = resp.text

    tralbum = parse_tralbum(html)
    if tralbum is None:
        raise BandcampAPIError(
            f"fetch_stream_url: no data-tralbum found in {album_url}"
        )

    tracks: list[dict[str, Any]] = tralbum.get("trackinfo") or []

    # A standalone single-track page exposes its lone track with track_num=None;
    # it is indexed as #1 by fetch_album_tracks, so match it the same way here
    # (KAMP-526).  The is_single guard keeps multi-track album track 1 unaffected.
    is_single = tralbum.get("item_type") == "track"

    for t in tracks:
        page_track_num = t.get("track_num") or (1 if is_single else None)
        if page_track_num == track_number:
            files: dict[str, Any] = t.get("file") or {}
            url = files.get("mp3-v0") or files.get("mp3-128")
            if not url:
                raise BandcampAPIError(
                    f"fetch_stream_url: no mp3 stream URL for track {track_number} "
                    f"in {album_url}"
                )
            return url, stream_url_expiry(url)

    raise BandcampAPIError(
        f"fetch_stream_url: track_num={track_number} not found in {album_url} "
        f"(tracks present: {[t.get('track_num') for t in tracks]})"
    )


# Bandcamp tags that describe the format/medium rather than a genre — dropped so
# they don't pollute the genre list (KAMP-588). Location tags (cities/countries)
# are an unbounded set and are left in; the user prunes them via the KAMP-586
# chips editor. Compared case-folded.
_KEYWORD_FORMAT_DENYLIST = frozenset(
    {
        "vinyl",
        "vinyl lp",
        "cassette",
        "tape",
        "cd",
        "compact disc",
        "digital",
        "download",
        "lp",
        "ep",
        "7 inch",
        "10 inch",
        "12 inch",
        "merch",
    }
)


def parse_album_keywords(html: str) -> list[str]:
    """Extract artist-supplied Bandcamp tags from an album page as genre names.

    Multi-source, most genre-precise first (KAMP-588): the ``<a class="tag">``
    links are the artist's own tags with no artist/album-name pollution; the
    ld+json ``keywords`` field is a robust fallback if the markup changes.
    HTML-unescaped, stripped, case-insensitively de-duplicated, order-preserving;
    format/medium words (see denylist) are dropped. Returns ``[]`` when nothing
    is found — callers WARN if a real page yielded none so a Cloudflare challenge
    page or a markup change can't ship the feature silently dead.
    """
    raw: list[str] = []

    # 1. <a class="tag" href="/tag/...">text</a> — tolerant of attribute order.
    raw.extend(
        re.findall(r'<a\b[^>]*\bclass="tag"[^>]*>([^<]+)</a>', html, re.IGNORECASE)
    )

    # 2. Fallback: the ld+json MusicAlbum "keywords" (list or comma string).
    if not raw:
        for m in re.finditer(
            r'<script[^>]+type="application/ld\+json"[^>]*>(.*?)</script>',
            html,
            re.DOTALL | re.IGNORECASE,
        ):
            try:
                data = json.loads(m.group(1))
            except (ValueError, TypeError):
                continue
            kw = data.get("keywords") if isinstance(data, dict) else None
            if isinstance(kw, str):
                raw.extend(kw.split(","))
            elif isinstance(kw, list):
                raw.extend(str(k) for k in kw)
            if raw:
                break

    seen: dict[str, str] = {}
    for token in raw:
        name = html_lib.unescape(token).strip()
        if name and name.casefold() not in _KEYWORD_FORMAT_DENYLIST:
            seen.setdefault(name.casefold(), name)
    return list(seen.values())


def fetch_album_tracks(
    album_url: str,
    sale_item_id: int,
    band_name: str,
    item_title: str,
    session: "_AnySession",
    date_added: float | None = None,
    page_out: dict[str, Any] | None = None,
) -> "list[Track]":
    """Fetch track metadata from a Bandcamp album page without downloading CDN URLs.

    Returns a list of Track objects (source='bandcamp', no stream_url) ready to
    upsert into the tracks table.  CDN stream URLs are fetched on demand at
    play time by _resolve_playback().

    When *page_out* is supplied it receives ``art_id`` from the parsed page, so
    a caller that also wants album art can skip re-fetching the same URL. The
    stream sync used to fetch every album page twice — once here and once in
    fetch_album_art_bytes, purely to re-read art_id — which doubled its request
    rate against the endpoint that rate-limits hardest (KAMP-729).

    Raises BandcampAPIError if the page cannot be parsed, and RateLimited on a
    429 so callers can back off rather than treat it as a dead album.
    """
    from kamp_core.library import Track

    resp = session.get(album_url, timeout=30)
    # Read the status explicitly rather than relying on raise_for_status: a
    # relayed response is a _ProxyResponse whose HTTPError carries no .response,
    # and a 429 has to be distinguishable from a 404. Same call, and the same
    # reasoning, as discovery_sources (KAMP-729).
    if resp.status_code == 429:
        raise RateLimited(f"HTTP 429 for {album_url}")
    resp.raise_for_status()

    tralbum = parse_tralbum(resp.text)
    if tralbum is None:
        raise BandcampAPIError(f"fetch_album_tracks: no data-tralbum in {album_url}")

    trackinfo: list[dict[str, Any]] = tralbum.get("trackinfo") or []

    if page_out is not None:
        page_out["art_id"] = tralbum.get("art_id")
        # KAMP-814 (KAMP-805): a track without a stream is either a pre-order
        # or one the artist won't stream. Only the first makes the album a
        # pre-order; the sync used to read every missing stream as one.
        page_out["has_unreleased"] = bool(tralbum.get("album_is_preorder")) or any(
            t.get("unreleased_track") and not t.get("file") for t in trackinfo
        )

    # Standalone single-track purchases (item_type='track') expose their lone
    # track with track_num=None and carry the release date under current rather
    # than album_release_date.  Normalise both so the track is indexed as #1 and
    # dated correctly instead of being silently dropped (KAMP-526).
    is_single_track = tralbum.get("item_type") == "track"

    # Parse the release date string (e.g. "01 Jan 2020 00:00:00 GMT") to ISO form.
    raw_release_date = str(
        tralbum.get("album_release_date")
        or (tralbum.get("current") or {}).get("release_date")
        or ""
    )
    parsed_date = email.utils.parsedate(raw_release_date)
    if parsed_date:
        release_date_iso = time.strftime("%Y-%m-%d", parsed_date)
    else:
        year_match = re.search(r"\b(19|20)\d{2}\b", raw_release_date)
        release_date_iso = year_match.group(0) if year_match else ""

    # KAMP-588: artist-supplied Bandcamp tags → genres, from the page HTML already
    # fetched. WARN when a fetched page yields none so a markup change or a
    # Cloudflare challenge page can't ship the feature silently dead — most
    # Bandcamp albums are tagged.
    keywords = parse_album_keywords(resp.text)
    if not keywords:
        logger.warning("fetch_album_tracks: no Bandcamp tags parsed for %s", album_url)

    result: list[Track] = []
    for t in trackinfo:
        track_num = t.get("track_num") or (1 if is_single_track else None)
        if not track_num:
            continue
        # Per-track artist field is set on compilations/splits; fall back to band_name.
        artist = t.get("artist") or band_name
        # file=null (or absent): no stream. A pre-order, or a track the artist
        # won't stream (KAMP-805); page_out["has_unreleased"] tells them apart.
        is_available = bool(t.get("file"))
        result.append(
            Track(
                file_path=Path(f"bandcamp://{sale_item_id}/{track_num}"),
                title=t.get("title") or "",
                artist=artist,
                album_artist=band_name,
                album=item_title,
                release_date=release_date_iso,
                track_number=int(track_num),
                disc_number=1,
                ext="mp3",
                embedded_art=False,
                mb_release_id="",
                mb_recording_id="",
                source="bandcamp",
                date_added=date_added if date_added is not None else time.time(),
                is_available=is_available,
                duration=float(t.get("duration") or 0.0),
                genres=list(keywords),
            )
        )
    return result


def refresh_stream_url(
    album_url: str, track_number: int, session_data: dict[str, Any]
) -> tuple[str, float] | None:
    """Fetch a fresh CDN stream URL for *track_number* on *album_url*.

    Proxy-aware (Cloudflare-safe on PyInstaller/Windows). Returns None on any
    failure so callers can fall back gracefully without raising.
    """
    try:
        session = _make_requests_session(session_data)
        return fetch_stream_url(album_url, track_number, session)
    except Exception as exc:
        logger.warning(
            "refresh_stream_url: failed for track %d on %s — %s",
            track_number,
            album_url,
            exc,
        )
        return None


def check_stream_url(url: str) -> int:
    """HEAD request to verify a Bandcamp CDN stream URL is still live.

    Returns the HTTP status code (200, 403, 410, …) or 0 on network/DNS
    failure.  CDN stream URLs carry all authentication in the signed query
    parameters, so no session cookies are required here.  Returns quickly
    (5 s timeout) so it can be called on the playback code path.
    """
    try:
        resp = _requests.head(url, timeout=5, allow_redirects=False)
        return resp.status_code
    except _requests.RequestException:
        return 0


def fetch_album_art_bytes(
    album_url: str,
    session_data: dict[str, Any],
    art_id: str | int | None = None,
) -> bytes | None:
    """Download album art JPEG for *album_url*, authenticated via *session_data*.

    Returns raw JPEG bytes, or None if art cannot be found or fetched.
    The album page fetch is proxy-aware (Cloudflare-safe on PyInstaller/Windows).
    The CDN image download uses a plain unauthenticated session — f4.bcbits.com
    serves art publicly with no cookies required.

    Pass *art_id* to skip the album-page fetch entirely. A caller that has just
    run fetch_album_tracks already has it, and re-fetching the same page to
    re-read one field doubled the stream sync's request rate (KAMP-729).

    Raises RateLimited on a 429 rather than returning None: "rate limited" and
    "this album has no art" are different answers, and conflating them made
    429s invisible in the log and left the cache empty so every later poll
    retried forever.
    """
    try:
        if art_id is None:
            session = _make_requests_session(session_data)
            resp = session.get(album_url, timeout=30)
            if resp.status_code == 429:
                raise RateLimited(f"HTTP 429 for {album_url}")
            resp.raise_for_status()
            tralbum = parse_tralbum(resp.text)
            if tralbum is None:
                return None
            art_id = tralbum.get("art_id")
        if not art_id:
            return None
        cdn_url = f"https://f4.bcbits.com/img/a{art_id}_0.jpg"
        cdn_resp = _requests.get(cdn_url, timeout=30)
        cdn_resp.raise_for_status()
        return cdn_resp.content
    except RateLimited:
        # Deliberately not swallowed — see the docstring.
        raise
    except Exception:
        return None


# Download
# ---------------------------------------------------------------------------


def _get_cdn_url(redownload_url: str, fmt: str, session: _AnySession) -> str:
    """GET the download page and extract the pre-signed CDN URL for *fmt*.

    Bandcamp embeds ``download_items[0].downloads[enc].url`` in the pagedata
    JSON blob on the download page — all format URLs are server-generated and
    require no JavaScript execution to obtain.

    Raises ``BandcampAPIError`` if the item is not ready or *fmt* is absent.
    """
    resp = session.get(redownload_url, timeout=30)
    resp.raise_for_status()

    blob = _extract_pagedata(resp.text, redownload_url)

    # download_items is the canonical key; digital_items is a fallback seen
    # in some page variants.
    items: list[dict[str, Any]] = (
        blob.get("download_items") or blob.get("digital_items") or []
    )
    if not items:
        raise BandcampAPIError(
            f"No download_items found in pagedata for {redownload_url}"
        )

    item = items[0]
    downloads: dict[str, Any] = item.get("downloads") or {}

    if not downloads:
        # Item is still being transcoded (recently purchased).
        raise BandcampAPIError(
            f"Item {item.get('sale_id')} ({item.get('title')!r}) has no download "
            "URLs yet — it may still be processing.  Try again later."
        )

    fmt_data = downloads.get(fmt)
    if not fmt_data:
        available = ", ".join(downloads.keys())
        raise BandcampAPIError(
            f"Format {fmt!r} not available. Available formats: {available}"
        )

    cdn_url: str = fmt_data["url"]
    return cdn_url


# Decimal-unit multipliers for Bandcamp's `size_mb` strings (KAMP-563: Bandcamp
# reports decimal MB, e.g. "81.2MB"). Matches the UI's formatBytes (also decimal).
_SIZE_UNIT_BYTES = {
    "KB": 1_000,
    "MB": 1_000_000,
    "GB": 1_000_000_000,
    "TB": 1_000_000_000_000,
}


def _parse_size_mb(value: str | None) -> int | None:
    """Parse a Bandcamp download-page size string ("81.2MB", "259MB", "1.2GB")
    into a byte count, or None when absent/unparseable. A bare number is treated
    as MB (the field's default unit)."""
    if not value:
        return None
    m = re.match(r"\s*([\d.]+)\s*(KB|MB|GB|TB)?\s*$", str(value), re.IGNORECASE)
    if not m:
        return None
    try:
        num = float(m.group(1))
    except ValueError:
        return None
    unit = (m.group(2) or "MB").upper()
    return int(num * _SIZE_UNIT_BYTES[unit])


class SizeProbe(NamedTuple):
    """Result of :func:`probe_download_size`: a size, or the reason there is none."""

    size: int | None
    reason: str | None


def probe_download_size(
    redownload_url: str, fmt: str, session: _AnySession
) -> SizeProbe:
    """Read the download size in bytes for *fmt* from the item's download page.

    Reads ``download_items[0].downloads[<fmt>].size_mb`` from the same pagedata
    blob :func:`_get_cdn_url` uses (KAMP-563/574). Best-effort: any failure (item
    not ready, format absent, relay or parse error) comes back as a size of None
    with a short *reason*, so the backfill can skip the item and say why.

    The one exception is a 429, raised as :class:`RateLimited`. The limit is
    account-wide, and the backfill worker can only back off if it sees it
    (KAMP-637: swallowing it meant a rate-limited probe retried every 8 s).
    """
    try:
        resp = session.get(redownload_url, timeout=30)
    except Exception as exc:
        # The relay POST itself failing: Electron never answered, or the token
        # was refused. Nothing else logs this one at the default level.
        logger.debug("size probe: request failed for %s", redownload_url, exc_info=True)
        return SizeProbe(None, f"request failed: {exc}")
    if resp.status_code == 429:
        raise RateLimited(f"HTTP 429 for {redownload_url}")
    try:
        resp.raise_for_status()
        blob = _extract_pagedata(resp.text, redownload_url)
    except Exception as exc:
        logger.debug("size probe: unreadable page %s", redownload_url, exc_info=True)
        return SizeProbe(None, f"unreadable page: {exc}")

    items: list[dict[str, Any]] = (
        blob.get("download_items") or blob.get("digital_items") or []
    )
    if not items:
        return SizeProbe(None, "no download_items")
    downloads: dict[str, Any] = items[0].get("downloads") or {}
    fmt_data = downloads.get(fmt)
    if not isinstance(fmt_data, dict):
        have = ", ".join(downloads) or "none yet"
        return SizeProbe(None, f"format {fmt!r} absent (have: {have})")
    size = _parse_size_mb(fmt_data.get("size_mb"))
    if size is None:
        return SizeProbe(None, f"unusable size_mb={fmt_data.get('size_mb')!r}")
    return SizeProbe(size, None)


@dataclass
class PrefetchState:
    """Cross-call state for :func:`prefetch_redownload_urls` (KAMP-637/639).

    Owned by the download worker so it survives across items in a drain.
    """

    #: provider_item_ids already put through a collection walk.
    attempted: set[str] = field(default_factory=set)
    #: Monotonic time of the last SUCCESSFUL walk; 0.0 means "never walked".
    last_walk_at: float = 0.0
    #: Minimum gap between collection walks. A walk covers the ENTIRE collection,
    #: so one from moments ago already contains every purchase — walking again
    #: for an id enqueued since then cannot find anything the last walk missed,
    #: it can only cost another trip to the endpoint Bandcamp rate-limits
    #: hardest. Without this, adding albums one at a time from the UI buys a
    #: full walk per album, which is what put the queue back into 429 even after
    #: the KAMP-640 auth race was fixed. An id skipped here is not lost: it is
    #: picked up by a later item's prefetch, and its own download-time fallback
    #: still resolves it if the drain reaches it first.
    min_walk_interval: float = 60.0


def prefetch_redownload_urls(
    index: "LibraryIndex",
    session: _AnySession,
    *,
    state: PrefetchState | None = None,
    now: Callable[[], float] = time.monotonic,
) -> int:
    """Fill missing redownload_urls on queued rows with a SINGLE collection fetch.

    The download worker calls this before each item (KAMP-637) so it can then
    download every one via the fast path — no per-item collection re-fetch, which
    was the 429 storm (KAMP-575). Rows that already have a URL (freshly enqueued
    with it) are left alone, so this is a no-op — and does no network I/O — once
    URLs are populated.

    *state* carries the two guards that keep this from becoming a storm of its
    own now that it runs per item:

    * ``attempted`` — some queued items simply have no redownload_url in the
      collection, so without this they would stay "missing" forever and buy a
      fresh walk on every item. Only an id never tried justifies another walk.
      Ids that have left the queue are dropped, so a re-queued retry is tried
      afresh.
    * ``last_walk_at`` / ``min_walk_interval`` — coalesces a burst of newly
      queued ids into one walk (KAMP-639).

    Passing no *state* keeps the plain "walk whenever anything is missing"
    behaviour, which is what the one-shot callers want.

    Returns the number of rows populated. Best-effort: the caller catches failures;
    a 429 here just leaves rows unfilled so the per-item fallback runs (with the
    size-backfill paused, it has room). Never raises for a "nothing to do" case.
    """
    queued = index.download_redownload_urls()
    missing = {pid for pid, url in queued.items() if not url}
    if state is not None:
        state.attempted &= set(queued)  # rows that left the queue may be retried
        if not missing - state.attempted:
            return 0
        # The quiet window may only delay a SPECULATIVE walk. If the item the
        # drain is about to claim has no URL, skipping here does not save a
        # walk — it hands that item to the per-item fallback, which walks the
        # whole collection by itself. Coalescing would then trade one prefetch
        # walk for several fallback walks, which is exactly what it is meant to
        # prevent. A walk now resolves every queued row at once.
        head = index.next_queued_download()
        head_needs_url = head is not None and not queued.get(head)
        if (
            not head_needs_url
            and state.last_walk_at
            and now() - state.last_walk_at < state.min_walk_interval
        ):
            return 0
    elif not missing:
        return 0

    fan_id, _username = _get_fan_info(session)
    collection = _fetch_collection(fan_id, session, index)
    if state is not None:
        # Recorded only after the walk succeeds: a 429 is transient, so burning
        # these ids — or starting the quiet window — on a failed attempt would
        # strand them on the slow per-item path for the rest of the drain.
        state.attempted |= missing
        state.last_walk_at = now()
    return store_queued_redownload_urls(index, collection)


def store_queued_redownload_urls(
    index: "LibraryIndex", collection: list[dict[str, Any]]
) -> int:
    """Store every URL *collection* holds for a queued row that lacks one.

    Both collection walks (the prefetch and the per-item fallback in
    :func:`download_single_album`) go through here, so a walk serves the whole
    queue, not just the id that paid for it (KAMP-637). The queue is re-read
    AFTER the walk: a relayed walk takes ~40 s on Windows, and albums queued
    from the UI during it would otherwise buy a second walk each.

    Returns the number of rows populated.
    """
    missing = {pid for pid, url in index.download_redownload_urls().items() if not url}
    n = 0
    for item in collection:
        sid = item.get("sale_item_id")
        url = item.get("redownload_url")
        if sid is not None and url and str(sid) in missing:
            index.set_download_redownload_url(str(sid), url)
            n += 1
    return n


@dataclass
class SizeProbeState:
    """Cross-cycle state for :func:`backfill_download_sizes` (KAMP-637).

    Owned by the size-backfill worker, like :class:`PrefetchState` is owned by
    the download worker.
    """

    #: (provider_item_id, reason) pairs already logged at WARNING. Pruned to the
    #: items still missing a size on every cycle.
    warned: set[tuple[str, str]] = field(default_factory=set)
    #: Queued items waiting for a URL at the last cycle, so the INFO line about
    #: them is logged only when the count changes.
    last_waiting: int = 0


def backfill_download_sizes(
    index: "LibraryIndex",
    fmt: str,
    session: _AnySession,
    *,
    on_updated: Callable[[str], None] | None = None,
    sleep: Callable[[float], None] = time.sleep,
    throttle: float = 1.0,
    state: SizeProbeState | None = None,
) -> int:
    """Fill an estimated File Size on queued download-queue items (KAMP-574).

    For each 'queued' item lacking a size, fetch the download page's ``size_mb``
    for *fmt* and store it as an estimate (``is_estimate=True``). The exact
    Content-Length written when the item starts downloading later overrides it.

    Uses only each item's stored ``redownload_url`` (KAMP-575) — it NEVER fetches
    the collection here. The collection endpoint is the rate-limited one; the
    per-item download PAGE this hits is not, so this can run alongside downloads
    without competing them into 429s. Items still lacking a stored URL are skipped
    and picked up on a later cycle once the download worker's per-drain prefetch
    fills them in. Requests are throttled (``throttle`` seconds between page
    fetches). *on_updated* fires with the provider_item_id after each successful
    size write (used to re-broadcast the queue snapshot). Returns the number of
    items sized; unresolved items keep a NULL size and retry next cycle.

    *state* is owned by the caller's loop so failure warnings are not repeated
    every cycle (KAMP-637). A 429 is raised as :class:`RateLimited` so the
    caller can back off.
    """
    if state is None:
        state = SizeProbeState()  # one-shot: nothing to dedupe against
    pids = index.queued_downloads_missing_size()
    # Prune first, even when there is nothing to do: the set stays bounded by
    # the queue, and an item that left and came back is reported afresh.
    state.warned = {key for key in state.warned if key[0] in pids}
    if not pids:
        state.last_waiting = 0
        return 0

    url_by_sid: dict[str, str] = {
        pid: url for pid, url in index.download_redownload_urls().items() if url
    }

    # Items with no stored URL wait for a collection walk. Saying so separates
    # prefetch starvation from a failing probe in daemon.log; only on a change,
    # since this runs every 8 s.
    waiting = sum(1 for pid in pids if pid not in url_by_sid)
    if waiting and waiting != state.last_waiting:
        logger.info(
            "Download size backfill: %d queued item(s) waiting for a download URL",
            waiting,
        )
    state.last_waiting = waiting

    sized = 0
    fetched = 0
    for pid in pids:
        redownload_url = url_by_sid.get(pid)
        if not redownload_url:
            continue  # no stored URL yet → skip (the prefetch will fill it in)
        if fetched > 0:
            sleep(throttle)  # rate-limit download-page requests
        fetched += 1
        size, reason = probe_download_size(redownload_url, fmt, session)
        if size is None:
            key = (pid, reason or "")
            # WARNING once per (item, reason): the daemon logs at INFO, and a
            # DEBUG-only failure is how "no sizes, ever" went undiagnosed. A new
            # reason for the same item is new information, so it warns again.
            level = logging.DEBUG if key in state.warned else logging.WARNING
            state.warned.add(key)
            logger.log(level, "Download size probe for %s failed: %s", pid, reason)
            continue
        index.set_download_size(pid, size, is_estimate=True)
        sized += 1
        if on_updated is not None:
            on_updated(pid)
    return sized


def _download_item(
    item: dict[str, Any],
    bc_config: BandcampConfig,
    watch_dir: Path,
    session: _AnySession,
    on_progress: Callable[[int, int], None] | None = None,
) -> Path:
    band_name: str = item.get("band_name", "Unknown Artist")
    item_title: str = item.get("item_title", "Unknown Album")
    sale_item_id: int = item["sale_item_id"]
    redownload_url: str | None = item.get("redownload_url")

    if not redownload_url:
        raise BandcampAPIError(
            f"No redownload URL for item {sale_item_id} "
            f"({item_title!r} by {band_name!r})"
        )

    safe_name = re.sub(r'[<>:"/\\|?*]', "_", f"{band_name} - {item_title}")
    # No extension yet: full-album purchases download as .zip, standalone
    # single-track purchases as a bare audio file.  _download_file sniffs the
    # payload and appends the correct extension (KAMP-526).
    dest_base = watch_dir / safe_name

    logger.info("Downloading %r by %r…", item_title, band_name)
    cdn_url = _get_cdn_url(redownload_url, bc_config.format, session)

    # popplers5 requires the Bandcamp cookies to serve the ZIP, and answers
    # directly (no bcbits redirect to chase), so the same cookie-bearing
    # requests.Session works on every platform — see _cdn_download_session.
    return _download_file(
        cdn_url,
        dest_base,
        _cdn_download_session(session),
        bc_config.format,
        on_progress=on_progress,
    )


# Content-Type → file extension for bare audio downloads (single tracks).
_AUDIO_CONTENT_TYPE_EXT = {
    "audio/mpeg": ".mp3",
    "audio/mp3": ".mp3",
    "audio/flac": ".flac",
    "audio/x-flac": ".flac",
    "audio/mp4": ".m4a",
    "audio/x-m4a": ".m4a",
    "audio/aac": ".m4a",
    "audio/ogg": ".ogg",
    "audio/vorbis": ".ogg",
    "audio/wav": ".wav",
    "audio/x-wav": ".wav",
}

# Configured download format → file extension, used as a fallback when the
# Content-Type header is missing or unrecognised.
_FORMAT_EXT = {
    "mp3-v0": ".mp3",
    "mp3-320": ".mp3",
    "flac": ".flac",
    "aac-hi": ".m4a",
    "alac": ".m4a",
    "vorbis": ".ogg",
    "wav": ".wav",
}


def _audio_extension(content_type: str, fmt: str) -> str:
    """Pick the file extension for a bare-audio download from its Content-Type,
    falling back to the configured format, then to ``.mp3``."""
    ct = content_type.split(";")[0].strip().lower()
    return _AUDIO_CONTENT_TYPE_EXT.get(ct) or _FORMAT_EXT.get(fmt) or ".mp3"


# Minimum wall-clock gap between byte-progress callbacks, so a fast download
# doesn't flood the WebSocket with a callback per 1 MB chunk (KAMP-436).
_PROGRESS_MIN_INTERVAL = 0.5


def _parse_content_length(value: str | None) -> int | None:
    """Return a positive int Content-Length, or None when absent/unparseable.

    The CDN/bcbits streaming leg may omit Content-Length; without a known
    total the download percentage is unknowable and progress is suppressed.
    """
    if not value:
        return None
    try:
        n = int(value)
    except (TypeError, ValueError):
        return None
    return n if n > 0 else None


def _download_file(
    cdn_url: str,
    dest_base: Path,
    session: _requests.Session,
    fmt: str,
    on_progress: Callable[[int, int], None] | None = None,
) -> Path:
    """Stream *cdn_url* to a file under *dest_base*, following redirects.

    Full-album purchases arrive as a ZIP; standalone single-track purchases are
    served as a bare audio file (KAMP-526).  The payload type is detected from
    the magic bytes and Content-Type, and the file is saved with the matching
    extension (``.zip`` for albums, ``.mp3``/``.flac``/… for single tracks) so
    the watch-folder pipeline ingests it correctly.  Returns the final path.

    Downloads to a ``*.part`` sibling first, then renames atomically on
    completion.  This keeps the watch-folder watcher from picking up the
    file mid-download — ``.part`` is not a watched extension, so only the
    finished file triggers the ingest pipeline.
    """
    tmp = dest_base.with_name(dest_base.name + ".part")
    try:
        with session.get(
            cdn_url, stream=True, timeout=300, allow_redirects=True
        ) as resp:
            resp.raise_for_status()
            content_type = resp.headers.get("Content-Type", "")
            # The URL the bytes actually came from. A CDN request that lost its
            # cookies is redirected back to bandcamp.com, which answers with an
            # HTML page — reporting only the requested URL hides that hop and
            # made KAMP-636 look like a popplers5 fault.
            final_url = str(resp.url)
            logger.debug(
                "_download_file: status=%d content-type=%r url=%s final=%s",
                resp.status_code,
                content_type,
                cdn_url,
                final_url,
            )
            # KAMP-436/566: report byte-progress as (downloaded, total) so the
            # album card can reveal its art bottom-up and the Downloads view can
            # show exact sizes. Only possible when the server declares a total;
            # throttled by wall-clock time so we emit ~2/s, not per chunk.
            total = _parse_content_length(resp.headers.get("Content-Length"))
            written = 0
            last_emit = time.monotonic()
            last_written = -1
            with open(tmp, "wb") as fh:
                for chunk in resp.iter_content(chunk_size=1024 * 1024):
                    fh.write(chunk)
                    if on_progress is None or not total:
                        continue
                    written += len(chunk)
                    now = time.monotonic()
                    if now - last_emit >= _PROGRESS_MIN_INTERVAL:
                        on_progress(written, total)
                        last_written = written
                        last_emit = now
            # Always land on a definitive (total, total) once the bytes are all
            # written, even if the last in-loop emit was throttled short of it.
            if on_progress is not None and total and last_written != total:
                on_progress(total, total)

        with open(tmp, "rb") as fh:
            magic = fh.read(4)
        ct = content_type.split(";")[0].strip().lower()
        if magic.startswith(b"PK"):
            # ZIP local-file magic (0x50 0x4B 0x03 0x04) — a full-album download.
            final = dest_base.with_name(dest_base.name + ".zip")
        elif (
            ct.startswith("audio/")
            or magic[:3] == b"ID3"
            or magic[:4] == b"fLaC"
            or magic[:1] == b"\xff"
        ):
            # Bare audio file — a standalone single-track purchase.
            final = dest_base.with_name(
                dest_base.name + _audio_extension(content_type, fmt)
            )
        else:
            # Neither ZIP nor audio: the CDN served an HTML error page with
            # HTTP 200 (e.g. missing cookies on popplers5).
            served_by = (
                f" (served by {final_url})"
                if final_url and final_url != cdn_url
                else ""
            )
            raise BandcampAPIError(
                f"CDN response is neither a ZIP nor audio "
                f"(first-bytes={magic!r}, content-type={content_type!r}) — "
                f"url={cdn_url}{served_by}"
            )

        tmp.rename(final)
        return final
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise


# ---------------------------------------------------------------------------
# State persistence
# ---------------------------------------------------------------------------
