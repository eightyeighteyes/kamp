"""FastAPI application for the Kamp music player.

create_app() wires together a LibraryIndex, MpvPlaybackEngine, and
PlaybackQueue into a REST + WebSocket API.  The caller is responsible for
constructing and owning those objects; the server holds references only.

REST base: /api/v1/
WebSocket:  /api/v1/ws   — client sends "ping", server replies with a
                           player.state snapshot; initial snapshot is pushed
                           on connect.
"""

from __future__ import annotations

import asyncio
import dataclasses
import json as _json
import logging
import queue as _queue
import re
import secrets
import sys
import threading as _threading
import time as _time
import uuid as _uuid
from collections.abc import Callable, Mapping
from contextlib import suppress
from pathlib import Path
from typing import Any, Final, Literal, cast
from urllib.parse import urlparse

from fastapi import (
    FastAPI,
    File,
    Form,
    HTTPException,
    Request,
    Response,
    UploadFile,
    WebSocket,
)
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel

logger = logging.getLogger(__name__)

from kamp_core.batch_tags import (
    AlbumOutcome,
    BatchHost,
    BatchMoves,
    RenameRefused,
    TagBatch,
    TrackEdit,
)
from kamp_core.library import (
    AlbumInfo,
    ArtistInfo,
    LibraryIndex,
    LibraryScanner,
    LibraryStats,
    MagicCriteria,
    NoStreamableVersionError,
    Track,
    _canonical_track_uri,
    extract_art,
)
from kamp_core.discovery_api import (
    PREVIEW_EVENT as CRATE_PREVIEW_EVENT,
    register_discovery_routes,
)
from kamp_core.playability import first_playable, playable_now
from kamp_core.playback import MpvPlaybackEngine, PlaybackQueue
from kamp_core.recheck_cache import RecheckPreviewCache
from kamp_core.review_api import MusicBrainzGate, register_review_routes
from kamp_core.wishlist_api import register_wishlist_routes, wishlist_art_response
from kamp_core.wishlist_identity import parse_wishlist_uri
from kamp_core.proxy_hosts import (
    ALLOWED_PROXY_HOSTS,
    proxy_host_allowed,
    strict_https_host,
)
from kamp_core.tag_edit import file_version
from kamp_core.tag_provenance import (
    TagSource,
    display_edits,
    genre_key,
    user_edits,
)
from kamp_core.tag_reader import AUDIO_SUFFIXES, read_track_tags
from kamp_core.transport_floor import MAIN, PREVIEW, FloorClaim
from kamp_core.ui_views import ACTIVE_VIEWS

# ---------------------------------------------------------------------------
# Playback URI resolution
# ---------------------------------------------------------------------------


def resolve_playback_uri(
    track: Track,
    index: LibraryIndex,
    refresh_stream_url: Callable[[str, int], tuple[str, float] | None] | None,
    check_stream_url: Callable[[str], int] | None = None,
    *,
    refresh_wishlist_stream: (
        Callable[[str, str, int], tuple[str, float] | None] | None
    ) = None,
) -> str:
    """Return the URL or path string to pass to mpv for *track*.

    A wishlist track (KAMP-809) refreshes through *refresh_wishlist_stream*,
    the daemon's ``WishlistTracklists.refresh_stream``, never through the
    collection path: its id is a tralbum id, not a sale id, and its refresh
    must keep the album page's host policy and cooldown refusal.

    For local tracks returns str(track.file_path).  For remote tracks:
    1. Proactively refreshes the cached CDN URL if it is near/past expiry.
    2. Makes a HEAD request to validate the URL before handing it to mpv.
       If the CDN returns a 4xx (e.g. 410 Gone for an invalidated session
       token), forces a fresh refresh so mpv always receives a live URL.

    A brief validation delay is far better than silently skipping a track.
    """
    # Resolve the preferred delivery via track_sources (KAMP-541): a collapsed
    # track has both a file and a stream source, and the preferred-source rule
    # picks the local file when present/available and falls through to the stream
    # otherwise. On the pre-collapse DB each track has exactly one source, so this
    # is behaviour-neutral. A track with no source row (pre-KAMP-540 / a synthetic
    # queue-restore stub) falls back to the legacy Track columns.
    _src = index.preferred_source(track.id) if track.id else None
    _cached_url: str | None
    _cached_expires: float | None
    _source_id: int | None
    if _src is not None:
        _kind = str(_src["kind"])
        _src_uri = str(_src["uri"])
        _cached_url = _src["stream_url"]
        _cached_expires = _src["stream_url_expires_at"]
        _source_id = int(_src["id"])
    else:
        _kind = "stream" if track.is_remote else "file"
        _src_uri = str(track.file_path)
        _cached_url = track.stream_url
        _cached_expires = track.stream_url_expires_at
        _source_id = None

    if _kind == "file":
        return _src_uri

    import time as _t

    _now = _t.time()

    # Parse bandcamp://sale_id/track_num from the source uri — needed by both the
    # proactive-expiry path and the HEAD-triggered forced-refresh path.
    # Path() mutates the URI differently per platform (POSIX collapses //,
    # Windows converts to \\), so split on the scheme literal instead.
    _after_scheme = _src_uri.split("bandcamp:", 1)
    _canonical_fp: str | None = None
    _album_url: str = ""
    _track_num: int = 0
    _wishlist = parse_wishlist_uri(_src_uri)
    if len(_after_scheme) == 2:
        _rest = _after_scheme[1].lstrip("/\\").replace("\\", "/")
        _canonical_fp = "bandcamp://" + _rest
        _parts = _rest.split("/", 1)
        # A wishlist URI's first segment is "wishlist", not a sale id: it must
        # never reach the collection lookup (KAMP-809).
        if len(_parts) == 2 and _wishlist is None:
            _sale_item_id, _track_num_str = _parts
            try:
                _track_num = int(_track_num_str)
            except ValueError:
                pass
            _item = index.get_collection_item(_sale_item_id)
            _album_url = (_item or {}).get("album_url", "")

    def _fetch_fresh() -> tuple[str, float] | None:
        """A fresh CDN URL from whichever path owns this track, or None."""
        if _wishlist is not None:
            # KAMP-814: the streaming-limit check belongs here, before a wishlist
            # stream URL is handed out (and, for a refused track, instead of it).
            if refresh_wishlist_stream is None:
                return None
            ttype, tid, position = _wishlist
            return refresh_wishlist_stream(tid, ttype, position)
        if not _album_url or refresh_stream_url is None or _canonical_fp is None:
            if not _album_url and _canonical_fp:
                logger.warning(
                    "resolve_playback_uri: no album_url for %s — cannot "
                    "refresh stream URL; run kamp sync to populate.",
                    _canonical_fp,
                )
            return None
        return refresh_stream_url(_album_url, _track_num)

    def _do_refresh(reason: str) -> str | None:
        """Fetch a fresh CDN URL and persist it; return the URL or None."""
        if _canonical_fp is None:
            return None
        logger.info(
            "resolve_playback_uri: refreshing stream URL for %s (%s)",
            _canonical_fp,
            reason,
        )
        result = _fetch_fresh()
        if result is not None:
            new_url, expires_at = result
            # Persist onto the source row when we resolved one, else the legacy
            # tracks column (pre-KAMP-540 fallback).
            if _source_id is not None:
                index.update_stream_url_for_source(_source_id, new_url, expires_at)
            else:
                index.update_stream_url(_canonical_fp, new_url, expires_at)
            logger.info(
                "resolve_playback_uri: stream URL refreshed for %s "
                "(new expires_at=%.0f)",
                _canonical_fp,
                expires_at,
            )
            return new_url
        logger.warning(
            "resolve_playback_uri: refresh failed for %s",
            _canonical_fp,
        )
        return None

    # Step 1 — proactive refresh when the cached URL is near or past expiry.
    url = _cached_url or _src_uri
    needs_refresh = _cached_expires is None or _cached_expires < _now + 60
    if needs_refresh:
        refreshed = _do_refresh(f"expires_at={_cached_expires}")
        if refreshed is not None:
            url = refreshed
    else:
        logger.debug(
            "resolve_playback_uri: cached stream URL for %s (expires in %.0fs)",
            _canonical_fp or _src_uri,
            (_cached_expires or 0) - _now,
        )

    # Step 2 — HEAD request to verify the URL is live before handing to mpv.
    # A 4xx from the CDN means the signed token was invalidated (e.g. 410 Gone
    # when Bandcamp's session key rotates); force a fresh refresh in that case.
    # This adds a round-trip but prevents silent track-skipping on stale tokens.
    if url.startswith("https://") and check_stream_url is not None:
        status = check_stream_url(url)
        if 400 <= status < 500:
            logger.warning(
                "resolve_playback_uri: HEAD returned %d for %s — "
                "forcing refresh before playback",
                status,
                _canonical_fp,
            )
            refreshed = _do_refresh(f"HEAD {status}")
            if refreshed is not None:
                url = refreshed

    return url


def resolve_lookahead_uri(
    track: Track,
    index: LibraryIndex,
    refresh_stream_url: Callable[[str, int], tuple[str, float] | None] | None,
    check_stream_url: Callable[[str], int] | None = None,
    *,
    refresh_wishlist_stream: (
        Callable[[str, str, int], tuple[str, float] | None] | None
    ) = None,
    playing_id: int | None = None,
) -> str | None:
    """Return what mpv's gapless slot 1 should hold for *track*, or None.

    *playing_id* is the track playing now. When slot 1 would replay it (repeat
    single) and the current play is its last free one, slot 1 stays empty:
    once that play ends the track is capped, and mpv would already be
    replaying it before the end-of-track chain could refuse it (KAMP-820).

    Resolves from the DB's preferred source, not the Track snapshot: the queue
    keeps snapshots for a whole session, so a downloaded purchase queued while
    its stream was preferred still reads is_remote=True. Its preferred source is
    now the local file, and that path is exactly what the lookahead needs
    (KAMP-790: an "https only" filter dropped it, and every transition gapped).

    The only result rejected is an unresolved ``bandcamp:`` URI (the stream URL
    could not be refreshed), which mpv cannot open. That drop is logged, since
    a silent one is what hid KAMP-790.
    """
    # KAMP-814: never arm slot 1 with a track that's unavailable now (a
    # wishlist track at its streaming limit, a pre-order). mpv would play it
    # gaplessly, past every queue-side check. Read the DB, not the snapshot.
    fresh = index.get_track_by_id(track.id) if track.id else None
    if fresh is not None and not fresh.is_available:
        logger.info("lookahead: track %s is unavailable; not arming slot 1", track.id)
        return None
    if track.id and track.id == playing_id:
        limit = index.wishlist_play_state(track.id)
        if limit is not None and limit["plays"] + 1 >= limit["limit"]:
            logger.info(
                "lookahead: track %s is on its last free play; not arming its replay",
                track.id,
            )
            return None
    uri = resolve_playback_uri(
        track,
        index,
        refresh_stream_url,
        check_stream_url,
        refresh_wishlist_stream=refresh_wishlist_stream,
    )
    if uri.startswith("bandcamp:"):
        logger.info(
            "lookahead: no playable uri for track %s (%s); "
            "the next transition will not be gapless",
            track.id,
            uri,
        )
        return None
    return uri


# ---------------------------------------------------------------------------
# Request / response models
# ---------------------------------------------------------------------------


class SourceOut(BaseModel):
    """One delivery of a track (KAMP-537), for display only — local/stream badge,
    offline state, remove-download affordance. Ordered preferred-first. NOT the
    client's playability signal: playback is server-resolved and a legacy row can
    be playable with an empty sources list, so TrackOut.is_available/duration
    (the preferred source) remain authoritative."""

    kind: str  # 'file' | 'stream'
    provider: str
    uri: str
    is_available: bool
    duration: float

    @classmethod
    def from_row(cls, row: Any) -> "SourceOut":
        return cls(
            kind=row["kind"],
            provider=row["provider"] or "",
            uri=row["uri"],
            is_available=bool(row["is_available"]),
            duration=float(row["duration"] or 0.0),
        )


class TrackOut(BaseModel):
    id: int
    title: str
    artist: str
    album_artist: str
    album: str
    release_date: str
    track_number: int
    disc_number: int
    ext: str
    embedded_art: bool
    mb_release_id: str
    mb_recording_id: str
    genre: str
    label: str
    favorite: bool
    play_count: int
    source: str
    reachable: bool = True
    is_available: bool = True
    duration: float = 0.0
    sources: list[SourceOut] = []
    # KAMP-633: canonical album identity so any TrackOut consumer (queue album
    # cards, "Go to Album") can resolve art/navigation to the real album after a
    # rename. IDENTITY CONTRACT (mirrors PlaylistTrackOut): `album_artist`/`album`
    # above are the track's display-or-tag value (row display only, NEVER album
    # identity); `canonical_*` (from the albums row via album_id) is the art/nav
    # key; `display_*` is render-only. All null for untagged (missing-album)
    # tracks — the UI routes those through the track id path (KAMP-554).
    album_id: int | None = None
    canonical_album_artist: str | None = None
    canonical_album: str | None = None
    display_album: str | None = None
    display_album_artist: str | None = None
    album_art_version: float | None = None
    # KAMP-848: the file's state, echoed back with a batch tag edit so a file
    # changed in between is refused. Only filled where it is asked for: the
    # player state serialises tracks on every ping, and this costs a stat each.
    file_version: str | None = None
    # KAMP-849: filled with the version, for the advanced grid. A title
    # deferred while the track plays is in no column until the rename lands.
    pending_title: str | None = None
    # KAMP-850: what the last scan read. null is an unknown total. With the
    # version they come from the file as it is now, because a batch refuses a
    # number past them.
    track_total: int | None = None
    disc_total: int | None = None
    compilation: bool = False
    original_date: str = ""
    mb_release_group_id: str = ""
    # "; " between several, here and in the composer, ISRC and catalog number.
    mb_artist_ids: str = ""
    composer: str = ""
    sort_artist: str = ""
    sort_album_artist: str = ""
    sort_album: str = ""
    sort_title: str = ""
    isrc: str = ""
    catalog_number: str = ""

    @classmethod
    def from_track(
        cls,
        t: Track,
        sources: "list[Any] | None" = None,
        album: "Any | None" = None,
    ) -> "TrackOut":
        # *album* is the canonical albums row (from LibraryIndex.album_identity_for_ids)
        # for t.album_id, or None when the track is untagged / unresolved. Its
        # presence stamps the canonical identity fields; absence leaves them None.
        return cls(
            id=t.id,
            title=t.title,
            artist=t.artist,
            album_artist=t.album_artist,
            album=t.album,
            release_date=t.release_date,
            track_number=t.track_number,
            disc_number=t.disc_number,
            ext=t.ext,
            embedded_art=t.embedded_art,
            mb_release_id=t.mb_release_id,
            mb_recording_id=t.mb_recording_id,
            genre=t.genre,
            label=t.label,
            favorite=t.favorite,
            play_count=t.play_count,
            source=t.source,
            reachable=t.reachable,
            is_available=t.is_available,
            duration=t.duration,
            sources=[SourceOut.from_row(r) for r in (sources or [])],
            album_id=(t.album_id or None) if album is not None else None,
            canonical_album_artist=album["album_artist"] if album is not None else None,
            canonical_album=album["album"] if album is not None else None,
            display_album=album["display_album"] if album is not None else None,
            display_album_artist=(
                album["display_album_artist"] if album is not None else None
            ),
            album_art_version=album["art_version"] if album is not None else None,
            track_total=t.track_total or None,
            disc_total=t.disc_total or None,
            compilation=t.compilation,
            original_date=t.original_date,
            mb_release_group_id=t.mb_release_group_id,
            mb_artist_ids=t.mb_artist_ids,
            composer=t.composer,
            sort_artist=t.sort_artist,
            sort_album_artist=t.sort_album_artist,
            sort_album=t.sort_album,
            sort_title=t.sort_title,
            isrc=t.isrc,
            catalog_number=t.catalog_number,
        )


class ArtistOut(BaseModel):
    name: str
    play_time: float  # total elapsed playback seconds
    top_album: str | None

    @classmethod
    def from_artist(cls, a: ArtistInfo) -> "ArtistOut":
        return cls(name=a.name, play_time=a.play_time, top_album=a.top_album)


class StatsOut(BaseModel):
    track_count: int
    album_count: int
    artist_count: int
    total_play_seconds: float
    total_track_plays: int
    albums_played: int
    top_artist_name: str | None
    top_artist_seconds: float | None
    top_tracks: list[TrackOut]

    @classmethod
    def from_stats(cls, s: LibraryStats, top_tracks_out: list[TrackOut]) -> "StatsOut":
        return cls(
            track_count=s.track_count,
            album_count=s.album_count,
            artist_count=s.artist_count,
            total_play_seconds=s.total_play_seconds,
            total_track_plays=s.total_track_plays,
            albums_played=s.albums_played,
            top_artist_name=s.top_artist_name,
            top_artist_seconds=s.top_artist_seconds,
            top_tracks=top_tracks_out,
        )


class AlbumOut(BaseModel):
    album_artist: str
    album: str
    release_date: str
    track_count: int
    has_art: bool
    missing_album: bool = False
    # KAMP-554: a missing-album card is always exactly one track (album tag empty);
    # its canonical id is the stable lookup key instead of (album_artist, album).
    # None for real albums.
    track_id: int | None = None
    # MAX(file_mtime) across the album's tracks — appended to art URLs as ?v=
    # so the browser caches images by URL and only re-fetches when files change.
    art_version: float | None = None
    # MIN(date_added) across the album's tracks — used by the New Arrivals module.
    added_at: float | None = None
    # MAX(last_played) across the album's tracks — used by the Last Played module.
    last_played_at: float | None = None
    # SUM(play_count) / COUNT(*) across tracks — used by the Top Albums module.
    play_count_avg: float = 0.0
    # True when the user has favorited this album (KAMP-293).
    favorite: bool = False
    # True when any track in this album is individually favorited (KAMP-294).
    has_favorite_track: bool = False
    # 'local' | 'bandcamp' | 'mixed' — derived from constituent track sources.
    source: str = "local"
    # True when any track in this album has source != 'local'.
    has_remote_tracks: bool = False
    # Bandcamp sale_item_id parsed from constituent track file paths; None for local albums.
    sale_item_id: str | None = None
    # True when the album is a Bandcamp pre-order (some tracks not yet released).
    is_preorder: bool = False
    # Streamable-track count Bandcamp reports; 0 => no streamable version, so the
    # UI hides "Remove download" (KAMP-527). Snapshot; the server re-verifies.
    num_streamable_tracks: int = 0
    # Bandcamp album page URL — non-empty for Bandcamp albums (KAMP-367).
    album_url: str = ""
    # User-set display overrides for streaming albums (KAMP-467). None means no override.
    display_album: str | None = None
    display_album_artist: str | None = None
    # DISTINCT union of the album's track genres (KAMP-550); backs the library
    # genre filter. Canonical names, sorted NOCASE.
    genres: list[str] = []

    @classmethod
    def from_album_info(cls, a: "AlbumInfo") -> "AlbumOut":
        """Build from an AlbumInfo. The single mapping so a new field can't be
        dropped at a subset of the (many) construction sites (KAMP-550/554)."""
        return cls(
            album_artist=a.album_artist,
            album=a.album,
            release_date=a.release_date,
            track_count=a.track_count,
            has_art=a.has_art,
            missing_album=a.missing_album,
            track_id=a.missing_track_id,
            art_version=a.art_version,
            added_at=a.added_at,
            last_played_at=a.last_played_at,
            play_count_avg=a.play_count_avg,
            favorite=a.favorite,
            has_favorite_track=a.has_favorite_track,
            source=a.source,
            has_remote_tracks=a.has_remote_tracks,
            sale_item_id=a.sale_item_id,
            is_preorder=a.is_preorder,
            num_streamable_tracks=a.num_streamable_tracks,
            album_url=a.album_url,
            display_album=a.display_album,
            display_album_artist=a.display_album_artist,
            genres=a.genres,
        )


class PlayerStateOut(BaseModel):
    playing: bool
    position: float
    duration: float
    volume: int
    muted: bool = False
    current_track: TrackOut | None
    next_track: TrackOut | None = None
    buffering: bool = False
    # KAMP-814: the current wishlist track's streaming limit, when one applies:
    # {limit, plays, capped, tralbum_id, tralbum_type}. The renderer nudges on
    # the play that reaches the limit (plays + 1 >= limit), as Bandcamp does.
    streaming_limit: dict[str, Any] | None = None


class PlayRequest(BaseModel):
    album_artist: str
    album: str
    track_index: int = 0
    # KAMP-554: a missing-album track is addressed by its canonical id; real albums
    # leave id=None and resolve by (album_artist, album).
    id: int | None = None


class PlayPlaylistRequest(BaseModel):
    playlist_id: int
    start_index: int = 0


class PlayFilesRequest(BaseModel):
    start_index: int = 0
    # KAMP-552: canonical ids only.
    ids: list[int] = []


class SeekRequest(BaseModel):
    position: float


class TransportRequest(BaseModel):
    """An ambiguous transport press — the spacebar, an arrow key, a media key.

    The action rides in the body rather than the path so there is ONE route to
    exempt from the floor-demand middleware. Three sibling routes would be three
    entries in an exact-match tuple, which is three chances to add a fourth and
    forget.
    """

    action: Literal["play", "pause", "toggle", "next", "prev"]


class VolumeRequest(BaseModel):
    volume: int


class MuteRequest(BaseModel):
    muted: bool


class GenreFetchOut(BaseModel):
    genres: list[str]


class GenreMergeRequest(BaseModel):
    source: str
    target: str


class GenreRenameRequest(BaseModel):
    old: str
    new: str


class AllowlistAddRequest(BaseModel):
    name: str


class ShuffleRequest(BaseModel):
    shuffle: bool
    album_shuffle: bool = False


class RepeatRequest(BaseModel):
    mode: Literal["off", "queue", "album", "single"]


class ScanResult(BaseModel):
    added: int
    removed: int
    unchanged: int
    updated: int


class LibraryPathRequest(BaseModel):
    path: str


# Paths that must never be accepted as a library root, regardless of whether they
# exist and are directories. Entries are platform-specific: POSIX system roots on
# macOS/Linux, Windows system roots on Windows. Bare drive roots on Windows (e.g.
# C:\, D:\) are rejected separately in the validator via a len(parts) == 1 check
# so we don't have to enumerate every possible drive letter.
_FORBIDDEN_LIBRARY_ROOTS: frozenset[Path] = frozenset(
    Path(p).resolve()
    for p in (
        (
            r"C:\Windows",
            r"C:\Windows\System32",
            r"C:\Program Files",
            r"C:\Program Files (x86)",
            r"C:\ProgramData",
            r"C:\Users",
        )
        if sys.platform == "win32"
        else (
            "/",
            "/System",
            "/usr",
            "/bin",
            "/sbin",
            "/lib",
            "/etc",
            "/private/etc",
            "/var",
            "/private/var",
            "/Library",
            "/Applications",
            "/dev",
            "/proc",
            "/sys",
        )
    )
)


class FavoriteRequest(BaseModel):
    favorite: bool
    id: int  # KAMP-552: tracks are addressed by canonical id only


class AlbumFavoriteRequest(BaseModel):
    album_artist: str
    album: str
    favorite: bool


class ReorderDownloadsRequest(BaseModel):
    # KAMP-567: the desired order of the currently-'queued' items (a permutation);
    # the downloading item is fixed at the top and is not included.
    provider_item_ids: list[str]


class SearchOut(BaseModel):
    albums: list[AlbumOut]
    tracks: list[TrackOut]
    playlists: list[PlaylistSearchOut] = []


class QueueOut(BaseModel):
    tracks: list[TrackOut]
    # Index of the current track; -1 if empty; len(tracks) once the queue has
    # played to its end with repeat off, every track then history (KAMP-794).
    position: int
    shuffle: bool
    repeat: str


class AddToQueueRequest(BaseModel):
    id: int  # KAMP-552: tracks are addressed by canonical id only


class MoveQueueRequest(BaseModel):
    from_index: int
    to_index: int


class ReorderQueueRequest(BaseModel):
    order: list[int]


class InsertQueueRequest(BaseModel):
    index: int
    id: int  # KAMP-552: tracks are addressed by canonical id only


class AlbumQueueRequest(BaseModel):
    # One of three identities, resolved by _album_request_tracks: an album key
    # (album_artist + album), a missing-album track (id, KAMP-554), or explicit
    # ids in order (KAMP-809: a wishlist album's materialized tracks, which have
    # no albums row to key on).
    album_artist: str = ""
    album: str = ""
    id: int | None = None
    ids: list[int] | None = None


class InsertAlbumQueueRequest(AlbumQueueRequest):
    index: int


class RemoveFromQueueRequest(BaseModel):
    indices: list[int]


class SkipToRequest(BaseModel):
    position: int


class ConfigPatchRequest(BaseModel):
    key: str
    value: str


class LastfmConnectRequest(BaseModel):
    username: str
    password: str


class BandcampCookiePayload(BaseModel):
    cookies: list[dict[str, Any]]
    origins: list[dict[str, Any]] = []


class BandcampProxyFetchRequest(BaseModel):
    url: str
    method: str = "GET"
    headers: dict[str, str] = {}
    body: str | None = None


class TrackTagsRequest(BaseModel):
    title: str
    overwrite: bool = False


class BatchTrackEdit(BaseModel):
    """One track's new tag values (KAMP-848).

    ``fields`` is checked by hand (``tag_edit.check_fields``), not by this
    model: one bad value must fail its row, not the whole batch.
    """

    track_id: int
    #: ``TrackOut.file_version`` as read. Missing or null never matches a file.
    file_version: str | None = None
    fields: dict[str, Any]


class BatchTagsRequest(BaseModel):
    tracks: list[BatchTrackEdit]


class BatchTrackResult(BaseModel):
    track_id: int
    status: Literal["written", "deferred", "failed"]
    #: What the file now holds, or for ``deferred`` will. A ``failed`` row can
    #: list some: a row stops at its first failure.
    written_fields: list[str]
    #: A ``tag_edit`` reason, and the field it is about; null unless failed.
    reason: str | None = None
    field: str | None = None
    message: str | None = None
    #: The track as it is now, with a fresh ``file_version``; null if unknown.
    track: TrackOut | None = None


class BatchTagsOut(BaseModel):
    total: int
    written: int
    deferred: int
    summary: str
    results: list[BatchTrackResult]


class TrackMetaRequest(BaseModel):
    mb_recording_id: str


class RecheckApplyRequest(BaseModel):
    """Apply the Re-check preview named by *token* (KAMP-838)."""

    album_artist: str
    album: str
    token: str
    #: KAMP-863: ``kamp recheck --local-only``'s apply. Its plan is the
    #: KAMP-838 local one, which the server re-plans and compares, so it
    #: needs no cached preview. Every other apply does.
    local_only: bool = False


class AlbumTagsRequest(BaseModel):
    album: str | None = None
    album_artist: str | None = None
    # overwrite=True: replace any file that already exists at the target path.
    # skip_conflicts=True: leave colliding files at their old path, rename the rest.
    # Default (both False): stop on first collision and return 409.
    overwrite: bool = False
    skip_conflicts: bool = False


class AlbumTagsTrackResult(BaseModel):
    track_id: int
    old_path: str
    new_path: str
    error: str | None = None


class AlbumTagsDeferredResult(BaseModel):
    track_id: int
    op_id: int
    old_path: str
    new_path: str


class AlbumTagsOut(BaseModel):
    moved: list[TrackOut]
    # Tracks deferred because the file was playing when the PATCH arrived (KAMP-309).
    deferred: list[AlbumTagsDeferredResult] = []
    # Paths of files left at their original location due to skip_conflicts.
    skipped: list[str]
    failed: list[AlbumTagsTrackResult]


class TrackDisplayRequest(BaseModel):
    """Display-only overrides for a streaming track (KAMP-467, artist KAMP-582).

    Partial-update semantics: only fields present in the request body are
    written (checked via model_fields_set); an explicit null/empty clears
    that field's override.
    """

    display_title: str | None = None
    display_artist: str | None = None


class TrackArtistRequest(BaseModel):
    """Canonical per-track artist edit for a local track (KAMP-582)."""

    artist: str


class AlbumDisplayRequest(BaseModel):
    """Display-only overrides for a streaming album's title and artist (KAMP-467)."""

    album_artist: str
    album: str
    display_album: str | None = None
    display_album_artist: str | None = None


class AlbumMetaRequest(BaseModel):
    genre: str | None = None
    # Multi-value genre (KAMP-586): the album's full genre set, applied to every
    # track (replace). Supersedes the scalar `genre` when present.
    genres: list[str] | None = None
    label: str | None = None
    release_date: str | None = None
    mb_release_id: str | None = None


class AlbumMetaOut(BaseModel):
    tracks: list[TrackOut]


class MusicBrainzTrackOut(BaseModel):
    track_number: int
    disc_number: int
    title: str
    recording_mbid: str
    # Credited track artist (KAMP-583). Empty unless the release was hydrated
    # via lookup_release_by_mbid, which is the only path that requests it.
    artist: str = ""
    # Tracks on this track's disc (KAMP-844): the dialog compares it with the
    # library's own count for the disc. 0 when MusicBrainz lists no media.
    total_tracks: int = 0


class MusicBrainzReleaseOut(BaseModel):
    mbid: str
    release_group_mbid: str
    title: str
    album_artist: str
    release_date: str
    label: str
    release_type: str
    tracks: list[MusicBrainzTrackOut]
    # KAMP-844's "More fields": the release group's first release date (needs
    # the `release-groups` include) and the number of discs.
    original_date: str = ""
    total_discs: int = 0


class MusicBrainzCandidateOut(BaseModel):
    # Shallow by design: no tracks field, so "not yet hydrated" can never be
    # confused with "hydrated, zero matching tracks" (KAMP-584). The UI
    # hydrates a candidate on demand via /albums/musicbrainz/release/{mbid}.
    mbid: str
    release_group_mbid: str
    title: str
    album_artist: str
    release_date: str
    label: str
    release_type: str
    is_current: bool = False


class MusicBrainzLookupOut(BaseModel):
    # Ranked best-first; candidates[0] is the album's current release when
    # its stored mb_release_id still resolves (is_current=True).
    candidates: list[MusicBrainzCandidateOut]


class ItunesCandidateOut(BaseModel):
    title: str
    artist: str
    preview_url: str
    # mzstatic URL with "{size}" placeholder (e.g. "200x200bb") for the client
    # to substitute the desired resolution before calling the apply endpoint.
    artwork_url_template: str


class ItunesSearchOut(BaseModel):
    candidates: list[ItunesCandidateOut]


class ItunesApplyRequest(BaseModel):
    album_artist: str
    album: str
    # mzstatic URL template with "{size}" placeholder; server resolves to min_dimension.
    artwork_url_template: str


class BandcampProxyFetchResult(BaseModel):
    id: str
    status: int
    body: str
    content_type: str = "text/html"
    url: str | None = None


class PlaylistOut(BaseModel):
    id: int
    title: str
    favorite: bool
    track_count: int
    created_at: float
    updated_at: float
    last_played_at: float | None = None
    criteria: dict[str, Any] | None = None


class PlaylistSearchOut(PlaylistOut):
    source: str = "local"


class PlaylistTrackOut(BaseModel):
    playlist_track_id: int | None
    position: int
    id: int
    title: str
    artist: str
    album_artist: str
    album: str
    release_date: str
    track_number: int
    disc_number: int
    ext: str
    embedded_art: bool
    mb_release_id: str
    mb_recording_id: str
    genre: str
    label: str
    favorite: bool
    play_count: int
    last_played: float | None = None
    date_added: float | None = None
    source: str
    is_available: bool
    duration: float
    sources: list[SourceOut] = []
    # KAMP-613: canonical album identity so the playlist album view can resolve
    # art/navigation to the real album after a rename. IDENTITY CONTRACT:
    # `album_artist`/`album` above are the track's mutable TAG (row display only,
    # NEVER album identity); `canonical_*` (from the albums row via album_id) is
    # the art/nav key; `display_*` is render-only. All null for untagged
    # (missing-album) tracks — the UI routes those through the track_id path.
    album_id: int | None = None
    canonical_album_artist: str | None = None
    canonical_album: str | None = None
    display_album: str | None = None
    display_album_artist: str | None = None
    album_art_version: float | None = None


class CreatePlaylistRequest(BaseModel):
    title: str
    criteria: dict[str, Any] | None = None


class PatchPlaylistRequest(BaseModel):
    title: str | None = None
    favorite: bool | None = None


class UpdateCriteriaRequest(BaseModel):
    criteria: dict[str, Any]


class CriteriaPreviewRequest(BaseModel):
    criteria: dict[str, Any]


class AddTrackToPlaylistRequest(BaseModel):
    album_artist: str | None = None
    album: str | None = None
    id: int | None = None  # KAMP-552: single track by canonical id


class ReorderPlaylistRequest(BaseModel):
    track_ids: list[int]


# ---------------------------------------------------------------------------
# Bandcamp proxy URL allowlist
# ---------------------------------------------------------------------------

# Only requests targeting these hostnames (or subdomains) may be forwarded to
# Electron's net.fetch, which carries Bandcamp session cookies.  This prevents
# a malicious extension or local process from exfiltrating credentials to an
# arbitrary host.  Defined in kamp_core.proxy_hosts so the discovery fetchers and
# the crate art proxy share one rule rather than three copies of it (KAMP-649);
# re-exported here because it was this module's name first.
_ALLOWED_PROXY_HOSTS = ALLOWED_PROXY_HOSTS

# SVG template for playlist placeholder art (KAMP-441).
# __TITLE__ is substituted with the (possibly-truncated) playlist title at request time.
_PLAYLIST_ART_TEMPLATE = """\
<svg viewBox="0 0 200 200" xmlns="http://www.w3.org/2000/svg">
  <rect width="200" height="200" fill="#141414"/>
  <circle cx="100" cy="100" r="86" fill="#1c1a16" stroke="#c4aa78" stroke-width="1.5"/>
  <circle cx="100" cy="100" r="78" fill="none" stroke="#2a2620" stroke-width="0.8"/>
  <circle cx="100" cy="100" r="70" fill="none" stroke="#2a2620" stroke-width="0.8"/>
  <circle cx="100" cy="100" r="62" fill="none" stroke="#2a2620" stroke-width="0.8"/>
  <circle cx="100" cy="100" r="54" fill="none" stroke="#2a2620" stroke-width="0.8"/>
  <circle cx="100" cy="100" r="46" fill="none" stroke="#2a2620" stroke-width="0.8"/>
  <circle cx="100" cy="100" r="38" fill="none" stroke="#2a2620" stroke-width="0.8"/>
  <circle cx="100" cy="100" r="32" fill="none" stroke="#2a2620" stroke-width="0.8"/>
  <circle cx="100" cy="100" r="26" fill="#bf7a20"/>
  <circle cx="100" cy="100" r="26" fill="none" stroke="#8a5515" stroke-width="1"/>
  <circle cx="100" cy="100" r="22.5" fill="none" stroke="#8a5515" stroke-width="0.6" stroke-dasharray="2.5 2"/>
  <!-- Title sits above the spindle hole (hole top y≈96.5); baseline at y=95 clears the hole -->
  <text x="100" y="95" text-anchor="middle" fill="#1c1a16"
        font-size="5.5" font-weight="700" letter-spacing="0.5"
        font-family="sans-serif">__TITLE__</text>
  <circle cx="100" cy="100" r="3.5" fill="#141414"/>
</svg>"""


# OS metadata filenames that macOS (and Windows) drop into every directory.
# These make rmdir() fail even on "empty" folders, so we remove them first.
_OS_METADATA_NAMES: frozenset[str] = frozenset(
    {".DS_Store", "Thumbs.db", "desktop.ini", ".Spotlight-V100", ".Trashes"}
)

_COVER_ART_EXTENSIONS: frozenset[str] = frozenset(
    {".jpg", ".jpeg", ".png", ".gif", ".webp", ".bmp", ".tiff", ".tif"}
)


def _scrub_os_metadata(directory: Path) -> None:
    """Remove known OS-generated metadata files from *directory*.

    Called before rmdir() so that Finder-created .DS_Store files don't prevent
    cleanup of otherwise-empty album/artist directories after a rename.
    """
    try:
        for entry in directory.iterdir():
            if entry.name in _OS_METADATA_NAMES:
                try:
                    entry.unlink()
                except OSError:
                    pass
    except OSError:
        pass


# Image types the local art cache will store (KAMP-680). An unknown mime is
# served but not cached rather than guessed at — a wrong extension would make the
# entry unreadable, and the mime has to survive the round trip through a filename.
_ART_MIME_EXT: dict[str, str] = {
    "image/jpeg": ".jpg",
    "image/png": ".png",
    "image/gif": ".gif",
    "image/webp": ".webp",
}
_ART_EXT_MIME: dict[str, str] = {ext: mime for mime, ext in _ART_MIME_EXT.items()}


#: Events that are pure telemetry: only the newest value has any worth, so they
#: are coalesced into a single slot rather than queued (KAMP-717). `audio.level`
#: arrives at ~20 Hz from the metering graph and a frame that is even one tick old
#: is already wrong on screen.
_COALESCED_EVENTS: frozenset[str] = frozenset({"audio.level"})

#: Upper bound on queued (non-coalesced) events per client. Generous: with the
#: 20 Hz flood coalesced away, the remaining traffic is state transitions, so this
#: is defence in depth against a future high-frequency event rather than a limit
#: anything should reach in practice.
_WS_QUEUE_MAXSIZE: int = 512


class _ClientSink:
    """Per-client event sink that cannot grow with the producer's rate.

    Replaces a bare unbounded ``asyncio.Queue`` (KAMP-717). That queue held one
    entry per event, and ``_notify_audio_level`` fires at ~20 Hz while the drain
    loop sends one event per iteration behind ``await ws.send_json`` — so the
    backlog grew without bound. Measured: 59,491 of 60,000 events retained, with
    ``gc.collect()`` freeing none, because they were live objects held by the
    queue. That accounted for roughly 460 MiB over a 16-hour session.

    Two mechanisms, because the two kinds of event want opposite things:

    * **Coalesced** (``_COALESCED_EVENTS``) land in a single slot, newest wins. A
      sentinel is queued only when the slot was empty, so telemetry occupies at
      most one queue entry no matter how fast it arrives.
    * **Everything else** queues in order, bounded, dropping the *oldest* on
      overflow. These are idempotent refresh signals, so recency is what matters
      — and the ping path re-sends a full snapshot anyway.

    Not thread-safe by design: every mutation is scheduled onto the event loop
    via ``call_soon_threadsafe``, so it only ever runs on the loop thread.
    """

    #: Queued in place of a coalesced event to wake the drain loop. Never sent.
    _SENTINEL: Final[dict[str, Any]] = {"__coalesced__": True}

    def __init__(self, maxsize: int = _WS_QUEUE_MAXSIZE) -> None:
        self._queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
        self._maxsize = maxsize
        self._latest: dict[str, Any] | None = None
        self._dropped = 0

    def push(self, event: dict[str, Any]) -> None:
        """Record *event*. Runs on the event loop thread; never blocks or raises."""
        if event.get("type") in _COALESCED_EVENTS:
            had_pending = self._latest is not None
            self._latest = event
            if not had_pending:
                # Only the first level since the last delivery takes a slot.
                self._queue.put_nowait(self._SENTINEL)
            return

        while self._queue.qsize() >= self._maxsize:
            try:
                dropped = self._queue.get_nowait()
            except asyncio.QueueEmpty:  # pragma: no cover - qsize said otherwise
                break
            # A dropped sentinel would orphan the pending level, so re-arm it.
            if dropped is self._SENTINEL and self._latest is not None:
                self._latest = None
            self._dropped += 1
            if self._dropped in (1, 100, 1000):
                logger.warning(
                    "ws sink over %d events; dropping oldest (%d dropped so far)",
                    self._maxsize,
                    self._dropped,
                )
        self._queue.put_nowait(event)

    async def get(self) -> dict[str, Any]:
        """Await the next event to send, resolving a coalesced slot to its newest
        value."""
        while True:
            event = await self._queue.get()
            if event is not self._SENTINEL:
                return event
            latest = self._latest
            self._latest = None
            if latest is not None:
                return latest
            # Sentinel without a value: its level was consumed by an overflow
            # re-arm. Nothing to send, so wait for the next event.

    def pending(self) -> int:
        """Number of events currently held — queued plus any coalesced slot.

        The property under test: this must not grow with the producer's rate.
        """
        return self._queue.qsize()


def _scrub_cover_art(directory: Path) -> None:
    """Remove image files and macOS resource forks from *directory*.

    Called before rmdir() on an album directory being vacated by
    remove_download, so cover.jpg and similar bundled artwork files don't
    prevent cleanup.  Only touches the top level — does not recurse.
    """
    try:
        for entry in directory.iterdir():
            if entry.is_file() and (
                entry.suffix.lower() in _COVER_ART_EXTENSIONS
                or entry.name.startswith("._")
            ):
                try:
                    entry.unlink()
                except OSError:
                    pass
    except OSError:
        pass


def _only_audio_in(directory: Path, files: list[Path]) -> bool:
    """Whether *files* are all the audio under *directory*.

    Renaming a folder moves everything in it. An album spread over two folders
    has their common parent as its "directory", which can be the artist's.
    """
    known = set(files)
    return all(
        p in known
        for p in directory.rglob("*")
        if p.suffix.lower() in AUDIO_SUFFIXES
        # AppleDouble companions of the files themselves, not music.
        and not p.name.startswith("._")
    )


def _warn_tag_write_skipped(track: Track) -> None:
    """Log that a tag write was skipped because the file is gone (KAMP-789).

    A file renamed or deleted outside Kamp leaves a stale DB path. The writers
    raise FileNotFoundError rather than recreate it, and the endpoints treat that
    as "nothing to retag": the DB change still applies and the next scan
    reconciles the path.
    """
    logger.warning(
        "tag write skipped for track %d: file missing on disk (%s)",
        track.id,
        track.file_path,
    )


def _dedupe_casefold(names: list[str]) -> list[str]:
    """Order-preserving case-insensitive dedupe (KAMP-607).

    Used to collapse a merged-away source into an existing target before writing
    the file tag, so a track that had both source and target doesn't get the
    survivor written twice.
    """
    seen: set[str] = set()
    out: list[str] = []
    for name in names:
        if name.casefold() not in seen:
            seen.add(name.casefold())
            out.append(name)
    return out


def _tracks_out(index: LibraryIndex, tracks: "list[Track]") -> list[TrackOut]:
    """Serialize a list of tracks to TrackOut with sources batch-fetched (KAMP-537).

    One sources_for_track_ids call for the whole list (no N+1). Synthetic queue
    restore stubs (id=0) are excluded from the batch and get an empty sources
    list. Use this instead of a bare `[TrackOut.from_track(t) for t in ...]`.

    KAMP-633: canonical album identity is batch-resolved in one query
    (album_identity_for_ids) so album cards / "Go to Album" don't key on the tag.

    KAMP-826: the album link and album tags come from the DB, not the track
    object. A queue's tracks are snapshots (KAMP-790), and a bought wishlist
    album gains its album row after it was queued (KAMP-812): from the snapshot
    it still read as album-less, so "Go to Album" missed the owned album.
    """
    ids = [t.id for t in tracks if t.id]
    src_map = index.sources_for_track_ids(ids)
    links = index.album_links_for_track_ids(ids)
    current = [
        (
            dataclasses.replace(
                t,
                album_id=links[t.id]["album_id"] or 0,
                album_artist=links[t.id]["album_artist"],
                album=links[t.id]["album"],
            )
            if t.id in links
            else t
        )
        for t in tracks
    ]
    album_ids = {t.album_id for t in current if t.album_id}
    # No query at all for untagged tracks: the player state serializes per ping.
    album_map = index.album_identity_for_ids(album_ids) if album_ids else {}
    return [
        TrackOut.from_track(t, src_map.get(t.id, []), album_map.get(t.album_id))
        for t in current
    ]


def _tracks_out_with_versions(
    index: LibraryIndex, tracks: "list[Track]"
) -> list[TrackOut]:
    """:func:`_tracks_out` plus what an editor of the local files needs.

    The ``file_version`` (KAMP-848), the totals and the pending title (KAMP-849).
    """
    out = _tracks_out(index, tracks)
    for track, item in zip(tracks, out):
        if track.is_remote:
            continue
        pending = index.deferred_payload(track.id) or {}
        item.pending_title = pending.get("title")
        # Before the tags: a file changed in between then reads as stale.
        item.file_version = file_version(track.file_path)
        if item.file_version is not None:
            tags = read_track_tags(track.file_path)
            # A total still queued for a playing file is the one a batch checks.
            queued = pending.get("fields") or {}
            item.track_total = queued.get("track_total") or tags.track_total
            item.disc_total = queued.get("disc_total") or tags.disc_total
    return out


def _track_out(index: LibraryIndex, track: Track) -> TrackOut:
    """Serialize a single track to TrackOut with its sources (KAMP-537).

    The same reads as :func:`_tracks_out`, so the player state's
    ``current_track`` can't drift from the queue's copy of it (KAMP-826).
    """
    return _tracks_out(index, [track])[0]


async def _validate_proxy_url(url: str, index: LibraryIndex) -> str:
    """Admit *url* to the Electron relay, or raise 422 and log why.

    Three sources of trust: the static Bandcamp hosts, and the custom artist
    domains of albums in the user's collection (KAMP-638) or on their wishlist
    (KAMP-813). Bandcamp's authenticated API supplied both lists -- never the
    caller. Everything goes through the strict parse first, so Python and
    Chromium cannot disagree about which host this is.
    """
    host = strict_https_host(url)
    if host is not None:
        if proxy_host_allowed(host, _ALLOWED_PROXY_HOSTS, frozenset()):
            return url
        # Only now touch the DB, off the event loop: a lock wait behind the
        # sync subprocess must not stall the WebSocket and playback control.
        # One thread hop for both reads rather than two.
        album_hosts = await asyncio.to_thread(
            lambda: index.collection_album_hosts() | index.wishlist_album_hosts()
        )
        if proxy_host_allowed(host, _ALLOWED_PROXY_HOSTS, album_hosts):
            return url
    # A caller only sees the 422; without this line the skip is invisible in
    # the daemon log (the original KAMP-638 symptom).
    logger.warning("proxy-fetch rejected host=%r url=%.200r", host, url)
    raise HTTPException(
        status_code=422,
        detail=f"Proxy URL host not allowed: {urlparse(url).hostname or ''}",
    )


def _materialize_stream_tracks_or_422(
    index: LibraryIndex,
    item: dict[str, Any],
    get_bandcamp_session: "Callable[[], dict[str, Any] | None] | None",
) -> None:
    """Fetch + upsert bandcamp:// stream rows for a download-mode album (KAMP-527).

    Called from the DELETE-download endpoint before any deletion so a downloaded
    album gains the streamable representation it never had. Any failure — no
    session, no album_url, network/parse error, or an empty result (Bandcamp has
    no streamable version) — raises HTTP 422 so the caller deletes nothing. The
    underlying upsert carries its own rollback discipline.
    """
    album_url = item.get("album_url") or ""
    sale_item_id = str(item.get("sale_item_id") or "")
    session_data = get_bandcamp_session() if get_bandcamp_session else None
    if not session_data or not album_url:
        raise HTTPException(
            status_code=422,
            detail=(
                "Log in to Bandcamp to revert this download — a streamable "
                "version must be fetched before the local files are removed."
            ),
        )
    from kamp_daemon.bandcamp import (  # noqa: PLC0415
        _make_requests_session,
        fetch_album_tracks,
    )

    try:
        session = _make_requests_session(session_data)
        tracks = fetch_album_tracks(
            album_url,
            int(sale_item_id),
            item.get("band_name") or "",
            item.get("item_title") or "",
            session,
        )
    except Exception as exc:  # network, parse, or auth failure
        raise HTTPException(
            status_code=422,
            detail="Could not fetch the streamable version from Bandcamp.",
        ) from exc

    if not tracks:
        raise HTTPException(
            status_code=422,
            detail=(
                "No streamable version available for this album. Removing the "
                "download would remove it from your library, so it was kept."
            ),
        )
    index.materialize_stream_tracks(sale_item_id, tracks)


#: POSTs under /api/v1/player/ that do NOT claim the floor from a Crate preview.
#:
#: The middleware that uses this (``_preview_yields_to_transport``) parks the
#: preview on everything it is not told to spare, and that default is right:
#: ~15 endpoints there can start playback, several only conditionally, and
#: forgetting one leaves preview audio playing under the user's own music. The
#: list below is the set that starts nothing, so parking for them is a false
#: positive.
#:
#: * **volume / mute** — not a demand for the floor but a change to how loud
#:   everything is, so they are mirrored onto the preview instead.
#: * **transport** — arbitrates for itself (KAMP-736) and parks the preview on
#:   its own whenever it decides main wins. It has to: being listed here means
#:   nothing does it on its behalf.
#: * **the queue group** — a shipped bug (KAMP-736). Each only reorders rows and
#:   re-primes the lookahead; none calls play or resume. They were parking a
#:   playing preview, so dragging a queue row or toggling shuffle silently
#:   killed the record the user was listening to.
#:
#: At module scope, and pinned by ``TestFloorDemandExemptions``, so that adding
#: a path is a visible diff rather than a quiet widening of the rule. The
#: membership test is exact: a trailing slash or a sub-path is NOT exempt, which
#: is the safe direction to be wrong in.
_PREVIEW_SAFE_PLAYER_PATHS = (
    "/api/v1/player/volume",
    "/api/v1/player/mute",
    "/api/v1/player/transport",
    "/api/v1/player/queue/move",
    "/api/v1/player/queue/reorder",
    "/api/v1/player/queue/remove",
    "/api/v1/player/queue/insert",
    "/api/v1/player/shuffle",
    "/api/v1/player/repeat",
)

#: Previous restarts the track at or past this many seconds and steps back a
#: track before it (KAMP-793). Two seconds is the common player convention: long
#: enough that a double-press reliably reaches the previous track, short enough
#: that a single press after the intro restarts.
_PREV_RESTART_THRESHOLD_SECS = 2.0


# ---------------------------------------------------------------------------
# App factory
# ---------------------------------------------------------------------------


def create_app(
    *,
    index: LibraryIndex,
    engine: MpvPlaybackEngine,
    queue: PlaybackQueue,
    library_path: Path | None = None,
    on_library_path_set: Callable[[Path], None] | None = None,
    ui_active_view: str = "library",
    ui_sort_order: str = "album_artist",
    ui_sort_dir: str = "asc",
    ui_queue_panel_open: int = 0,
    on_ui_state_set: Callable[[str, str], None] | None = None,
    config_values: dict[str, Any] | None = None,
    on_config_set: Callable[[str, str], None] | None = None,
    on_lastfm_connect: Callable[[str, str], None] | None = None,
    on_lastfm_disconnect: Callable[[], None] | None = None,
    on_bandcamp_login_complete: Callable[[dict[str, Any]], None] | None = None,
    get_bandcamp_session: Callable[[], dict[str, Any] | None] | None = None,
    on_bandcamp_disconnect: Callable[[], None] | None = None,
    on_bandcamp_sync_trigger: Callable[[], None] | None = None,
    on_bandcamp_sync_all_trigger: Callable[[], None] | None = None,
    # KAMP-728: lets the sync endpoints report started:false instead of
    # spawning a thread that would only decline. Reads the Syncer's own lock
    # rather than the sync-status string, so it also sees the poller's syncs —
    # which is the collision this exists for.
    is_bandcamp_syncing: Callable[[], bool] | None = None,
    on_genre_backfill_start: Callable[[], None] | None = None,
    on_genre_backfill_cancel: Callable[[], None] | None = None,
    on_crate_build_start: Callable[[], None] | None = None,
    # kamp_daemon.discovery_preview.PreviewPlayer; Any because kamp_core does
    # not depend on kamp_daemon. Never assign this to `engine` — create_app
    # wires main-player callbacks onto whatever it is given.
    preview_player: Any = None,
    # (item, add) -> machine reason. Performs the Bandcamp wishlist write and
    # answers "ok" or why not. Injected for the same reason preview_player is:
    # it needs Candidate and a provider session, and kamp_core cannot import
    # kamp_daemon.
    wishlist_write: Callable[[dict[str, Any], bool], str] | None = None,
    # (tralbum_id, tralbum_type) -> the album page's track list as a plain dict
    # (KAMP-808). Injected for the same reason as wishlist_write: the fetch
    # needs a provider session, and kamp_core cannot import kamp_daemon.
    wishlist_tracks: Callable[[str, str], dict[str, Any]] | None = None,
    # (tralbum_id, tralbum_type) -> materialized track ids (KAMP-809).
    wishlist_materialize: Callable[[str, str], dict[str, Any]] | None = None,
    # (tralbum_id, tralbum_type) -> machine reason (KAMP-811).
    wishlist_remove: Callable[[str, str], str] | None = None,
    on_allowlist_changed: Callable[[], None] | None = None,
    get_default_allowlist: Callable[[], list[str]] | None = None,
    dl_queue: _queue.Queue[str] | None = None,
    refresh_stream_url: Callable[[str, int], tuple[str, float] | None] | None = None,
    check_stream_url: Callable[[str], int] | None = None,
    # (tralbum_id, tralbum_type, position) -> a fresh wishlist stream URL
    # (KAMP-809): the daemon's WishlistTracklists.refresh_stream.
    refresh_wishlist_stream: (
        Callable[[str, str, int], tuple[str, float] | None] | None
    ) = None,
    art_cache_dir: Path | None = None,
    dev_mode: bool = False,
    auth_token: str | None = None,
    main_token: str | None = None,
    mb_search_fn: Callable[[str, str], list[Any]] | None = None,
    mb_release_fn: Callable[[str], Any] | None = None,
    genre_fetch_fn: Callable[[str, str], list[str]] | None = None,
    # KAMP-845: mbid -> (ReleaseValues, country), one MusicBrainz request
    # (kamp_daemon.review_worker.fetch_release). None: the Review API
    # proposes stored releases only.
    review_fetch_release: Callable[[str], Any] | None = None,
) -> FastAPI:
    """Return a configured FastAPI application.

    All mutable state (index, engine, queue) is owned by the caller.  This
    makes the app easy to test: pass mock objects, use TestClient, done.
    """
    app = FastAPI(title="Kamp", version="1")

    # Which of the two players the ambiguous controls address (KAMP-736). Built
    # here because both writers need the same instance: main's claim is made in
    # _notify_play_state_changed below, the preview's in discovery_api's
    # _push_preview, and the /transport route reads it. Exposed on app.state so
    # register_discovery_routes can reach it without a second constructor
    # argument threading through every caller.
    _floor = FloorClaim()
    app.state.transport_floor = _floor

    # Mutable containers for runtime-updatable state.
    # library_path can be changed via POST /api/v1/config/library-path.
    # scan_progress is written by the scan thread and read by GET /api/v1/library/scan/progress.
    # library_version is incremented by background scans; WebSocket connections
    # detect the bump on the next ping and push a "library.changed" notification.
    _state: dict[str, Any] = {
        "library_path": library_path,
        "scan_progress": {
            "active": False,
            "current": 0,
            "total": 0,
            "current_file": None,
            "current_artist": None,
            "top_artist": None,
            "num_albums": 0,
            "num_artists": 0,
        },
        # genre_backfill (KAMP-591): written by the backfill worker thread, read by
        # GET /api/v1/genres/backfill/progress (reconnecting clients) + pushed live
        # over the "genre_backfill.progress" WebSocket event. state ∈ idle/running/
        # done/cancelled.
        "genre_backfill": {"active": False, "done": 0, "total": 0, "state": "idle"},
        "ui_active_view": ui_active_view,
        "ui_sort_order": ui_sort_order,
        "ui_sort_dir": ui_sort_dir,
        "ui_queue_panel_open": ui_queue_panel_open,
        "library_version": 0,
        "config": dict(config_values) if config_values is not None else {},
        # Pending proxy-fetch requests from the Python daemon subprocess.
        # id → {"id", "url", "method", "headers", "body", "event", "result"}
        "bandcamp_proxy_requests": {},
        "buffering": False,
    }

    # Proxy-fetch events that were broadcast but had no WS client connected to
    # receive them.  Keyed by request ID so they can be removed when answered.
    # A newly-connected WS client receives these immediately so that requests
    # made before the client connected are not silently dropped.
    _pending_proxy_fetches: dict[str, dict[str, Any]] = {}

    # Active WebSocket sinks — one per connected client. Events are broadcast to
    # all of them so push notifications wake every client. A _ClientSink rather
    # than a bare asyncio.Queue because the queue was unbounded and the ~20 Hz
    # audio.level stream outran the drain loop (KAMP-717).
    _ws_queues: set[_ClientSink] = set()
    # The running event loop, captured on first WS connection (thread-safe puts
    # need call_soon_threadsafe, which requires the loop reference).
    _event_loop: asyncio.AbstractEventLoop | None = None

    def _broadcast(event: dict[str, Any]) -> None:
        """Thread-safe: hand *event* to every connected WebSocket client.

        Called from engine/worker threads, so the mutation is scheduled onto the
        loop — which is also what makes _ClientSink safe without a lock of its own.
        """
        if _event_loop is None:
            return
        for sink in list(_ws_queues):
            _event_loop.call_soon_threadsafe(sink.push, event)

    def _notify_library_changed() -> None:
        """Push library.changed to all connected WebSocket clients immediately."""
        _state["library_version"] += 1
        _broadcast({"type": "library.changed"})

    def _notify_track_changed() -> None:
        """Broadcast a track.changed push event to all connected WebSocket clients."""
        _broadcast({"type": "track.changed", **_state_snapshot().model_dump()})

    def _notify_play_state_changed() -> None:
        """Broadcast a play_state.changed push event to all connected WebSocket clients."""
        # Only clear buffering when mpv reports it is actively playing. During a
        # playing→playing track switch, mpv briefly sets pause=True as the old
        # file ends; clearing on that transition would kill the indicator before
        # the new file loads. Clearing on playing=True is redundant (file-loaded
        # already cleared it) but harmless.
        if engine.state.playing:
            _state["buffering"] = False
            # The main player's half of the floor claim (KAMP-736). This hook is
            # the single place mpv's pause property turns into `state.playing`
            # and it already fires only on a real change, so the claim lands
            # once per transition rather than per event.
            _floor.claim(MAIN)
        _broadcast({"type": "play_state.changed", **_state_snapshot().model_dump()})

    def _notify_album_download_status(sale_item_id: str, state: str) -> None:
        _broadcast(
            {
                "type": "bandcamp.album-download",
                "sale_item_id": sale_item_id,
                "state": state,
            }
        )

    app.state.notify_album_download_status = _notify_album_download_status

    def _notify_album_download_progress(
        sale_item_id: str, downloaded_bytes: int, total_bytes: int
    ) -> None:
        """Broadcast byte-level download progress for a single album (KAMP-436/566).

        Rides the same ``bandcamp.album-download`` event as the coarse state
        transitions. Carries a ``progress`` percentage (0–100) — kept for the
        KAMP-436 bottom-up album-art reveal — plus the raw ``downloaded_bytes`` /
        ``total_bytes`` for the Downloads view. Called from the syncer's download
        thread — ``_broadcast`` is thread-safe.
        """
        pct = min(100, downloaded_bytes * 100 // total_bytes) if total_bytes else 0
        _broadcast(
            {
                "type": "bandcamp.album-download",
                "sale_item_id": sale_item_id,
                "state": "downloading",
                "progress": pct,
                "downloaded_bytes": downloaded_bytes,
                "total_bytes": total_bytes,
            }
        )

    app.state.notify_album_download_progress = _notify_album_download_progress

    def _notify_download_queue() -> None:
        """Broadcast a structured snapshot of the whole download queue (KAMP-566).

        Emitted on every queue transition (enqueue / downloading / done / failed /
        retry) so the Downloads view can render the Now Downloading / Queued /
        Failed sections. Each item carries status, position, size, error text and
        the album snapshot (see ``download_queue_items``); failed items carry their
        ``error_text``, which is how download errors reach the UI. Called from the
        worker/endpoint threads — ``_broadcast`` is thread-safe.

        ``paused_until`` carries a rate-limit pause (KAMP-639) as a Unix
        timestamp, 0 when running. Without it the queue simply stops with every
        row still reading "queued", which is indistinguishable from a hang.
        """
        _broadcast(
            {
                "type": "download.queue",
                "items": index.download_queue_items(),
                "paused_until": _state.get("download_paused_until", 0.0),
            }
        )

    app.state.notify_download_queue = _notify_download_queue

    def _set_download_pause(until: float) -> None:
        """Record (and broadcast) that the queue is waiting out a rate limit.

        *until* is a Unix timestamp, or 0 to clear. The download worker owns the
        sleeping; this only makes it visible.
        """
        _state["download_paused_until"] = until
        _notify_download_queue()

    app.state.set_download_pause = _set_download_pause

    def _notify_bandcamp_sync_status(status_msg: str) -> None:
        """Broadcast sync state derived from the syncer's status_callback string.

        The syncer passes "" on idle and a non-empty string while syncing.
        Called from the syncer's background thread — _broadcast is thread-safe.
        """
        state = "idle" if not status_msg else "syncing"
        _broadcast({"type": "bandcamp.sync-status", "state": state})

    def _notify_pipeline_stage(
        stage: str,
        sale_item_id: str | None = None,
        committed: bool = False,
        album: str = "",
    ) -> None:
        """Broadcast the current pipeline stage to all connected WebSocket clients.

        stage is "" when idle, or a human-readable label ("Extracting", "Tagging",
        "Updating artwork", "Moving") while work is in progress.

        KAMP-562: *sale_item_id* identifies the album being processed (None for
        non-download drops) so a per-album card can show a tagging badge; the
        global pipeline indicator ignores it and reads only ``stage``.
        *committed* is True on the terminal "" reset only when the item reached
        the library, letting the UI tell success (rescan coming) from quarantine.
        KAMP-558: *album* is a human-readable album label ("" before extraction)
        so the pipeline indicator can show "Copying {album}…" / "Tagging {album}…".
        Called from the watcher thread — _broadcast is thread-safe.
        """
        _broadcast(
            {
                "type": "pipeline.stage",
                "stage": stage,
                "sale_item_id": sale_item_id,
                "committed": committed,
                "album": album,
            }
        )

    def _notify_audio_level(
        left_db: float, right_db: float, crest_db: float, peak_db: float
    ) -> None:
        """Broadcast real-time per-channel audio levels to WebSocket clients.

        Called from the engine's stdout reader thread at ~20 Hz.
        _broadcast is thread-safe (call_soon_threadsafe).
        """
        _broadcast(
            {
                "type": "audio.level",
                "left_db": left_db,
                "right_db": right_db,
                "crest_db": crest_db,
                "peak_db": peak_db,
            }
        )

    # Expose notifiers on app.state so the daemon can wire them into engine
    # callbacks (e.g. on_track_end, on_play_state_changed).
    app.state.notify_library_changed = _notify_library_changed
    app.state.notify_track_changed = _notify_track_changed
    app.state.notify_play_state_changed = _notify_play_state_changed
    app.state.notify_bandcamp_sync_status = _notify_bandcamp_sync_status
    app.state.notify_pipeline_stage = _notify_pipeline_stage

    def _notify_genre_backfill_progress(done: int, total: int, state: str) -> None:
        """Update the genre-backfill snapshot (for GET on reconnect) and push it
        live to WebSocket clients (KAMP-591)."""
        active = state == "running"
        _state["genre_backfill"] = {
            "active": active,
            "done": done,
            "total": total,
            "state": state,
        }
        _broadcast(
            {
                "type": "genre_backfill.progress",
                "active": active,
                "done": done,
                "total": total,
                "state": state,
            }
        )

    app.state.notify_genre_backfill_progress = _notify_genre_backfill_progress

    def _notify_deferred_op_completed(track_id: int, op_id: int) -> None:
        # Refresh the in-memory queue so the renamed track shows the new path/title
        # immediately; loadQueue() called by the frontend on library.changed will
        # then see consistent data rather than the stale pre-rename Track object.
        updated = index.get_track_by_id(track_id)
        if updated is not None:
            queue.update_track_by_id(track_id, updated)
        # Broadcast deferred_op.completed BEFORE library.changed (done in execute_op)
        # so the frontend clears the pip before the library reload re-renders.
        _broadcast(
            {"type": "deferred_op.completed", "track_id": track_id, "op_id": op_id}
        )

    app.state.notify_deferred_op_completed = _notify_deferred_op_completed

    def _notify_crate_purchase(items: list[dict[str, Any]]) -> None:
        """Tell the UI a crate pick came home (KAMP-654).

        Sent as a batch, not one event per item: attribution runs once per sync
        and a user who bought three picks since last launch would otherwise get
        three toasts into a single-slot 5s display, where each new one clears the
        previous early and two are lost outright.

        Carries artist and title because the crate snapshot cannot supply them —
        it only ever rebuilds the *latest* crate, so a pick bought out of crate 2
        while the user is looking at crate 7 has no card to read from.
        """
        _broadcast(
            {
                "type": "discovery.purchased",
                "items": [
                    {
                        "id": item["id"],
                        "artist": item["artist"],
                        "title": item["title"],
                    }
                    for item in items
                ],
            }
        )

    app.state.notify_crate_purchase = _notify_crate_purchase

    def _ws_sink_depth() -> int:
        """Largest pending-event count across connected clients (KAMP-717).

        The measurement that was skipped when the coalescing fix went in. The
        reproduction that motivated that fix used a client which never read, so
        it proved the sink *can* accumulate — not that it does with a real
        renderer attached. If this reads ~0 in a live session, the queue is not
        where the daemon's memory goes and the search continues elsewhere.
        """
        return max((s.pending() for s in _ws_queues), default=0)

    app.state.ws_sink_depth = _ws_sink_depth
    app.state.ws_client_count = lambda: len(_ws_queues)

    # Wired by the daemon after create_app() to suppress watcher events and
    # trigger a direct scan following a tag-edit file move.
    app.state.on_track_file_moved = None
    # Batch variant for album rename: suppress all moved pairs, then one scan.
    # Signature: (pairs: list[tuple[Path, Path]]) -> None
    app.state.on_album_tracks_moved = None
    # KAMP-838: after Re-check rewrites tags in place. An in-place write fires
    # no library-watcher event, so the daemon wires this to suppress + one
    # scan_now(). Signature: (paths: list[Path]) -> None
    app.state.on_tags_rewritten = None
    # KAMP-838: called with the unit's files BEFORE Re-check writes them. A
    # save that grows an MP3's tag rewrites the file, and the created + dir
    # modified events would schedule a second, debounced scan; suppressing
    # after the write is too late. Signature: (paths: list[Path]) -> None
    app.state.before_tags_rewrite = None
    # KAMP-838/863: runs a Re-check plan/apply in a child, the signature of
    # kamp_daemon.recheck_worker.run_recheck_in_subprocess: plan -> (json,
    # lookup), apply -> {"result", "baselines", "rereads", "review"}. None
    # means that spawn worker (imported lazily: kamp_core must not import
    # kamp_daemon at module level). Tests set an inline one.
    app.state.recheck_runner = None
    # KAMP-863: previews by token, so an apply writes the preview's own
    # lookup (two pools: a CLI run never evicts a UI preview).
    app.state.recheck_cache = RecheckPreviewCache()
    # KAMP-845's MusicBrainz cooldown, shared by the Review API's fetches and
    # Re-check's previews since KAMP-863: one per process, so a failure seen
    # by either refuses the other's clicks too.
    mb_gate = MusicBrainzGate()
    app.state.musicbrainz_gate = mb_gate
    # KAMP-845: the Review API's write phases, (plan) -> results. None means
    # the daemon's spawn workers (kamp_daemon.review_worker, imported lazily
    # for the same reason as recheck_runner). Tests set inline ones.
    app.state.review_accept_writer = None
    app.state.review_undo_writer = None

    # Pending debuff timer for last_played writes on skip endpoints (next/prev/skip-to).
    # Stored as a mutable cell so endpoint closures can replace it without nonlocal.
    _last_played_timer: list[_threading.Timer | None] = [None]

    def _record_track_started_immediate(fp: Path) -> None:
        """Write last_played now and cancel any pending debuff timer."""
        if _last_played_timer[0] is not None:
            _last_played_timer[0].cancel()
            _last_played_timer[0] = None
        index.record_track_started(fp)

    def _record_track_started_debounced(fp: Path) -> None:
        """Start a 5-second debuff timer; cancel any previous one first.

        Used by next/prev/skip-to so rapidly-skipped tracks don't appear in
        Last Played.  The timer fires _notify_track_changed() so the UI
        re-fetches albums and picks up the newly-written last_played value.
        """
        if _last_played_timer[0] is not None:
            _last_played_timer[0].cancel()

        def _fire(file_path: Path = fp) -> None:
            index.record_track_started(file_path)
            _notify_track_changed()
            _last_played_timer[0] = None

        t = _threading.Timer(5.0, _fire)
        _last_played_timer[0] = t
        t.start()

    def _resolve_playback(track: "Track") -> str:
        if track.is_remote:
            _state["buffering"] = True
            _broadcast({"type": "player.state", **_state_snapshot().model_dump()})
        try:
            return resolve_playback_uri(
                track,
                index,
                refresh_stream_url,
                check_stream_url,
                refresh_wishlist_stream=refresh_wishlist_stream,
            )
        except Exception:
            _state["buffering"] = False
            raise

    # Wire play-state change callback directly — the engine fires it from its
    # background reader thread whenever mpv's pause property flips.
    engine.on_play_state_changed = _notify_play_state_changed
    engine.on_audio_level = _notify_audio_level

    # Outermost on_file_loaded wrapper: clear buffering the moment mpv opens
    # the new file. Wraps the __main__.py chain (gapless preload + scrobble)
    # which is already assigned before create_app is called.
    _outer_on_file_loaded = engine.on_file_loaded

    def _on_file_loaded_clear_buffering() -> None:
        _state["buffering"] = False
        _broadcast({"type": "player.state", **_state_snapshot().model_dump()})
        if _outer_on_file_loaded is not None:
            _outer_on_file_loaded()

    engine.on_file_loaded = _on_file_loaded_clear_buffering

    # Magic playlist field_index: maps field name → set of playlist IDs whose
    # criteria reference that field.  Rebuilt at startup and after CRUD ops.
    field_index: dict[str, set[int]] = {}
    # Per-playlist timestamp of last broadcast (for ≤1 event/second debounce).
    _last_magic_broadcast: dict[int, float] = {}

    def _rebuild_field_index() -> None:
        new_index: dict[str, set[int]] = {}
        for playlist_id, mc in index.list_all_magic_criteria():
            for group in mc.groups:
                for cond in group.conditions:
                    new_index.setdefault(cond.field, set()).add(playlist_id)
        field_index.clear()
        field_index.update(new_index)

    def _on_fields_changed(fields: set[str]) -> None:
        """Broadcast magic_playlist.updated for each playlist affected by *fields*.

        Called from LibraryIndex mutation methods (which run on various threads).
        _broadcast is thread-safe. Debounce suppresses duplicate events within 1s.
        """
        affected: set[int] = set()
        for f in fields:
            affected |= field_index.get(f, set())
        if not affected:
            return
        import time as _t  # noqa: PLC0415

        now = _t.time()
        for pid in affected:
            if now - _last_magic_broadcast.get(pid, 0.0) < 1.0:
                continue
            _last_magic_broadcast[pid] = now
            _broadcast({"type": "magic_playlist.updated", "id": pid})

    index.on_fields_changed = _on_fields_changed
    # KAMP-841: a review dismissed, undone or made stale changes what the
    # library view shows; it fires after commit, in this process only.
    index.on_review_changed = _notify_library_changed
    _rebuild_field_index()
    app.state.field_index = field_index
    app.state.on_fields_changed = _on_fields_changed

    # Auth middleware must be defined before add_middleware(CORSMiddleware) so
    # CORS ends up as the outermost wrapper (handles OPTIONS preflight first).
    @app.middleware("http")
    async def _auth_middleware(request: Request, call_next: Any) -> Any:
        if auth_token is None or request.method == "OPTIONS":
            return await call_next(request)
        # Accept token via header (fetch/XHR) or query param (<img src> URLs).
        token = request.headers.get("X-Kamp-Token") or request.query_params.get("token")
        if token != auth_token:
            return Response(status_code=401)
        return await call_next(request)

    # KAMP-651: the main transport always wins over a Crate preview.
    #
    # A middleware rather than a call in each handler: there are ~15 endpoints
    # under /api/v1/player that start or alter playback, several of them only
    # conditionally, and forgetting one would leave preview audio playing
    # underneath the user's own music with no obvious cause. One rule cannot be
    # forgotten by the next endpoint anyone adds.
    #
    # The exceptions are in _PREVIEW_SAFE_PLAYER_PATHS at module scope, where a
    # test can import and pin them.

    @app.middleware("http")
    async def _preview_yields_to_transport(request: Request, call_next: Any) -> Any:
        if (
            request.method == "POST"
            and request.url.path.startswith("/api/v1/player/")
            and request.url.path not in _PREVIEW_SAFE_PLAYER_PATHS
        ):
            stop = getattr(app.state, "stop_preview", None)
            if stop is not None:
                try:
                    stop()
                except Exception:  # noqa: BLE001 - never break the transport
                    logger.warning("could not stop the preview", exc_info=True)
        return await call_next(request)

    # Restrict to origins kamp actually serves; wildcard would allow any page
    # open in any browser to read session cookies via cross-origin requests.
    _allowed_origins = [
        "http://localhost",
        "http://127.0.0.1",
        # Electron renderer in production loads from file://; Chromium serializes
        # that as the opaque origin "null" in the Origin request header.
        "null",
    ]
    # In dev mode, Vite picks the first free port from 5173 upward (5174, 5175,
    # …) when an earlier dev session left a stale listener behind. Match any
    # localhost port via regex so the renderer keeps working across restarts.
    _allowed_origin_regex: str | None = (
        r"^http://(localhost|127\.0\.0\.1):\d+$" if dev_mode else None
    )
    app.add_middleware(
        CORSMiddleware,
        allow_origins=_allowed_origins,
        allow_origin_regex=_allowed_origin_regex,
        allow_methods=["GET", "POST", "PUT", "DELETE", "PATCH"],
        # X-Kamp-Token must be listed so CORS preflight allows it.
        allow_headers=["Content-Type", "X-Kamp-Token"],
    )

    def _state_snapshot() -> PlayerStateOut:
        import time as _t

        current = queue.current()
        nxt = queue.peek_next()
        pos = engine.state.position
        # When mpv stops emitting time-pos events (e.g. after seeking near EOF
        # of an HTTP stream where the demuxer is at EOF but audio drains from
        # the hardware buffer), extrapolate position from wall-clock time so the
        # progress bar advances smoothly instead of freezing.
        if (
            engine.state.playing
            and engine.state.duration > 0
            and _t.time() - engine.state.position_updated_at > 0.3
            # KAMP-718: not while mpv is stalled refilling its demuxer cache.
            # A stall sets `paused-for-cache`, never `pause`, so `playing` stays
            # True and time-pos events stop — exactly the conditions above. Without
            # this guard the bar advances at 1x through frozen audio and sprints to
            # the end of the track. A frozen bar is the honest rendering of a stall.
            and not engine.state.paused_for_cache
        ):
            pos = min(
                pos + (_t.time() - engine.state.position_updated_at),
                engine.state.duration,
            )
        return PlayerStateOut(
            playing=engine.state.playing,
            position=pos,
            duration=engine.state.duration,
            volume=engine.state.volume,
            muted=engine.state.muted,
            current_track=_track_out(index, current) if current else None,
            next_track=_track_out(index, nxt) if nxt else None,
            buffering=_state["buffering"],
            streaming_limit=_streaming_limit(current),
        )

    def _streaming_limit(current: "Track | None") -> dict[str, Any] | None:
        if current is None or not current.id:
            return None
        state = index.wishlist_play_state(current.id)
        # A MagicMock index in tests answers with a mock; only a real dict counts.
        return state if isinstance(state, dict) else None

    # -----------------------------------------------------------------------
    # Library
    # -----------------------------------------------------------------------

    @app.get("/api/v1/albums", response_model=list[AlbumOut])
    def get_albums(sort: str = "album_artist", direction: str = "") -> list[AlbumOut]:
        # direction="" means use the natural per-key default (historical behaviour).
        sort_dir = direction if direction in ("asc", "desc") else None
        return [
            AlbumOut.from_album_info(a)
            for a in index.albums(sort=sort, sort_dir=sort_dir)
        ]

    @app.get("/api/v1/albums/top", response_model=list[AlbumOut])
    def get_top_albums(metric: str, limit: int = 0, since: float = 0) -> list[AlbumOut]:
        """Top named albums by a denormalized metric (KAMP-615).

        Powers the Top Albums / Last Played home modules cheaply, without the
        whole-library aggregate that GET /api/v1/albums runs. ``limit=0`` means
        no cap; ``since`` (unix seconds, ``last_played`` only) applies the Last
        Played day-window. An unknown metric is a 422.
        """
        try:
            albums = index.top_albums(
                metric,
                limit=limit if limit > 0 else None,
                since=since if since > 0 else None,
            )
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        return [AlbumOut.from_album_info(a) for a in albums]

    @app.get("/api/v1/stats", response_model=StatsOut)
    def get_stats(top_tracks: int = 3) -> StatsOut:
        s = index.get_stats(top_tracks_limit=top_tracks)
        return StatsOut.from_stats(s, _tracks_out(index, s.top_tracks))

    @app.get("/api/v1/artists/top", response_model=list[ArtistOut])
    def get_top_artists(limit: int = 10) -> list[ArtistOut]:
        return [ArtistOut.from_artist(a) for a in index.top_artists(limit)]

    @app.get("/api/v1/artists", response_model=list[str])
    def get_artists() -> list[str]:
        return index.artists()

    @app.get("/api/v1/genres", response_model=list[str])
    def get_genres() -> list[str]:
        """Every distinct genre in the library (KAMP-586), for autocomplete."""
        return index.all_genres()

    def _forget_deferred(track: "Track", fields: Mapping[str, Any], path: Path) -> None:
        """A direct write of *fields* makes the track's pending ones stale.

        Without this the drain puts the older value back (KAMP-848).
        """
        index.forget_deferred_fields(
            track.id, [name for name, v in fields.items() if v is not None], path
        )

    def _write_tags_or_500(
        track: "Track", fields: Mapping[str, Any], what: str = "tags"
    ) -> None:
        """Write *fields* to a track's file in place; the tag-only edits' writer.

        A missing file is logged and skipped (KAMP-789). Anything else is a 500
        before the DB changes, so the next scan finds the two still agreeing.
        """
        from kamp_core.library import write_fields_to_file

        try:
            write_fields_to_file(track.file_path, fields)
        except FileNotFoundError:
            _warn_tag_write_skipped(track)
        except Exception as exc:
            logger.exception(
                "%s write failed for track %d (%s)", what, track.id, track.file_path
            )
            raise HTTPException(
                status_code=500,
                detail=f"Failed to write {what} to {track.file_path}: {exc}",
            ) from exc
        _forget_deferred(track, fields, track.file_path)

    @app.delete("/api/v1/genres")
    def delete_genre(name: str) -> dict[str, Any]:
        """Remove a genre from every tagged track and the DB (KAMP-606).

        Strips the genre from each track's audio-file tag (skipping remote-only
        tracks, which have no local file) and then from the database, deleting
        the vocabulary entry. File writes happen BEFORE the DB mutation so a
        mid-way failure leaves the DB intact for the next scan to reconcile —
        mirroring patch_album_meta. `name` is a query param, not a path segment,
        because genre names can contain '/'.
        """
        name = name.strip()
        if not name:
            raise HTTPException(status_code=400, detail="Genre name required")
        # A running backfill writes genres off-thread; a concurrent removal could
        # race it (re-adding the vocab row or a track link). Refuse until it ends.
        if _state["genre_backfill"]["active"]:
            raise HTTPException(
                status_code=409,
                detail="Genre backfill in progress; try again once it finishes",
            )

        tracks = index.tracks_for_genre(name)
        for track in tracks:
            if track.is_remote:
                continue
            remaining = [
                g
                for g in index.genres_for_track(track.id)
                if g.casefold() != name.casefold()
            ]
            _write_tags_or_500(track, {"genres": remaining})

        updated = index.remove_genre(name)
        _notify_library_changed()
        return {"ok": True, "tracks_updated": updated}

    @app.get("/api/v1/genres/merges")
    def get_genre_merges() -> list[dict[str, str]]:
        """All active genre merges as {source, target} (KAMP-607)."""
        return index.list_genre_merges()

    @app.delete("/api/v1/genres/merge")
    def delete_genre_merge(source: str) -> dict[str, Any]:
        """Delete a genre merge rule (KAMP-610).

        Future-only: inbound *source* tags stop mapping to the target, but tracks
        already retagged under the rule keep the target. Query param, not path —
        genre names can contain '/'.
        """
        index.remove_genre_merge(source)
        _notify_library_changed()
        return {"ok": True}

    @app.post("/api/v1/genres/merge")
    def merge_genres(req: GenreMergeRequest) -> dict[str, Any]:
        """Merge one genre into another (KAMP-607).

        Retroactively retags every track carrying the source to the target (file
        tags first, skipping remote-only tracks, then the DB) and records the
        source->target rule so all future inbound genres map through it. Rejects
        chains and self-merges. Files-first ordering + 409-during-backfill mirror
        the remove-genre endpoint.
        """
        source = req.source.strip()
        target = req.target.strip()
        if _state["genre_backfill"]["active"]:
            raise HTTPException(
                status_code=409,
                detail="Genre backfill in progress; try again once it finishes",
            )
        # Validate BEFORE touching any files so a rejected merge writes nothing.
        try:
            index.validate_genre_merge(source, target)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

        for track in index.tracks_for_genre(source):
            if track.is_remote:
                continue
            mapped = _dedupe_casefold(
                [
                    target if g.casefold() == source.casefold() else g
                    for g in index.genres_for_track(track.id)
                ]
            )
            _write_tags_or_500(track, {"genres": mapped})

        updated = index.create_genre_merge(source, target)
        _notify_library_changed()
        return {"ok": True, "tracks_updated": updated}

    @app.post("/api/v1/genres/rename")
    def rename_genre(req: GenreRenameRequest) -> dict[str, Any]:
        """Rename a genre, applied to every tagged track (KAMP-608).

        Rewrites each non-remote track's audio-file tag (old -> new) then renames
        the genre in the DB; renaming onto an existing genre folds the two (one
        time). Files-first ordering + 409-during-backfill mirror the other genre
        mutation endpoints.
        """
        old = req.old.strip()
        new = req.new.strip()
        if _state["genre_backfill"]["active"]:
            raise HTTPException(
                status_code=409,
                detail="Genre backfill in progress; try again once it finishes",
            )
        # Validate BEFORE touching any files so a rejected rename writes nothing.
        try:
            index.validate_genre_rename(old, new)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

        for track in index.tracks_for_genre(old):
            if track.is_remote:
                continue
            mapped = _dedupe_casefold(
                [
                    new if g.casefold() == old.casefold() else g
                    for g in index.genres_for_track(track.id)
                ]
            )
            _write_tags_or_500(track, {"genres": mapped})

        updated = index.rename_genre(old, new)
        _notify_library_changed()
        return {"ok": True, "tracks_updated": updated}

    @app.get("/api/v1/genres/allowlist")
    def get_genre_allowlist() -> dict[str, list[str]]:
        """The user's allow-list additions + the shipped defaults (KAMP-610).

        `defaults` is the read-only shipped list (for the optional full-list view);
        it comes from a daemon-supplied callable so kamp_core never imports the
        daemon-side genre_sources module.
        """
        defaults = get_default_allowlist() if get_default_allowlist is not None else []
        return {"extras": index.list_allowlist_extras(), "defaults": defaults}

    @app.post("/api/v1/genres/allowlist")
    def add_genre_allowlist(req: AllowlistAddRequest) -> dict[str, Any]:
        """Add a user entry to the genre allow list (KAMP-610)."""
        try:
            index.add_allowlist_entry(req.name)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        if on_allowlist_changed is not None:
            on_allowlist_changed()
        return {"ok": True, "extras": index.list_allowlist_extras()}

    @app.post("/api/v1/genres/allowlist/revert")
    def revert_genre_allowlist() -> dict[str, Any]:
        """Revert the allow list to the shipped default (drop all extras). KAMP-610."""
        index.clear_allowlist_extras()
        if on_allowlist_changed is not None:
            on_allowlist_changed()
        return {"ok": True}

    @app.get("/api/v1/tracks/top", response_model=list[TrackOut])
    def get_top_tracks(limit: int = 10) -> list[TrackOut]:
        return _tracks_out(index, index.top_tracks(limit))

    @app.get("/api/v1/tracks", response_model=list[TrackOut])
    def get_tracks(
        album_artist: str,
        album: str,
        track_id: int | None = None,
        versions: bool = False,
    ) -> list[TrackOut]:
        # Query parameters instead of path segments — artist/album names may
        # contain slashes (e.g. "AC/DC") which would break URL path routing.
        # track_id addresses a missing-album track (album tag empty) where
        # (album_artist, album) is not a unique key; when present it takes precedence.
        # versions=true adds each file's file_version, for a batch tag edit.
        if track_id is not None:
            track = index.get_track_by_id(track_id)
            tracks = [track] if track else []
        else:
            tracks = index.tracks_for_album(album_artist, album)
        serialize = _tracks_out_with_versions if versions else _tracks_out
        return serialize(index, tracks)

    def _is_track_locked(track_id: int) -> bool:
        """Playing now, or in mpv's gapless-lookahead slot: don't touch the file."""
        c = queue.current()
        la = queue.peek_next()
        return (c is not None and c.id == track_id) or (
            la is not None and la.id == track_id
        )

    @app.patch("/api/v1/tracks/{track_id}/tags")
    def patch_track_tags(track_id: int, req: "TrackTagsRequest") -> Any:
        """Edit a track's title tag and rename the file on disk to match.

        Returns the updated track on success (200).  Returns 202 with
        ``{"deferred": true, "op_id": N}`` if the track is currently playing or
        queued as the gapless lookahead — the op runs after playback ends.
        Returns 404 if the track is not in the library.  Returns 409 with
        collision details if the computed target path already exists on disk;
        send the request again with overwrite=true to replace it.
        """
        return _retitle(track_id, req.title, overwrite=req.overwrite)

    def _retitle(
        track_id: int,
        title: str,
        *,
        overwrite: bool = False,
        moves: BatchMoves | None = None,
    ) -> Any:
        """:func:`patch_track_tags`, shared with the batch (KAMP-848).

        With *moves* this is one of a batch's renames: the batch starts the
        scan and sends the library notice, once, and a taken name is refused
        even for a locked track, whose drain would overwrite it unasked.
        """
        import shutil
        import time as _t

        from fastapi.responses import JSONResponse

        from kamp_core.library import write_fields_to_file
        from kamp_core.path_utils import make_path_vars, render_destination

        def _write_title_or_skip(t: "Track", title: str) -> bool:
            """Write the title tag; False when the file is missing on disk."""
            try:
                write_fields_to_file(t.file_path, {"title": title})
            except FileNotFoundError:
                _warn_tag_write_skipped(t)
                return False
            return True

        track = index.get_track_by_id(track_id)
        if track is None:
            raise HTTPException(status_code=404, detail="Track not found")

        lib_path: Path | None = _state["library_path"]
        if lib_path is None:
            raise HTTPException(status_code=503, detail="Library path not configured")

        path_template: str = (
            _state["config"].get("library.path_template")
            or "{album_artist}/{year} - {album}/{track:02d} - {title}.{ext}"
        )

        tags = make_path_vars(
            artist=track.artist,
            album_artist=track.album_artist,
            album=track.album,
            release_date=track.release_date,
            track=track.track_number,
            disc=track.disc_number,
            title=title,
            ext=track.ext,
        )
        old_path = track.file_path
        try:
            new_path = render_destination(tags, lib_path, path_template)
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc))

        # Detect case-only rename before the lock check so the payload is ready.
        is_case_only = str(old_path).lower() == str(new_path).lower() and str(
            old_path
        ) != str(new_path)

        # On case-insensitive filesystems (HFS+, APFS, NTFS) new_path.exists()
        # is True for the file itself after a case-only change: not a collision.
        collides = (
            str(old_path) != str(new_path) and not is_case_only and new_path.exists()
        )
        locked = _is_track_locked(track_id)
        if collides and not overwrite and (moves is not None or not locked):
            existing = index.get_track_by_path(new_path)
            raise HTTPException(
                status_code=409,
                detail={
                    "target_path": str(new_path),
                    "existing_track_id": existing.id if existing else None,
                },
            )

        # Defer if the track is currently playing or in the gapless-lookahead slot.
        # On Windows, open files cannot be renamed; on macOS/Linux the inode stays
        # valid but we defer everywhere for consistency (KAMP-309).
        if locked:
            data: dict[str, Any] = {
                "old_path": str(old_path),
                "new_path": str(new_path),
                "title": title,
                "is_case_only": is_case_only,
            }
            op_id = index.merge_deferred_op(track_id, data)
            return JSONResponse(
                status_code=202, content={"deferred": True, "op_id": op_id}
            )

        # KAMP-840: decided from the track read above, before any write, so a
        # scan that lands between the file write and the DB update can't hide it.
        title_edit = user_edits(track.id, {"title": track.title}, {"title": title})

        if str(old_path) == str(new_path):
            # Path unchanged — just update the title tag and DB.
            _write_title_or_skip(track, title)
            _forget_deferred(track, {"title": title}, old_path)
            index.move_track(
                old_path, old_path, title, _t.time(), tag_sources=title_edit
            )
            queue.update_track_path(old_path, old_path, title)
            if moves is None:
                _notify_library_changed()
            updated = index.get_track_by_id(track_id)
            return _track_out(index, updated)  # type: ignore[arg-type]

        if collides:
            # Overwrite requested: remove the conflicting DB entry.
            index.remove_track(new_path)

        # Order: write tags → move file → update DB.
        if not _write_title_or_skip(track, title):
            # The file is gone from disk (moved or deleted outside Kamp), so there
            # is nothing to retag or move: record the new title against the
            # existing path and leave the path for the next scan to reconcile.
            _forget_deferred(track, {"title": title}, old_path)
            index.move_track(
                old_path, old_path, title, _t.time(), tag_sources=title_edit
            )
            queue.update_track_path(old_path, old_path, title)
            if moves is None:
                _notify_library_changed()
            updated = index.get_track_by_id(track_id)
            return _track_out(index, updated)  # type: ignore[arg-type]
        if moves is not None:
            moves.expect([old_path, new_path])
        new_path.parent.mkdir(parents=True, exist_ok=True)
        if is_case_only:
            # Two-step via a temp name so the OS doesn't silently treat it as a no-op.
            tmp_path = old_path.with_suffix(f".kamp_rename{old_path.suffix}")
            shutil.move(str(old_path), tmp_path)
            shutil.move(str(tmp_path), new_path)
        else:
            shutil.move(str(old_path), new_path)

        new_mtime = _t.time()
        index.move_track(old_path, new_path, title, new_mtime, tag_sources=title_edit)
        _forget_deferred(track, {"title": title}, new_path)

        # Patch the in-memory queue so mpv's next file reference and the
        # player-state snapshot both use the new path immediately.
        queue.update_track_path(old_path, new_path, title)

        if moves is not None:
            moves.pairs.append((old_path, new_path))
        else:
            # Suppress FSEvents from this move and fire a reconciliation scan.
            notify_track_moved = getattr(app.state, "on_track_file_moved", None)
            if notify_track_moved is not None:
                try:
                    notify_track_moved(old_path, new_path)
                except Exception:
                    logger.exception("on_track_file_moved callback raised")
            _notify_library_changed()
        updated = index.get_track_by_id(track_id)
        return _track_out(index, updated)  # type: ignore[arg-type]

    def _batch_retitle(track_id: int, title: str, moves: BatchMoves) -> bool:
        """A batch's title rename; True when the file work was deferred."""
        from fastapi.responses import JSONResponse

        try:
            out = _retitle(track_id, title, moves=moves)
        except HTTPException as exc:
            raise _batch_error(exc, "A file with that name already exists") from exc
        return isinstance(out, JSONResponse)

    def _batch_rename_album(
        tracks: "list[Track]",
        now: tuple[str, str],
        wanted: tuple[str, str],
        moves: BatchMoves,
    ) -> AlbumOutcome:
        try:
            out = _rename_album(tracks, now, wanted, moves=moves)
        except HTTPException as exc:
            raise _batch_error(
                exc, "An album or folder with that name already exists"
            ) from exc
        return AlbumOutcome(
            deferred=frozenset(d.track_id for d in out.deferred),
            failed={f.track_id: f.error or "" for f in out.failed},
        )

    def _batch_error(exc: HTTPException, taken: str) -> Exception:
        """What a shared rename's HTTP error means to a batch row."""
        if exc.status_code == 409:
            return RenameRefused(taken)
        return RuntimeError(str(exc.detail))

    def _batch_after_moves(pairs: list[tuple[Path, Path]]) -> None:
        notify = getattr(app.state, "on_album_tracks_moved", None)
        if notify is not None:
            try:
                notify(pairs)
            except Exception:
                logger.exception("on_album_tracks_moved callback raised")

    @app.post("/api/v1/tracks/batch-tags", response_model=BatchTagsOut)
    def batch_tags(req: BatchTagsRequest) -> BatchTagsOut:
        """Edit many tracks' tags, with one result per track (KAMP-848).

        200 even when every row fails: read ``results``, which are in request
        order. A row whose file changed since the client read its
        ``file_version`` (``GET /tracks?versions=true``) is refused. Everything
        but the title and the album's names is written in place. A changed title
        renames the file; a changed album or album artist needs every local
        track of the album in the batch. 400 for an empty batch, 422 for the
        same track twice.
        """
        if not req.tracks:
            raise HTTPException(status_code=400, detail="No tracks to edit")
        if len({t.track_id for t in req.tracks}) != len(req.tracks):
            raise HTTPException(status_code=422, detail="A track is listed twice")
        host = BatchHost(
            is_locked=_is_track_locked,
            rename_title=_batch_retitle,
            rename_album=_batch_rename_album,
            before_write=_recheck_before_write,
            after_moves=_batch_after_moves,
            changed=_notify_library_changed,
        )
        rows = TagBatch(index, queue, host).run(
            [TrackEdit(t.track_id, t.file_version, t.fields) for t in req.tracks]
        )
        tracks = {
            out.id: out
            for out in _tracks_out_with_versions(
                index, [r.track for r in rows if r.track is not None]
            )
        }
        results = [
            BatchTrackResult(
                track_id=r.track_id,
                status=r.status,
                written_fields=list(r.written_fields),
                reason=r.problem.reason if r.problem else None,
                field=r.problem.field if r.problem else None,
                message=r.problem.message if r.problem else None,
                track=tracks.get(r.track_id),
            )
            for r in rows
        ]
        written = sum(r.status == "written" for r in results)
        return BatchTagsOut(
            total=len(results),
            written=written,
            deferred=sum(r.status == "deferred" for r in results),
            summary=f"{written} of {len(results)} written",
            results=results,
        )

    @app.patch("/api/v1/tracks/{track_id}/meta")
    def patch_track_meta(track_id: int, req: "TrackMetaRequest") -> "TrackOut":
        """Write a MusicBrainz recording ID to a track without renaming the file.

        Tag-only operation — no file move occurs.  Returns 404 if the track is
        not in the library.
        """
        track = index.get_track_by_id(track_id)
        if track is None:
            raise HTTPException(status_code=404, detail="Track not found")

        _write_tags_or_500(track, {"mb_recording_id": req.mb_recording_id}, "MBID")

        updated = index.update_track_mb_recording_id(
            track_id,
            req.mb_recording_id,
            tag_sources=user_edits(
                track.id,
                {"mb_recording_id": track.mb_recording_id},
                {"mb_recording_id": req.mb_recording_id},
            ),
        )
        _notify_library_changed()
        return _track_out(index, updated)  # type: ignore[arg-type]

    @app.patch("/api/v1/tracks/{track_id}/artist")
    def patch_track_artist(track_id: int, req: "TrackArtistRequest") -> Any:
        """Edit a local track's artist tag (KAMP-582). Tag-only — no rename.

        Artist is not part of the default path template, so unlike title edits
        no file move (and no collision handling) is needed. With a custom
        {artist} template the path drifts until the next title/album edit
        reconciles it — accepted trade-off. Streaming tracks use the display
        override (PATCH /display) instead: 400 here.

        If the track is currently playing or in the gapless-lookahead slot the
        DB (and thus the UI) updates immediately but the file write is
        deferred until the lock releases — a mutagen tag resize on a playing
        file shifts audio offsets under mpv's open handle (KAMP-309).
        """
        from fastapi.responses import JSONResponse

        track = index.get_track_by_id(track_id)
        if track is None:
            raise HTTPException(status_code=404, detail="Track not found")
        if track.is_remote:
            raise HTTPException(
                status_code=400,
                detail="Streaming tracks use the display override endpoint",
            )

        # KAMP-840: from the pre-read track; both branches update the DB now.
        artist_edit = user_edits(
            track.id, {"artist": track.artist}, {"artist": req.artist}
        )
        if _is_track_locked(track_id):
            op_id = index.merge_deferred_op(track_id, {"artist": req.artist})
            updated = index.update_track_artist(
                track_id, req.artist, tag_sources=artist_edit
            )
            if updated is not None:
                queue.update_track_by_id(track_id, updated)
            _notify_library_changed()
            return JSONResponse(
                status_code=202, content={"deferred": True, "op_id": op_id}
            )

        _write_tags_or_500(track, {"artist": req.artist}, "artist")

        updated = index.update_track_artist(
            track_id, req.artist, tag_sources=artist_edit
        )
        if updated is not None:
            queue.update_track_by_id(track_id, updated)
        _notify_library_changed()
        return _track_out(index, updated)  # type: ignore[arg-type]

    @app.get("/api/v1/deferred-ops")
    def get_deferred_ops() -> list[dict[str, Any]]:
        """Return pending deferred ops for frontend reconciliation on WS reconnect."""
        return index.list_pending_deferred_ops_summary()

    @app.post("/api/v1/tracks/favorite")
    def set_track_favorite(req: FavoriteRequest) -> dict[str, Any]:
        track = index.get_track_by_id(req.id)
        if track is None:
            raise HTTPException(status_code=404, detail="Track not found")
        # Feed the resolved track's canonical uri to the (still file_path-keyed)
        # stat/queue writers; KAMP-539 makes these id-native (KAMP-537).
        key = _canonical_track_uri(track.file_path)
        index.set_favorite(key, req.favorite)
        # Keep the in-memory queue in sync so the next player-state snapshot
        # reflects the new favorite value without requiring a queue reload. Keyed
        # on the canonical id (KAMP-538/532): the queued track's delivery uri may
        # have diverged from `key` (post-download preferred-source flip), which a
        # uri match would miss, reverting the UI on the next 4 Hz state poll.
        queue.update_favorite(track.id, req.favorite)
        return {"ok": True}

    @app.post("/api/v1/albums/favorite")
    def set_album_favorite(req: AlbumFavoriteRequest) -> dict[str, Any]:
        index.toggle_album_favorite(req.album_artist, req.album, req.favorite)
        return {"ok": True}

    # ------------------------------------------------------------ Re-check
    # KAMP-838, decided by evidence since KAMP-863. Sync handlers, so FastAPI
    # runs them on its thread pool and the event loop never waits on the
    # directory listing, the spawn child or MusicBrainz.
    #
    # Previews take no lock: they write nothing, and the UI can legitimately
    # send two at once (React StrictMode in dev, a double click). A CLI
    # preview is single-flight (a second one gets 409), so a `kamp recheck
    # --all` loop can't queue several BATCH lookups ahead of a UI preview.
    # Applies are exclusive per unit root: two over one unit would each pass
    # the token check and race on the same files, but a CLI run over one
    # album must not refuse a UI apply of another.
    #
    # MusicBrainz from a click (KAMP-808): the preview checks the shared
    # gate's cooldown before it spawns anything. During a cooldown nothing
    # is sent and the album previews as held, "MusicBrainz could not be
    # reached", with retry_after. A lookup that could not reach MusicBrainz
    # starts the cooldown; a refused preview never extends it, and neither
    # does a slow one (see recheck_worker.PLAN_TIMEOUT_SECONDS).
    _recheck_locks: dict[str, _threading.Lock] = {}
    _recheck_locks_guard = _threading.Lock()
    _recheck_cli_preview = _threading.Lock()

    def _recheck_unit_lock(root: str) -> _threading.Lock:
        with _recheck_locks_guard:
            return _recheck_locks.setdefault(root, _threading.Lock())

    def _recheck_run(op: str, unit: Any, **kwargs: Any) -> Any:
        runner = app.state.recheck_runner
        if runner is None:
            from kamp_daemon.recheck_worker import run_recheck_in_subprocess

            runner = run_recheck_in_subprocess
        return runner(op, unit, **kwargs)

    def _recheck_unit(album_artist: str, album: str) -> Any:
        from kamp_core.recheck import build_units, unit_for_album

        unit = unit_for_album(build_units(index.recheck_rows()), album_artist, album)
        if unit is not None:
            return unit
        if index.album_name_exists(album_artist, album):
            raise HTTPException(
                status_code=422, detail="Only local albums can be re-checked"
            )
        raise HTTPException(status_code=404, detail="Album not found")

    def _recheck_locked_paths() -> list[str]:
        """Files Re-check must not write: playing, or armed as the gapless next."""
        tracks = (queue.current(), queue.peek_next())
        return [str(t.file_path) for t in tracks if t is not None and not t.is_remote]

    def _recheck_rescan(paths: list[Path]) -> None:
        hook = getattr(app.state, "on_tags_rewritten", None)
        if hook is not None:
            try:
                hook(paths)
                return
            except Exception:
                logger.exception("on_tags_rewritten callback raised")
        # No daemon hook (`kamp server`) or it failed: scan here, or the DB
        # keeps the old tags until something else triggers a scan.
        lib_path: Path | None = _state["library_path"]
        if lib_path is not None:
            from kamp_core.library import LibraryScanner

            LibraryScanner(index).scan(lib_path)
        _notify_library_changed()

    def _recheck_before_write(paths: list[Path]) -> None:
        before = getattr(app.state, "before_tags_rewrite", None)
        if before is not None:
            before(paths)

    def _recheck_mark_user(unit: Any, data: dict[str, Any]) -> None:
        """KAMP-863: Re-check may overwrite a user edit (the user's call);
        the preview says which of its changes do."""
        from kamp_core.recheck import mark_user_edits

        ids = {rel: tid for rel, tid in zip(unit.files, unit.track_ids) if tid}
        try:
            sources = index.tag_sources_for(ids.values())
        except Exception:
            logger.warning("Reading tag sources for Re-check failed", exc_info=True)
            return
        mark_user_edits(data, {rel: sources.get(tid, {}) for rel, tid in ids.items()})

    def _recheck_mark_dismissed(unit: Any, data: dict[str, Any]) -> None:
        """KAMP-884: ``creates_review`` is the outcome's; a dismissed album
        whose tags stay the same gets no review, so the preview says so."""
        from kamp_core.recheck_apply import stays_dismissed

        try:
            if stays_dismissed(index, unit, data):
                data["review_dismissed"] = True
        except Exception:
            logger.warning("Reading the album's review failed", exc_info=True)

    def _recheck_plan(unit: Any, origin: str) -> tuple[dict[str, Any], Any]:
        from kamp_core.recheck_lookup_types import RecheckLookup

        left = mb_gate.retry_after()
        given = RecheckLookup.unavailable(left) if left > 0 else None
        data, lookup = _recheck_run(
            "plan",
            unit,
            lookup=given,
            priority="batch" if origin == "cli" else "interactive",
        )
        if (
            lookup is not None
            and lookup.requested
            and lookup.lookup == "failed"
            and given is None
        ):
            # MusicBrainz could not be reached: nothing more is sent from a
            # click until the cooldown ends. The preview it answered says so.
            wait = mb_gate.start_cooldown(lookup.retry_after or None)
            data.setdefault("musicbrainz", {})["retry_after"] = wait
        return data, lookup

    @app.post("/api/v1/albums/recheck/preview")
    def recheck_preview(
        album_artist: str, album: str, origin: Literal["ui", "cli"] = "ui"
    ) -> dict[str, Any]:
        """What Re-check would change on this album's files, and why. Writes nothing.

        KAMP-863: the outcome (auto-fix, fix and flag, hold) and its reasons,
        the matched release, each change's source (``local`` or
        ``musicbrainz``) and ``user: true`` on a field the user edited.
        KAMP-884: ``review_dismissed: true`` when an apply would leave the
        album out of Needs Review because it was dismissed there.
        """
        unit = _recheck_unit(album_artist, album)
        cli = origin == "cli"
        if cli and not _recheck_cli_preview.acquire(blocking=False):
            raise HTTPException(
                status_code=409,
                detail={
                    "code": "cli_preview_running",
                    "message": "Another kamp recheck preview is running.",
                },
            )
        started = _time.monotonic()
        try:
            data, lookup = _recheck_plan(unit, origin)
        finally:
            if cli:
                _recheck_cli_preview.release()
        # Measured for KAMP-863 (the harness and the user's own timing read
        # this line); keep the wording or update them with it.
        logger.info(
            "Re-check preview of %s took %.2f s (origin=%s, outcome=%s,"
            " musicbrainz=%s)",
            unit.root,
            _time.monotonic() - started,
            origin,
            data.get("outcome") or data.get("skip") or "local",
            "asked" if lookup is not None and lookup.requested else "not asked",
        )
        _recheck_mark_user(unit, data)
        _recheck_mark_dismissed(unit, data)
        if data.get("token") and not data.get("skip"):
            app.state.recheck_cache.put(
                data["token"], unit=unit, lookup=lookup, plan=data, origin=origin
            )
        return data

    def _recheck_apply_run(
        unit: Any, token: str, locked: list[str], lookup: Any
    ) -> Any:
        return _recheck_run("apply", unit, token=token, locked=locked, lookup=lookup)

    def _preview_expired() -> HTTPException:
        return HTTPException(
            status_code=409,
            detail={
                "code": "preview_expired",
                "message": "This preview has expired. Re-check the album again.",
            },
        )

    @app.post("/api/v1/albums/recheck/apply")
    def recheck_apply(req: RecheckApplyRequest) -> dict[str, Any]:
        """Write the preview named by ``req.token``, then rescan once.

        409 when the files changed since the preview (the user would get
        writes they never saw), the preview is no longer held
        (``preview_expired``: never a silent re-plan, which could pick
        another release), a Review accept or undo is writing the album, or
        another Re-check of the same album is running. The playing and
        queued-next files are left alone and listed as skipped. A flagged
        or held album gets a review row (KAMP-863); the result's ``review``
        says what became of it: ``open``, ``dismissed`` (it was dismissed
        and its tags are the same) or ``not_saved`` (KAMP-884).
        """
        from kamp_core.recheck_apply import RecheckBusy, apply_recheck

        unit = _recheck_unit(req.album_artist, req.album)
        if req.local_only:
            # KAMP-838's apply: re-plan locally and compare the token.
            plan, lookup = _recheck_run("plan", unit, local_only=True)
            if plan.get("token") != req.token:
                raise HTTPException(
                    status_code=409, detail="Files changed since the preview"
                )
        else:
            entry = app.state.recheck_cache.get(req.token)
            if entry is None or not entry.unit.holds(req.album_artist, req.album):
                raise _preview_expired()
            if entry.unit != unit:
                # A file came or went since the preview: its plan is stale.
                raise HTTPException(
                    status_code=409, detail="Files changed since the preview"
                )
            plan, lookup = entry.plan, entry.lookup
        lock = _recheck_unit_lock(unit.root)
        if not lock.acquire(blocking=False):
            raise HTTPException(status_code=409, detail="Re-check is already running")
        try:
            result = apply_recheck(
                index,
                unit,
                token=req.token,
                plan=plan,
                lookup=lookup,
                run_apply=_recheck_apply_run,
                locked=_recheck_locked_paths(),
                before_write=_recheck_before_write,
            )
        except RecheckBusy:
            raise HTTPException(
                status_code=409,
                detail={
                    "code": "review_write_running",
                    "message": "A review of this album is being written. Try again shortly.",
                },
            )
        finally:
            lock.release()
        if result.get("status") == "stale":
            raise HTTPException(
                status_code=409, detail="Files changed since the preview"
            )
        app.state.recheck_cache.pop(req.token)
        if result.get("written"):
            root = Path(result["root"])
            _recheck_rescan([root / w["path"] for w in result["written"]])
        return result

    @app.patch("/api/v1/albums/tags")
    def patch_album_tags(
        album_artist: str, album: str, req: "AlbumTagsRequest"
    ) -> "AlbumTagsOut":
        """Rename album title and/or album artist across every track in the album.

        The album directory is renamed atomically with os.rename() — no per-file
        moves.  Tag writes and DB updates happen after the rename.

        Collision: if the target directory already exists, returns 409.
        - overwrite=True: moves each file from the old dir into the existing target,
          overwriting any same-name files (merge).
        - skip_conflicts=True: moves only files whose names don't already exist in
          the target (partial merge).
        """
        tracks = index.tracks_for_album(album_artist, album)
        if not tracks:
            raise HTTPException(status_code=404, detail="Album not found")

        now = (album_artist, album)
        wanted = (
            req.album_artist if req.album_artist is not None else album_artist,
            req.album if req.album is not None else album,
        )
        if wanted == now:
            raise HTTPException(status_code=400, detail="No changes requested")
        return _rename_album(
            tracks,
            now,
            wanted,
            overwrite=req.overwrite,
            skip_conflicts=req.skip_conflicts,
        )

    def _rename_album(
        tracks: "list[Track]",
        now: tuple[str, str],
        wanted: tuple[str, str],
        *,
        overwrite: bool = False,
        skip_conflicts: bool = False,
        moves: BatchMoves | None = None,
    ) -> "AlbumTagsOut":
        """:func:`patch_album_tags`, shared with the batch (KAMP-848).

        *now* and *wanted* are (album artist, album). With *moves* this is one
        of a batch's renames: the batch starts the scan and sends the library
        notice, once, and a folder holding anything but *tracks* is left where
        it is while their files move out of it.
        """
        import os
        import shutil
        import sqlite3
        import time as _t

        from kamp_core.library import write_fields_to_file
        from kamp_core.path_utils import make_path_vars, render_destination

        album_artist, album = now
        new_album_artist, new_album = wanted

        # KAMP-840: what each pair's track changes, from the tracks read above.
        # Keyed on the pairs the DB update is given (failed and skipped tracks
        # are not in them), and artist only where the update rewrites it.
        by_path = {str(t.file_path): t for t in tracks}

        def _album_edits(
            pairs: list[tuple[Path, Path]],
        ) -> dict[int, dict[str, TagSource]]:
            out: dict[int, dict[str, TagSource]] = {}
            for old_p, _new_p in pairs:
                t = by_path.get(str(old_p))
                if t is None:
                    continue
                before = {"album": t.album, "album_artist": t.album_artist}
                after = {"album": new_album, "album_artist": new_album_artist}
                if t.artist == album_artist:
                    before["artist"] = t.artist
                    after["artist"] = new_album_artist
                out.update(user_edits(t.id, before, after))
            return out

        # Pre-flight: reject before any file or DB mutation if the target name
        # already exists as a different album (e.g. a streaming-only entry).
        # This prevents file operations from running when the DB write would
        # fail anyway, and ensures the check fires before any transaction opens.
        current_id = index._album_id(album_artist, album)
        target_id = index._album_id(new_album_artist, new_album)
        if target_id is not None and target_id != current_id:
            raise HTTPException(
                status_code=409, detail="Album name already exists in library"
            )

        lib_path: Path | None = _state["library_path"]
        if lib_path is None:
            raise HTTPException(status_code=503, detail="Library path not configured")

        path_template: str = (
            _state["config"].get("library.path_template")
            or "{album_artist}/{year} - {album}/{track:02d} - {title}.{ext}"
        )

        # Compute the target path for each track and derive the album directories.
        track_dest: list[tuple[Path, Path]] = []  # (old_path, new_path)
        for track in tracks:
            # A title still waiting for playback to end names the file too, or
            # this album's op would take the rename back (KAMP-848).
            pending = (
                index.deferred_payload(track.id) if _is_track_locked(track.id) else None
            )
            tags = make_path_vars(
                artist=track.artist,
                album_artist=new_album_artist,
                album=new_album,
                release_date=track.release_date,
                track=track.track_number,
                disc=track.disc_number,
                title=(pending or {}).get("title") or track.title,
                ext=track.ext,
            )
            try:
                new_path = render_destination(tags, lib_path, path_template)
            except ValueError as exc:
                raise HTTPException(status_code=422, detail=str(exc))
            track_dest.append((track.file_path, new_path))

        old_paths = [op for op, _ in track_dest]
        new_paths = [np for _, np in track_dest]

        # Album directory = common ancestor of the directories containing the tracks.
        # Using .parent before commonpath avoids returning a file path for single-track albums
        # (commonpath(['/a/b/f.mp3']) == '/a/b/f.mp3', not '/a/b').
        old_album_dir = Path(os.path.commonpath([str(p.parent) for p in old_paths]))
        new_album_dir = Path(os.path.commonpath([str(p.parent) for p in new_paths]))

        total = len(tracks)
        moved: list[TrackOut] = []
        deferred: list[AlbumTagsDeferredResult] = []
        skipped: list[str] = []
        failed: list[AlbumTagsTrackResult] = []
        notify_album_tracks_moved = getattr(app.state, "on_album_tracks_moved", None)
        moved_path_pairs: list[tuple[Path, Path]] = []
        db_pairs: list[tuple[Path, Path]] = []  # what the DB is told, old -> new

        def _album_fields(new_artist: str | None) -> dict[str, Any]:
            return {
                "album": new_album,
                "album_artist": new_album_artist,
                "artist": new_artist,
            }

        def _defer(
            track: "Track", old_path: Path, new_path: Path, new_artist: str | None
        ) -> None:
            """Queue a locked track's file work; its DB row is renamed now.

            The library then shows the whole album under its new name at once.
            The file stays at old_path until the drain moves it.
            """
            op_id = index.merge_deferred_op(
                track.id,
                {
                    "old_path": str(old_path),
                    "new_path": str(new_path),
                    "new_album": new_album,
                    "new_album_artist": new_album_artist,
                    "new_artist": new_artist,
                    "is_case_only": False,
                },
            )
            deferred.append(
                AlbumTagsDeferredResult(
                    track_id=track.id,
                    op_id=op_id,
                    old_path=str(old_path),
                    new_path=str(new_path),
                )
            )
            db_pairs.append((old_path, old_path))
            queue.update_track_album_tags(
                old_path, old_path, new_album, new_album_artist, new_artist=new_artist
            )

        # When any track is locked the atomic directory rename is skipped in
        # favour of per-file moves, so the locked track's file is never touched
        # until its deferred op drains (KAMP-309).
        per_file = any(_is_track_locked(t.id) for t in tracks)
        if moves is not None:
            per_file = per_file or not _only_audio_in(old_album_dir, old_paths)
            moves.expect(
                [
                    *old_paths,
                    *new_paths,
                    *(new_album_dir / p.relative_to(old_album_dir) for p in old_paths),
                ]
            )

        if old_album_dir == new_album_dir:
            # Tags changed but the path template produces the same directory.
            # Write tags in-place and update the DB — no filesystem move needed.
            _broadcast({"type": "album.rename.progress", "done": 0, "total": total})
            new_mtime = _t.time()
            for i, (track, (old_path, new_path)) in enumerate(zip(tracks, track_dest)):
                _broadcast({"type": "album.rename.progress", "done": i, "total": total})
                # When the per-track artist matches the old album_artist, update it
                # too — keeps TPE1/artist in sync with TPE2/album_artist.
                new_artist = new_album_artist if track.artist == album_artist else None
                if _is_track_locked(track.id):
                    _defer(track, old_path, new_path, new_artist)
                    continue
                try:
                    write_fields_to_file(old_path, _album_fields(new_artist))
                    _forget_deferred(track, _album_fields(new_artist), old_path)
                    # Nothing moves in this branch, so the DB keeps the path the
                    # file has. The rendered name can differ from it once a track
                    # number was edited (KAMP-848), and a row pointing at a file
                    # that isn't there is dropped by the next scan, stats and all.
                    db_pairs.append((old_path, old_path))
                    queue.update_track_album_tags(
                        old_path,
                        old_path,
                        new_album,
                        new_album_artist,
                        new_artist=new_artist,
                    )
                    updated = index.get_track_by_id(track.id)
                    if updated is not None:
                        moved.append(_track_out(index, updated))
                except Exception as exc:
                    logger.exception("tag write failed for %s", old_path)
                    failed.append(
                        AlbumTagsTrackResult(
                            track_id=track.id,
                            old_path=str(old_path),
                            new_path=str(new_path),
                            error=str(exc),
                        )
                    )
            if db_pairs:
                try:
                    index.rename_album_tracks_bulk(
                        db_pairs,
                        new_album,
                        new_album_artist,
                        new_mtime,
                        old_album_artist=album_artist,
                        tag_sources=_album_edits(db_pairs),
                    )
                except sqlite3.IntegrityError:
                    raise HTTPException(
                        status_code=409,
                        detail="Album name already exists in library",
                    )

        elif not new_album_dir.exists():
            # Happy path: target directory does not exist — atomic directory rename.
            _broadcast({"type": "album.rename.progress", "done": 0, "total": total})

            if per_file:
                # Cannot do atomic rename while any track is playing.  Fall back to
                # per-file moves so locked files stay in place until deferred ops drain.
                new_album_dir.parent.mkdir(parents=True, exist_ok=True)
                new_album_dir.mkdir(exist_ok=True)
                new_mtime = _t.time()
                for i, (track, (old_path, new_path)) in enumerate(
                    zip(tracks, track_dest)
                ):
                    _broadcast(
                        {"type": "album.rename.progress", "done": i, "total": total}
                    )
                    new_artist = (
                        new_album_artist if track.artist == album_artist else None
                    )
                    if _is_track_locked(track.id):
                        _defer(track, old_path, new_path, new_artist)
                        continue
                    try:
                        write_fields_to_file(old_path, _album_fields(new_artist))
                        new_path.parent.mkdir(parents=True, exist_ok=True)
                        shutil.move(str(old_path), str(new_path))
                        _forget_deferred(track, _album_fields(new_artist), new_path)
                        db_pairs.append((old_path, new_path))
                        moved_path_pairs.append((old_path, new_path))
                        queue.update_track_album_tags(
                            old_path,
                            new_path,
                            new_album,
                            new_album_artist,
                            new_artist=new_artist,
                        )
                        updated = index.get_track_by_id(track.id)
                        if updated is not None:
                            moved.append(_track_out(index, updated))
                    except Exception as exc:
                        logger.exception("album per-file move failed for %s", old_path)
                        failed.append(
                            AlbumTagsTrackResult(
                                track_id=track.id,
                                old_path=str(old_path),
                                new_path=str(new_path),
                                error=str(exc),
                            )
                        )
                if db_pairs:
                    try:
                        index.rename_album_tracks_bulk(
                            db_pairs,
                            new_album,
                            new_album_artist,
                            new_mtime,
                            old_album_artist=album_artist,
                            tag_sources=_album_edits(db_pairs),
                        )
                    except sqlite3.IntegrityError:
                        raise HTTPException(
                            status_code=409,
                            detail="Album name already exists in library",
                        )
            else:
                old_artist_dir = old_album_dir.parent
                new_artist_dir = new_album_dir.parent

                # When only the artist component changes and the old artist directory
                # contains nothing else, rename at the artist level in one syscall.
                # This matches the user's expectation: "Artist A/" → "Artist B/" directly,
                # rather than mkdir("Artist B"), rename album dir, rmdir("Artist A").
                try:
                    exclusive = not any(
                        e.name not in _OS_METADATA_NAMES
                        and e.name != old_album_dir.name
                        for e in old_artist_dir.iterdir()
                    )
                except OSError:  # pragma: no cover
                    exclusive = False

                rename_at_artist_level = (
                    old_album_dir.name == new_album_dir.name  # only artist dir changed
                    and old_artist_dir != new_artist_dir
                    and not new_artist_dir.exists()
                    and old_artist_dir != lib_path
                    and lib_path in old_artist_dir.parents
                    and exclusive
                )

                if rename_at_artist_level:
                    src, dst = old_artist_dir, new_artist_dir
                else:
                    new_album_dir.parent.mkdir(parents=True, exist_ok=True)
                    src, dst = old_album_dir, new_album_dir

                is_case_only = str(src).lower() == str(dst).lower() and str(src) != str(
                    dst
                )
                if (
                    is_case_only
                ):  # pragma: no cover — macOS HFS+ routes this to collision path
                    tmp = src.with_name(f"kamp_tmp_{src.name}")
                    os.rename(str(src), str(tmp))
                    os.rename(str(tmp), str(dst))
                else:
                    os.rename(str(src), str(dst))

                # Files are now under new_album_dir; write tags and bulk-update DB.
                # The directory rename already succeeded, so every file is at its new
                # path regardless of whether tag-writing succeeds.  Always include the
                # pair in db_pairs (DB must reflect the new path) and update the queue,
                # but report tag-write failures in failed[] rather than moved[].
                new_mtime = _t.time()
                for i, (track, (old_path, _)) in enumerate(zip(tracks, track_dest)):
                    _broadcast(
                        {"type": "album.rename.progress", "done": i, "total": total}
                    )
                    new_path = new_album_dir / old_path.relative_to(old_album_dir)
                    new_artist = (
                        new_album_artist if track.artist == album_artist else None
                    )
                    tag_write_ok = True
                    try:
                        write_fields_to_file(new_path, _album_fields(new_artist))
                    except Exception as exc:
                        logger.exception("tag write failed for %s", new_path)
                        tag_write_ok = False
                        failed.append(
                            AlbumTagsTrackResult(
                                track_id=track.id,
                                old_path=str(old_path),
                                new_path=str(new_path),
                                error=str(exc),
                            )
                        )
                    if tag_write_ok:
                        _forget_deferred(track, _album_fields(new_artist), new_path)
                    db_pairs.append((old_path, new_path))
                    moved_path_pairs.append((old_path, new_path))
                    queue.update_track_album_tags(
                        old_path,
                        new_path,
                        new_album,
                        new_album_artist,
                        new_artist=new_artist,
                    )
                    if tag_write_ok:
                        updated = index.get_track_by_id(track.id)
                        if updated is not None:
                            moved.append(_track_out(index, updated))

                try:
                    index.rename_album_tracks_bulk(
                        db_pairs,
                        new_album,
                        new_album_artist,
                        new_mtime,
                        old_album_artist=album_artist,
                        tag_sources=_album_edits(db_pairs),
                    )
                except sqlite3.IntegrityError:
                    raise HTTPException(
                        status_code=409,
                        detail="Album name already exists in library",
                    )

                # Album-level rename: clean up old artist dir if now empty.
                # (Artist-level rename already removed it by renaming the dir itself.)
                if not rename_at_artist_level:
                    _scrub_os_metadata(old_artist_dir)
                    try:
                        old_artist_dir.rmdir()
                    except OSError:
                        pass

        else:
            # Target directory already exists — collision.
            if not overwrite and not skip_conflicts:
                raise HTTPException(
                    status_code=409,
                    detail={
                        "collision_count": sum(1 for _ in new_album_dir.iterdir()),
                        "first_path": str(new_album_dir),
                    },
                )
            # Merge: move individual files into the existing target directory.
            new_mtime = _t.time()
            for i, (track, (old_path, new_path)) in enumerate(zip(tracks, track_dest)):
                _broadcast({"type": "album.rename.progress", "done": i, "total": total})
                # new_path here is the per-file destination inside new_album_dir.
                if new_path.exists() and skip_conflicts:
                    skipped.append(str(old_path))
                    continue
                new_artist = new_album_artist if track.artist == album_artist else None
                if _is_track_locked(track.id):
                    _defer(track, old_path, new_path, new_artist)
                    continue
                try:
                    write_fields_to_file(old_path, _album_fields(new_artist))
                    if old_path != new_path:
                        if new_path.exists() and overwrite:
                            index.remove_track(new_path)
                        new_path.parent.mkdir(parents=True, exist_ok=True)
                        shutil.move(str(old_path), str(new_path))
                        _forget_deferred(track, _album_fields(new_artist), new_path)
                    db_pairs.append((old_path, new_path))
                    moved_path_pairs.append((old_path, new_path))
                    queue.update_track_album_tags(
                        old_path,
                        new_path,
                        new_album,
                        new_album_artist,
                        new_artist=new_artist,
                    )
                    updated = index.get_track_by_id(track.id)
                    if updated is not None:
                        moved.append(_track_out(index, updated))
                except Exception as exc:
                    logger.exception(
                        "album merge failed for track %d (%s)", track.id, old_path
                    )
                    failed.append(
                        AlbumTagsTrackResult(
                            track_id=track.id,
                            old_path=str(old_path),
                            new_path=str(new_path),
                            error=str(exc),
                        )
                    )
            if db_pairs:
                try:
                    index.rename_album_tracks_bulk(
                        db_pairs,
                        new_album,
                        new_album_artist,
                        new_mtime,
                        old_album_artist=album_artist,
                        tag_sources=_album_edits(db_pairs),
                    )
                except sqlite3.IntegrityError:
                    raise HTTPException(
                        status_code=409,
                        detail="Album name already exists in library",
                    )
            # Remove old album dir if all files were moved out.
            _scrub_os_metadata(old_album_dir)
            try:
                old_album_dir.rmdir()
                old_parent = old_album_dir.parent
                if old_parent != lib_path and lib_path in old_parent.parents:
                    _scrub_os_metadata(old_parent)
                    old_parent.rmdir()
            except OSError:
                pass

        _broadcast({"type": "album.rename.progress", "done": total, "total": total})

        if moves is not None:
            moves.pairs += moved_path_pairs
        elif notify_album_tracks_moved is not None and moved_path_pairs:
            try:
                notify_album_tracks_moved(moved_path_pairs)
            except Exception:
                logger.exception("on_album_tracks_moved callback raised")

        if moves is None:
            _notify_library_changed()
        return AlbumTagsOut(
            moved=moved, deferred=deferred, skipped=skipped, failed=failed
        )

    @app.patch("/api/v1/tracks/{track_id}/display", response_model=TrackOut)
    def patch_track_display(track_id: int, req: "TrackDisplayRequest") -> TrackOut:
        """Set (or clear) display overrides for a streaming track (KAMP-467/582).

        Writes only to the DB — no file operations are performed. Partial
        update: a field absent from the body is left untouched, so a
        display_artist edit cannot clear a display_title override (or vice
        versa); an explicit null or empty string clears that field.
        Returns 404 if the track is not found, 400 for an empty body.
        """
        track = index.get_track_by_id(track_id)
        if track is None:
            raise HTTPException(status_code=404, detail="Track not found")
        fields = req.model_fields_set
        if not fields:
            raise HTTPException(status_code=400, detail="No changes requested")
        updated: Track | None = track
        # KAMP-840: a Track holds the effective value, so compare the raw
        # override columns to tell a real change (and a clear) from a no-op.
        overrides = index.display_overrides([track_id]).get(track_id, {})
        if "display_title" in fields:
            updated = index.update_track_display_title(
                track_id,
                req.display_title,
                tag_sources=display_edits(
                    track_id, overrides, {"display_title": req.display_title}
                ),
            )
        if "display_artist" in fields:
            updated = index.update_track_display_artist(
                track_id,
                req.display_artist,
                tag_sources=display_edits(
                    track_id, overrides, {"display_artist": req.display_artist}
                ),
            )
        # Patch the in-memory queue so Now Playing / SMTC / the scrobbler see
        # the override without a restart.
        if updated is not None:
            queue.update_track_by_id(track_id, updated)
        _notify_library_changed()
        return _track_out(index, updated)  # type: ignore[arg-type]

    @app.patch("/api/v1/albums/display", response_model=AlbumOut)
    def patch_album_display(req: "AlbumDisplayRequest") -> AlbumOut:
        """Set (or clear) display overrides for a streaming album (KAMP-467).

        Writes only to the DB — no file operations are performed.
        Passing null or empty string for a field clears that override.
        Returns 404 if the album is not found.
        """
        # KAMP-840: per track and per field; the request always carries both.
        album_ids = [t.id for t in index.tracks_for_album(req.album_artist, req.album)]
        after = {
            "display_album": req.display_album,
            "display_album_artist": req.display_album_artist,
        }
        edits: dict[int, dict[str, TagSource]] = {}
        for tid, before in index.display_overrides(album_ids).items():
            edits.update(display_edits(tid, before, after))
        result = index.update_album_display(
            req.album_artist,
            req.album,
            req.display_album,
            req.display_album_artist,
            tag_sources=edits,
        )
        if result is None:
            raise HTTPException(status_code=404, detail="Album not found")
        _notify_library_changed()
        return AlbumOut.from_album_info(result)

    @app.patch("/api/v1/albums/meta")
    def patch_album_meta(
        album_artist: str, album: str, req: "AlbumMetaRequest"
    ) -> "AlbumMetaOut":
        """Write genre, label, and/or release_date to every track in an album.

        Tag-only: no files are moved or renamed.  Only the fields present in
        the request body are written; omitted fields are left unchanged.
        """
        tracks = index.tracks_for_album(album_artist, album)
        if not tracks:
            raise HTTPException(status_code=404, detail="Album not found")

        if (
            req.genre is None
            and req.genres is None
            and req.label is None
            and req.release_date is None
            and req.mb_release_id is None
        ):
            raise HTTPException(status_code=400, detail="No changes requested")

        # Genre (multi-value, KAMP-586) goes through the shared apply_genres DB
        # service; the scalar `genre` is bridged for older callers. File writes
        # stay in this one is_remote-guarded loop so genre and label/date/mbid
        # are written in a single pass (apply_genres is DB-only).
        genre_list: list[str] | None
        if req.genres is not None:
            genre_list = req.genres
        elif req.genre is not None:
            genre_list = [req.genre] if req.genre.strip() else []
        else:
            genre_list = None

        for track in tracks:
            if track.is_remote:
                continue
            _write_tags_or_500(
                track,
                {
                    "genres": genre_list,
                    "label": req.label,
                    "release_date": req.release_date,
                    "mb_release_id": req.mb_release_id,
                },
            )

        # Genre → normalized tables (all tracks, local + remote); label/date/mbid
        # → the scalar path. update_album_meta must not also write genre or it
        # would clobber the normalized rollup with a flat string.
        # KAMP-840: user for each field a track's pre-read value differs in, so
        # the MusicBrainz dialog's always-sent mb_release_id records nothing
        # when it is unchanged. Genres compare as a set (case and order aside).
        edits: dict[int, dict[str, TagSource]] = {}
        for track in tracks:
            before: dict[str, Any] = {}
            after: dict[str, Any] = {}
            for name, value in (
                ("label", req.label),
                ("release_date", req.release_date),
                ("mb_release_id", req.mb_release_id),
            ):
                if value is not None:
                    before[name] = getattr(track, name)
                    after[name] = value
            if genre_list is not None:
                before["genre"] = genre_key(track.genre)
                after["genre"] = genre_key("; ".join(genre_list))
            edits.update(user_edits(track.id, before, after))

        if genre_list is not None:
            index.apply_genres([t.id for t in tracks], genre_list, mode="replace")
        index.update_album_meta(
            album_artist,
            album,
            label=req.label,
            release_date=req.release_date,
            mb_release_id=req.mb_release_id,
            tag_sources=edits,
        )
        _notify_library_changed()
        updated = index.tracks_for_album(album_artist, album)
        return AlbumMetaOut(tracks=_tracks_out(index, updated))

    _MAX_LOOKUP_CANDIDATES = 10

    def _to_candidate_out(r: Any, is_current: bool = False) -> MusicBrainzCandidateOut:
        return MusicBrainzCandidateOut(
            mbid=r.mbid,
            release_group_mbid=r.release_group_mbid,
            title=r.title,
            album_artist=r.album_artist,
            release_date=r.release_date,
            label=r.label,
            release_type=r.release_type,
            is_current=is_current,
        )

    def _to_release_out(r: Any) -> MusicBrainzReleaseOut:
        sorted_tracks = sorted(r.tracks.values(), key=lambda t: (t.disc, t.number))
        return MusicBrainzReleaseOut(
            mbid=r.mbid,
            release_group_mbid=r.release_group_mbid,
            title=r.title,
            album_artist=r.album_artist,
            release_date=r.release_date,
            label=r.label,
            release_type=r.release_type,
            tracks=[
                MusicBrainzTrackOut(
                    track_number=t.number,
                    disc_number=t.disc,
                    title=t.title,
                    recording_mbid=t.recording_mbid,
                    artist=t.artist,
                    total_tracks=t.total_tracks,
                )
                for t in sorted_tracks
            ],
            original_date=r.original_date,
            total_discs=r.total_discs,
        )

    @app.get("/api/v1/albums/musicbrainz", response_model=MusicBrainzLookupOut)
    async def get_album_musicbrainz(
        album_artist: str, album: str
    ) -> MusicBrainzLookupOut:
        """Fetch shallow MusicBrainz release candidates for an album (KAMP-584).

        One album-level search (no per-track calls, no per-candidate
        hydration) so the lookup stays interactive.  If the album already has
        a stored mb_release_id that still resolves, that release is pinned
        first with is_current=True; a dead stored id degrades to search-only.
        Candidates carry no track lists — the UI hydrates the viewed
        candidate via GET /api/v1/albums/musicbrainz/release/{mbid}.

        Returns 404 if no tracks are found or if MusicBrainz has no match.
        Returns 503 if mb_search_fn was not wired up at server construction.
        """
        if mb_search_fn is None:
            raise HTTPException(
                status_code=503, detail="MusicBrainz lookup not available"
            )

        tracks = index.tracks_for_album(album_artist, album)
        if not tracks:
            raise HTTPException(status_code=404, detail="Album not found")

        stored_mbid = next((t.mb_release_id for t in tracks if t.mb_release_id), "")

        def _do_lookup() -> tuple[Any | None, list[Any]]:
            pinned = None
            if stored_mbid and mb_release_fn is not None:
                try:
                    pinned = mb_release_fn(stored_mbid)
                except Exception:
                    # Deleted/merged-away id — the search results still stand.
                    logger.info(
                        "Stored MB release id %s no longer resolves; "
                        "falling back to search only",
                        stored_mbid,
                    )
            return pinned, mb_search_fn(album_artist, album)

        try:
            pinned, results = await asyncio.get_event_loop().run_in_executor(
                None, _do_lookup
            )
        except Exception as exc:
            # Network failures surface as 404 with the human-readable message
            # so the frontend can show "No match found".
            raise HTTPException(status_code=404, detail=str(exc)) from exc

        candidates: list[MusicBrainzCandidateOut] = []
        if pinned is not None:
            candidates.append(_to_candidate_out(pinned, is_current=True))
            # Dedupe on the id MB actually returned — a merged stored id
            # resolves to the target release, whose id may differ.
            results = [r for r in results if r.mbid != pinned.mbid]
        candidates.extend(_to_candidate_out(r) for r in results)
        candidates = candidates[:_MAX_LOOKUP_CANDIDATES]

        if not candidates:
            raise HTTPException(
                status_code=404,
                detail=(
                    f"No MusicBrainz results for artist={album_artist!r} "
                    f"album={album!r}"
                ),
            )

        return MusicBrainzLookupOut(candidates=candidates)

    @app.get("/api/v1/albums/genres/fetch", response_model=GenreFetchOut)
    async def fetch_album_genres(album_artist: str, album: str) -> GenreFetchOut:
        """Candidate genres for one album from the configured sources (KAMP-605).

        Read-only: returns candidates for the client to merge + PATCH; it never
        writes DB or files. Runs the (bounded ~8s) Last.fm fetch off the event
        loop. 404 if the album has no tracks; 503 if the fetch fn wasn't wired.
        """
        if genre_fetch_fn is None:
            raise HTTPException(status_code=503, detail="Genre fetch not available")
        if not index.tracks_for_album(album_artist, album):
            raise HTTPException(status_code=404, detail="Album not found")
        genres = await asyncio.get_event_loop().run_in_executor(
            None, genre_fetch_fn, album_artist, album
        )
        return GenreFetchOut(genres=genres)

    @app.get(
        "/api/v1/albums/musicbrainz/release/{mbid}",
        response_model=MusicBrainzReleaseOut,
    )
    async def get_musicbrainz_release(mbid: str) -> MusicBrainzReleaseOut:
        """Hydrate one MusicBrainz release (full detail incl. track list).

        Serves the modal's on-demand candidate hydration (KAMP-584).  The
        returned mbid may differ from the requested one when MB has merged
        the release — callers should use the returned id.

        Returns 404 for unknown/unparseable releases; 503 if unwired.
        """
        if mb_release_fn is None:
            raise HTTPException(
                status_code=503, detail="MusicBrainz lookup not available"
            )

        try:
            release = await asyncio.get_event_loop().run_in_executor(
                None, mb_release_fn, mbid
            )
        except Exception as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

        return _to_release_out(release)

    @app.get("/api/v1/albums/art/search", response_model=ItunesSearchOut)
    async def search_album_art(album_artist: str, album: str) -> ItunesSearchOut:
        """Search iTunes for album art candidates matching *album_artist* and *album*.

        Returns up to 10 candidates with 200×200 preview URLs and artwork URL
        templates that the frontend resolves to a full-resolution image before
        calling the apply endpoint.  An empty candidate list (200 OK) means
        iTunes returned no results — this is not an error.
        Returns 404 if the album is not in the library.
        Returns 502 if the iTunes API is unreachable.
        """
        from kamp_daemon.artwork import (  # noqa: PLC0415 — lazy to avoid circular import
            ArtworkError,
            search_itunes,
        )

        tracks = index.tracks_for_album(album_artist, album)
        if not tracks:
            raise HTTPException(status_code=404, detail="Album not found")

        try:
            candidates = await asyncio.get_event_loop().run_in_executor(
                None, search_itunes, album_artist, album
            )
        except ArtworkError as exc:
            raise HTTPException(status_code=502, detail=str(exc)) from exc

        return ItunesSearchOut(
            candidates=[
                ItunesCandidateOut(
                    title=c.title,
                    artist=c.artist,
                    preview_url=c.preview_url,
                    artwork_url_template=c.artwork_url_template,
                )
                for c in candidates
            ]
        )

    # Regex for validating that an artwork_url targets Apple's CDN — prevents SSRF.
    _MZSTATIC_HOST_RE = re.compile(r"^[a-z0-9-]+\.mzstatic\.com$")

    @app.post("/api/v1/albums/art/apply", response_model=AlbumOut)
    async def apply_album_art(body: ItunesApplyRequest) -> AlbumOut:
        """Download *artwork_url* and embed it into every track of the album.

        The URL must target mzstatic.com (Apple's iTunes CDN).  If any track is
        currently playing or in the gapless-lookahead slot, returns 409 — try
        again after playback moves on.

        Returns 400 if the URL is not an mzstatic.com URL.
        Returns 404 if the album is not in the library.
        Returns 409 if any track in the album is currently locked by playback.
        Returns 422 if the downloaded image is below the configured minimum dimension.
        Returns 502 if the image download fails.
        Returns the updated AlbumOut (with new has_art and art_version) on success.
        """
        from kamp_daemon.artwork import (  # noqa: PLC0415
            ArtworkError,
            _embed,
            fetch_itunes_image,
            write_cover_file,
        )

        # SSRF guard — only mzstatic.com URLs are permitted.
        parsed = urlparse(body.artwork_url_template)
        if not (
            parsed.scheme in ("http", "https")
            and parsed.netloc
            and _MZSTATIC_HOST_RE.match(parsed.netloc)
        ):
            raise HTTPException(
                status_code=400,
                detail="artwork_url_template must be an https://….mzstatic.com URL",
            )

        tracks = index.tracks_for_album(body.album_artist, body.album)
        if not tracks:
            raise HTTPException(status_code=404, detail="Album not found")

        def _is_track_locked(tid: int) -> bool:
            c = queue.current()
            la = queue.peek_next()
            return (c is not None and c.id == tid) or (la is not None and la.id == tid)

        if any(_is_track_locked(t.id) for t in tracks):
            raise HTTPException(
                status_code=409,
                detail=(
                    "A track in this album is currently playing. "
                    "Art cannot be embedded while a file is open. Try again after playback moves on."
                ),
            )

        config: dict[str, Any] = _state.get("config") or {}
        min_dim: int = int(config.get("artwork.min_dimension", 500))
        max_b: int = int(config.get("artwork.max_bytes", 5_000_000))
        save_format: str = config.get("artwork.save_format", "embedded")

        # Resolve template to the user's configured minimum dimension so we always
        # request exactly the quality they require (Apple CDN resizes on demand).
        artwork_url = body.artwork_url_template.replace(
            "{size}", f"{min_dim}x{min_dim}bb"
        )

        try:
            image_bytes = await asyncio.get_event_loop().run_in_executor(
                None, fetch_itunes_image, artwork_url, min_dim, max_b
            )
        except ArtworkError as exc:
            msg = str(exc)
            status = 422 if "below minimum" in msg else 502
            raise HTTPException(status_code=status, detail=msg) from exc

        local_tracks = [t for t in tracks if not t.is_remote]
        if not local_tracks:
            raise HTTPException(
                status_code=400, detail="Cannot embed art in remote-only album"
            )

        if save_format == "cover-file":
            album_dir = local_tracks[0].file_path.parent
            try:
                await asyncio.get_event_loop().run_in_executor(
                    None, write_cover_file, image_bytes, "image/jpeg", album_dir
                )
                index.mark_album_art_embedded(
                    body.album_artist, body.album, [t.file_path for t in local_tracks]
                )
            except Exception:
                logger.exception("Failed to write cover file to %s", album_dir)
        else:
            successful_paths: list[Path] = []
            for track in local_tracks:
                try:
                    await asyncio.get_event_loop().run_in_executor(
                        None, _embed, track.file_path, image_bytes
                    )
                    successful_paths.append(track.file_path)
                except Exception:
                    logger.exception("Failed to embed art in %s", track.file_path)

            if successful_paths:
                index.mark_album_art_embedded(
                    body.album_artist, body.album, successful_paths
                )

        _notify_library_changed()

        albums = index.albums()
        for a in albums:
            if a.album_artist == body.album_artist and a.album == body.album:
                return AlbumOut.from_album_info(a)
        raise HTTPException(status_code=404, detail="Album not found after apply")

    @app.post("/api/v1/albums/art/apply-local", response_model=AlbumOut)
    async def apply_album_art_local(
        album_artist: str = Form(...),
        album: str = Form(...),
        file: UploadFile = File(...),
    ) -> AlbumOut:
        """Embed a user-supplied image file into every track of the album.

        Accepts multipart/form-data with album_artist, album, and file fields.
        Returns 404 if the album is not in the library.
        Returns 409 if any track is currently playing.
        Returns 422 if the uploaded file is not a valid image.
        Returns the updated AlbumOut on success.
        """
        from kamp_daemon.artwork import (  # noqa: PLC0415
            ArtworkError,
            _compress_to_max_bytes,
            _embed,
            validate_image_bytes,
            write_cover_file,
        )

        content_type = file.content_type or ""
        if not content_type.startswith("image/"):
            raise HTTPException(
                status_code=422, detail="Uploaded file must be an image"
            )

        image_data = await file.read()

        try:
            validate_image_bytes(image_data)
        except ArtworkError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc

        tracks = index.tracks_for_album(album_artist, album)
        if not tracks:
            raise HTTPException(status_code=404, detail="Album not found")

        def _is_track_locked(tid: int) -> bool:
            c = queue.current()
            la = queue.peek_next()
            return (c is not None and c.id == tid) or (la is not None and la.id == tid)

        if any(_is_track_locked(t.id) for t in tracks):
            raise HTTPException(
                status_code=409,
                detail=(
                    "A track in this album is currently playing. "
                    "Art cannot be embedded while a file is open. Try again after playback moves on."
                ),
            )

        config: dict[str, Any] = _state.get("config") or {}
        max_b: int = int(config.get("artwork.max_bytes", 5_000_000))
        min_dim: int = int(config.get("artwork.min_dimension", 500))
        save_format: str = config.get("artwork.save_format", "embedded")

        cover_mime = content_type
        image_bytes = image_data
        if len(image_bytes) > max_b:
            import io as _io  # noqa: PLC0415

            from PIL import Image as _Image  # noqa: PLC0415

            img = _Image.open(_io.BytesIO(image_bytes))
            image_bytes = _compress_to_max_bytes(img, min_dim, max_b)
            cover_mime = "image/jpeg"  # _compress_to_max_bytes always outputs JPEG

        local_tracks = [t for t in tracks if not t.is_remote]
        if not local_tracks:
            raise HTTPException(
                status_code=400, detail="Cannot embed art in remote-only album"
            )

        if save_format == "cover-file":
            album_dir = local_tracks[0].file_path.parent
            try:
                await asyncio.get_event_loop().run_in_executor(
                    None, write_cover_file, image_bytes, cover_mime, album_dir
                )
                index.mark_album_art_embedded(
                    album_artist, album, [t.file_path for t in local_tracks]
                )
            except Exception:
                logger.exception("Failed to write cover file to %s", album_dir)
        else:
            successful_paths: list[Path] = []
            for track in local_tracks:
                try:
                    await asyncio.get_event_loop().run_in_executor(
                        None, _embed, track.file_path, image_bytes
                    )
                    successful_paths.append(track.file_path)
                except Exception:
                    logger.exception("Failed to embed art in %s", track.file_path)

            if successful_paths:
                index.mark_album_art_embedded(album_artist, album, successful_paths)

        _notify_library_changed()

        albums = index.albums()
        for a in albums:
            if a.album_artist == album_artist and a.album == album:
                return AlbumOut.from_album_info(a)
        raise HTTPException(status_code=404, detail="Album not found after apply")

    @app.get("/api/v1/album-art")
    def get_album_art(
        album_artist: str, album: str, track_id: int | None = None, v: str = ""
    ) -> Response:
        from kamp_daemon.artwork import read_cover_file  # noqa: PLC0415

        config: dict[str, Any] = _state.get("config") or {}
        save_format: str = config.get("artwork.save_format", "embedded")

        # When a version stamp is present the URL encodes content identity,
        # so the response is safe to cache indefinitely.
        cache_control = "public, max-age=31536000, immutable" if v else "no-store"

        def _remote_art_response(fp: str, _cache_ctrl: str) -> Response:
            # A wishlist track's art is its wishlist row's, before the sale-id
            # parse below: "wishlist" is not a sale id (KAMP-809). Needs no
            # session, since the art CDN is public.
            wishlist = parse_wishlist_uri(fp)
            if wishlist is not None:
                ttype, tid, _position = wishlist
                return wishlist_art_response(index, art_cache_dir, tid, ttype)
            if art_cache_dir is None or get_bandcamp_session is None:
                raise HTTPException(status_code=404, detail="No art found")
            # Strip scheme; handle both 'bandcamp://...' and 'bandcamp:/...'
            # (Path() on POSIX normalises double-slash to single-slash).
            sale_item_id = (
                fp.split("bandcamp:", 1)[1]
                .lstrip("/\\")
                .replace("\\", "/")
                .split("/")[0]
            )
            item = index.get_collection_item(sale_item_id)
            if not item or not item.get("album_url"):
                raise HTTPException(status_code=404, detail="No art found")
            # Use tralbum_id as the cache key when available (stable content
            # identity); fall back to sale_item_id so multiple remote albums
            # never share a single ".jpg" file when tralbum_id is empty.
            cache_key: str = item.get("tralbum_id") or f"sid_{sale_item_id}"
            remote_cache_ctrl = "public, max-age=31536000, immutable"
            cache_path = art_cache_dir / f"{cache_key}.jpg"
            if cache_path.exists():
                return Response(
                    content=cache_path.read_bytes(),
                    media_type="image/jpeg",
                    headers={"Cache-Control": remote_cache_ctrl},
                )
            session_data = get_bandcamp_session()
            if not session_data:
                raise HTTPException(status_code=404, detail="No art found")
            from kamp_daemon.bandcamp import fetch_album_art_bytes  # noqa: PLC0415

            # KAMP-738: pass the stored art id when we have one. Without it
            # fetch_album_art_bytes scrapes the album page for an art_id, which
            # is impossible for a private release whose page 404s — so its
            # artwork would live only as long as the on-disk cache and vanish
            # for good on the first miss. Also spares an album-page request for
            # every other remote album.
            data = fetch_album_art_bytes(
                item["album_url"], session_data, art_id=item.get("art_id")
            )
            if not data:
                raise HTTPException(status_code=404, detail="No art found")
            art_cache_dir.mkdir(parents=True, exist_ok=True)
            cache_path.write_bytes(data)
            return Response(
                content=data,
                media_type="image/jpeg",
                headers={"Cache-Control": remote_cache_ctrl},
            )

        # track_id addresses a single missing-album track (album tag empty), where
        # (album_artist, album) is not unique. Remote (bandcamp:) tracks resolved
        # this way fall through to the remote-proxy tail below via their derived uri.
        if track_id is not None:
            track = index.get_track_by_id(track_id)
            tracks = [track] if track else []
        else:
            tracks = index.tracks_for_album(album_artist, album)

        # KAMP-680: local art is extracted once and then served from disk.
        #
        # extract_art does a full id3.ID3() parse (every frame, artwork included)
        # and then copies the image with bytes(frame.data). Doing that per request
        # cost +429 MiB of *permanently resident* RSS across one pass over the
        # library, while Python held 1.1 MiB of it — allocator retention, not a
        # reference leak, so no amount of reference-hunting would have helped. The
        # UI requests art for every album card on every launch, so it recurred at
        # every start. Remote art already cached to disk; this brings local art in
        # line, and FileResponse keeps the bytes out of the Python heap entirely.
        #
        # Cached art is stored FULL SIZE and the cache is UNCAPPED. That is a
        # deliberate, owner-approved trade, not an oversight — do not "optimise"
        # it without asking. Measured on a real 13k-track library: embedded art
        # averages ~2.8 MB and reaches 19 MB, so full coverage of ~1150 albums is
        # roughly 3 GB on disk. Downscaling (the `_compress_to_max_bytes` +
        # `artwork.min_dimension` primitives already in this module) would cut
        # that to ~150 MB, and capping with LRU eviction would bound it; both
        # were considered and declined in favour of keeping the exact original
        # bytes. Disk was judged cheaper than RSS.
        #
        # Known consequence of "uncapped": re-embedding art bumps art_version,
        # which changes the key, so the superseded entry is orphaned rather than
        # replaced. Nothing prunes them. Growth is therefore proportional to art
        # *edits* as well as album count.
        def _local_cache_base() -> Path | None:
            """Extension-less cache path for this album's art, or None if uncacheable."""
            if art_cache_dir is None:
                return None
            album_id = next((t.album_id for t in tracks if t.album_id), 0)
            if not album_id:
                # Missing-album tracks (empty album tag) have no albums row, so
                # there is no stable key. They take the uncached path.
                return None
            try:
                row = index.album_identity_for_ids({album_id}).get(album_id)
                version = None if row is None else row["art_version"]
            except Exception:  # noqa: BLE001 - a cache key is never worth a 500
                version = None
            # art_version is a float mtime; '.' is swapped out so the stem carries
            # no suffix for Path to misread. Re-embedding art bumps the version,
            # which changes the key, so stale bytes can never be served.
            stamp = (
                "0" if version is None else f"{float(version):.6f}".replace(".", "_")
            )
            return art_cache_dir / "local" / f"{album_id}-{stamp}"

        def _cached_local_response() -> Response | None:
            base = _local_cache_base()
            if base is None:
                return None
            from fastapi.responses import FileResponse  # noqa: PLC0415

            for ext, mime in _ART_EXT_MIME.items():
                path = Path(str(base) + ext)
                if path.exists():
                    return FileResponse(
                        path,
                        media_type=mime,
                        headers={"Cache-Control": cache_control},
                    )
            return None

        def _store_local(data: bytes, mime: str) -> None:
            base = _local_cache_base()
            ext = _ART_MIME_EXT.get(mime)
            if base is None or ext is None:
                return  # unknown mime: serve it, but do not guess a filename
            try:
                base.parent.mkdir(parents=True, exist_ok=True)
                Path(str(base) + ext).write_bytes(data)
            except OSError:
                pass  # a cold cache is a slow request, not a failed one

        def _embedded_response() -> Response | None:
            for track in tracks:
                if track.is_remote:
                    continue  # remote tracks have no local file to extract art from
                if track.embedded_art:
                    result = extract_art(track.file_path)
                    if result:
                        data, mime = result
                        _store_local(data, mime)
                        return Response(
                            content=data,
                            media_type=mime,
                            headers={"Cache-Control": cache_control},
                        )
            return None

        def _cover_file_response() -> Response | None:
            local_tracks = [t for t in tracks if not t.is_remote]
            if not local_tracks:
                return None
            result = read_cover_file(local_tracks[0].file_path.parent)
            if result:
                data, mime = result
                _store_local(data, mime)
                return Response(
                    content=data,
                    media_type=mime,
                    headers={"Cache-Control": cache_control},
                )
            return None

        # A cache hit short-circuits both local sources — neither the audio file
        # nor the cover file is touched.
        resp = _cached_local_response()
        if resp is None:
            if save_format == "cover-file":
                resp = _cover_file_response() or _embedded_response()
            else:
                resp = _embedded_response() or _cover_file_response()

        if resp is not None:
            return resp

        # Local art not found — if any resolved track is remote, try the proxy
        # cache, parsing the sale_item_id from that track's derived bandcamp: uri.
        # This covers both a remote missing-album card (resolved by track_id above)
        # and a normal remote album (resolved by album key).
        remote_tracks = [t for t in tracks if t.is_remote]
        if remote_tracks:
            return _remote_art_response(str(remote_tracks[0].file_path), cache_control)

        # Final fallback: if this album is (or was) in the Bandcamp collection,
        # serve cached CDN art. Covers two cases:
        #   1. Post-download, pre-art-embed: local tracks present but no embedded art yet.
        #   2. Permanently: local album from Bandcamp that was never art-embedded.
        bc_item = index.get_collection_item_by_album(album_artist, album)
        if bc_item:
            return _remote_art_response(
                f"bandcamp://{bc_item['sale_item_id']}/0", cache_control
            )

        raise HTTPException(status_code=404, detail="No art found")

    @app.get("/api/v1/search", response_model=SearchOut)
    def search_library(
        q: str = "", sort: str = "album_artist", direction: str = ""
    ) -> SearchOut:
        # KAMP-518: honour the asc/desc toggle the same way get_albums does;
        # "" (or anything unrecognised) keeps the sort key's natural default.
        sort_dir = direction if direction in ("asc", "desc") else None
        fts_tracks = index.search(q)
        # Collect the set of (album_artist, album) keys that appear in FTS results,
        # then filter the pre-sorted album list so the response respects sort order.
        # Missing-album tracks have album="" in the DB, so also match them by
        # canonical id since their AlbumInfo.album is the display title, not "".
        # Keys are lower-cased so the match honours the NOCASE collation on
        # albums.album_artist/album (KAMP-545): an album row whose casing diverges
        # from its tracks' casing (e.g. row "SUNN O)))" vs tracks "Sunn O)))") would
        # otherwise be dropped from the album cards even though its tracks matched.
        fts_keys = {(t.album_artist.lower(), t.album.lower()) for t in fts_tracks}
        fts_ids = {t.id for t in fts_tracks if not t.album}
        # KAMP-634: match named albums by canonical album_id (rename-safe) in
        # ADDITION to the tag key — after an album rename the track tag diverges
        # from the albums-row key and the tag branch alone drops the card. OR (not
        # replace) so any matched track lacking album_id (e.g. a remote track)
        # still resolves its album via the retained tag branch. Missing-album
        # AlbumInfo entries have album_id 0 (falsy) and fall to the id branch below.
        fts_album_ids = {t.album_id for t in fts_tracks if t.album_id}
        albums = [
            AlbumOut.from_album_info(a)
            for a in index.albums(sort=sort, sort_dir=sort_dir)
            if (a.album_id and a.album_id in fts_album_ids)
            or (a.album_artist.lower(), a.album.lower()) in fts_keys
            or (a.missing_album and a.missing_track_id in fts_ids)
        ]
        albums.sort(key=lambda a: not a.favorite)

        # Merge playlist-name matches with playlists containing matched tracks,
        # deduplicating by id so a playlist that matches both facets appears once.
        name_playlists = index.search_playlists(q)
        track_playlists = index.playlists_for_tracks([t.id for t in fts_tracks])
        seen_ids: set[int] = set()
        playlists: list[PlaylistSearchOut] = []
        for raw in name_playlists + track_playlists:
            if raw["id"] not in seen_ids:
                seen_ids.add(raw["id"])
                playlists.append(PlaylistSearchOut(**raw))

        return SearchOut(
            albums=albums,
            tracks=_tracks_out(index, fts_tracks),
            playlists=playlists,
        )

    @app.post("/api/v1/library/scan", response_model=ScanResult)
    def scan_library() -> ScanResult:
        if _state["library_path"] is None:
            raise HTTPException(status_code=503, detail="Library path not configured")

        # Running artist frequency map and unique album set, accumulated across all on_progress calls.
        artist_counts: dict[str, int] = {}
        albums_seen: set[tuple[str, str]] = set()

        def _on_progress(current: int, total: int, track: Track | None) -> None:
            current_file: str | None = None
            current_artist: str | None = None
            if track is not None:
                current_file = track.title.strip() or track.file_path.stem
                if track.artist.strip():
                    current_artist = track.artist.strip()
                    artist_counts[current_artist] = (
                        artist_counts.get(current_artist, 0) + 1
                    )
                if track.album.strip():
                    albums_seen.add((track.album_artist, track.album))
            top_artist = (
                max(artist_counts, key=lambda a: artist_counts[a])
                if artist_counts
                else None
            )
            _state["scan_progress"] = {
                "active": True,
                "current": current,
                "total": total,
                "current_file": current_file,
                "current_artist": current_artist,
                "top_artist": top_artist,
                "num_albums": len(albums_seen),
                "num_artists": len(artist_counts),
            }

        _state["scan_progress"] = {
            "active": True,
            "current": 0,
            "total": 0,
            "current_file": None,
            "current_artist": None,
            "top_artist": None,
            "num_albums": 0,
            "num_artists": 0,
        }
        try:
            result = LibraryScanner(index).scan(
                _state["library_path"], on_progress=_on_progress
            )
        finally:
            _state["scan_progress"] = {
                "active": False,
                "current": 0,
                "total": 0,
                "current_file": None,
                "current_artist": None,
                "top_artist": None,
                "num_albums": 0,
                "num_artists": 0,
            }

        return ScanResult(
            added=result.added,
            removed=result.removed,
            unchanged=result.unchanged,
            updated=result.updated,
        )

    @app.get("/api/v1/library/scan/progress")
    def get_scan_progress() -> dict[str, Any]:
        return cast(dict[str, Any], _state["scan_progress"])

    @app.post("/api/v1/config/library-path")
    def set_library_path(req: LibraryPathRequest) -> dict[str, Any]:
        raw = req.path
        # Path.is_absolute is platform-aware: matches "/..." on POSIX and
        # "C:\\..." on Windows. Allow a leading ~ as a special case since it
        # becomes absolute only after expanduser() below.
        if not raw.startswith("~") and not Path(raw).is_absolute():
            raise HTTPException(status_code=422, detail="Path must be absolute")
        # nosec: py/path-injection — absolute-path requirement above rejects traversal;
        # deny-list below blocks system roots and their subtrees. Restricting to Path.home()
        # would break legitimate use cases (external drives, network mounts).
        candidate = Path(raw).expanduser().resolve()  # noqa: S603
        if candidate in _FORBIDDEN_LIBRARY_ROOTS:
            raise HTTPException(
                status_code=422, detail="Path is not allowed as a library root"
            )
        # Bare drive root on Windows (C:\, D:\, ...). Can't enumerate every drive
        # letter, so reject by structure: a resolved absolute path with a single
        # part is an anchor with no further component.
        if sys.platform == "win32" and len(candidate.parts) == 1:
            raise HTTPException(
                status_code=422, detail="Path is not allowed as a library root"
            )
        if not candidate.exists():
            raise HTTPException(status_code=422, detail="Path does not exist")
        if not candidate.is_dir():
            raise HTTPException(status_code=422, detail="Path is not a directory")
        _state["library_path"] = candidate
        if on_library_path_set is not None:
            on_library_path_set(candidate)
        return {"ok": True}

    # -----------------------------------------------------------------------
    # UI state
    # -----------------------------------------------------------------------

    @app.get("/api/v1/ui")
    def get_ui_state() -> dict[str, Any]:
        return {
            "active_view": _state["ui_active_view"],
            "sort_order": _state["ui_sort_order"],
            "sort_dir": _state["ui_sort_dir"],
            "queue_panel_open": bool(_state["ui_queue_panel_open"]),
        }

    @app.post("/api/v1/ui/active-view")
    def set_active_view(req: dict[str, Any]) -> dict[str, Any]:
        view = req.get("view", "library")
        if view not in ACTIVE_VIEWS:
            raise HTTPException(status_code=422, detail="Invalid view")
        _state["ui_active_view"] = view
        if on_ui_state_set is not None:
            on_ui_state_set("ui.active_view", view)
        return {"ok": True}

    _VALID_SORT_ORDERS = frozenset(
        {"album_artist", "album", "date_added", "last_played", "release_date"}
    )

    @app.post("/api/v1/ui/sort-order")
    def set_sort_order(req: dict[str, Any]) -> dict[str, Any]:
        sort = req.get("sort_order", "album_artist")
        if sort not in _VALID_SORT_ORDERS:
            raise HTTPException(status_code=422, detail="Invalid sort order")
        _state["ui_sort_order"] = sort
        if on_ui_state_set is not None:
            on_ui_state_set("ui.sort_order", sort)
        sort_dir = req.get("sort_dir", "")
        if sort_dir in ("asc", "desc"):
            _state["ui_sort_dir"] = sort_dir
            if on_ui_state_set is not None:
                on_ui_state_set("ui.sort_dir", sort_dir)
        return {"ok": True}

    @app.post("/api/v1/ui/queue-panel")
    def set_queue_panel(req: dict[str, Any]) -> dict[str, Any]:
        open_ = req.get("open", False)
        value = 1 if open_ else 0
        _state["ui_queue_panel_open"] = value
        if on_ui_state_set is not None:
            on_ui_state_set("ui.queue_panel_open", str(value))
        return {"ok": True}

    # -----------------------------------------------------------------------
    # Config (preferences)
    # -----------------------------------------------------------------------

    @app.get("/api/v1/config")
    def get_config() -> dict[str, Any]:
        return cast(dict[str, Any], _state["config"])

    # Integer config keys — values are coerced to int when stored so that
    # GET /api/v1/config returns the correct JSON type (number, not string).
    _INT_CONFIG_KEYS = frozenset(
        {"artwork.min_dimension", "artwork.max_bytes", "bandcamp.poll_interval_minutes"}
    )
    # Boolean config keys — stored as Python bool so GET returns true/false, not a
    # string (KAMP-587 re-added this after 589 dropped the last bool key).
    _BOOL_CONFIG_KEYS = frozenset({"tagging.lastfm_genres", "tagging.bandcamp_genres"})

    @app.patch("/api/v1/config")
    def patch_config(req: ConfigPatchRequest) -> dict[str, Any]:
        if on_config_set is not None:
            try:
                on_config_set(req.key, req.value)
            except (KeyError, ValueError) as exc:
                raise HTTPException(status_code=422, detail=str(exc)) from exc
        # Coerce to the correct Python type before caching in memory.
        if req.key in _INT_CONFIG_KEYS:
            coerced: Any = int(req.value)
        elif req.key in _BOOL_CONFIG_KEYS:
            coerced = req.value.lower() == "true"
        else:
            coerced = req.value
        _state["config"][req.key] = coerced
        return {"ok": True}

    # -----------------------------------------------------------------------
    # Last.fm connect / disconnect
    # -----------------------------------------------------------------------

    @app.post("/api/v1/lastfm/connect")
    def post_lastfm_connect(req: LastfmConnectRequest) -> dict[str, Any]:
        if on_lastfm_connect is None:
            raise HTTPException(status_code=503, detail="Last.fm not configured")
        try:
            on_lastfm_connect(req.username, req.password)
        except Exception as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        _state["config"]["lastfm.username"] = req.username
        return {"ok": True, "username": req.username}

    @app.delete("/api/v1/lastfm/connect")
    def delete_lastfm_connect() -> dict[str, Any]:
        if on_lastfm_disconnect is None:
            raise HTTPException(status_code=503, detail="Last.fm not configured")
        on_lastfm_disconnect()
        _state["config"]["lastfm.username"] = None
        return {"ok": True}

    # -----------------------------------------------------------------------
    # Bandcamp login
    # -----------------------------------------------------------------------

    @app.post("/api/v1/bandcamp/begin-login")
    def bandcamp_begin_login() -> dict[str, Any]:
        """Signal the Electron renderer to open the Bandcamp login BrowserWindow.

        Broadcasts a ``bandcamp.needs-login`` WebSocket push so the Electron
        renderer (which is subscribed to the push stream) can invoke the
        ``bandcamp:begin-login`` IPC handler in the Electron main process.
        Called by the macOS menu bar Login item and (eventually) the renderer's
        "Connect" button directly via the IPC path without hitting this endpoint.
        """
        _broadcast({"type": "bandcamp.needs-login"})
        return {"ok": True}

    @app.post("/api/v1/bandcamp/login-complete")
    def bandcamp_login_complete(req: BandcampCookiePayload) -> dict[str, Any]:
        """Receive cookies collected by the Electron BrowserWindow and persist them.

        Called by the Electron main process after the user successfully logs in.
        The callback also attempts to fetch the Bandcamp username and store it
        in the session; if successful, _state["config"]["bandcamp.username"] is
        updated so GET /config immediately reflects the connected account.
        """
        if on_bandcamp_login_complete is None:
            raise HTTPException(status_code=503, detail="Bandcamp login not configured")
        try:
            on_bandcamp_login_complete({"cookies": req.cookies, "origins": req.origins})
        except Exception as exc:
            # Redacted payload summary — names only, never cookie values, so we
            # can diagnose Windows-vs-macOS shape divergence without leaking the
            # session.  See KAMP-282.
            cookie_names = [str(c.get("name", "<noname>")) for c in req.cookies]
            logger.exception(
                "bandcamp login-complete callback failed: cookie_names=%s origins_count=%d",
                cookie_names,
                len(req.origins),
            )
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        # Read username back from session (populated by the callback when
        # the API call succeeds) and surface it in the config state.
        if get_bandcamp_session is not None:
            session = get_bandcamp_session()
            if session:
                _state["config"]["bandcamp.connected"] = True
                _state["config"]["bandcamp.username"] = session.get("username")
                _state["config"]["bandcamp.ever_connected"] = True
        _broadcast({"type": "bandcamp.login-complete"})
        return {"ok": True}

    @app.get("/api/v1/bandcamp/status")
    def get_bandcamp_status() -> dict[str, Any]:
        """Return the current Bandcamp session status.

        ``connected`` is True when a session exists in the DB.
        ``username`` is the Bandcamp username extracted after login, or None.
        """
        if get_bandcamp_session is None:
            return {"connected": False, "username": None}
        session = get_bandcamp_session()
        if session is None:
            return {"connected": False, "username": None}
        return {"connected": True, "username": session.get("username")}

    def _main_token_ok(request: Request) -> bool:
        # Compare bytes: compare_digest raises TypeError on non-ASCII str, and
        # Starlette decodes header values as latin-1, so any byte can arrive.
        received = request.headers.get("X-Kamp-Main-Token")
        if main_token is None or received is None:
            return False
        return secrets.compare_digest(
            received.encode("utf-8"), main_token.encode("utf-8")
        )

    @app.get("/api/v1/bandcamp/session-cookies")
    def get_bandcamp_session_cookies(request: Request) -> dict[str, Any]:
        """Return the raw cookie list from the stored Bandcamp session.

        Used by the Electron main process to load cookies into the Bandcamp
        session partition under the KAMP-640 lease, so relayed ``net.fetch``
        requests carry valid credentials.  Returns an empty list when no
        session is stored.

        KAMP-744: requires ``X-Kamp-Main-Token`` on top of the ordinary token.
        Electron injects ``X-Kamp-Token`` into renderer requests, so that token
        alone must never be enough to read a credential.  Checked before any
        early return, and fails closed when auth is on but no main token is set.
        """
        if auth_token is not None and not _main_token_ok(request):
            raise HTTPException(status_code=403)
        if get_bandcamp_session is None:
            return {"cookies": []}
        session_data = get_bandcamp_session()
        if session_data is None:
            return {"cookies": []}
        return {"cookies": session_data.get("cookies", [])}

    @app.delete("/api/v1/bandcamp/connect")
    def delete_bandcamp_connect() -> dict[str, Any]:
        """Disconnect the Bandcamp session (clear session from DB)."""
        if on_bandcamp_disconnect is None:
            raise HTTPException(
                status_code=503, detail="Bandcamp disconnect not configured"
            )
        on_bandcamp_disconnect()
        _state["config"]["bandcamp.connected"] = False
        _state["config"]["bandcamp.username"] = None
        _broadcast({"type": "bandcamp.disconnected"})
        return {"ok": True}

    @app.post("/api/v1/bandcamp/sync")
    def trigger_bandcamp_sync() -> dict[str, Any]:
        """Trigger a manual Bandcamp sync in the background.

        Returns immediately; the sync runs in a daemon thread.  Sync progress
        is pushed to clients via ``bandcamp.sync-status`` WebSocket events.
        """
        import threading

        if on_bandcamp_sync_trigger is None:
            raise HTTPException(status_code=503, detail="Bandcamp sync not configured")
        # Advisory (KAMP-728): the Syncer's lock is the authority, since the
        # poller calls sync_once directly and never reaches this endpoint.
        # Checking here just avoids spawning a thread that would only decline.
        # 200 with started:false rather than 409 — the UI's trigger does a bare
        # .catch(console.error), so an error status would log noise on an
        # ordinary double-click.
        if is_bandcamp_syncing is not None and is_bandcamp_syncing():
            return {"ok": True, "started": False}
        threading.Thread(
            target=on_bandcamp_sync_trigger, daemon=True, name="manual-sync"
        ).start()
        return {"ok": True, "started": True}

    @app.post("/api/v1/bandcamp/sync-all")
    def trigger_bandcamp_sync_all() -> dict[str, Any]:
        """Re-download the entire Bandcamp collection from scratch.

        Clears the local sync-state file then downloads all purchases.  Returns
        immediately; progress arrives via ``bandcamp.sync-status`` WebSocket events.
        """
        import threading

        if on_bandcamp_sync_all_trigger is None:
            raise HTTPException(
                status_code=503, detail="Bandcamp sync-all not configured"
            )
        # Same advisory check as /sync (KAMP-728), and it matters more here:
        # sync-all resets the collection state, so two concurrent ones are the
        # worst case available.
        if is_bandcamp_syncing is not None and is_bandcamp_syncing():
            return {"ok": True, "started": False}
        threading.Thread(
            target=on_bandcamp_sync_all_trigger, daemon=True, name="sync-all"
        ).start()
        return {"ok": True, "started": True}

    @app.post("/api/v1/genres/backfill")
    def start_genre_backfill() -> dict[str, Any]:
        """Start the library-wide genre backfill in the background (KAMP-591).

        Returns immediately; progress arrives via ``genre_backfill.progress``
        WebSocket events (and GET …/progress for reconnecting clients). Rejects a
        concurrent start — the run can last hours.
        """
        import threading

        if on_genre_backfill_start is None:
            raise HTTPException(status_code=503, detail="Genre backfill not configured")
        if _state["genre_backfill"]["active"]:
            return {"ok": True, "started": False}  # already running
        threading.Thread(
            target=on_genre_backfill_start, daemon=True, name="genre-backfill"
        ).start()
        return {"ok": True, "started": True}

    @app.post("/api/v1/genres/backfill/cancel")
    def cancel_genre_backfill() -> dict[str, Any]:
        if on_genre_backfill_cancel is not None:
            on_genre_backfill_cancel()
        return {"ok": True}

    @app.get("/api/v1/genres/backfill/progress")
    def get_genre_backfill_progress() -> dict[str, Any]:
        return cast(dict[str, Any], _state["genre_backfill"])

    @app.post("/api/v1/bandcamp/collection/{sale_item_id}/download")
    def download_collection_item(sale_item_id: str) -> dict[str, Any]:
        """Enqueue a Bandcamp album for serialized download.

        Adds the item to the persistent download_queue table and the in-memory
        dl_queue so the single-consumer worker thread in __main__ processes it.
        Broadcasts 'queued' immediately; the worker broadcasts 'downloading' when
        it begins and 'done'/'error' on completion.

        Returns 404 if the item is not in the collection.
        Returns 503 if the download queue is not configured.
        """
        item = index.get_collection_item(sale_item_id)
        if not item:
            raise HTTPException(status_code=404, detail="Collection item not found")
        if dl_queue is None:
            raise HTTPException(status_code=503, detail="Album download not configured")

        # Mark the collection item as targeted for local download so in_bandcamp_collection
        # becomes true immediately (used by the art endpoint fallback and album display).
        # set_track_source_for_item is NOT called here — changing source prematurely breaks
        # the has_art=true shortcut for purely-remote albums and causes art to disappear.
        index.set_collection_item_mode(sale_item_id, "local")

        # Persist first so a restart can replay the queue even if the process
        # dies before the worker picks up the in-memory item. The album snapshot
        # lets the Downloads-view card render without a join (KAMP-564).
        index.enqueue_download(
            sale_item_id,
            album_name=item.get("item_title") or None,
            album_artist=item.get("band_name") or None,
            # KAMP-575: the ledger row rarely carries a live redownload_url, so this
            # is usually None → the download worker falls back to a one-off
            # collection re-fetch for this single item (no batch storm).
            redownload_url=item.get("redownload_url") or None,
        )
        dl_queue.put(sale_item_id)  # wake the worker

        _broadcast(
            {
                "type": "bandcamp.album-download",
                "sale_item_id": sale_item_id,
                "state": "queued",
            }
        )
        _notify_download_queue()  # structured snapshot for the Downloads view
        return {"ok": True}

    # ------------------------------------------------------------------
    # Download-queue management (KAMP-567) — provider-neutral REST surface
    # over the KAMP-564 state machine. Every mutation broadcasts the KAMP-566
    # download.queue snapshot so connected clients converge.
    # ------------------------------------------------------------------

    @app.get("/api/v1/downloads")
    def list_downloads() -> dict[str, Any]:
        """Return the full download queue in display order (KAMP-567).

        Items are ordered downloading → queued (by position) → failed, each
        carrying the card fields (status, position, size, error_text, album
        snapshot). Same shape as the ``download.queue`` WebSocket snapshot,
        including ``paused_until`` (Unix timestamp, 0 when running) so a
        rate-limit pause is distinguishable from a stalled queue (KAMP-639).
        """
        return {
            "items": index.download_queue_items(),
            "paused_until": _state.get("download_paused_until", 0.0),
        }

    @app.post("/api/v1/downloads/reorder")
    def reorder_downloads(req: ReorderDownloadsRequest) -> dict[str, Any]:
        """Reorder the queued items (KAMP-567).

        The body must list exactly the currently-'queued' provider_item_ids in the
        desired order; the downloading item is fixed at the top and excluded.
        Returns 400 if the list is not that exact set (e.g. a stale UI reorder).
        """
        try:
            index.reorder_download_queue(req.provider_item_ids)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        _notify_download_queue()
        return {"ok": True}

    @app.post("/api/v1/downloads/{provider_item_id}/retry")
    def retry_download_item(provider_item_id: str) -> dict[str, Any]:
        """Retry a failed download: re-queue it at the END of the queue (KAMP-567).

        Returns 503 if the download queue is not configured.
        """
        if dl_queue is None:
            raise HTTPException(status_code=503, detail="Album download not configured")

        index.retry_download(provider_item_id)
        dl_queue.put(provider_item_id)  # wake the worker

        # Per-item event keeps the library-grid card in sync (queued decoration).
        _broadcast(
            {
                "type": "bandcamp.album-download",
                "sale_item_id": provider_item_id,
                "state": "queued",
            }
        )
        _notify_download_queue()
        return {"ok": True}

    @app.delete("/api/v1/downloads/{provider_item_id}")
    def cancel_download_item(provider_item_id: str) -> dict[str, Any]:
        """Cancel a queued or failed item — remove it from the queue (KAMP-567).

        Distinct from ``DELETE /api/v1/bandcamp/collection/{id}/download``, which
        reverts a completed download back to streaming.
        """
        index.cancel_download(provider_item_id)
        # 'removed' clears the library-grid card's queued/failed decoration.
        _broadcast(
            {
                "type": "bandcamp.album-download",
                "sale_item_id": provider_item_id,
                "state": "removed",
            }
        )
        _notify_download_queue()
        return {"ok": True}

    @app.delete("/api/v1/bandcamp/collection/{sale_item_id}/download")
    def remove_downloaded_item(sale_item_id: str) -> dict[str, Any]:
        """Revert a downloaded Bandcamp album back to streaming state.

        Deletes the local files, removes local track rows from the DB (streaming
        rows are preserved and become the primary tracks again), and sets
        bandcamp_collection.mode back to 'remote'.

        Returns 404 if the item is not in the collection.
        Returns 409 if a track from this album is currently playing.
        Returns 422 if no streamable version can be produced (logged out,
        network/parse failure, or no streamable tracks) — in which case nothing
        is deleted.
        """
        item = index.get_collection_item(sale_item_id)
        if not item:
            raise HTTPException(status_code=404, detail="Collection item not found")

        local_tracks = index.local_tracks_for_sale_item_id(sale_item_id)

        def _is_track_locked(tid: int) -> bool:
            c = queue.current()
            la = queue.peek_next()
            return (c is not None and c.id == tid) or (la is not None and la.id == tid)

        locked = [t for t in local_tracks if _is_track_locked(t.id)]
        if locked and engine.state.playing:
            raise HTTPException(
                status_code=409,
                detail=(
                    "A track in this album is currently playing. "
                    "Stop playback before removing the download."
                ),
            )

        # KAMP-527: download-mode albums have no bandcamp:// stream rows to fall
        # back to. Materialize them on demand (a network call) BEFORE the queue
        # swap and delete — this is why the daemon-side endpoint owns it rather
        # than the pure LibraryIndex method. If we cannot (logged out, fetch
        # fails, or Bandcamp has no streamable version), abort with 422 and
        # delete nothing; remove_download's own per-track guard is the final
        # safety net that still refuses to strand any local track.
        # KAMP-541: a downloaded track keeps its stream as a track_sources row, so
        # "has a stream to fall back to" is a source check. When some track lacks
        # one (download-mode album never streamed), materialize the stream sources
        # on demand (a network call) before removing; if that fails, abort with 422.
        if not index.all_downloads_streamable(sale_item_id):
            _materialize_stream_tracks_or_422(index, item, get_bandcamp_session)

        # No queue swap needed (KAMP-541 + queue-by-id): the canonical track
        # survives the removal — its file source is dropped and it reverts to its
        # stream source with the SAME track id — so the id-keyed queue entries
        # stay valid across a restart.

        if locked:
            # Current track's file is loaded in mpv — unload it so the handle
            # is released before we delete the file from disk.
            engine.unload()

        try:
            file_paths = index.remove_download(sale_item_id)
        except NoStreamableVersionError as exc:
            # The per-track guard refused: at least one local track has no stream
            # counterpart (e.g. a multi-disc download). Nothing was deleted.
            raise HTTPException(
                status_code=422,
                detail=(
                    "No streamable version available for this album. Removing the "
                    "download would remove it from your library, so it was kept."
                ),
            ) from exc

        for fp in file_paths:
            try:
                fp.unlink(missing_ok=True)
            except OSError:
                pass

        lib_path: Path | None = _state["library_path"]
        # Album-level dirs (directly contained the track files): scrub OS
        # metadata and cover-art images before attempting rmdir.
        album_dirs: set[Path] = {fp.parent for fp in file_paths}
        for d in album_dirs:
            if lib_path is not None and d == lib_path:
                continue
            _scrub_os_metadata(d)
            _scrub_cover_art(d)
            try:
                d.rmdir()
            except OSError:
                pass
        # Parent (artist-level) dirs: only scrub OS metadata — cover art
        # doesn't live here, and rmdir fails safely if other albums remain.
        parent_dirs: set[Path] = {
            fp.parent.parent for fp in file_paths if fp.parent.parent != fp.parent
        }
        for d in parent_dirs:
            if lib_path is not None and d == lib_path:
                continue
            _scrub_os_metadata(d)
            try:
                d.rmdir()
            except OSError:
                pass

        _broadcast(
            {
                "type": "bandcamp.album-download",
                "sale_item_id": sale_item_id,
                "state": "removed",
            }
        )
        return {"ok": True}

    # -----------------------------------------------------------------------
    # Player
    # -----------------------------------------------------------------------

    @app.get("/api/v1/player/state", response_model=PlayerStateOut)
    def get_player_state() -> PlayerStateOut:
        return _state_snapshot()

    @app.get("/api/v1/player/queue", response_model=QueueOut)
    def get_queue() -> QueueOut:
        tracks, pos = queue.queue_tracks()
        return QueueOut(
            tracks=_tracks_out(index, tracks),
            position=pos,
            shuffle=queue.shuffle,
            repeat=queue.repeat,
        )

    def _drain_unlocked(old_current: Any, old_lookahead: Any) -> None:
        """Fire async drains for tracks that are no longer locked after a skip."""
        drain = getattr(app.state, "drain_for_track_async", None)
        if drain is None:
            return
        new_current = queue.current()
        new_lookahead = queue.peek_next()
        new_ids = {t.id for t in (new_current, new_lookahead) if t is not None}
        for t in (old_current, old_lookahead):
            if t is not None and t.id not in new_ids:
                drain(t.id)

    @app.post("/api/v1/player/play")
    def play(req: PlayRequest) -> dict[str, Any]:
        old_current = queue.current()
        old_lookahead = queue.peek_next()
        if req.id is not None:  # KAMP-554: missing-album track addressed by id
            track = index.get_track_by_id(req.id)
            if track is not None and not playable_now(index, track):
                raise HTTPException(status_code=409, detail="unavailable")
            tracks = [track] if track else []
        else:
            all_tracks = index.tracks_for_album(req.album_artist, req.album)
            # Map start_index from the full list to the available subset before filtering.
            requested = (
                all_tracks[req.track_index]
                if req.track_index < len(all_tracks)
                else None
            )
            tracks = [t for t in all_tracks if t.is_available]
            if requested and requested.is_available:
                req = PlayRequest(
                    album_artist=req.album_artist,
                    album=req.album,
                    track_index=next(
                        (i for i, t in enumerate(tracks) if t.id == requested.id),
                        0,
                    ),
                )
            else:
                req = PlayRequest(
                    album_artist=req.album_artist,
                    album=req.album,
                    track_index=0,
                )
        if not tracks:
            raise HTTPException(status_code=404, detail="Album not found")
        queue.load(tracks, start_index=req.track_index)
        current = queue.current()
        if current:
            engine.play(_resolve_playback(current))
            _record_track_started_immediate(current.file_path)
        _notify_track_changed()
        _drain_unlocked(old_current, old_lookahead)
        return {"ok": True}

    def _playable_from(
        listed: list[Track], start_index: int
    ) -> tuple[list[Track], int]:
        """Drop the tracks that can't play now, keeping the chosen one first.

        *start_index* addresses *listed*, the list the user is looking at.
        Dropping a track before it must not shift which track starts, so the
        start is re-found by identity. A chosen track that can't play is
        refused with the 409 ``unavailable`` the single-track queue endpoints
        use (KAMP-811), rather than quietly starting a different one (KAMP-821).
        """

        # *listed* was just read from the DB, so its own is_available is
        # current; playable_now adds reachability and covers id-less rows.
        def can_start(t: Track) -> bool:
            return t.is_available and playable_now(index, t)

        chosen = listed[max(0, min(start_index, len(listed) - 1))]
        if not can_start(chosen):
            raise HTTPException(status_code=409, detail="unavailable")
        kept = [t for t in listed if t is chosen or can_start(t)]
        return kept, next(i for i, t in enumerate(kept) if t is chosen)

    @app.post("/api/v1/player/play-playlist")
    def play_playlist(req: PlayPlaylistRequest) -> dict[str, Any]:
        if index.get_playlist(req.playlist_id) is None:
            raise HTTPException(status_code=404, detail="Playlist not found")
        listed = index.tracks_for_playlist(req.playlist_id)
        if not listed:
            return {"ok": True}
        tracks, start = _playable_from(listed, req.start_index)
        old_current = queue.current()
        old_lookahead = queue.peek_next()
        queue.load(tracks, start_index=start)
        index.record_playlist_played(req.playlist_id)
        current = queue.current()
        if current:
            engine.play(_resolve_playback(current))
            _record_track_started_immediate(current.file_path)
        _notify_track_changed()
        _drain_unlocked(old_current, old_lookahead)
        return {"ok": True}

    @app.post("/api/v1/player/play-files")
    def play_files(req: PlayFilesRequest) -> dict[str, Any]:
        """Replace the queue with an explicit ordered list of track ids.

        Used when the client holds an ordered list (e.g. a sorted playlist
        view) that differs from the stored playlist order. KAMP-552: id-native.
        """
        # Unavailable tracks (pre-orders, KAMP-809's not-streamable wishlist
        # tracks, KAMP-814's capped ones) never load, the rule the album
        # endpoints already apply.
        listed = [t for i in req.ids if (t := index.get_track_by_id(i)) is not None]
        if not listed:
            return {"ok": True}
        tracks, start = _playable_from(listed, req.start_index)
        old_current = queue.current()
        old_lookahead = queue.peek_next()
        queue.load(tracks, start_index=start)
        current = queue.current()
        if current:
            engine.play(_resolve_playback(current))
            _record_track_started_immediate(current.file_path)
        _notify_track_changed()
        _drain_unlocked(old_current, old_lookahead)
        return {"ok": True}

    def _preview_state() -> str:
        """The preview's state name, or "idle" when there is no preview at all.

        preview_player is None whenever the Crate is unavailable, and the
        spacebar has to keep working rather than 500 (KAMP-736).
        """
        if preview_player is None:
            return "idle"
        try:
            return str(preview_player.snapshot().get("state", "idle"))
        except Exception:  # noqa: BLE001 - a broken preview must not wedge the keys
            logger.warning("could not read the preview state", exc_info=True)
            return "idle"

    def _resume_main() -> None:
        """Resume the main queue, or restart it from the top once finished.

        A finished queue (KAMP-794) has nothing loaded in mpv, so a bare
        engine.resume() would silently do nothing.
        """
        if queue.is_finished:
            old_lookahead = queue.peek_next()
            track = first_playable(index, queue, queue.skip_to(0), queue.next)
            if track is not None:
                engine.play(_resolve_playback(track))
                _record_track_started_immediate(track.file_path)
            _notify_track_changed()
            _drain_unlocked(None, old_lookahead)
            return
        engine.resume()

    def _resume_most_recent() -> None:
        """Give the floor back to whichever player was audible last."""
        if _floor.holder() == PREVIEW and preview_player is not None:
            preview_player.resume()
            return
        # Main wins. This route is exempt from _preview_yields_to_transport, so
        # nothing parks the preview on our behalf -- without this the queue
        # resumes with a paused preview still loaded and able to speak up.
        if preview_player is not None:
            try:
                preview_player.release_for_main()
            except Exception:  # noqa: BLE001 - never break the transport
                logger.warning("could not park the preview", exc_info=True)
        _resume_main()

    @app.post("/api/v1/player/transport")
    def transport(req: TransportRequest) -> dict[str, Any]:
        """Act on whichever player the user actually means (KAMP-736).

        The spacebar, the arrow keys and the media keys name neither player, and
        every client used to resolve that locally from the MAIN player's state
        -- so pressing pause during a Crate preview sent `resume` and started
        the user's queue underneath the record they were listening to.

        The rule, from the ticket: explicit controls address their own transport
        (the main transport's play button still recovers the main queue, and
        does not come through here), while ambiguous ones follow whoever was
        last audible.
        """
        action = req.action
        preview_playing = _preview_state() == "playing"

        if action in ("pause", "toggle"):
            # Whoever is audible stops. `pause` deliberately stops there and
            # never starts anything: Windows sends a bare `pause` from the
            # physical key (the SMTC helper has no togglePlayPause button), and
            # falling through to a resume would start playback from silence.
            if preview_playing and preview_player is not None:
                preview_player.pause()
            elif engine.state.playing:
                engine.pause()
            elif action == "toggle":
                _resume_most_recent()
            return {"ok": True}

        if action == "play":
            # Not "resume main". On Windows this is what the physical key sends
            # whenever the queue is idle, which is exactly the bug scenario, so
            # routing it to the main queue would leave that platform broken.
            if not preview_playing and not engine.state.playing:
                _resume_most_recent()
            return {"ok": True}

        # next / prev: skip within whatever is playing rather than parking it
        # and advancing the other player's queue.
        if preview_playing and preview_player is not None:
            preview_player.step(1 if action == "next" else -1)
            return {"ok": True}
        if preview_player is not None:
            try:
                preview_player.release_for_main()
            except Exception:  # noqa: BLE001 - never break the transport
                logger.warning("could not park the preview", exc_info=True)
        return next_track() if action == "next" else prev_track()

    @app.post("/api/v1/player/pause")
    def pause() -> dict[str, Any]:
        engine.pause()
        return {"ok": True}

    @app.post("/api/v1/player/resume")
    def resume() -> dict[str, Any]:
        _resume_main()
        return {"ok": True}

    @app.post("/api/v1/player/stop")
    def stop() -> dict[str, Any]:
        _state["buffering"] = False
        engine.stop()
        _notify_track_changed()
        return {"ok": True}

    @app.post("/api/v1/player/seek")
    def seek(req: SeekRequest) -> dict[str, Any]:
        engine.seek(req.position)
        return {"ok": True}

    @app.post("/api/v1/player/volume")
    def set_volume(req: VolumeRequest) -> dict[str, Any]:
        engine.volume = req.volume
        # A Crate preview runs on its own engine with its own volume, so without
        # this the slider would move everything except what you can currently
        # hear (KAMP-651).
        if preview_player is not None:
            preview_player.set_volume(req.volume)
        return {"ok": True}

    @app.post("/api/v1/player/mute")
    def set_mute(req: MuteRequest) -> dict[str, Any]:
        engine.muted = req.muted
        if preview_player is not None:
            preview_player.set_muted(req.muted)
        return {"ok": True}

    @app.post("/api/v1/player/next")
    def next_track() -> dict[str, Any]:
        old_current = queue.current()
        old_lookahead = queue.peek_next()
        # Past anything that can't play now, as auto-advance does (KAMP-821).
        track = first_playable(index, queue, queue.next(), queue.next)
        if track:
            engine.play(_resolve_playback(track))
            _record_track_started_debounced(track.file_path)
        else:
            engine.stop()
        _notify_track_changed()
        _drain_unlocked(old_current, old_lookahead)
        return {"ok": True}

    @app.post("/api/v1/player/prev")
    def prev_track() -> dict[str, Any]:
        """Restart the track, or step back a track (KAMP-793).

        The usual player rule: past the threshold Previous restarts the track,
        inside it Previous steps back. Repeat Single always restarts, and so
        does a track with nothing before it (Repeat off, first track), which
        used to do nothing at all.
        """
        old_current = queue.current()
        # A restart is a new play, so a track that can't play now (capped,
        # KAMP-821) steps back instead.
        if (
            old_current is not None
            and (
                engine.current_position() >= _PREV_RESTART_THRESHOLD_SECS
                or queue.repeat == "single"
                or queue.peek_prev() is None
            )
            and playable_now(index, old_current)
        ):
            # Same track, so no Last Played timer, no track.changed (which
            # would replay the backgrounds' track-change moment) and no drain.
            engine.restart()
            # A restart from inside the gapless guard window leaves slot 1
            # empty, and a seek fires no file-loaded to re-arm it.
            engine.preload_next(queue.peek_next(), retry=True)
            return {"ok": True}
        old_lookahead = queue.peek_next()
        _, was_at = queue.queue_tracks()
        track = first_playable(index, queue, queue.prev(), queue.prev)
        if track is None:
            # Nothing playable behind: stay on the track that's playing, or the
            # queue would point at a capped track while mpv plays this one.
            queue.skip_to(was_at)
        if track:
            engine.play(_resolve_playback(track))
            _record_track_started_debounced(track.file_path)
        _notify_track_changed()
        _drain_unlocked(old_current, old_lookahead)
        return {"ok": True}

    @app.post("/api/v1/player/queue/clear")
    def queue_clear() -> dict[str, Any]:
        queue.clear()
        engine.preload_next(queue.peek_next())
        return {"ok": True}

    @app.post("/api/v1/player/queue/clear-remaining")
    def queue_clear_remaining(req: SkipToRequest) -> dict[str, Any]:
        queue.clear_remaining(req.position)
        engine.preload_next(queue.peek_next())
        return {"ok": True}

    @app.post("/api/v1/player/queue/skip-to")
    def skip_to_position(req: SkipToRequest) -> dict[str, Any]:
        # A double-click in the queue panel: refuse a track that can't play
        # now, and leave the queue where it was (KAMP-821).
        target = queue.track_at(req.position)
        if target is not None and not playable_now(index, target):
            raise HTTPException(status_code=409, detail="unavailable")
        old_current = queue.current()
        old_lookahead = queue.peek_next()
        track = queue.skip_to(req.position)
        if track:
            engine.play(
                _resolve_playback(track)
            )  # resets lookahead; file-loaded re-primes it
            _record_track_started_debounced(track.file_path)
        _notify_track_changed()
        _drain_unlocked(old_current, old_lookahead)
        return {"ok": True}

    def _play_if_was_stopped(was_stopped: bool) -> None:
        """After an add or insert: play the new current track if nothing was
        playing before, else re-arm the gapless lookahead.

        Shared by all six add/insert endpoints so they cannot drift apart
        (KAMP-554). Adding to a finished queue makes the added track current,
        so this plays it rather than the old queue's first track (KAMP-794).
        """
        current = queue.current()
        if was_stopped and current is not None:
            engine.play(_resolve_playback(current))
            _record_track_started_immediate(current.file_path)
            _notify_track_changed()
        else:
            engine.preload_next(queue.peek_next())

    def _queueable_track(track_id: int) -> Track:
        """The track a single-track queue request names, or a 404/409.

        Unavailable tracks are refused (KAMP-811), the rule the album
        endpoints already apply by filtering: a pre-order track, or a wishlist
        track retired when its release left the wishlist (kept, dimmed, in a
        playlist whose menu still offers Add to Queue). One helper for the
        three endpoints so they can't drift (KAMP-554).
        """
        track = index.get_track_by_id(track_id)
        if track is None:
            raise HTTPException(status_code=404, detail="Track not found")
        if not track.is_available:
            raise HTTPException(status_code=409, detail="unavailable")
        return track

    @app.post("/api/v1/player/queue/add")
    def queue_add(req: AddToQueueRequest) -> dict[str, Any]:
        track = _queueable_track(req.id)
        was_stopped = queue.current() is None
        queue.add_to_queue(track)
        _play_if_was_stopped(was_stopped)
        return {"ok": True}

    @app.post("/api/v1/player/queue/play-next")
    def queue_play_next(req: AddToQueueRequest) -> dict[str, Any]:
        track = _queueable_track(req.id)
        was_stopped = queue.current() is None
        queue.play_next(track)
        _play_if_was_stopped(was_stopped)
        return {"ok": True}

    @app.post("/api/v1/player/queue/insert")
    def queue_insert(req: InsertQueueRequest) -> dict[str, Any]:
        track = _queueable_track(req.id)
        was_stopped = queue.current() is None
        queue.insert_at(track, req.index)
        _play_if_was_stopped(was_stopped)
        return {"ok": True}

    def _album_request_tracks(req: AlbumQueueRequest) -> list[Track]:
        """The tracks an album-queue request names, or a 404/422.

        One resolver for add-album, play-album-next and insert-album, so the
        three can't drift apart again (KAMP-554 found one missing a branch).
        Unavailable tracks are filtered here on every path -- the server's rule,
        not something a client is trusted to have done.
        """
        if req.ids is not None:
            if req.id is not None:
                raise HTTPException(status_code=422, detail="Give id or ids, not both")
            found = [index.get_track_by_id(i) for i in req.ids]
            tracks = [t for t in found if t is not None and t.is_available]
        elif req.id is not None:  # KAMP-554: missing-album track addressed by id
            track = index.get_track_by_id(req.id)
            tracks = [track] if track else []
        else:
            tracks = [
                t
                for t in index.tracks_for_album(req.album_artist, req.album)
                if t.is_available
            ]
        if not tracks:
            raise HTTPException(status_code=404, detail="Album not found")
        return tracks

    @app.post("/api/v1/player/queue/add-album")
    def queue_add_album(req: AlbumQueueRequest) -> dict[str, Any]:
        tracks = _album_request_tracks(req)
        was_stopped = queue.current() is None
        queue.add_album_to_queue(tracks)
        _play_if_was_stopped(was_stopped)
        return {"ok": True}

    @app.post("/api/v1/player/queue/play-album-next")
    def queue_play_album_next(req: AlbumQueueRequest) -> dict[str, Any]:
        tracks = _album_request_tracks(req)
        was_stopped = queue.current() is None
        queue.play_album_next(tracks)
        _play_if_was_stopped(was_stopped)
        return {"ok": True}

    @app.post("/api/v1/player/queue/insert-album")
    def queue_insert_album(req: InsertAlbumQueueRequest) -> dict[str, Any]:
        tracks = _album_request_tracks(req)
        was_stopped = queue.current() is None
        queue.insert_album_at(tracks, req.index)
        _play_if_was_stopped(was_stopped)
        return {"ok": True}

    @app.post("/api/v1/player/queue/move")
    def queue_move(req: MoveQueueRequest) -> dict[str, Any]:
        try:
            queue.move(req.from_index, req.to_index)
        except IndexError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        engine.preload_next(queue.peek_next())
        return {"ok": True}

    @app.post("/api/v1/player/queue/reorder")
    def queue_reorder(req: ReorderQueueRequest) -> dict[str, Any]:
        try:
            queue.reorder(req.order)
        except (IndexError, ValueError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        engine.preload_next(queue.peek_next())
        return {"ok": True}

    @app.post("/api/v1/player/queue/remove")
    def queue_remove(req: RemoveFromQueueRequest) -> dict[str, Any]:
        queue.remove_at(req.indices)
        engine.preload_next(queue.peek_next())
        return {"ok": True}

    @app.post("/api/v1/player/shuffle")
    def set_shuffle(req: ShuffleRequest) -> dict[str, Any]:
        queue.set_shuffle(req.shuffle, album_mode=req.album_shuffle)
        engine.preload_next(queue.peek_next())
        return {"ok": True}

    @app.post("/api/v1/player/repeat")
    def set_repeat(req: RepeatRequest) -> dict[str, Any]:
        queue.set_repeat_mode(req.mode)
        engine.preload_next(queue.peek_next())
        return {"ok": True}

    # -----------------------------------------------------------------------
    # Bandcamp HTTP proxy (bypasses PyInstaller OpenSSL TLS fingerprinting)
    # -----------------------------------------------------------------------
    # The Python daemon subprocess cannot reach bandcamp.com directly in the
    # built .app because PyInstaller's OpenSSL has a different TLS fingerprint
    # (JA3/JA4) that Cloudflare flags.  These two endpoints implement a
    # request/response relay via Electron's net module (Chromium network stack),
    # which has a real browser fingerprint and holds the cf_clearance cookie.
    #
    # Flow:
    #   1. daemon → POST /proxy-fetch (registers request, broadcasts over WS, blocks)
    #   2. preload WS handler receives "bandcamp.proxy-fetch" → ipcRenderer.invoke
    #   3. Electron main ipcMain.handle executes net.fetch with session.defaultSession
    #   4. Electron main POSTs result to /fetch-result
    #   5. /proxy-fetch unblocks and returns the result to the daemon

    @app.post("/api/v1/bandcamp/proxy-fetch")
    async def bandcamp_proxy_fetch(req: BandcampProxyFetchRequest) -> dict[str, Any]:
        await _validate_proxy_url(req.url, index)
        nonlocal _event_loop
        # Capture the running loop here so _broadcast (which uses
        # call_soon_threadsafe) works even before any WS client has connected.
        if _event_loop is None:
            _event_loop = asyncio.get_running_loop()

        req_id = str(_uuid.uuid4())
        # threading.Event (not asyncio.Event) so fetch-result can unblock
        # proxy-fetch regardless of which event loop each request runs in.
        # run_in_executor keeps the server's event loop free while waiting.
        event: _threading.Event = _threading.Event()
        _state["bandcamp_proxy_requests"][req_id] = {
            "id": req_id,
            "url": req.url,
            "method": req.method,
            "headers": req.headers,
            "body": req.body,
            "event": event,
            "result": None,
        }
        # Build the push event.  Save it in _pending_proxy_fetches *before*
        # broadcasting so that a WS client connecting after _broadcast() (but
        # before the request is answered) still receives it on connect.  The
        # entry is removed when /fetch-result arrives.
        # Cookies are omitted — Electron fetches /api/v1/bandcamp/session-cookies
        # directly so they are never broadcast to all WS clients.
        proxy_event: dict[str, Any] = {
            "type": "bandcamp.proxy-fetch",
            "id": req_id,
            "url": req.url,
            "method": req.method,
            "headers": req.headers,
            "body": req.body,
        }
        _pending_proxy_fetches[req_id] = proxy_event
        # Notify the Electron preload via the existing WebSocket push channel.
        # The preload forwards to ipcMain which executes net.fetch and posts
        # the result back to /fetch-result.
        _broadcast(proxy_event)
        loop = asyncio.get_running_loop()
        # Allow up to 60s for Electron to complete net.fetch and post the
        # result.  Real Bandcamp API calls can take 20–30s; the subprocess
        # proxy_timeout is now 2×inner + 10s, so 60s covers the worst case.
        signalled = await loop.run_in_executor(None, event.wait, 60.0)
        if not signalled:
            _state["bandcamp_proxy_requests"].pop(req_id, None)
            # Also remove from pending so the event is not replayed to the next
            # WS client.  Without this, a timed-out request (e.g. because Electron
            # crashed) persists in _pending_proxy_fetches forever, causing a crash
            # loop: every new Electron launch replays the stale event and crashes again.
            _pending_proxy_fetches.pop(req_id, None)
            raise HTTPException(
                status_code=504,
                detail="Proxy fetch timed out — Electron did not respond",
            )
        entry = _state["bandcamp_proxy_requests"].pop(req_id, None)
        if entry is None or entry["result"] is None:
            raise HTTPException(
                status_code=502, detail="Proxy fetch returned no result"
            )
        return cast(dict[str, Any], entry["result"])

    @app.post("/api/v1/bandcamp/fetch-result")
    async def bandcamp_fetch_result(req: BandcampProxyFetchResult) -> dict[str, Any]:
        """Receive the net.fetch result from Electron and unblock the waiting proxy-fetch."""
        entry = _state["bandcamp_proxy_requests"].get(req.id)
        if entry is None:
            raise HTTPException(status_code=404, detail="No pending fetch with that ID")
        entry["result"] = {
            "status": req.status,
            "body": req.body,
            "content_type": req.content_type,
            "url": req.url,
        }
        # Remove from pending — this request has been answered.
        _pending_proxy_fetches.pop(req.id, None)
        entry["event"].set()
        return {"ok": True}

    # -----------------------------------------------------------------------
    # Playlists (KAMP-441, KAMP-461)
    # -----------------------------------------------------------------------

    def _enrich_playlist(pl: dict[str, Any]) -> dict[str, Any]:
        """Add 'criteria' key to a playlist dict (None for static playlists)."""
        mc = index.get_magic_playlist_criteria(pl["id"])
        pl["criteria"] = mc.to_dict() if mc is not None else None
        return pl

    @app.post("/api/v1/playlists", response_model=PlaylistOut, status_code=201)
    def create_playlist(req: CreatePlaylistRequest) -> dict[str, Any]:
        if req.criteria is not None:
            try:
                mc = MagicCriteria.from_dict(req.criteria)
            except (KeyError, TypeError, ValueError) as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from exc
            new_id = index.create_magic_playlist(req.title, mc)
            pl = index.get_playlist(new_id)
            assert pl is not None
            _rebuild_field_index()
        else:
            pl = index.create_playlist(req.title)
        return _enrich_playlist(pl)

    @app.get("/api/v1/playlists", response_model=list[PlaylistOut])
    def list_playlists(type: str | None = None) -> list[dict[str, Any]]:
        playlists = index.get_playlists()
        result: list[dict[str, Any]] = []
        for pl in playlists:
            _enrich_playlist(pl)
            if type == "simple" and pl["criteria"] is not None:
                continue
            result.append(pl)
        return result

    @app.get("/api/v1/playlists/{playlist_id}", response_model=PlaylistOut)
    def get_playlist(playlist_id: int) -> dict[str, Any]:
        pl = index.get_playlist(playlist_id)
        if pl is None:
            raise HTTPException(status_code=404, detail="Playlist not found")
        return _enrich_playlist(pl)

    @app.patch("/api/v1/playlists/{playlist_id}", response_model=PlaylistOut)
    def patch_playlist(playlist_id: int, req: PatchPlaylistRequest) -> dict[str, Any]:
        pl = index.get_playlist(playlist_id)
        if pl is None:
            raise HTTPException(status_code=404, detail="Playlist not found")
        if req.title is not None:
            index.rename_playlist(playlist_id, req.title)
        if req.favorite is not None:
            index.set_playlist_favorite(playlist_id, req.favorite)
        updated = index.get_playlist(playlist_id)
        assert updated is not None
        return _enrich_playlist(updated)

    @app.delete("/api/v1/playlists/{playlist_id}", status_code=204)
    def delete_playlist(playlist_id: int) -> Response:
        pl = index.get_playlist(playlist_id)
        if pl is None:
            raise HTTPException(status_code=404, detail="Playlist not found")
        index.delete_playlist(playlist_id)
        _rebuild_field_index()
        return Response(status_code=204)

    @app.post("/api/v1/playlists/{playlist_id}/played", status_code=204)
    def record_playlist_played(playlist_id: int) -> Response:
        if index.get_playlist(playlist_id) is None:
            raise HTTPException(status_code=404, detail="Playlist not found")
        index.record_playlist_played(playlist_id)
        return Response(status_code=204)

    @app.get("/api/v1/playlists/{playlist_id}/module-content")
    def get_playlist_module_content(
        playlist_id: int,
        contents: str = "albums",
        sort: str = "random",
        limit: int = 10,
    ) -> list[dict[str, Any]]:
        if index.get_playlist(playlist_id) is None:
            raise HTTPException(status_code=404, detail="Playlist not found")
        return index.get_playlist_module_content(playlist_id, contents, sort, limit)

    @app.get(
        "/api/v1/playlists/{playlist_id}/tracks", response_model=list[PlaylistTrackOut]
    )
    def get_playlist_tracks(playlist_id: int) -> list[dict[str, Any]]:
        if index.get_playlist(playlist_id) is None:
            raise HTTPException(status_code=404, detail="Playlist not found")
        if index.get_magic_playlist_criteria(playlist_id) is not None:
            rows = index.get_magic_playlist_tracks(playlist_id)
        else:
            rows = index.get_playlist_tracks(playlist_id)
        # These rows are hand-rolled dicts (not via TrackOut.from_track), so attach
        # sources here in the response layer (KAMP-537).
        src_map = index.sources_for_track_ids([r["id"] for r in rows if r.get("id")])
        for r in rows:
            r["sources"] = [
                SourceOut.from_row(s).model_dump() for s in src_map.get(r["id"], [])
            ]
        return rows

    @app.put("/api/v1/playlists/{playlist_id}/criteria", response_model=PlaylistOut)
    def update_playlist_criteria(
        playlist_id: int, req: UpdateCriteriaRequest
    ) -> dict[str, Any]:
        pl = index.get_playlist(playlist_id)
        if pl is None:
            raise HTTPException(status_code=404, detail="Playlist not found")
        try:
            mc = MagicCriteria.from_dict(req.criteria)
        except (KeyError, TypeError, ValueError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        try:
            index.update_magic_playlist_criteria(playlist_id, mc)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        _rebuild_field_index()
        updated = index.get_playlist(playlist_id)
        assert updated is not None
        return _enrich_playlist(updated)

    @app.get("/api/v1/playlists/{playlist_id}/criteria")
    def get_playlist_criteria(playlist_id: int) -> dict[str, Any]:
        if index.get_playlist(playlist_id) is None:
            raise HTTPException(status_code=404, detail="Playlist not found")
        mc = index.get_magic_playlist_criteria(playlist_id)
        return {"criteria": mc.to_dict() if mc is not None else None}

    @app.post("/api/v1/criteria/preview")
    def preview_criteria(req: CriteriaPreviewRequest) -> dict[str, Any]:
        try:
            mc = MagicCriteria.from_dict(req.criteria)
            return {"count": index.count_magic_criteria(mc)}
        except (KeyError, TypeError, ValueError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post("/api/v1/playlists/{playlist_id}/tracks")
    def add_to_playlist(
        playlist_id: int, req: AddTrackToPlaylistRequest
    ) -> dict[str, Any]:
        if index.get_playlist(playlist_id) is None:
            raise HTTPException(status_code=404, detail="Playlist not found")
        if req.id is not None:  # KAMP-552: single track by canonical id
            track = index.get_track_by_id(req.id)
            if track is None:
                raise HTTPException(status_code=404, detail="Track not found")
            index.add_track_to_playlist(
                playlist_id, _canonical_track_uri(track.file_path)
            )
        elif req.album_artist is not None and req.album is not None:
            tracks = index.tracks_for_album(req.album_artist, req.album)
            for t in tracks:
                index.add_track_to_playlist(playlist_id, str(t.file_path))
        else:
            raise HTTPException(
                status_code=400, detail="Provide id or album_artist+album"
            )
        return {"ok": True}

    @app.delete(
        "/api/v1/playlists/{playlist_id}/tracks/{playlist_track_id}", status_code=204
    )
    def remove_from_playlist(playlist_id: int, playlist_track_id: int) -> Response:
        if index.get_playlist(playlist_id) is None:
            raise HTTPException(status_code=404, detail="Playlist not found")
        index.remove_track_from_playlist(playlist_id, playlist_track_id)
        return Response(status_code=204)

    @app.put("/api/v1/playlists/{playlist_id}/order")
    def reorder_playlist(
        playlist_id: int, req: ReorderPlaylistRequest
    ) -> dict[str, Any]:
        if index.get_playlist(playlist_id) is None:
            raise HTTPException(status_code=404, detail="Playlist not found")
        try:
            index.reorder_playlist_tracks(playlist_id, req.track_ids)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return {"ok": True}

    @app.get("/api/v1/playlists/{playlist_id}/art")
    def playlist_art(playlist_id: int) -> Response:
        pl = index.get_playlist(playlist_id)
        if pl is None:
            raise HTTPException(status_code=404, detail="Playlist not found")
        cover = index.get_playlist_cover(playlist_id)
        if cover is not None:
            return Response(content=cover, media_type="image/jpeg")
        title = pl["title"]
        display = title if len(title) <= 12 else title[:11] + "…"
        svg = _PLAYLIST_ART_TEMPLATE.replace("__TITLE__", display)
        return Response(content=svg, media_type="image/svg+xml")

    @app.post("/api/v1/playlists/{playlist_id}/art", response_model=PlaylistOut)
    async def set_playlist_art(
        playlist_id: int,
        file: UploadFile = File(...),
    ) -> PlaylistOut:
        """Upload a local image file and store it as cover art for the playlist.

        Returns 404 if the playlist does not exist.
        Returns 422 if the uploaded file is not a valid image.
        Returns the updated PlaylistOut on success.
        """
        from kamp_daemon.artwork import (
            ArtworkError,
            validate_image_bytes,
        )  # noqa: PLC0415

        content_type = file.content_type or ""
        if not content_type.startswith("image/"):
            raise HTTPException(
                status_code=422, detail="Uploaded file must be an image"
            )

        image_data = await file.read()

        try:
            validate_image_bytes(image_data)
        except ArtworkError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc

        if index.get_playlist(playlist_id) is None:
            raise HTTPException(status_code=404, detail="Playlist not found")

        updated = index.set_playlist_cover(playlist_id, image_data)
        return PlaylistOut(**_enrich_playlist(updated))  # type: ignore[arg-type]

    # -----------------------------------------------------------------------
    # WebSocket: player state stream
    # -----------------------------------------------------------------------

    @app.websocket("/api/v1/ws")
    async def websocket_endpoint(ws: WebSocket, token: str = "") -> None:
        # Accept token via query param (legacy / non-Electron clients) or the
        # X-Kamp-Token header injected by Electron's webRequest interceptor.
        received = token or ws.headers.get("x-kamp-token", "")
        if auth_token is not None and received != auth_token:
            await ws.close(code=1008)  # Policy Violation
            return
        nonlocal _event_loop
        _event_loop = asyncio.get_running_loop()
        q = _ClientSink()
        _ws_queues.add(q)

        await ws.accept()
        # Push initial snapshot immediately on connect.
        await ws.send_json({"type": "player.state", **_state_snapshot().model_dump()})
        # Replay any proxy-fetch events that fired before this client connected.
        # This closes the startup-race window: the daemon may have posted a
        # proxy request before the Electron preload established its WS connection.
        for pending_event in list(_pending_proxy_fetches.values()):
            await ws.send_json(pending_event)
        # KAMP-651: a preview is daemon-owned and survives a renderer reload, so
        # a reconnecting client has to be told about audio that is already
        # playing. _broadcast no-ops with no client attached, and the preview
        # only pushes on transitions, so without this the mini-player would be
        # missing while its audio kept going.
        _preview_snapshot = getattr(app.state, "discovery_preview_snapshot", None)
        if _preview_snapshot is not None:
            try:
                await ws.send_json({"type": CRATE_PREVIEW_EVENT, **_preview_snapshot()})
            except Exception:  # noqa: BLE001 - a bad frame must not drop the socket
                logger.warning("could not send the preview snapshot", exc_info=True)
        last_library_version: int = _state["library_version"]
        try:
            while True:
                # Await either a client ping or a server-push event — whichever
                # arrives first.  Both paths may fire in the same iteration if a
                # push event arrives while a ping is also pending.
                recv_task = asyncio.create_task(ws.receive_text())
                push_task = asyncio.create_task(q.get())
                done, pending = await asyncio.wait(
                    {recv_task, push_task}, return_when=asyncio.FIRST_COMPLETED
                )
                for t in pending:
                    t.cancel()
                    # asyncio.CancelledError is BaseException in Python 3.8+, so
                    # suppress it explicitly alongside any other exception a
                    # cancelled task may carry (e.g. WebSocketDisconnect).
                    with suppress(asyncio.CancelledError, Exception):
                        await t

                if push_task in done:
                    pushed = push_task.result()
                    # KAMP-730: record the version this frame just delivered.
                    # Without it the ping-path diff below sees the same bump
                    # and sends library.changed a second time ~250ms later, so
                    # every notification — from any of the ~20 producers —
                    # cost the renderer two full library reloads.
                    #
                    # The ping-path diff stays as the safety net: a bump this
                    # socket never received a push for (a dropped frame on a
                    # full sink) is still recovered on the next ping.
                    if pushed.get("type") == "library.changed":
                        last_library_version = _state["library_version"]
                    await ws.send_json(pushed)

                if recv_task in done:
                    # Retrieve the exception (if any) before branching so asyncio
                    # never sees an un-retrieved exception on the task object,
                    # which would emit a "Task exception was never retrieved" warning.
                    # Guard against cancelled tasks: .exception() raises CancelledError
                    # if the task was cancelled (it shouldn't be here since it's done,
                    # but be defensive).
                    _recv_exc = None if recv_task.cancelled() else recv_task.exception()
                    if _recv_exc is not None:
                        raise _recv_exc
                    # Each "ping" from the client triggers a fresh snapshot.
                    await ws.send_json(
                        {"type": "player.state", **_state_snapshot().model_dump()}
                    )
                    # Notify the client if a background scan updated the library
                    # since the last ping so it can refresh the album list.
                    current_version = _state["library_version"]
                    if current_version != last_library_version:
                        last_library_version = current_version
                        await ws.send_json({"type": "library.changed"})
        except Exception:
            pass
        finally:
            _ws_queues.discard(q)

    # Discovery Crate routes live in their own module (KAMP-648) rather than
    # inline: this function is already 3,500 lines and another view's worth of
    # endpoints makes it worse. They still close over the same objects, so the
    # style is unchanged -- only the file is. The auth middleware above wraps
    # every route regardless of which module registered it.
    register_discovery_routes(
        app,
        index=index,
        broadcast=_broadcast,
        on_build_start=on_crate_build_start,
        art_cache_dir=art_cache_dir,
        preview=preview_player,
        wishlist_write=wishlist_write,
    )
    # KAMP-806: the read side of the wishlist, for the Wishlist view. Same
    # module-per-surface style; it never walks (see wishlist_api).
    register_wishlist_routes(
        app,
        index=index,
        broadcast=_broadcast,
        art_cache_dir=art_cache_dir,
        tracks=wishlist_tracks,
        materialize=wishlist_materialize,
        remove=wishlist_remove,
    )

    # KAMP-845: the Review API, keyed by review id only. The writers and the
    # watcher suppression are read from app.state at call time, because the
    # daemon wires before_tags_rewrite after create_app returns.
    def _review_accept_writer(plan: Any) -> Any:
        writer = app.state.review_accept_writer
        if writer is None:
            from kamp_daemon.review_worker import write_accept_in_subprocess

            writer = write_accept_in_subprocess
        return writer(plan)

    def _review_undo_writer(plan: Any) -> Any:
        writer = app.state.review_undo_writer
        if writer is None:
            from kamp_daemon.review_worker import write_undo_in_subprocess

            writer = write_undo_in_subprocess
        return writer(plan)

    def _review_before_write(paths: list[str]) -> None:
        before = getattr(app.state, "before_tags_rewrite", None)
        if before is not None:
            try:
                before([Path(p) for p in paths])
            except Exception:
                logger.exception("before_tags_rewrite callback raised")

    register_review_routes(
        app,
        index=index,
        fetch_release=review_fetch_release,
        write_accept=_review_accept_writer,
        write_undo=_review_undo_writer,
        before_write=_review_before_write,
        gate=mb_gate,
    )

    return app
