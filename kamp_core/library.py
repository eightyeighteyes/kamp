"""SQLite-backed library index and filesystem scanner."""

from __future__ import annotations

import dataclasses
import json
import logging
import os
import re
import sqlite3
import stat
import sys
import threading
import time as _time
import weakref
from collections.abc import Callable, Collection, Iterable, Mapping
from contextlib import AbstractContextManager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Sequence

import keyring
import keyring.errors

# Import-light: wishlist_identity depends only on proxy_hosts (stdlib), so this
# can't cycle back into library.
from kamp_core.wishlist_identity import WISHLIST_PROVIDER

if sys.platform == "darwin":
    try:
        from . import macos_keychain as _mac_kc
    except Exception:
        _mac_kc = None  # type: ignore[assignment]
else:
    _mac_kc = None  # type: ignore[assignment]

if sys.platform == "win32":
    try:
        from . import win_credential as _win_cred
    except Exception:
        _win_cred = None  # type: ignore[assignment]
else:
    _win_cred = None  # type: ignore[assignment]

import mutagen.flac
import mutagen.id3 as id3
import mutagen.mp3
import mutagen.mp4
import mutagen.oggvorbis

from . import curation_review as cr
from . import detail_tags
from .deferred_ops import merge_payloads, op_type_for, without_written
from .proxy_hosts import strict_https_host
from .tag_provenance import (
    DISPLAY_FIELDS,
    CORE_TAG_FIELDS,
    DETAIL_BLANKS,
    DETAIL_FIELDS,
    TAG_FIELDS,
    TagSource,
    TagSourceChanges,
    mb_may_overwrite,
    parse_source,
    scanned_source,
)

# KAMP-838: recheck imports only the normaliser/reader/writer, never library.
from .recheck import LibraryTrackRow

# KAMP-836: one copy of the KAMP-789 guards, shared with the import repair's
# writer. tag_writer imports only album_tags/album_normalizer/tag_reader, so
# this can't cycle back into library.
from .album_normalizer import PatchValue
from .mp3_recording_mbid import read_recording_mbid, set_recording_mbid
from .tag_writer import load_id3_for_write as _load_id3_for_write
from .tag_writer import require_existing_file as _require_existing_file
from .tag_writer import write_detail_fields, write_track_fields

logger = logging.getLogger(__name__)

#: The only off-switch for KAMP-750's fail-closed credential storage.
#:
#: Deliberately an environment variable and NOT a config key: ``config_set``
#: accepts any key in ``_CONFIG_KEY_TYPES`` and ``PATCH /api/v1/config`` routes
#: straight into it, so a config key would put the off-switch for a security
#: control on the same local HTTP API as ``ui.sort_order``. Only whoever
#: launches the daemon can set this.
ALLOW_PLAINTEXT_ENV = "KAMP_ALLOW_PLAINTEXT_CREDENTIALS"

_SERVICE_DISPLAY_NAMES = {"bandcamp": "Bandcamp", "lastfm": "Last.fm"}


class CredentialStorageError(RuntimeError):
    """No confidentiality mechanism could be applied to a credential (KAMP-750).

    The message is fixed and user-facing: ``server.py`` returns ``str(exc)`` as
    the 422 detail and the UI renders it verbatim. It must therefore never
    interpolate the payload *or* the underlying backend exception, whose text
    is not ours to vouch for. The cause is chained (``raise ... from``) and
    logged separately, where only lengths and backend ids appear.
    """

    def __init__(self, service: str) -> None:
        self.service = service
        name = _SERVICE_DISPLAY_NAMES.get(service, service)
        super().__init__(
            f"Kamp couldn't store your {name} login securely (the system"
            " credential store was unavailable), so it was not saved. Your"
            " previous login, if any, is unchanged. Make sure your keychain is"
            " unlocked, then try again."
        )


#: Test-suite-only switch (KAMP-853). ``tests/conftest.py`` sets it to ``OFF`` so
#: the suite stops paying an fsync per commit (~20 ms each on Windows CI).
#: Production never sets it; without it the connection keeps SQLite's default.
_TEST_SYNCHRONOUS_ENV = "KAMP_TEST_SQLITE_SYNCHRONOUS"
_synchronous_override_logged = False


def _synchronous_override_active() -> bool:
    """True only when the test override is exactly ``OFF``.

    Anything else (a typo, ``NORMAL``, ``0``) is ignored on purpose: a mistyped
    variable must never quietly weaken production durability. Read at call
    time, not import, so a spawn worker or a test that clears it sees the change.
    """
    global _synchronous_override_logged
    if os.environ.get(_TEST_SYNCHRONOUS_ENV) != "OFF":
        return False
    if not _synchronous_override_logged:
        _synchronous_override_logged = True
        logger.warning(
            "%s=OFF: SQLite fsync is disabled (test-only; never set in production)",
            _TEST_SYNCHRONOUS_ENV,
        )
    return True


def _allow_plaintext_credentials() -> bool:
    """True only when the escape hatch is set to exactly ``"1"``.

    Read at call time rather than cached at import, so tests can toggle it and
    so it is never stale. Anything that can change the daemon's environment
    can already write the database directly, so this is no weaker.
    """
    return os.environ.get(ALLOW_PLAINTEXT_ENV) == "1"


def _maybe_protect(plaintext: str, service: str = "") -> str:
    """DPAPI-wrap *plaintext* on Windows, return as-is elsewhere.

    On Windows the SQLite ``sessions`` row sits in
    ``%APPDATA%\\kamp\\library.db`` in a form readable by anyone with
    file access; DPAPI ties the encryption key to the current Windows
    user account so a copy of the DB cannot be decrypted off-machine
    (KAMP-280 AC #3).

    If DPAPI fails, this raises ``CredentialStorageError`` (KAMP-750). It used
    to return the plaintext on the grounds that "a failed login is worse than
    a non-encrypted credential" -- the policy KAMP-750 reverses. The escape
    hatch restores the old behaviour, loudly.
    """
    if _win_cred is None:
        return plaintext
    try:
        return _win_cred.protect_str(plaintext)
    except Exception as exc:
        if _allow_plaintext_credentials():
            logger.warning(
                "DPAPI protect failed (%s: %s); storing PLAINTEXT because %s=1",
                type(exc).__name__,
                exc,
                ALLOW_PLAINTEXT_ENV,
            )
            return plaintext
        logger.warning(
            "DPAPI protect failed for service=%s (%s: %s); refusing to store"
            " plaintext",
            service,
            type(exc).__name__,
            exc,
        )
        raise CredentialStorageError(service) from exc


def _maybe_unprotect(text: str) -> str:
    """Strip DPAPI wrapping from *text* if it carries the DPAPI prefix.

    Returns the input unchanged when the value is plaintext (legacy
    rows that pre-date the DPAPI rollout) or when DPAPI is unavailable
    on the current platform.
    """
    if _win_cred is None:
        return text
    try:
        unwrapped = _win_cred.unprotect_str(text)
    except Exception as exc:
        logger.warning(
            "DPAPI unprotect failed (%s: %s); treating as plaintext",
            type(exc).__name__,
            exc,
        )
        return text
    return unwrapped if unwrapped is not None else text


class _ReadbackMismatch(Exception):
    """A keychain write reported success but did not round-trip.

    Internal: only ever the chained ``__cause__`` of a
    ``CredentialStorageError``, so a traceback names *why* the store failed.
    """


def _write_verified_secret(
    store: Any, service: str, payload: str
) -> BaseException | None:
    """Write *payload* to *store* and verify it by read-back.

    *store* is ``macos_keychain`` or the ``keyring`` module -- both expose
    ``set_password`` / ``get_password`` / ``delete_password`` with the same
    ``("kamp", service, ...)`` shape. Attribute lookup happens at call time,
    so a patched ``keyring.set_password`` is honoured.

    Returns ``None`` on a verified write, otherwise the exception describing
    the failure. Never raises: the caller decides whether failure is fatal.

    Anything raised is caught, not just ``keyring.errors``: ctypes backends
    (WinVaultKeyring, KAMP-282) and the macOS helper's timeout wrapper raise
    outside that hierarchy.

    When the write *succeeded* but verification did not, the item is deleted
    best-effort. ``get_session`` reads the keychain first, so leaving an
    unverified credential there would make the app quietly "connected" right
    after telling the user the login was not saved. When the write itself
    raised, nothing is deleted: the existing item may be the user's previous,
    still-working login, which the error message promises is unchanged.
    """
    try:
        store.set_password("kamp", service, payload)
    except Exception as exc:
        logger.warning(
            "set_session: keychain write failed for service=%s (%s: %s)"
            " [backend=%s payload_len=%d]",
            service,
            type(exc).__name__,
            exc,
            _credential_backend_id(),
            len(payload),
        )
        return exc

    failure: BaseException
    try:
        verified = store.get_password("kamp", service)
    except Exception as exc:
        logger.warning(
            "set_session: keychain read-back failed for service=%s (%s: %s)"
            " [backend=%s payload_len=%d]",
            service,
            type(exc).__name__,
            exc,
            _credential_backend_id(),
            len(payload),
        )
        failure = exc
    else:
        if verified == payload:
            logger.debug("set_session: keychain write verified for service=%s", service)
            return None
        # Lengths only -- never the values (KAMP-743).
        logger.warning(
            "set_session: keychain write for service=%s did not verify"
            " (read-back returned %s) [backend=%s payload_len=%d readback_len=%s]",
            service,
            "wrong value" if verified is not None else "None",
            _credential_backend_id(),
            len(payload),
            len(verified) if verified is not None else "n/a",
        )
        failure = _ReadbackMismatch(f"read-back for {service} did not match")

    try:
        store.delete_password("kamp", service)
    except Exception as exc:
        logger.warning(
            "set_session: could not remove the unverified keychain item for"
            " service=%s (%s)",
            service,
            type(exc).__name__,
        )
    return failure


def _credential_backend_id() -> str:
    """Return a short, secret-free id for the credential backend now in use.

    Session credentials take one of three platform paths, and the warning
    emitted when a write falls back to the plaintext SQLite column never said
    which one had run — so a plaintext row found on disk later could not be
    attributed to the path that wrote it (KAMP-743).  Including this in every
    fallback warning makes each one self-describing.
    """
    if _mac_kc is not None:
        state = _mac_kc.backend_state()
        # In a packaged build the helper binary exists but AMFI kills it
        # (KAMP-749/753), so impl=ctypes there is a *fallback*, not dev mode.
        # Only report the latch when there is a helper for it to describe.
        latched = (
            f"helper_unusable={state['helper_unusable']},"
            if state["helper_path"] is not None
            else ""
        )
        return (
            f"macos-keychain(impl={state['implementation']},"
            f"{latched}dpc_unavailable={state['dpc_unavailable']})"
        )
    if _win_cred is not None:
        return "windows-dpapi"

    # Name the backend that will actually service the call rather than
    # asserting a bare "keyring", which can be a lie in three ways.  The worst
    # is the NoKeyringError arm of set_session: it logs "no keyring backend ...
    # stored as PLAINTEXT", so "backend=keyring" there claimed the very store
    # the message says is absent.  keyring.get_keyring() returns a
    # backends.fail.Keyring when nothing is usable -- the object that raises
    # NoKeyringError -- so printing its class makes that self-evident.
    try:
        backend = keyring.get_keyring()
        name = f"{type(backend).__module__}.{type(backend).__name__}"
    except Exception as exc:  # pragma: no cover - backend discovery failure
        name = f"unavailable({type(exc).__name__})"

    # The other two: on darwin or win32 we only reach here because the native
    # module failed to import (the import is wrapped in `except Exception`), a
    # condition that is otherwise invisible.  Say so, or a plaintext row from a
    # macOS machine looks like it came from an ordinary Linux-style fallback.
    if sys.platform in ("darwin", "win32"):
        return f"keyring({name},native-module-missing={sys.platform})"
    return f"keyring({name})"


_AUDIO_SUFFIXES = frozenset({".mp3", ".m4a", ".flac", ".ogg"})

_SCHEMA_VERSION = 70

#: KAMP-850's columns on ``tracks`` and their types, for _DDL and the upgrade.
#: NULL means no build has read the field from this track's file yet; the scan
#: fills those (:meth:`LibraryScanner.scan`). "" and 0 mean it was read and is
#: blank. So they have no default, and every reader treats NULL as blank.
#: No SQL comment goes beside them in _DDL: SQLite keeps it in the stored
#: schema, and a later DROP COLUMN next to one leaves a table it can't parse.
_DETAIL_COLUMNS: dict[str, str] = {
    name: "INTEGER" if isinstance(blank, int) else "TEXT"
    for name, blank in DETAIL_BLANKS.items()
}
_DETAIL_COLUMNS_DDL = ",\n    ".join(f"{n} {t}" for n, t in _DETAIL_COLUMNS.items())

#: The review store (KAMP-841), kept out of _DDL so the v68 presence check
#: means something: _DDL runs on every open, so a table in it is always
#: "present". One statement per entry, run with execute() inside one
#: BEGIN IMMEDIATE: executescript() COMMITs an open transaction first, so a
#: failure mid-way would leave some tables at v67 and the presence check
#: would then read them as there.
#:
#: - curation_reviews: one row per album Kamp flagged. status has no CHECK
#:   (an unknown value reads as stale). The decision (KAMP-839) lives in
#:   evidence_json under "decision". The album labels are snapshots for
#:   display, never keys. undo_claimed_at is the cross-process write
#:   claim, shared by undo and accept (KAMP-845) so they can't write one
#:   album at once; write_claim says which holds it. last_apply_json is
#:   the last accept's per-track results (v69), its release and how to
#:   undo it (curation_review.StoredAccept; a bare list is v69's own).
#: - curation_review_tracks: the review's identity, the SET of its tracks.
#:   ON DELETE CASCADE on tracks: a removed track leaves the review short
#:   of track_count, which reads stale. A KAMP-552 style rebuild of tracks
#:   must preserve these rows like the other children. expected_hash is
#:   the state this review's own write (undo) will leave, so the scan that
#:   reads it back re-baselines instead of marking the row stale.
#: - curation_review_changes: what Kamp changed. track_id has no foreign
#:   key, so the history outlives a removed or merged-away track.
_CURATION_REVIEW_DDL: tuple[str, ...] = (
    """CREATE TABLE IF NOT EXISTS curation_reviews (
        id                INTEGER PRIMARY KEY AUTOINCREMENT,
        status            TEXT NOT NULL,
        outcome           TEXT NOT NULL DEFAULT '',
        reasons_json      TEXT NOT NULL DEFAULT '[]',
        evidence_json     TEXT NOT NULL DEFAULT '{}',
        evidence_version  INTEGER NOT NULL DEFAULT 1,
        candidate_mbid    TEXT NOT NULL DEFAULT '',
        state_hash        TEXT NOT NULL DEFAULT '',
        track_count       INTEGER NOT NULL,
        album_track_count INTEGER NOT NULL DEFAULT 0,
        album_artist_label TEXT NOT NULL DEFAULT '',
        album_label       TEXT NOT NULL DEFAULT '',
        resolution        TEXT,
        last_undo_json    TEXT,
        undo_claimed_at   REAL,
        created_at        REAL NOT NULL,
        updated_at        REAL NOT NULL,
        last_apply_json   TEXT,
        write_claim       TEXT
    )""",
    "CREATE INDEX IF NOT EXISTS idx_curation_reviews_status"
    " ON curation_reviews(status)",
    """CREATE TABLE IF NOT EXISTS curation_review_tracks (
        review_id     INTEGER NOT NULL
                      REFERENCES curation_reviews(id) ON DELETE CASCADE,
        track_id      INTEGER NOT NULL REFERENCES tracks(id) ON DELETE CASCADE,
        state_hash    TEXT NOT NULL,
        expected_hash TEXT,
        PRIMARY KEY (review_id, track_id)
    ) WITHOUT ROWID""",
    "CREATE INDEX IF NOT EXISTS idx_curation_review_tracks_track"
    " ON curation_review_tracks(track_id)",
    """CREATE TABLE IF NOT EXISTS curation_review_changes (
        review_id       INTEGER NOT NULL
                        REFERENCES curation_reviews(id) ON DELETE CASCADE,
        track_id        INTEGER NOT NULL,
        field           TEXT NOT NULL,
        previous_json   TEXT NOT NULL,
        new_json        TEXT NOT NULL,
        previous_source TEXT NOT NULL DEFAULT 'import',
        undone_at       REAL,
        PRIMARY KEY (review_id, track_id, field)
    ) WITHOUT ROWID""",
)

_CURATION_TABLES: tuple[str, ...] = (
    "curation_reviews",
    "curation_review_tracks",
    "curation_review_changes",
)

#: The curation_reviews columns v69 (KAMP-845) adds. The store is usable
#: only once they exist: accept and the shared write claim read them.
_REVIEW_V69_COLUMNS: tuple[str, ...] = ("last_apply_json", "write_claim")

#: How long an undo's claim on a review holds (KAMP-841). Undo writes one
#: album's files; a claim older than this belongs to a process that died
#: between the write and finish_undo, so another undo may take over.
UNDO_CLAIM_TTL = 900.0

_REVIEW_HASHED = frozenset(cr.REVIEW_HASH_FIELDS)


class LibraryUpgradeError(RuntimeError):
    """The library could not be brought up to what this build reads (KAMP-850)."""


class ReviewStoreUnavailable(RuntimeError):
    """The review tables are missing (the v68 step could not run yet)."""


class ReviewConflict(ValueError):
    """A track already belongs to another active review."""


#: How long a pending tag source waits for the scan that uses it (KAMP-840).
#: The pipeline's move and Re-check's write are followed by a scan within
#: seconds; an hour covers a busy watcher queue, and bounds how long a row
#: left by a failed write can mislabel the next change to that file.
PENDING_TAG_SOURCE_TTL = 3600.0

#: Deterministic failures (a ValueError from save_review) a pending review
#: may have before it is dropped (KAMP-862). Transient errors don't count.
PENDING_REVIEW_MAX_ATTEMPTS = 3

#: Settings key holding the time of the last *complete* wishlist walk
#: (KAMP-666). Owned here rather than by the daemon so clear_wishlist() can
#: drop the rows and the freshness marker together — see its docstring.
_WISHLIST_WALKED_AT = "bandcamp.wishlist_walked_at"

# A wishlist row the user has since bought is not shown (KAMP-806), and is not
# fetched either (KAMP-808). One clause, on alias `w`, so the grid and the
# album page can't disagree about which rows are still wishlist. The `<> ''`
# guard is there because real collection rows can carry an empty tralbum_id.
_WISHLIST_NOT_OWNED = """NOT EXISTS (
    SELECT 1 FROM bandcamp_collection c
    WHERE c.tralbum_id = w.tralbum_id AND c.tralbum_id <> ''
)"""

#: Settings key recording that the one-off credential residue scrub has run
#: (KAMP-748). Versioned so a future change of mechanism can re-run it on
#: installs that already completed this one.
_CREDENTIAL_SCRUB_MARKER = "credentials.residue_scrubbed_v1"


class NoStreamableVersionError(Exception):
    """Raised by remove_download when the album cannot fall back to streaming.

    Reverting a downloaded album deletes its local track rows; that is only safe
    when every local track has a matching bandcamp:// stream row to fall back to.
    When one or more do not (download-mode purchase never streamed, a partial
    materialization, or a multi-disc download whose disc>1 tracks have no stream
    counterpart), removal would strand those tracks — so we abort and delete
    nothing rather than destroy the album (KAMP-527).
    """


@dataclass
class Condition:
    """A single field-level filter in a magic playlist."""

    field: str
    op: str
    value: str

    def to_dict(self) -> dict[str, str]:
        return {"field": self.field, "op": self.op, "value": self.value}

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> "Condition":
        return cls(field=d["field"], op=d["op"], value=d["value"])


@dataclass
class Group:
    """A group of conditions combined with a boolean match rule."""

    conditions: list[Condition]
    match: str  # "all" | "any"
    negate: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "conditions": [c.to_dict() for c in self.conditions],
            "match": self.match,
            "negate": self.negate,
        }

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> "Group":
        return cls(
            conditions=[Condition.from_dict(c) for c in d["conditions"]],
            match=d["match"],
            negate=d.get("negate", False),
        )


@dataclass
class MagicCriteria:
    """Top-level criteria for a magic playlist: groups combined with a boolean match rule."""

    groups: list[Group]
    match: str  # "all" | "any"

    def to_dict(self) -> dict[str, Any]:
        return {"groups": [g.to_dict() for g in self.groups], "match": self.match}

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> "MagicCriteria":
        return cls(groups=[Group.from_dict(g) for g in d["groups"]], match=d["match"])


# Single source of truth for the tracks_fts schema (KAMP-601 added `genre`).
# Reused by _DDL (fresh DBs) and _rebuild_fts's one-time recreate (existing DBs
# gain the column since FTS5 can't ALTER). Keep in sync with _refresh_track_fts_row.
_TRACKS_FTS_CREATE = """\
CREATE VIRTUAL TABLE IF NOT EXISTS tracks_fts USING fts5(
    title, artist, album_artist, album, genre,
    tokenize = 'unicode61'
);"""

# NOTE: _DDL is an f-string so it can embed _TRACKS_FTS_CREATE. It currently
# contains no literal braces; any added must be doubled ({{ }}).
_DDL = f"""\
CREATE TABLE IF NOT EXISTS schema_version (
    version INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS tracks (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    title            TEXT    NOT NULL DEFAULT '',
    artist           TEXT    NOT NULL DEFAULT '',
    album_artist     TEXT    NOT NULL DEFAULT '',
    album            TEXT    NOT NULL DEFAULT '',
    release_date     TEXT    NOT NULL DEFAULT '',
    track_number     INTEGER NOT NULL DEFAULT 0,
    disc_number      INTEGER NOT NULL DEFAULT 1,
    mb_release_id    TEXT    NOT NULL DEFAULT '',
    mb_recording_id  TEXT    NOT NULL DEFAULT '',
    date_added       REAL,    -- file birthtime/ctime at first scan (Unix timestamp)
    genre                TEXT    NOT NULL DEFAULT '',
    label                TEXT    NOT NULL DEFAULT '',
    album_id             INTEGER REFERENCES albums(id),
    -- KAMP-539: per-source columns (ext/embedded_art/file_mtime/source/stream_url/
    -- stream_url_expires_at/is_available/duration) live in track_sources, and the
    -- mutable stats (favorite/play_count/last_played) live in track_stats. Reads go
    -- through the tracks_with_stats view, which derives them.
    -- KAMP-552: file_path and sale_item_id are dropped. Identity is track_sources.uri
    -- (the file path / bandcamp:// uri) and provenance is track_sources.provider_item_id;
    -- the tracks_with_stats view re-derives file_path/sale_item_id from the preferred
    -- source so _row_to_track and SELECT * consumers are unchanged. The v50->v51
    -- migration rebuilds this table FK-aware to drop the two columns + their index.
    -- User-set display overrides for streaming tracks (KAMP-467).
    -- NULL means "use the canonical value from Bandcamp".
    display_title        TEXT,
    display_album        TEXT,
    display_album_artist TEXT,
    display_artist       TEXT,
    {_DETAIL_COLUMNS_DDL}
);

-- Canonical-track model, expand phase (KAMP-535, epic KAMP-533). A track's
-- identity (tracks) is being split from the per-delivery sources that provide
-- its bytes (track_sources) and its mutable listener stats (track_stats), so the
-- streaming and downloaded copies of one track stop diverging (KAMP-532). These
-- two child tables are created EMPTY here; nothing reads or writes them yet.
-- KAMP-536 populates them (collapsing sibling rows) and switches reads over;
-- KAMP-539 drops the now-duplicated columns from tracks. Both tables reference
-- tracks(id) — no FK points back the other way — so existing INSERT/DELETE paths
-- on tracks are unaffected while these stay empty. See
-- docs/design/KAMP-533-canonical-track-identity.md §2.
--
-- track_sources: one row per way-to-get-the-bytes. Two orthogonal axes replace
-- the old tracks.source enum — kind (how bytes arrive) and provider (which
-- catalog/adapter). provider_item_id generalizes sale_item_id with NO hard FK
-- (adapter-validated). Only uri is UNIQUE: .mp3+.flac of one track and the same
-- track streamable from two providers are legitimate plural sources.
CREATE TABLE IF NOT EXISTS track_sources (
    id                    INTEGER PRIMARY KEY AUTOINCREMENT,
    track_id              INTEGER NOT NULL REFERENCES tracks(id) ON DELETE CASCADE,
    kind                  TEXT    NOT NULL CHECK (kind IN ('file', 'stream')),
    provider              TEXT    NOT NULL DEFAULT '',
    provider_item_id      TEXT,
    uri                   TEXT    NOT NULL UNIQUE,
    ext                   TEXT    NOT NULL DEFAULT '',
    duration              REAL    NOT NULL DEFAULT 0,
    embedded_art          INTEGER NOT NULL DEFAULT 0,
    file_mtime            REAL,
    is_available          INTEGER NOT NULL DEFAULT 1,
    stream_url            TEXT,
    stream_url_expires_at REAL,
    -- KAMP-814: a free-download track is never capped by a streaming limit.
    free_download         INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS track_sources_track_idx    ON track_sources(track_id);
CREATE INDEX IF NOT EXISTS track_sources_provider_idx ON track_sources(provider, provider_item_id);

-- track_stats: mutable listener state, separated so identity stays immutable and
-- multi-client (single-listener endpoint fanout) writes have one home. No
-- profile_id — stats are one row per track. updated_at is a last-writer-wins
-- timestamp for concurrent edits from multiple devices.
CREATE TABLE IF NOT EXISTS track_stats (
    track_id    INTEGER PRIMARY KEY REFERENCES tracks(id) ON DELETE CASCADE,
    favorite    INTEGER NOT NULL DEFAULT 0,
    play_count  INTEGER NOT NULL DEFAULT 0,
    last_played REAL,
    updated_at  REAL
);

-- Normalized multi-value genre (KAMP-586). genres holds the distinct genre
-- vocabulary; track_genres is the many-to-many link. tracks.genre/albums.genre
-- remain "; "-joined denormalized DISPLAY strings derived from these — never
-- parsed back for lookup (KAMP-554). Unlike artists (KAMP-545), genres is a
-- brand-new table with no possible pre-existing case-variant rows, so the
-- NOCASE-unique constraint is safe inline in the CREATE on every DB.
CREATE TABLE IF NOT EXISTS genres (
    id   INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL,
    UNIQUE (name COLLATE NOCASE)
);
CREATE TABLE IF NOT EXISTS track_genres (
    track_id INTEGER NOT NULL REFERENCES tracks(id) ON DELETE CASCADE,
    genre_id INTEGER NOT NULL REFERENCES genres(id) ON DELETE CASCADE,
    PRIMARY KEY (track_id, genre_id)
);
CREATE INDEX IF NOT EXISTS idx_track_genres_genre ON track_genres(genre_id);

-- Genre merges (KAMP-607). A source genre folds into a target: every inbound
-- genre is routed source -> target at the _set_track_genres chokepoint. source
-- is unique (a genre merges into at most one target); no chains are allowed (a
-- target can't be a source), enforced in application code.
--   source is a free-text NAME, not an FK: the merged-away genre's vocab row is
--     deleted, and source is matched against inbound tag strings that may not be
--     in the genres table.
--   target_id is an FK to genres.id: the surviving genre is real and editable, so
--     the merge follows a rename of the target automatically and ON DELETE CASCADE
--     dissolves the merge if the target genre is removed.
CREATE TABLE IF NOT EXISTS genre_merges (
    source    TEXT NOT NULL,
    target_id INTEGER NOT NULL REFERENCES genres(id) ON DELETE CASCADE,
    UNIQUE (source COLLATE NOCASE)
);

-- User additions to the genre allow list (KAMP-610). The shipped allow list is
-- data/genres.txt (daemon-side); these extras are merged on top at load. Purely
-- additive and empty on a fresh DB, so it lives in _DDL only (created on every
-- open via CREATE IF NOT EXISTS) with no data migration or version bump.
CREATE TABLE IF NOT EXISTS genre_allowlist_extras (
    name TEXT NOT NULL,
    UNIQUE (name COLLATE NOCASE)
);

-- First-class album entity (KAMP-418). Replaces the GROUP BY (album_artist, album)
-- derived-aggregate pattern. COLLATE NOCASE on the UNIQUE constraint prevents
-- case-variant duplicates (e.g. "CASTLEBEAT" vs "Castlebeat") from coexisting.
-- favorite is stored here directly; album_favorites table is dropped in v24.
CREATE TABLE IF NOT EXISTS artists (
    id        INTEGER PRIMARY KEY,
    name      TEXT NOT NULL UNIQUE,
    play_time REAL NOT NULL DEFAULT 0
);
-- NOTE (KAMP-545): the case-insensitive uniqueness index on artists.name is NOT
-- created here. _DDL runs at the top of every _migrate() — including on an
-- existing forked DB before the v50 heal — where a UNIQUE(name COLLATE NOCASE)
-- would fail on the duplicate rows and abort startup. It is created instead by
-- _create_artist_name_nocase_index(): immediately for brand-new DBs and after the
-- heal for upgrades (mirrors _create_sale_item_id_unique_index / KAMP-523).

CREATE TABLE IF NOT EXISTS albums (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    album_artist   TEXT    NOT NULL DEFAULT '' COLLATE NOCASE,
    album          TEXT    NOT NULL DEFAULT '' COLLATE NOCASE,
    release_date   TEXT    NOT NULL DEFAULT '',
    embedded_art   INTEGER NOT NULL DEFAULT 0,
    mb_release_id  TEXT    NOT NULL DEFAULT '',
    genre          TEXT    NOT NULL DEFAULT '',
    label          TEXT    NOT NULL DEFAULT '',
    source         TEXT    NOT NULL DEFAULT 'local',
    sale_item_id   TEXT    REFERENCES bandcamp_collection(sale_item_id),
    favorite       INTEGER NOT NULL DEFAULT 0,
    date_added     REAL,
    -- last_track_added_at: detection-time when the album most recently GAINED a
    -- track (KAMP-544). Unlike date_added (MIN across tracks) this moves forward
    -- when a pre-order gains a newly-released track, so the album re-surfaces at
    -- the top of the "date added" sort. Written only by the migration backfill
    -- and Syncer's bump_album_new_content — never recomputed from tracks, so a
    -- future aggregate rebuild can't clobber a bump. Reads COALESCE to date_added.
    last_track_added_at REAL,
    last_played_at REAL,
    play_count_avg REAL    NOT NULL DEFAULT 0,
    art_version    REAL,
    artist_id      INTEGER REFERENCES artists(id),
    -- User-set display overrides for streaming albums (KAMP-467).
    -- NULL means "use the canonical value from Bandcamp".
    display_album        TEXT,
    display_album_artist TEXT,
    -- KAMP-591: when the library-wide genre backfill last enriched this album.
    -- NULL means pending; the resumable worker skips already-marked albums so a
    -- crash/cancel resumes instead of restarting the multi-hour run.
    genres_enriched_at   REAL,
    UNIQUE (album_artist, album)
);

-- FTS5 virtual table for full-text search across track metadata.
-- Indexed fields: title, artist, album_artist, album, genre (KAMP-601).
-- rowid maps to tracks.id so we can JOIN back for full track data.
{_TRACKS_FTS_CREATE}

CREATE TABLE IF NOT EXISTS player_state (
    id         INTEGER PRIMARY KEY CHECK (id = 1),  -- single-row table
    track_path TEXT    NOT NULL,
    position   REAL    NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS queue_state (
    id         INTEGER PRIMARY KEY CHECK (id = 1),  -- single-row table
    tracks     TEXT    NOT NULL,                    -- JSON array of file paths in original load order
    order_json TEXT    NOT NULL DEFAULT '',          -- JSON array of indices (playback permutation)
    pos        INTEGER NOT NULL DEFAULT -1,
    shuffle    INTEGER NOT NULL DEFAULT 0,
    repeat     TEXT    NOT NULL DEFAULT 'off'
);

-- Append-only audit trail for all library.write mutations issued by extensions.
-- track_mbid is the MusicBrainz recording ID of the affected track.
-- old_value / new_value are JSON-encoded field dicts so arbitrary mutation
-- payloads can be captured without schema changes.
CREATE TABLE IF NOT EXISTS extension_audit_log (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    extension_id TEXT    NOT NULL,
    track_mbid   TEXT    NOT NULL DEFAULT '',
    operation    TEXT    NOT NULL,
    old_value    TEXT    NOT NULL DEFAULT '',
    new_value    TEXT    NOT NULL DEFAULT '',
    timestamp    REAL    NOT NULL
);

-- Per-service session storage (Bandcamp, Last.fm, future integrations).
-- session_json is NULL when credentials are stored in the OS keychain (keyring).
CREATE TABLE IF NOT EXISTS sessions (
    service      TEXT NOT NULL PRIMARY KEY,
    session_json TEXT,
    updated_at   REAL NOT NULL
);

-- Application settings (replaces config.toml; see TASK-132).
-- All 13 active config keys are stored here as TEXT; type coercion happens in Python.
CREATE TABLE IF NOT EXISTS settings (
    key   TEXT NOT NULL PRIMARY KEY,
    value TEXT NOT NULL
);

-- Deferred tag/rename operations queued while the target track is playing (KAMP-309).
-- UNIQUE(track_id) enforces at-most-one pending op per track; a second edit while
-- the first is still queued replaces the row via INSERT OR REPLACE so only the
-- newest user intent survives to drain.
CREATE TABLE IF NOT EXISTS deferred_ops (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    op_type      TEXT    NOT NULL,          -- 'track_retag' | 'album_retag'
    track_id     INTEGER NOT NULL UNIQUE,
    payload_json TEXT    NOT NULL,          -- pre-computed paths + new tag values
    created_at   REAL    NOT NULL,
    attempts     INTEGER NOT NULL DEFAULT 0,
    last_error   TEXT
);

-- Enforce append-only invariant at the DB level so no code path can silently
-- erase the audit trail.
CREATE TRIGGER IF NOT EXISTS _audit_log_no_delete
BEFORE DELETE ON extension_audit_log
BEGIN
    SELECT RAISE(ABORT, 'extension_audit_log is append-only: DELETE is not permitted');
END;

CREATE TRIGGER IF NOT EXISTS _audit_log_no_update
BEFORE UPDATE ON extension_audit_log
BEGIN
    SELECT RAISE(ABORT, 'extension_audit_log is append-only: UPDATE is not permitted');
END;

-- Bandcamp collection ownership state (replaces bandcamp_state.json from KAMP-381).
-- mode: 'local' = downloaded/owned locally, 'remote' = stream-only,
--       'preorder' = purchased but not yet available, 'ignored' = excluded from sync.
-- tralbum_id and album_url are populated by the streaming URL resolver (KAMP-382);
-- migration rows start with '' and are backfilled on next sync.
CREATE TABLE IF NOT EXISTS bandcamp_collection (
    sale_item_id          TEXT NOT NULL PRIMARY KEY,
    item_type             TEXT NOT NULL DEFAULT 'p',
    band_name             TEXT NOT NULL DEFAULT '',
    item_title            TEXT NOT NULL DEFAULT '',
    tralbum_id            TEXT NOT NULL DEFAULT '',
    album_url             TEXT NOT NULL DEFAULT '',
    mode                  TEXT NOT NULL DEFAULT 'local',
    synced_at             REAL,
    added_at              REAL NOT NULL DEFAULT 0,
    num_streamable_tracks INTEGER NOT NULL DEFAULT 0,
    -- KAMP-588: JSON array of the album's Bandcamp tags, cached at sync time so a
    -- later download can stamp them into the files (and KAMP-591 has a fast path).
    keywords              TEXT,
    -- KAMP-738: the collection API's item_art_id, stored so artwork can be fetched
    -- straight from the art CDN. Without it the art paths fall back to scraping the
    -- album page for an art_id, which is impossible for a private release whose page
    -- 404s -- making its artwork survive only as long as the on-disk cache.
    art_id                INTEGER,
    -- KAMP-738: when the album page last refused us. A private release 404s for the
    -- fan who owns it, and a trackless album always looks "new", so the stream sync
    -- would re-fetch and re-fail every single sync, forever, against the endpoint
    -- family CLAUDE.md names as the scarce resource. Timestamped rather than a flag
    -- so a release that later becomes public is retried instead of written off.
    page_unfetchable_at   REAL
);

-- The Bandcamp wishlist, walked in the background and read for crate exclusion
-- (KAMP-666). Rows rather than the hour-long in-memory id set KAMP-652 used, so
-- exclusion works from the first crate after a restart instead of waiting out a
-- ~37s nine-page walk.
--
-- Keyed on (tralbum_id, tralbum_type): a wishlist holds individual tracks as
-- well as albums (11 of 825 on the measured account) and the numeric ids share
-- a space, so a track and an album must be distinct rows. Reads filter to
-- albums — see wishlist_album_ids() for why that matters.
--
-- walked_at is nullable ON PURPOSE, unlike bandcamp_collection.added_at: a row
-- the user wishlisted mid-walk has never been seen by a walk, and the prune
-- predicate distinguishes that from a stale row. NOT NULL DEFAULT 0 would make
-- it look infinitely stale and delete it.
--
-- Deliberately does NOT store a stream_url. Bandcamp's signed mp3-128 URLs
-- expire in about a day (KAMP-644), so a stored one is a silent playback
-- failure waiting to happen; PreviewStream's docstring is explicit that "never
-- persisted" means never written to the database. Volatile fields (price,
-- is_purchasable, merch_sold_out) are left out for the same class of reason:
-- read within the hour they are fine, read by a feature six weeks later they
-- are actively misleading.
CREATE TABLE IF NOT EXISTS bandcamp_wishlist (
    tralbum_id   TEXT NOT NULL,
    tralbum_type TEXT NOT NULL DEFAULT 'a',
    band_name    TEXT NOT NULL DEFAULT '',
    item_title   TEXT NOT NULL DEFAULT '',
    item_url     TEXT NOT NULL DEFAULT '',
    item_art_id  TEXT NOT NULL DEFAULT '',
    band_id      TEXT NOT NULL DEFAULT '',
    added        TEXT NOT NULL DEFAULT '',
    walked_at    REAL,
    -- KAMP-814: Bandcamp's streaming limit for the release, from its album
    -- page: NULL unknown, 0 limits off, n complete plays before it's capped.
    play_cap     INTEGER,
    PRIMARY KEY (tralbum_id, tralbum_type)
);

-- Serialized album download queue (KAMP-408; extended into a platform-neutral
-- state machine by KAMP-564). Identity is (provider, provider_item_id) — the same
-- generalization track_sources uses — so downloads are not tied to Bandcamp even
-- though it is the only provider today (provider defaults to 'bandcamp';
-- provider_item_id is the old sale_item_id). UNIQUE(provider, provider_item_id)
-- prevents double-enqueue; INSERT OR IGNORE is idempotent. queued_at is a Unix
-- timestamp used for FIFO replay order on restart.
--
-- KAMP-564 state machine: status is one of 'queued' | 'downloading' | 'failed'.
-- A completed download is DELETEd (there is no 'done' row state), matching the
-- Downloads-view sections (Now Downloading / Queued / Failed). position orders
-- items within the queued section and is reorderable. size_bytes is nullable per
-- the KAMP-563 spike (exact Content-Length at download time, or an approximate
-- pre-download estimate when size_is_estimate=1). album_name/album_artist/
-- artwork_ref are a denormalized snapshot for the card so it renders without a
-- join to the provider's collection table.
CREATE TABLE IF NOT EXISTS download_queue (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    provider         TEXT    NOT NULL DEFAULT 'bandcamp',
    provider_item_id TEXT    NOT NULL,
    queued_at        REAL    NOT NULL DEFAULT (unixepoch()),
    status           TEXT    NOT NULL DEFAULT 'queued',
    position         INTEGER NOT NULL DEFAULT 0,
    size_bytes       INTEGER,
    size_is_estimate INTEGER NOT NULL DEFAULT 1,
    error_text       TEXT,
    album_name       TEXT,
    album_artist     TEXT,
    artwork_ref      TEXT,
    -- redownload_url (KAMP-575): the Bandcamp download *page* link, captured from
    -- the collection item at enqueue time. Reused on download and size-estimation
    -- so those paths need not re-fetch the whole collection per item (the source of
    -- the 429 storm). Long-lived; the ephemeral CDN URL is resolved fresh per call.
    -- NULL when the enqueuer didn't have it (e.g. the REST single-download path).
    redownload_url   TEXT,
    UNIQUE (provider, provider_item_id)
);

-- Download → pipeline provenance handoff (KAMP-523). When the Bandcamp
-- downloader drops an artifact (album ZIP or bare single) in the watch folder,
-- it records the artifact path -> sale_item_id here. The ingest pipeline runs
-- in a spawn subprocess that only receives (path, config); it looks this row up
-- to (a) write the metadata we already own instead of re-deriving it via
-- MusicBrainz and (b) stamp a durable provenance tag so the scan re-attaches the
-- files to their streaming origin by identity, not by fragile tag matching.
-- UNIQUE(artifact_path) makes a re-download idempotent. The row is deleted when
-- the pipeline finishes (success or quarantine); a startup sweep clears rows
-- whose artifact no longer exists (crash/restart mid-flight).
CREATE TABLE IF NOT EXISTS pending_ingest (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    artifact_path TEXT    NOT NULL UNIQUE,
    sale_item_id  TEXT    NOT NULL,
    tralbum_id    TEXT    NOT NULL DEFAULT '',
    created_at    REAL    NOT NULL
);

-- Where each tag value came from (KAMP-840): one row per (track, field),
-- source one of import | heuristic | mb | user (kamp_core/tag_provenance.py).
-- Keyed by tracks.id, so it survives renames, in-Kamp moves and rescans
-- (track_sources.uri is repointed and the id stays). No value column: the
-- row describes the value in tracks. A missing row means import, which is
-- what a track added by an older build (which ignores this table) reads as.
-- field and source are TEXT, not small codes: the table stays readable in a
-- .bak-* during forensics (KAMP-737), and no code table can drift between
-- builds. Measured on a 50k-track synthetic library: +13 MB and 0.5 s for
-- the dense backfill (8 MB with integer codes), inside the budget. No CHECK
-- on source, so a later source can be added without a table rebuild; the
-- reader treats an unknown source as protected (parse_source).
CREATE TABLE IF NOT EXISTS track_tag_sources (
    track_id INTEGER NOT NULL REFERENCES tracks(id) ON DELETE CASCADE,
    field    TEXT    NOT NULL,
    source   TEXT    NOT NULL,
    PRIMARY KEY (track_id, field)
) WITHOUT ROWID;

-- Tag-source handoff for files Kamp is about to write (KAMP-840). The
-- pipeline and Re-check write files before the scanner gives them a track
-- id (or before the scan that re-reads them), so they leave a row keyed by
-- the file's NFC uri. It is written BEFORE the file write or move: a scan
-- in between must not record import for a value Kamp wrote. The scanner
-- consumes every row of a uri it re-reads, applies a row only to a field
-- whose value changed in that scan, and ignores (and drops) rows older than
-- PENDING_TAG_SOURCE_TTL, so a row that was never used cannot later
-- mislabel an unrelated edit of the same file.
CREATE TABLE IF NOT EXISTS pending_tag_sources (
    uri        TEXT NOT NULL,
    field      TEXT NOT NULL,
    source     TEXT NOT NULL,
    created_at REAL NOT NULL,
    PRIMARY KEY (uri, field)
) WITHOUT ROWID;

-- Review handoff for an album the import flagged or held (KAMP-862). The
-- pipeline writes it before the move, keyed by each member's destination
-- uri, because the tracks have no id until a scan indexes them. The scan
-- that finds every readable member indexed saves the review
-- (apply_pending_reviews) and deletes the row in the same transaction. A
-- row past PENDING_TAG_SOURCE_TTL is saved with the members that resolved,
-- or deleted. attempts counts deterministic failures only (a ValueError
-- from save_review); at three the row is deleted. No schema version: both
-- tables are created on every open, and an older build ignores them.
CREATE TABLE IF NOT EXISTS pending_curation_reviews (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    payload_json TEXT    NOT NULL,
    created_at   REAL    NOT NULL,
    attempts     INTEGER NOT NULL DEFAULT 0,
    last_error   TEXT
);

CREATE TABLE IF NOT EXISTS pending_curation_review_members (
    pending_id INTEGER NOT NULL
               REFERENCES pending_curation_reviews(id) ON DELETE CASCADE,
    uri        TEXT    NOT NULL,
    readable   INTEGER NOT NULL,
    PRIMARY KEY (pending_id, uri)
) WITHOUT ROWID;

-- User-defined playlists (KAMP-441). Local-only; Bandcamp playlist sync is future work.
CREATE TABLE IF NOT EXISTS playlists (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    title          TEXT    NOT NULL,
    favorite       INTEGER NOT NULL DEFAULT 0,
    created_at     REAL    NOT NULL,
    updated_at     REAL    NOT NULL,
    last_played_at REAL
);

-- FTS5 index for playlist name search (KAMP-442). Non-content table; manually synced.
CREATE VIRTUAL TABLE IF NOT EXISTS playlists_fts USING fts5(
    title,
    tokenize = 'unicode61'
);

-- Ordered track membership in a playlist (KAMP-441).
-- position is a dense integer rank (0-based); reorder rewrites all affected rows.
-- ON DELETE CASCADE means deleting a playlist removes all its track rows atomically.
CREATE TABLE IF NOT EXISTS playlist_tracks (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    playlist_id INTEGER NOT NULL REFERENCES playlists(id) ON DELETE CASCADE,
    track_id    INTEGER NOT NULL REFERENCES tracks(id) ON DELETE CASCADE,
    position    INTEGER NOT NULL
);

-- Magic playlist criteria (KAMP-459). A playlist is magic iff it has a row here.
-- criteria_json stores a MagicCriteria JSON blob. evaluated_at is the epoch time of
-- the last evaluation; NULL means the cache is stale and must be rebuilt.
-- cached_track_count stores the result count from the last evaluation (KAMP-464).
CREATE TABLE IF NOT EXISTS magic_playlist_criteria (
    playlist_id         INTEGER PRIMARY KEY REFERENCES playlists(id) ON DELETE CASCADE,
    criteria_json       TEXT NOT NULL,
    evaluated_at        REAL,
    cached_track_count  INTEGER
);

-- Discovery Crate candidates (KAMP-645). Albums the user does NOT own, so nothing
-- here can key off tracks.id / albums.id / bandcamp_collection.sale_item_id. Identity
-- is (provider, provider_item_id) -- the same generalization download_queue and
-- track_sources use -- where provider_item_id is Bandcamp's tralbum_id. KAMP-644
-- verified that id is stable, present for unowned albums, and consistent across every
-- discovery surface (it is merely spelled data-albumid / item_id / "album-<n>"
-- depending on which one you scraped).
--
-- crate_no is the buffered/shown discriminator and the seen-ledger:
--   crate_no IS NULL     -> a buffered candidate; gathered but NEVER shown (KAMP-657)
--   crate_no IS NOT NULL -> shown to the user, in that crate, at that position
-- "Has the user seen this?" is therefore `crate_no IS NOT NULL`, NOT mere row
-- existence. Getting that wrong suppresses candidates forever and fails silently, so
-- no code outside LibraryIndex writes these columns -- go through seen_before() /
-- record_discovery_event(). An item belongs to at most one crate ever, which is why
-- there is no crate join table. There is also no crates table: "crate 7" is just a
-- value here and the current crate is MAX(crate_no); per-crate metadata (built_at, a
-- short-crate flag) would be a cheap additive migration if KAMP-648 wants it.
--
-- state is a derived cache of discovery_events for the UI, so it CAN drift. Exactly
-- one writer -- record_discovery_event() -- appends the event and updates state in the
-- same transaction; never write it directly. Precedence is highest-rank-wins, not
-- last-event-wins: purchased > wishlisted > dismissed > previewed > fresh.
--
-- Highest-rank-wins is no longer the whole story (KAMP-653). 'unwishlisted' RETRACTS
-- an earlier 'wishlisted', so it is the one event that can move state downward, and a
-- rank comparison cannot express that. It recomputes from the ledger instead -- which
-- is what this comment has always claimed state is, so the retraction path makes the
-- claim true rather than bending it. The append-only kinds keep the cheap rank
-- comparison; only a retraction pays for a re-read.
--
-- purchased_sale_item_id is ON DELETE SET NULL deliberately. clear_bandcamp_collection()
-- nulls child FKs before deleting the ledger because foreign_keys=ON turns a dangling
-- child into an IntegrityError -- the crash KAMP-528 fixed. A new child it does not
-- know about would reintroduce it the moment a crate pick is purchased. Nulling is
-- also semantically right: the 'purchased' event remains the ground truth.
CREATE TABLE IF NOT EXISTS discovery_items (
    id                     INTEGER PRIMARY KEY AUTOINCREMENT,
    provider               TEXT    NOT NULL DEFAULT 'bandcamp',
    provider_item_id       TEXT    NOT NULL,
    item_url               TEXT    NOT NULL DEFAULT '',
    artist                 TEXT    NOT NULL DEFAULT '',
    title                  TEXT    NOT NULL DEFAULT '',
    art_url                TEXT,
    label                  TEXT    NOT NULL DEFAULT '',
    release_date           TEXT    NOT NULL DEFAULT '',
    criterion              TEXT    NOT NULL DEFAULT '',
    why                    TEXT    NOT NULL DEFAULT '',
    seed_json              TEXT    NOT NULL DEFAULT '{{}}',
    crate_no               INTEGER,
    position               INTEGER,
    state                  TEXT    NOT NULL DEFAULT 'fresh',
    first_seen_at          REAL    NOT NULL DEFAULT (unixepoch()),
    purchased_sale_item_id TEXT REFERENCES bandcamp_collection(sale_item_id) ON DELETE SET NULL,
    purchased_at           REAL,
    UNIQUE (provider, provider_item_id),
    CHECK ((crate_no IS NULL) = (position IS NULL)),
    CHECK (state IN ('fresh', 'previewed', 'wishlisted', 'dismissed', 'purchased'))
);

-- Two items cannot occupy the same slot in a crate. Partial index so the buffered
-- rows (crate_no NULL) are exempt -- there can be any number of those.
CREATE UNIQUE INDEX IF NOT EXISTS discovery_items_slot_idx
    ON discovery_items(crate_no, position) WHERE crate_no IS NOT NULL;
CREATE INDEX IF NOT EXISTS discovery_items_crate_idx ON discovery_items(crate_no);

-- Append-only engagement ledger (KAMP-645). Ground truth for the digging-history
-- stats in KAMP-655 and the purchase attribution in KAMP-654; discovery_items.state
-- is only a cache of it.
--
-- ON DELETE RESTRICT, and deliberately NO append-only triggers, unlike
-- extension_audit_log. Two reasons this differs from that precedent: RAISE(ABORT)
-- triggers would make KAMP-657's buffer TTL sweep abort on any item that ever had an
-- event, and ON DELETE CASCADE would silently shrink the purchase stats every time a
-- row was pruned. RESTRICT lets a buffered candidate the user buys independently
-- gain a 'purchased' event and thereby become unsweepable, which is what we want --
-- the attribution outlives the candidate.
--
-- Being buffered and being event-free are NOT the same set, and the sweep must not
-- assume they are: attribute_purchases records that event ignoring crate_no on
-- purpose, so buffered rows with events exist. RESTRICT is the backstop, not the
-- filter -- a DELETE that leans on it raises IntegrityError, and because SQLite
-- rolls the whole statement back, ONE purchased buffered row would kill the sweep
-- for good (it never ages out). sweep_discovery_buffer therefore excludes
-- event-bearing rows in its WHERE clause.
--
-- provider/provider_item_id are denormalized so aggregate stats stay answerable
-- without joining a row that may since have been pruned.
CREATE TABLE IF NOT EXISTS discovery_events (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    item_id          INTEGER NOT NULL REFERENCES discovery_items(id) ON DELETE RESTRICT,
    provider         TEXT    NOT NULL DEFAULT 'bandcamp',
    provider_item_id TEXT    NOT NULL DEFAULT '',
    kind             TEXT    NOT NULL,
    at               REAL    NOT NULL DEFAULT (unixepoch()),
    detail           TEXT,
    CHECK (kind IN ('shown', 'previewed', 'wishlisted', 'url_copied',
                    'dismissed', 'purchased', 'unwishlisted'))
);
CREATE INDEX IF NOT EXISTS discovery_events_item_idx ON discovery_events(item_id);
CREATE INDEX IF NOT EXISTS discovery_events_kind_at_idx ON discovery_events(kind, at);
"""

# Characters that have special meaning in FTS5 MATCH expressions.
_FTS_SPECIAL = re.compile(r'["*^()]')


def _get_mtime(path: Path) -> float | None:
    """Return st_mtime for *path*, or None on OS error."""
    try:
        return path.stat().st_mtime
    except OSError:
        return None


_COVER_FILENAMES = ("cover.jpg", "cover.png")


def _has_cover_file(directory: Path) -> bool:
    """Return True if *directory* contains a cover.jpg or cover.png."""
    return any((directory / name).is_file() for name in _COVER_FILENAMES)


def _get_date_added(path: Path) -> float | None:
    """Return the best available creation timestamp for *path*.

    Prefers st_birthtime (macOS/BSD) over st_ctime (Linux inode-change time),
    which is a closer approximation to "when the file first appeared".
    Returns None on any OS error (e.g. file missing during concurrent scan).
    """
    try:
        st = path.stat()
        birthtime: float | None = getattr(st, "st_birthtime", None)
        return birthtime if birthtime is not None else st.st_ctime
    except OSError:
        return None


# Mapping from public sort key → SQL ORDER BY clause used in albums().
# Keys are validated against this dict so no user input reaches the query.
# {dir} is replaced with ASC or DESC at query time via albums(sort_dir=...).
# Only the primary sort field carries the direction; the album_artist tiebreaker
# is always ASC so results are deterministic regardless of chosen direction.
_SORT_CLAUSES: dict[str, str] = {
    "album_artist": "album_artist COLLATE NOCASE {dir}, album COLLATE NOCASE",
    "album": "sort_album COLLATE NOCASE {dir}, album_artist COLLATE NOCASE",
    # These reference the sort_date_added / sort_last_played / sort_play_count_avg
    # columns produced by the UNION ALL query in albums().
    "date_added": "sort_date_added {dir}, album_artist COLLATE NOCASE",
    "last_played": "sort_last_played {dir}, album_artist COLLATE NOCASE",
    "most_played": "sort_play_count_avg {dir}, album_artist COLLATE NOCASE",
    # sort_release_date is NULLIF(release_date,'') aliased in the UNION ALL branches so
    # empty strings sort last regardless of direction (NULLS LAST convention).
    "release_date": "sort_release_date {dir} NULLS LAST, album_artist COLLATE NOCASE",
}

# Natural default direction per sort key — used when sort_dir is not provided.
# Text sorts default to ascending (A→Z); date/play sorts to descending
# (newest/most first), preserving the historical behaviour.
_DEFAULT_SORT_DIR: dict[str, str] = {
    "album_artist": "ASC",
    "album": "ASC",
    "date_added": "DESC",
    "last_played": "DESC",
    "most_played": "DESC",
    "release_date": "DESC",
}

# top_albums() metric -> (albums-table column, presence filter) whitelist
# (KAMP-615). The home "Top Albums" / "Last Played" modules need only the top-N
# named albums by a metric that's already denormalized on the albums table, so
# they rank off it directly instead of aggregating the whole library. Values are
# a fixed whitelist — never interpolate caller input into the SQL.
_TOP_ALBUM_METRICS: dict[str, tuple[str, str]] = {
    "most_played": ("play_count_avg", "play_count_avg > 0"),
    "last_played": ("last_played_at", "last_played_at IS NOT NULL"),
}


def _make_fts_query(q: str) -> str:
    """Convert a plain user query into an FTS5 MATCH expression.

    Each whitespace-delimited token is stripped of FTS5 syntax characters and
    given a trailing ``*`` for prefix matching, then joined with implicit AND.
    Returns an empty string when the query contains no usable tokens.
    """
    tokens = [_FTS_SPECIAL.sub("", t) for t in q.split()]
    tokens = [t for t in tokens if t]
    if not tokens:
        return ""
    return " ".join(f"{t}*" for t in tokens)


@dataclass
class Track:
    file_path: Path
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
    genre: str = field(default="")
    # Multi-value genres (KAMP-586). Write-path field: the readers populate it
    # from the file's native multi-value tag, and upsert_many/apply_genres write
    # it to the normalized track_genres table. `genre` stays the "; "-joined
    # denormalized display string. compare=False so existing Track-equality
    # tests are undisturbed.
    genres: list[str] = field(default_factory=list, compare=False)
    label: str = field(default="")
    id: int = field(default=0, compare=False)
    # KAMP-634: canonical album FK (albums.id). Identity lookups should key on this,
    # never the mutable album/album_artist tag. 0 when unknown (missing-album tracks,
    # synthetic rows). compare=False: identity is `id`, not this denormalized FK.
    album_id: int = field(default=0, compare=False)
    date_added: float | None = field(default=None, compare=False)
    last_played: float | None = field(default=None, compare=False)
    favorite: bool = field(default=False, compare=False)
    play_count: int = field(default=0, compare=False)
    file_mtime: float | None = field(default=None, compare=False)
    source: str = field(default="local", compare=False)
    stream_url: str | None = field(default=None, compare=False)
    stream_url_expires_at: float | None = field(default=None, compare=False)
    # False for pre-order tracks whose CDN file has not yet been released.
    is_available: bool = field(default=True, compare=False)
    duration: float = field(default=0.0, compare=False)
    # Runtime flag; not persisted to DB. False for stub tracks created during
    # queue restore when the DB row is missing (e.g. after a DB wipe).
    reachable: bool = field(default=True, compare=False)
    # Bandcamp provenance stamp read from the file's KAMP_SALE_ITEM_ID tag
    # (KAMP-523). Runtime-only: it is NOT stored on the tracks table — it is
    # consumed by upsert_many to link the file to its album by identity, and the
    # link persists via album_id, so a later re-scan re-reads it from the file.
    sale_item_id: str = field(default="", compare=False)
    # KAMP-850: the detail fields (tag_provenance.DETAIL_FIELDS). 0 is an
    # unknown total. Artist ids, composers, ISRCs and catalog numbers are
    # "; "-joined when the file has several (detail_tags).
    track_total: int = 0
    disc_total: int = 0
    compilation: bool = False
    original_date: str = ""
    mb_release_group_id: str = ""
    mb_artist_ids: str = ""
    composer: str = ""
    sort_artist: str = ""
    sort_album_artist: str = ""
    sort_album: str = ""
    sort_title: str = ""
    isrc: str = ""
    catalog_number: str = ""

    @property
    def is_remote(self) -> bool:
        return self.source != "local"

    @property
    def playback_uri(self) -> str:
        """URL or file-path string to pass to mpv for playback."""
        return self.stream_url or str(self.file_path)


@dataclass
class AlbumInfo:
    album_artist: str
    album: str
    release_date: str
    track_count: int
    has_art: bool = False
    # True when the track has no album tag; album field holds the track title
    # as a display name, and file_path uniquely identifies this virtual album.
    missing_album: bool = False
    file_path: str = ""
    # MAX(file_mtime) across the album's local tracks — cache-busting key for image URLs.
    art_version: float | None = None
    # MIN(date_added) across the album's tracks — for recency filtering.
    added_at: float | None = None
    # MAX(last_played) across the album's tracks — for the Last Played module.
    last_played_at: float | None = None
    # SUM(play_count) / COUNT(*) across tracks — for the Top Albums module.
    play_count_avg: float = 0.0
    # True when the user has favorited this album (KAMP-293/KAMP-418).
    # Stored directly on the albums row since KAMP-418; previously in album_favorites.
    favorite: bool = False
    # True when any track in this album is individually favorited (KAMP-294).
    has_favorite_track: bool = False
    # 'local' when all tracks are local, the service name (e.g. 'bandcamp') when
    # all tracks share one remote source, or 'mixed' when both are present.
    source: str = "local"
    # True when any track in this album has source != 'local'.
    has_remote_tracks: bool = False
    # True when this album has a sale_item_id link to bandcamp_collection.
    in_bandcamp_collection: bool = False
    # Bandcamp sale_item_id — stored on the albums row since KAMP-418.
    sale_item_id: str | None = None
    # True when the album is a Bandcamp pre-order (some tracks not yet released).
    is_preorder: bool = False
    # Number of streamable tracks Bandcamp reports for this purchase (KAMP-527).
    # 0 means no streamable version exists — "Remove download" would strand the
    # album, so the UI hides that action. Snapshot; the server re-verifies.
    num_streamable_tracks: int = 0
    # Bandcamp album page URL — non-empty for streaming/downloaded Bandcamp albums.
    album_url: str = ""
    # Stable integer PK of the albums row; 0 for missing-album virtual entries.
    album_id: int = field(default=0, compare=False)
    # For a missing-album virtual entry (missing_album=True), the canonical id of
    # its single track — the stable key the API/UI should use instead of file_path
    # (KAMP-537). None for real albums.
    missing_track_id: int | None = field(default=None, compare=False)
    # User-set display overrides for streaming albums (KAMP-467). None means
    # no override; the canonical album/album_artist is the authoritative value.
    display_album: str | None = None
    display_album_artist: str | None = None
    # DISTINCT union of the album's track genres (KAMP-550), built from the
    # normalized track_genres tables — canonical names, sorted NOCASE. Backs the
    # library genre filter; the client matches on membership without re-parsing
    # the denormalized "; " display string.
    genres: list[str] = field(default_factory=list, compare=False)

    # Allow dict-style access so callers can use a["album_artist"] etc.
    def __getitem__(self, key: str) -> Any:
        return getattr(self, key)


@dataclass
class ScanResult:
    added: int
    removed: int
    unchanged: int
    updated: int = 0
    new_tracks: list[Track] = field(default_factory=list)


@dataclass
class ArtistInfo:
    """Aggregated info for a single artist, returned by top_artists()."""

    name: str
    play_time: float  # total elapsed playback seconds
    top_album: str | None  # album with highest play_count_avg for thumbnail


@dataclass(frozen=True)
class SeedAlbum:
    """An owned album that discovery can fetch from (KAMP-647).

    Carries the Bandcamp page URL, not just the display identity: a seed without
    a fetchable URL is useless to a discovery criterion, and album titles are the
    mutable tag rather than an address.
    """

    album_id: int
    album_artist: str
    album: str
    album_url: str
    tralbum_id: str = ""
    #: When the album was last started, or None if it never has been (KAMP-658).
    #: Lets a criterion tell "you have not put this on in months" apart from
    #: "you have never put this on", which are different clerk lines. Same
    #: caveat as recently_played_albums: written at track START.
    last_played_at: float | None = None


@dataclass(frozen=True)
class SeedArtist:
    """An owned artist with a fetchable Bandcamp page (KAMP-647).

    ``artist_page`` is derived from an owned album's URL because
    ``bandcamp_collection`` stores no band URL of its own.
    """

    name: str
    artist_page: str
    owned_count: int = 0
    #: Accumulated playback seconds from ``artists.play_time`` (KAMP-658). Zero
    #: for accessors that do not rank by it, so a criterion must not read this as
    #: "never played" without knowing which accessor built the row.
    play_time: float = 0.0


def _artist_page_from_album_url(album_url: str) -> str:
    """Derive ``https://<sub>.bandcamp.com/music`` from an album URL, or "".

    Returns "" for Bandcamp Pro custom domains: there is no ``*.bandcamp.com``
    subdomain to build from, and those hosts are outside the Electron relay's
    allowlist, so a packaged build could not fetch them anyway (~1% of a real
    collection).
    """
    match = re.match(r"https://([a-z0-9-]+)\.bandcamp\.com/", album_url or "")
    return f"https://{match.group(1)}.bandcamp.com/music" if match else ""


@dataclass
class LibraryStats:
    """Aggregate library and listening statistics, returned by get_stats()."""

    track_count: int
    album_count: int
    artist_count: int
    total_play_seconds: float
    total_track_plays: int
    albums_played: int
    top_artist_name: str | None
    top_artist_seconds: float | None
    top_tracks: "list[Track]"


@dataclass
class DeferredOp:
    """A tag/rename operation queued while the target track was playing (KAMP-309)."""

    id: int
    op_type: str  # 'track_retag' | 'album_retag'
    track_id: int
    payload_json: str
    created_at: float
    attempts: int
    last_error: str | None


@dataclass
class DownloadOverrides:
    """Effective album names + user title edits for a Bandcamp download (KAMP-523).

    ``album_artist`` / ``album`` are the *effective* names to stamp on the
    downloaded files (user display override, else synced canonical, else the
    collection ledger) so a download matches its streaming origin — empty only
    when the item is entirely unknown. ``titles`` / ``artists`` are keyed by
    track_number and hold only the tracks the user actually edited (KAMP-582
    added per-track artist overrides).
    """

    album_artist: str
    album: str
    titles: dict[int, str]
    artists: dict[int, str] = field(default_factory=dict)
    # KAMP-588: the album's cached Bandcamp tags, written into the downloaded
    # files' genre tags at ingest so the local files carry them (the scan then
    # round-trips them to track_genres). Empty when none were cached.
    genres: list[str] = field(default_factory=list)
    # KAMP-759: the album's known release date (usually a full ISO date from the
    # stream sync). Bandcamp's download files carry the year only, so without
    # this the pipeline would keep the year and a later rescan would overwrite
    # the precise date. Empty when no stream row exists.
    release_date: str = ""


@dataclass
class PendingIngest:
    """A download → pipeline provenance handoff row (KAMP-523).

    Maps a watch-folder artifact (album ZIP or bare single) to the Bandcamp
    identity the downloader knew at download time, so the ingest pipeline can
    write known metadata and stamp a provenance tag instead of re-deriving
    identity from tags via MusicBrainz.
    """

    id: int
    artifact_path: str
    sale_item_id: str
    tralbum_id: str
    created_at: float


# A track's effective (preferred) delivery, reconstructed from track_sources
# (KAMP-542). Reproduces post-collapse tracks.source exactly: the preferred
# source is chosen by the same ordering as preferred_source(), and its kind is
# mapped file->'local' / stream->'bandcamp' — the identical mapping
# _sync_tracks_row_to_preferred_source writes to tracks.source. Correlated on the
# outer tracks alias `t`; lets the source classifiers read track_sources so
# KAMP-539 can drop tracks.source. `t.file_path LIKE 'bandcamp://%'` (which the
# album formula used) equals "this effective source is a stream", i.e.
# `<eff> <> 'local'`.
def _eff_source(alias: str = "t") -> str:
    """SQL for a track's effective (preferred) source, 'local' or 'bandcamp'.

    Reconstructed from track_sources — the preferred delivery chosen by the same
    ordering as preferred_source(), kind mapped file->'local'/stream->'bandcamp',
    the identical value _sync_tracks_row_to_preferred_source writes to
    tracks.source. Correlated on ``<alias>.id`` so it can replace a ``source``
    read on any tracks alias (tracks.source was dropped in KAMP-539). COALESCEs to
    the ``'local'`` default for a sourceless row (a pre-540 row or bare test
    fixture), matching the old tracks.source NOT NULL DEFAULT 'local'.
    Note ``<eff> <> 'local'`` reproduces the legacy ``file_path LIKE 'bandcamp://%'``
    test (file_path is bandcamp:// exactly when the effective source is a stream).
    """
    return (
        "COALESCE("
        "(SELECT CASE WHEN s.kind = 'file' THEN 'local' ELSE 'bandcamp' END"
        f" FROM track_sources s WHERE s.track_id = {alias}.id"
        " ORDER BY s.is_available DESC, (s.kind = 'file') DESC, s.id LIMIT 1)"
        ", 'local')"
    )


_EFFECTIVE_SOURCE_EXPR = _eff_source("t")


def _magic_where(criteria: "MagicCriteria") -> tuple[str, list[Any], str]:
    """A magic playlist's WHERE clause, params and album join, over the view
    aliased ``tracks``.

    The one place the three magic-playlist queries build their filter, so none
    can forget the wishlist exclusion (KAMP-810): a smart playlist is drawn
    from the library, and "source is bandcamp" would otherwise match every
    streamed wishlist track. ``build_query`` itself stays a pure criteria
    translation.
    """
    from kamp_core.criteria import build_query

    fragment, params, needs_album_join = build_query(criteria)
    album_join = (
        "LEFT JOIN albums ON albums.id = tracks.album_id" if needs_album_join else ""
    )
    return f"({fragment}) AND tracks.is_wishlist = 0", params, album_join


def _wishlist_only(alias: str) -> str:
    """SQL true when the track at ``<alias>.id`` is a wishlist track (KAMP-810).

    That is: it has a wishlist source and no other. A track that also has an
    owned source (a purchase landing while it was materialized, KAMP-812) is
    the user's and stays visible. The one definition every "your library"
    reader filters on, and what the view's ``is_wishlist`` column is.
    """
    return (
        "(EXISTS (SELECT 1 FROM track_sources w"
        f" WHERE w.track_id = {alias}.id AND w.provider = '{WISHLIST_PROVIDER}')"
        " AND NOT EXISTS (SELECT 1 FROM track_sources o"
        f" WHERE o.track_id = {alias}.id AND o.provider <> '{WISHLIST_PROVIDER}'))"
    )


# Album `source` badge ('local' / 'bandcamp' / 'mixed'), correlated on the outer
# `albums.id`. Computes each track's effective source once in a derived table,
# then classifies the album by whether its tracks agree on preferred delivery
# kind: 'mixed' when they disagree, else the single kind. This matches
# _PLAYLIST_SOURCE_EXPR (KAMP-546) — the legacy pre-collapse first branch that
# short-circuited a mixed album to 'local' was dropped, since post-collapse
# file_path is the *preferred* uri and that branch fired for exactly the mixed
# case, leaving the 'mixed' arm dead.
# COALESCE to 'bandcamp' for the trackless case (KAMP-738): MIN() over zero rows
# is NULL, and albums.source is NOT NULL, so recomputing the source of an album
# with no tracks raised IntegrityError rather than returning a wrong badge. That
# is reachable from remove_download and from two heal paths, and it became
# reachable in normal use once a 404ing private release started getting a
# trackless stub row. 'bandcamp' is the right default because only a
# Bandcamp-backed album is allowed to be trackless at all — prune_empty_albums
# deletes any other.
_ALBUM_SOURCE_SUBQUERY = (
    "COALESCE((SELECT CASE"
    "   WHEN COUNT(DISTINCT es.eff) > 1 THEN 'mixed'"
    "   ELSE MIN(es.eff) END"
    "  FROM (SELECT " + _EFFECTIVE_SOURCE_EXPR + " AS eff"
    "        FROM tracks t WHERE t.album_id = albums.id) es), 'bandcamp')"
)

# The named-album SELECT projection shared by albums() (its first UNION branch)
# and top_albums() (KAMP-615). Both aggregate the same columns per album over
# `albums a LEFT JOIN tracks_with_stats t ... LEFT JOIN bandcamp_collection bc`
# (GROUP BY a.id); keeping the list in one place means a new AlbumInfo field is
# added once, not at two divergent query sites.
_NAMED_ALBUM_COLUMNS = f"""
                a.id                AS album_id,
                NULL                AS missing_track_id,
                a.album_artist,
                a.album,
                a.release_date,
                a.source            AS album_source,
                a.sale_item_id,
                a.favorite          AS is_favorite,
                -- "date added" sorts on the latest content-arrival time so a
                -- pre-order that gained a track re-surfaces (KAMP-544); falls back
                -- to date_added for albums never bumped.
                COALESCE(a.last_track_added_at, a.date_added) AS sort_date_added,
                a.last_played_at    AS sort_last_played,
                a.play_count_avg    AS sort_play_count_avg,
                NULLIF(a.release_date, '')  AS sort_release_date,
                a.art_version,
                -- has_art: remote-only albums always have CDN art; others use embedded_art.
                CASE WHEN a.source = 'bandcamp' THEN 1 ELSE a.embedded_art END AS has_art,
                0                   AS missing_album,
                ''                  AS file_path,
                -- track_count: for mixed or local albums count only local tracks
                -- so the dedup state (local+remote rows coexisting) shows real files.
                CASE WHEN a.source IN ('mixed', 'local')
                     THEN COUNT(CASE WHEN {_eff_source("t")} = 'local' THEN 1 END)
                     ELSE COUNT(t.id)
                END                 AS track_count,
                MAX(t.favorite)     AS has_favorite_track,
                -- in_bandcamp_collection: True only when mode='local' (user downloaded it).
                CASE WHEN bc.mode = 'local' THEN 1 ELSE 0 END AS in_bc,
                -- is_preorder: True when the album is a Bandcamp pre-order (KAMP-423).
                CASE WHEN bc.mode = 'preorder' THEN 1 ELSE 0 END AS is_preorder,
                -- num_streamable_tracks: 0 => no streamable version (KAMP-527).
                COALESCE(bc.num_streamable_tracks, 0) AS num_streamable_tracks,
                -- album_url: Bandcamp page URL for sharing (KAMP-367).
                COALESCE(bc.album_url, '') AS album_url,
                -- display overrides for streaming albums (KAMP-467).
                a.display_album,
                a.display_album_artist,
                -- effective album title used for sort-by-album ordering.
                COALESCE(a.display_album, a.album) AS sort_album"""

_NAMED_ALBUM_FROM = """
            FROM albums a
            LEFT JOIN tracks_with_stats t ON t.album_id = a.id
            LEFT JOIN bandcamp_collection bc ON bc.sale_item_id = a.sale_item_id"""


def _is_tralbum_id(value: str) -> bool:
    """Return True when *value* is a usable Bandcamp release id (KAMP-682).

    Deliberately a positive match on digits rather than a ``!= ''`` guard. Every
    writer goes through ``str(item.get("tralbum_id", ""))``, and ``.get`` with a
    default only fires when the KEY IS ABSENT — a JSON ``null`` value yields the
    literal string ``'None'`` and a numeric ``0`` yields ``'0'``. A blacklist
    would treat both as real release ids and collapse unrelated albums onto one
    another, which is the most destructive way this check could fail.
    """
    return value.isdigit() and value != "0"


class _ConnHolder:
    """Weakref-able owner of one thread's SQLite connection (KAMP-720).

    sqlite3.Connection does not support weak references, so the thread-local
    slot holds this instead. When a thread dies CPython releases its local
    storage, the holder becomes unreachable, and the weakref.finalize armed in
    LibraryIndex._conn closes the connection the holder owns.

    Do not "simplify" this away by subclassing sqlite3.Connection to make it
    weakref-able: the finalizer needs the connection as an argument in order to
    close it, and finalize holds its arguments strongly — so the referent would
    never be collected and the finalizer would never run.
    """

    __slots__ = ("conn", "__weakref__")

    def __init__(self, conn: sqlite3.Connection) -> None:
        self.conn = conn


def _retire_conn(
    conn: sqlite3.Connection,
    all_conns: list[sqlite3.Connection],
    lock: AbstractContextManager[bool],
) -> None:
    """Deregister and close *conn*, whose owning thread has exited.

    Deliberately a module-level function taking the list and lock directly
    rather than a method: weakref.finalize holds its callback and arguments
    strongly, so a bound method would keep the entire LibraryIndex alive for as
    long as the registering thread — and the main thread never exits. The daemon
    builds and discards short-lived indexes (one just to initialise the DB), so
    that would trade this leak for a different one.
    """
    with lock:
        try:
            all_conns.remove(conn)
        except ValueError:
            # close() already claimed it during shutdown.
            pass
    try:
        conn.close()
    except Exception:
        # A second close is a no-op. Anything else is unactionable here: the
        # thread that owned this connection is already gone. Note that closing
        # with an open write transaction rolls it back silently.
        pass


#: What apply_tag_edits may set: the tag columns, plus the ``genres`` list.
_EDIT_COLUMNS = frozenset(
    {
        "title",
        "artist",
        "album",
        "album_artist",
        "release_date",
        "label",
        "genres",
        "track_number",
        "disc_number",
        "mb_release_id",
        "mb_recording_id",
        *DETAIL_FIELDS,
    }
)
#: The magic-playlist criteria each of them can change.
_MAGIC_FIELDS = {
    "artist": "track.artist",
    "album": "track.album",
    "album_artist": "track.album_artist",
    "release_date": "track.year",
    "genres": "track.genre",
}


class LibraryIndex:
    """Persistent SQLite index of all tracks in the music library."""

    def __init__(self, db_path: Path) -> None:
        db_path.parent.mkdir(parents=True, exist_ok=True)
        self._db_path = db_path
        self._local = threading.local()
        # Track every connection opened across threads so close() can shut them
        # all down cleanly at server shutdown.
        self._all_conns: list[sqlite3.Connection] = []
        # Reentrant because _retire_conn takes this lock from a finalizer, and a
        # finalizer can run at any allocation point — including on a thread that
        # is already inside close(), which holds the lock while closing
        # connections. A plain Lock deadlocks there.
        self._all_conns_lock = threading.RLock()
        # Injected by the server to push magic_playlist.updated WebSocket events
        # when a field referenced by magic criteria changes. Default None so
        # library mutations work without a server context (e.g. in tests).
        self.on_fields_changed: Callable[[set[str]], None] | None = None
        # KAMP-607: genre merge map (source.casefold() -> target). Populated by
        # _load_merge_map() during _migrate; empty here so _set_track_genres is a
        # safe no-op if it runs before the load (e.g. the v56 backfill).
        self._merge_map: dict[str, str] = {}
        # KAMP-841: called after a commit that changed a review's row or
        # status; the server wires it to library.changed. Only this process's
        # changes notify: another process (the pipeline child, the syncer, the
        # CLI) changes statuses without telling the server, which picks them
        # up on its next library.changed (any scan) or its next open's sweep.
        self.on_review_changed: Callable[[], None] | None = None
        # True once the review tables are known to exist. Derived from table
        # presence, never from "my migration ran": a peer process may have
        # created them after this one opened without them.
        self._curation_ready = False
        # KAMP-841: set once _backup_db succeeds in this open, so the v68 step
        # does not take a second backup right after 840's (same-second names).
        self._backed_up_this_open = False
        # Correct permissions on existing installs where the file was created
        # with the default umask (644).
        if db_path.exists():
            db_path.chmod(stat.S_IRUSR | stat.S_IWUSR)
        self._migrate()
        try:
            self._ensure_detail_columns()
        except BaseException:
            self.close()
            raise
        self._rebuild_view_on_open()
        # KAMP-841: catch what changed while no hook ran (an older build, a
        # writer that records nothing). A failure must never make the DB
        # unopenable.
        try:
            self._sweep_review_staleness()
        except Exception:  # pragma: no cover - defensive
            logger.warning("KAMP-841 review sweep failed", exc_info=True)
        # KAMP-812: on every open, not once by version. A fork can come back
        # after a downgrade and re-upgrade. One SELECT when there's nothing to
        # do, which is almost always.
        try:
            self.heal_forked_wishlist_purchases()
        except Exception:  # pragma: no cover - defensive
            # A failed heal must never make the DB unopenable.
            logger.warning("KAMP-812 heal failed", exc_info=True)

    def _make_conn(self) -> sqlite3.Connection:
        """Open a new SQLite connection configured for use in this index."""
        # check_same_thread=False: each connection is only *used* by the thread
        # that created it (enforced by threading.local), but close() is called
        # from the main thread at shutdown and needs to reach all connections.
        # Apply a restrictive umask so SQLite creates library.db (and its WAL/SHM
        # sidecar files) with 600 permissions rather than the default 644.
        old_umask = os.umask(0o077)
        try:
            conn = sqlite3.connect(
                str(self._db_path), check_same_thread=False, timeout=30
            )
        finally:
            os.umask(old_umask)
        conn.row_factory = sqlite3.Row
        # WAL allows concurrent reads from other thread-connections while a
        # write (e.g. library scan) is in progress.
        conn.execute("PRAGMA journal_mode=WAL")
        # Enforce referential integrity so orphaned album_id / sale_item_id
        # FKs are caught at write time rather than silently ignored.
        conn.execute("PRAGMA foreign_keys=ON")
        # Zero deleted content instead of merely unlinking it (KAMP-748).
        #
        # This is not redundant with the default. SQLite defaults to FAST here,
        # which zeroes freed space only within pages it is rewriting anyway; it
        # deliberately skips pages freed *whole* onto the freelist, to avoid the
        # extra I/O. Measured: under FAST, a credential removed by DELETE or by
        # UPDATE..NULL is gone once the WAL is checkpointed, but one removed by
        # DROP TABLE survives -- and the v11->v12 migration below drops a
        # `sessions` table full of plaintext credentials. That is what left
        # credential bytes in freed pages of a real user's library.
        #
        # ON makes the DROP TABLE case clean. Set globally rather than only
        # around the credential paths precisely because the leak came from a
        # migration, not from `clear_session`: a narrowly scoped pragma would
        # not have prevented it, and will not prevent the next one.
        conn.execute("PRAGMA secure_delete=ON")
        # Production leaves SQLite's build default alone (it differs by platform
        # build and this ticket is test infrastructure); only the test-suite
        # override changes it (KAMP-853).
        if _synchronous_override_active():
            conn.execute("PRAGMA synchronous=OFF")
        return conn

    @property
    def _conn(self) -> sqlite3.Connection:
        """Return the SQLite connection for the current thread.

        Python's sqlite3 wrapper shares internal cursor state on a single
        connection object, causing InterfaceError when multiple threads call
        execute() concurrently. One connection per thread eliminates this.

        The connection is retired when the owning thread exits (KAMP-720) — see
        _ConnHolder and _retire_conn. Without that, every thread that touched
        the index left a connection, and its SQLite page cache, alive for the
        life of the process.
        """
        holder: _ConnHolder | None = getattr(self._local, "holder", None)
        if holder is None:
            conn = self._make_conn()
            holder = _ConnHolder(conn)
            # Arm the finalizer before publishing the connection anywhere, so
            # that an exception part-way through this block cannot strand a
            # connection with nothing left to close it.
            finalizer = weakref.finalize(
                holder,
                _retire_conn,
                conn,
                self._all_conns,
                self._all_conns_lock,
            )
            # Shutdown belongs to close(). An armed atexit hook would close
            # connections during interpreter teardown out from under the daemon
            # threads still using them (download worker, genre enrich, watcher).
            # The ignore is a typeshed inaccuracy, not a real violation: the stub
            # declares finalize.atexit as a bare attribute next to
            # __slots__ = (), so mypy reads this as a slots assignment. At
            # runtime atexit is a property with a setter.
            finalizer.atexit = False  # type: ignore[misc]
            with self._all_conns_lock:
                self._all_conns.append(conn)
            self._local.holder = holder
        return holder.conn

    def _migrate(self) -> None:
        """Create schema and run any pending version migrations."""
        self._conn.executescript(_DDL)
        # The collapse heals (v46/v48) call _refresh_album_aggregates,
        # which reads the tracks_with_stats view — so the view MUST exist before
        # any heal runs, not only after _migrate returns. Omitting this made every
        # collapse heal on a pre-KAMP-542 upgrade throw "no such table:
        # tracks_with_stats", roll back, and leave the two-row fork model intact
        # (the version still bumped). track_stats + tracks exist by now (_DDL), so
        # the view builds; it is rebuilt with final columns after _migrate.
        self._rebuild_view_on_open()
        # KAMP-607: load the genre merge map now — genre_merges was just created
        # by _DDL (CREATE IF NOT EXISTS), so it exists on every DB at this point,
        # BEFORE the version if-ladder below. Any current or future backfill-style
        # migration that re-runs _set_track_genres must see the merges, or it would
        # silently retag merged tracks back to their source.
        self._load_merge_map()
        row = self._conn.execute("SELECT version FROM schema_version").fetchone()
        if row is None:
            # Brand-new database — stamp current version and populate FTS.
            self._rebuild_fts()
            # Fresh DBs have no forks, so the identity-uniqueness index is safe
            # to create immediately (migrations, which also create it after the
            # heal, do not run for a brand-new DB).
            self._create_sale_item_id_unique_index()
            # KAMP-552: tracks_sale_item_id_idx is gone (the column it indexed is
            # dropped), so a fresh DB never creates it.
            self._create_artist_name_nocase_index()
            for statement in _CURATION_REVIEW_DDL:
                self._conn.execute(statement)
            self._conn.execute(
                "INSERT INTO schema_version (version) VALUES (?)", (_SCHEMA_VERSION,)
            )
            self._conn.commit()
            self._curation_ready = True
            return

        version = row["version"]
        # In Python 3.12+, sqlite3 no longer implicitly commits an open
        # transaction before DDL statements (ALTER TABLE, CREATE TABLE, etc.).
        # The SELECT above opens an implicit deferred read transaction; commit
        # it now so subsequent ALTER TABLE calls can acquire an exclusive write
        # lock without hitting "database is locked".
        self._conn.commit()
        if version < 2:
            # v1 → v2: FTS table added; backfill from existing tracks.
            self._rebuild_fts()
            self._conn.execute("UPDATE schema_version SET version = 2")
            self._conn.commit()
            version = 2

        if version < 3:
            # v2 → v3: date_added and last_played columns added.
            self._conn.execute("ALTER TABLE tracks ADD COLUMN date_added REAL")
            self._conn.execute("ALTER TABLE tracks ADD COLUMN last_played REAL")
            # Backfill date_added from file system for tracks that still exist.
            rows = self._conn.execute("SELECT id, file_path FROM tracks").fetchall()
            for r in rows:
                ts = _get_date_added(Path(r["file_path"]))
                if ts is not None:
                    self._conn.execute(
                        "UPDATE tracks SET date_added = ? WHERE id = ?",
                        (ts, r["id"]),
                    )
            self._conn.execute("UPDATE schema_version SET version = 3")
            self._conn.commit()
            version = 3

        if version < 4:
            # v3 → v4: favorite column added.
            self._conn.execute(
                "ALTER TABLE tracks ADD COLUMN favorite INTEGER NOT NULL DEFAULT 0"
            )
            self._conn.execute("UPDATE schema_version SET version = 4")
            self._conn.commit()
            version = 4

        if version < 5:
            # v4 → v5: play_count column added.
            self._conn.execute(
                "ALTER TABLE tracks ADD COLUMN play_count INTEGER NOT NULL DEFAULT 0"
            )
            self._conn.execute("UPDATE schema_version SET version = 5")
            self._conn.commit()
            version = 5

        if version < 6:
            # v5 → v6: file_mtime column added.
            # Intentionally left NULL for all existing rows so that the next
            # scan treats every track as "changed" and re-reads its tags.
            # This ensures tag edits made before the upgrade (e.g. adding cover
            # art) are picked up on the first scan after migration.
            self._conn.execute("ALTER TABLE tracks ADD COLUMN file_mtime REAL")
            self._conn.execute("UPDATE schema_version SET version = 6")
            self._conn.commit()
            version = 6

        if version < 7:
            # v6 → v7: extension_audit_log table and append-only triggers added.
            # The table and triggers are created by _DDL via executescript at the
            # top of _migrate, so we only need to bump the version here.
            self._conn.execute("UPDATE schema_version SET version = 7")
            self._conn.commit()
            version = 7

        if version < 8:
            # v7 → v8: sessions table added for secure per-service auth storage.
            # The table is created by _DDL via executescript at the top of
            # _migrate, so we only need to bump the version here.
            self._conn.execute("UPDATE schema_version SET version = 8")
            self._conn.commit()

        if version < 9:
            # v8 → v9: fix blank tags caused by the buggy FLAC/OGG tag reader
            # (which looked up uppercase keys in a lowercase dict).  Nulling
            # file_mtime for all FLAC/OGG tracks forces the scanner to re-read
            # their tags on the next startup scan.
            self._conn.execute(
                "UPDATE tracks SET file_mtime = NULL WHERE ext IN ('flac', 'ogg')"
            )
            self._conn.execute("UPDATE schema_version SET version = 9")
            self._conn.commit()

        if version < 10:
            # v9 → v10: tag readers now fall back album_artist → artist when the
            # album-artist tag is absent.  Null file_mtime for tracks that have
            # an artist but no album_artist so the scanner re-reads them and
            # derives album_artist from artist on the next scan.
            # Tracks with both fields empty are left alone — re-reading them
            # would produce the same empty result.
            self._conn.execute(
                "UPDATE tracks SET file_mtime = NULL"
                " WHERE album_artist = '' AND artist != ''"
            )
            self._conn.execute("UPDATE schema_version SET version = 10")
            self._conn.commit()

        if version < 11:
            # v10 → v11: settings table added for DB-backed config (replaces config.toml).
            # The table is created by _DDL via executescript at the top of _migrate.
            self._conn.execute("UPDATE schema_version SET version = 11")
            self._conn.commit()
            version = 11

        if version < 12:
            # v11 → v12: migrate session credentials from plaintext DB column to the
            # OS keychain.  Recreate the sessions table so session_json is nullable
            # (credentials stored in keychain leave the column NULL).  Then attempt
            # to move each existing row into keychain and null it out.  On platforms
            # without a keyring backend the rows are left intact as fallback storage.
            self._conn.executescript("""
                CREATE TABLE sessions_new (
                    service      TEXT NOT NULL PRIMARY KEY,
                    session_json TEXT,
                    updated_at   REAL NOT NULL
                );
                INSERT INTO sessions_new SELECT * FROM sessions;
                DROP TABLE sessions;
                ALTER TABLE sessions_new RENAME TO sessions;
            """)
            rows = self._conn.execute(
                "SELECT service, session_json FROM sessions"
                " WHERE session_json IS NOT NULL"
            ).fetchall()
            for row in rows:
                try:
                    keyring.set_password("kamp", row["service"], row["session_json"])
                    self._conn.execute(
                        "UPDATE sessions SET session_json = NULL WHERE service = ?",
                        (row["service"],),
                    )
                except keyring.errors.NoKeyringError:
                    # No keyring on this platform; leave remaining rows in DB.
                    break
                except Exception as exc:
                    # On Windows, large blobs (e.g. the Bandcamp session)
                    # exceed CRED_MAX_CREDENTIAL_BLOB_SIZE and CredWrite raises
                    # OSError outside the keyring exception hierarchy.  Leave
                    # the row in the DB column so the v13 migration can wrap
                    # it with DPAPI.  See KAMP-280 / KAMP-282.
                    logger.warning(
                        "v11->v12: keyring write failed for service=%s (%s: %s);"
                        " leaving in DB fallback",
                        row["service"],
                        type(exc).__name__,
                        exc,
                    )
                    continue
            self._conn.execute("UPDATE schema_version SET version = 12")
            self._conn.commit()
            version = 12

        if version < 13:
            # v12 -> v13: encrypt any plaintext credential rows with DPAPI on
            # Windows.  No-op on other platforms (the keyring backends there
            # already encrypt at rest).  See KAMP-280.
            if _win_cred is not None:
                rows = self._conn.execute(
                    "SELECT service, session_json FROM sessions"
                    " WHERE session_json IS NOT NULL"
                ).fetchall()
                for row in rows:
                    if _win_cred.is_dpapi_blob(row["session_json"]):
                        continue  # already wrapped (paranoia)
                    try:
                        wrapped = _maybe_protect(row["session_json"], row["service"])
                    except CredentialStorageError:
                        # Leave the pre-existing row as it was: nothing new is
                        # written, whereas aborting here would strand every
                        # later migration step (KAMP-750).
                        continue
                    if wrapped == row["session_json"]:
                        continue  # escape hatch kept it plaintext; logged
                    self._conn.execute(
                        "UPDATE sessions SET session_json = ? WHERE service = ?",
                        (wrapped, row["service"]),
                    )
            self._conn.execute("UPDATE schema_version SET version = 13")
            self._conn.commit()
            version = 13

        if version < 14:
            # v13 → v14: album_favorites table added (KAMP-293).
            self._conn.execute("""
                CREATE TABLE IF NOT EXISTS album_favorites (
                    album_artist TEXT NOT NULL,
                    album        TEXT NOT NULL,
                    PRIMARY KEY (album_artist, album)
                )
            """)
            self._conn.execute("UPDATE schema_version SET version = 14")
            self._conn.commit()
            version = 14

        if version < 15:
            # v14 → v15: index on (album_artist, album) for album-level fan-out (KAMP-308).
            self._conn.execute(
                "CREATE INDEX IF NOT EXISTS tracks_album_idx ON tracks(album_artist, album)"
            )
            self._conn.execute("UPDATE schema_version SET version = 15")
            self._conn.commit()
            version = 15

        if version < 16:
            # v15 → v16: deferred_ops table for playing-track rename deferral (KAMP-309).
            self._conn.execute("""
                CREATE TABLE IF NOT EXISTS deferred_ops (
                    id           INTEGER PRIMARY KEY AUTOINCREMENT,
                    op_type      TEXT    NOT NULL,
                    track_id     INTEGER NOT NULL UNIQUE,
                    payload_json TEXT    NOT NULL,
                    created_at   REAL    NOT NULL,
                    attempts     INTEGER NOT NULL DEFAULT 0,
                    last_error   TEXT
                )
            """)
            self._conn.execute("UPDATE schema_version SET version = 16")
            self._conn.commit()
            version = 16

        if version < 17:
            # v16 → v17: genre and label columns added (KAMP-303).
            # Guard each ALTER with a PRAGMA check: new databases created
            # from the current _DDL already have these columns, so the
            # ALTER would fail with "duplicate column name".
            existing = {
                row[1]
                for row in self._conn.execute("PRAGMA table_info(tracks)").fetchall()
            }
            if "genre" not in existing:
                self._conn.execute(
                    "ALTER TABLE tracks ADD COLUMN genre TEXT NOT NULL DEFAULT ''"
                )
            if "label" not in existing:
                self._conn.execute(
                    "ALTER TABLE tracks ADD COLUMN label TEXT NOT NULL DEFAULT ''"
                )
            # Null file_mtime so all existing tracks are rescanned and pick
            # up genre/label on the next library scan.
            self._conn.execute("UPDATE tracks SET file_mtime = NULL")
            self._conn.execute("UPDATE schema_version SET version = 17")
            self._conn.commit()
            version = 17

        if version < 18:
            # v17 → v18: add order_json to queue_state so the original load
            # order is preserved separately from the shuffled playback order
            # (KAMP-353 bug fix).  Guard with PRAGMA so fresh DBs (which
            # already have the column via _DDL) don't fail.
            existing = {
                row[1]
                for row in self._conn.execute(
                    "PRAGMA table_info(queue_state)"
                ).fetchall()
            }
            if "order_json" not in existing:
                self._conn.execute(
                    "ALTER TABLE queue_state ADD COLUMN order_json TEXT NOT NULL DEFAULT ''"
                )
            self._conn.execute("UPDATE schema_version SET version = 18")
            self._conn.commit()
            version = 18

        if version < 19:
            # v18 → v19: replace bandcamp_state.json with the bandcamp_collection
            # table (KAMP-381).  The table is created by _DDL above.  Import any
            # existing state file entries as mode='local' rows, then delete the
            # file so future startups skip this branch entirely.
            # The state file lives alongside library.db in the same directory.
            state_file = self._db_path.parent / "bandcamp_state.json"
            if state_file.exists():
                try:
                    raw: dict[str, float] = json.loads(state_file.read_text())
                except Exception:
                    raw = {}
                for sid, ts in raw.items():
                    self._conn.execute(
                        "INSERT OR IGNORE INTO bandcamp_collection"
                        " (sale_item_id, mode, synced_at, added_at)"
                        " VALUES (?, 'local', ?, ?)",
                        (sid, ts, ts),
                    )
                try:
                    state_file.unlink()
                except OSError:
                    pass
            self._conn.execute("UPDATE schema_version SET version = 19")
            self._conn.commit()

        if version < 20:
            # v19 → v20: add source, stream_url, stream_url_expires_at to tracks
            # so local and remote (Bandcamp stream-only) tracks coexist in one table.
            # Guard each ALTER with a PRAGMA check: new DBs already have these columns.
            existing = {
                row[1]
                for row in self._conn.execute("PRAGMA table_info(tracks)").fetchall()
            }
            if "source" not in existing:
                self._conn.execute(
                    "ALTER TABLE tracks ADD COLUMN source TEXT NOT NULL DEFAULT 'local'"
                )
            if "stream_url" not in existing:
                self._conn.execute("ALTER TABLE tracks ADD COLUMN stream_url TEXT")
            if "stream_url_expires_at" not in existing:
                self._conn.execute(
                    "ALTER TABLE tracks ADD COLUMN stream_url_expires_at REAL"
                )
            self._conn.execute("UPDATE schema_version SET version = 20")
            self._conn.commit()
            version = 20

        if version < 21:
            # v20 → v21: rename generic source value 'remote' to the specific
            # service name 'bandcamp'. All remote tracks written before this
            # migration came from Bandcamp — no other remote service existed.
            self._conn.execute(
                "UPDATE tracks SET source = 'bandcamp' WHERE source = 'remote'"
            )
            self._conn.execute("UPDATE schema_version SET version = 21")
            self._conn.commit()
            version = 21

        if version == 21:
            # v21 → v22: normalise bandcamp:/ (POSIX-collapsed single-slash) file_path
            # rows to canonical bandcamp:// form.  str(Path("bandcamp://x/y")) on POSIX
            # collapses to "bandcamp:/x/y", so all remote tracks written before this
            # migration have the single-slash form.  The canonical form is required so
            # get_track_by_path("bandcamp://x/y") — used by the queue restore loop —
            # matches the stored row.  Windows backslash rows are unaffected (they are
            # already handled separately throughout the codebase).
            self._conn.execute("""
                UPDATE tracks
                SET file_path = 'bandcamp://' || substr(file_path, 11)
                WHERE file_path LIKE 'bandcamp:/%'
                  AND file_path NOT LIKE 'bandcamp://%'
                """)
            self._conn.execute("UPDATE schema_version SET version = 22")
            self._conn.commit()
            version = 22

        if version == 22:
            # v22 → v23: download_queue table for serialized album downloads (KAMP-408).
            self._conn.execute("""
                CREATE TABLE IF NOT EXISTS download_queue (
                    id           INTEGER PRIMARY KEY AUTOINCREMENT,
                    sale_item_id TEXT    NOT NULL UNIQUE,
                    queued_at    REAL    NOT NULL DEFAULT (unixepoch())
                )
            """)
            self._conn.execute("UPDATE schema_version SET version = 23")
            self._conn.commit()
            version = 23

        if version == 23:
            # v23 → v24: promote albums to a first-class entity (KAMP-418).
            #
            # Step 1: create the albums table (idempotent — _DDL may have already
            # created it on a fresh database, IF NOT EXISTS handles that).
            self._conn.executescript("""
                CREATE TABLE IF NOT EXISTS albums (
                    id             INTEGER PRIMARY KEY AUTOINCREMENT,
                    album_artist   TEXT    NOT NULL DEFAULT '' COLLATE NOCASE,
                    album          TEXT    NOT NULL DEFAULT '' COLLATE NOCASE,
                    year           TEXT    NOT NULL DEFAULT '',
                    embedded_art   INTEGER NOT NULL DEFAULT 0,
                    mb_release_id  TEXT    NOT NULL DEFAULT '',
                    genre          TEXT    NOT NULL DEFAULT '',
                    label          TEXT    NOT NULL DEFAULT '',
                    source         TEXT    NOT NULL DEFAULT 'local',
                    sale_item_id   TEXT    REFERENCES bandcamp_collection(sale_item_id),
                    favorite       INTEGER NOT NULL DEFAULT 0,
                    date_added     REAL,
                    last_played_at REAL,
                    play_count_avg REAL    NOT NULL DEFAULT 0,
                    art_version    REAL,
                    UNIQUE (album_artist, album)
                )
            """)
            # Step 2: populate albums from tracks with case-insensitive deduplication.
            # For each LOWER(album_artist)/LOWER(album) group, pick the most-common-case
            # variant as canonical (sub-select ordered by count DESC, then alphabetically
            # for determinism). Exclude tracks with no album tag — they remain virtual.
            # Build the SELECT dynamically: some old test DBs (and real DBs that started
            # on an early version) may be missing columns that later migrations added.
            # Rather than fail on a missing column, fall back to a literal default.
            _tc = {
                row[1]
                for row in self._conn.execute("PRAGMA table_info(tracks)").fetchall()
            }

            def _col(name: str, expr: str, default: str = "''") -> str:
                return expr if name in _tc else default

            self._conn.execute(f"""
                INSERT OR IGNORE INTO albums
                    (album_artist, album, release_date, embedded_art, mb_release_id,
                     genre, label, source, date_added, last_played_at,
                     play_count_avg, art_version)
                SELECT
                    (SELECT t2.album_artist FROM tracks t2
                     WHERE LOWER(t2.album_artist) = LOWER(t.album_artist)
                       AND LOWER(t2.album) = LOWER(t.album)
                     GROUP BY t2.album_artist
                     ORDER BY COUNT(*) DESC, t2.album_artist ASC
                     LIMIT 1),
                    (SELECT t2.album FROM tracks t2
                     WHERE LOWER(t2.album_artist) = LOWER(t.album_artist)
                       AND LOWER(t2.album) = LOWER(t.album)
                     GROUP BY t2.album
                     ORDER BY COUNT(*) DESC, t2.album ASC
                     LIMIT 1),
                    {_col('release_date', "MAX(t.release_date)", _col('year', "MAX(t.year)"))},
                    MAX(t.embedded_art),
                    {_col('mb_release_id', "MAX(t.mb_release_id)")},
                    {_col('genre', "MAX(t.genre)")},
                    {_col('label', "MAX(t.label)")},
                    {_col('source',
                          "CASE WHEN COUNT(CASE WHEN t.source='local' THEN 1 END) > 0"
                          "          AND COUNT(CASE WHEN t.file_path LIKE 'bandcamp://%' THEN 1 END) > 0"
                          "     THEN 'local'"
                          "     WHEN COUNT(DISTINCT t.source) > 1 THEN 'mixed'"
                          "     ELSE MIN(t.source) END",
                          "'local'")},
                    {_col('date_added', "MIN(t.date_added)", "NULL")},
                    {_col('last_played', "MAX(t.last_played)", "NULL")},
                    {_col('play_count', "CAST(SUM(t.play_count) AS REAL) / COUNT(*)", "0")},
                    MAX(t.file_mtime)
                FROM tracks t
                WHERE t.album != ''
                GROUP BY LOWER(t.album_artist), LOWER(t.album)
            """)
            # Step 3: link sale_item_id on album rows via the bandcamp_collection ledger.
            # Guard: old bandcamp_collection schemas (before v19 settled on band_name/item_title)
            # may use different column names — skip if the expected columns are absent.
            _bcc = {
                row[1]
                for row in self._conn.execute(
                    "PRAGMA table_info(bandcamp_collection)"
                ).fetchall()
            }
            if "band_name" in _bcc and "item_title" in _bcc:
                self._conn.execute("""
                    UPDATE albums SET sale_item_id = (
                        SELECT bc.sale_item_id
                        FROM bandcamp_collection bc
                        WHERE LOWER(bc.band_name)  = LOWER(albums.album_artist)
                          AND LOWER(bc.item_title) = LOWER(albums.album)
                        LIMIT 1
                    )
                    WHERE sale_item_id IS NULL
                """)
            # Step 4: add album_id FK column to tracks (guard: new DBs already have it).
            existing_cols = {
                row[1]
                for row in self._conn.execute("PRAGMA table_info(tracks)").fetchall()
            }
            if "album_id" not in existing_cols:
                self._conn.execute(
                    "ALTER TABLE tracks ADD COLUMN album_id INTEGER REFERENCES albums(id)"
                )
            self._conn.execute("""
                UPDATE tracks SET album_id = (
                    SELECT a.id FROM albums a
                    WHERE LOWER(a.album_artist) = LOWER(tracks.album_artist)
                      AND LOWER(a.album) = LOWER(tracks.album)
                )
                WHERE album != '' AND album_id IS NULL
            """)
            # Step 5: absorb album_favorites into albums.favorite, then drop the table.
            af_exists = self._conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='album_favorites'"
            ).fetchone()
            if af_exists:
                self._conn.execute("""
                    UPDATE albums SET favorite = 1
                    WHERE EXISTS (
                        SELECT 1 FROM album_favorites af
                        WHERE LOWER(af.album_artist) = LOWER(albums.album_artist)
                          AND LOWER(af.album)        = LOWER(albums.album)
                    )
                """)
                self._conn.execute("DROP TABLE album_favorites")
            self._conn.execute("UPDATE schema_version SET version = 24")
            self._conn.commit()
            version = 24

        if version == 24:
            # v24 → v25: add is_available to tracks for pre-order support (KAMP-423).
            existing = {
                r[1] for r in self._conn.execute("PRAGMA table_info(tracks)").fetchall()
            }
            if "is_available" not in existing:
                self._conn.execute(
                    "ALTER TABLE tracks ADD COLUMN is_available INTEGER NOT NULL DEFAULT 1"
                )
            self._conn.execute("UPDATE schema_version SET version = 25")
            self._conn.commit()
            version = 25

        if version == 25:
            # v25 → v26: add num_streamable_tracks to bandcamp_collection (KAMP-424).
            existing = {
                r[1]
                for r in self._conn.execute(
                    "PRAGMA table_info(bandcamp_collection)"
                ).fetchall()
            }
            if "num_streamable_tracks" not in existing:
                self._conn.execute(
                    "ALTER TABLE bandcamp_collection"
                    " ADD COLUMN num_streamable_tracks INTEGER NOT NULL DEFAULT 0"
                )
            self._conn.execute("UPDATE schema_version SET version = 26")
            self._conn.commit()
            version = 26

        if version == 26:
            # v26 → v27: add duration to tracks for per-track and album total display (KAMP-399).
            existing = {
                r[1] for r in self._conn.execute("PRAGMA table_info(tracks)").fetchall()
            }
            if "duration" not in existing:
                self._conn.execute(
                    "ALTER TABLE tracks ADD COLUMN duration REAL NOT NULL DEFAULT 0"
                )
            self._conn.execute("UPDATE schema_version SET version = 27")
            self._conn.commit()
            version = 27

        if version == 27:
            # v27 → v28: null file_mtime for local tracks so the next scan
            # re-reads them and populates the duration column added in v27 (KAMP-399).
            self._conn.execute(
                "UPDATE tracks SET file_mtime = NULL"
                " WHERE source = 'local' AND duration = 0"
            )
            self._conn.execute("UPDATE schema_version SET version = 28")
            self._conn.commit()
            version = 28

        if version == 28:
            # v28 → v29: add playlists and playlist_tracks tables (KAMP-441).
            self._conn.executescript("""
                CREATE TABLE IF NOT EXISTS playlists (
                    id         INTEGER PRIMARY KEY AUTOINCREMENT,
                    title      TEXT    NOT NULL,
                    favorite   INTEGER NOT NULL DEFAULT 0,
                    created_at REAL    NOT NULL,
                    updated_at REAL    NOT NULL
                );
                CREATE TABLE IF NOT EXISTS playlist_tracks (
                    id          INTEGER PRIMARY KEY AUTOINCREMENT,
                    playlist_id INTEGER NOT NULL REFERENCES playlists(id) ON DELETE CASCADE,
                    file_path   TEXT    NOT NULL,
                    position    INTEGER NOT NULL
                );
                """)
            self._conn.execute("UPDATE schema_version SET version = 29")
            self._conn.commit()
            version = 29

        if version == 29:
            # v29 → v30: replace file_path with track_id FK in playlist_tracks (KAMP-448).
            # SQLite doesn't support DROP COLUMN on older engines, so use rename/recreate.
            # Rows whose file_path no longer maps to a track are dropped — they were
            # already orphaned.
            # Guard: _DDL may have already created playlist_tracks with track_id on
            # fresh installs that upgrade through v28→v29 in the same session, in which
            # case the rename/recreate is not needed.
            existing_cols = {
                r[1]
                for r in self._conn.execute(
                    "PRAGMA table_info(playlist_tracks)"
                ).fetchall()
            }
            if "file_path" in existing_cols:
                self._conn.executescript("""
                    ALTER TABLE playlist_tracks RENAME TO playlist_tracks_old;
                    CREATE TABLE playlist_tracks (
                        id          INTEGER PRIMARY KEY AUTOINCREMENT,
                        playlist_id INTEGER NOT NULL REFERENCES playlists(id) ON DELETE CASCADE,
                        track_id    INTEGER NOT NULL REFERENCES tracks(id) ON DELETE CASCADE,
                        position    INTEGER NOT NULL
                    );
                    INSERT INTO playlist_tracks (id, playlist_id, track_id, position)
                        SELECT pt.id, pt.playlist_id, t.id, pt.position
                        FROM playlist_tracks_old pt
                        JOIN tracks t ON t.file_path = pt.file_path;
                    DROP TABLE playlist_tracks_old;
                """)
            self._conn.execute("UPDATE schema_version SET version = 30")
            self._conn.commit()
            version = 30

        if version == 30:
            # v30 → v31: add last_played_at to playlists (KAMP-450).
            # Guard: _DDL already includes last_played_at on fresh installs that
            # ran v28→v29 in the same session (playlists table created with the
            # updated schema), so skip the ALTER if the column is already present.
            pl_cols = {
                r[1]
                for r in self._conn.execute("PRAGMA table_info(playlists)").fetchall()
            }
            if "last_played_at" not in pl_cols:
                self._conn.execute(
                    "ALTER TABLE playlists ADD COLUMN last_played_at REAL"
                )
            self._conn.execute("UPDATE schema_version SET version = 31")
            self._conn.commit()
            version = 31

        if version == 31:
            # v31 → v32: add playlists_fts FTS5 table for playlist name search (KAMP-442).
            self._conn.execute("""
                CREATE VIRTUAL TABLE IF NOT EXISTS playlists_fts USING fts5(
                    title, tokenize = 'unicode61'
                )
            """)
            self._conn.execute(
                "INSERT INTO playlists_fts(rowid, title) SELECT id, title FROM playlists"
            )
            self._conn.execute("UPDATE schema_version SET version = 32")
            self._conn.commit()
            version = 32

        if version == 32:
            # v32 → v33: add magic_playlist_criteria table (KAMP-459).
            self._conn.execute("""
                CREATE TABLE IF NOT EXISTS magic_playlist_criteria (
                    playlist_id   INTEGER PRIMARY KEY REFERENCES playlists(id) ON DELETE CASCADE,
                    criteria_json TEXT NOT NULL,
                    evaluated_at  REAL
                )
            """)
            self._conn.execute("UPDATE schema_version SET version = 33")
            self._conn.commit()
            version = 33

        if version == 33:
            # v33 → v34: cache evaluated track count in magic_playlist_criteria.
            # Guard with PRAGMA in case a fresh DB already has the column via DDL.
            cols = {
                r[1]
                for r in self._conn.execute(
                    "PRAGMA table_info(magic_playlist_criteria)"
                )
            }
            if "cached_track_count" not in cols:
                self._conn.execute(
                    "ALTER TABLE magic_playlist_criteria"
                    " ADD COLUMN cached_track_count INTEGER"
                )
            self._conn.execute("UPDATE schema_version SET version = 34")
            self._conn.commit()
            version = 34

        if version == 34:
            # v34 → v35: add display override columns for streaming albums/tracks (KAMP-467).
            track_cols = {
                r[1] for r in self._conn.execute("PRAGMA table_info(tracks)").fetchall()
            }
            for col in ("display_title", "display_album", "display_album_artist"):
                if col not in track_cols:
                    self._conn.execute(f"ALTER TABLE tracks ADD COLUMN {col} TEXT")
            album_cols = {
                r[1] for r in self._conn.execute("PRAGMA table_info(albums)").fetchall()
            }
            for col in ("display_album", "display_album_artist"):
                if col not in album_cols:
                    self._conn.execute(f"ALTER TABLE albums ADD COLUMN {col} TEXT")
            self._conn.execute("UPDATE schema_version SET version = 35")
            self._conn.commit()
            version = 35

        if version == 35:
            # v35 → v36: add artists table (KAMP-258).
            # Creates artists from distinct album_artist values, adds artist_id FK
            # column to albums, and backfills historical play_time from play_count * duration.
            self._conn.execute("""
                CREATE TABLE IF NOT EXISTS artists (
                    id        INTEGER PRIMARY KEY,
                    name      TEXT NOT NULL UNIQUE,
                    play_time REAL NOT NULL DEFAULT 0
                )
                """)
            self._conn.execute("""
                INSERT OR IGNORE INTO artists (name)
                SELECT DISTINCT album_artist FROM albums
                WHERE album_artist != '' AND album_artist != 'Various Artists'
                """)
            album_cols = {
                r[1] for r in self._conn.execute("PRAGMA table_info(albums)").fetchall()
            }
            if "artist_id" not in album_cols:
                self._conn.execute("ALTER TABLE albums ADD COLUMN artist_id INTEGER")
            self._conn.execute(
                "UPDATE albums SET artist_id = (SELECT id FROM artists WHERE name = album_artist)"
            )
            self._conn.execute("""
                UPDATE artists SET play_time = (
                    SELECT COALESCE(SUM(t.play_count * t.duration), 0)
                    FROM tracks t JOIN albums a ON t.album_id = a.id
                    WHERE a.album_artist = artists.name
                )
                """)
            self._conn.execute("UPDATE schema_version SET version = 36")
            self._conn.commit()
            version = 36

        if version == 36:
            # v36 → v37: change queue_state.repeat from INTEGER to TEXT so repeat
            # mode can hold "off" | "queue" | "album" | "single" (KAMP-510).
            # SQLite does not support ALTER COLUMN, so we recreate the table.
            self._conn.executescript("""
                CREATE TABLE IF NOT EXISTS queue_state_new (
                    id         INTEGER PRIMARY KEY CHECK (id = 1),
                    tracks     TEXT    NOT NULL,
                    order_json TEXT    NOT NULL DEFAULT '',
                    pos        INTEGER NOT NULL DEFAULT -1,
                    shuffle    INTEGER NOT NULL DEFAULT 0,
                    repeat     TEXT    NOT NULL DEFAULT 'off'
                );
                INSERT OR IGNORE INTO queue_state_new (id, tracks, order_json, pos, shuffle, repeat)
                SELECT id, tracks, order_json, pos, shuffle,
                       CASE WHEN repeat = 0 THEN 'off' ELSE 'queue' END
                FROM queue_state;
                DROP TABLE queue_state;
                ALTER TABLE queue_state_new RENAME TO queue_state;
            """)
            self._conn.execute("UPDATE schema_version SET version = 37")
            self._conn.commit()
            version = 37

        if version < 38:
            # v37 → v38: rename year → release_date (KAMP-513).
            # Store full date strings (e.g. "2023-03-15") rather than truncated
            # 4-digit years, enabling precise sort and display.
            # Guard: _DDL creates both tables with release_date for fresh databases,
            # so only rename if the old year column actually exists.
            _tracks_cols = {
                row[1]
                for row in self._conn.execute("PRAGMA table_info(tracks)").fetchall()
            }
            if "year" in _tracks_cols:
                self._conn.execute(
                    "ALTER TABLE tracks RENAME COLUMN year TO release_date"
                )
            _albums_cols = {
                row[1]
                for row in self._conn.execute("PRAGMA table_info(albums)").fetchall()
            }
            if "year" in _albums_cols:
                self._conn.execute(
                    "ALTER TABLE albums RENAME COLUMN year TO release_date"
                )
            # Null file_mtime for local tracks whose release_date is year-only
            # (≤ 4 chars) so the next scan re-reads their tags from disk and
            # picks up the full ISO date (e.g. "2023-03-15") without requiring
            # any user action.
            self._conn.execute(
                "UPDATE tracks SET file_mtime = NULL"
                " WHERE source = 'local' AND length(release_date) <= 4"
            )
            self._conn.execute("UPDATE schema_version SET version = 38")
            self._conn.commit()
            version = 38

        if version < 39:
            # v38 → v39: heal albums forked by tag divergence (KAMP-523) and
            # enforce one album per sale_item_id.
            #
            # Only the *provably-same-release* forks are merged automatically:
            #   (a) two album rows carrying the same non-null sale_item_id, and
            #   (b) a source='local' row whose TRIM/NOCASE (album_artist, album)
            #       collapses onto a sale_item_id-bearing row AND matches that
            #       id's bandcamp_collection band/title.
            # Ambiguous string-only forks (no sale_item_id on either side) are
            # LEFT UNTOUCHED — auto-merging them risks collapsing genuinely
            # distinct releases (self-titled EPs, VA comps). A one-time DB backup
            # is taken before any merge, and every merge is logged at INFO.
            #
            # Defense in depth: a heal failure must never brick the DB. If any
            # merge raises unexpectedly, roll the heal back and continue — the
            # fork stays un-healed (identity linking still resolves it at runtime
            # via LIMIT 1) but the database always opens.
            try:
                self._heal_forked_albums()
            except Exception:
                self._conn.rollback()
                logger.exception(
                    "KAMP-523 heal failed — rolled back; forks left for runtime"
                    " identity linking to resolve"
                )
            self._create_sale_item_id_unique_index()
            self._conn.execute("UPDATE schema_version SET version = 39")
            self._conn.commit()
            version = 39

        if version < 40:
            # v39 → v40: heal albums orphaned by filesystem deletion of their
            # tracks (KAMP-522). Before the scan learned to prune, deleting an
            # album folder left a zero-track ghost row behind; sweep those once
            # on upgrade. Inlined (not via prune_empty_albums) so the migration's
            # behaviour stays frozen if that method later changes. The
            # sale_item_id guard preserves Bandcamp preorder/streaming rows.
            album_cols = {
                r[1] for r in self._conn.execute("PRAGMA table_info(albums)").fetchall()
            }
            track_cols = {
                r[1] for r in self._conn.execute("PRAGMA table_info(tracks)").fetchall()
            }
            # Real DBs gain these columns in the v24 albums migration; only the
            # narrow migration unit tests build a partial schema without them.
            if "sale_item_id" in album_cols and "album_id" in track_cols:
                self._conn.execute(
                    "DELETE FROM albums WHERE sale_item_id IS NULL"
                    " AND NOT EXISTS"
                    " (SELECT 1 FROM tracks WHERE tracks.album_id = albums.id)"
                )
            self._conn.execute("UPDATE schema_version SET version = 40")
            self._conn.commit()
            version = 40

        if version < 41:
            # v40 → v41: add track-level Bandcamp provenance (KAMP-528). Standalone
            # singles have no album row, so albums.sale_item_id cannot record their
            # origin; tracks.sale_item_id can. The KAMP_SALE_ITEM_ID file tag is
            # already read into Track.sale_item_id — this column lets it persist.
            track_cols = {
                r[1] for r in self._conn.execute("PRAGMA table_info(tracks)").fetchall()
            }
            if "sale_item_id" not in track_cols:
                # Default is NULL, so SQLite accepts an added REFERENCES column
                # even under foreign_keys=ON (a non-NULL default would be rejected).
                self._conn.execute(
                    "ALTER TABLE tracks ADD COLUMN sale_item_id TEXT"
                    " REFERENCES bandcamp_collection(sale_item_id)"
                )
            self._create_tracks_sale_item_id_index()
            # The backfill/re-read below touch albums.sale_item_id, tracks.album_id
            # and tracks.source. Real DBs gain all of these by v24/v20; only the
            # narrow migration unit tests build a partial schema without them, so
            # guard on presence (mirrors the v40 block).
            album_cols = {
                r[1] for r in self._conn.execute("PRAGMA table_info(albums)").fetchall()
            }
            track_cols = {
                r[1] for r in self._conn.execute("PRAGMA table_info(tracks)").fetchall()
            }
            if "sale_item_id" in album_cols and "album_id" in track_cols:
                # Backfill album → track: copy each provenanced album's sale_item_id
                # down onto its tracks. FK-safe (album sids already satisfy the
                # albums→collection FK) and idempotent (only fills NULLs).
                self._conn.execute("""
                    UPDATE tracks SET sale_item_id = (
                        SELECT a.sale_item_id FROM albums a WHERE a.id = tracks.album_id
                    )
                    WHERE album_id IS NOT NULL
                      AND sale_item_id IS NULL
                      AND (SELECT a.sale_item_id FROM albums a
                           WHERE a.id = tracks.album_id) IS NOT NULL
                    """)
            # A pre-existing standalone single (no album row) can't be reached by the
            # backfill above. It is not force-re-read here: nulling file_mtime for all
            # album-less local tracks would re-scan every loose file for the sake of a
            # rare historical case. Such singles recover via link_track_to_sale_item_id
            # or a natural re-scan; newly downloaded singles are always scanned fresh
            # and stamped by upsert_many.
            self._conn.execute("UPDATE schema_version SET version = 41")
            self._conn.commit()
            version = 41

        if version < 42:
            # v41 → v42: re-link un-provenanced loose local singles to their
            # streaming single-album (KAMP-529). A pre-existing standalone single
            # (empty album tag, no album row) duplicates the streaming single kamp
            # indexes for the same purchase. upsert_many Step 3c handles this going
            # forward, but an unchanged file is never re-scanned, so heal the rows
            # already on disk once. Guarded on the columns the helper needs (the
            # narrow migration-unit-test schemas build a partial tracks table).
            track_cols = {
                r[1] for r in self._conn.execute("PRAGMA table_info(tracks)").fetchall()
            }
            if {"album_id", "source", "album", "album_artist", "title"} <= track_cols:
                has_loose = self._conn.execute(
                    "SELECT 1 FROM tracks WHERE source = 'local' AND album_id IS NULL"
                    " AND TRIM(album) = '' AND TRIM(album_artist) != ''"
                    " AND TRIM(title) != '' LIMIT 1"
                ).fetchone()
                # Back up only when there is something to touch (mirrors the v39
                # heal); abort the heal if the snapshot fails.
                if has_loose and self._backup_db("KAMP-529 heal"):
                    touched = self._attach_loose_local_singles()
                    if touched:
                        # Recompute album source/aggregates and rebuild FTS so the
                        # grid and search immediately reflect the attached tracks —
                        # the scan path gets this via upsert_many, the migration
                        # must do it explicitly.
                        self._refresh_album_aggregates(list(touched))
                        self._rebuild_fts()
                    logger.info(
                        "KAMP-529 heal: re-linked loose local singles into"
                        " %d album(s)",
                        len(touched),
                    )
            self._conn.execute("UPDATE schema_version SET version = 42")
            self._conn.commit()
            version = 42

        if version < 43:
            # v42 → v43: an earlier v42 build attached loose singles by setting
            # album_id but left their album tag empty, so they kept rendering as
            # duplicate "missing album" grid cards (albums() keys that branch on
            # album='') and their album source was never refreshed. A DB already
            # advanced to 42 by that build is gated out of the fixed v42 heal, so
            # re-stamp the album name onto any local track carrying an album_id but
            # no album tag, then refresh aggregates. A DB healed correctly by the
            # fixed v42 (or a fresh upgrade) has no such rows and this is a no-op.
            track_cols = {
                r[1] for r in self._conn.execute("PRAGMA table_info(tracks)").fetchall()
            }
            if {"album_id", "album", "album_artist", "source"} <= track_cols:
                touched = [
                    r[0]
                    for r in self._conn.execute(
                        "SELECT DISTINCT t.album_id FROM tracks t"
                        " JOIN albums a ON a.id = t.album_id"
                        " WHERE t.source = 'local' AND t.album_id IS NOT NULL"
                        " AND TRIM(t.album) = '' AND TRIM(a.album) != ''"
                    ).fetchall()
                ]
                if touched and self._backup_db("KAMP-529 v43 heal"):
                    self._conn.execute(
                        "UPDATE tracks SET"
                        " album = (SELECT a.album FROM albums a WHERE a.id = tracks.album_id),"
                        " album_artist = (SELECT a.album_artist FROM albums a WHERE a.id = tracks.album_id)"
                        " WHERE source = 'local' AND album_id IS NOT NULL"
                        " AND TRIM(album) = ''"
                        " AND (SELECT TRIM(a.album) FROM albums a WHERE a.id = tracks.album_id) != ''"
                    )
                    self._refresh_album_aggregates(touched)
                    self._rebuild_fts()
                    logger.info(
                        "KAMP-529 v43 heal: re-stamped album name on attached"
                        " singles in %d album(s)",
                        len(touched),
                    )
            self._conn.execute("UPDATE schema_version SET version = 43")
            self._conn.commit()
            version = 43

        if version < 44:
            # v43 → v44: canonical-track model, expand phase (KAMP-535, epic
            # KAMP-533). track_sources and track_stats are created empty by _DDL
            # (executescript runs it before this block, and on a fresh DB the
            # row-is-None branch stamps the current version so no block runs) —
            # both fresh installs and upgrades converge on the empty tables. This
            # block only bumps the version; there is deliberately NO backfill (the
            # v7/v8 no-op pattern). KAMP-536 populates the tables from the still-
            # authoritative tracks columns and switches reads over. A backfill here
            # would be thrown away by that collapse and would crash the narrow
            # migration tests, which build a partial tracks table.
            self._conn.execute("UPDATE schema_version SET version = 44")
            self._conn.commit()
            version = 44

        if version < 45:
            # v44 → v45: populate track_sources/track_stats from the authoritative
            # tracks columns (KAMP-540). Additive and behavior-neutral — nothing
            # reads the children yet (KAMP-542 flips reads). Guarded on the columns
            # the backfill reads, since the narrow migration-unit-test schemas build
            # a partial tracks table; when they're absent the tables just stay empty
            # and we still bump the version. No backup: the backfill only INSERTs
            # into the (empty) child tables and never touches tracks, so it is
            # undone by dropping the child rows. Wrapped in try/except so a
            # pathological uri collision can't brick the DB — the children are left
            # for KAMP-541's collapse (which re-derives from tracks) to populate.
            track_cols = {
                r[1] for r in self._conn.execute("PRAGMA table_info(tracks)").fetchall()
            }
            needed = {
                "id",
                "file_path",
                "source",
                "sale_item_id",
                "favorite",
                "play_count",
                "last_played",
                "ext",
                "duration",
                "embedded_art",
                "file_mtime",
                "is_available",
                "stream_url",
                "stream_url_expires_at",
            }
            if needed <= track_cols:
                try:
                    self._backfill_canonical_children()
                except Exception:
                    self._conn.rollback()
                    logger.exception(
                        "KAMP-540 v45 backfill failed — rolled back; children left"
                        " for KAMP-541 to populate"
                    )
            self._conn.execute("UPDATE schema_version SET version = 45")
            self._conn.commit()
            version = 45

        if version < 46:
            # v45 → v46: collapse each track's streaming+local sibling rows into
            # ONE canonical tracks row (KAMP-541, design §7). Irreversible — take a
            # backup first (mirrors the v39 heal), run the whole collapse in one
            # transaction, and bump the version LAST so a crash rolls back cleanly.
            # Guarded on the columns the bucketing reads (narrow migration-unit-test
            # schemas build a partial tracks table). On any failure, roll back and
            # leave the two-row model intact rather than brick the DB.
            track_cols = {
                r[1] for r in self._conn.execute("PRAGMA table_info(tracks)").fetchall()
            }
            needed = {
                "id",
                "album_id",
                "track_number",
                "disc_number",
                "sale_item_id",
                "source",
            }
            # Only back up + collapse when there is actually a sibling pair to
            # merge — a library with no downloaded-streaming duplicates needs
            # neither the backup nor the work.
            if (
                needed <= track_cols
                and self._has_collapsible_siblings()
                and self._backup_db("KAMP-541 v46 collapse")
            ):
                try:
                    self._collapse_canonical_tracks()
                except Exception:
                    self._conn.rollback()
                    logger.exception(
                        "KAMP-541 v46 collapse failed — rolled back; the two-row"
                        " model is preserved. Restore from the pre-v46 backup if"
                        " needed."
                    )
            self._conn.execute("UPDATE schema_version SET version = 46")
            self._conn.commit()
            version = 46

        if version < 47:
            # v46 → v47: heal album art lost by the KAMP-541 collapse. The collapse
            # kept the streaming survivor's embedded_art=0 / file_mtime=NULL instead
            # of the downloaded file's, so downloaded-and-streamed albums (art comes
            # from tracks.embedded_art / file_mtime aggregates) showed no cover.
            # Re-sync every track's legacy columns from its preferred source (now
            # including embedded_art + file_mtime) and refresh album art. Gated on
            # the exact symptom so a clean DB does no work + takes no backup.
            track_cols = {
                r[1] for r in self._conn.execute("PRAGMA table_info(tracks)").fetchall()
            }
            if {"embedded_art", "file_mtime", "file_path", "source"} <= track_cols:
                symptom = self._conn.execute(
                    "SELECT 1 FROM tracks t"
                    " JOIN track_sources s ON s.track_id = t.id AND s.kind = 'file'"
                    " WHERE s.embedded_art != t.embedded_art LIMIT 1"
                ).fetchone()
                if symptom is not None and self._backup_db("KAMP-541 v47 art heal"):
                    try:
                        self._heal_collapse_art()
                    except Exception:
                        self._conn.rollback()
                        logger.exception(
                            "KAMP-541 v47 art heal failed — rolled back; album art"
                            " may still be missing on collapsed albums."
                        )
            self._conn.execute("UPDATE schema_version SET version = 47")
            self._conn.commit()
            version = 47

        if version < 48:
            # v47 → v48: heal stream-only duplicate rows the bandcamp sync forked
            # for already-downloaded albums. Before the symmetric _reconcile_scanned_
            # tracks fix, a stream synced for a download-only album (its bandcamp://
            # tracks row was absent, so has_remote_album_tracks returned False) was
            # upserted as a SEPARATE stream-only row beside the local canonical,
            # re-creating the KAMP-532 split. Re-running the collapse merges each
            # such pair (survivor = the local file row) — idempotent, and a no-op on
            # a library with no sibling buckets. Same backup-first / one-transaction
            # / version-last discipline as v46.
            track_cols = {
                r[1] for r in self._conn.execute("PRAGMA table_info(tracks)").fetchall()
            }
            needed = {
                "id",
                "album_id",
                "track_number",
                "disc_number",
                "sale_item_id",
                "source",
            }
            if (
                needed <= track_cols
                and self._has_collapsible_siblings()
                and self._backup_db("KAMP-541 v48 sync-fork heal")
            ):
                try:
                    self._collapse_canonical_tracks()
                except Exception:
                    self._conn.rollback()
                    logger.exception(
                        "KAMP-541 v48 sync-fork heal failed — rolled back; the"
                        " duplicate stream rows remain. Restore from the pre-v48"
                        " backup if needed."
                    )
            self._conn.execute("UPDATE schema_version SET version = 48")
            self._conn.commit()
            version = 48

        if version < 49:
            # v48 -> v49 (KAMP-539 contract): drop the now-duplicated columns from
            # tracks. Reads derive them from track_sources/track_stats through the
            # tracks_with_stats view, and every writer targets the child tables, so
            # they are dead weight. Per-column ALTER TABLE DROP COLUMN — all 11 are
            # unconstrained (file_path/sale_item_id are UNIQUE/indexed and deferred).
            # The view names every column, so drop it first and rebuild it after (the
            # `finally` rebuilds it to match the schema whether the drop succeeds or
            # rolls back). Irreversible, so backup-first (v46/v47/v48 template);
            # version-last; idempotent via the presence check so a partial run
            # completes on the next open.
            drop_cols = [
                "ext",
                "embedded_art",
                "file_mtime",
                "source",
                "stream_url",
                "stream_url_expires_at",
                "is_available",
                "duration",
                "favorite",
                "play_count",
                "last_played",
            ]
            track_cols = {
                r[1] for r in self._conn.execute("PRAGMA table_info(tracks)").fetchall()
            }
            present = [c for c in drop_cols if c in track_cols]
            if not present:
                self._conn.execute("UPDATE schema_version SET version = 49")
                self._conn.commit()
                version = 49  # noqa: F841
            elif self._backup_db("KAMP-539 v49 drop legacy columns"):
                try:
                    self._conn.execute("DROP VIEW IF EXISTS tracks_with_stats")
                    for col in present:
                        self._conn.execute(f"ALTER TABLE tracks DROP COLUMN {col}")
                    self._conn.execute("UPDATE schema_version SET version = 49")
                    self._conn.commit()
                    version = 49  # noqa: F841
                except Exception:
                    self._conn.rollback()
                    logger.exception(
                        "KAMP-539 v49 column drop failed — rolled back; the legacy"
                        " columns remain. Restore from the pre-v49 backup if needed."
                    )
                finally:
                    self._create_tracks_with_stats_view()

        if version == 49:
            # v49 -> v50 (KAMP-545): collapse artists rows that differ only in
            # case, then enforce case-insensitive uniqueness on artists.name.
            # Gated on == 49 (not < 50) so a v49 that rolled back — which leaves
            # the version at 48 to retry — is not skipped past by v50.
            # album_artist is COLLATE NOCASE but artists.name was BINARY-unique, so
            # a case-variant name (bandcamp uppercases many) spawned a second
            # artists row and split an artist's albums across two ids — the
            # orphaned album vanished from the artist filter (which keys on
            # artists.id). _heal_case_variant_artists backs up first and returns
            # False only when work was needed but the backup failed, so we leave
            # the version at 49 and retry on the next open. The NOCASE unique index
            # is created only after a clean heal (it would throw on any surviving
            # dupe); creating it is idempotent, so a clean library just adds it.
            if self._heal_case_variant_artists():
                self._create_artist_name_nocase_index()
                self._conn.execute("UPDATE schema_version SET version = 50")
                self._conn.commit()
                version = 50  # noqa: F841

        if version == 50:
            # v50 -> v51 (KAMP-552): drop tracks.file_path and tracks.sale_item_id
            # (and tracks_sale_item_id_idx). Both are indexed/UNIQUE/FK columns, so
            # ALTER TABLE DROP COLUMN refuses them (unlike the v49 unconstrained
            # drop) — a full FK-aware table rebuild is required. Gated on == 50 so a
            # rolled-back run (which leaves version 50) retries rather than being
            # skipped. Idempotent: if file_path is already gone (a prior run
            # committed the rebuild but not the version bump — impossible here since
            # the bump is INSIDE the rebuild txn, but belt-and-suspenders), just bump.
            track_cols = {r[1] for r in self._conn.execute("PRAGMA table_info(tracks)")}
            if "file_path" not in track_cols:
                self._conn.execute("UPDATE schema_version SET version = 51")
                self._conn.commit()
                version = 51  # noqa: F841
            elif self._backup_db("KAMP-552 v51 drop file_path/sale_item_id"):
                # Child-row counts BEFORE the rebuild — the DROP TABLE below must not
                # cascade-delete these (see the foreign_keys handling).
                pre = {
                    tbl: self._conn.execute(f"SELECT COUNT(*) FROM {tbl}").fetchone()[0]
                    for tbl in ("track_sources", "track_stats", "playlist_tracks")
                }
                # P0: DROP TABLE tracks with foreign_keys=ON implicitly DELETEs its
                # rows first, firing ON DELETE CASCADE on track_sources/track_stats/
                # playlist_tracks — wiping every child row. foreign_keys MUST be OFF
                # for the drop. The pragma is a no-op inside a transaction, so commit
                # to autocommit first, toggle it, then read it back to PROVE it took.
                self._conn.commit()
                self._conn.execute("PRAGMA foreign_keys=OFF")
                fk_off = self._conn.execute("PRAGMA foreign_keys").fetchone()[0]
                if fk_off != 0:
                    # Could not disable FK enforcement (open txn somewhere) — abort
                    # rather than risk the cascade. Retries on next open.
                    self._conn.execute("PRAGMA foreign_keys=ON")
                    logger.error(
                        "KAMP-552 v51: could not disable foreign_keys; skipping the"
                        " rebuild this open (will retry). Restore is unnecessary — no"
                        " changes were made."
                    )
                else:
                    try:
                        self._conn.execute("BEGIN")
                        self._conn.execute("DROP VIEW IF EXISTS tracks_with_stats")
                        self._conn.execute(
                            "CREATE TABLE tracks_new ("
                            " id INTEGER PRIMARY KEY AUTOINCREMENT,"
                            " title TEXT NOT NULL DEFAULT '',"
                            " artist TEXT NOT NULL DEFAULT '',"
                            " album_artist TEXT NOT NULL DEFAULT '',"
                            " album TEXT NOT NULL DEFAULT '',"
                            " release_date TEXT NOT NULL DEFAULT '',"
                            " track_number INTEGER NOT NULL DEFAULT 0,"
                            " disc_number INTEGER NOT NULL DEFAULT 1,"
                            " mb_release_id TEXT NOT NULL DEFAULT '',"
                            " mb_recording_id TEXT NOT NULL DEFAULT '',"
                            " date_added REAL,"
                            " genre TEXT NOT NULL DEFAULT '',"
                            " label TEXT NOT NULL DEFAULT '',"
                            " album_id INTEGER REFERENCES albums(id),"
                            " display_title TEXT,"
                            " display_album TEXT,"
                            " display_album_artist TEXT)"
                        )
                        # id copied VERBATIM so the inbound child FKs (track_id ->
                        # tracks.id) stay valid and FTS rowids (= tracks.id) resolve.
                        # Copy only the columns the old table actually has (a partial
                        # or synthetic schema may be missing some); the rest take
                        # tracks_new's DEFAULTs.
                        new_cols = [
                            "id",
                            "title",
                            "artist",
                            "album_artist",
                            "album",
                            "release_date",
                            "track_number",
                            "disc_number",
                            "mb_release_id",
                            "mb_recording_id",
                            "date_added",
                            "genre",
                            "label",
                            "album_id",
                            "display_title",
                            "display_album",
                            "display_album_artist",
                        ]
                        copy = ", ".join(c for c in new_cols if c in track_cols)
                        self._conn.execute(
                            f"INSERT INTO tracks_new ({copy}) SELECT {copy} FROM tracks"
                        )
                        self._conn.execute("DROP TABLE tracks")  # FK OFF -> no cascade
                        self._conn.execute("ALTER TABLE tracks_new RENAME TO tracks")
                        # Recreate the surviving index (tracks_sale_item_id_idx is
                        # intentionally NOT recreated — its column is gone).
                        self._conn.execute(
                            "CREATE INDEX IF NOT EXISTS tracks_album_idx"
                            " ON tracks(album_artist, album)"
                        )
                        # P0: child rows must be intact and referentially valid.
                        post = {
                            tbl: self._conn.execute(
                                f"SELECT COUNT(*) FROM {tbl}"
                            ).fetchone()[0]
                            for tbl in (
                                "track_sources",
                                "track_stats",
                                "playlist_tracks",
                            )
                        }
                        if post != pre:
                            raise RuntimeError(
                                f"child rows changed during rebuild: {pre} -> {post}"
                            )
                        bad = self._conn.execute("PRAGMA foreign_key_check").fetchall()
                        if bad:
                            # The only outbound FK is tracks.album_id -> albums(id);
                            # a dangling one (shouldn't occur under FK=ON writes) is
                            # repaired rather than bricking the upgrade.
                            self._conn.execute(
                                "UPDATE tracks SET album_id = NULL"
                                " WHERE album_id IS NOT NULL AND album_id NOT IN"
                                " (SELECT id FROM albums)"
                            )
                            if self._conn.execute(
                                "PRAGMA foreign_key_check"
                            ).fetchall():
                                raise RuntimeError("foreign_key_check still failing")
                        # Bump the version INSIDE the rebuild txn: a crash anywhere
                        # before COMMIT rolls back atomically to v50 (file_path
                        # intact) and retries; after COMMIT the gate no longer fires.
                        self._conn.execute("UPDATE schema_version SET version = 51")
                        self._conn.execute("COMMIT")
                        version = 51  # noqa: F841
                    except Exception:
                        self._conn.execute("ROLLBACK")
                        logger.exception(
                            "KAMP-552 v51 rebuild failed — rolled back; file_path"
                            " remains. Restore from the pre-v51 backup if needed."
                        )
                    finally:
                        self._conn.execute("PRAGMA foreign_keys=ON")
                        self._create_tracks_with_stats_view()

        if version == 51:
            # v51 -> v52 (KAMP-544): add albums.last_track_added_at — the
            # detection-time at which the album most recently gained a track, so a
            # pre-order that picks up a newly-released track re-surfaces at the top
            # of the "date added" sort (which now keys on
            # COALESCE(last_track_added_at, date_added)). Purely additive nullable
            # column — no FK rebuild. Backfill from date_added so existing albums
            # keep their current ordering until a sync bumps them. Idempotent via a
            # presence check.
            album_cols = {r[1] for r in self._conn.execute("PRAGMA table_info(albums)")}
            if "last_track_added_at" not in album_cols:
                self._conn.execute(
                    "ALTER TABLE albums ADD COLUMN last_track_added_at REAL"
                )
                # Backfill from date_added when present. Synthetic old-version DBs
                # in the migration tests may lack it; a NULL last_track_added_at is
                # fine (reads COALESCE it back to date_added / sort unaffected).
                if "date_added" in album_cols:
                    self._conn.execute(
                        "UPDATE albums SET last_track_added_at = date_added"
                    )
            self._conn.execute("UPDATE schema_version SET version = 52")
            self._conn.commit()
            version = 52

        if version == 52:
            # v52 -> v53 (KAMP-564): grow the KAMP-408 download_queue into a
            # persistent, platform-neutral state machine for the Downloads view.
            # Rebuild rather than ALTER: the old table keyed on the Bandcamp-specific
            # `sale_item_id`, but downloads are a general capability (other services
            # may follow), so identity becomes (provider, provider_item_id) — the
            # same generalization track_sources already uses. download_queue has no
            # foreign keys and nothing references it, so a plain create/copy/drop/
            # rename inside the migration transaction is safe (no FK-off dance).
            old_cols = {
                r[1] for r in self._conn.execute("PRAGMA table_info(download_queue)")
            }
            if "provider_item_id" not in old_cols:
                self._conn.execute("DROP TABLE IF EXISTS download_queue_v53")
                self._conn.execute("""
                    CREATE TABLE download_queue_v53 (
                        id               INTEGER PRIMARY KEY AUTOINCREMENT,
                        provider         TEXT    NOT NULL DEFAULT 'bandcamp',
                        provider_item_id TEXT    NOT NULL,
                        queued_at        REAL    NOT NULL DEFAULT (unixepoch()),
                        status           TEXT    NOT NULL DEFAULT 'queued',
                        position         INTEGER NOT NULL DEFAULT 0,
                        size_bytes       INTEGER,
                        size_is_estimate INTEGER NOT NULL DEFAULT 1,
                        error_text       TEXT,
                        album_name       TEXT,
                        album_artist     TEXT,
                        artwork_ref      TEXT,
                        UNIQUE (provider, provider_item_id)
                    )
                    """)
                # Copy existing rows: every pre-v53 item is a Bandcamp sale_item_id,
                # so provider='bandcamp' and provider_item_id=sale_item_id. Backfill
                # position from the old FIFO order (queued_at, then id) so replay
                # order is preserved; status defaults to 'queued'. Done in Python
                # (not ROW_NUMBER) to stay portable across shipped SQLite versions.
                old_rows = self._conn.execute(
                    "SELECT id, sale_item_id, queued_at FROM download_queue "
                    "ORDER BY queued_at ASC, id ASC"
                ).fetchall()
                for pos, row in enumerate(old_rows, start=1):
                    self._conn.execute(
                        "INSERT INTO download_queue_v53 "
                        "(id, provider, provider_item_id, queued_at, position) "
                        "VALUES (?, 'bandcamp', ?, ?, ?)",
                        (row[0], row[1], row[2], pos),
                    )
                self._conn.execute("DROP TABLE download_queue")
                self._conn.execute(
                    "ALTER TABLE download_queue_v53 RENAME TO download_queue"
                )
            self._conn.execute("UPDATE schema_version SET version = 53")
            self._conn.commit()
            version = 53

        if version == 53:
            # v53 -> v54 (KAMP-575): persist the Bandcamp download-page link on each
            # queue row so the download worker and size-backfill reuse it instead of
            # re-paginating the whole collection per item (which triggered 429s).
            # Unconstrained column → a plain ALTER is safe (no rebuild, unlike v53).
            # Presence-guarded so a re-run after a crash is idempotent.
            dq_cols = {
                r[1] for r in self._conn.execute("PRAGMA table_info(download_queue)")
            }
            if "redownload_url" not in dq_cols:
                self._conn.execute(
                    "ALTER TABLE download_queue ADD COLUMN redownload_url TEXT"
                )
            self._conn.execute("UPDATE schema_version SET version = 54")
            self._conn.commit()
            version = 54

        if version == 54:
            # v54 -> v55 (KAMP-582): per-track display artist override for
            # streaming tracks, sibling of display_title (v35). Unconstrained
            # column → plain ALTER; presence-guarded for idempotent re-runs.
            track_cols = {r[1] for r in self._conn.execute("PRAGMA table_info(tracks)")}
            if "display_artist" not in track_cols:
                self._conn.execute("ALTER TABLE tracks ADD COLUMN display_artist TEXT")
            self._conn.execute("UPDATE schema_version SET version = 55")
            self._conn.commit()
            version = 55

        if version == 55:
            # v55 -> v56 (KAMP-586): backfill the normalized genres/track_genres
            # tables (created empty by _DDL above) from the existing single-value
            # tracks.genre column. Old MP3 rows hold a " / "-joined composite from
            # the pre-586 reader, so split on " / " to recover the real values —
            # M4A/Vorbis rows were first-only so the split is a no-op there.
            # Guard on column presence: a synthetic partial-schema test DB may
            # predate the genre columns and has nothing to backfill (KAMP-552).
            _tcols = {r[1] for r in self._conn.execute("PRAGMA table_info(tracks)")}
            if "genre" in _tcols:
                for row in self._conn.execute(
                    "SELECT id, genre FROM tracks WHERE genre != ''"
                ).fetchall():
                    names = [
                        part.strip()
                        for part in str(row["genre"]).split(" / ")
                        if part.strip()
                    ]
                    self._set_track_genres(row["id"], names)
            # Recompute albums.genre as the DISTINCT union now that track_genres
            # is populated (SQLite forbids GROUP_CONCAT(DISTINCT x, sep), hence
            # the nested subquery).
            _acols = {r[1] for r in self._conn.execute("PRAGMA table_info(albums)")}
            if "genre" in _acols:
                self._conn.execute(
                    "UPDATE albums SET genre = COALESCE("
                    "  (SELECT GROUP_CONCAT(name, '; ') FROM"
                    "     (SELECT DISTINCT g.name FROM track_genres tg"
                    "        JOIN genres g ON g.id = tg.genre_id"
                    "        JOIN tracks t ON t.id = tg.track_id"
                    "      WHERE t.album_id = albums.id ORDER BY g.name COLLATE NOCASE)),"
                    "  '')"
                )
            self._conn.execute("UPDATE schema_version SET version = 56")
            self._conn.commit()
            version = 56

        if version == 56:
            # v56 -> v57 (KAMP-601): tracks_fts gains a genre column so free-text
            # search matches genre. FTS5 can't ALTER, so _rebuild_fts recreates
            # the table (genre is absent from it here) and reindexes, including
            # the denormalized tracks.genre — so "jazz" matches a track tagged
            # "Free Jazz". No data change beyond the index.
            self._rebuild_fts()
            self._conn.execute("UPDATE schema_version SET version = 57")
            self._conn.commit()
            version = 57

        if version == 57:
            # v57 -> v58 (KAMP-588): bandcamp_collection gains a keywords column
            # (JSON array of the album's Bandcamp tags). Unconstrained nullable
            # column, so a plain ADD COLUMN suffices (not the FK-aware rebuild);
            # the table is not projected through tracks_with_stats, so no
            # DROP-VIEW-first trap. Guard on presence for idempotency.
            _bccols = {
                r[1]
                for r in self._conn.execute("PRAGMA table_info(bandcamp_collection)")
            }
            if "keywords" not in _bccols:
                self._conn.execute(
                    "ALTER TABLE bandcamp_collection ADD COLUMN keywords TEXT"
                )
            self._conn.execute("UPDATE schema_version SET version = 58")
            self._conn.commit()
            version = 58

        if version == 58:
            # v58 -> v59 (KAMP-591): albums gains genres_enriched_at — the resume
            # checkpoint for the library-wide genre backfill. Unconstrained nullable
            # column → plain ADD COLUMN (the albums() query selects explicit columns,
            # so no view is affected). Presence-guarded for idempotency.
            _acols2 = {r[1] for r in self._conn.execute("PRAGMA table_info(albums)")}
            if "genres_enriched_at" not in _acols2:
                self._conn.execute(
                    "ALTER TABLE albums ADD COLUMN genres_enriched_at REAL"
                )
            self._conn.execute("UPDATE schema_version SET version = 59")
            self._conn.commit()
            version = 59

        if version == 59:
            # v59 -> v60 (KAMP-607): genre_merges table. The table itself is
            # created up front by _DDL (CREATE IF NOT EXISTS, so it already exists
            # on every DB by now); this step only records the version bump. New
            # empty table, no data backfill.
            self._conn.execute(
                "CREATE TABLE IF NOT EXISTS genre_merges ("
                " source TEXT NOT NULL,"
                " target_id INTEGER NOT NULL REFERENCES genres(id) ON DELETE CASCADE,"
                " UNIQUE (source COLLATE NOCASE))"
            )
            self._conn.execute("UPDATE schema_version SET version = 60")
            self._conn.commit()
            version = 60

        if version == 60:
            # v60 -> v61 (KAMP-645): discovery_items + discovery_events, the
            # foundation of the Discovery Crate epic. Both tables are created up
            # front by _DDL (CREATE IF NOT EXISTS, so they already exist by now);
            # this step only records the version bump. New empty tables, no data
            # backfill, and deliberately additive -- nothing here touches tracks,
            # albums or any existing column, so the KAMP-552 rebuild recipe does
            # not apply. Neither table is projected through tracks_with_stats
            # either, so the DROP-VIEW-before-ALTER trap that only reproduces on
            # CI's older SQLite is likewise not in play.
            self._conn.execute("UPDATE schema_version SET version = 61")
            self._conn.commit()
            version = 61

        if version == 61:
            # v61 -> v62 (KAMP-653): widen discovery_events.kind to accept
            # 'unwishlisted'. SQLite cannot ALTER a CHECK, so the table is rebuilt.
            #
            # Far simpler than the KAMP-552 recipe, and for one reason worth stating
            # so nobody copies that ceremony in here: discovery_events is a LEAF. It
            # references discovery_items, but nothing references it, so DROP TABLE
            # cascades to nothing and the foreign_keys=OFF dance is unnecessary.
            # _DDL already carries the widened CHECK, so a fresh DB never runs this.
            before = self._conn.execute(
                "SELECT COUNT(*) AS c FROM discovery_events"
            ).fetchone()["c"]
            self._conn.executescript(
                "CREATE TABLE discovery_events_new ("
                " id INTEGER PRIMARY KEY AUTOINCREMENT,"
                " item_id INTEGER NOT NULL"
                "   REFERENCES discovery_items(id) ON DELETE RESTRICT,"
                " provider TEXT NOT NULL DEFAULT 'bandcamp',"
                " provider_item_id TEXT NOT NULL DEFAULT '',"
                " kind TEXT NOT NULL,"
                " at REAL NOT NULL DEFAULT (unixepoch()),"
                " detail TEXT,"
                " CHECK (kind IN ('shown', 'previewed', 'wishlisted', 'url_copied',"
                "                 'dismissed', 'purchased', 'unwishlisted')));"
                # id copied verbatim: nothing keys on an event id today, but a
                # renumbering rebuild is exactly the kind of silent trap that only
                # surfaces once something does.
                " INSERT INTO discovery_events_new"
                "   (id, item_id, provider, provider_item_id, kind, at, detail)"
                " SELECT id, item_id, provider, provider_item_id, kind, at, detail"
                "   FROM discovery_events;"
                " DROP TABLE discovery_events;"
                " ALTER TABLE discovery_events_new RENAME TO discovery_events;"
                # DROP TABLE took the indexes with it.
                " CREATE INDEX IF NOT EXISTS discovery_events_item_idx"
                "   ON discovery_events(item_id);"
                " CREATE INDEX IF NOT EXISTS discovery_events_kind_at_idx"
                "   ON discovery_events(kind, at);"
            )
            after = self._conn.execute(
                "SELECT COUNT(*) AS c FROM discovery_events"
            ).fetchone()["c"]
            if after != before:  # pragma: no cover - defensive
                raise RuntimeError(
                    f"v62 rebuild lost events: {before} before, {after} after"
                )
            self._conn.execute("UPDATE schema_version SET version = 62")
            self._conn.commit()
            version = 62

        if version == 62:
            # v62 -> v63 (KAMP-682): collapse track sets duplicated by buying
            # the same release twice. No DDL at all — this is a row merge, so
            # the KAMP-552 foreign_keys=OFF rebuild ceremony does not apply.
            # The heal backs up first and leaves anything ambiguous alone; a
            # library with no re-purchases does nothing here.
            try:
                self._heal_repurchased_releases()
            except Exception as exc:  # pragma: no cover - defensive
                # A failed heal must never make the DB unopenable. The version
                # still advances: the duplicate is cosmetic, and the KAMP-682
                # ingest guard already stops it recurring.
                self._conn.rollback()
                logger.warning("KAMP-682 heal failed (%s); continuing", exc)
            rows = self._conn.execute("PRAGMA foreign_key_check").fetchall()
            if rows:  # pragma: no cover - defensive
                # foreign_key_check RETURNS rows, it does not raise.
                logger.warning(
                    "KAMP-682 heal: %d foreign key violation(s) after merge", len(rows)
                )
            self._conn.execute("UPDATE schema_version SET version = 63")
            self._conn.commit()
            version = 63

        if version == 63:
            # v63 -> v64 (KAMP-666): the bandcamp_wishlist table. Purely
            # additive — _DDL carries the CREATE, so a fresh DB already has it
            # and this only has to exist for the version ladder. No heal, no
            # data to migrate: the wishlist was in-memory before this, so there
            # is nothing on disk to convert, and the first walk populates it.
            self._conn.execute("UPDATE schema_version SET version = 64")
            self._conn.commit()
            version = 64

        if version == 64:
            # v64 -> v65 (KAMP-738): bandcamp_collection.art_id. Additive and
            # nullable, so no backfill — the next stream sync writes it from the
            # collection payload. Unconstrained column, so a plain ADD COLUMN is
            # correct here (the KAMP-552 rebuild ceremony is only for dropping
            # constrained ones).
            cols = {
                r[1]
                for r in self._conn.execute(
                    "PRAGMA table_info(bandcamp_collection)"
                ).fetchall()
            }
            if "art_id" not in cols:
                self._conn.execute(
                    "ALTER TABLE bandcamp_collection ADD COLUMN art_id INTEGER"
                )
            if "page_unfetchable_at" not in cols:
                self._conn.execute(
                    "ALTER TABLE bandcamp_collection"
                    " ADD COLUMN page_unfetchable_at REAL"
                )
            self._conn.execute("UPDATE schema_version SET version = 65")
            self._conn.commit()
            version = 65

        if version == 65:
            # v65 -> v66 (KAMP-814): Bandcamp's streaming limit. play_cap on the
            # wishlist row (NULL unknown, 0 off, n plays), free_download on a
            # source (a free-download track is never capped). Additive,
            # unconstrained, no backfill: the next album-page fetch writes both.
            # An older build ignores them, so a downgrade simply stops capping.
            wl_cols = {
                r[1] for r in self._conn.execute("PRAGMA table_info(bandcamp_wishlist)")
            }
            if "play_cap" not in wl_cols:
                self._conn.execute(
                    "ALTER TABLE bandcamp_wishlist ADD COLUMN play_cap INTEGER"
                )
            src_cols = {
                r[1] for r in self._conn.execute("PRAGMA table_info(track_sources)")
            }
            if "free_download" not in src_cols:
                self._conn.execute(
                    "ALTER TABLE track_sources"
                    " ADD COLUMN free_download INTEGER NOT NULL DEFAULT 0"
                )
            self._conn.execute("UPDATE schema_version SET version = 66")
            self._conn.commit()
            version = 66

        if version == 66:
            # v66 -> v67 (KAMP-840): tag provenance. _DDL already created
            # track_tag_sources and pending_tag_sources; this backfills every
            # existing track and field as import. Additive: no DDL on tracks,
            # so neither the KAMP-552 foreign_keys=OFF rebuild nor the
            # tracks_with_stats DROP-VIEW trap applies. Stays at 66 when the
            # backup or the backfill fails, and retries on the next open;
            # that is safe, because a missing row already reads as import.
            if self._backfill_tag_sources_v67():
                version = 67

        if version == 67:
            # v67 -> v68 (KAMP-841): the review store. Stays at 67 when the
            # backup or the DDL fails; every hook checks for the tables, and
            # the next store call or open retries.
            if self._migrate_curation_store():
                version = 68
        if version == 68:
            # v68 -> v69 (KAMP-845): accept's columns on curation_reviews.
            # Additive and nullable; stays at 68 when the backup or the
            # ALTER fails, and the store reads unavailable until it runs.
            if self._migrate_review_apply():
                version = 69  # noqa: F841
        if version >= 68:
            self._curation_tables_present()

    def _ensure_detail_columns(self) -> None:
        """KAMP-850's columns on ``tracks`` (v69 -> v70), or LibraryUpgradeError.

        Goes by which columns are there, not by the version. The ladder stays
        behind when a step can't run (no room for a backup at v66), and every
        upsert and read of this build needs these columns whatever the version
        says. For the same reason a failure here is not a warning: going on
        would fail on the first scan or listing with a bare SQL error.

        An older build that opens the library later ignores the columns. Its
        rescans don't update them, so an outside edit it picks up leaves a
        stale value here until the file changes again under this build. That
        is accepted: nothing tells this build that the other one ran.
        """
        conn = self._conn
        self._commit_leaked_transaction()
        if self._missing_detail_columns():
            if not self._backed_up_this_open and not self._backup_db(
                "KAMP-850 v70 detail columns"
            ):
                raise LibraryUpgradeError(
                    "Kamp could not back up the library before upgrading it,"
                    f" so it was left as it was: {self._db_path}"
                )
        elif conn.execute("SELECT version FROM schema_version").fetchone()[0] != 69:
            return
        try:
            conn.execute("BEGIN IMMEDIATE")
            # Read again under the lock: a peer may have finished meanwhile.
            for name in self._missing_detail_columns():
                conn.execute(
                    f"ALTER TABLE tracks ADD COLUMN {name} {_DETAIL_COLUMNS[name]}"
                )
            # Only from 69: a library stuck lower still owes its own steps.
            conn.execute("UPDATE schema_version SET version = 70 WHERE version = 69")
            conn.commit()
        except sqlite3.Error as exc:
            conn.rollback()
            if self._missing_detail_columns():
                raise LibraryUpgradeError(
                    f"The library could not be upgraded ({exc}): {self._db_path}"
                ) from exc
            logger.warning("KAMP-850: could not stamp v70 (%s)", exc)

    def _missing_detail_columns(self) -> list[str]:
        have = {r[1] for r in self._conn.execute("PRAGMA table_info(tracks)")}
        return [name for name in _DETAIL_COLUMNS if name not in have]

    def _create_artist_name_nocase_index(self) -> None:
        """Enforce case-insensitive uniqueness on artists.name (KAMP-545).

        Created here rather than in _DDL because _DDL runs before the v50 heal on
        an existing forked DB, where the index would fail on the duplicate rows.
        Defensive on IntegrityError (mirrors _create_sale_item_id_unique_index):
        an aborted migration would make the DB unopenable, which is far worse than
        a missing guard index — the NOCASE joins added in KAMP-545 still resolve
        linking deterministically without it.
        """
        if not self._conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='artists'"
        ).fetchone():  # pragma: no cover - artists always exists post-_DDL
            return
        try:
            self._conn.execute(
                "CREATE UNIQUE INDEX IF NOT EXISTS idx_artists_name_nocase"
                " ON artists(name COLLATE NOCASE)"
            )
        except sqlite3.IntegrityError:  # pragma: no cover - defensive
            logger.warning(
                "Could not create UNIQUE index on artists.name — case-variant"
                " artist rows remain; linking falls back to the NOCASE joins."
            )

    def _heal_case_variant_artists(self) -> bool:
        """Collapse artists rows differing only in case into one canonical row.

        For each ``LOWER(name)`` group with more than one row (KAMP-545):

        * pick a survivor — the casing of a linked ``bandcamp_collection.band_name``
          when any album in the group is Bandcamp-sourced (authoritative, and the
          casing a future sync would otherwise re-fork on), else the row owning the
          most albums (tie-break lowest id);
        * repoint every loser album onto the survivor, fold ``play_time``, delete
          the loser row;
        * best-effort, collision-guarded, normalize the survivor's album /
          track / ``band_name`` strings to the canonical casing.

        Backs up first. Returns True when it is safe to proceed to the version
        bump (nothing to do, or healed cleanly); False only when work was needed
        but the backup failed, so the migration retries on the next open.

        artists/albums/albums.artist_id are guaranteed present here — _migrate runs
        _DDL and the v36 migration before this block — so only band_name is checked
        (bandcamp_collection predates it until v19, and choosing the survivor casing
        from it requires the column).
        """
        bcc_cols = {
            r[1]
            for r in self._conn.execute(
                "PRAGMA table_info(bandcamp_collection)"
            ).fetchall()
        }
        has_band_name = "band_name" in bcc_cols

        groups = [
            [int(x) for x in r[0].split(",")]
            for r in self._conn.execute(
                "SELECT GROUP_CONCAT(id) FROM artists"
                " GROUP BY name COLLATE NOCASE HAVING COUNT(*) > 1"
            ).fetchall()
        ]
        if not groups:
            return True
        if not self._backup_db("KAMP-545 v50 case-variant artist heal"):
            return False
        try:
            for ids in groups:
                self._heal_artist_group(ids, has_band_name)
            self._rebuild_fts()  # album_artist changed on the normalized rows
            self._conn.commit()
            logger.info(
                "KAMP-545 heal: collapsed %d case-variant artist group(s)",
                len(groups),
            )
            return True
        except Exception:
            self._conn.rollback()
            logger.exception(
                "KAMP-545 heal failed — rolled back; retrying on next open."
                " Restore from the backup if needed."
            )
            return False

    def _heal_artist_group(self, ids: list[int], has_band_name: bool) -> None:
        """Merge one case-variant ``artists`` group (see _heal_case_variant_artists)."""
        placeholders = ",".join("?" * len(ids))
        counts = {aid: 0 for aid in ids}
        for r in self._conn.execute(
            f"SELECT artist_id, COUNT(*) AS n FROM albums"
            f" WHERE artist_id IN ({placeholders}) GROUP BY artist_id",
            ids,
        ).fetchall():
            counts[r["artist_id"]] = r["n"]

        # Canonical casing: prefer a linked Bandcamp band_name (the casing a future
        # sync would re-insert, so matching it prevents a re-fork); else the
        # survivor row's own name.
        canon: str | None = None
        if has_band_name:
            row = self._conn.execute(
                f"SELECT bc.band_name FROM albums a"
                f" JOIN bandcamp_collection bc ON bc.sale_item_id = a.sale_item_id"
                f" WHERE a.artist_id IN ({placeholders})"
                f"   AND a.sale_item_id IS NOT NULL AND TRIM(bc.band_name) != ''"
                f" ORDER BY a.id LIMIT 1",
                ids,
            ).fetchone()
            if row is not None:
                canon = row["band_name"].strip()

        # Survivor: the group row matching the canonical casing when we have one,
        # else the row owning the most albums (tie-break lowest id).
        survivor = min(ids, key=lambda aid: (-counts[aid], aid))
        if canon is not None:
            match = self._conn.execute(
                f"SELECT id FROM artists WHERE id IN ({placeholders})"
                f"   AND name = ? COLLATE NOCASE ORDER BY id LIMIT 1",
                ids + [canon],
            ).fetchone()
            if match is not None:
                survivor = match["id"]
        else:
            canon = self._conn.execute(
                "SELECT name FROM artists WHERE id = ?", (survivor,)
            ).fetchone()["name"]

        # 1. Fold each loser into the survivor: carry play_time, repoint albums,
        #    delete the loser row.
        for loser in (aid for aid in ids if aid != survivor):
            self._conn.execute(
                "UPDATE artists SET play_time = play_time"
                " + (SELECT IFNULL(play_time, 0) FROM artists WHERE id=?)"
                " WHERE id=?",
                (loser, survivor),
            )
            self._conn.execute(
                "UPDATE albums SET artist_id=? WHERE artist_id=?", (survivor, loser)
            )
            self._conn.execute("DELETE FROM artists WHERE id=?", (loser,))

        # 2. Rename the survivor row to the canonical casing. No collision is
        #    possible: every other row sharing this NOCASE name was just deleted.
        self._conn.execute("UPDATE artists SET name=? WHERE id=?", (canon, survivor))

        # 3. Normalize the survivor's album strings to the canonical casing.
        #    tracks.artist is deliberately left untouched so per-track artists on
        #    Various Artists albums survive. The collision check is defensive:
        #    UNIQUE(album_artist, album) is itself NOCASE, so a case-only rename
        #    never changes the key and cannot collide (unlike the whitespace-trim
        #    in KAMP-523's _merge_album_pair) — but we guard rather than risk
        #    aborting the whole migration on a malformed row.
        for a in self._conn.execute(
            "SELECT id, album, album_artist FROM albums WHERE artist_id=?",
            (survivor,),
        ).fetchall():
            if a["album_artist"] == canon:
                continue
            collision = self._conn.execute(
                "SELECT 1 FROM albums WHERE album_artist=? COLLATE NOCASE"
                "   AND album=? COLLATE NOCASE AND id!=?",
                (canon, a["album"], a["id"]),
            ).fetchone()
            if collision is not None:  # pragma: no cover - defensive (see above)
                logger.warning(
                    "KAMP-545 heal: album %d kept casing %r (canonical %r collides"
                    " with a distinct release)",
                    a["id"],
                    a["album_artist"],
                    canon,
                )
                continue
            self._conn.execute(
                "UPDATE albums SET album_artist=? WHERE id=?", (canon, a["id"])
            )
            self._conn.execute(
                "UPDATE tracks SET album_artist=? WHERE album_id=?", (canon, a["id"])
            )
            if has_band_name:
                self._conn.execute(
                    "UPDATE bandcamp_collection SET band_name=?"
                    " WHERE sale_item_id = (SELECT sale_item_id FROM albums WHERE id=?)"
                    "   AND sale_item_id IS NOT NULL",
                    (canon, a["id"]),
                )

    def _create_tracks_with_stats_view(self) -> None:
        """(Re)create the read-only ``tracks_with_stats`` view (KAMP-542/539).

        Projects the identity/catalog ``tracks`` columns straight through, and
        DERIVES the mutable per-track state from the child tables so the legacy
        ``tracks`` columns can be dropped (KAMP-539):

        - ``favorite``/``play_count``/``last_played`` shadow ``track_stats``.
        - ``ext``/``duration``/``embedded_art``/``file_mtime``/``is_available``/
          ``stream_url``/``stream_url_expires_at``/``source`` derive from the
          track's *preferred* ``track_sources`` row (``ps``), chosen by the same
          ordering as ``preferred_source``/``_eff_source`` (available first, then
          local file over stream, then lowest id). ``source`` maps the preferred
          source's ``kind`` file->'local'/stream->'bandcamp'.

        While a legacy column still exists each derived value COALESCEs back to it,
        so a track that lacks a child row (a pre-540 row or a bare test fixture)
        still reads its real value rather than a default; once 539 drops the
        column the fallback becomes the type default. Column names are identical
        pre- and post-drop, so ``_row_to_track`` and every ``SELECT *`` consumer
        are untouched by the drop.

        Read-only by construction: every writer (UPDATE/INSERT/upsert, the
        ``tracks_fts`` rowid join, the stat/source mirrors) stays on the base
        tables, whose ``id`` the view preserves so FTS rowid joins still resolve.

        Atomic (KAMP-873): every open runs this, in every spawn worker
        (pipeline, Bandcamp sync, Re-check). As two autocommit statements
        (``executescript``), concurrent opens interleaved: A dropped, B dropped
        and created, A's CREATE failed "already exists", and a reader on another
        connection could find no view between a DROP and its CREATE. A pipeline
        whose open failed ran with no index and wrote no pending provenance. One
        BEGIN IMMEDIATE serialises the rebuilds, and WAL readers keep the old
        view until COMMIT. Never ``executescript`` here: it COMMITs first, which
        is the race again. Callers must not hold a transaction (BEGIN raises);
        the open path goes through ``_rebuild_view_on_open``.
        """
        # The lock comes before the PRAGMA reads so a peer that migrates columns
        # can't change them between this read and this CREATE (a stale view).
        self._conn.execute("BEGIN IMMEDIATE")
        try:
            self._create_tracks_with_stats_view_locked()
            self._conn.commit()
        except BaseException:
            # Leave the connection outside a transaction: a leaked one holds
            # the write lock, and the next BEGIN IMMEDIATE on it raises.
            self._conn.rollback()
            raise

    def _commit_leaked_transaction(self) -> None:
        if self._conn.in_transaction:
            logger.warning(
                "KAMP-873: a migration step left a transaction open; committing it"
            )
            self._conn.commit()

    def _rebuild_view_on_open(self) -> None:
        """Rebuild the view during an open, committing a leaked transaction.

        ``executescript`` used to commit any transaction a migration step left
        open. With the atomic rebuild that leak would make BEGIN IMMEDIATE raise
        inside ``__init__`` and leave the user's DB unopenable, so the open
        keeps the old semantics with a warning (KAMP-873).
        """
        self._commit_leaked_transaction()
        self._create_tracks_with_stats_view()

    def _create_tracks_with_stats_view_locked(self) -> None:
        """DROP and CREATE the view; the caller holds the write transaction."""
        colset = {r[1] for r in self._conn.execute("PRAGMA table_info(tracks)")}
        # Derived name -> (SQL expression over ps/ts, SQL default once the legacy
        # tracks column is dropped in KAMP-539).
        per_source = {
            "ext": ("ps.ext", "''"),
            "duration": ("ps.duration", "0"),
            "embedded_art": ("ps.embedded_art", "0"),
            "file_mtime": ("ps.file_mtime", "NULL"),
            "is_available": ("ps.is_available", "1"),
            "stream_url": ("ps.stream_url", "NULL"),
            "stream_url_expires_at": ("ps.stream_url_expires_at", "NULL"),
            "source": (
                "CASE WHEN ps.kind = 'file' THEN 'local'"
                " WHEN ps.kind IS NOT NULL THEN 'bandcamp' END",
                "'local'",
            ),
            # KAMP-552: file_path/sale_item_id are dropped from tracks; the view
            # re-derives them from the preferred track_sources row so _row_to_track
            # and the in-memory Track keep a playback path + provenance id. These are
            # for DISPLAY/PLAYBACK only — every identity LOOKUP keys on
            # track_sources.uri/provider_item_id directly (the preferred-source pick
            # is availability-ordered and so read-time-unstable; never join on it).
            # COALESCE to '' so a source-less row yields '' not NULL (Path('') is safe).
            "file_path": ("ps.uri", "''"),
            # A purchase id only for a Bandcamp purchase (KAMP-810). A wishlist
            # source's provider_item_id is '<type><tralbum_id>', which read here
            # made a wishlist track look bought ('a55').
            "sale_item_id": (
                f"CASE WHEN ps.provider = '{WISHLIST_PROVIDER}' THEN NULL"
                " ELSE ps.provider_item_id END",
                "NULL",
            ),
        }
        stats = {
            "favorite": ("ts.favorite", "0"),
            "play_count": ("ts.play_count", "0"),
            "last_played": ("ts.last_played", "NULL"),
        }
        # KAMP-814: a wishlist track at its streaming limit reads as unavailable,
        # so every availability filter (the album and single-track queue
        # endpoints, play-files, the lookahead, the renderer's dimming) refuses
        # it with no code of its own. Bandcamp's rule: limits on, not a free
        # download, and complete plays >= the limit. Only once both columns
        # exist: this view is also built inside early migrations.
        src_cols = {
            r[1] for r in self._conn.execute("PRAGMA table_info(track_sources)")
        }
        wl_cols = {
            r[1] for r in self._conn.execute("PRAGMA table_info(bandcamp_wishlist)")
        }
        capped = (
            f"(ps.provider = '{WISHLIST_PROVIDER}' AND ps.free_download = 0"
            " AND EXISTS (SELECT 1 FROM bandcamp_wishlist w"
            "   WHERE w.tralbum_type || w.tralbum_id = ps.provider_item_id"
            "     AND w.play_cap > 0 AND COALESCE(ts.play_count, 0) >= w.play_cap))"
            if "free_download" in src_cols and "play_cap" in wl_cols
            else "0"
        )
        per_source["is_available"] = (
            f"CASE WHEN {capped} THEN 0 ELSE ps.is_available END",
            "1",
        )
        derived = {**per_source, **stats}
        # Identity/catalog passthrough columns keep their base-table order.
        cols = [r[1] for r in self._conn.execute("PRAGMA table_info(tracks)")]
        projected = [f"t.{c}" for c in cols if c not in derived]
        for name, (expr, default) in derived.items():
            fallback = f"t.{name}" if name in colset else default
            projected.append(f"COALESCE({expr}, {fallback}) AS {name}")
        # KAMP-810: a flag, not a filter. The queue, the resolver and playlists
        # must still read wishlist tracks; only "your library" readers skip them.
        # Older builds rebuild this view without it, so their search, Top Tracks
        # and stats show the tracks again on a downgrade. No data is touched.
        projected.append(
            f"CASE WHEN {_wishlist_only('t')} THEN 1 ELSE 0 END AS is_wishlist"
        )
        # Why it's unavailable, for the renderer's "buy to keep listening".
        projected.append(f"CASE WHEN {capped} THEN 1 ELSE 0 END AS is_capped")
        self._conn.execute("DROP VIEW IF EXISTS tracks_with_stats")
        self._conn.execute(
            "CREATE VIEW tracks_with_stats AS SELECT "
            + ", ".join(projected)
            + " FROM tracks t"
            " LEFT JOIN track_stats ts ON ts.track_id = t.id"
            " LEFT JOIN track_sources ps ON ps.id = ("
            "   SELECT s.id FROM track_sources s WHERE s.track_id = t.id"
            "   ORDER BY s.is_available DESC, (s.kind = 'file') DESC, s.id LIMIT 1"
            ")"
        )

    def _backup_db(self, label: str) -> bool:
        """Snapshot the live DB (incl. WAL) before a mutating heal; return success.

        Connection.backup copies consistently where a plain file copy could miss
        un-checkpointed WAL. Best-effort: on failure, log and return False so the
        caller can abort the mutation rather than run it without a restore point.

        The snapshot is stripped of credentials before it is closed (KAMP-748).
        `Connection.backup` is a page-level copy, so it carries freelist pages
        too -- meaning a backup taken any time after a plaintext credential
        existed can contain it even when the live row is already NULL. Backups
        are uniquely named and never pruned (KAMP-737), so every one of them is
        permanent. None of the nine existing `_backup_db` call sites is a
        credential path: the leak is the inverse, an unrelated migration heal
        snapshotting a database that happens to hold a live credential row.

        Scrubbing the destination rather than skipping the backup is deliberate.
        KAMP-737's forensics worked only because a `.bak-*` had survived, and
        the docstring contract above is that callers abort without a restore
        point -- so "don't take the backup" would disable heals. A restore point
        does not need the credential: the keychain has it, and if it does not,
        the user logs in again.
        """
        ts = _time.strftime("%Y%m%d-%H%M%S")
        backup_path = self._db_path.with_name(f"{self._db_path.name}.bak-{ts}")
        # KAMP-841: two heals in one open can run within one second, and
        # connect() + backup() onto an existing name overwrites the earlier
        # restore point. Never reuse a name.
        n = 2
        while backup_path.exists():
            backup_path = self._db_path.with_name(f"{self._db_path.name}.bak-{ts}-{n}")
            n += 1
        try:
            # Create under the same restrictive umask _make_conn uses, so the
            # snapshot is 0600 rather than inheriting the ambient umask (which
            # yields 0644 under the common 022).
            old_umask = os.umask(0o077)
            try:
                dest = sqlite3.connect(str(backup_path))
            finally:
                os.umask(old_umask)
            with dest:
                self._conn.backup(dest)
            # NULL then VACUUM: NULL unlinks the value, VACUUM is what removes
            # the bytes, including any the page-level copy brought over in
            # freed pages. secure_delete on the destination is not enough --
            # it cannot reach pages that were already free in the source.
            dest.execute("UPDATE sessions SET session_json = NULL")
            dest.commit()
            # The copy inherits the source's WAL mode, so the scrub above and
            # the VACUUM below would land in a `.bak-*-wal` sidecar beside the
            # snapshot -- putting the credential right back next to the file we
            # just cleaned. Switching the snapshot to a rollback journal keeps
            # it a single self-contained file, and incidentally fixes the
            # KAMP-737 complaint that a WAL-mode backup needs `immutable=1` to
            # open because it has no `-shm` beside it.
            dest.execute("PRAGMA journal_mode=DELETE")
            dest.execute("VACUUM")
            dest.commit()
            dest.close()
            # Switching to a rollback journal removes the `-wal` but leaves the
            # `-shm` that the inherited WAL mode created. It holds page numbers
            # and hashes rather than page content, so it is not a leak, but a
            # snapshot should be a single file -- the stray sidecar is what
            # makes a `.bak-*` awkward to open later.
            for suffix in ("-wal", "-shm"):
                backup_path.with_name(backup_path.name + suffix).unlink(missing_ok=True)
            # Enforce the mode rather than trusting the umask dance above.
            backup_path.chmod(stat.S_IRUSR | stat.S_IWUSR)
            logger.info(
                "%s: backed up library to %s (credentials stripped)",
                label,
                backup_path,
            )
            self._backed_up_this_open = True
            return True
        except Exception as exc:  # pragma: no cover - backup is best-effort
            logger.warning("%s: backup failed (%s); skipping heal", label, exc)
            return False

    # ------------------------------------------------------------------
    # Tag provenance (KAMP-840)
    # ------------------------------------------------------------------

    def _backfill_tag_sources_v67(self) -> bool:
        """Backfill import for every track and field; bump to 67. True when bumped.

        The KAMP-552 recipe for a data step: presence check, backup first,
        then one ``BEGIN IMMEDIATE`` transaction that holds both the inserts
        and the version bump, so a crash rolls back to 66 as a whole.
        """
        self._conn.commit()
        needs = self._conn.execute(
            "SELECT 1 FROM tracks t WHERE NOT EXISTS"
            " (SELECT 1 FROM track_tag_sources s WHERE s.track_id = t.id) LIMIT 1"
        ).fetchone()
        if needs is None:
            self._conn.execute("UPDATE schema_version SET version = 67")
            self._conn.commit()
            return True
        if not self._backup_db("KAMP-840 v67 tag provenance backfill"):
            return False
        try:
            self._conn.execute("BEGIN IMMEDIATE")
            for name in CORE_TAG_FIELDS:
                self._insert_import_sources(name)
            self._conn.execute("UPDATE schema_version SET version = 67")
            self._conn.commit()
        except Exception as exc:
            self._conn.rollback()
            logger.warning(
                "KAMP-840 tag provenance backfill failed (%s); staying at v66", exc
            )
            return False
        return True

    def _insert_import_sources(self, name: str) -> None:
        """One field of the v67 backfill; INSERT OR IGNORE keeps it idempotent."""
        self._conn.execute(
            "INSERT OR IGNORE INTO track_tag_sources (track_id, field, source)"
            " SELECT id, ?, 'import' FROM tracks",
            (name,),
        )

    def tag_sources(self, track_id: int) -> dict[str, TagSource]:
        """The source of each tag field of *track_id*; a missing row is import."""
        return self.tag_sources_for([track_id])[track_id]

    def tag_sources_for(
        self, track_ids: "Iterable[int]"
    ) -> dict[int, dict[str, TagSource]]:
        """:meth:`tag_sources` for many tracks, every field filled in."""
        ids = list(dict.fromkeys(track_ids))
        out: dict[int, dict[str, TagSource]] = {
            tid: {f: "import" for f in TAG_FIELDS} for tid in ids
        }
        for chunk in _chunks(ids):
            ph = ",".join("?" * len(chunk))
            for r in self._conn.execute(
                "SELECT track_id, field, source FROM track_tag_sources"
                f" WHERE track_id IN ({ph})",
                chunk,
            ):
                if r["field"] in out[r["track_id"]]:
                    out[r["track_id"]][r["field"]] = parse_source(r["source"])
        return out

    def _record_tag_sources(
        self, changes: "TagSourceChanges", *, keep_user: bool = False
    ) -> None:
        """Write *changes* (track id -> {field: source}). Caller commits.

        Runs inside the caller's transaction, so an edit and its record land
        together. A track that no longer exists is skipped rather than
        tripping the foreign key. *keep_user* leaves a protected value
        (``user``, or a source this build doesn't know) as it is: the rule
        for a change Kamp did not make.
        """
        params = [
            (tid, name, source, tid)
            for tid, fields in changes.items()
            for name, source in fields.items()
            if name in TAG_FIELDS
        ]
        if not params:
            return
        # The WHERE on the SELECT is required, not decoration: without it
        # SQLite parses `ON CONFLICT` after `INSERT ... SELECT` as part of
        # the SELECT's join syntax. It also skips a vanished track.
        guard = (
            " WHERE track_tag_sources.source IN ('import', 'heuristic', 'mb')"
            if keep_user
            else ""
        )
        self._conn.executemany(
            "INSERT INTO track_tag_sources (track_id, field, source)"
            " SELECT ?, ?, ? WHERE EXISTS (SELECT 1 FROM tracks WHERE id = ?)"
            " ON CONFLICT (track_id, field) DO UPDATE SET source = excluded.source"
            + guard,
            params,
        )

    def add_pending_tag_sources(
        self, entries: "Iterable[tuple[Path | str, str, TagSource]]"
    ) -> int:
        """Leave (file, field, source) for the scan that re-reads the file. Commits.

        Call BEFORE writing or moving the file (see the pending_tag_sources
        DDL). A later row for the same (uri, field) replaces an earlier one.
        Returns the number of rows written.
        """
        n = self._insert_pending_tag_sources(entries)
        if n:
            self._conn.commit()
        return n

    def _insert_pending_tag_sources(
        self, entries: "Iterable[tuple[Path | str, str, TagSource]]"
    ) -> int:
        """:meth:`add_pending_tag_sources` in the caller's transaction."""
        now = _time.time()
        params = [
            (_pending_uri_key(path), name, source, now)
            for path, name, source in entries
            if name in TAG_FIELDS
        ]
        if params:
            self._conn.executemany(
                "INSERT OR REPLACE INTO pending_tag_sources"
                " (uri, field, source, created_at) VALUES (?, ?, ?, ?)",
                params,
            )
        return len(params)

    def discard_pending_tag_sources(
        self, entries: "Iterable[tuple[Path | str, str]]"
    ) -> None:
        """Drop pending rows for writes that did not happen. Commits."""
        params = [(_pending_uri_key(path), name) for path, name in entries]
        if params:
            self._conn.executemany(
                "DELETE FROM pending_tag_sources WHERE uri = ? AND field = ?", params
            )
            self._conn.commit()

    def sweep_stale_pending_tag_sources(
        self, max_age: float = PENDING_TAG_SOURCE_TTL
    ) -> int:
        """Delete pending rows older than *max_age* seconds; the number deleted."""
        cur = self._conn.execute(
            "DELETE FROM pending_tag_sources WHERE created_at < ?",
            (_time.time() - max_age,),
        )
        self._conn.commit()
        return cur.rowcount

    def _take_pending_tag_sources(
        self, uris: "Iterable[str]"
    ) -> dict[str, dict[str, TagSource]]:
        """Consume the pending rows of *uris*: {NFC uri: {field: source}}.

        Every row of a uri that is being re-read is deleted, used or not, so
        a row can never wait for a later, unrelated change. Rows past the
        TTL are deleted and not returned. Runs in the caller's transaction.
        """
        keys = list(dict.fromkeys(_pending_uri_key(u) for u in uris))
        out: dict[str, dict[str, TagSource]] = {}
        cutoff = _time.time() - PENDING_TAG_SOURCE_TTL
        found: list[str] = []
        for chunk in _chunks(keys):
            ph = ",".join("?" * len(chunk))
            for r in self._conn.execute(
                "SELECT uri, field, source, created_at FROM pending_tag_sources"
                f" WHERE uri IN ({ph})",
                chunk,
            ):
                found.append(r["uri"])
                if r["created_at"] >= cutoff:
                    out.setdefault(r["uri"], {})[r["field"]] = parse_source(r["source"])
        if found:
            self._conn.executemany(
                "DELETE FROM pending_tag_sources WHERE uri = ?",
                [(u,) for u in dict.fromkeys(found)],
            )
        return out

    def _tag_values(
        self,
        track_ids: "Sequence[int]",
        fields: "Sequence[str]" = CORE_TAG_FIELDS,
    ) -> dict[int, tuple[Any, ...]]:
        """The *fields* columns of *track_ids*, in that order.

        A detail column nothing has read yet (NULL) is given as blank, so a
        first read that finds nothing is not a change.
        """
        out: dict[int, tuple[Any, ...]] = {}
        cols = ", ".join(fields)
        for chunk in _chunks(list(track_ids)):
            ph = ",".join("?" * len(chunk))
            for r in self._conn.execute(
                f"SELECT id, {cols} FROM tracks WHERE id IN ({ph})", chunk
            ):
                out[r["id"]] = tuple(
                    r[f] if r[f] is not None else DETAIL_BLANKS.get(f) for f in fields
                )
        return out

    def _record_scanned_tag_sources(
        self,
        new_ids: dict[str, int],
        before: dict[int, tuple[Any, ...]],
        uris_of: dict[int, list[str]],
    ) -> dict[int, list[str]]:
        """The scanner's provenance step, inside ``_upsert_many``'s transaction.

        Returns the existing tracks whose TAG_FIELDS changed in this upsert
        (track id -> field names), for the review store's stale check.

        *new_ids* maps each new track's uri to its id; *before* holds the
        existing tracks' TAG_FIELDS values from before this upsert wrote
        them, and *uris_of* the uris this upsert re-read for each. The
        comparison is DB to DB (before and after this upsert), so reader
        differences between formats can't show up as changes. A field that
        did not change writes nothing, so a rescan that only bumped an mtime
        executes no statement against track_tag_sources.
        """
        pending = self._take_pending_tag_sources(
            list(new_ids) + [u for uris in uris_of.values() for u in uris]
        )
        changes: dict[int, dict[str, TagSource]] = {}
        # A new track's field takes the writer's source only if it holds a
        # value: a blank one is not anything the writer put there. (The MP3
        # writer stores the recording id in a frame the scanner doesn't read,
        # so "mb" would otherwise sit on an empty mb_recording_id.)
        new_values = self._tag_values(list(new_ids.values()), TAG_FIELDS)
        for uri, tid in new_ids.items():
            mine = pending.get(_pending_uri_key(uri), {})
            values = dict(zip(TAG_FIELDS, new_values.get(tid, ())))
            sources: dict[str, TagSource] = {
                f: (mine.get(f, "import") if values.get(f) else "import")
                for f in TAG_FIELDS
            }
            # A missing row reads as import. The detail fields (KAMP-850) rely
            # on that: 13 more rows a track would triple the table for nothing.
            changes[tid] = {
                f: source
                for f, source in sources.items()
                if source != "import" or f in CORE_TAG_FIELDS
            }
        if changes:
            # A new track has no row yet, so there is nothing to protect.
            self._record_tag_sources(changes)
        after = self._tag_values(list(before), TAG_FIELDS)
        changed: dict[int, list[str]] = {}
        for tid, old in before.items():
            new = after.get(tid)
            if new is None:
                continue
            names = [f for f, a, b in zip(TAG_FIELDS, old, new) if a != b]
            if names:
                changed[tid] = names
        if not changed:
            return changed
        current = self.tag_sources_for(changed)
        updates: dict[int, dict[str, TagSource]] = {}
        for tid, names in changed.items():
            written: dict[str, TagSource] = {}
            for uri in uris_of.get(tid, []):
                written.update(pending.get(_pending_uri_key(uri), {}))
            for name in names:
                # An outside edit must overwrite a detail field's mb or
                # heuristic row with import: no row is not the same as one left.
                source = scanned_source(current[tid][name], written.get(name))
                if source is not None and source != current[tid][name]:
                    updates.setdefault(tid, {})[name] = source
        self._record_tag_sources(updates)
        return changed

    def _record_edit_tag_sources(
        self,
        tag_sources: "TagSourceChanges | None",
        track_ids: "Iterable[int]" = (),
    ) -> None:
        """An edit's provenance and its review stale check, in one transaction.

        Every mutator that changes a tag column calls this, not
        ``_record_tag_sources``. The stale check is keyed on the tracks the
        mutator touched, never on *tag_sources*: the scanner's moved-by-MBID
        ``move_track`` passes no sources when the old title was ``user``,
        yet the title column still changes (KAMP-841 review F2). A merge is
        not an edit and keeps calling ``_record_tag_sources``.
        """
        changes = tag_sources or {}
        self._record_tag_sources(changes)
        self._note_review_tag_changes([*track_ids, *changes], honour_expected=False)

    # ------------------------------------------------------------------
    # Review store (KAMP-841)
    # ------------------------------------------------------------------

    def _curation_tables_present(self) -> bool:
        """Whether the review tables exist; cached once they do.

        Read from sqlite_master, not from "this open migrated": a peer process
        can create them after this one opened without them (review F7), and
        the migration heals call merge helpers long before v68.
        """
        if self._curation_ready:
            return True
        self._curation_ready = (
            self._curation_tables_exist() and self._review_apply_columns_present()
        )
        return self._curation_ready

    def _curation_tables_exist(self) -> bool:
        """The three v68 tables, with or without v69's columns."""
        n = self._conn.execute(
            "SELECT COUNT(*) FROM sqlite_master WHERE type = 'table'"
            " AND name IN (?, ?, ?)",
            _CURATION_TABLES,
        ).fetchone()[0]
        return bool(n == len(_CURATION_TABLES))

    def _review_apply_columns_present(self) -> bool:
        cols = {r[1] for r in self._conn.execute("PRAGMA table_info(curation_reviews)")}
        return set(_REVIEW_V69_COLUMNS) <= cols

    def _migrate_review_apply(self) -> bool:
        """v68 -> v69: presence check, backup, one BEGIN IMMEDIATE. True at 69.

        The KAMP-841 recipe: no backup when the columns are already there
        (a fresh v68 step creates them) or when this open already took one,
        and the version is re-read inside the lock.
        """
        self._conn.commit()
        if not self._review_apply_columns_present():
            if not self._backed_up_this_open and not self._backup_db(
                "KAMP-845 v69 review accept"
            ):
                return False
        try:
            self._conn.execute("BEGIN IMMEDIATE")
            row = self._conn.execute("SELECT version FROM schema_version").fetchone()
            if row is not None and row[0] == 68:
                cols = {
                    r[1]
                    for r in self._conn.execute("PRAGMA table_info(curation_reviews)")
                }
                for name in _REVIEW_V69_COLUMNS:
                    if name not in cols:
                        self._conn.execute(
                            f"ALTER TABLE curation_reviews ADD COLUMN {name} TEXT"
                        )
                self._conn.execute("UPDATE schema_version SET version = 69")
            self._conn.commit()
        except Exception as exc:
            self._conn.rollback()
            logger.warning("KAMP-845 review accept migration failed (%s); at v68", exc)
            return False
        return self._review_apply_columns_present()

    def _migrate_curation_store(self) -> bool:
        """v67 -> v68: presence check, backup, one BEGIN IMMEDIATE. True at 68.

        The KAMP-552 recipe. The backup is skipped when this open already
        took one (840's backfill, a heal): both would be named for the same
        second, and the later one would overwrite the earlier restore point.
        The version is re-read inside the lock, so a peer that migrated in
        the meantime leaves nothing to do.
        """
        self._conn.commit()
        if not self._curation_tables_exist():
            if not self._backed_up_this_open and not self._backup_db(
                "KAMP-841 v68 review store"
            ):
                return False
        try:
            self._conn.execute("BEGIN IMMEDIATE")
            row = self._conn.execute("SELECT version FROM schema_version").fetchone()
            if row is not None and row[0] == 67:
                for statement in _CURATION_REVIEW_DDL:
                    self._conn.execute(statement)
                self._conn.execute("UPDATE schema_version SET version = 68")
            self._conn.commit()
        except Exception as exc:
            self._conn.rollback()
            logger.warning("KAMP-841 review store migration failed (%s); at v67", exc)
            return False
        return self._curation_tables_exist()

    def _require_store(self) -> None:
        """Raise ReviewStoreUnavailable unless the tables and columns exist.

        Retries the v68 and v69 steps lazily when this open could not run
        them (a backup failed, or it lost a race), so a long-lived process
        is not left without the store.
        """
        if self._curation_tables_present():
            return
        if not self._conn.in_transaction:
            row = self._conn.execute("SELECT version FROM schema_version").fetchone()
            if row is not None and row[0] == 67 and self._migrate_curation_store():
                row = (68,)
            if row is not None and row[0] == 68 and self._migrate_review_apply():
                # Only stamps v70: this open already added the columns.
                self._ensure_detail_columns()
        if not self._curation_tables_present():
            raise ReviewStoreUnavailable(
                "the review store is not available yet (the v68/v69 step has not run)"
            )

    def _review_changed(self) -> None:
        self._local.review_dirty = True

    def _flush_review_notice(self) -> None:
        """Call on_review_changed once, after the commit that changed a review."""
        if not getattr(self._local, "review_dirty", False):
            return
        self._local.review_dirty = False
        callback = self.on_review_changed
        if callback is None:
            return
        try:
            callback()
        except Exception:  # pragma: no cover - a notifier must never break a write
            logger.warning("on_review_changed failed", exc_info=True)

    def _drop_review_notice(self) -> None:
        """Forget a pending notice: its transaction rolled back."""
        self._local.review_dirty = False

    def _current_track_hashes(self, track_ids: "Iterable[int]") -> dict[int, str]:
        values = self._tag_values(list(dict.fromkeys(track_ids)))
        return {
            tid: cr.track_state_hash(dict(zip(CORE_TAG_FIELDS, row)))
            for tid, row in values.items()
        }

    def _active_memberships(self, track_ids: "Iterable[int]") -> list[sqlite3.Row]:
        """Membership rows of *track_ids* in any review that is not resolved.

        ``!= 'resolved'`` rather than a list of statuses: an unknown status
        reads as stale, so it is active too.
        """
        rows: list[sqlite3.Row] = []
        for chunk in _chunks(list(dict.fromkeys(track_ids))):
            ph = ",".join("?" * len(chunk))
            rows.extend(
                self._conn.execute(
                    "SELECT m.review_id, m.track_id, m.state_hash, m.expected_hash,"
                    " r.status, r.undo_claimed_at"
                    " FROM curation_review_tracks m"
                    " JOIN curation_reviews r ON r.id = m.review_id"
                    f" WHERE m.track_id IN ({ph}) AND r.status != ?",
                    (*chunk, cr.RESOLVED),
                ).fetchall()
            )
        return rows

    def _note_review_tag_changes(
        self, track_ids: "Iterable[int]", *, honour_expected: bool
    ) -> None:
        """Mark stale the active reviews whose members' tag state moved.

        Runs in the caller's transaction. A member whose state equals the
        ``expected_hash`` its own review's undo left (while that undo's claim
        is live) is re-baselined instead: that write was this review's, not
        an outside change (review F5). Any other change, by the user, another
        tool or another Kamp writer (Re-check, the pipeline), marks stale.
        A resolved review keeps its status; undo's per-field check protects
        it. The scan path honours the expected state; an edit never does.
        """
        ids = list(dict.fromkeys(track_ids))
        if not ids or not self._curation_tables_present():
            return
        members = self._active_memberships(ids)
        if not members:
            return
        current = self._current_track_hashes(m["track_id"] for m in members)
        claim_floor = _time.time() - UNDO_CLAIM_TTL
        stale: set[int] = set()
        rebased: set[int] = set()
        for m in members:
            now = current.get(m["track_id"])
            if now is None or now == m["state_hash"]:
                continue
            claimed = m["undo_claimed_at"] is not None and (
                m["undo_claimed_at"] >= claim_floor
            )
            if honour_expected and claimed and m["expected_hash"] == now:
                self._conn.execute(
                    "UPDATE curation_review_tracks SET state_hash = ?,"
                    " expected_hash = NULL WHERE review_id = ? AND track_id = ?",
                    (now, m["review_id"], m["track_id"]),
                )
                rebased.add(m["review_id"])
                continue
            stale.add(m["review_id"])
        self._refresh_review_hashes(rebased)
        self._mark_reviews_stale(stale)

    def _mark_reviews_stale(self, review_ids: "Iterable[int]") -> None:
        ids = sorted(set(review_ids))
        if not ids:
            return
        ph = ",".join("?" * len(ids))
        cur = self._conn.execute(
            f"UPDATE curation_reviews SET status = ?, updated_at = ?"
            f" WHERE id IN ({ph}) AND status IN (?, ?)",
            (cr.STALE, _time.time(), *ids, cr.OPEN, cr.DISMISSED),
        )
        if cur.rowcount:
            self._review_changed()

    def _refresh_review_hashes(self, review_ids: "Iterable[int]") -> None:
        """Recompute each review's album hash from its stored track hashes."""
        for rid in sorted(set(review_ids)):
            per_track = {
                r[0]: r[1]
                for r in self._conn.execute(
                    "SELECT track_id, state_hash FROM curation_review_tracks"
                    " WHERE review_id = ?",
                    (rid,),
                )
            }
            self._conn.execute(
                "UPDATE curation_reviews SET state_hash = ? WHERE id = ?",
                (cr.album_state_hash(per_track), rid),
            )

    def _rebaseline_review_tracks(self, track_ids: "Iterable[int]") -> None:
        """Take *track_ids*' current state as their active reviews' baseline.

        For Kamp's own writes that are not edits: a merge (identity fields
        COALESCE-filled from the loser) and the Bandcamp date backfill. Without
        it the open sweep would later read them as outside changes (review F3).
        """
        ids = list(dict.fromkeys(track_ids))
        if not ids or not self._curation_tables_present():
            return
        members = self._active_memberships(ids)
        if not members:
            return
        current = self._current_track_hashes(m["track_id"] for m in members)
        rebased: set[int] = set()
        for m in members:
            now = current.get(m["track_id"])
            if now is not None and now != m["state_hash"]:
                self._conn.execute(
                    "UPDATE curation_review_tracks SET state_hash = ?"
                    " WHERE review_id = ? AND track_id = ?",
                    (now, m["review_id"], m["track_id"]),
                )
                rebased.add(m["review_id"])
        self._refresh_review_hashes(rebased)

    def _album_size(self, review_id: int) -> int:
        """Tracks in the albums the review's members belong to (wishlist aside)."""
        return int(
            self._conn.execute(
                "SELECT COUNT(*) FROM tracks WHERE album_id IN ("
                " SELECT DISTINCT t.album_id FROM curation_review_tracks m"
                " JOIN tracks t ON t.id = m.track_id"
                " WHERE m.review_id = ? AND t.album_id IS NOT NULL)",
                (review_id,),
            ).fetchone()[0]
        )

    def _grown_reviews(self, review_ids: "Iterable[int]") -> set[int]:
        """Reviews whose members' albums now hold more tracks than at save.

        A downloaded missing track or a bonus track makes the stored evidence
        ("Incomplete tracklist") wrong, so the row is stale (review F15).
        """
        grown: set[int] = set()
        for rid in sorted(set(review_ids)):
            row = self._conn.execute(
                "SELECT album_track_count FROM curation_reviews WHERE id = ?", (rid,)
            ).fetchone()
            if row is not None and self._album_size(rid) > row[0]:
                grown.add(rid)
        return grown

    def _check_review_growth(self, album_ids: "Iterable[int | None]") -> None:
        """Mark stale the open/dismissed reviews of *album_ids* that grew."""
        ids = sorted({a for a in album_ids if a is not None})
        if not ids or not self._curation_tables_present():
            return
        ph = ",".join("?" * len(ids))
        candidates = [
            r[0]
            for r in self._conn.execute(
                "SELECT DISTINCT m.review_id FROM curation_review_tracks m"
                " JOIN tracks t ON t.id = m.track_id"
                " JOIN curation_reviews r ON r.id = m.review_id"
                f" WHERE t.album_id IN ({ph}) AND r.status IN (?, ?)",
                (*ids, cr.OPEN, cr.DISMISSED),
            )
        ]
        self._mark_reviews_stale(self._grown_reviews(candidates))

    def _sweep_review_staleness(self) -> None:
        """At open: mark stale what changed while no hook ran.

        Edits made by an older build, writers that record nothing, an album
        that grew. Honours a live undo's expected state, so a peer process
        opening mid-undo doesn't stale the row under it.
        """
        if not self._curation_tables_present():
            return
        rows = self._conn.execute(
            "SELECT m.review_id, m.track_id FROM curation_review_tracks m"
            " JOIN curation_reviews r ON r.id = m.review_id"
            " WHERE r.status IN (?, ?)",
            (cr.OPEN, cr.DISMISSED),
        ).fetchall()
        if not rows:
            return
        self._conn.execute("BEGIN IMMEDIATE")
        try:
            self._note_review_tag_changes(
                [r["track_id"] for r in rows], honour_expected=True
            )
            self._mark_reviews_stale(
                self._grown_reviews({r["review_id"] for r in rows})
            )
            self._conn.commit()
        except Exception:
            self._conn.rollback()
            self._drop_review_notice()
            raise
        self._flush_review_notice()

    def _repoint_review_refs(self, loser_id: int, survivor_id: int) -> None:
        """A merge moves the loser's review membership and history (KAMP-841).

        One track, one active review (review F4):
        - both in the same review: the review now has one track fewer, and
          nothing about its tags changed, so it shrinks and stays as it is;
        - the survivor already in another active review: the loser's review
          loses the track and is stale (its evidence counted a track that is
          now someone else's);
        - otherwise the membership moves to the survivor. Its stored hash is
          the loser's until _merge_track_into re-baselines the survivor.
        Change rows follow the track for every review, resolved ones too.
        """
        if not self._curation_tables_present():
            return
        c = self._conn

        def active_reviews(tid: int) -> set[int]:
            return {m["review_id"] for m in self._active_memberships([tid])}

        mine = active_reviews(loser_id)
        theirs = active_reviews(survivor_id)
        for rid in sorted(mine):
            if rid in theirs:
                c.execute(
                    "DELETE FROM curation_review_tracks"
                    " WHERE review_id = ? AND track_id = ?",
                    (rid, loser_id),
                )
                c.execute(
                    "UPDATE curation_reviews SET track_count = track_count - 1,"
                    " album_track_count = MAX(album_track_count - 1, 0)"
                    " WHERE id = ?",
                    (rid,),
                )
            elif theirs:
                c.execute(
                    "DELETE FROM curation_review_tracks"
                    " WHERE review_id = ? AND track_id = ?",
                    (rid, loser_id),
                )
                self._mark_reviews_stale([rid])
        c.execute(
            "UPDATE OR IGNORE curation_review_tracks SET track_id = ?"
            " WHERE track_id = ?",
            (survivor_id, loser_id),
        )
        c.execute("DELETE FROM curation_review_tracks WHERE track_id = ?", (loser_id,))
        c.execute(
            "UPDATE OR IGNORE curation_review_changes SET track_id = ?"
            " WHERE track_id = ?",
            (survivor_id, loser_id),
        )
        c.execute("DELETE FROM curation_review_changes WHERE track_id = ?", (loser_id,))

    # ---- reading

    def _review_row(self, review_id: int) -> sqlite3.Row | None:
        row: sqlite3.Row | None = self._conn.execute(
            "SELECT * FROM curation_reviews WHERE id = ?", (review_id,)
        ).fetchone()
        return row

    def _review_members(self, review_id: int) -> list[int]:
        # The JOIN matters on a connection with foreign keys off (a raw
        # sqlite3 tool): a member whose track is gone must not count.
        return [
            r[0]
            for r in self._conn.execute(
                "SELECT m.track_id FROM curation_review_tracks m"
                " JOIN tracks t ON t.id = m.track_id"
                " WHERE m.review_id = ? ORDER BY m.track_id",
                (review_id,),
            )
        ]

    def _review_changes(self, review_id: int) -> list[cr.ReviewChange]:
        return [
            cr.ReviewChange(
                track_id=r["track_id"],
                field=r["field"],
                previous=json.loads(r["previous_json"]),
                new=json.loads(r["new_json"]),
                previous_source=r["previous_source"],
                undone_at=r["undone_at"],
            )
            for r in self._conn.execute(
                "SELECT * FROM curation_review_changes WHERE review_id = ?"
                " ORDER BY track_id, field",
                (review_id,),
            )
        ]

    def _effective_status(self, row: sqlite3.Row, members: int) -> str:
        """The stored status, except that a row missing members reads stale."""
        status = cr.parse_status(row["status"])
        if status in cr.ACTIVE_STATUSES and members < row["track_count"]:
            return cr.STALE
        return status

    def _review_from_row(self, row: sqlite3.Row) -> cr.Review:
        members = self._review_members(row["id"])

        def load(raw: str | None, default: Any) -> Any:
            try:
                return json.loads(raw) if raw else default
            except ValueError:
                return default

        evidence = load(row["evidence_json"], {})
        return cr.Review(
            id=row["id"],
            status=self._effective_status(row, len(members)),
            outcome=row["outcome"],
            reasons=tuple(str(r) for r in load(row["reasons_json"], [])),
            evidence=evidence if isinstance(evidence, dict) else {},
            evidence_version=row["evidence_version"],
            candidate_mbid=row["candidate_mbid"],
            track_ids=tuple(members),
            track_count=row["track_count"],
            changes=tuple(self._review_changes(row["id"])),
            album_artist_label=row["album_artist_label"],
            album_label=row["album_label"],
            resolution=row["resolution"],
            last_undo=load(row["last_undo_json"], None),
            created_at=row["created_at"],
            updated_at=row["updated_at"],
            accept=cr.StoredAccept.from_json(load(row["last_apply_json"], None)),
        )

    def get_review(self, review_id: int) -> cr.Review | None:
        """The review with *review_id*, or None."""
        self._require_store()
        row = self._review_row(review_id)
        return self._review_from_row(row) if row is not None else None

    def list_reviews(self, status: str | None = None) -> list[cr.Review]:
        """Every review, newest first; only those whose effective status is *status*."""
        self._require_store()
        rows = self._conn.execute(
            "SELECT * FROM curation_reviews ORDER BY id DESC"
        ).fetchall()
        reviews = [self._review_from_row(r) for r in rows]
        return [r for r in reviews if status is None or r.status == status]

    def _member_counts(self) -> dict[int, list[int]]:
        """review id -> its member track ids still in the library: one query."""
        out: dict[int, list[int]] = {}
        for r in self._conn.execute(
            "SELECT m.review_id, m.track_id FROM curation_review_tracks m"
            " JOIN tracks t ON t.id = m.track_id ORDER BY m.review_id, m.track_id"
        ):
            out.setdefault(int(r[0]), []).append(int(r[1]))
        return out

    def review_summaries(self, status: str | None = None) -> list[cr.Review]:
        """:meth:`list_reviews` in two queries, without the change rows.

        The Review list (KAMP-845) reads every review on each refresh;
        ``list_reviews`` costs two queries per row. ``changes`` is empty
        here; :meth:`get_review` has them.
        """
        self._require_store()
        members = self._member_counts()
        out: list[cr.Review] = []
        for row in self._conn.execute(
            "SELECT * FROM curation_reviews ORDER BY id DESC"
        ).fetchall():
            ids = members.get(int(row["id"]), [])
            effective = self._effective_status(row, len(ids))
            if status is not None and effective != status:
                continue
            try:
                evidence = json.loads(row["evidence_json"] or "{}")
                reasons = json.loads(row["reasons_json"] or "[]")
            except ValueError:
                evidence, reasons = {}, []
            try:
                applied = json.loads(row["last_apply_json"] or "null")
            except ValueError:
                applied = None
            out.append(
                cr.Review(
                    id=row["id"],
                    status=effective,
                    outcome=row["outcome"],
                    reasons=tuple(str(r) for r in reasons),
                    evidence=evidence if isinstance(evidence, dict) else {},
                    evidence_version=row["evidence_version"],
                    candidate_mbid=row["candidate_mbid"],
                    track_ids=tuple(ids),
                    track_count=row["track_count"],
                    changes=(),
                    album_artist_label=row["album_artist_label"],
                    album_label=row["album_label"],
                    resolution=row["resolution"],
                    last_undo=None,
                    created_at=row["created_at"],
                    updated_at=row["updated_at"],
                    # The row is diffed against the release a retry writes.
                    accept=cr.StoredAccept.from_json(applied),
                )
            )
        return out

    def review_counts(self) -> dict[str, int]:
        """How many reviews have each effective status (resolved left out)."""
        self._require_store()
        members = self._member_counts()
        counts = {s: 0 for s in cr.ACTIVE_STATUSES}
        for row in self._conn.execute(
            "SELECT id, status, track_count FROM curation_reviews WHERE status != ?",
            (cr.RESOLVED,),
        ):
            status = self._effective_status(row, len(members.get(int(row["id"]), [])))
            if status in counts:
                counts[status] += 1
        return counts

    def dropped_reason(self, review_id: int) -> str | None:
        """Why a stale review left the list: a track gone, the album grew, or
        its tags changed; None for a review that is not stale."""
        self._require_store()
        row = self._review_row(review_id)
        if row is None:
            raise KeyError(review_id)
        members = self._review_members(review_id)
        if self._effective_status(row, len(members)) != cr.STALE:
            return None
        if len(members) < row["track_count"]:
            return cr.TRACKS_MISSING
        if self._grown_reviews([review_id]):
            return cr.REVIEW_STALE
        return cr.TAGS_CHANGED

    def review_member_tracks(self, review_id: int) -> "list[Any]":
        """The members as ``curation_proposal.MemberTrack``: current values,
        sources and state hashes, read with no write lock."""
        self._require_store()
        return self.member_tracks_for({review_id: self._review_members(review_id)})[
            review_id
        ]

    def member_tracks_for(
        self, members: "Mapping[int, Sequence[int]]"
    ) -> "dict[int, list[Any]]":
        """:meth:`review_member_tracks` for many reviews (id -> track ids).

        The Review list diffs every review on each refresh (KAMP-846), so
        the values and sources are read once for all of them: two queries
        per 500 tracks, never per review. :meth:`review_summaries` has the
        track ids.
        """
        from .curation_proposal import MemberTrack

        self._require_store()
        ids = list(dict.fromkeys(tid for tids in members.values() for tid in tids))
        values = self._tag_values(ids)
        sources = self.tag_sources_for(ids)
        tracks: dict[int, Any] = {}
        for tid in ids:
            if tid not in values:  # pragma: no cover - gone since the ids were read
                continue
            row = dict(zip(CORE_TAG_FIELDS, values[tid]))
            tracks[tid] = MemberTrack(
                track_id=tid,
                values=row,
                sources=dict(sources.get(tid, {})),
                state_hash=cr.track_state_hash(row),
            )
        return {
            rid: [tracks[tid] for tid in tids if tid in tracks]
            for rid, tids in members.items()
        }

    def active_review_for_tracks(self, track_ids: "Iterable[int]") -> cr.Review | None:
        """The active review holding any of *track_ids*, or None."""
        self._require_store()
        members = self._active_memberships(track_ids)
        if not members:
            return None
        return self.get_review(min(m["review_id"] for m in members))

    # ---- writing

    def save_review(
        self,
        track_ids: "Iterable[int]",
        *,
        decision: Any,
        evidence: Any = None,
        candidate_mbid: str = "",
        changes: "Iterable[cr.ReviewChange | Mapping[str, Any]]" = (),
        replaces: "Iterable[int] | int | None" = None,
    ) -> int:
        """Store a flagged album; return its id. Commits.

        *decision* is KAMP-839's ``AlbumDecision`` (or its ``to_json()``
        mapping): the whole of it goes to ``evidence_json["decision"]``, and
        its outcome and reason codes to their own columns. *evidence* is
        anything ``to_jsonable`` takes. *changes* are what Kamp wrote, with
        DB-visible values (KAMP-842 saves after the scan that read them).

        Raises ValueError for an unknown track or a field undo can't restore,
        and ReviewConflict when a track already belongs to another active
        review that *replaces* does not name. A replaced review is resolved
        as superseded and keeps its change rows; its changes that were not
        undone are carried into this one, with their original previous
        values, so undoing this review still restores the pre-fix state
        (review F11).
        """
        self._require_store()
        try:
            self._conn.execute("BEGIN IMMEDIATE")
            rid = self._save_review_locked(
                track_ids,
                decision=decision,
                evidence=evidence,
                candidate_mbid=candidate_mbid,
                changes=changes,
                replaces=replaces,
            )
            self._conn.commit()
        except Exception:
            self._conn.rollback()
            self._drop_review_notice()
            raise
        self._review_changed()
        self._flush_review_notice()
        return rid

    def save_recheck_review(
        self,
        track_ids: "Iterable[int]",
        payload: Mapping[str, Any],
        changes: "Iterable[cr.ReviewChange | Mapping[str, Any]]" = (),
    ) -> int:
        """Store a re-checked album's review; return its id. Commits.

        KAMP-863: *payload* is ``recheck.review_payload``'s (the decision,
        the album's evidence, ``not_undoable``, the candidates), read through
        :func:`review_evidence` like an import's pending row. Every active
        review of the tracks is superseded in the same transaction (its
        un-undone changes carried forward, so undo still restores the state
        before both), because Re-check's write has just made them stale.

        Except a dismissed review of these tracks whose tags have not moved:
        a dismissed album is not flagged again until its tags change
        (KAMP-847), so its id comes back and nothing is stored.
        """
        self._require_store()
        ids = list(dict.fromkeys(int(t) for t in track_ids))
        try:
            self._conn.execute("BEGIN IMMEDIATE")
            dismissed = self._unmoved_dismissed_review(ids)
            if dismissed is not None:
                self._conn.commit()
                return dismissed
            replaces = sorted({m["review_id"] for m in self._active_memberships(ids)})
            rid = self._save_review_locked(
                ids,
                decision=payload["decision"],
                evidence=review_evidence(payload),
                candidate_mbid=str(payload.get("candidate_mbid", "")),
                changes=changes,
                replaces=replaces,
            )
            self._conn.commit()
        except Exception:
            self._conn.rollback()
            self._drop_review_notice()
            raise
        self._review_changed()
        self._flush_review_notice()
        return rid

    def stays_dismissed(self, track_ids: "Iterable[int]") -> bool:
        """Whether :meth:`save_recheck_review` would store nothing for these
        tracks as they are now: dismissed, with unchanged tags (KAMP-884).

        A read for Re-check's preview, so it takes no lock and a store that
        is not there reads as False.
        """
        ids = list(dict.fromkeys(int(t) for t in track_ids))
        if not ids or not self._curation_tables_present():
            return False
        return self._unmoved_dismissed_review(ids) is not None

    def _unmoved_dismissed_review(self, track_ids: list[int]) -> int | None:
        """The dismissed review that holds all of *track_ids*, unchanged.

        Re-check indexes what it wrote before it saves a review, so an album
        it changed reads as moved here and is flagged.
        """
        members = self._active_memberships(track_ids)
        ids = {m["review_id"] for m in members}
        if len(ids) != 1 or {m["track_id"] for m in members} != set(track_ids):
            return None
        (rid,) = ids
        row = self._review_row(rid)
        if row is None or cr.parse_status(row["status"]) != cr.DISMISSED:
            return None
        return None if self._review_moved(row) else int(rid)

    def _review_moved(self, row: sqlite3.Row) -> bool:
        """Whether a review's album is not the one it was stored for: a track
        gone, a tag changed, or more tracks in the album."""
        rid = row["id"]
        members = self._review_members(rid)
        stored = {
            r[0]: r[1]
            for r in self._conn.execute(
                "SELECT track_id, state_hash FROM curation_review_tracks"
                " WHERE review_id = ?",
                (rid,),
            )
        }
        return (
            len(members) < row["track_count"]
            or self._current_track_hashes(members) != stored
            or bool(self._grown_reviews([rid]))
        )

    def claim_reviews_for_recheck(self, track_ids: "Iterable[int]") -> list[int] | None:
        """Take the write claim of every active review of *track_ids*.

        KAMP-863 review F9: a Re-check apply writes the same files a Review
        accept or undo does, so it takes the same claim (``write_claim =
        'recheck'``) and an accept or undo meanwhile is refused, as is this
        call while one of them runs (None). [] when no review holds the
        tracks (nothing to race) or the store is unavailable. Commits.
        """
        if not self._curation_tables_present():
            return []
        try:
            self._conn.execute("BEGIN IMMEDIATE")
            ids = sorted(
                {m["review_id"] for m in self._active_memberships(list(track_ids))}
            )
            for rid in ids:
                if not self._take_write_claim(rid, cr.CLAIM_RECHECK):
                    self._conn.rollback()
                    return None
            self._conn.commit()
        except Exception:
            self._conn.rollback()
            raise
        return ids

    def release_recheck_claims(self, review_ids: "Iterable[int]") -> None:
        """Release the claims :meth:`claim_reviews_for_recheck` took. Commits."""
        ids = list(review_ids)
        if not ids:
            return
        ph = ",".join("?" * len(ids))
        self._conn.execute(
            "UPDATE curation_reviews SET undo_claimed_at = NULL, write_claim = NULL"
            f" WHERE id IN ({ph}) AND write_claim = ?",
            (*ids, cr.CLAIM_RECHECK),
        )
        self._conn.commit()

    def _save_review_locked(
        self,
        track_ids: "Iterable[int]",
        *,
        decision: Any,
        evidence: Any = None,
        candidate_mbid: str = "",
        changes: "Iterable[cr.ReviewChange | Mapping[str, Any]]" = (),
        replaces: "Iterable[int] | int | None" = None,
    ) -> int:
        """:meth:`save_review` inside the caller's BEGIN IMMEDIATE; no commit.

        Shared with :meth:`apply_pending_reviews` (KAMP-862), whose claim
        deletes the pending row in the same transaction.
        """
        ids = list(dict.fromkeys(int(t) for t in track_ids))
        if not ids:
            raise ValueError("a review needs at least one track")
        decision_json = _decision_json(decision)
        wanted = [_review_change(c) for c in changes]
        seen: set[tuple[int, str]] = set()
        for ch in wanted:
            if ch.field not in cr.UNDOABLE_FIELDS:
                raise ValueError(f"undo cannot restore {ch.field!r}")
            if ch.track_id not in ids:
                raise ValueError(f"change for track {ch.track_id} outside the review")
            if (ch.track_id, ch.field) in seen:
                raise ValueError(f"two changes for track {ch.track_id} {ch.field}")
            seen.add((ch.track_id, ch.field))
        if replaces is None:
            replaced: set[int] = set()
        elif isinstance(replaces, int):
            replaced = {replaces}
        else:
            replaced = {int(r) for r in replaces}
        evidence_json = json.dumps(
            {
                "decision": decision_json,
                "evidence": cr.to_jsonable(evidence) if evidence is not None else None,
            },
            sort_keys=True,
        )
        values = self._tag_values(ids)
        missing = [t for t in ids if t not in values]
        if missing:
            raise ValueError(f"no such tracks: {missing}")
        others = {m["review_id"] for m in self._active_memberships(ids)} - replaced
        if others:
            raise ReviewConflict(
                f"tracks already belong to active review(s) {sorted(others)}"
            )
        replaced = {
            rid
            for rid in replaced
            if (row := self._review_row(rid)) is not None
            and row["status"] != cr.RESOLVED
        }
        merged = self._carry_forward(wanted, replaced, set(ids))
        per_track = {
            tid: cr.track_state_hash(dict(zip(CORE_TAG_FIELDS, v)))
            for tid, v in values.items()
        }
        first = dict(zip(CORE_TAG_FIELDS, values[ids[0]]))
        now = _time.time()
        album_ids = set(self._album_ids_of(ids).values())
        album_size = (
            int(
                self._conn.execute(
                    "SELECT COUNT(*) FROM tracks WHERE album_id IN ("
                    + ",".join("?" * len(album_ids))
                    + ")",
                    sorted(album_ids),
                ).fetchone()[0]
            )
            if album_ids
            else 0
        )
        cur = self._conn.execute(
            "INSERT INTO curation_reviews (status, outcome, reasons_json,"
            " evidence_json, evidence_version, candidate_mbid, state_hash,"
            " track_count, album_track_count, album_artist_label, album_label,"
            " created_at, updated_at)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                cr.OPEN,
                str(decision_json.get("outcome", "")),
                json.dumps([str(r) for r in decision_json.get("reasons", [])]),
                evidence_json,
                cr.EVIDENCE_VERSION,
                candidate_mbid,
                cr.album_state_hash(per_track),
                len(ids),
                album_size,
                str(first["album_artist"] or ""),
                str(first["album"] or ""),
                now,
                now,
            ),
        )
        rid = int(cur.lastrowid or 0)
        if replaced:
            ph = ",".join("?" * len(replaced))
            self._conn.execute(
                f"UPDATE curation_reviews SET status = ?, resolution = ?,"
                f" updated_at = ? WHERE id IN ({ph})",
                (cr.RESOLVED, cr.SUPERSEDED, now, *sorted(replaced)),
            )
        self._conn.executemany(
            "INSERT INTO curation_review_tracks (review_id, track_id, state_hash)"
            " VALUES (?, ?, ?)",
            [(rid, tid, per_track[tid]) for tid in ids],
        )
        self._conn.executemany(
            "INSERT INTO curation_review_changes (review_id, track_id, field,"
            " previous_json, new_json, previous_source) VALUES (?, ?, ?, ?, ?, ?)",
            [
                (
                    rid,
                    ch.track_id,
                    ch.field,
                    json.dumps(cr.to_jsonable(ch.previous)),
                    json.dumps(cr.to_jsonable(ch.new)),
                    ch.previous_source,
                )
                for ch in merged
            ],
        )
        return rid

    # ---- pending reviews (KAMP-862): the import's handoff to the scan

    def add_pending_review(
        self,
        payload: Mapping[str, Any],
        members: "Iterable[tuple[Path | str, bool]]",
        changes: "Iterable[tuple[Path | str, str, Any, Any]]" = (),
    ) -> int:
        """Leave a flagged or held album's review for the scan. Commits.

        *members* are (destination, readable); *changes* (destination,
        field, previous, new) with DB-form values. Both are keyed by the
        NFC uri, like pending tag sources, and resolved to track ids by the
        scan that indexes them (:meth:`apply_pending_reviews`). Call BEFORE
        the move. Returns the pending row's id.
        """
        body = dict(payload)
        body["changes"] = [
            [_pending_uri_key(uri), str(name), cr.to_jsonable(old), cr.to_jsonable(new)]
            for uri, name, old, new in changes
        ]
        rows = {_pending_uri_key(uri): bool(ok) for uri, ok in members}
        try:
            cur = self._conn.execute(
                "INSERT INTO pending_curation_reviews (payload_json, created_at)"
                " VALUES (?, ?)",
                (json.dumps(body, sort_keys=True), _time.time()),
            )
            pid = int(cur.lastrowid or 0)
            self._conn.executemany(
                "INSERT OR REPLACE INTO pending_curation_review_members"
                " (pending_id, uri, readable) VALUES (?, ?, ?)",
                [(pid, uri, int(ok)) for uri, ok in rows.items()],
            )
            self._conn.commit()
        except Exception:
            self._conn.rollback()
            raise
        return pid

    def discard_pending_review_members(
        self, pending_id: int, uris: "Iterable[Path | str]"
    ) -> None:
        """Drop members whose file never moved; a row left empty goes too. Commits."""
        keys = [(pending_id, _pending_uri_key(u)) for u in uris]
        try:
            self._conn.executemany(
                "DELETE FROM pending_curation_review_members"
                " WHERE pending_id = ? AND uri = ?",
                keys,
            )
            self._conn.execute(
                "DELETE FROM pending_curation_reviews WHERE id = ? AND NOT EXISTS"
                " (SELECT 1 FROM pending_curation_review_members"
                " WHERE pending_id = ?)",
                (pending_id, pending_id),
            )
            self._conn.commit()
        except Exception:
            self._conn.rollback()
            raise

    def pending_review_ids(self) -> list[int]:
        """The pending review rows still waiting, oldest first."""
        return [
            int(r[0])
            for r in self._conn.execute(
                "SELECT id FROM pending_curation_reviews ORDER BY id"
            )
        ]

    def apply_pending_reviews(self) -> int:
        """Save every pending review whose members are indexed; the number saved.

        Called at the end of every :meth:`LibraryScanner.scan`. Never
        raises: a review must not break a scan. Per row:

        - **The gate.** A readable member whose uri no track source has
          yet leaves the row for a later scan, while the row is younger
          than ``PENDING_TAG_SOURCE_TTL``. For a first drop that is exact:
          the uris are new until the scan that reads the moved files.
        - **Aged rows**, judged here, after a scan has run: saved with the
          members that resolved when at least one readable one did,
          otherwise deleted with a warning.
        - **The claim**: one BEGIN IMMEDIATE re-reads the row (a peer scan
          may have taken it), deletes it and saves the review, so two
          overlapping scans save one review.
        - **Failures**: ``ReviewConflict`` (the album already has an active
          review, e.g. a re-drop) deletes the row at once and keeps the
          existing review. Any other ``ValueError`` is deterministic and
          counts an attempt; the third deletes the row. Anything else (a
          locked database) is transient: the row waits, uncounted.
        """
        try:
            if not self._curation_tables_present():
                return 0
            pending = self.pending_review_ids()
        except Exception:  # pragma: no cover - a scan must never fail here
            logger.warning("Reading pending reviews failed", exc_info=True)
            return 0
        saved = 0
        for pid in pending:
            try:
                saved += self._apply_pending_review(pid)
            except Exception:
                logger.warning("Saving pending review %d failed", pid, exc_info=True)
        return saved

    def _pending_member_ids(self, uris: "Sequence[str]") -> dict[str, int]:
        """NFC uri -> track id, for the uris some track source already has.

        A source stores the on-disk spelling, so both normal forms are asked.
        """
        import unicodedata

        out: dict[str, int] = {}
        for key in uris:
            spellings = list(dict.fromkeys([key, unicodedata.normalize("NFD", key)]))
            ph = ",".join("?" * len(spellings))
            row = self._conn.execute(
                f"SELECT track_id FROM track_sources WHERE uri IN ({ph})"
                " ORDER BY id LIMIT 1",
                spellings,
            ).fetchone()
            if row is not None:
                out[key] = int(row[0])
        return out

    def _apply_pending_review(self, pid: int) -> int:
        """One row of :meth:`apply_pending_reviews`: 1 when it was saved."""
        row = self._conn.execute(
            "SELECT payload_json, created_at, attempts FROM pending_curation_reviews"
            " WHERE id = ?",
            (pid,),
        ).fetchone()
        if row is None:
            return 0
        members = [
            (str(r[0]), bool(r[1]))
            for r in self._conn.execute(
                "SELECT uri, readable FROM pending_curation_review_members"
                " WHERE pending_id = ? ORDER BY uri",
                (pid,),
            )
        ]
        resolved = self._pending_member_ids([uri for uri, _ in members])
        waiting = [uri for uri, ok in members if ok and uri not in resolved]
        aged = _time.time() - float(row["created_at"]) > PENDING_TAG_SOURCE_TTL
        if waiting and not aged:
            return 0
        if not any(ok and uri in resolved for uri, ok in members):
            self._delete_pending_review(pid)
            logger.warning(
                "Pending review %d: none of its tracks were indexed in time; dropped",
                pid,
            )
            return 0
        payload = json.loads(row["payload_json"])
        ids = [resolved[uri] for uri, _ in members if uri in resolved]
        changes = [
            {"track_id": resolved[uri], "field": name, "previous": old, "new": new}
            for uri, name, old, new in payload.get("changes", [])
            if uri in resolved
        ]
        evidence = review_evidence(payload)
        try:
            self._conn.execute("BEGIN IMMEDIATE")
            if (
                self._conn.execute(
                    "SELECT 1 FROM pending_curation_reviews WHERE id = ?", (pid,)
                ).fetchone()
                is None
            ):
                # Another scan claimed it first.
                self._conn.commit()
                return 0
            self._delete_pending_rows(pid)
            self._save_review_locked(
                ids,
                decision=payload["decision"],
                evidence=evidence,
                candidate_mbid=str(payload.get("candidate_mbid", "")),
                changes=changes,
            )
            self._conn.commit()
        except ReviewConflict:
            self._conn.rollback()
            self._drop_review_notice()
            self._delete_pending_review(pid)
            logger.info(
                "Pending review %d: album already under review;"
                " the existing review is kept",
                pid,
            )
            return 0
        except ValueError as exc:
            self._conn.rollback()
            self._drop_review_notice()
            attempts = int(row["attempts"]) + 1
            if attempts >= PENDING_REVIEW_MAX_ATTEMPTS:
                self._delete_pending_review(pid)
                logger.error(
                    "Pending review %d could not be saved after %d attempts; dropped: %s",
                    pid,
                    attempts,
                    exc,
                )
            else:
                self._conn.execute(
                    "UPDATE pending_curation_reviews SET attempts = ?, last_error = ?"
                    " WHERE id = ?",
                    (attempts, str(exc), pid),
                )
                self._conn.commit()
            return 0
        except Exception:
            # Transient (a locked database, a peer's migration): the row
            # waits for the next scan and no attempt is counted.
            self._conn.rollback()
            self._drop_review_notice()
            logger.warning("Pending review %d: will retry", pid, exc_info=True)
            return 0
        self._review_changed()
        self._flush_review_notice()
        return 1

    def _delete_pending_rows(self, pid: int) -> None:
        """Delete a pending row and its members, in the caller's transaction.

        The members go explicitly: a connection opened with foreign keys
        off would not cascade.
        """
        self._conn.execute(
            "DELETE FROM pending_curation_review_members WHERE pending_id = ?", (pid,)
        )
        self._conn.execute("DELETE FROM pending_curation_reviews WHERE id = ?", (pid,))

    def _delete_pending_review(self, pid: int) -> None:
        self._delete_pending_rows(pid)
        self._conn.commit()

    def _carry_forward(
        self,
        wanted: list[cr.ReviewChange],
        replaced: set[int],
        members: set[int],
    ) -> list[cr.ReviewChange]:
        """*wanted*, plus the replaced reviews' changes not yet undone.

        When both name a field and the new change starts where the old one
        ended, the new change keeps the old previous value and source.
        """
        if not replaced:
            return wanted
        by_key = {(c.track_id, c.field): c for c in wanted}
        out = list(wanted)
        for rid in sorted(replaced):
            for old in self._review_changes(rid):
                if old.undone_at is not None or old.track_id not in members:
                    continue
                key = (old.track_id, old.field)
                new = by_key.get(key)
                if new is None:
                    carried = cr.ReviewChange(
                        old.track_id,
                        old.field,
                        old.previous,
                        old.new,
                        old.previous_source,
                    )
                    by_key[key] = carried
                    out.append(carried)
                elif new.previous == old.new:
                    joined = cr.ReviewChange(
                        new.track_id,
                        new.field,
                        old.previous,
                        new.new,
                        old.previous_source,
                    )
                    out[out.index(new)] = joined
                    by_key[key] = joined
        return out

    def _set_review_status(
        self, review_id: int, status: str, *, allowed: "Iterable[str]"
    ) -> bool:
        """Move a review between statuses; True when it changed. Commits."""
        self._require_store()
        try:
            self._conn.execute("BEGIN IMMEDIATE")
            row = self._review_row(review_id)
            if row is None:
                raise KeyError(review_id)
            current = self._effective_status(row, len(self._review_members(review_id)))
            if current == status or current not in set(allowed):
                self._conn.commit()
                return False
            self._conn.execute(
                "UPDATE curation_reviews SET status = ?, updated_at = ? WHERE id = ?",
                (status, _time.time(), review_id),
            )
            self._conn.commit()
        except Exception:
            self._conn.rollback()
            raise
        self._review_changed()
        self._flush_review_notice()
        return True

    def dismiss_review(self, review_id: int) -> bool:
        """Set an open or stale review aside. True when its status changed."""
        return self._set_review_status(
            review_id, cr.DISMISSED, allowed=(cr.OPEN, cr.STALE)
        )

    def restore_review(self, review_id: int) -> str:
        """Bring a dismissed review back: ``open``, or ``stale`` if it moved.

        Returns the status it has afterwards. A review that is not dismissed
        is left as it is.
        """
        self._require_store()
        row = self._review_row(review_id)
        if row is None:
            raise KeyError(review_id)
        if cr.parse_status(row["status"]) != cr.DISMISSED:
            return self._review_from_row(row).status
        target = cr.STALE if self._review_moved(row) else cr.OPEN
        self._set_review_status(review_id, target, allowed=(cr.DISMISSED,))
        return target

    def _files_changed(self, track_ids: "Iterable[int]") -> tuple[set[int], set[int]]:
        """(tracks whose file mtime moved since the last scan, tracks whose file is gone).

        The scanner's own exact comparison against track_sources.file_mtime.
        A tagger that preserves timestamps is not seen (no size is stored);
        the tag hash in check_proposal is the other half of the guard.
        """
        changed: set[int] = set()
        gone: set[int] = set()
        for tid, uri, mtime in self._file_sources(track_ids):
            now = _get_mtime(Path(uri))
            if now is None:
                gone.add(tid)
            elif now != mtime:
                changed.add(tid)
        return changed, gone

    def _file_sources(
        self, track_ids: "Iterable[int]"
    ) -> list[tuple[int, str, float | None]]:
        """(track id, uri, file_mtime) of each track's first file source."""
        out: dict[int, tuple[int, str, float | None]] = {}
        for chunk in _chunks(list(dict.fromkeys(track_ids))):
            ph = ",".join("?" * len(chunk))
            for r in self._conn.execute(
                "SELECT track_id, uri, file_mtime FROM track_sources"
                f" WHERE kind = 'file' AND track_id IN ({ph}) ORDER BY id",
                chunk,
            ):
                out.setdefault(
                    r["track_id"], (r["track_id"], r["uri"], r["file_mtime"])
                )
        return list(out.values())

    def _check_proposal_locked(
        self, review_id: int, *, persist: bool = True
    ) -> cr.ProposalCheck:
        """The proposal check, inside the caller's BEGIN IMMEDIATE.

        Persists ``stale`` when the tags moved, so a refusal also updates
        the list. With *persist* False it only reads (:meth:`peek_proposal`).
        """
        row = self._review_row(review_id)
        if row is None:
            raise KeyError(review_id)
        stored_status = cr.parse_status(row["status"])
        if stored_status in (cr.RESOLVED, cr.DISMISSED):
            return cr.refuse(cr.REVIEW_NOT_OPEN)
        members = self._review_members(review_id)
        if len(members) < row["track_count"]:
            return cr.refuse(cr.TRACKS_MISSING)
        if stored_status != cr.OPEN:
            return cr.refuse(cr.REVIEW_STALE)
        changed, gone = self._files_changed(members)
        if changed or gone:
            return cr.refuse(cr.FILES_CHANGED)
        stored = {
            r[0]: r[1]
            for r in self._conn.execute(
                "SELECT track_id, state_hash FROM curation_review_tracks"
                " WHERE review_id = ?",
                (review_id,),
            )
        }
        if self._current_track_hashes(members) != stored:
            if persist:
                self._mark_reviews_stale([review_id])
            return cr.refuse(cr.TAGS_CHANGED)
        if self._grown_reviews([review_id]):
            if persist:
                self._mark_reviews_stale([review_id])
            return cr.refuse(cr.REVIEW_STALE)
        return cr.PROPOSAL_OK

    def peek_proposal(self, review_id: int) -> cr.ProposalCheck:
        """:meth:`check_proposal` without the write lock and without persisting.

        For a read (the Review API's GET): every GET taking BEGIN IMMEDIATE
        would queue behind scans for nothing. :meth:`revalidate_review`
        takes the lock only when this finds something to persist.
        """
        self._require_store()
        return self._check_proposal_locked(review_id, persist=False)

    def revalidate_review(self, review_id: int) -> cr.ProposalCheck:
        """Check an open review on read; persist ``stale`` only if it moved."""
        check = self.peek_proposal(review_id)
        if not check.ok and check.code in (cr.TAGS_CHANGED, cr.REVIEW_STALE):
            return self.check_proposal(review_id)
        return check

    def _in_write_txn(self, body: "Callable[[], Any]") -> Any:
        """Run *body* in BEGIN IMMEDIATE; commit, then send any notice."""
        try:
            self._conn.execute("BEGIN IMMEDIATE")
            out = body()
            self._conn.commit()
        except Exception:
            self._conn.rollback()
            self._drop_review_notice()
            raise
        self._flush_review_notice()
        return out

    def check_proposal(self, review_id: int) -> cr.ProposalCheck:
        """Whether a stored proposal still describes the album. Commits a stale.

        Advisory on its own: KAMP-842/845 apply a proposal through
        :meth:`resolve_review`, which runs the same check inside its own
        transaction, so a change between this call and the apply is refused.
        """
        self._require_store()
        check: cr.ProposalCheck = self._in_write_txn(
            lambda: self._check_proposal_locked(review_id)
        )
        return check

    def resolve_review(self, review_id: int) -> cr.ProposalCheck:
        """Accept an open proposal: resolved, accepted. Refused if it went stale.

        The check runs inside this call's transaction (review F9). Nothing
        is written, so an earlier accept's failures are no longer true, but
        what it wrote stays undoable.
        """
        self._require_store()

        def body() -> cr.ProposalCheck:
            check = self._check_proposal_locked(review_id)
            if check.ok:
                self._store_accept(
                    review_id,
                    dataclasses.replace(self._accept_of(review_id), results=()),
                )
                self._conn.execute(
                    "UPDATE curation_reviews SET status = ?, resolution = ?,"
                    " updated_at = ? WHERE id = ?",
                    (cr.RESOLVED, cr.ACCEPTED, _time.time(), review_id),
                )
                self._review_changed()
            return check

        check: cr.ProposalCheck = self._in_write_txn(body)
        return check

    def _accept_of(self, review_id: int) -> cr.StoredAccept:
        """The review's stored accept; an empty one when it has none."""
        row = self._review_row(review_id)
        raw = row["last_apply_json"] if row is not None else None
        try:
            stored = cr.StoredAccept.from_json(json.loads(raw) if raw else None)
        except ValueError:
            stored = None
        return stored or cr.StoredAccept()

    def _store_accept(self, review_id: int, accept: cr.StoredAccept) -> None:
        """Write last_apply_json; an accept with nothing left in it clears it."""
        empty = not accept.results and not accept.writes
        self._conn.execute(
            "UPDATE curation_reviews SET last_apply_json = ? WHERE id = ?",
            (None if empty else json.dumps(accept.to_json()), review_id),
        )

    def _return_to_list(self, row: sqlite3.Row) -> "tuple[str, str | None]":
        """Make a review ``open`` on the album's current tags. In a txn.

        (status, why not). The current tags become the baseline, so the next
        read does not drop an album the user was just told is back. Not for
        an album that lost a track or grew, which the stored evidence no
        longer describes: ``stale``.
        """
        rid = row["id"]
        members = self._review_members(rid)
        dropped = None
        if len(members) < row["track_count"]:
            dropped = cr.TRACKS_MISSING
        elif self._grown_reviews([rid]):
            dropped = cr.REVIEW_STALE
        if dropped is None:
            self._conn.executemany(
                "UPDATE curation_review_tracks SET state_hash = ?"
                " WHERE review_id = ? AND track_id = ?",
                [
                    (h, rid, tid)
                    for tid, h in self._current_track_hashes(members).items()
                ],
            )
            self._refresh_review_hashes([rid])
        status = cr.OPEN if dropped is None else cr.STALE
        if (row["status"], row["resolution"]) != (status, None):
            self._conn.execute(
                "UPDATE curation_reviews SET status = ?, resolution = NULL,"
                " updated_at = ? WHERE id = ?",
                (status, _time.time(), rid),
            )
            self._review_changed()
        return status, dropped

    def _held_by_another(self, review_id: int) -> bool:
        """Whether another active review holds any of this review's tracks."""
        return any(
            m["review_id"] != review_id
            for m in self._active_memberships(self._review_members(review_id))
        )

    def reopen_accepted(self, review_id: int) -> cr.ProposalCheck:
        """Take back an accept that wrote nothing: ``open`` again. Commits.

        KAMP-847: accepting an album whose fix already landed only files it,
        so its undo must not go through :meth:`undo_review`, which would
        revert the fix. No file is read or written. Unlike
        :meth:`reopen_review`, which re-diffs a review still waiting, this
        takes only ``resolved``/``accepted``. Refused, with nothing changed,
        when that accept wrote tags, a newer review holds a track, another
        writer holds the claim, or the album lost a track or grew.
        """
        self._require_store()

        def body() -> cr.ProposalCheck:
            row = self._review_row(review_id)
            if row is None:
                raise KeyError(review_id)
            if (row["status"], row["resolution"]) != (cr.RESOLVED, cr.ACCEPTED):
                return cr.refuse(cr.REVIEW_NOT_OPEN)
            if any(r.get("written") for r in self._accept_of(review_id).results):
                return cr.refuse(cr.TAGS_WRITTEN)
            claimed = row["undo_claimed_at"]
            if claimed is not None and claimed >= _time.time() - UNDO_CLAIM_TTL:
                return cr.claim_refusal(row["write_claim"])
            if self._held_by_another(review_id):
                return cr.refuse(cr.REVIEW_SUPERSEDED)
            if len(self._review_members(review_id)) < row["track_count"]:
                return cr.refuse(cr.TRACKS_MISSING)
            if self._grown_reviews([review_id]):
                return cr.refuse(cr.REVIEW_STALE)
            self._return_to_list(row)
            return cr.PROPOSAL_OK

        check: cr.ProposalCheck = self._in_write_txn(body)
        return check

    # ---- undo, in three phases (KAMP-838: whole-album tag I/O stays out of
    # the API process; KAMP-845 runs phase two, write_undo, in a spawn child)

    def plan_undo(
        self, review_id: int, *, accept_only: bool = False
    ) -> "cr.UndoPlan | cr.ProposalCheck":
        """Phase one: decide what to write, claim the review, leave pending rows.

        With *accept_only* (KAMP-847) the plan covers only the fields the
        user's accept wrote, each back to its value just before that accept,
        so the import's own fix stays; ``nothing_to_undo`` when it wrote none.

        Allowed from open, dismissed, stale and accepted (review F1/F14): a
        user edit must not make a fix un-undoable. Safety is per field: a
        field that no longer holds Kamp's value is a conflict and is never
        written. Refused: superseded, nothing left to undo, a file the scanner
        has not seen change (files_changed), or another undo holding the
        claim (undo_in_progress). The claim is a conditional UPDATE, so it
        covers the CLI and other processes, and expires after UNDO_CLAIM_TTL
        so a crash can't strand the row (review F16).

        Pending tag sources (the previous source per written field) are left
        BEFORE any write (KAMP-840), so the scan that reads the files back
        restores provenance.
        """
        self._require_store()
        result: cr.UndoPlan | cr.ProposalCheck = self._in_write_txn(
            lambda: self._plan_undo_locked(review_id, accept_only)
        )
        return result

    def _take_write_claim(self, review_id: int, kind: str) -> bool:
        """Take the album's one write claim (undo's or accept's). In a txn.

        A conditional UPDATE, so it covers other processes; a claim past
        UNDO_CLAIM_TTL belonged to a holder that died and may be taken over.
        """
        now = _time.time()
        return bool(
            self._conn.execute(
                "UPDATE curation_reviews SET undo_claimed_at = ?, write_claim = ?"
                " WHERE id = ? AND (undo_claimed_at IS NULL OR undo_claimed_at < ?)",
                (now, kind, review_id, now - UNDO_CLAIM_TTL),
            ).rowcount
        )

    def _plan_undo_locked(
        self, review_id: int, accept_only: bool
    ) -> "cr.UndoPlan | cr.ProposalCheck":
        row = self._review_row(review_id)
        if row is None:
            raise KeyError(review_id)
        if row["resolution"] == cr.SUPERSEDED:
            return cr.refuse(cr.REVIEW_SUPERSEDED)
        if accept_only:
            todo = [
                cr.ReviewChange(w.track_id, w.field, w.before, w.after, w.source)
                for w in self._accept_of(review_id).writes
            ]
        else:
            todo = [c for c in self._review_changes(review_id) if c.undone_at is None]
        if row["resolution"] == cr.UNDONE or not todo:
            return cr.refuse(cr.NOTHING_TO_UNDO)
        if not self._take_write_claim(review_id, cr.CLAIM_UNDO):
            return cr.claim_refusal(row["write_claim"])
        tids = list(dict.fromkeys(c.track_id for c in todo))
        values = {
            tid: dict(zip(CORE_TAG_FIELDS, v))
            for tid, v in self._tag_values(tids).items()
        }
        files = {tid: (uri, mtime) for tid, uri, mtime in self._file_sources(tids)}
        missing: dict[int, str] = {}
        plans: list[cr.UndoTrackPlan] = []
        for tid in tids:
            if tid not in values:
                missing[tid] = cr.TRACK_MISSING
                continue
            if tid not in files:
                missing[tid] = cr.NO_FILE
                continue
            writes: dict[str, Any] = {}
            already: list[str] = []
            conflicts: list[str] = []
            refused: dict[str, str] = {}
            for ch in (c for c in todo if c.track_id == tid):
                kind = cr.classify_undo(
                    previous=ch.previous, new=ch.new, current=values[tid][ch.field]
                )
                if kind == "already":
                    already.append(ch.field)
                elif kind == "conflict":
                    conflicts.append(ch.field)
                elif ch.field in ("track_number", "disc_number") and not ch.previous:
                    # The writer writes positive numbers only (KAMP-836).
                    refused[ch.field] = cr.CANNOT_CLEAR_NUMBER
                else:
                    writes[ch.field] = ch.previous
            uri, mtime = files[tid]
            plans.append(
                cr.UndoTrackPlan(
                    track_id=tid,
                    path=uri,
                    mtime=mtime,
                    writes=writes,
                    already=tuple(already),
                    conflicts=tuple(conflicts),
                    refused=refused,
                )
            )
        writing = [p for p in plans if p.writes]
        changed, _gone = self._files_changed(p.track_id for p in writing)
        if changed:
            # Nothing may be written from a plan over files the DB hasn't
            # read: roll back the claim with everything else.
            self._conn.rollback()
            return cr.refuse(cr.FILES_CHANGED)
        for p in writing:
            expected = {**values[p.track_id], **p.writes}
            self._conn.execute(
                "UPDATE curation_review_tracks SET expected_hash = ?"
                " WHERE review_id = ? AND track_id = ?",
                (cr.track_state_hash(expected), review_id, p.track_id),
            )
        sources = {(c.track_id, c.field): c.previous_source for c in todo}
        self._insert_pending_tag_sources(
            [
                (p.path, f, parse_source(sources[(p.track_id, f)]))
                for p in writing
                for f in p.writes
            ]
        )
        return cr.UndoPlan(
            review_id=review_id,
            tracks=tuple(plans),
            missing=missing,
            accept_only=accept_only,
        )

    def finish_undo(
        self,
        review_id: int,
        plan: cr.UndoPlan,
        results: "Sequence[cr.UndoTrackResult]",
    ) -> str:
        """Phase three: index what was written, record the outcome. Returns the status.

        No file I/O here: the write phase re-read the files it wrote (only
        those) and returned them as ``reread``. All tracks restored or already
        right -> resolved / undone. Anything else -> open (stale if a member's
        tags moved), with the failures in last_undo_json; never resolved.

        An ``accept_only`` plan's album goes back on the list instead (see
        :meth:`_finish_accept_undo_locked`).
        """
        self._require_store()
        by_track = {r.track_id: r for r in results}
        self.discard_pending_tag_sources(
            [
                (p.path, f)
                for p in plan.tracks
                for f in p.writes
                if f not in (by_track.get(p.track_id) or _NO_RESULT).restored
            ]
        )
        reread = [r.reread for r in results if r.reread is not None]
        if reread:
            self.upsert_many(reread)

        def body() -> str:
            now = _time.time()
            if plan.accept_only:
                self._take_back_accepted_writes(review_id, results)
            else:
                self._conn.executemany(
                    "UPDATE curation_review_changes SET undone_at = ?"
                    " WHERE review_id = ? AND track_id = ? AND field = ?"
                    " AND undone_at IS NULL",
                    [
                        (now, review_id, r.track_id, f)
                        for r in results
                        for f in (*r.restored, *r.already)
                    ],
                )
                # Those rows are what the accept's own undo would restore.
                self._store_accept(
                    review_id,
                    dataclasses.replace(self._accept_of(review_id), writes=()),
                )
            written = [r.track_id for r in results if r.reread is not None]
            self._forget_deferred_review_writes(results)
            current = self._current_track_hashes(written)
            self._conn.executemany(
                "UPDATE curation_review_tracks SET state_hash = ?"
                " WHERE review_id = ? AND track_id = ?",
                [(h, review_id, tid) for tid, h in current.items()],
            )
            self._conn.execute(
                "UPDATE curation_review_tracks SET expected_hash = NULL"
                " WHERE review_id = ?",
                (review_id,),
            )
            self._refresh_review_hashes([review_id])
            left = self._conn.execute(
                "SELECT COUNT(*) FROM curation_review_changes"
                " WHERE review_id = ? AND undone_at IS NULL",
                (review_id,),
            ).fetchone()[0]
            row = self._review_row(review_id)
            assert row is not None
            resolution = row["resolution"]
            if plan.accept_only:
                if self._held_by_another(review_id):
                    # A newer review has the album: this one can't be listed
                    # beside it. With something left, it stays accepted.
                    status = cr.RESOLVED
                    if not self._accept_of(review_id).writes:
                        resolution = cr.UNDONE
                else:
                    status, _dropped = self._return_to_list(row)
                    resolution = None
            elif cr.undo_complete(results) and not left:
                status, resolution = cr.RESOLVED, cr.UNDONE
            else:
                members = self._review_members(review_id)
                stored = {
                    r[0]: r[1]
                    for r in self._conn.execute(
                        "SELECT track_id, state_hash FROM curation_review_tracks"
                        " WHERE review_id = ?",
                        (review_id,),
                    )
                }
                moved = len(members) < row["track_count"] or (
                    self._current_track_hashes(members) != stored
                )
                status = cr.STALE if moved else cr.OPEN
                if resolution == cr.ACCEPTED:
                    resolution = None
            self._conn.execute(
                "UPDATE curation_reviews SET status = ?, resolution = ?,"
                " last_undo_json = ?, undo_claimed_at = NULL, write_claim = NULL,"
                " updated_at = ? WHERE id = ?",
                (
                    status,
                    resolution,
                    json.dumps([_undo_result_json(r) for r in results]),
                    now,
                    review_id,
                ),
            )
            self._review_changed()
            return status

        status: str = self._in_write_txn(body)
        return status

    def _take_back_accepted_writes(
        self, review_id: int, results: "Sequence[cr.UndoTrackResult]"
    ) -> None:
        """Record what an ``accept_only`` undo put back. In a txn.

        Each field's change row becomes what it was before the accept (the
        import's own record, or none). With every write back, the stored
        accept goes too, so its failures and its release don't outlive it.
        """
        accept = self._accept_of(review_id)
        back = {(r.track_id, f) for r in results for f in (*r.restored, *r.already)}
        left = tuple(w for w in accept.writes if (w.track_id, w.field) not in back)
        for w in accept.writes:
            if (w.track_id, w.field) not in back:
                continue
            if w.row is None:
                self._conn.execute(
                    "DELETE FROM curation_review_changes WHERE review_id = ?"
                    " AND track_id = ? AND field = ?",
                    (review_id, w.track_id, w.field),
                )
            else:
                self._put_review_change(review_id, w.row)
        if left:
            self._store_accept(review_id, dataclasses.replace(accept, writes=left))
            return
        self._store_accept(review_id, cr.StoredAccept())
        self._conn.execute(
            "UPDATE curation_reviews SET candidate_mbid = ? WHERE id = ?",
            (accept.candidate_mbid, review_id),
        )

    def _put_review_change(self, review_id: int, change: cr.ReviewChange) -> None:
        self._conn.execute(
            "INSERT OR REPLACE INTO curation_review_changes (review_id,"
            " track_id, field, previous_json, new_json, previous_source,"
            " undone_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
            (
                review_id,
                change.track_id,
                change.field,
                json.dumps(cr.to_jsonable(change.previous)),
                json.dumps(cr.to_jsonable(change.new)),
                change.previous_source,
                change.undone_at,
            ),
        )

    def release_undo(self, review_id: int, plan: cr.UndoPlan) -> None:
        """Give up an undo before its write: drop the pending rows and the claim."""
        self._require_store()
        self.discard_pending_tag_sources(
            [(p.path, f) for p in plan.tracks for f in p.writes]
        )

        def body() -> None:
            self._conn.execute(
                "UPDATE curation_review_tracks SET expected_hash = NULL"
                " WHERE review_id = ?",
                (review_id,),
            )
            self._conn.execute(
                "UPDATE curation_reviews SET undo_claimed_at = NULL,"
                " write_claim = NULL WHERE id = ?",
                (review_id,),
            )

        self._in_write_txn(body)

    def undo_review(
        self,
        review_id: int,
        *,
        accept_only: bool = False,
        write: "Callable[[cr.UndoPlan], list[cr.UndoTrackResult]] | None" = None,
        before_write: "Callable[[list[str]], None] | None" = None,
    ) -> "list[cr.UndoTrackResult] | cr.ProposalCheck":
        """Plan, write, finish. Returns the per-track results, or the refusal.

        *accept_only*: see :meth:`plan_undo`.

        *write* defaults to ``curation_undo.write_undo`` in this process,
        which is right for tests and the CLI. The server must pass a writer
        that runs in a spawn child, and a *before_write* that suppresses the
        watcher for the paths (KAMP-838's ``before_tags_rewrite``); that is
        KAMP-845's obligation. Undo restores tag values only, never file
        paths: a fix that renamed files leaves them where the fix put them.
        """
        plan = self.plan_undo(review_id, accept_only=accept_only)
        if isinstance(plan, cr.ProposalCheck):
            return plan
        if write is None:
            from .curation_undo import write_undo

            write = write_undo
        try:
            if before_write is not None:
                before_write(plan.paths)
            results = write(plan)
        except BaseException:
            self.release_undo(review_id, plan)
            raise
        self.finish_undo(review_id, plan, results)
        return results

    # ---- accept, in the same three phases (KAMP-845)

    def plan_apply(
        self,
        review_id: int,
        *,
        release_mbid: str,
        hashes: "Mapping[int, str]",
        writes: "Mapping[int, Mapping[str, Any]]",
    ) -> "cr.ApplyPlan | cr.ProposalCheck":
        """Phase one of accept: check, claim, leave ``mb`` pending rows.

        *hashes* are the member states the proposal was computed on and
        *writes* that proposal (track id -> {field: value}). Refused, in
        this transaction, when the review is not open or went stale (the
        proposal check), when a member's state is not the one the proposal
        saw (``proposal_changed``), when a write names a field the user now
        owns, when undo or another accept holds the claim, or when a file
        to write changed since the scan (``files_changed``).

        Each written track's ``expected_hash`` is set before any write, so
        a scan landing between the write and :meth:`finish_apply` reads
        Kamp's own write as such and does not mark the review stale
        (KAMP-759/841).
        """
        self._require_store()
        result: cr.ApplyPlan | cr.ProposalCheck = self._in_write_txn(
            lambda: self._plan_apply_locked(review_id, release_mbid, hashes, writes)
        )
        return result

    def _plan_apply_locked(
        self,
        review_id: int,
        release_mbid: str,
        hashes: "Mapping[int, str]",
        writes: "Mapping[int, Mapping[str, Any]]",
    ) -> "cr.ApplyPlan | cr.ProposalCheck":
        check = self._check_proposal_locked(review_id)
        if not check.ok:
            return check
        members = self._review_members(review_id)
        if self._current_track_hashes(members) != {
            int(t): h for t, h in hashes.items()
        }:
            return cr.refuse(cr.PROPOSAL_CHANGED)
        if not set(writes) <= set(members):
            raise ValueError("a write for a track outside the review")
        tids = [t for t in members if writes.get(t)]
        sources = self.tag_sources_for(tids)
        for tid in tids:
            for name in writes[tid]:
                if name not in cr.UNDOABLE_FIELDS:
                    raise ValueError(f"accept cannot write {name!r}")
                # The proposal skipped user fields when it was computed; a
                # source can change without the value, so check again here.
                if not mb_may_overwrite(sources[tid].get(name)):
                    return cr.refuse(cr.PROPOSAL_CHANGED)
        row = self._review_row(review_id)
        assert row is not None
        if not self._take_write_claim(review_id, cr.CLAIM_ACCEPT):
            return cr.claim_refusal(row["write_claim"])
        values = {
            tid: dict(zip(CORE_TAG_FIELDS, v))
            for tid, v in self._tag_values(tids).items()
        }
        files = {tid: (uri, mtime) for tid, uri, mtime in self._file_sources(tids)}
        missing: dict[int, str] = {}
        plans: list[cr.ApplyTrackPlan] = []
        for tid in tids:
            if tid not in files:
                missing[tid] = cr.NO_FILE
                continue
            uri, mtime = files[tid]
            fields = dict(writes[tid])
            plans.append(
                cr.ApplyTrackPlan(
                    track_id=tid,
                    path=uri,
                    mtime=mtime,
                    writes=fields,
                    previous={f: values[tid][f] for f in fields},
                    previous_source={f: str(sources[tid][f]) for f in fields},
                )
            )
        changed, _gone = self._files_changed(p.track_id for p in plans)
        if changed:
            # Never write from a plan over files the DB hasn't read.
            self._conn.rollback()
            return cr.refuse(cr.FILES_CHANGED)
        for p in plans:
            expected = {**values[p.track_id], **p.writes}
            self._conn.execute(
                "UPDATE curation_review_tracks SET expected_hash = ?"
                " WHERE review_id = ? AND track_id = ?",
                (cr.track_state_hash(expected), review_id, p.track_id),
            )
        self._insert_pending_tag_sources(
            [(p.path, f, "mb") for p in plans for f in p.writes]
        )
        return cr.ApplyPlan(
            review_id=review_id,
            release_mbid=release_mbid,
            tracks=tuple(plans),
            missing=missing,
        )

    def _forget_deferred_review_writes(
        self, results: "Sequence[cr.UndoTrackResult | cr.AcceptTrackResult]"
    ) -> None:
        """An accept or undo wrote these files directly: pending ops lose them.

        A locked file is never written by either, but an op can outlive its
        lock (a failed drain waiting for its retry). Caller's transaction.
        """
        for r in results:
            names = r.restored if isinstance(r, cr.UndoTrackResult) else r.written
            if r.reread is not None and names:
                self._forget_deferred_fields_locked(
                    r.track_id, names, r.reread.file_path
                )

    def finish_apply(
        self,
        review_id: int,
        plan: cr.ApplyPlan,
        results: "Sequence[cr.AcceptTrackResult]",
        *,
        release: "Mapping[str, Any] | None" = None,
    ) -> str:
        """Phase three of accept: index the re-reads, record the changes.

        No file I/O. Each field that reads back as written becomes (or
        extends) a change row: a (track, field) Kamp changed before and has
        not undone keeps its original ``previous`` and source, so undo still
        restores the pre-fix value, and its ``new`` becomes the accepted
        value, so undo's ``classify_undo`` sees Kamp's value as current
        (planned) rather than a conflict. Every re-read track is
        re-baselined. No failure and no missing track -> resolved,
        accepted; otherwise the review stays open (stale if another member
        moved) with the failures in ``last_apply_json``, and a retry's
        proposal holds only what failed. Returns the status.

        *release* is the accepted release as a stored-candidate entry
        (``curation_proposal.candidate_entry``), kept so a retry proposes
        the same one. Each write is also stored with its value and change
        row from before it, for the undo of the accept alone (KAMP-847).
        """
        self._require_store()
        by_track = {r.track_id: r for r in results}
        self.discard_pending_tag_sources(
            [
                (p.path, f)
                for p in plan.tracks
                for f in p.writes
                if f not in (by_track.get(p.track_id) or _NO_APPLY).written
            ]
        )
        reread = [r.reread for r in results if r.reread is not None]
        if reread:
            self.upsert_many(reread)

        def body() -> str:
            now = _time.time()
            plans = {p.track_id: p for p in plan.tracks}
            existing = {
                (c.track_id, c.field): c for c in self._review_changes(review_id)
            }
            landed = [r for r in results if r.written and r.track_id in plans]
            values = {
                tid: dict(zip(CORE_TAG_FIELDS, v))
                for tid, v in self._tag_values([r.track_id for r in landed]).items()
            }
            earlier = self._accept_of(review_id)
            wrote = {(w.track_id, w.field): w for w in earlier.writes}
            for r in landed:
                p = plans[r.track_id]
                for name in r.written:
                    old = existing.get((r.track_id, name))
                    first = wrote.get((r.track_id, name)) or cr.AcceptedWrite(
                        track_id=r.track_id,
                        field=name,
                        before=p.previous.get(name),
                        after=None,
                        source=p.previous_source.get(name, "import"),
                        row=old,
                    )
                    wrote[(r.track_id, name)] = dataclasses.replace(
                        first, after=values.get(r.track_id, {}).get(name)
                    )
                    if old is not None and old.undone_at is None:
                        previous, source = old.previous, old.previous_source
                    else:
                        previous = p.previous.get(name)
                        source = p.previous_source.get(name, "import")
                    new = values.get(r.track_id, {}).get(name)
                    if new == previous:
                        # Back where it started: nothing for undo to do.
                        self._conn.execute(
                            "DELETE FROM curation_review_changes WHERE review_id = ?"
                            " AND track_id = ? AND field = ?",
                            (review_id, r.track_id, name),
                        )
                        continue
                    self._put_review_change(
                        review_id,
                        cr.ReviewChange(r.track_id, name, previous, new, source),
                    )
            written = [r.track_id for r in results if r.reread is not None]
            self._forget_deferred_review_writes(results)
            current = self._current_track_hashes(written)
            self._conn.executemany(
                "UPDATE curation_review_tracks SET state_hash = ?"
                " WHERE review_id = ? AND track_id = ?",
                [(h, review_id, tid) for tid, h in current.items()],
            )
            self._conn.execute(
                "UPDATE curation_review_tracks SET expected_hash = NULL"
                " WHERE review_id = ?",
                (review_id,),
            )
            self._refresh_review_hashes([review_id])
            row = self._review_row(review_id)
            assert row is not None
            if cr.accept_complete(results) and not plan.missing:
                status, resolution = cr.RESOLVED, cr.ACCEPTED
            else:
                members = self._review_members(review_id)
                stored = {
                    r[0]: r[1]
                    for r in self._conn.execute(
                        "SELECT track_id, state_hash FROM curation_review_tracks"
                        " WHERE review_id = ?",
                        (review_id,),
                    )
                }
                moved = len(members) < row["track_count"] or (
                    self._current_track_hashes(members) != stored
                )
                status, resolution = (cr.STALE if moved else cr.OPEN), None
            self._conn.execute(
                "UPDATE curation_reviews SET status = ?, resolution = ?,"
                " last_apply_json = ?, candidate_mbid = ?, undo_claimed_at = NULL,"
                " write_claim = NULL, updated_at = ? WHERE id = ?",
                (
                    status,
                    resolution,
                    json.dumps(
                        cr.StoredAccept(
                            results=tuple(_accept_result_json(r) for r in results),
                            release=release,
                            candidate_mbid=(
                                earlier.candidate_mbid
                                if earlier.release is not None
                                else row["candidate_mbid"]
                            ),
                            writes=tuple(wrote.values()),
                        ).to_json()
                    ),
                    plan.release_mbid or row["candidate_mbid"],
                    now,
                    review_id,
                ),
            )
            self._review_changed()
            return status

        status: str = self._in_write_txn(body)
        return status

    def release_apply(self, review_id: int, plan: cr.ApplyPlan) -> None:
        """Give up an accept before its write: drop the pending rows and the claim."""
        self._require_store()
        self.discard_pending_tag_sources(
            [(p.path, f) for p in plan.tracks for f in p.writes]
        )

        def body() -> None:
            self._conn.execute(
                "UPDATE curation_review_tracks SET expected_hash = NULL"
                " WHERE review_id = ?",
                (review_id,),
            )
            self._conn.execute(
                "UPDATE curation_reviews SET undo_claimed_at = NULL,"
                " write_claim = NULL WHERE id = ?",
                (review_id,),
            )

        self._in_write_txn(body)

    def accept_review(
        self,
        review_id: int,
        *,
        release_mbid: str,
        hashes: "Mapping[int, str]",
        writes: "Mapping[int, Mapping[str, Any]]",
        release: "Mapping[str, Any] | None" = None,
        write: "Callable[[cr.ApplyPlan], list[cr.AcceptTrackResult]] | None" = None,
        before_write: "Callable[[list[str]], None] | None" = None,
    ) -> "tuple[list[cr.AcceptTrackResult], str] | cr.ProposalCheck":
        """Plan, write, finish. (per-track results, status), or the refusal.

        *write* defaults to ``curation_undo.write_accept`` in this process
        (tests, the CLI); the server passes a spawn child and the watcher
        suppression, as for undo (KAMP-838).
        """
        plan = self.plan_apply(
            review_id, release_mbid=release_mbid, hashes=hashes, writes=writes
        )
        if isinstance(plan, cr.ProposalCheck):
            return plan
        if write is None:
            from .curation_undo import write_accept

            write = write_accept
        try:
            if before_write is not None:
                before_write(plan.paths)
            results = write(plan)
        except BaseException:
            self.release_apply(review_id, plan)
            raise
        return results, self.finish_apply(review_id, plan, results, release=release)

    def reopen_review(self, review_id: int) -> "tuple[str, str | None]":
        """Re-diff an open or stale review: (status afterwards, dropped reason).

        Called when a proposal was refused as stale or changed: the album's
        current tags become the review's baseline and it reads open again,
        so the client gets a fresh proposal (and token) instead of a dead
        row. Only while every member is still in the library and the album
        has not grown: otherwise the stored evidence describes another
        album, and the review stays stale and is dropped from the list with
        ``tracks_missing`` or ``review_stale``.

        Refuses a resolved review (``review_not_open``: an accepted, undone
        or superseded row is history), and leaves a dismissed one as it is
        (the user set it aside; a later restore re-checks it). Commits.
        """
        self._require_store()

        def body() -> tuple[str, str | None]:
            row = self._review_row(review_id)
            if row is None:
                raise KeyError(review_id)
            stored_status = cr.parse_status(row["status"])
            if stored_status == cr.RESOLVED:
                return cr.RESOLVED, cr.REVIEW_NOT_OPEN
            if stored_status == cr.DISMISSED:
                return cr.DISMISSED, None
            return self._return_to_list(row)

        out: tuple[str, str | None] = self._in_write_txn(body)
        return out

    def _backfill_canonical_children(self) -> None:
        """Populate track_sources/track_stats from existing tracks rows (KAMP-540).

        One track_sources row and one track_stats row per tracks row that has no
        source row yet (the NOT EXISTS guard makes re-runs a no-op). Derives the
        source fields via _derive_source_fields so the migration and the scan path
        produce identical rows. Additive only — never mutates tracks.
        """
        rows = self._conn.execute(
            "SELECT id, file_path, source, sale_item_id, ext, duration,"
            " embedded_art, file_mtime, is_available, stream_url,"
            " stream_url_expires_at, favorite, play_count, last_played"
            " FROM tracks"
            " WHERE NOT EXISTS"
            " (SELECT 1 FROM track_sources s WHERE s.track_id = tracks.id)"
        ).fetchall()
        source_params: list[tuple[Any, ...]] = []
        stats_params: list[tuple[Any, ...]] = []
        for r in rows:
            uri, kind, provider, provider_item_id = _derive_source_fields(
                r["file_path"], r["source"], r["sale_item_id"]
            )
            source_params.append(
                (
                    r["id"],
                    kind,
                    provider,
                    provider_item_id,
                    uri,
                    r["ext"],
                    r["duration"],
                    r["embedded_art"],
                    r["file_mtime"],
                    r["is_available"],
                    r["stream_url"],
                    r["stream_url_expires_at"],
                )
            )
            stats_params.append(
                (r["id"], r["favorite"], r["play_count"], r["last_played"])
            )
        if source_params:
            self._conn.executemany(
                "INSERT INTO track_sources"
                " (track_id, kind, provider, provider_item_id, uri, ext, duration,"
                "  embedded_art, file_mtime, is_available, stream_url,"
                "  stream_url_expires_at)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                source_params,
            )
        if stats_params:
            self._conn.executemany(
                "INSERT OR IGNORE INTO track_stats"
                " (track_id, favorite, play_count, last_played)"
                " VALUES (?, ?, ?, ?)",
                stats_params,
            )
        if source_params:
            logger.info(
                "KAMP-540 v45 backfill: populated %d track_sources/track_stats rows",
                len(source_params),
            )

    # ------------------------------------------------------------------
    # KAMP-541 canonical-track collapse (shared by the v46 migration and the
    # scan-time reconcile in upsert_many)
    # ------------------------------------------------------------------

    def _ensure_track_source(self, track_id: int) -> None:
        """Derive a track_sources row from the tracks columns if one is missing.

        Honours the KAMP-540 hand-off invariant: a track scanned before 540 (or
        whose 540 backfill was skipped) may have no source row. Never bare-merge
        assuming it exists. Skips on a uri-UNIQUE collision (slash-form dup).
        """
        if self._conn.execute(
            "SELECT 1 FROM track_sources WHERE track_id = ? LIMIT 1", (track_id,)
        ).fetchone():
            return
        # KAMP-552 dropped file_path/source/sale_item_id (and the per-source
        # columns) from *tracks*; read them from the tracks_with_stats view, which
        # re-derives them from the preferred track_sources row (and, while a legacy
        # column still exists on a pre-552 DB mid-migration, COALESCEs back to it).
        # Reading FROM tracks here raised "no such column: file_path" and aborted
        # every re-scan that merged into a source-less survivor.
        r = self._conn.execute(
            "SELECT file_path, source, sale_item_id, ext, duration, embedded_art,"
            " file_mtime, is_available, stream_url, stream_url_expires_at"
            " FROM tracks_with_stats WHERE id = ?",
            (track_id,),
        ).fetchone()
        if r is None:
            return
        uri, kind, provider, provider_item_id = _derive_source_fields(
            r["file_path"], r["source"], r["sale_item_id"]
        )
        if not uri:
            # Post-552 a source-less track derives nothing (its legacy columns are
            # gone); the view yields file_path=''. There is no source to recover —
            # bail rather than insert a bogus empty-uri row (which would also poison
            # the uri-UNIQUE collision guard below for every other such track).
            return
        if self._conn.execute(
            "SELECT 1 FROM track_sources WHERE uri = ?", (uri,)
        ).fetchone():
            return  # slash-form dup already present under another track — skip
        self._conn.execute(
            "INSERT INTO track_sources (track_id, kind, provider, provider_item_id,"
            " uri, ext, duration, embedded_art, file_mtime, is_available, stream_url,"
            " stream_url_expires_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                track_id,
                kind,
                provider,
                provider_item_id,
                uri,
                r["ext"],
                r["duration"],
                r["embedded_art"],
                r["file_mtime"],
                r["is_available"],
                r["stream_url"],
                r["stream_url_expires_at"],
            ),
        )

    def _repoint_track_refs(self, loser_id: int, survivor_id: int) -> None:
        """Repoint every reference from *loser_id* to *survivor_id* (KAMP-541).

        playlist_tracks (no UNIQUE — dedupe within a playlist by hand), deferred_ops
        (UNIQUE track_id — keep the survivor's op, drop the loser's), and the id-
        keyed player_state / queue_state (KAMP-536). Callers commit.
        """
        import json

        c = self._conn
        # playlist_tracks: drop the loser's entry in any playlist that already
        # holds the survivor (would otherwise become a phantom duplicate — no
        # UNIQUE constraint to catch it), then repoint the rest. Position gaps are
        # harmless (reads ORDER BY position).
        c.execute(
            "DELETE FROM playlist_tracks WHERE track_id = ? AND playlist_id IN"
            " (SELECT playlist_id FROM playlist_tracks WHERE track_id = ?)",
            (loser_id, survivor_id),
        )
        c.execute(
            "UPDATE playlist_tracks SET track_id = ? WHERE track_id = ?",
            (survivor_id, loser_id),
        )
        # deferred_ops: UNIQUE(track_id) — a blind UPDATE would abort if both have
        # a pending op. Keep the survivor's, drop the loser's; else repoint.
        if c.execute(
            "SELECT 1 FROM deferred_ops WHERE track_id = ?", (survivor_id,)
        ).fetchone():
            c.execute("DELETE FROM deferred_ops WHERE track_id = ?", (loser_id,))
        else:
            c.execute(
                "UPDATE deferred_ops SET track_id = ? WHERE track_id = ?",
                (survivor_id, loser_id),
            )
        # player_state.track_path stores the id as text (KAMP-536).
        c.execute(
            "UPDATE player_state SET track_path = ? WHERE track_path = ?",
            (str(survivor_id), str(loser_id)),
        )
        # queue_state.tracks is a JSON array of ids (KAMP-536).
        qrow = c.execute("SELECT tracks FROM queue_state WHERE id = 1").fetchone()
        if qrow is not None:
            try:
                ids = json.loads(qrow["tracks"])
            except (ValueError, TypeError):
                ids = []
            if isinstance(ids, list) and loser_id in ids:
                ids = [survivor_id if x == loser_id else x for x in ids]
                c.execute(
                    "UPDATE queue_state SET tracks = ? WHERE id = 1", (json.dumps(ids),)
                )
        # KAMP-841: review membership and change history (no-op before v68).
        self._repoint_review_refs(loser_id, survivor_id)

    def _merge_track_into(self, survivor_id: int, loser_id: int) -> None:
        """Merge the loser track row into the survivor (KAMP-541, design §7).

        Both must be the same logical track. Combines stats onto the survivor's
        tracks columns (MAX/MAX/latest — so reads still on those columns converge,
        fixing KAMP-532), COALESCE-merges identity (streaming display_* win;
        non-empty mb/genre/label win), re-parents track_sources, repoints refs,
        deletes the loser, re-derives track_stats from the merged columns, and
        realigns the survivor's legacy columns to its preferred source. Caller
        owns the transaction/commit.
        """
        import time

        c = self._conn
        self._ensure_track_source(survivor_id)
        self._ensure_track_source(loser_id)
        # Merge the loser's stats into the survivor's track_stats — the sole stat
        # store (KAMP-539): MAX favorite/play_count, latest last_played, read from
        # both track_stats rows now, before the loser (and its cascading stats row)
        # is deleted below. Fixes KAMP-532 without touching the legacy tracks columns.
        c.execute(
            "INSERT INTO track_stats"
            " (track_id, favorite, play_count, last_played, updated_at)"
            " SELECT ?, COALESCE(MAX(favorite), 0), COALESCE(MAX(play_count), 0),"
            "   NULLIF(COALESCE(MAX(last_played), 0), 0), ?"
            " FROM track_stats WHERE track_id IN (?, ?)"
            " ON CONFLICT(track_id) DO UPDATE SET favorite = excluded.favorite,"
            "   play_count = excluded.play_count, last_played = excluded.last_played,"
            "   updated_at = excluded.updated_at",
            (survivor_id, time.time(), survivor_id, loser_id),
        )
        # Identity: streaming display_* win if the survivor's is NULL; non-empty
        # mb/genre/label fill a blank survivor field from the loser.
        # display_artist (v55) is guarded: this merge also runs from the v42/v50
        # migration heals, where the column does not exist yet.
        track_cols = {r[1] for r in c.execute("PRAGMA table_info(tracks)")}
        artist_clause = (
            " display_artist = COALESCE(display_artist,"
            "   (SELECT display_artist FROM tracks WHERE id=?)),"
            if "display_artist" in track_cols
            else ""
        )
        # KAMP-840: decide provenance from the values before they merge.
        provenance = self._merged_tag_sources(survivor_id, loser_id, track_cols)
        c.execute(
            "UPDATE tracks SET"
            " mb_release_id = CASE WHEN mb_release_id != '' THEN mb_release_id"
            "   ELSE (SELECT mb_release_id FROM tracks WHERE id=?) END,"
            " mb_recording_id = CASE WHEN mb_recording_id != '' THEN mb_recording_id"
            "   ELSE (SELECT mb_recording_id FROM tracks WHERE id=?) END,"
            " genre = CASE WHEN genre != '' THEN genre"
            "   ELSE (SELECT genre FROM tracks WHERE id=?) END,"
            " label = CASE WHEN label != '' THEN label"
            "   ELSE (SELECT label FROM tracks WHERE id=?) END,"
            f"{artist_clause}"
            " display_title = COALESCE(display_title, (SELECT display_title FROM tracks WHERE id=?)),"
            " display_album = COALESCE(display_album, (SELECT display_album FROM tracks WHERE id=?)),"
            " display_album_artist = COALESCE(display_album_artist,"
            "   (SELECT display_album_artist FROM tracks WHERE id=?))"
            " WHERE id=?",
            (
                loser_id,
                loser_id,
                loser_id,
                loser_id,
                *([loser_id] if artist_clause else []),
                loser_id,
                loser_id,
                loser_id,
                survivor_id,
            ),
        )
        # KAMP-850: a stream row knows no details, so the first download onto one
        # brings the file's. Blank is NULL, "" or 0. Guarded like display_artist.
        details = [n for n in DETAIL_FIELDS if n in track_cols]
        if details:
            fills = ", ".join(
                f"{n} = COALESCE(NULLIF({n}, {DETAIL_BLANKS[n]!r}),"
                f" (SELECT {n} FROM tracks WHERE id = :loser))"
                for n in details
            )
            c.execute(
                f"UPDATE tracks SET {fills} WHERE id = :survivor",
                {"survivor": survivor_id, "loser": loser_id},
            )
        if provenance:
            self._record_tag_sources({survivor_id: provenance})
        # Re-parent the loser's sources onto the survivor.
        c.execute(
            "UPDATE track_sources SET track_id = ? WHERE track_id = ?",
            (survivor_id, loser_id),
        )
        self._repoint_track_refs(loser_id, survivor_id)
        # Delete the loser (its sources are re-parented; its stats cascade away;
        # the survivor's merged stats were written to track_stats above).
        c.execute("DELETE FROM tracks WHERE id = ?", (loser_id,))
        # Realign the survivor's identity file_path to its (now combined) preferred
        # source so it is found by the local path once a file joins a stream.
        self._sync_tracks_row_to_preferred_source(survivor_id)
        # KAMP-841: a merge is not an edit. The survivor's COALESCE-filled
        # fields become its reviews' baseline, and a membership repointed from
        # the loser drops the loser's hash (review F3).
        self._rebaseline_review_tracks([survivor_id])

    def _merged_tag_sources(
        self, survivor_id: int, loser_id: int, track_cols: set[str]
    ) -> dict[str, TagSource]:
        """The survivor's new sources after a merge (KAMP-840, amendment 4).

        The source follows the value that is kept. The merge keeps the
        survivor's names, dates and numbers, and fills only a blank mb id,
        genre, label or detail field, or a NULL display override, from the
        loser. Those
        filled fields take the loser's source; every other field keeps the
        survivor's. One exception: a survivor with no row for a field whose
        value equals the loser's (the KAMP-812 heal copies the owned row's
        values onto a wishlist row, which has none) takes the loser's
        source, because the value is the loser's. Must run before the
        UPDATE that merges the values.
        """
        display = [c for c in DISPLAY_FIELDS if c in track_cols]
        # The heals in _migrate merge before the detail columns exist.
        details = [n for n in DETAIL_FIELDS if n in track_cols]
        cols = [*CORE_TAG_FIELDS, *details, *display]
        rows = {
            r["id"]: r
            for r in self._conn.execute(
                f"SELECT id, {', '.join(cols)} FROM tracks WHERE id IN (?, ?)",
                (survivor_id, loser_id),
            )
        }
        s, lo = rows.get(survivor_id), rows.get(loser_id)
        if s is None or lo is None:
            return {}
        stored = {
            (r["track_id"], r["field"]): parse_source(r["source"])
            for r in self._conn.execute(
                "SELECT track_id, field, source FROM track_tag_sources"
                " WHERE track_id IN (?, ?)",
                (survivor_id, loser_id),
            )
        }
        taken: set[str] = {
            name
            for name in ("mb_release_id", "mb_recording_id", "genre", "label")
            if s[name] == "" and lo[name] != ""
        }
        taken |= {
            DISPLAY_FIELDS[c] for c in display if s[c] is None and lo[c] is not None
        }
        taken |= {n for n in details if not s[n] and lo[n]}
        taken |= {
            name
            for name in (*CORE_TAG_FIELDS, *details)
            if (survivor_id, name) not in stored and s[name] == lo[name]
        }
        out: dict[str, TagSource] = {}
        for name in taken:
            source = stored.get((loser_id, name), "import")
            if source != stored.get((survivor_id, name), "import"):
                out[name] = source
        return out

    def _reconcile_scanned_tracks(self, canonical_keys: "list[str]") -> None:
        """Attach a newly-upserted delivery to its existing canonical (KAMP-541).

        Symmetric in the two directions a fork can arrive:
          - a downloaded FILE for an album that was streamed (the file scanner's
            "download a streamed album" case), and
          - a synced STREAM for an album that was already downloaded (bandcamp
            sync bringing a stream in for the first time — otherwise upsert_many
            forks a stream-only row next to the local canonical, re-creating the
            KAMP-532 duplicate).

        For each just-upserted row, find the ONE sibling that lacks the kind this
        row supplies (a stream-only sibling for a file row; a file-only sibling
        for a stream row) and merge into it, keeping the INCUMBENT (the sibling
        that existed before this upsert batch) as survivor so live references
        stay valid. Matches by (album_id, track_number, disc_number) with
        agreeing sale_item_id, or by sale_item_id for a loose single; a >1 or
        ambiguous match is left alone (the migration quarantines those). Caller
        owns the commit.
        """
        for key in canonical_keys:
            # KAMP-552: resolve the just-upserted delivery by its source uri, then
            # read identity/provenance from the view (sale_item_id derives from
            # track_sources.provider_item_id there).
            tid = self._resolve_track_id(key)
            if tid is None:
                continue
            row = self._conn.execute(
                "SELECT id, album_id, track_number, disc_number, sale_item_id"
                " FROM tracks_with_stats WHERE id = ?",
                (tid,),
            ).fetchone()
            if row is None:
                continue
            # The sibling must be missing the kind this row supplies, so the merge
            # yields a clean file+stream canonical rather than a duplicate kind.
            row_has_file = self._conn.execute(
                "SELECT 1 FROM track_sources WHERE track_id = ? AND kind = 'file'",
                (row["id"],),
            ).fetchone()
            missing_kind = "file" if row_has_file else "stream"
            no_kind_src = (
                " AND NOT EXISTS (SELECT 1 FROM track_sources s"
                f" WHERE s.track_id = t.id AND s.kind = '{missing_kind}')"
            )
            if row["album_id"] is not None:
                cands = self._conn.execute(
                    "SELECT t.id FROM tracks_with_stats t WHERE t.id != ? AND t.album_id = ?"
                    " AND t.track_number = ? AND t.disc_number = ?"
                    " AND (t.sale_item_id IS NULL OR ? IS NULL OR t.sale_item_id = ?)"
                    + no_kind_src,
                    (
                        row["id"],
                        row["album_id"],
                        row["track_number"],
                        row["disc_number"],
                        row["sale_item_id"],
                        row["sale_item_id"],
                    ),
                ).fetchall()
            elif row["sale_item_id"]:
                cands = self._conn.execute(
                    "SELECT t.id FROM tracks_with_stats t WHERE t.id != ? AND t.album_id IS NULL"
                    " AND t.sale_item_id = ?" + no_kind_src,
                    (row["id"], row["sale_item_id"]),
                ).fetchall()
            else:
                continue
            if len(cands) == 1:
                # *row* is the just-upserted delivery; *cands[0]* is the
                # pre-existing sibling. Keep the INCUMBENT as survivor (opposite
                # of the offline migration, which prefers the file row): a live
                # queue / open album view already references the incumbent's id
                # and uri, and the merge deletes the loser — so surviving the
                # incumbent keeps those references valid (preferred_source still
                # resolves the file for playback, and a stale bandcamp:// uri
                # still resolves via resolve_track_id). Content and art are
                # realigned onto the survivor by _sync_tracks_row_to_preferred_
                # source inside the merge, so nothing owned is lost.
                self._merge_track_into(cands[0]["id"], row["id"])

    def _heal_collapse_art(self) -> None:
        """Re-sync every track's legacy per-source columns from its preferred source.

        The KAMP-541 v46 collapse omitted embedded_art/file_mtime when realigning a
        merged track to its preferred (file) source, so downloaded-and-streamed
        albums lost their cover art. Re-running the (now-fixed) sync over every
        track restores embedded_art + file_mtime, then album aggregates are
        refreshed. Idempotent — a single-source track syncs to itself. Caller owns
        the transaction/commit.
        """
        ids = [
            r[0]
            for r in self._conn.execute(
                "SELECT DISTINCT track_id FROM track_sources"
            ).fetchall()
        ]
        for tid in ids:
            self._sync_tracks_row_to_preferred_source(tid)
        album_ids = [
            r[0] for r in self._conn.execute("SELECT id FROM albums").fetchall()
        ]
        self._refresh_album_aggregates(album_ids)
        self._rebuild_fts()

    def _has_collapsible_siblings(self) -> bool:
        """True if any bucket would hold >1 tracks row (KAMP-541 pre-flight).

        Cheap existence check so the v46 collapse skips the backup + work on a
        library that has no downloaded-streaming duplicates. Over-triggers only on
        buckets that later quarantine — acceptable (a backup is never wrong).
        """
        return (
            self._conn.execute(
                "SELECT 1 WHERE"
                " EXISTS (SELECT 1 FROM tracks WHERE album_id IS NOT NULL"
                "   GROUP BY album_id, track_number, disc_number HAVING COUNT(*) > 1)"
                " OR EXISTS (SELECT 1 FROM tracks"
                "   WHERE album_id IS NULL AND sale_item_id IS NOT NULL"
                "   GROUP BY sale_item_id HAVING COUNT(*) > 1)"
            ).fetchone()
            is not None
        )

    def _collapse_canonical_tracks(self) -> None:
        """Merge every streaming+local sibling pair into one canonical track.

        Buckets sibling tracks rows (album rows by (album_id, track_number,
        disc_number) with agreeing sale_item_id; loose singles by sale_item_id
        only; everything else solo), quarantines ambiguous buckets (>2 rows, or a
        duplicate (provider,kind)), and merges each mergeable bucket into its
        survivor — the local file row if present, else the lowest id. Caller wraps
        this in a transaction + backup.
        """
        rows = self._conn.execute(
            "SELECT id, album_id, track_number, disc_number, sale_item_id, source"
            " FROM tracks"
        ).fetchall()

        def _kind(r: sqlite3.Row) -> str:
            return "file" if r["source"] == "local" else "stream"

        def _provider(r: sqlite3.Row) -> str:
            return (
                "bandcamp" if (r["source"] == "bandcamp" or r["sale_item_id"]) else ""
            )

        buckets: dict[tuple[Any, ...], list[sqlite3.Row]] = {}
        for r in rows:
            if r["album_id"] is None:
                key = (
                    ("sid", r["sale_item_id"])
                    if r["sale_item_id"]
                    else ("solo", r["id"])
                )
            else:
                key = ("album", r["album_id"], r["track_number"], r["disc_number"])
            buckets.setdefault(key, []).append(r)

        touched_album_ids: set[int] = set()
        quarantined = 0
        for bucket in buckets.values():
            if len(bucket) < 2:
                continue
            distinct_sids = {r["sale_item_id"] for r in bucket if r["sale_item_id"]}
            pks = [(_provider(r), _kind(r)) for r in bucket]
            if len(bucket) > 2 or len(distinct_sids) > 1 or len(set(pks)) != len(pks):
                quarantined += 1
                continue
            # Survivor = the local file row if present, else the lowest id. The
            # file row already carries the content we keep (art, mtime, path, and
            # the user's tags), so the merge transplants less and the canonical
            # defaults to the owned copy's metadata rather than the stream's.
            ordered = sorted(bucket, key=lambda r: (r["source"] != "local", r["id"]))
            survivor_id = ordered[0]["id"]
            for r in ordered:
                if r["album_id"] is not None:
                    touched_album_ids.add(r["album_id"])
            for loser in ordered[1:]:
                self._merge_track_into(survivor_id, loser["id"])

        if touched_album_ids:
            self._refresh_album_aggregates(list(touched_album_ids))
        self._rebuild_fts()
        if quarantined:
            logger.warning(
                "KAMP-541 collapse: %d ambiguous bucket(s) quarantined (left"
                " un-merged; resolve manually)",
                quarantined,
            )

    def _create_tracks_sale_item_id_index(self) -> None:
        """Create the lookup index on tracks.sale_item_id (KAMP-528).

        Kept out of _DDL: executescript runs the whole _DDL before the v41
        migration adds the column, so a CREATE INDEX there would reference a
        not-yet-existing column on an upgrading DB. Guarded on column presence so
        the narrow migration unit tests (which build a partial schema) don't fail.
        """
        track_cols = {
            r[1] for r in self._conn.execute("PRAGMA table_info(tracks)").fetchall()
        }
        if "sale_item_id" not in track_cols:
            return
        self._conn.execute(
            "CREATE INDEX IF NOT EXISTS tracks_sale_item_id_idx"
            " ON tracks(sale_item_id)"
        )

    def _create_sale_item_id_unique_index(self) -> None:
        """Enforce one album per sale_item_id via a partial UNIQUE index (KAMP-523).

        Defensive: if a duplicate somehow survives the heal, log and continue
        rather than aborting the migration (identity linking still resolves
        deterministically via LIMIT 1) — a failed migration would make the DB
        unopenable, which is far worse than a missing guard index.
        """
        album_cols = {
            r[1] for r in self._conn.execute("PRAGMA table_info(albums)").fetchall()
        }
        if "sale_item_id" not in album_cols:
            # Minimal/partial schema (only seen in narrow migration unit tests);
            # a real DB gains the column in the v24 albums migration.
            return
        try:
            self._conn.execute(
                "CREATE UNIQUE INDEX IF NOT EXISTS albums_sale_item_id_uidx"
                " ON albums(sale_item_id) WHERE sale_item_id IS NOT NULL"
            )
        except sqlite3.IntegrityError:  # pragma: no cover - defensive
            logger.warning(
                "Could not create UNIQUE index on albums.sale_item_id — duplicate"
                " sale_item_ids remain; identity linking falls back to"
                " deterministic LIMIT-1 resolution."
            )

    def _heal_forked_albums(self) -> None:
        """Merge albums forked by tag divergence, for the provably-same subset.

        See the v39 migration comment for the safety rationale. This backs the DB
        up before any merge and logs every merge at INFO. Generalizes the
        human-in-the-loop scripts/merge_forked_album.sh for the identity-provable
        pairs only.
        """
        album_cols = {
            r[1] for r in self._conn.execute("PRAGMA table_info(albums)").fetchall()
        }
        if "sale_item_id" not in album_cols:
            # Minimal/partial schema (narrow migration unit tests only); a real
            # DB gains sale_item_id in the v24 albums migration, so there is
            # nothing Bandcamp-linked to heal here.
            return

        merge_into: dict[int, int] = {}

        # (a) Multiple album rows carrying the same non-null sale_item_id.
        for r in self._conn.execute(
            "SELECT sale_item_id, GROUP_CONCAT(id) AS ids, COUNT(*) AS n"
            " FROM albums WHERE sale_item_id IS NOT NULL"
            " GROUP BY sale_item_id HAVING n > 1"
        ).fetchall():
            ids = sorted(int(x) for x in r["ids"].split(","))
            keep = ids[0]
            for drop in ids[1:]:
                merge_into[drop] = keep

        # (b) A row WITH NO sale_item_id of its own that normalizes onto a
        #     sale_item_id-bearing row whose collection band/title also matches —
        #     the classic whitespace fork (the old code minted an un-provenanced
        #     local album next to the streaming origin).
        #
        # `loc.sale_item_id IS NULL` is load-bearing: a row that carries its OWN
        # non-null id is a distinct release (Bandcamp ids are 1:1 with releases),
        # so it must never be folded into a different id's album — doing so would
        # collapse two genuinely-different purchases that merely share a name.
        # Guarded on the settled band_name/item_title columns (older
        # bandcamp_collection schemas predate them), mirroring the v24 migration.
        bcc_cols = {
            r[1]
            for r in self._conn.execute(
                "PRAGMA table_info(bandcamp_collection)"
            ).fetchall()
        }
        for r in (self._conn.execute("""
            SELECT loc.id AS drop_id, org.id AS keep_id
            FROM albums loc
            JOIN albums org
              ON org.sale_item_id IS NOT NULL
             AND loc.id != org.id
             AND TRIM(loc.album_artist) = TRIM(org.album_artist) COLLATE NOCASE
             AND TRIM(loc.album)        = TRIM(org.album)        COLLATE NOCASE
            JOIN bandcamp_collection bc ON bc.sale_item_id = org.sale_item_id
            WHERE loc.sale_item_id IS NULL
              AND TRIM(loc.album_artist) = TRIM(bc.band_name)  COLLATE NOCASE
              AND TRIM(loc.album)        = TRIM(bc.item_title) COLLATE NOCASE
            """).fetchall() if {"band_name", "item_title"} <= bcc_cols else []):
            keep, drop = r["keep_id"], r["drop_id"]
            if drop != keep and drop not in merge_into:
                merge_into[drop] = keep

        if not merge_into:
            return

        # Back up before mutating. Connection.backup copies the live DB (incl.
        # WAL) consistently — a plain file copy could miss un-checkpointed WAL.
        ts = _time.strftime("%Y%m%d-%H%M%S")
        backup_path = self._db_path.with_name(f"{self._db_path.name}.bak-{ts}")
        try:
            dest = sqlite3.connect(str(backup_path))
            with dest:
                self._conn.backup(dest)
            dest.close()
            logger.info("KAMP-523 heal: backed up library to %s", backup_path)
        except Exception as exc:  # pragma: no cover - backup is best-effort
            logger.warning("KAMP-523 heal: backup failed (%s); aborting heal", exc)
            return

        for drop, keep in merge_into.items():
            self._merge_album_pair(keep, drop)
        logger.info("KAMP-523 heal: merged %d forked album row(s)", len(merge_into))

    def _tracks_by_sale_item(self, sale_item_id: str) -> dict[tuple[int, int], int]:
        """Map (disc_number, track_number) -> track id for one sale item."""
        rows = self._conn.execute(
            "SELECT DISTINCT t.id, t.disc_number, t.track_number"
            " FROM tracks t JOIN track_sources s ON s.track_id = t.id"
            # A sale id names a purchase. Never a wishlist row, whose ids share
            # no namespace with sale ids by contract only (KAMP-804/810).
            " WHERE s.provider_item_id = ? AND s.provider <> ?",
            (sale_item_id, WISHLIST_PROVIDER),
        ).fetchall()
        return {
            (int(r["disc_number"]), int(r["track_number"])): int(r["id"]) for r in rows
        }

    def _heal_repurchased_releases(self) -> None:
        """Collapse track sets duplicated by buying one release twice (KAMP-682).

        Two bandcamp_collection rows can share a tralbum_id — the stable release
        identity — while carrying different sale_item_ids. Track identity keyed
        on sale_item_id, so the second purchase ingested a whole second track
        set and the album showed double its tracks.

        Only the provable case is healed: one sale item's tracks carry file
        sources and the other's are stream-only. Anything ambiguous — both
        stream-only, both with files, or tracks that do not correspond
        one-to-one — is left alone rather than guessed at, mirroring the
        KAMP-541 collapse. Merging (not deleting) preserves play counts and
        moves queue/player/deferred_ops references, none of which
        foreign_key_check can see.
        """
        cols = {
            r[1]
            for r in self._conn.execute(
                "PRAGMA table_info(bandcamp_collection)"
            ).fetchall()
        }
        if "tralbum_id" not in cols:
            # Partial/synthetic schema from a narrow migration test.
            return

        groups = self._conn.execute(
            "SELECT tralbum_id, GROUP_CONCAT(sale_item_id) AS sids"
            " FROM bandcamp_collection"
            " GROUP BY tralbum_id HAVING COUNT(*) > 1"
        ).fetchall()

        # (loser_track_id, survivor_track_id) pairs, resolved before any write.
        merges: list[tuple[int, int]] = []
        album_ids: set[int] = set()
        for g in groups:
            if not _is_tralbum_id(str(g["tralbum_id"])):
                continue
            sids = str(g["sids"]).split(",")
            sets = {sid: self._tracks_by_sale_item(sid) for sid in sids}
            with_files = [
                sid
                for sid in sids
                if self._conn.execute(
                    "SELECT 1 FROM track_sources WHERE provider_item_id = ?"
                    "   AND provider <> ? AND kind = 'file' LIMIT 1",
                    (sid, WISHLIST_PROVIDER),
                ).fetchone()
            ]
            losers = [sid for sid in sids if sets[sid] and sid not in with_files]
            # Exactly one file-bearing winner and at least one stream-only
            # loser, or we cannot tell which copy the user actually wants.
            if len(with_files) != 1 or not losers:
                if losers or len(with_files) > 1:
                    logger.info(
                        "KAMP-682 heal: leaving tralbum_id %s alone — "
                        "%d file-bearing and %d stream-only sale item(s)",
                        g["tralbum_id"],
                        len(with_files),
                        len(losers),
                    )
                continue
            survivors = sets[with_files[0]]
            for sid in losers:
                for key, loser_id in sets[sid].items():
                    survivor_id = survivors.get(key)
                    # No positional counterpart: not provably the same track.
                    if survivor_id is None or survivor_id == loser_id:
                        continue
                    merges.append((loser_id, survivor_id))
                    row = self._conn.execute(
                        "SELECT album_id FROM tracks WHERE id = ?", (survivor_id,)
                    ).fetchone()
                    if row and row["album_id"]:
                        album_ids.add(int(row["album_id"]))

        if not merges:
            return
        if not self._backup_db("KAMP-682 repurchase heal"):
            return

        for loser_id, survivor_id in merges:
            self._merge_track_into(survivor_id, loser_id)
        # tracks_fts has no triggers and is synced by hand, so the merged-away
        # rows would stay searchable without this.
        self._rebuild_fts()
        # Aggregates are averaged over the track set — play_count_avg and the
        # source badge are both wrong until the denominator is corrected. Runs
        # after the merges so the track_genres cascade has already settled.
        if album_ids:
            self._refresh_album_aggregates(sorted(album_ids))
        logger.info(
            "KAMP-682 heal: merged %d duplicate track(s) from re-purchased releases",
            len(merges),
        )

    def _merge_album_pair(self, keep: int, drop: int) -> None:
        """Fold album *drop* into *keep*, merging the duplicate artist too.

        Mirrors scripts/merge_forked_album.sh: move tracks, merge artists
        (preserving play_time), delete the orphan album, normalize the surviving
        names to their trimmed canonical form (so the pair can't re-fork on
        whitespace), and recompute albums.source.
        """
        keep_row = self._conn.execute(
            "SELECT album_artist, album, artist_id FROM albums WHERE id=?", (keep,)
        ).fetchone()
        drop_row = self._conn.execute(
            "SELECT artist_id FROM albums WHERE id=?", (drop,)
        ).fetchone()
        if keep_row is None or drop_row is None:  # pragma: no cover - defensive
            return
        canon = keep_row["album_artist"].strip()
        keep_album = keep_row["album"]
        keep_artist = keep_row["artist_id"]
        drop_artist = drop_row["artist_id"]

        logger.info(
            "KAMP-523 heal: merging album %d into %d (canonical artist %r)",
            drop,
            keep,
            canon,
        )

        # 1. Move the drop album's tracks onto keep.
        self._conn.execute(
            "UPDATE tracks SET album_id=? WHERE album_id=?", (keep, drop)
        )
        # 2. Delete the now-empty duplicate album.
        self._conn.execute("DELETE FROM albums WHERE id=?", (drop,))
        # 3. Merge the duplicate artist: fold play_time into the survivor,
        #    repoint album refs, delete the loser if nothing else references it.
        if keep_artist and drop_artist and keep_artist != drop_artist:
            self._conn.execute(
                "UPDATE artists SET play_time = play_time"
                " + (SELECT IFNULL(play_time,0) FROM artists WHERE id=?)"
                " WHERE id=?",
                (drop_artist, keep_artist),
            )
            self._conn.execute(
                "UPDATE albums SET artist_id=? WHERE artist_id=?",
                (keep_artist, drop_artist),
            )
            self._conn.execute(
                "DELETE FROM artists WHERE id=?"
                " AND NOT EXISTS (SELECT 1 FROM albums WHERE artist_id=?)",
                (drop_artist, drop_artist),
            )
        # 4. Normalize the surviving names to canonical (trimmed) form so the
        #    whitespace divergence that forked them cannot recur — BUT only if no
        #    other album already occupies the (canon, keep_album) slot. A distinct
        #    release that legitimately shares this name (different sale_item_id)
        #    would otherwise trip UNIQUE(album_artist, album) and abort the whole
        #    migration, bricking the DB. When a collision looms we keep the
        #    current name; the sale_item_id link preserves identity regardless.
        collision = self._conn.execute(
            "SELECT 1 FROM albums WHERE album_artist=? AND album=? AND id!=?",
            (canon, keep_album, keep),
        ).fetchone()
        if collision is None and canon != keep_row["album_artist"]:
            self._conn.execute(
                "UPDATE albums SET album_artist=? WHERE id=?", (canon, keep)
            )
            self._conn.execute(
                "UPDATE tracks SET album_artist=?, artist=? WHERE album_id=?",
                (canon, canon, keep),
            )
            if keep_artist:
                self._conn.execute(
                    "UPDATE artists SET name=? WHERE id=?"
                    " AND NOT EXISTS (SELECT 1 FROM artists WHERE name=? AND id!=?)",
                    (canon, keep_artist, canon, keep_artist),
                )
            # Keep bandcamp_collection.band_name consistent with the canonical name.
            self._conn.execute(
                "UPDATE bandcamp_collection SET band_name=?"
                " WHERE sale_item_id = (SELECT sale_item_id FROM albums WHERE id=?)"
                "   AND sale_item_id IS NOT NULL",
                (canon, keep),
            )
        elif collision is not None:
            logger.warning(
                "KAMP-523 heal: album %d kept name %r (canonical %r collides with a"
                " distinct release) — merge completed without rename",
                keep,
                keep_row["album_artist"],
                canon,
            )
        # 6. Recompute albums.source from the surviving tracks.
        self._conn.execute(
            f"UPDATE albums SET source = {_ALBUM_SOURCE_SUBQUERY} WHERE id=?",
            (keep,),
        )

    def _rebuild_fts(self) -> None:
        """Rebuild the FTS index from the current contents of the tracks table.

        Uses COALESCE with display override columns when they exist (v35+).
        Falls back to the canonical columns during early migration runs where
        the display columns have not yet been added.
        """
        cols = {
            r[1] for r in self._conn.execute("PRAGMA table_info(tracks)").fetchall()
        }
        # FTS5 can't ALTER, so grow the schema by recreating — but only when the
        # genre column is missing (KAMP-601), which confines the destructive DDL
        # to the one-time heal and leaves the ~10 runtime bulk callers as plain
        # DELETE+INSERT (no schema-cookie churn across the connection pool).
        # .execute (not executescript) keeps it inside the caller's transaction.
        fts_cols = {
            r[1] for r in self._conn.execute("PRAGMA table_info(tracks_fts)").fetchall()
        }
        if "genre" not in fts_cols:
            self._conn.execute("DROP TABLE IF EXISTS tracks_fts")
            self._conn.execute(_TRACKS_FTS_CREATE)
        # Genre value is guarded on the tracks column existing: the early-heal
        # (v2/v42/v50) path runs before genre is added, so insert '' there.
        genre_val = ", genre" if "genre" in cols else ", ''"
        self._conn.execute("DELETE FROM tracks_fts")
        if "display_title" in cols:
            # display_artist arrived at v55, well after display_title (v35): this
            # rebuild also runs inside the v2/v42/v50 migration steps, where the
            # column does not exist yet — guard it separately or those upgrades
            # crash with "no such column".
            artist_expr = (
                "COALESCE(display_artist, artist)"
                if "display_artist" in cols
                else "artist"
            )
            self._conn.execute(
                "INSERT INTO tracks_fts(rowid, title, artist, album_artist, album, genre) "
                "SELECT id"
                ", COALESCE(display_title, title)"
                f", {artist_expr}"
                ", COALESCE(display_album_artist, album_artist)"
                ", COALESCE(display_album, album)"
                f"{genre_val}"
                " FROM tracks"
            )
        else:
            self._conn.execute(
                "INSERT INTO tracks_fts(rowid, title, artist, album_artist, album, genre) "
                f"SELECT id, title, artist, album_artist, album{genre_val} FROM tracks"
            )
        self._conn.execute("DELETE FROM playlists_fts")
        self._conn.execute(
            "INSERT INTO playlists_fts(rowid, title) SELECT id, title FROM playlists"
        )

    def _refresh_track_fts_row(self, track_id: int) -> None:
        """Re-index one track's FTS row with display overrides applied.

        Runtime-only (assumes the current schema): callers running inside
        migrations must use _rebuild_fts, which guards for missing display
        columns. Caller commits.
        """
        self._conn.execute("DELETE FROM tracks_fts WHERE rowid=?", (track_id,))
        self._conn.execute(
            "INSERT INTO tracks_fts(rowid, title, artist, album_artist, album, genre)"
            " SELECT id"
            ", COALESCE(display_title, title)"
            ", COALESCE(display_artist, artist)"
            ", COALESCE(display_album_artist, album_artist)"
            ", COALESCE(display_album, album)"
            ", genre"
            " FROM tracks WHERE id=?",
            (track_id,),
        )

    # ------------------------------------------------------------------
    # Session management
    # ------------------------------------------------------------------

    def get_session(self, service: str) -> dict[str, Any] | None:
        """Return the stored session data for *service*, or None if absent.

        On macOS, reads from the Data Protection Keychain (stable across app
        updates) with a one-time migration from the Login Keychain for existing
        credentials (``macos_keychain._migrate_from_login_keychain``, KAMP-753).
        Falls back to the Login Keychain in unsigned dev builds.
        On other platforms, reads from the ``keyring`` backend with exponential
        backoff on transient lock errors.  Falls through to the DB column when
        no keychain is available.
        """
        logger.debug("get_session: reading keychain for service=%s", service)

        # --- macOS: Data Protection Keychain (or Login Keychain fallback) ----
        if _mac_kc is not None:
            _MAX_RETRIES = 3
            _dpc_responded = False  # True when DPC answered without error
            for attempt in range(_MAX_RETRIES):
                try:
                    raw = _mac_kc.get_password("kamp", service)
                    _dpc_responded = True
                    if raw is not None:
                        logger.debug(
                            "get_session: keychain hit for service=%s", service
                        )
                        return json.loads(raw)  # type: ignore[no-any-return]
                    break  # absent — check for migration, then fall through to DB
                except keyring.errors.KeyringLocked as exc:
                    delay = 0.5 * (2**attempt)
                    logger.debug(
                        "get_session: keychain locked for service=%s"
                        " (attempt %d/%d, retry in %.1fs): %s",
                        service,
                        attempt + 1,
                        _MAX_RETRIES,
                        delay,
                        exc,
                    )
                    _time.sleep(delay)
                except keyring.errors.KeyringError as exc:
                    logger.warning(
                        "get_session: keychain read failed for service=%s (%s: %s)",
                        service,
                        type(exc).__name__,
                        exc,
                    )
                    break
            else:
                logger.warning(
                    "get_session: keychain still locked after %d retries for service=%s;"
                    " credentials may appear missing until the keychain unlocks",
                    _MAX_RETRIES,
                    service,
                )

            row = self._conn.execute(
                "SELECT session_json FROM sessions WHERE service = ?", (service,)
            ).fetchone()
            if row is None or row["session_json"] is None:
                logger.debug(
                    "get_session: no entry in keychain or DB for service=%s", service
                )
                return None
            logger.debug(
                "get_session: DB fallback hit for service=%s [backend=%s]",
                service,
                _credential_backend_id(),
            )
            return dict(json.loads(_maybe_unprotect(row["session_json"])))  # type: ignore[no-any-return]

        # --- keyring path (non-macOS, non-Windows-DPAPI) -----
        # On Windows we skip the OS keyring entirely: WinVaultKeyring caps
        # credentials at 2560 bytes which the Bandcamp blob exceeds, so the
        # call always fails for that service.  DPAPI in the DB fallback
        # provides equivalent per-user encryption without the size limit.
        # See KAMP-280 / KAMP-282.
        if _win_cred is None:
            _MAX_RETRIES = 3
            for attempt in range(_MAX_RETRIES):
                try:
                    raw = keyring.get_password("kamp", service)
                    if raw is not None:
                        logger.debug(
                            "get_session: keychain hit for service=%s", service
                        )
                        return json.loads(raw)  # type: ignore[no-any-return]
                    logger.debug(
                        "get_session: keychain returned no entry for service=%s",
                        service,
                    )
                    break  # key not present — no point retrying
                except keyring.errors.NoKeyringError:
                    break
                except keyring.errors.KeyringLocked as exc:
                    delay = 0.5 * (2**attempt)
                    logger.debug(
                        "get_session: keychain locked for service=%s"
                        " (attempt %d/%d, retry in %.1fs): %s",
                        service,
                        attempt + 1,
                        _MAX_RETRIES,
                        delay,
                        exc,
                    )
                    _time.sleep(delay)
                except keyring.errors.KeyringError as exc:
                    logger.warning(
                        "get_session: keychain read failed for service=%s (%s: %s)",
                        service,
                        type(exc).__name__,
                        exc,
                    )
                    break
                except Exception as exc:
                    # Backend may raise OSError/RuntimeError outside the keyring
                    # exception hierarchy (e.g. ctypes failures from
                    # WinVaultKeyring).  Fall through to the DB row instead of
                    # letting it propagate.
                    logger.warning(
                        "get_session: keychain read raised unexpected %s"
                        " for service=%s: %s",
                        type(exc).__name__,
                        service,
                        exc,
                    )
                    break
            else:
                logger.warning(
                    "get_session: keychain still locked after %d retries for"
                    " service=%s; credentials may appear missing until the"
                    " keychain unlocks",
                    _MAX_RETRIES,
                    service,
                )

        # --- DB fallback -------------------------------------
        row = self._conn.execute(
            "SELECT session_json FROM sessions WHERE service = ?", (service,)
        ).fetchone()
        if row is None or row["session_json"] is None:
            logger.debug(
                "get_session: no entry in keychain or DB for service=%s", service
            )
            return None
        logger.debug(
            "get_session: DB fallback hit for service=%s [backend=%s]",
            service,
            _credential_backend_id(),
        )
        return dict(json.loads(_maybe_unprotect(row["session_json"])))  # type: ignore[no-any-return]

    def set_session(self, service: str, data: dict[str, Any]) -> None:
        """Persist session data for *service*, replacing any existing entry.

        Where the credential goes depends on the platform:

        * macOS: the keychain via ``macos_keychain`` (Data Protection Keychain,
          or the Login Keychain when the helper cannot run -- KAMP-749/753).
        * Windows: a DPAPI-wrapped DB row. The OS keyring is skipped on purpose:
          WinVaultKeyring caps credentials at 2560 bytes and the Bandcamp blob
          exceeds it, so DPAPI *is* the store there (KAMP-280).
        * Anything else: ``keyring``.

        Fails closed (KAMP-750): when no confidentiality mechanism could be
        applied -- the keychain write did not verify, or DPAPI failed -- this
        raises ``CredentialStorageError`` instead of writing plaintext, and
        does so *before* touching the DB, so the user's previous login is left
        exactly as it was. ``KAMP_ALLOW_PLAINTEXT_CREDENTIALS=1`` restores the
        old plaintext fallback for platforms with no usable store.
        """
        payload = json.dumps(data)

        failure: BaseException | None
        if _mac_kc is not None:
            failure = _write_verified_secret(_mac_kc, service, payload)
        elif _win_cred is None:
            failure = _write_verified_secret(keyring, service, payload)
        else:
            failure = None  # Windows: the DPAPI row below is the store.

        session_json: str | None
        if _win_cred is not None and _mac_kc is None:
            # Raises CredentialStorageError if DPAPI fails (unless the escape
            # hatch is set): the wrap is the confidentiality mechanism here.
            session_json = _maybe_protect(payload, service)
        elif failure is None:
            session_json = None  # verified in the keychain; row is metadata-only
        elif _allow_plaintext_credentials():
            logger.warning(
                "set_session: storing service=%s as PLAINTEXT in the DB because"
                " %s=1 [backend=%s payload_len=%d]",
                service,
                ALLOW_PLAINTEXT_ENV,
                _credential_backend_id(),
                len(payload),
            )
            session_json = payload
        else:
            raise CredentialStorageError(service) from failure

        self._conn.execute(
            """
            INSERT INTO sessions (service, session_json, updated_at)
            VALUES (?, ?, ?)
            ON CONFLICT(service) DO UPDATE SET
                session_json = excluded.session_json,
                updated_at   = excluded.updated_at
            """,
            (service, session_json, _time.time()),
        )
        self._conn.commit()
        # Checkpoint on the write path too, not just on clear (KAMP-748).
        #
        # The UPSERT replaces session_json in place, so the *previous*
        # credential's page image is left in the WAL. Ordinary (PASSIVE)
        # checkpointing recycles those frames only as new frames are appended,
        # which is neither prompt nor guaranteed -- a live install was observed
        # with a 1.2 MB WAL four hours older than its last checkpoint. This
        # path also runs more often than clear_session: every login, every
        # username enrichment during sync, and every cookie prune.
        self._checkpoint_wal("set_session")

    def _checkpoint_wal(self, label: str) -> None:
        """TRUNCATE-checkpoint the WAL, warning if another reader blocked it.

        `PRAGMA wal_checkpoint` returns `(busy, log, checkpointed)` and reports
        `busy=1` *without raising* when another connection holds a read lock.
        Both credential paths ignored that, so a checkpoint that silently did
        nothing left the credential sitting in the WAL while the code believed
        it had been truncated.

        The daemon makes this reachable: connections are per-thread (KAMP-720)
        and sync/pipeline work runs in separate processes against the same file,
        so a logout concurrent with a sync can hit it. No single-threaded test
        can exercise the busy branch -- it always returns (0, 0, 0) -- so this
        is deliberately a warning rather than a retry loop; retrying under an
        unknown reader would just block the caller.
        """
        row = self._conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
        if row is not None and row[0]:
            logger.warning(
                "%s: WAL checkpoint was blocked by another reader"
                " (busy=%s log=%s checkpointed=%s); credential bytes may remain"
                " in %s-wal until a later checkpoint succeeds",
                label,
                row[0],
                row[1],
                row[2],
                self._db_path.name,
            )

    def clear_session(self, service: str) -> None:
        """Remove the session entry for *service* from keychain and DB."""
        if _mac_kc is not None:
            try:
                _mac_kc.delete_password("kamp", service)
            except keyring.errors.KeyringError as exc:
                logger.warning(
                    "clear_session: keychain delete failed for service=%s (%s: %s)",
                    service,
                    type(exc).__name__,
                    exc,
                )
        elif _win_cred is None:
            # Windows skips OS keyring entirely (see KAMP-280); the DELETE
            # below removes the DPAPI-wrapped row.
            try:
                keyring.delete_password("kamp", service)
            except (keyring.errors.NoKeyringError, keyring.errors.PasswordDeleteError):
                pass
            except keyring.errors.KeyringError as exc:
                logger.warning(
                    "clear_session: keychain delete failed for service=%s (%s: %s)",
                    service,
                    type(exc).__name__,
                    exc,
                )
            except Exception as exc:
                logger.warning(
                    "clear_session: keychain delete raised unexpected %s for"
                    " service=%s: %s",
                    type(exc).__name__,
                    service,
                    exc,
                )
        self._conn.execute("DELETE FROM sessions WHERE service = ?", (service,))
        self._conn.commit()
        # Truncate the WAL so deleted credential data (cookies, session keys) is
        # not recoverable from the WAL file after disconnect.  Via the shared
        # helper so a checkpoint blocked by another reader is reported rather
        # than assumed to have worked (KAMP-748).
        self._checkpoint_wal("clear_session")

    def _vacuum(self) -> None:
        """Rebuild the database file in place. Separate so tests can fail it."""
        self._conn.execute("VACUUM")
        self._conn.commit()

    def scrub_credential_residue(self) -> bool:
        """One-off erase of credential bytes already in freed pages (KAMP-748).

        `secure_delete=ON` stops *new* residue; it cannot reach bytes that were
        already in freed pages when it was turned on. Only rebuilding the file
        removes those, and every macOS install carries some: the v11->v12
        migration dropped a `sessions` table full of plaintext credentials under
        the FAST default, which does not zero whole freed pages.

        Returns True if the scrub ran, False if it was already done or could
        not run. Deliberately *not* called from `__init__`: `LibraryIndex` is
        constructed in spawn-mode sync and pipeline subprocess workers, so a
        VACUUM there would fire on every sync and contend with the daemon's own
        connections for the exclusive lock (`timeout=30`, so a 30s stall then
        "database is locked"). The daemon calls this once at startup instead.

        No `_backup_db` first, which inverts the usual heal convention. A backup
        would be a fresh permanent copy of exactly the bytes being erased. The
        risk that normally justifies a restore point is absent here: VACUUM
        rewrites the file but preserves every live row, and on failure SQLite
        rolls back and leaves the original intact.
        """
        if self.get_setting(_CREDENTIAL_SCRUB_MARKER) is not None:
            return False

        try:
            size = self._db_path.stat().st_size if self._db_path.exists() else 0
        except OSError:  # pragma: no cover - stat failure is not actionable
            size = 0

        # VACUUM builds the replacement before discarding the original, and in
        # WAL mode it writes the whole database through the WAL, so peak usage
        # is roughly twice the file. Checked rather than risked: running out of
        # space mid-rebuild on a multi-GB library is a bad way to find out.
        import shutil

        try:
            free = shutil.disk_usage(self._db_path.parent).free
        except OSError:  # pragma: no cover - unusual filesystem
            free = 0
        if size and free < size * 2:
            logger.warning(
                "credential residue scrub skipped: needs ~%d bytes free, has %d."
                " Will retry on the next start.",
                size * 2,
                free,
            )
            return False

        try:
            self._vacuum()
            # Without this the WAL stays at its peak -- VACUUM pushes the whole
            # database through it -- so the footprint silently doubles and
            # stays doubled.
            self._checkpoint_wal("credential residue scrub")
        except sqlite3.OperationalError as exc:
            # Almost always lock contention with another process holding the
            # database. The marker stays unset so the next start retries.
            logger.warning(
                "credential residue scrub could not run (%s);"
                " will retry on the next start",
                exc,
            )
            return False

        self.set_setting(_CREDENTIAL_SCRUB_MARKER, str(int(_time.time())))
        logger.info(
            "Credential residue scrub complete: %s rebuilt (was %d bytes, now %d)",
            self._db_path.name,
            size,
            self._db_path.stat().st_size if self._db_path.exists() else 0,
        )
        return True

    def _clear_healed_row(self, service: str, expected: str) -> bool:
        """NULL *service*'s session column, but only if it still holds *expected*.

        The guard is the whole point. The heal reads the row, then does work
        that can block for ten seconds on an unanswered keychain prompt, and
        nothing stops a second daemon running against the same database -- the
        dev app resolves the production library (KAMP-737). An unconditional
        NULL would destroy a credential written in that window, one the heal
        never migrated. Guarded, that interleaving is a no-op retried next
        start.
        """
        cursor = self._conn.execute(
            "UPDATE sessions SET session_json = NULL"
            " WHERE service = ? AND session_json = ?",
            (service, expected),
        )
        self._conn.commit()
        if cursor.rowcount == 0:
            logger.warning(
                "heal_plaintext_sessions: row for service=%s changed while the"
                " keychain was being consulted; left as-is and will be retried"
                " on the next start",
                service,
            )
            return False
        return True

    def heal_plaintext_sessions(self) -> int:
        """Move plaintext credential rows into the Login Keychain (KAMP-755).

        Returns the number of rows cleared.

        Every packaged macOS build since 2026-04-23 wrote session credentials
        as plaintext here, because the entitled helper is SIGKILLed by AMFI
        (KAMP-753).  KAMP-749 fixed the write path; this moves what is already
        on disk.  Nothing else will: the only heal that ever existed is the
        v11->v12 migration, gated ``if version < 12`` while every install is at
        schema 65, and ``get_session`` reads a plaintext row without
        re-storing it.

        **Not a migration block.**  ``_migrate``'s recent steps are gated on
        schema *equality*, so a versioned block that declined to bump on
        failure would strand every later migration permanently.  This is keyed
        on ``session_json IS NOT NULL`` instead, so it simply retries each
        start until it succeeds, with no version coupling.

        **Not called from ``__init__``.**  ``LibraryIndex`` is constructed
        inside the spawn-mode sync and pipeline subprocess workers, so a heal
        in the constructor would attempt a keychain write on every sync.  The
        daemon calls it once at startup, the same reasoning that keeps
        ``scrub_credential_residue``'s VACUUM out of the constructor.

        **Deliberately not routed through ``set_session``.**  That method's
        UPSERT runs unconditionally, so when its keychain leg fails it writes
        the plaintext *back* with a fresh timestamp and checkpoints it -- a
        failing heal would mint new residue on every boot, and the one-shot
        residue scrub would never clean it.  It also returns ``None`` and never
        raises, so it offers no success signal to count.

        **No ``_backup_db``.**  Since KAMP-748 the backup strips credentials
        from its destination, which means it is scrubbed of exactly the column
        this touches: not a restore point for this operation, just a
        DB-sized copy at startup that restores nothing.
        """
        # macOS only. On Windows ``_mac_kc is None`` and ``_win_cred is not
        # None``, so neither of set_session's keychain branches runs and the
        # DPAPI-wrapped row *is* the store (KAMP-280) -- a non-NULL column is
        # the intended steady state there, not damage, and healing it would
        # loop forever. The same gate excludes Linux, which is unsupported.
        if _mac_kc is None:
            return 0

        rows = self._conn.execute(
            "SELECT service, session_json FROM sessions"
            " WHERE session_json IS NOT NULL"
        ).fetchall()
        if not rows:
            return 0

        cleared = 0
        for row in rows:
            service = row["service"]
            raw = row["session_json"]
            stored = _maybe_unprotect(raw)

            # A row that is not JSON cannot be re-stored usefully, and must not
            # take the rest of the heal -- or daemon startup -- down with it.
            # JSONDecodeError's message carries a position, not content, so it
            # is safe to log.
            # Requiring an object, not merely valid JSON, also keeps a junk row
            # from being copied into the keychain under its service name, where
            # nothing would ever read or delete it again.
            try:
                if not isinstance(json.loads(stored), dict):
                    raise ValueError("session payload is not a JSON object")
            except Exception as exc:
                logger.warning(
                    "heal_plaintext_sessions: row for service=%s is not a valid"
                    " session payload (%s: %s); left in place for inspection",
                    service,
                    type(exc).__name__,
                    exc,
                )
                continue

            try:
                current = _mac_kc.get_password("kamp", service)
            except keyring.errors.KeyringLocked as exc:
                # Stop entirely rather than press on. Only four keychain calls
                # may be outstanding, and one that timed out on an unanswered
                # prompt holds its slot until the user answers -- so continuing
                # would exhaust the budget and make later legitimate
                # get_session calls fail instantly, bringing the app up logged
                # out of everything. Strictly worse than the plaintext row.
                logger.warning(
                    "heal_plaintext_sessions: keychain locked at service=%s"
                    " (%s); abandoning this pass with %d row(s) still plaintext,"
                    " will retry on the next start [backend=%s]",
                    service,
                    exc,
                    len(rows) - cleared,
                    _credential_backend_id(),
                )
                break
            except Exception as exc:
                logger.warning(
                    "heal_plaintext_sessions: keychain read failed for"
                    " service=%s (%s: %s); row left in place [backend=%s]",
                    service,
                    type(exc).__name__,
                    exc,
                    _credential_backend_id(),
                )
                continue

            if current is None:
                # Nothing in the keychain: migrate, and verify by read-back
                # before touching the row. A write that reports success but
                # does not round-trip is the exact failure KAMP-743 exists to
                # diagnose.
                try:
                    _mac_kc.set_password("kamp", service, stored)
                    verified = _mac_kc.get_password("kamp", service)
                except Exception as exc:
                    logger.warning(
                        "heal_plaintext_sessions: could not move service=%s to"
                        " the keychain (%s: %s); row left in place"
                        " [backend=%s row_len=%d]",
                        service,
                        type(exc).__name__,
                        exc,
                        _credential_backend_id(),
                        len(stored),
                    )
                    continue
                if verified != stored:
                    logger.warning(
                        "heal_plaintext_sessions: keychain write for service=%s"
                        " did not verify (read-back returned %s); row left in"
                        " place [backend=%s row_len=%d readback_len=%s]",
                        service,
                        "wrong value" if verified is not None else "None",
                        _credential_backend_id(),
                        len(stored),
                        len(verified) if verified is not None else "n/a",
                    )
                    continue
                if self._clear_healed_row(service, raw):
                    cleared += 1
                    logger.info(
                        "heal_plaintext_sessions: moved service=%s from the"
                        " plaintext column to the keychain [backend=%s"
                        " row_len=%d]",
                        service,
                        _credential_backend_id(),
                        len(stored),
                    )
                continue

            # The keychain already holds a credential, so it is already the one
            # in use: get_session returns the keychain value whenever there is
            # one and only falls through to this row when the keychain answers
            # None. The row is therefore unreachable, and dropping it changes
            # nothing about which credential is live.
            if len(current) != len(stored):
                # It is a *different* credential being discarded, though, so do
                # not do that silently. Lengths only -- never the values.
                logger.warning(
                    "heal_plaintext_sessions: keychain and plaintext row for"
                    " service=%s differ (keychain_len=%d row_len=%d); the"
                    " keychain value is the one in use, so the row is being"
                    " dropped. Reconnect %s if it stops working.",
                    service,
                    len(current),
                    len(stored),
                    service,
                )
            if self._clear_healed_row(service, raw):
                cleared += 1
                logger.info(
                    "heal_plaintext_sessions: dropped the redundant plaintext"
                    " row for service=%s (already in the keychain)",
                    service,
                )

        if cleared:
            # Without this the freed page images sit in the WAL. secure_delete
            # is ON for every connection (KAMP-748), so the rewritten page is
            # zeroed and no VACUUM is needed -- but only once the WAL is
            # checkpointed.
            self._checkpoint_wal("heal_plaintext_sessions")
        return cleared

    # ------------------------------------------------------------------
    # Bandcamp collection (KAMP-381)
    # ------------------------------------------------------------------

    def get_collection_state(self) -> dict[str, str]:
        """Return {sale_item_id: mode} for every row in bandcamp_collection."""
        rows = self._conn.execute(
            "SELECT sale_item_id, mode FROM bandcamp_collection"
        ).fetchall()
        return {r["sale_item_id"]: r["mode"] for r in rows}

    def get_collection_streamable_counts(self) -> dict[str, int]:
        """Return {sale_item_id: num_streamable_tracks} for all pre-order rows."""
        rows = self._conn.execute(
            "SELECT sale_item_id, num_streamable_tracks FROM bandcamp_collection"
            " WHERE mode = 'preorder'"
        ).fetchall()
        return {r["sale_item_id"]: r["num_streamable_tracks"] for r in rows}

    def collection_album_hosts(self) -> frozenset[str]:
        """Hosts of the collection's album pages, for the Electron relay (KAMP-638).

        Bandcamp artists can serve their store from their own domain, and the
        relay must reach those pages to index stream tracks. These hosts are
        trustworthy because ``album_url`` has exactly one writer,
        ``upsert_collection_item``, fed from Bandcamp's authenticated collection
        API -- never from a caller of the relay.

        Deliberately uncached: the stream sync writes the ledger from a spawned
        subprocess, so a cache here would need cross-process invalidation. The
        relay asks only after the static allowlist has already said no.
        """
        rows = self._conn.execute(
            "SELECT DISTINCT album_url FROM bandcamp_collection WHERE album_url != ''"
        ).fetchall()
        return _relayable_hosts(
            (r["album_url"] for r in rows), "collection_album_hosts"
        )

    def wishlist_album_hosts(self) -> frozenset[str]:
        """Hosts of wishlisted albums' pages, for the Electron relay (KAMP-813).

        The wishlist's twin of :meth:`collection_album_hosts`: a wishlisted
        album on a custom artist domain must be fetchable through the relay
        too. Trust rests on the same provenance. ``item_url`` has one writer,
        :meth:`upsert_wishlist_items`, called only with rows the authenticated
        ``fancollection/1/wishlist_items`` walk returned. The crate's own writes
        (:meth:`add_wishlist_item`) are id-only and never carry a URL.

        ``walked_at IS NOT NULL`` makes that rule structural rather than an
        accident of today's callers: only a walk stamps the column, so a future
        writer that skips the walk cannot widen the allowlist by mistake.
        Uncached for the same reason as the collection read.
        """
        rows = self._conn.execute(
            "SELECT DISTINCT item_url FROM bandcamp_wishlist"
            " WHERE item_url != '' AND walked_at IS NOT NULL"
        ).fetchall()
        return _relayable_hosts((r["item_url"] for r in rows), "wishlist_album_hosts")

    def upsert_collection_item(
        self,
        sale_item_id: str,
        *,
        mode: str,
        item_type: str = "p",
        band_name: str = "",
        item_title: str = "",
        tralbum_id: str = "",
        album_url: str = "",
        synced_at: float | None = None,
        added_at: float | None = None,
        num_streamable_tracks: int | None = None,
        art_id: int | None = None,
    ) -> None:
        """Insert or update a single entry in bandcamp_collection."""
        now = _time.time()
        self._conn.execute(
            """
            INSERT INTO bandcamp_collection
                (sale_item_id, item_type, band_name, item_title,
                 tralbum_id, album_url, mode, synced_at, added_at,
                 num_streamable_tracks, art_id)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, COALESCE(?, 0), ?)
            ON CONFLICT(sale_item_id) DO UPDATE SET
                item_type             = excluded.item_type,
                band_name             = excluded.band_name,
                item_title            = excluded.item_title,
                -- KAMP-682: never blank a known release id. A response that
                -- omits tralbum_id arrives here as '' (the writers all use
                -- str(item.get(...))), and an unconditional assignment would
                -- erase the identity the dedup guard keys on. Same shape as
                -- the COALESCE/MIN guards on the two columns below.
                tralbum_id            = COALESCE(
                                            NULLIF(excluded.tralbum_id, ''),
                                            tralbum_id),
                album_url             = excluded.album_url,
                mode                  = excluded.mode,
                synced_at             = COALESCE(excluded.synced_at, synced_at),
                added_at              = MIN(added_at, COALESCE(excluded.added_at, added_at)),
                -- KAMP-737: never silently reset the KAMP-544 pre-order
                -- watermark. This was assigned unconditionally from a
                -- parameter defaulting to 0, so any writer that did not care
                -- about the watermark erased it -- exactly the trap
                -- tralbum_id was guarded against above, for the same reason.
                -- A zeroed watermark makes sync_new_purchases' `api_streamable
                -- <= stored_streamable` false and re-downloads the pre-order.
                -- The parameter is bound twice rather than read from
                -- `excluded`: the column is NOT NULL, so the VALUES clause
                -- coerces None to 0 for a fresh insert, which would make
                -- excluded.num_streamable_tracks 0 here and clobber exactly
                -- what this guard protects.
                num_streamable_tracks = COALESCE(?, num_streamable_tracks),
                -- Same preserve-on-omission rule (KAMP-738): most writers do
                -- not carry an art_id, and losing a stored one would make a
                -- private release's artwork unrecoverable, since the only
                -- other source is the album page that 404s.
                art_id                = COALESCE(excluded.art_id, art_id)
            """,
            (
                sale_item_id,
                item_type,
                band_name,
                item_title,
                tralbum_id,
                album_url,
                mode,
                synced_at,
                added_at if added_at is not None else now,
                num_streamable_tracks,  # VALUES, via COALESCE(?, 0)
                # art_id is nullable, so VALUES can carry the NULL straight
                # through and `excluded.art_id` reads it back in DO UPDATE --
                # no second binding needed, unlike num_streamable_tracks.
                art_id,
                num_streamable_tracks,  # DO UPDATE, preserved when None
            ),
        )
        # Keep the albums row's sale_item_id FK in sync when a matching album exists.
        if band_name and item_title:
            self._conn.execute(
                """
                UPDATE albums SET sale_item_id = ?
                WHERE album_artist = ? COLLATE NOCASE
                  AND album        = ? COLLATE NOCASE
                  AND (sale_item_id IS NULL OR sale_item_id = ?)
                """,
                (sale_item_id, band_name, item_title, sale_item_id),
            )
        self._conn.commit()

    def update_remote_track_date_added(
        self, sale_item_id: str, date_added: float
    ) -> None:
        """Set date_added on remote tracks for *sale_item_id* if it is later than *date_added*.

        Corrects tracks whose date_added was recorded as the sync timestamp rather than
        the actual purchase date.  The MIN-wins rule mirrors upsert_collection_item so
        that an earlier purchase date can never be overwritten by a later sync.
        Also propagates the corrected date to the parent albums row via sale_item_id.
        """
        self._conn.execute(
            "UPDATE tracks SET date_added = ?"
            " WHERE id IN (SELECT track_id FROM track_sources"
            "   WHERE uri LIKE ? OR uri LIKE ?)"
            " AND date_added > ?",
            (
                date_added,
                f"bandcamp://{sale_item_id}/%",
                f"bandcamp:\\{sale_item_id}\\%",
                date_added,
            ),
        )
        # Propagate to the albums row. MIN-wins: only update when new value is earlier.
        self._conn.execute(
            "UPDATE albums SET date_added = ?"
            " WHERE sale_item_id = ?"
            " AND (date_added IS NULL OR date_added > ?)",
            (date_added, sale_item_id, date_added),
        )
        self._conn.commit()

    def count_available_remote_tracks(self, sale_item_id: str) -> int:
        """Count the streamable (available) remote tracks for *sale_item_id* (KAMP-544).

        Backs the sync-time "did this pre-order gain a track?" signal: when this
        count increases across a sync, a new track became available (an incremental
        pre-order release, or the full pre-order → released graduation). ``is_available``
        lives on ``track_sources``; matches both the canonical bandcamp:// (POSIX)
        and bandcamp:\\ (Windows) uri forms, mirroring ``update_remote_track_date_added``.
        """
        row = self._conn.execute(
            "SELECT COUNT(*) FROM track_sources"
            " WHERE (uri LIKE ? OR uri LIKE ?) AND is_available = 1",
            (
                f"bandcamp://{sale_item_id}/%",
                f"bandcamp:\\{sale_item_id}\\%",
            ),
        ).fetchone()
        return int(row[0]) if row else 0

    def bump_album_new_content(self, sale_item_id: str, ts: float) -> None:
        """Move the album's ``last_track_added_at`` forward to *ts* (KAMP-544).

        Called when a sync detects the album gained a newly-available track. The
        MAX-wins rule keeps the column monotonic (a spurious lower value never
        pulls the album back down), so the album jumps to — and holds — the top of
        the "date added" sort until it ages out of the highlight cutoff. This is the
        only writer of ``last_track_added_at`` besides the v52 migration backfill:
        it is deliberately NOT recomputed in ``_refresh_album_aggregates`` so a
        future aggregate rebuild cannot clobber a bump.
        """
        self._conn.execute(
            "UPDATE albums SET last_track_added_at ="
            " MAX(COALESCE(last_track_added_at, 0), ?)"
            " WHERE sale_item_id = ?",
            (ts, sale_item_id),
        )
        self._conn.commit()

    def set_track_source_for_item(self, sale_item_id: str, source: str) -> int:
        """Refresh albums.source for a sale item's tracks; return the match count.

        The track-level ``source`` is derived from track_sources now (KAMP-539), so
        this no longer writes ``tracks.source`` — it recomputes the album entity's
        source badge and returns the number of matching tracks. Matches canonical
        bandcamp:// (POSIX) and Windows bandcamp:\\ path forms. No production
        callers (a download add/remove changes the track's sources, which the view
        derives from directly); retained for coverage of the album-badge refresh.
        """
        count = int(
            self._conn.execute(
                "SELECT COUNT(DISTINCT track_id) FROM track_sources"
                " WHERE uri LIKE ? OR uri LIKE ?",
                (f"bandcamp://{sale_item_id}/%", f"bandcamp:\\{sale_item_id}\\%"),
            ).fetchone()[0]
        )
        # Refresh albums.source via the sale_item_id FK. Remote tracks may not have
        # album_id populated yet, so join through albums.sale_item_id instead.
        self._conn.execute(
            f"UPDATE albums SET source = {_ALBUM_SOURCE_SUBQUERY}"
            " WHERE sale_item_id = ?",
            (sale_item_id,),
        )
        self._conn.commit()
        return count

    def set_collection_item_mode(self, sale_item_id: str, mode: str) -> bool:
        """Update mode for a collection item and clear synced_at so the next sync picks it up.

        Returns True if the item was found, False if it does not exist.
        """
        cur = self._conn.execute(
            "UPDATE bandcamp_collection SET mode = ?, synced_at = NULL WHERE sale_item_id = ?",
            (mode, sale_item_id),
        )
        self._conn.commit()
        return cur.rowcount > 0

    def set_collection_keywords(self, sale_item_id: str, keywords: list[str]) -> None:
        """Cache an album's Bandcamp tags (KAMP-588) as a JSON array on its
        collection row, so a later download can stamp them into the files and the
        KAMP-591 backfill has a fast path. Dedicated setter (not folded into
        upsert_collection_item, whose 6 tagless call sites stay untouched)."""
        self._conn.execute(
            "UPDATE bandcamp_collection SET keywords = ? WHERE sale_item_id = ?",
            (json.dumps(keywords), sale_item_id),
        )
        self._conn.commit()

    # -- genre backfill checkpoint (KAMP-591) --------------------------------

    def albums_pending_genre_enrichment(self) -> list[dict[str, Any]]:
        """Albums the genre backfill hasn't processed yet (genres_enriched_at IS
        NULL), oldest first. Each row carries what the worker needs: the album id
        (to mark done), the names (to resolve tracks + query sources), and the
        Bandcamp identity/cache (album_url + keywords) for the re-scrape path.
        Missing-album virtual entries aren't in this table, so they're excluded."""
        return [
            dict(r)
            for r in self._conn.execute(
                "SELECT a.id, a.album_artist, a.album, a.sale_item_id,"
                " bc.album_url, bc.keywords"
                " FROM albums a"
                " LEFT JOIN bandcamp_collection bc ON bc.sale_item_id = a.sale_item_id"
                " WHERE a.genres_enriched_at IS NULL"
                " ORDER BY a.id"
            ).fetchall()
        ]

    def album_genre_row(self, album_artist: str, album: str) -> dict[str, Any] | None:
        """The genre-enrichment row for a single album (KAMP-605), regardless of its
        enriched state — the per-album Fetch button's Bandcamp-keywords source. Same
        columns as albums_pending_genre_enrichment. Returns None if the album isn't a
        real (non-virtual) album. LIMIT 1 guards against a duplicate LEFT JOIN row."""
        r = self._conn.execute(
            "SELECT a.id, a.album_artist, a.album, a.sale_item_id,"
            " bc.album_url, bc.keywords"
            " FROM albums a"
            " LEFT JOIN bandcamp_collection bc ON bc.sale_item_id = a.sale_item_id"
            " WHERE a.album_artist = ? AND a.album = ?"
            " LIMIT 1",
            (album_artist, album),
        ).fetchone()
        return dict(r) if r else None

    def mark_album_genres_enriched(self, album_id: int, ts: float) -> None:
        """Checkpoint an album as processed by the backfill so a restart resumes."""
        self._conn.execute(
            "UPDATE albums SET genres_enriched_at = ? WHERE id = ?", (ts, album_id)
        )
        self._conn.commit()

    def clear_genre_enrichment_marks(self) -> None:
        """Reset every album's checkpoint so a fresh Update Library Genres run
        re-processes the whole library (KAMP-591)."""
        self._conn.execute("UPDATE albums SET genres_enriched_at = NULL")
        self._conn.commit()

    def get_remote_collection(self) -> list[dict[str, Any]]:
        """Return all bandcamp_collection rows with mode='remote'."""
        rows = self._conn.execute(
            "SELECT * FROM bandcamp_collection WHERE mode = 'remote'"
        ).fetchall()
        return [dict(r) for r in rows]

    def _has_stream_sources(self, sale_item_id: str) -> bool:
        """Return True if any stream source's uri encodes *sale_item_id*."""
        # KAMP-552: the stream lives as a track_sources row (KAMP-541 collapse), so
        # the source-uri check subsumes the old tracks.file_path LIKE arm.
        row = self._conn.execute(
            "SELECT 1 FROM track_sources WHERE kind = 'stream'"
            "   AND (uri LIKE ? OR uri LIKE ?)"
            " LIMIT 1",
            (
                f"bandcamp://{sale_item_id}/%",
                f"bandcamp:\\{sale_item_id}\\%",
            ),
        ).fetchone()
        return row is not None

    def has_remote_album_tracks(self, sale_item_id: str, tralbum_id: str = "") -> bool:
        """Return True if this release's stream tracks are already present.

        Checks legacy bandcamp:// (POSIX) and Windows bandcamp:\\ tracks.file_path
        forms AND (post-KAMP-541 collapse) stream track_sources whose uri encodes
        this sale_item_id. After the collapse the stream lives as a source on the
        downloaded canonical rather than as its own tracks row, so a file_path-only
        check would miss it and make the incremental sync re-fetch and re-insert a
        duplicate stream row.

        KAMP-682: when *tralbum_id* is supplied and usable, a SIBLING sale item
        for the same release counts too. Buying a release twice yields two
        sale_item_ids for one tralbum_id, and keying identity on sale_item_id
        alone made the second purchase look brand new — ingesting a whole
        duplicate track set. tralbum_id is the stable release identity.
        """
        if self._has_stream_sources(sale_item_id):
            return True
        if not _is_tralbum_id(tralbum_id):
            return False
        siblings = self._conn.execute(
            "SELECT sale_item_id FROM bandcamp_collection"
            " WHERE tralbum_id = ? AND sale_item_id != ?",
            (tralbum_id, sale_item_id),
        ).fetchall()
        return any(self._has_stream_sources(r["sale_item_id"]) for r in siblings)

    def has_remote_tracks_needing_date_backfill(self, sale_item_id: str) -> bool:
        """Return True if any remote tracks for this album have year-only or empty release_date.

        Used by sync_collection_stream to trigger a re-fetch of the album page so
        full ISO dates ("2020-01-01") replace year-only strings written before KAMP-513.
        """
        # A remote track is stream-preferred (effective source 'bandcamp', so a
        # downloaded copy is excluded exactly as the old file_path check did) and
        # carries a stream source for this album (KAMP-542; was file_path LIKE
        # bandcamp://sid AND source='bandcamp').
        row = self._conn.execute(
            f"SELECT 1 FROM tracks"
            f" WHERE {_eff_source('tracks')} = 'bandcamp'"
            "   AND EXISTS (SELECT 1 FROM track_sources s"
            "     WHERE s.track_id = tracks.id AND s.kind = 'stream'"
            "       AND (s.uri LIKE ? OR s.uri LIKE ?))"
            "   AND (release_date = '' OR length(release_date) <= 4)"
            " LIMIT 1",
            (f"bandcamp://{sale_item_id}/%", f"bandcamp:\\{sale_item_id}\\%"),
        ).fetchone()
        return row is not None

    def patch_release_date_for_remote_album(
        self, sale_item_id: str, release_date: str
    ) -> None:
        """Update release_date on all remote tracks for a Bandcamp album.

        Called after a backfill fetch to replace year-only strings with the full
        ISO date. Does not touch play_count, favorite, or any other field.
        """
        # Stream-preferred tracks carrying a stream source for this album — leaves
        # a downloaded copy's release_date (from its file tags) untouched, exactly
        # as the old file_path check did (KAMP-542).
        where = (
            f" WHERE {_eff_source('tracks')} = 'bandcamp'"
            "   AND EXISTS (SELECT 1 FROM track_sources s"
            "     WHERE s.track_id = tracks.id AND s.kind = 'stream'"
            "       AND (s.uri LIKE ? OR s.uri LIKE ?))"
        )
        like = (f"bandcamp://{sale_item_id}/%", f"bandcamp:\\{sale_item_id}\\%")
        # KAMP-840: the value becomes Bandcamp's, so the record says import,
        # over user too. Not protecting a user's date from this backfill is
        # the behaviour today; doing so is KAMP-839's call (follow-up).
        changed = [
            r[0]
            for r in self._conn.execute(
                "SELECT id FROM tracks" + where + " AND release_date != ?",
                (*like, release_date),
            )
        ]
        self._conn.execute(
            "UPDATE tracks SET release_date = ?" + where, (release_date, *like)
        )
        self._record_tag_sources({tid: {"release_date": "import"} for tid in changed})
        # KAMP-841: Kamp's own backfill, not an outside change (review F3).
        self._rebaseline_review_tracks(changed)
        # The album row shows its tracks' date, so it must follow them.
        self._refresh_album_aggregates(
            sorted(set(self._album_ids_of(changed).values()))
        )
        self._conn.commit()

    def local_tracks_for_sale_item_id(self, sale_item_id: str) -> "list[Track]":
        """Return local (non-bandcamp://) Track objects for a downloaded collection item.

        Used by the server layer to obtain track IDs for the playing-guard check
        and to collect file paths for deletion before calling remove_download().

        Honors provenance at BOTH levels (KAMP-528): a track whose album carries
        the sale_item_id, OR a track that carries it directly (a standalone single
        with no album row). LEFT JOIN so a NULL-album single still matches, and
        DISTINCT so a track that satisfies both arms after the album→track backfill
        is not returned twice.
        """
        # KAMP-552: "local" = the track has a downloaded file source (availability-
        # independent), replacing the old file_path-NOT-LIKE-bandcamp identity check
        # which now reads an availability-unstable derived path. t.sale_item_id is the
        # view-derived provenance (track_sources.provider_item_id).
        rows = self._conn.execute(
            """
            SELECT DISTINCT t.* FROM tracks_with_stats t
            LEFT JOIN albums a ON a.id = t.album_id
            WHERE (a.sale_item_id = ? OR t.sale_item_id = ?)
              AND EXISTS (SELECT 1 FROM track_sources fs
                          WHERE fs.track_id = t.id AND fs.kind = 'file')
            ORDER BY t.disc_number, t.track_number
            """,
            (sale_item_id, sale_item_id),
        ).fetchall()
        return [_row_to_track(r) for r in rows]

    def link_track_to_sale_item_id(self, track_id: int, sale_item_id: str) -> bool:
        """Attach Bandcamp provenance to a single track by id (KAMP-528).

        The recovery path for a standalone single that has no album row: the origin
        is recorded on the track's sources as track_sources.provider_item_id
        (KAMP-552; was tracks.sale_item_id). Validates that *sale_item_id* exists in
        bandcamp_collection first for a clear caller-facing failure. Returns True if
        the track was found (had sources) and linked, False otherwise.
        """
        known = self._conn.execute(
            "SELECT 1 FROM bandcamp_collection WHERE sale_item_id = ?",
            (sale_item_id,),
        ).fetchone()
        if known is None:
            return False
        cur = self._conn.execute(
            "UPDATE track_sources SET provider_item_id = ? WHERE track_id = ?",
            (sale_item_id, track_id),
        )
        self._conn.commit()
        return cur.rowcount > 0

    def _file_sources_for_item(self, sale_item_id: str) -> "list[sqlite3.Row]":
        """Rows (track_id, src_id, uri, album_id) for file sources of a download.

        A downloaded track is a canonical track with a kind='file' track_sources
        row tied to *sale_item_id* — by the source's provider_item_id, or via the
        album/track sale_item_id provenance (KAMP-528). (KAMP-541.)
        """
        # KAMP-552: track-level provenance now lives on the file source's
        # provider_item_id (was tracks.sale_item_id), so the fs.provider_item_id arm
        # subsumes the old t.sale_item_id arm.
        return self._conn.execute(
            "SELECT DISTINCT t.id AS track_id, fs.id AS src_id, fs.uri AS uri,"
            " t.album_id AS album_id"
            " FROM tracks t"
            " JOIN track_sources fs ON fs.track_id = t.id AND fs.kind = 'file'"
            " LEFT JOIN albums a ON a.id = t.album_id"
            " WHERE fs.provider_item_id = ? OR a.sale_item_id = ?"
            " ORDER BY t.disc_number, t.track_number",
            (sale_item_id, sale_item_id),
        ).fetchall()

    def all_downloads_streamable(self, sale_item_id: str) -> bool:
        """True if every downloaded track for *sale_item_id* has a stream source.

        The KAMP-541 replacement for the has_remote_album_tracks gate in the
        delete-download flow: when False, the server materializes the missing
        stream sources before removing the download.
        """
        # KAMP-552: track provenance is on the file source's provider_item_id now,
        # so the fs.provider_item_id arm subsumes the old t.sale_item_id arm.
        row = self._conn.execute(
            "SELECT 1 FROM tracks t"
            " JOIN track_sources fs ON fs.track_id = t.id AND fs.kind = 'file'"
            " LEFT JOIN albums a ON a.id = t.album_id"
            " WHERE (fs.provider_item_id = ? OR a.sale_item_id = ?)"
            "   AND NOT EXISTS (SELECT 1 FROM track_sources s"
            "     WHERE s.track_id = t.id AND s.kind = 'stream')"
            " LIMIT 1",
            (sale_item_id, sale_item_id),
        ).fetchone()
        return row is None

    def _refresh_album_source(self, album_id: int) -> None:
        """Recompute albums.source for one album from its tracks' legacy columns."""
        self._conn.execute(
            f"UPDATE albums SET source = {_ALBUM_SOURCE_SUBQUERY} WHERE id = ?",
            (album_id,),
        )

    def remove_download(self, sale_item_id: str) -> "list[Path]":
        """Revert a downloaded collection item back to streaming state.

        0. Fail-safe guard: raise NoStreamableVersionError (before touching
           anything) unless every local track has a matching bandcamp:// row to
           fall back to. The daemon materializes those stream rows on demand
           first; if it cannot, we must not delete the download (KAMP-527).
        1. Migrates play counts from local track rows to their matching streaming
           counterparts (MAX wins) so counts accumulated during local playback are
           not lost.
        2. Deletes local track rows for the album.
        3. Refreshes albums.source so the album immediately shows as 'bandcamp'.
        4. Sets bandcamp_collection.mode = 'remote'.

        Returns the list of local file paths that the caller should delete from
        the filesystem (file deletion is handled in the server layer). All
        mutations run under rollback discipline so a mid-flight failure never
        leaks a partial delete into a later commit on this pooled connection.
        """
        rows = self._file_sources_for_item(sale_item_id)
        if not rows:
            return []

        # KAMP-527 fail-safe: refuse unless EVERY downloaded track retains a stream
        # source after we drop its file source. Checked before any mutation so an
        # abort touches nothing (the daemon materializes missing streams first).
        for r in rows:
            if (
                self._conn.execute(
                    "SELECT 1 FROM track_sources WHERE track_id = ? AND kind = 'stream'"
                    " LIMIT 1",
                    (r["track_id"],),
                ).fetchone()
                is None
            ):
                raise NoStreamableVersionError(
                    f"track {r['track_id']} for sale_item_id={sale_item_id} has no "
                    "stream source; refusing to remove the download."
                )

        file_paths = [Path(r["uri"]) for r in rows]
        album_ids = {r["album_id"] for r in rows if r["album_id"] is not None}

        # All mutations under a single rollback-guarded transaction (KAMP-527
        # deferred-commit discipline).
        try:
            # Drop each file source and revert the track to its stream source.
            for r in rows:
                self._conn.execute(
                    "DELETE FROM track_sources WHERE id = ?", (r["src_id"],)
                )
                self._sync_tracks_row_to_preferred_source(r["track_id"])
            for aid in album_ids:
                self._refresh_album_source(aid)
            self._conn.execute(
                "UPDATE bandcamp_collection SET mode = 'remote', synced_at = NULL"
                " WHERE sale_item_id = ?",
                (sale_item_id,),
            )
            self._rebuild_fts()
            self._conn.commit()
        except Exception:
            self._conn.rollback()
            raise
        if self.on_fields_changed:
            self.on_fields_changed(
                {
                    "track.source",
                    "track.play_count",
                    "track.favorite",
                    "album.source",
                }
            )

        return file_paths

    def materialize_stream_tracks(
        self, sale_item_id: str, tracks: "list[Track]"
    ) -> int:
        """Attach an on-demand stream source to each downloaded track (KAMP-541/527).

        Used by the DELETE-download endpoint to give a download-mode album (bought
        + downloaded, never streamed) the streamable fallback remove_download
        needs. *tracks* are streaming Track objects (bandcamp:// file_path); each
        is matched to its existing canonical track by (this item + track_number +
        disc_number) and a kind='stream' track_sources row is inserted when the
        track has none yet. Rollback-guarded. Returns the number attached.
        """
        if not tracks:
            return 0
        attached = 0
        try:
            for t in tracks:
                uri = _canonical_track_uri(t.file_path)
                # KAMP-552: match track-level provenance via the source's
                # provider_item_id (was tracks.sale_item_id).
                row = self._conn.execute(
                    "SELECT t.id FROM tracks t"
                    " LEFT JOIN albums a ON a.id = t.album_id"
                    " WHERE (a.sale_item_id = ? OR EXISTS (SELECT 1 FROM track_sources ps"
                    "     WHERE ps.track_id = t.id AND ps.provider_item_id = ?"
                    # Purchases only, never a wishlist source (KAMP-810).
                    "       AND ps.provider <> ?))"
                    "   AND t.track_number = ? AND t.disc_number = ?"
                    "   AND NOT EXISTS (SELECT 1 FROM track_sources s"
                    "     WHERE s.track_id = t.id AND s.kind = 'stream')"
                    " LIMIT 1",
                    (
                        sale_item_id,
                        sale_item_id,
                        WISHLIST_PROVIDER,
                        t.track_number,
                        t.disc_number,
                    ),
                ).fetchone()
                if row is None:
                    continue
                if self._conn.execute(
                    "SELECT 1 FROM track_sources WHERE uri = ?", (uri,)
                ).fetchone():
                    continue  # uri already present
                self._conn.execute(
                    "INSERT INTO track_sources (track_id, kind, provider,"
                    " provider_item_id, uri, ext, duration, stream_url,"
                    " stream_url_expires_at) VALUES (?, 'stream', 'bandcamp', ?, ?,"
                    " ?, ?, ?, ?)",
                    (
                        row["id"],
                        str(sale_item_id),
                        uri,
                        t.ext,
                        t.duration,
                        t.stream_url,
                        t.stream_url_expires_at,
                    ),
                )
                attached += 1
            self._conn.commit()
        except Exception:
            self._conn.rollback()
            raise
        return attached

    def reset_collection_sync_state(self) -> None:
        """Set synced_at = NULL for all rows so the next sync re-downloads everything."""
        self._conn.execute("UPDATE bandcamp_collection SET synced_at = NULL")
        self._conn.commit()

    def clear_bandcamp_collection(self) -> None:
        """Delete all rows from bandcamp_collection (explicit account reset).

        No longer called on logout — logout preserves the ledger (the file→purchase
        provenance map) so the next sync reconciles rather than rebuilds. This
        remains for an explicit account switch/reset. Null the child provenance
        FKs first (albums AND tracks, KAMP-528): with foreign_keys=ON, deleting a
        parent row still referenced by a provenanced album or track raises
        IntegrityError — which is exactly what used to make logout crash.
        """
        self._conn.execute("UPDATE albums SET sale_item_id = NULL")
        # KAMP-552: tracks.sale_item_id is gone; track_sources.provider_item_id has
        # no FK to bandcamp_collection (adapter-validated), so it needs no nulling to
        # delete the ledger rows safely.
        self._conn.execute("DELETE FROM bandcamp_collection")
        self._conn.commit()

    def mark_page_unfetchable(self, sale_item_id: str, when: float) -> None:
        """Record that this release's album page refused us (KAMP-738)."""
        self._conn.execute(
            "UPDATE bandcamp_collection SET page_unfetchable_at = ?"
            " WHERE sale_item_id = ?",
            (when, sale_item_id),
        )
        self._conn.commit()

    def clear_page_unfetchable(self, sale_item_id: str) -> None:
        """Forget a past page failure after a successful fetch (KAMP-738)."""
        self._conn.execute(
            "UPDATE bandcamp_collection SET page_unfetchable_at = NULL"
            " WHERE sale_item_id = ? AND page_unfetchable_at IS NOT NULL",
            (sale_item_id,),
        )
        self._conn.commit()

    def unfetchable_pages(self) -> dict[str, float]:
        """Return {sale_item_id: when the page last refused us}."""
        rows = self._conn.execute(
            "SELECT sale_item_id, page_unfetchable_at FROM bandcamp_collection"
            " WHERE page_unfetchable_at IS NOT NULL"
        ).fetchall()
        return {r["sale_item_id"]: r["page_unfetchable_at"] for r in rows}

    def ensure_album_stub(
        self,
        sale_item_id: str,
        *,
        album_artist: str,
        album: str,
        release_date: str = "",
    ) -> int | None:
        """Create a trackless `albums` row for a collection item we cannot index.

        A private release gifted to pre-order buyers has an `item_url` that 404s
        even for the fan who owns it, and no other route exposes its track list
        (KAMP-738). Without a row here the user owns music kamp will not admit
        exists; with one it appears as a Bandcamp album with zero tracks and the
        existing "Download this album" action, which is reachable precisely
        because `source` is not 'local'.

        Two columns are load-bearing and neither can be left to its default:

        * ``source='bandcamp'`` — the column defaults to 'local', which would
          make the projection's ``has_art`` fall through to ``embedded_art`` (0)
          so the card renders no artwork at all, and would show the local
          context menu ("Reveal in Finder") on an album with no files.
        * ``sale_item_id`` — ``prune_empty_albums`` spares a trackless album only
          when it has one. Without it the next scan that removes any track
          anywhere deletes this row and the bug returns silently.

        Returns the album id, or None when the name pair is already taken by a
        different sale item. ``albums`` is ``UNIQUE (album_artist, album)``
        COLLATE NOCASE, so an unguarded stamp-by-name would hijack an unrelated
        album; the UPDATE is guarded the same way as the ingest path's, and the
        row is re-read by ``sale_item_id`` rather than assumed.
        """
        self._conn.execute(
            """
            INSERT OR IGNORE INTO albums
                (album_artist, album, release_date, source, date_added)
            VALUES (?, ?, ?, 'bandcamp', ?)
            """,
            (album_artist, album, release_date, _time.time()),
        )
        self._conn.execute(
            "UPDATE albums SET sale_item_id = ?, source = 'bandcamp'"
            " WHERE album_artist = ? COLLATE NOCASE"
            "   AND album        = ? COLLATE NOCASE"
            "   AND (sale_item_id IS NULL OR sale_item_id = ?)",
            (sale_item_id, album_artist, album, sale_item_id),
        )
        row = self._conn.execute(
            "SELECT id FROM albums WHERE sale_item_id = ?", (sale_item_id,)
        ).fetchone()
        self._conn.commit()
        if row is None:
            logger.warning(
                "ensure_album_stub: %r by %r is already held by another sale item "
                "— leaving it alone (sale_item_id=%s)",
                album,
                album_artist,
                sale_item_id,
            )
            return None
        return int(row["id"])

    def get_collection_item(self, sale_item_id: str) -> dict[str, Any] | None:
        """Return the bandcamp_collection row for *sale_item_id*, or None if absent."""
        row = self._conn.execute(
            "SELECT * FROM bandcamp_collection WHERE sale_item_id = ?",
            (sale_item_id,),
        ).fetchone()
        return dict(row) if row else None

    def get_collection_item_by_album(
        self, album_artist: str, album: str
    ) -> dict[str, Any] | None:
        """Return the bandcamp_collection row matching (album_artist, album), or None.

        Used by the art endpoint to serve cached Bandcamp CDN art for local albums
        that were downloaded from Bandcamp but have no embedded artwork yet.
        Looks up sale_item_id from the albums row (set during v24 migration and
        maintained by upsert_many) rather than doing a cross-table string join.
        Falls back to the COLLATE NOCASE join for missing-album edge cases.
        """
        album_row = self._conn.execute(
            "SELECT sale_item_id FROM albums WHERE album_artist = ? COLLATE NOCASE AND album = ? COLLATE NOCASE",
            (album_artist, album),
        ).fetchone()
        sale_item_id = album_row["sale_item_id"] if album_row else None
        if sale_item_id:
            row = self._conn.execute(
                "SELECT * FROM bandcamp_collection WHERE sale_item_id = ?",
                (sale_item_id,),
            ).fetchone()
        else:
            # Fallback for missing-album tracks or albums not yet in the albums table.
            row = self._conn.execute(
                """SELECT * FROM bandcamp_collection
                   WHERE band_name = ? COLLATE NOCASE
                     AND item_title = ? COLLATE NOCASE
                   LIMIT 1""",
                (album_artist, album),
            ).fetchone()
        return dict(row) if row else None

    # ---- Bandcamp wishlist (KAMP-666) -----------------------------------

    def upsert_wishlist_items(
        self,
        rows: "Sequence[dict[str, Any]]",
        *,
        walked_at: float | None = None,
    ) -> int:
        """Write a walk's rows in one transaction. Returns the number written.

        Bulk because both alternatives are worse: committing per row is ~825
        fsyncs on a real account, and holding one transaction open *across* the
        walk parks the WAL write lock for the ~40s the nine pages take, which
        puts every other writer on the 30s busy timeout. The walk collects
        first and this writes after, so the lock is held for milliseconds.

        *walked_at* is the walk's START time, not "now". The prune that follows
        deletes rows older than that same instant, so stamping with "now" would
        let the prune delete a page that landed while the walk was still going.

        Missing keys take the column defaults rather than raising: the only
        field a row genuinely cannot do without is tralbum_id, and a row
        without one is dropped (an id-less exclusion entry excludes nothing).
        """
        payload = [
            (
                str(row["tralbum_id"]),
                str(row.get("tralbum_type") or "a"),
                str(row.get("band_name") or ""),
                str(row.get("item_title") or ""),
                str(row.get("item_url") or ""),
                str(row.get("item_art_id") or ""),
                str(row.get("band_id") or ""),
                str(row.get("added") or ""),
                walked_at,
            )
            for row in rows
            if row.get("tralbum_id")
        ]
        if not payload:
            return 0
        self._conn.executemany(
            """
            INSERT INTO bandcamp_wishlist
                (tralbum_id, tralbum_type, band_name, item_title, item_url,
                 item_art_id, band_id, added, walked_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(tralbum_id, tralbum_type) DO UPDATE SET
                band_name   = excluded.band_name,
                item_title  = excluded.item_title,
                item_url    = excluded.item_url,
                item_art_id = excluded.item_art_id,
                band_id     = excluded.band_id,
                added       = excluded.added,
                walked_at   = excluded.walked_at
            """,
            payload,
        )
        self._conn.commit()
        return len(payload)

    def add_wishlist_item(
        self,
        tralbum_id: str,
        tralbum_type: str = "a",
        *,
        band_name: str = "",
        item_title: str = "",
        item_url: str = "",
        item_art_id: str = "",
    ) -> None:
        """Record that kamp itself just wishlisted something (KAMP-653).

        Leaves walked_at NULL so a walk in flight cannot prune what the user
        added seconds ago. INSERT OR IGNORE rather than an upsert: if a walk
        already knows this item, its metadata is real and must not be blanked
        by this call's defaults.

        Carries whatever metadata the caller has (KAMP-806). Before the Wishlist
        view existed an id-only row was enough, since crate exclusion reads only
        the id; now an id-only row is a blank card until the next walk. `added`
        is stamped now, in Bandcamp's own format, so the item sorts as the
        newest -- which it is.
        """
        added = _time.strftime("%d %b %Y %H:%M:%S GMT", _time.gmtime())
        self._conn.execute(
            """INSERT OR IGNORE INTO bandcamp_wishlist
                   (tralbum_id, tralbum_type, band_name, item_title, item_url,
                    item_art_id, added)
               VALUES (?, ?, ?, ?, ?, ?, ?)""",
            (
                tralbum_id,
                tralbum_type,
                band_name,
                item_title,
                item_url,
                item_art_id,
                added,
            ),
        )
        self._conn.commit()

    def wishlist_item(
        self, tralbum_id: str, tralbum_type: str, *, include_owned: bool = False
    ) -> dict[str, Any] | None:
        """One wishlist row by its (id, type) pair, or None (KAMP-808).

        None also for a release the user has since bought, by the same filter
        the grid applies, so an album page can never outlive its purchase.
        Includes ``walked_at``: a row no walk has stamped carries a scraped URL
        at most (KAMP-806/813).

        *include_owned* is for the stream resolver only (KAMP-809): a wishlist
        track already on the queue keeps refreshing from the same album page
        after the purchase lands, until KAMP-812 promotes it.
        """
        owned_clause = "" if include_owned else f"AND {_WISHLIST_NOT_OWNED}"
        row = self._conn.execute(
            f"""
            SELECT tralbum_id, tralbum_type, band_name, item_title, item_url,
                   item_art_id, added, walked_at
            FROM bandcamp_wishlist w
            WHERE tralbum_id = ? AND tralbum_type = ? {owned_clause}
            """,  # noqa: S608 - constants, not input
            (tralbum_id, tralbum_type),
        ).fetchone()
        return None if row is None else dict(row)

    def materialize_wishlist_tracks(
        self, item: dict[str, Any], tracks: "Sequence[dict[str, Any]]"
    ) -> list[int]:
        """Give a wishlist album's tracks real rows, for the queue (KAMP-809).

        KAMP-804's model C: ``tracks`` + ``track_sources`` (+ ``track_stats`` on
        first play) and **no ``albums`` row**, so ``album_id`` stays NULL and no
        album surface -- the grid, Home, artists, aggregates -- can show the
        album, in this build or an older one. No genres and no FTS row either.

        *item* is the wishlist row (``tralbum_id``, ``tralbum_type``,
        ``band_name``, ``item_title``). Each of *tracks* carries ``position``,
        ``track_num``, ``title``, ``duration``, ``status``, ``stream_url`` and
        ``stream_url_expires_at``.

        Upserts by URI (``bandcamp://wishlist/<type><id>/<position>``), so a
        re-materialize returns the same ids and keeps their stats; the title,
        availability and cached stream URL are refreshed from the page. If a
        page reorders, a play count stays with its slot, not its song -- the
        accepted cost of a stable, page-order key.

        Returns the track ids in page order.
        """
        from kamp_core.wishlist_identity import (
            WISHLIST_PROVIDER,
            provider_item_id,
            wishlist_track_uri,
        )

        ttype = str(item["tralbum_type"])
        tid = str(item["tralbum_id"])
        artist = str(item.get("band_name") or "")
        album = str(item.get("item_title") or "")
        pid = provider_item_id(ttype, tid)
        now = _time.time()
        ids: list[int] = []
        for t in tracks:
            uri = wishlist_track_uri(ttype, tid, int(t["position"]))
            available = 1 if t.get("status") == "playable" else 0
            existing = self._conn.execute(
                "SELECT track_id FROM track_sources WHERE uri = ?", (uri,)
            ).fetchone()
            if existing is None:
                cur = self._conn.execute(
                    "INSERT INTO tracks (title, artist, album_artist, album,"
                    " track_number, disc_number, date_added)"
                    " VALUES (?, ?, ?, ?, ?, 1, ?)",
                    (str(t["title"]), artist, artist, album, int(t["track_num"]), now),
                )
                track_id = int(cur.lastrowid or 0)
                self._conn.execute(
                    "INSERT INTO track_sources (track_id, kind, provider,"
                    " provider_item_id, uri, ext, duration, is_available,"
                    " stream_url, stream_url_expires_at, free_download)"
                    " VALUES (?, 'stream', ?, ?, ?, 'mp3', ?, ?, ?, ?, ?)",
                    (
                        track_id,
                        WISHLIST_PROVIDER,
                        pid,
                        uri,
                        float(t.get("duration") or 0.0),
                        available,
                        t.get("stream_url"),
                        t.get("stream_url_expires_at"),
                        1 if t.get("free_download") else 0,
                    ),
                )
            else:
                track_id = int(existing[0])
                self._conn.execute(
                    "UPDATE tracks SET title = ?, artist = ?, album_artist = ?,"
                    " album = ?, track_number = ? WHERE id = ?",
                    (
                        str(t["title"]),
                        artist,
                        artist,
                        album,
                        int(t["track_num"]),
                        track_id,
                    ),
                )
                self._conn.execute(
                    "UPDATE track_sources SET duration = ?, is_available = ?,"
                    " stream_url = COALESCE(?, stream_url),"
                    " stream_url_expires_at = COALESCE(?, stream_url_expires_at),"
                    " free_download = ?"
                    " WHERE uri = ?",
                    (
                        float(t.get("duration") or 0.0),
                        available,
                        t.get("stream_url"),
                        t.get("stream_url_expires_at"),
                        1 if t.get("free_download") else 0,
                        uri,
                    ),
                )
            ids.append(track_id)
        self._conn.commit()
        return ids

    def wishlist_art_id(self, tralbum_id: str, tralbum_type: str) -> str | None:
        """The stored CDN art id for one wishlist row, or None if there is no row."""
        row = self._conn.execute(
            "SELECT item_art_id FROM bandcamp_wishlist"
            " WHERE tralbum_id = ? AND tralbum_type = ?",
            (tralbum_id, tralbum_type),
        ).fetchone()
        return None if row is None else str(row[0])

    def wishlist_items(self) -> list[dict[str, Any]]:
        """Wishlist rows for display, newest ``added`` first (KAMP-806).

        Both albums and single tracks: unlike :meth:`wishlist_album_ids`, these
        rows keep ``tralbum_type``, so the two never get confused here.

        Releases the user has since bought are left out. Filtered at read time
        rather than deleted, because a walk would put a deleted row straight
        back if Bandcamp keeps bought items on the wishlist, and because the
        filter applies the moment the sync records the purchase -- the walk can
        be hours or days behind it (KAMP-804). The ``<> ''`` guard is there
        because real collection rows can carry an empty tralbum_id.

        Sorted in Python, not SQL: ``added`` is Bandcamp's RFC 2822 string
        ("01 Feb 2026 10:00:00 GMT"), which does not sort as text. A value that
        will not parse sorts last with ``added_at`` None rather than failing the
        whole read.
        """
        import email.utils

        # KAMP-819: each release's listening, summed over its materialized
        # tracks, for the Most Played / Last Played sorts. One grouped join, not
        # a query per row. Wishlist sources only: a bought release's owned
        # tracks are another album (and the row is filtered out anyway).
        rows = self._conn.execute(f"""
            SELECT w.tralbum_id, w.tralbum_type, w.band_name, w.item_title,
                   w.item_url, w.item_art_id, w.added,
                   COALESCE(p.play_count, 0) AS play_count,
                   p.last_played AS last_played_at
            FROM bandcamp_wishlist w
            LEFT JOIN (
                SELECT s.provider_item_id AS pid,
                       SUM(COALESCE(ts.play_count, 0)) AS play_count,
                       MAX(ts.last_played) AS last_played
                FROM track_sources s
                LEFT JOIN track_stats ts ON ts.track_id = s.track_id
                WHERE s.provider = '{WISHLIST_PROVIDER}'
                GROUP BY s.provider_item_id
            ) p ON p.pid = w.tralbum_type || w.tralbum_id
            WHERE {_WISHLIST_NOT_OWNED}
            """).fetchall()  # noqa: S608 - constants, not input
        items: list[dict[str, Any]] = []
        for r in rows:
            item = dict(r)
            item["play_count"] = int(item["play_count"] or 0)
            try:
                item["added_at"] = email.utils.parsedate_to_datetime(
                    r["added"]
                ).timestamp()
            except (TypeError, ValueError, IndexError):
                item["added_at"] = None
            items.append(item)
        items.sort(
            key=lambda i: (i["added_at"] is not None, i["added_at"] or 0.0),
            reverse=True,
        )
        return items

    def remove_wishlist_item(self, tralbum_id: str, tralbum_type: str = "a") -> None:
        """Drop one row after the user un-wishlists it.

        Without this the album stays excluded from every crate until the next
        complete walk, with nothing on screen to explain why.
        """
        self._conn.execute(
            "DELETE FROM bandcamp_wishlist WHERE tralbum_id = ? AND tralbum_type = ?",
            (tralbum_id, tralbum_type),
        )
        # Its played or queued tracks retire like a walk's prune (KAMP-810).
        self._retire_unlisted_wishlist_tracks()
        self._conn.commit()

    def wishlist_album_ids(self) -> set[str]:
        """Album ids to exclude from crates — the only read of this table.

        Album-only, and deliberately the sole accessor. `Candidate` carries no
        tralbum_type and its id has been through `normalise_item_id`, which
        strips the `album-`/`track-` prefix to a bare numeral. A wishlisted
        track id in this set would therefore suppress an unrelated album that
        happens to share the number — the confusion `wishlist.py` already
        filters for. Exposing a general "all ids" read would hand the next
        caller that bug, so there isn't one.
        """
        return {
            row[0]
            for row in self._conn.execute(
                "SELECT tralbum_id FROM bandcamp_wishlist WHERE tralbum_type = 'a'"
            )
        }

    def prune_wishlist(self, before: float) -> int:
        """Delete rows no walk at or after *before* saw. Returns the row count.

        NULL is handled explicitly rather than coalesced. A row the user
        wishlisted mid-walk has no walked_at, and that means "no walk has seen
        this yet", not "infinitely stale" — `COALESCE(walked_at, 0) < before`
        reads it as the latter and deletes it, which is the same bug declaring
        the column NOT NULL DEFAULT 0 would have caused. A bare
        `walked_at < before` happens to spare the row (NULL is not true), but
        only as an accident of three-valued logic; say it out loud instead.

        Only ever called after a *complete* walk — a walk that failed on page 2
        of 9 has no business deciding what is absent.
        """
        cur = self._conn.execute(
            """DELETE FROM bandcamp_wishlist
               WHERE walked_at IS NOT NULL AND walked_at < ?""",
            (before,),
        )
        self._retire_unlisted_wishlist_tracks()
        self._conn.commit()
        return cur.rowcount

    def _retire_unlisted_wishlist_tracks(self) -> int:
        """Retire the materialized tracks of releases no longer on the wishlist.

        "Keep, dim" (the KAMP-804 review). A retired release's wishlist sources
        become unavailable, so nothing plays or lists them as playable. Tracks
        something still points at stay, so the reference keeps resolving and a
        re-wishlist revives the same ids (``materialize_wishlist_tracks`` keys on
        the URI). Those are: the saved queue, the saved current track, a
        playlist, a play, or a favorite. The rest are deleted (their sources
        cascade).

        A release whose tralbum_id is now in the collection is skipped: it was
        bought, and the purchase handoff (KAMP-812) owns what happens to it.

        Runs after a complete walk's prune and after an un-wishlist in Kamp.
        The daemon writes the queue every few seconds, so a track queued in the
        last moment before a walk could be missed. A walk is rare and the cost
        is a reference that no longer resolves, so that window is accepted.
        Caller commits. Returns the number of tracks deleted.
        """
        stale = [
            int(r[0])
            for r in self._conn.execute(
                "SELECT DISTINCT s.track_id FROM track_sources s"
                " WHERE s.provider = ?"
                "   AND NOT EXISTS (SELECT 1 FROM bandcamp_wishlist w"
                "     WHERE w.tralbum_type || w.tralbum_id = s.provider_item_id)"
                "   AND NOT EXISTS (SELECT 1 FROM bandcamp_collection c"
                "     WHERE c.tralbum_id <> ''"
                "       AND c.tralbum_id = substr(s.provider_item_id, 2))",
                (WISHLIST_PROVIDER,),
            )
        ]
        if not stale:
            return 0
        marks = ",".join("?" * len(stale))
        # The cached link goes too (KAMP-804 lifecycle): a kept track must not
        # play off a link for a record the user no longer has on the wishlist.
        self._conn.execute(
            f"UPDATE track_sources SET is_available = 0, stream_url = NULL,"
            f" stream_url_expires_at = NULL"
            f" WHERE provider = ? AND track_id IN ({marks})",
            (WISHLIST_PROVIDER, *stale),
        )
        kept = self._referenced_track_ids(stale)
        doomed = [t for t in stale if t not in kept]
        if doomed:
            marks = ",".join("?" * len(doomed))
            self._conn.execute(f"DELETE FROM tracks WHERE id IN ({marks})", doomed)
        logger.info(
            "wishlist: retired %d track(s) of unlisted releases, kept %d referenced",
            len(doomed),
            len(stale) - len(doomed),
        )
        return len(doomed)

    def set_wishlist_play_cap(
        self, tralbum_id: str, tralbum_type: str, play_cap: int
    ) -> None:
        """Record a release's streaming limit from its album page (KAMP-814).

        ``0`` is limits off, ``n`` complete plays. Written on every page fetch,
        so an artist raising the limit or turning it off is picked up next time
        the page is read. A walk's upsert doesn't touch the column.
        """
        self._conn.execute(
            "UPDATE bandcamp_wishlist SET play_cap = ?"
            " WHERE tralbum_id = ? AND tralbum_type = ?",
            (int(play_cap), tralbum_id, tralbum_type),
        )
        self._conn.commit()

    def wishlist_capped_positions(self, tralbum_id: str, tralbum_type: str) -> set[int]:
        """Page positions of a release's tracks that are at their limit (KAMP-814).

        The album page's track list comes from Bandcamp's page, which says
        every track is playable. This is the overlay that says which ones
        Kamp will no longer stream.
        """
        from kamp_core.wishlist_identity import parse_wishlist_uri, provider_item_id

        out: set[int] = set()
        for r in self._conn.execute(
            "SELECT s.uri FROM track_sources s"
            " JOIN tracks_with_stats t ON t.id = s.track_id"
            " WHERE s.provider = ? AND s.provider_item_id = ? AND t.is_capped = 1",
            (WISHLIST_PROVIDER, provider_item_id(tralbum_type, tralbum_id)),
        ):
            ref = parse_wishlist_uri(str(r[0]))
            if ref is not None:
                out.add(ref[2])
        return out

    def wishlist_play_state(self, track_id: int) -> dict[str, Any] | None:
        """A wishlist track's streaming-limit state, or None if none applies.

        ``{"limit", "plays", "capped", "tralbum_id", "tralbum_type"}`` for a
        track whose release has limits on and that isn't a free download.
        The renderer nudges on the play that reaches the limit, as Bandcamp's
        player does (``play_count + 1 >= limit``), and shows a capped track as
        one to buy.
        """
        row = self._conn.execute(
            "SELECT w.play_cap, w.tralbum_id, w.tralbum_type,"
            " COALESCE(ts.play_count, 0) AS plays"
            " FROM track_sources s"
            " JOIN bandcamp_wishlist w"
            "   ON w.tralbum_type || w.tralbum_id = s.provider_item_id"
            " LEFT JOIN track_stats ts ON ts.track_id = s.track_id"
            " WHERE s.track_id = ? AND s.provider = ? AND s.free_download = 0"
            "   AND w.play_cap > 0",
            (track_id, WISHLIST_PROVIDER),
        ).fetchone()
        if row is None:
            return None
        return {
            "limit": int(row["play_cap"]),
            "plays": int(row["plays"]),
            "capped": int(row["plays"]) >= int(row["play_cap"]),
            "tralbum_id": str(row["tralbum_id"]),
            "tralbum_type": str(row["tralbum_type"]),
        }

    def promote_wishlist_tracks(
        self,
        sale_item_id: str,
        tralbum_id: str,
        tralbum_type: str,
        purchased_at: float | None,
    ) -> int:
        """Hand a bought release's wishlist tracks to the purchase (KAMP-812).

        Called by the stream sync just before it upserts the owned album's
        tracks. Each wishlist source is rewritten in place onto the URI the
        upsert will use, ``bandcamp://<sale_item_id>/<track_number>``, with
        provider ``bandcamp`` and its cached link cleared. ``upsert_many`` then
        resolves those URIs to the existing track ids and **updates** them: the
        same ids, one album, and their plays, favorites and playlist entries
        carried over. Without this step the upsert inserts a twin of every
        track (the KAMP-804 probe's fork).

        The match is tralbum_id plus track number, never title (numbering
        agreed on 15 of 15 real wishlisted-then-bought pairs; titles differed
        once in 156). *tralbum_type* keeps an album and a single track that
        share a number apart (KAMP-666).

        ``date_added`` becomes the purchase date. The sync's own date fix is
        MIN-wins and can't move it later, so without this the album would sort
        by the day its first track was played.

        A source whose owned URI already exists (the album was partly synced
        some other way) is left as it is rather than collide; the heal below
        merges any such pair. Commits. Returns the number of tracks promoted.
        """
        from kamp_core.wishlist_identity import provider_item_id

        rows = self._conn.execute(
            "SELECT s.id AS src_id, s.track_id, t.track_number FROM track_sources s"
            " JOIN tracks t ON t.id = s.track_id"
            " WHERE s.provider = ? AND s.provider_item_id = ?",
            (WISHLIST_PROVIDER, provider_item_id(tralbum_type, tralbum_id)),
        ).fetchall()
        promoted = 0
        for r in rows:
            uri = f"bandcamp://{sale_item_id}/{int(r['track_number'])}"
            if self._conn.execute(
                "SELECT 1 FROM track_sources WHERE uri = ?", (uri,)
            ).fetchone():
                continue
            self._conn.execute(
                "UPDATE track_sources SET provider = 'bandcamp',"
                " provider_item_id = ?, uri = ?, stream_url = NULL,"
                " stream_url_expires_at = NULL WHERE id = ?",
                (str(sale_item_id), uri, int(r["src_id"])),
            )
            if purchased_at is not None:
                self._conn.execute(
                    "UPDATE tracks SET date_added = ? WHERE id = ?",
                    (purchased_at, int(r["track_id"])),
                )
            promoted += 1
        self._conn.commit()
        if promoted:
            logger.info(
                "wishlist: promoted %d track(s) of %s%s onto purchase %s",
                promoted,
                tralbum_type,
                tralbum_id,
                sale_item_id,
            )
        return promoted

    def heal_forked_wishlist_purchases(self) -> int:
        """Merge purchases an older build forked from their wishlist tracks.

        A build without :meth:`promote_wishlist_tracks` syncs a bought release
        as new owned tracks beside the materialized wishlist ones, and nothing
        else pairs them: the wishlist tracks have no album and no sale id. Each
        pair (same tralbum_id via the collection, same track number) is merged
        onto the **wishlist** track's id, which is what the queue and playlists
        point at, after it takes the owned track's catalogue fields and album.
        The owned source then serves it, and its wishlist source goes.

        Idempotent and cheap when there's nothing to do, so it runs on every
        open: a fork can come back after a downgrade and re-upgrade, which a
        one-off migration wouldn't catch. Backs up only when it finds a pair.
        Returns the number of tracks merged.
        """
        pairs = [
            (int(r["wish_id"]), int(r["own_id"]), int(r["src_id"]))
            for r in self._conn.execute(
                "SELECT ws.track_id AS wish_id, ws.id AS src_id, os.track_id AS own_id"
                " FROM track_sources ws"
                " JOIN tracks wt ON wt.id = ws.track_id"
                " JOIN bandcamp_collection c"
                "   ON c.tralbum_id <> '' AND c.tralbum_id = substr(ws.provider_item_id, 2)"
                " JOIN track_sources os"
                "   ON os.uri = 'bandcamp://' || c.sale_item_id || '/' || wt.track_number"
                " WHERE ws.provider = ? AND os.track_id <> ws.track_id",
                (WISHLIST_PROVIDER,),
            )
        ]
        if not pairs:
            return 0
        if not self._backup_db("kamp812-heal"):
            logger.warning("KAMP-812 heal: no backup, leaving %d fork(s)", len(pairs))
            return 0
        merged = 0
        for wish_id, own_id, src_id in pairs:
            if self.get_track_by_id(own_id) is None:
                continue  # already merged through another pair
            # The owned page's catalogue wins, as it would have on a promotion.
            self._conn.execute(
                "UPDATE tracks SET (title, artist, album_artist, album, album_id,"
                " release_date, track_number, disc_number, date_added) ="
                " (SELECT title, artist, album_artist, album, album_id,"
                "  release_date, track_number, disc_number, date_added"
                "  FROM tracks WHERE id = ?) WHERE id = ?",
                (own_id, wish_id),
            )
            self._conn.execute("DELETE FROM track_sources WHERE id = ?", (src_id,))
            self._merge_track_into(wish_id, own_id)
            merged += 1
        self._conn.commit()
        logger.info(
            "KAMP-812 heal: merged %d forked wishlist purchase track(s)", merged
        )
        return merged

    def wishlist_playlist_references(
        self, tralbum_id: str, tralbum_type: str
    ) -> tuple[int, int]:
        """(tracks, playlists): how many of a release's materialized tracks sit
        in how many playlists (KAMP-811).

        What the Wishlist view asks before a removal: they stay in those
        playlists, unavailable, and the user is told so first.
        """
        from kamp_core.wishlist_identity import provider_item_id

        row = self._conn.execute(
            "SELECT COUNT(DISTINCT pt.track_id), COUNT(DISTINCT pt.playlist_id)"
            " FROM playlist_tracks pt"
            " JOIN track_sources s ON s.track_id = pt.track_id"
            " WHERE s.provider = ? AND s.provider_item_id = ?",
            (WISHLIST_PROVIDER, provider_item_id(tralbum_type, tralbum_id)),
        ).fetchone()
        return int(row[0]), int(row[1])

    def _referenced_track_ids(self, candidates: "Sequence[int]") -> set[int]:
        """The *candidates* something still points at: the saved queue, the
        saved current track, a playlist, or stats worth keeping."""
        marks = ",".join("?" * len(candidates))
        kept = {
            int(r[0])
            for r in self._conn.execute(
                f"SELECT track_id FROM playlist_tracks WHERE track_id IN ({marks})"
                f" UNION SELECT track_id FROM track_stats WHERE track_id IN ({marks})"
                "   AND (play_count > 0 OR favorite = 1 OR last_played IS NOT NULL)",
                (*candidates, *candidates),
            )
        }
        queue = self.load_queue_state()
        if queue is not None:
            kept.update(e for e in queue[0] if isinstance(e, int))
        player = self.load_player_state()
        if player is not None and player[0].lstrip("-").isdigit():
            kept.add(int(player[0]))
        return kept & set(candidates)

    def wishlist_walked_at(self) -> float | None:
        """When the last *complete* walk ran, or None if there has never been one.

        A settings row rather than MAX(walked_at) over the table, because MAX
        cannot tell an empty wishlist from a never-walked one and the decision
        to re-walk rests on exactly that distinction.

        Parsed defensively: settings.value is TEXT NOT NULL, and a hand-edited
        or half-written value must not take the daemon down at startup. Reading
        a corrupt value as "never walked" costs at most one extra walk.
        """
        raw = self.get_setting(_WISHLIST_WALKED_AT)
        if raw is None:
            return None
        try:
            return float(raw)
        except (TypeError, ValueError):
            logger.warning("wishlist: ignoring unparseable walk timestamp %r", raw)
            return None

    def set_wishlist_walked_at(self, when: float) -> None:
        """Record that a complete walk finished at *when*."""
        self.set_setting(_WISHLIST_WALKED_AT, repr(float(when)))

    def clear_wishlist(self) -> None:
        """Empty the table AND drop the walk timestamp, on disconnect or switch.

        Both, in one method, deliberately. Rows and freshness are a single
        piece of state: clear only the rows and the next account reads "walked
        recently", skips its walk, and filters on an empty table for the rest
        of the TTL. Leaving that to the caller to remember is how that bug gets
        written, so there is no way to do half of it from out here.
        """
        self._conn.execute("DELETE FROM bandcamp_wishlist")
        self._conn.execute("DELETE FROM settings WHERE key = ?", (_WISHLIST_WALKED_AT,))
        self._conn.commit()

    def update_stream_url(
        self, file_path_uri: str, stream_url: str, expires_at: float
    ) -> None:
        """Persist a refreshed CDN stream URL and its expiry for a remote track.

        Writes the track_sources row addressed by the uri (KAMP-539) — the uri is
        the stream source's own uri; the legacy tracks.stream_url column this used
        to write is derived from track_sources by the view now.
        """
        self._conn.execute(
            "UPDATE track_sources SET stream_url = ?, stream_url_expires_at = ?"
            " WHERE uri = ?",
            (stream_url, expires_at, _canonical_track_uri(file_path_uri)),
        )
        self._conn.commit()

    def preferred_source(self, track_id: int) -> "sqlite3.Row | None":
        """Return the preferred track_sources row for playback (KAMP-541, design §3).

        Prefers an available source, then a local file over a stream, then the
        lowest source id. None if the track has no source rows (shouldn't happen
        after KAMP-540; callers fall back to the legacy Track columns). Once a
        collapsed track has both a file and a stream source, this selects the
        local file when it is available and falls through to the stream when the
        file is not (e.g. an unmounted drive) — availability is the primary key so
        the fallback actually happens (design §3; note the §3 draft listed
        kind before is_available, which would never fall through).
        """
        row = self._conn.execute(
            "SELECT id, kind, provider, provider_item_id, uri, ext, duration,"
            " embedded_art, file_mtime, is_available, stream_url, stream_url_expires_at"
            " FROM track_sources WHERE track_id = ?"
            " ORDER BY is_available DESC, (kind = 'file') DESC, id"
            " LIMIT 1",
            (track_id,),
        ).fetchone()
        return row  # type: ignore[no-any-return]

    def sources_for_track_ids(
        self, track_ids: "list[int]"
    ) -> "dict[int, list[sqlite3.Row]]":
        """Return every track_sources row for each id, keyed by track_id (KAMP-537).

        One query for a batch of tracks so serializing a list of TrackOut does not
        do an N+1. Rows are ordered preferred-first within each track (same order
        as preferred_source). Ids with no sources are absent — callers default to
        []. Empty input returns {}. Exposes only the display fields the API needs
        (kind/provider/uri/is_available/duration).
        """
        if not track_ids:
            return {}
        placeholders = ",".join("?" * len(track_ids))
        rows = self._conn.execute(
            "SELECT track_id, kind, provider, uri, is_available, duration"
            f" FROM track_sources WHERE track_id IN ({placeholders})"
            " ORDER BY track_id, is_available DESC, (kind = 'file') DESC, id",
            track_ids,
        ).fetchall()
        result: "dict[int, list[sqlite3.Row]]" = {}
        for r in rows:
            result.setdefault(r["track_id"], []).append(r)
        return result

    def album_links_for_track_ids(
        self, track_ids: "list[int]"
    ) -> "dict[int, sqlite3.Row]":
        """Each track's current album link and album tags, keyed by id (KAMP-826).

        The queue serves ``Track`` snapshots taken when it was loaded, and a
        snapshot's album can go stale under it: KAMP-812's promotion gives a
        bought wishlist album's tracks an ``album_id`` and the owned album's
        names. Navigation keys on these fields, so the serializers read them
        here, alongside the sources they already re-read. One query for the
        batch; ids with no row (id-0 restore stubs, deleted tracks) are absent.
        """
        if not track_ids:
            return {}
        placeholders = ",".join("?" * len(track_ids))
        rows = self._conn.execute(
            "SELECT id, album_id, album_artist, album FROM tracks"
            f" WHERE id IN ({placeholders})",
            track_ids,
        ).fetchall()
        return {r["id"]: r for r in rows}

    def update_stream_url_for_source(
        self, source_id: int, stream_url: str, expires_at: float
    ) -> None:
        """Persist a refreshed CDN stream URL onto a track_sources row (KAMP-541)."""
        self._conn.execute(
            "UPDATE track_sources SET stream_url = ?, stream_url_expires_at = ?"
            " WHERE id = ?",
            (stream_url, expires_at, source_id),
        )
        self._conn.commit()

    def _sync_tracks_row_to_preferred_source(self, track_id: int) -> None:
        """No-op since KAMP-552 (retained for its callers' readability).

        This used to realign the identity `tracks.file_path` to the track's
        preferred `track_sources` row. file_path is dropped now, and the
        `tracks_with_stats` view derives it from the preferred source at read time,
        so the realignment happens automatically — there is nothing to write.
        """
        return

    def display_overrides(
        self, track_ids: "Iterable[int]"
    ) -> dict[int, dict[str, str | None]]:
        """The raw display_* columns of *track_ids* (KAMP-840).

        A ``Track`` carries the effective value (override or canonical), so it
        can't tell whether an override is set; an edit endpoint reads these to
        decide whether a display edit changed anything.
        """
        cols = list(DISPLAY_FIELDS)
        out: dict[int, dict[str, str | None]] = {}
        for chunk in _chunks(list(track_ids)):
            ph = ",".join("?" * len(chunk))
            for r in self._conn.execute(
                f"SELECT id, {', '.join(cols)} FROM tracks WHERE id IN ({ph})",
                chunk,
            ):
                out[r["id"]] = {c: r[c] for c in cols}
        return out

    def update_track_display_title(
        self,
        track_id: int,
        display_title: str | None,
        *,
        tag_sources: "TagSourceChanges | None" = None,
    ) -> "Track | None":
        """Set (or clear) the display title override for a streaming track (KAMP-467).

        Passing None or an empty string clears the override and restores the
        Bandcamp canonical title.  Returns the updated Track, or None if the
        track is not found. *tag_sources* (KAMP-840) lands in the same commit.
        """
        value = display_title or None  # normalise empty string → NULL
        self._conn.execute(
            "UPDATE tracks SET display_title = ? WHERE id = ?", (value, track_id)
        )
        self._record_edit_tag_sources(tag_sources, [track_id])
        # Update FTS so the new display title is immediately searchable.
        self._refresh_track_fts_row(track_id)
        self._conn.commit()
        self._flush_review_notice()
        return self.get_track_by_id(track_id)

    def update_track_display_artist(
        self,
        track_id: int,
        display_artist: str | None,
        *,
        tag_sources: "TagSourceChanges | None" = None,
    ) -> "Track | None":
        """Set (or clear) the display artist override for a streaming track (KAMP-582).

        Sibling of update_track_display_title: passing None or an empty string
        clears the override and restores the Bandcamp canonical artist.
        Returns the updated Track, or None if the track is not found.
        *tag_sources* (KAMP-840) lands in the same commit.
        """
        value = display_artist or None  # normalise empty string → NULL
        self._conn.execute(
            "UPDATE tracks SET display_artist = ? WHERE id = ?", (value, track_id)
        )
        self._record_edit_tag_sources(tag_sources, [track_id])
        self._refresh_track_fts_row(track_id)
        self._conn.commit()
        self._flush_review_notice()
        return self.get_track_by_id(track_id)

    def update_track_artist(
        self,
        track_id: int,
        artist: str,
        *,
        tag_sources: "TagSourceChanges | None" = None,
    ) -> "Track | None":
        """Update a local track's canonical artist in the DB + FTS (KAMP-582).

        Tag-only edit: the file write happens separately (write_artist_to_file)
        and no rename occurs — artist is not part of the default path template.
        Returns the updated Track, or None if the track is not found.
        *tag_sources* (KAMP-840) lands in the same commit.
        """
        cur = self._conn.execute(
            "UPDATE tracks SET artist = ? WHERE id = ?", (artist, track_id)
        )
        if cur.rowcount == 0:
            return None
        self._record_edit_tag_sources(tag_sources, [track_id])
        self._refresh_track_fts_row(track_id)
        self._conn.commit()
        self._flush_review_notice()
        # Magic playlists filter on track.artist — recompute and push.
        if self.on_fields_changed:
            self.on_fields_changed({"track.artist"})
        return self.get_track_by_id(track_id)

    def update_album_display(
        self,
        album_artist: str,
        album: str,
        display_album: str | None,
        display_album_artist: str | None,
        *,
        tag_sources: "TagSourceChanges | None" = None,
    ) -> "AlbumInfo | None":
        """Set (or clear) display overrides for a streaming album (KAMP-467).

        Writes to the albums row and denormalizes onto all constituent tracks so
        that _row_to_track and FTS both see effective values without needing a
        JOIN.  Passing None or empty string for a field clears that override.
        Returns the updated AlbumInfo, or None if the album is not found.
        *tag_sources* (KAMP-840) lands in the same commit.
        """
        album_id = self._album_id(album_artist, album)
        if album_id is None:
            return None
        d_album = display_album or None
        d_artist = display_album_artist or None
        self._conn.execute(
            "UPDATE albums SET display_album = ?, display_album_artist = ? WHERE id = ?",
            (d_album, d_artist, album_id),
        )
        # Denormalize onto tracks so _row_to_track needs no JOIN.
        self._conn.execute(
            "UPDATE tracks SET display_album = ?, display_album_artist = ? WHERE album_id = ?",
            (d_album, d_artist, album_id),
        )
        # Rebuild FTS for all affected tracks.
        track_ids = [
            r["id"]
            for r in self._conn.execute(
                "SELECT id FROM tracks WHERE album_id = ?", (album_id,)
            ).fetchall()
        ]
        self._record_edit_tag_sources(tag_sources, track_ids)
        for tid in track_ids:
            self._refresh_track_fts_row(tid)
        self._conn.commit()
        self._flush_review_notice()
        results = self.albums()
        for a in results:
            if (
                a.album_artist.lower() == album_artist.lower()
                and a.album.lower() == album.lower()
            ):
                return a
        return None

    # ------------------------------------------------------------------
    # Discovery Crate (KAMP-645)
    # ------------------------------------------------------------------

    def discovery_item_id(self, provider: str, provider_item_id: str) -> int | None:
        """Return the discovery_items id for a provider identity, or None."""
        row = self._conn.execute(
            "SELECT id FROM discovery_items"
            " WHERE provider = ? AND provider_item_id = ?",
            (provider, str(provider_item_id)),
        ).fetchone()
        return int(row["id"]) if row else None

    def add_discovery_candidate(
        self,
        *,
        provider: str,
        provider_item_id: str,
        item_url: str = "",
        artist: str = "",
        title: str = "",
        art_url: str | None = None,
        label: str = "",
        release_date: str = "",
        criterion: str = "",
        why: str = "",
        seed_json: str = "{}",
        first_seen_at: float | None = None,
    ) -> int:
        """Insert or refresh a *buffered* candidate (crate_no NULL); returns its id.

        Idempotent on (provider, provider_item_id): re-gathering an album we have
        already seen or buffered returns the existing row rather than raising, and
        never resurrects it into a new crate. Promotion into a crate is a separate,
        explicit step (KAMP-648).

        Idempotent on identity, NOT on provenance (KAMP-664): an existing row has
        its `criterion`, `why` and `seed_json` refreshed, because those describe
        why we are offering it *now* and the stored ones may be weeks old. `art_url`
        is the deliberate exception — see the UPDATE below.
        """
        existing = self.discovery_item_id(provider, provider_item_id)
        if existing is not None:
            # Refresh the provenance, do not just hand the id back (KAMP-664).
            #
            # A record the gather re-finds may already be sitting in the KAMP-657
            # buffer from weeks ago, and the row's stored `why` was written then --
            # naming an album that is no longer recent, or an artist no longer
            # favourited. Returning early made the crate show that stale sentence
            # and silently discard the one computed against the current profile,
            # which is the exact failure the clerk note exists not to have.
            #
            # `art_url` is deliberately NOT refreshed: discovery_api grants the art
            # proxy `immutable` cache-control precisely because this column never
            # changes, and updating it would make a year-long cache header a lie.
            self._conn.execute(
                "UPDATE discovery_items"
                "   SET criterion = ?, why = ?, seed_json = ?"
                " WHERE id = ?",
                (criterion, why, seed_json, existing),
            )
            self._conn.commit()
            return existing
        cur = self._conn.execute(
            "INSERT INTO discovery_items"
            " (provider, provider_item_id, item_url, artist, title, art_url,"
            "  label, release_date, criterion, why, seed_json, first_seen_at)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                provider,
                str(provider_item_id),
                item_url,
                artist,
                title,
                art_url,
                label,
                release_date,
                criterion,
                why,
                seed_json,
                _time.time() if first_seen_at is None else first_seen_at,
            ),
        )
        self._conn.commit()
        return int(cur.lastrowid or 0)

    def buffer_candidates(self, rows: "Sequence[dict[str, Any]]") -> int:
        """Bulk-insert surplus candidates as buffered rows. Returns rows written.

        The bulk counterpart to :meth:`add_discovery_candidate`, and separate from
        it on purpose (KAMP-657). That one is a read-then-insert committing per
        row, which is right for the ten picks a build promotes but wrong for the
        fifty it has left over: the library is WAL with the default
        ``synchronous=FULL``, so every commit is an fsync, and fifty fsyncs in a
        burst is an order of magnitude past the rate KAMP-684 treated as a defect
        worth fixing. One ``executemany``, one commit.

        ``ON CONFLICT DO NOTHING`` on the existing ``UNIQUE (provider,
        provider_item_id)`` replaces the Python-side existence check, which also
        closes the read-then-insert race that check leaves open.

        Surplus is never promoted in the same build, so no row ids are returned.
        """
        if not rows:
            return 0
        now = _time.time()
        cur = self._conn.executemany(
            "INSERT INTO discovery_items"
            " (provider, provider_item_id, item_url, artist, title, art_url,"
            "  label, release_date, criterion, why, seed_json, first_seen_at)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)"
            " ON CONFLICT (provider, provider_item_id) DO NOTHING",
            [
                (
                    r.get("provider", "bandcamp"),
                    str(r["provider_item_id"]),
                    r.get("item_url", ""),
                    r.get("artist", ""),
                    r.get("title", ""),
                    r.get("art_url"),
                    r.get("label", ""),
                    r.get("release_date", ""),
                    r.get("criterion", ""),
                    r.get("why", ""),
                    r.get("seed_json", "{}"),
                    r.get("first_seen_at") or now,
                )
                for r in rows
            ],
        )
        self._conn.commit()
        return int(cur.rowcount or 0)

    def buffered_candidates(self, limit: int = 200) -> list[dict[str, Any]]:
        """Surplus candidates never shown to anyone, oldest gather first.

        Oldest-first so the tail drains before it ages out; newest-first would
        leave everything below the waterline write-only, aging out unread.

        Same seed_json handling as :meth:`crate_items` — a malformed blob costs
        that candidate its structured provenance rather than the whole read, and
        ``why`` is stored separately so the card still reads correctly.
        """
        rows = self._conn.execute(
            "SELECT id, provider, provider_item_id, item_url, artist, title,"
            "       art_url, label, release_date, criterion, why, seed_json,"
            "       first_seen_at"
            " FROM discovery_items WHERE crate_no IS NULL"
            " ORDER BY first_seen_at, id LIMIT ?",
            (limit,),
        ).fetchall()
        out: list[dict[str, Any]] = []
        for row in rows:
            item = dict(row)
            raw = item.pop("seed_json", None)
            try:
                seed = json.loads(raw) if raw else {}
            except (ValueError, TypeError):
                seed = {}
            item["seed"] = seed if isinstance(seed, dict) else {}
            out.append(item)
        return out

    #: Buffered candidates older than this are swept (KAMP-657). Measured from
    #: first_seen_at, which is gather time -- promotion never restamps it.
    BUFFER_TTL_SECS = 30 * 86400
    #: And the pool is capped regardless of age, so it cannot grow into a stale
    #: swamp on a machine that digs constantly. Oldest evicted first.
    BUFFER_CAP = 150

    def sweep_discovery_buffer(
        self, ttl_secs: float | None = None, cap: int | None = None
    ) -> int:
        """Drop aged and surplus buffered candidates. Returns rows removed.

        Two passes: anything unshown and older than the TTL, then anything past
        the cap, oldest first. Shown rows (``crate_no IS NOT NULL``) are never
        touched -- they are the seen-ledger, and deleting one would re-offer a
        record the user has already been shown.

        **Event-bearing rows are excluded in the WHERE clause rather than left to
        the RESTRICT foreign key.** Being buffered does not imply being
        event-free: ``attribute_purchases`` records a 'purchased' event ignoring
        ``crate_no`` on purpose, so a buffered candidate the user bought
        independently carries one. Leaning on RESTRICT would raise IntegrityError,
        and since SQLite rolls the whole statement back, a single such row would
        kill every future sweep -- silently, and permanently, because that row
        never ages out.
        """
        ttl = self.BUFFER_TTL_SECS if ttl_secs is None else ttl_secs
        limit = self.BUFFER_CAP if cap is None else cap
        # Sweepable at all: buffered, and carrying no history worth keeping.
        sweepable = (
            " FROM discovery_items d"
            " WHERE d.crate_no IS NULL"
            "   AND NOT EXISTS ("
            "       SELECT 1 FROM discovery_events e WHERE e.item_id = d.id)"
        )
        aged = [
            r["id"]
            for r in self._conn.execute(
                "SELECT d.id" + sweepable + " AND d.first_seen_at < ?",
                (_time.time() - ttl,),
            ).fetchall()
        ]
        # Re-read rather than subtracting in Python: the aged delete has not been
        # applied yet, and the cap is about what SURVIVES it.
        surplus = [
            r["id"]
            for r in self._conn.execute(
                "SELECT d.id" + sweepable + " AND d.first_seen_at >= ?"
                " ORDER BY d.first_seen_at DESC, d.id DESC LIMIT -1 OFFSET ?",
                (_time.time() - ttl, limit),
            ).fetchall()
        ]
        doomed = aged + surplus
        if not doomed:
            return 0
        placeholders = ",".join("?" * len(doomed))
        self._conn.execute(
            f"DELETE FROM discovery_items WHERE id IN ({placeholders})", doomed
        )
        self._conn.commit()
        return len(doomed)

    def seen_before(self, provider: str, provider_item_id: str) -> bool:
        """True only if this candidate has actually been SHOWN to the user.

        A buffered row (crate_no IS NULL) exists but has never been shown, so it is
        NOT seen and stays eligible for a future crate. Keying this on row existence
        instead would strand every buffered candidate permanently, and would do it
        silently -- which is why the check lives here rather than being open-coded
        by callers.
        """
        row = self._conn.execute(
            "SELECT 1 FROM discovery_items"
            " WHERE provider = ? AND provider_item_id = ?"
            "   AND crate_no IS NOT NULL LIMIT 1",
            (provider, str(provider_item_id)),
        ).fetchone()
        return row is not None

    # Highest-rank-wins, NOT last-event-wins: a user who previews, dismisses, then
    # buys an album has bought it, and 'purchased' must survive the later arrival of
    # a lower-ranked event (attribution runs on a sync, out of order with the UI).
    _DISCOVERY_STATE_RANK = {
        "fresh": 0,
        "previewed": 1,
        "dismissed": 2,
        "wishlisted": 3,
        "purchased": 4,
    }
    _DISCOVERY_EVENT_STATE = {
        "shown": "fresh",
        "url_copied": "fresh",
        "previewed": "previewed",
        "dismissed": "dismissed",
        "wishlisted": "wishlisted",
        "purchased": "purchased",
    }
    #: Events that take an earlier event back, mapped to the state they cancel.
    #: The only way state can move downward, and the reason a rank comparison is
    #: not sufficient on its own (KAMP-653).
    _DISCOVERY_EVENT_RETRACTS = {"unwishlisted": "wishlisted"}

    def record_discovery_event(
        self,
        item_id: int,
        kind: str,
        detail: str | None = None,
        at: float | None = None,
    ) -> None:
        """Append an engagement event and reconcile the cached state.

        The ONLY writer of discovery_items.state. That column is a derived cache of
        this ledger for the UI's benefit, so a second writer would let the two drift
        with nothing to detect it. Both writes share one rollback-guarded transaction
        (KAMP-527: on a pooled thread-local connection an uncommitted partial write is
        otherwise flushed by the next unrelated commit on the same thread).
        """
        try:
            self._record_event(item_id, kind, detail, at)
            self._conn.commit()
        except Exception:
            self._conn.rollback()
            raise

    def _record_event(
        self,
        item_id: int,
        kind: str,
        detail: str | None = None,
        at: float | None = None,
    ) -> None:
        """Append the event and reconcile state. Does NOT commit.

        Split out for the same reason ``_append_event`` was (KAMP-654): a caller
        that must write something else in the *same* transaction -- purchase
        attribution writes purchased_sale_item_id and purchased_at alongside --
        would otherwise have to choose an ordering, and both orderings are unsafe.
        Event first and a crash appends a duplicate on the retry, double-counting
        the ledger. Columns first and a crash leaves the item attributed but
        invisible to the ledger.

        Still the only place state is written; the public method is this plus a
        commit.
        """
        row = self._conn.execute(
            "SELECT provider, provider_item_id, state FROM discovery_items"
            " WHERE id = ?",
            (item_id,),
        ).fetchone()
        if row is None:
            raise ValueError(f"no discovery item with id {item_id}")

        retracts = kind in self._DISCOVERY_EVENT_RETRACTS
        target = self._DISCOVERY_EVENT_STATE.get(kind)
        if target is None and not retracts:
            raise ValueError(f"unknown discovery event kind {kind!r}")

        self._append_event(item_id, row, kind, at, detail)
        if retracts:
            # Recomputed AFTER the append, so the retraction is part of the
            # ledger it is derived from.
            new_state = self._state_from_ledger(item_id)
        else:
            rank = self._DISCOVERY_STATE_RANK
            assert target is not None  # narrowed by the guard above
            new_state = (
                target
                if rank[target] > rank.get(row["state"], 0)
                else str(row["state"])
            )
        if new_state != row["state"]:
            self._conn.execute(
                "UPDATE discovery_items SET state = ? WHERE id = ?",
                (new_state, item_id),
            )

    def _state_from_ledger(self, item_id: int) -> str:
        """Derive state from the whole event history. Does NOT commit.

        Only used on the retraction path -- every other kind can be folded in with
        a rank comparison against the cached value, and re-reading the ledger for
        those would make the common case pay for the rare one.

        Ordered by (at, id) rather than by insertion: attribution back-dates a
        'purchased' event to the sale time, so row order and event order genuinely
        disagree, and a retraction must cancel the wishlist that preceded it *in
        time* rather than the one that happened to be inserted first.
        """
        live: set[str] = set()
        for event in self._conn.execute(
            "SELECT kind FROM discovery_events WHERE item_id = ? ORDER BY at, id",
            (item_id,),
        ):
            kind = str(event["kind"])
            cancelled = self._DISCOVERY_EVENT_RETRACTS.get(kind)
            if cancelled is not None:
                live.discard(cancelled)
                continue
            state = self._DISCOVERY_EVENT_STATE.get(kind)
            if state is not None:
                live.add(state)
        if not live:
            return "fresh"
        return max(live, key=lambda s: self._DISCOVERY_STATE_RANK.get(s, 0))

    # The join that attributes a purchase to the crate pick that caused it.
    #
    # Driven from discovery_items, not from the collection: there is no index on
    # bandcamp_collection.tralbum_id, and the unattributed discovery set is small
    # and shrinks while the collection only grows.
    #
    # Every clause in the WHERE is a guard against a *silent wrong answer* rather
    # than a crash, so none of them is optional:
    #
    #   provider_item_id != '' / tralbum_id != ''
    #     Both columns are NOT NULL DEFAULT '' and tralbum_id is lazily backfilled
    #     (schema note, KAMP-382). One empty-id discovery row would otherwise
    #     attribute every un-backfilled collection row to it.
    #
    #   added_at > 0
    #     mark_collection_synced writes added_at=0 for "you already owned this at
    #     first run", and upsert_collection_item merges with MIN(), so once 0 it
    #     can never become non-zero. An exact marker for pre-owned, not a guess.
    #
    #   added_at >= first_seen_at
    #     The gather-time ownership exclusion is NOT airtight -- it reads
    #     collection_purchase_dates(), which itself drops blank tralbum_ids -- so an
    #     already-owned album can reach a crate. Buying it before we showed it is
    #     proof we did not sell it.
    #
    #   NOT EXISTS(a purchased event)
    #     The idempotency key, deliberately NOT purchased_at as the ticket
    #     specified: clear_bandcamp_collection() nulls purchased_sale_item_id and
    #     leaves purchased_at set, so keying on the column would orphan the FK
    #     permanently. The ledger is ground truth and cannot be nulled by a reset,
    #     which lets the columns re-heal on the next walk without a second event.
    #
    # MIN(added_at) because tralbum_id is not unique -- a gift or a re-purchase
    # yields two rows -- and an unaggregated join would pick nondeterministically.
    _ATTRIBUTABLE_SQL = """
        SELECT d.id            AS id,
               d.artist        AS artist,
               d.title         AS title,
               d.crate_no      AS crate_no,
               b.sale_item_id  AS sale_item_id,
               b.added_at      AS added_at,
               NOT EXISTS (
                   SELECT 1 FROM discovery_events e
                    WHERE e.item_id = d.id AND e.kind = 'purchased'
               )               AS is_new
          FROM discovery_items d
          JOIN bandcamp_collection b
            ON b.tralbum_id = d.provider_item_id
           AND b.added_at = (
                   SELECT MIN(b2.added_at) FROM bandcamp_collection b2
                    WHERE b2.tralbum_id = d.provider_item_id
               )
         WHERE d.provider = 'bandcamp'
           AND d.provider_item_id != ''
           AND b.tralbum_id != ''
           AND b.added_at > 0
           AND b.added_at >= d.first_seen_at
           AND (d.purchased_sale_item_id IS NULL OR NOT EXISTS (
                   SELECT 1 FROM discovery_events e
                    WHERE e.item_id = d.id AND e.kind = 'purchased'
               ))
         GROUP BY d.id
    """

    def discovery_stats(self, crate_no: int | None = None) -> dict[str, int]:
        """The user's digging history: what they dug, heard, kept and bought.

        Computed on read from ``discovery_events``, the ``get_stats()`` model --
        there are no counters to drift, and the ledger is the ground truth the
        schema already promises it is.

        Pass *crate_no* for one crate's tally. Same five counts over a narrower
        scope, deliberately one function: the end-of-crate summary and the
        lifetime line cannot disagree if neither has its own query.

        **The counts are not mutually exclusive.** A record previewed, wishlisted
        and bought appears in all three, because that is the honest account of a
        dig rather than a bucket it has to be sorted into.

        **Boundary, and it is a product constraint rather than a note.** These
        may inform how well the criteria mix is working. They must never drive
        engagement mechanics -- no nudges, no streaks, no notifications, nothing
        that turns a record shop into a slot machine. The measures that matter
        are purchases-per-crate and wishlist quality; crates-per-week and session
        time are explicitly not goals, and a stat added to serve one of those
        would be the feature turning into the thing it was defined against.
        """
        scope = "" if crate_no is None else " AND d.crate_no = :crate_no"
        args = {"crate_no": crate_no}

        def _count(sql: str) -> int:
            row = self._conn.execute(sql, args).fetchone()
            return int(row["c"] if row["c"] is not None else 0)

        # Shown, not merely gathered: "has the user seen this?" is crate_no IS NOT
        # NULL, so a buffered candidate (KAMP-657) is nobody's history yet.
        dug = f"FROM discovery_items d WHERE d.crate_no IS NOT NULL{scope}"

        def _with_event(kind: str) -> int:
            return _count(
                f"SELECT COUNT(*) AS c {dug} AND EXISTS ("
                "  SELECT 1 FROM discovery_events e"
                f"  WHERE e.item_id = d.id AND e.kind = '{kind}')"
            )

        return {
            "crates": _count(f"SELECT COUNT(DISTINCT d.crate_no) AS c {dug}"),
            "records": _count(f"SELECT COUNT(*) AS c {dug}"),
            # Records previewed, not previews played.
            "previewed": _with_event("previewed"),
            # Currently wishlisted: the newest 'wishlisted' is newer than the
            # newest 'unwishlisted'. NOT a count of 'wishlisted' events, which
            # would score 3 for one record toggled on/off/on (KAMP-653), and NOT
            # state = 'wishlisted', because 'purchased' outranks and masks it --
            # dropping exactly the picks this feature most wants to show.
            "wishlisted": _count(
                f"SELECT COUNT(*) AS c {dug} AND ("
                "  SELECT MAX(e.at) FROM discovery_events e"
                "   WHERE e.item_id = d.id AND e.kind = 'wishlisted'"
                ") > COALESCE(("
                "  SELECT MAX(u.at) FROM discovery_events u"
                "   WHERE u.item_id = d.id AND u.kind = 'unwishlisted'"
                "), -1)"
            ),
            "purchased": _with_event("purchased"),
        }

    def clear_discovery_history(self, *, forget_seen: bool = False) -> None:
        """Erase the digging history. The user's data is theirs to wipe.

        Always clears ``discovery_events`` and everything derived from it.
        *forget_seen* additionally drops ``discovery_items``, which is a
        materially different thing and must be presented as one: that table is
        the **seen ledger**, so dropping it means previously-shown picks start
        coming round again.

        Order is load-bearing. ``discovery_events.item_id`` is ON DELETE RESTRICT,
        so the events must go first -- deleting the items first raises. The
        RESTRICT itself is deliberate (KAMP-645): CASCADE would silently shrink
        the purchase stats every time KAMP-657's buffer sweep pruned a row, and
        that sweep relies on RESTRICT to only ever delete event-free rows. For
        the same reason there are deliberately no append-only triggers here,
        unlike extension_audit_log -- they would abort the sweep.
        """
        try:
            self._conn.execute("DELETE FROM discovery_events")
            if forget_seen:
                self._conn.execute("DELETE FROM discovery_items")
            else:
                # Everything derived from the ledger goes with it. state is a
                # cache of these events, so leaving it set would leave cards
                # wearing hearts with nothing behind them; and a purchase link
                # with no event behind it reads to attribute_crate_purchases() as
                # "attributed but unrecorded", which appends a fresh event on the
                # next sync.
                self._conn.execute(
                    "UPDATE discovery_items"
                    "   SET state = 'fresh',"
                    "       purchased_at = NULL,"
                    "       purchased_sale_item_id = NULL"
                )
            self._conn.commit()
        except Exception:
            self._conn.rollback()
            raise

    def attribute_crate_purchases(self) -> list[dict[str, Any]]:
        """Link newly purchased albums back to the crate picks that offered them.

        Returns the picks attributed *for the first time* by this call, each with
        ``shown`` saying whether it was ever actually in a crate -- so a caller can
        celebrate the ones the user really was offered and stay quiet about the
        rest. Re-healing a link broken by an account reset returns nothing: it is
        not a new purchase.

        Idempotent by construction, which matters because a full collection walk
        runs at every app start and this re-fires on every one of them.

        Attribution deliberately ignores ``crate_no``. A buffered candidate the
        user buys independently must still gain its 'purchased' event -- that is
        what makes the row unsweepable by KAMP-657's TTL sweep, so the attribution
        outlives the candidate (see the discovery_events schema note).
        """
        rows = self._conn.execute(self._ATTRIBUTABLE_SQL).fetchall()
        attributed: list[dict[str, Any]] = []
        for row in rows:
            is_new = bool(row["is_new"])
            try:
                self._conn.execute(
                    "UPDATE discovery_items"
                    "   SET purchased_sale_item_id = ?, purchased_at = ?"
                    " WHERE id = ?",
                    (row["sale_item_id"], float(row["added_at"]), row["id"]),
                )
                if is_new:
                    # Back-dated to the sale, not to this sync. _state_from_ledger
                    # orders by `at`, and KAMP-655 wants the gap between digging
                    # and buying.
                    self._record_event(
                        int(row["id"]), "purchased", at=float(row["added_at"])
                    )
                self._conn.commit()
            except Exception:
                self._conn.rollback()
                logger.warning(
                    "discovery: could not attribute purchase for item %s",
                    row["id"],
                    exc_info=True,
                )
                continue
            if is_new:
                attributed.append(
                    {
                        "id": int(row["id"]),
                        "artist": str(row["artist"]),
                        "title": str(row["title"]),
                        "sale_item_id": str(row["sale_item_id"]),
                        "shown": row["crate_no"] is not None,
                    }
                )
        if attributed:
            logger.info("discovery: attributed %d purchased pick(s)", len(attributed))
        return attributed

    def _append_event(
        self,
        item_id: int,
        row: sqlite3.Row,
        kind: str,
        at: float | None = None,
        detail: str | None = None,
    ) -> None:
        """Append one row to discovery_events. Does NOT commit.

        Split out so place_in_crate() can put the promotion and its 'shown' event in
        a single transaction without duplicating the INSERT. The duplication would
        not be cosmetic: provider/provider_item_id are denormalized here so KAMP-655
        can still count an event whose item was later pruned, and their column
        defaults are '' -- a hand-rolled INSERT that forgot them would zero the
        digging-history stats with nothing to notice it.
        """
        self._conn.execute(
            "INSERT INTO discovery_events"
            " (item_id, provider, provider_item_id, kind, at, detail)"
            " VALUES (?, ?, ?, ?, ?, ?)",
            (
                item_id,
                row["provider"],
                row["provider_item_id"],
                kind,
                _time.time() if at is None else at,
                detail,
            ),
        )

    # ------------------------------------------------------------------
    # Crate assembly (KAMP-648)
    # ------------------------------------------------------------------

    def next_crate_no(self) -> int:
        """The number the next crate should take.

        COALESCE because MAX() over an empty table is NULL, not 0 -- the first crate
        must be 1 rather than None, which the CHECK constraint would reject anyway.
        """
        row = self._conn.execute(
            "SELECT COALESCE(MAX(crate_no), 0) + 1 AS n FROM discovery_items"
        ).fetchone()
        return int(row["n"])

    def latest_crate_no(self) -> int | None:
        """The most recent crate's number, or None if none has ever been built."""
        row = self._conn.execute(
            "SELECT MAX(crate_no) AS n FROM discovery_items"
        ).fetchone()
        return None if row["n"] is None else int(row["n"])

    def place_in_crate(self, item_id: int, crate_no: int, position: int) -> None:
        """Promote a buffered candidate into a crate slot and record it as shown.

        Both writes share one transaction. A slot collision must not leave a
        'shown' event behind for a record the user never saw -- that event is the
        ground truth KAMP-655 counts, and discovery_items.state is only a cache of
        it, so a stranded row is undetectable after the fact.

        Serialization is load-bearing rather than defensive: the partial unique
        index on (crate_no, position) is all that stops two concurrent builders
        from computing the same next_crate_no() and interleaving their slots. The
        single-build lock in the daemon is what keeps that from being reachable.

        Setting crate_no and position in one UPDATE satisfies the
        CHECK ((crate_no IS NULL) = (position IS NULL)) constraint.
        """
        row = self._conn.execute(
            "SELECT provider, provider_item_id FROM discovery_items WHERE id = ?",
            (item_id,),
        ).fetchone()
        if row is None:
            raise ValueError(f"no discovery item with id {item_id}")
        try:
            self._conn.execute(
                "UPDATE discovery_items SET crate_no = ?, position = ? WHERE id = ?",
                (crate_no, position, item_id),
            )
            # 'shown' maps to state 'fresh' (rank 0), so record_discovery_event's
            # state reconciliation would be a no-op here -- only the ledger write
            # is needed.
            self._append_event(item_id, row, "shown")
            self._conn.commit()
        except Exception:
            self._conn.rollback()
            raise

    def discovery_item(self, item_id: int) -> dict[str, Any] | None:
        """One discovery candidate by row id, or None.

        Deliberately not filtered on crate_no: a buffered row (KAMP-657) has art
        worth showing too, and restricting this to promoted rows would make the
        art proxy fail in a way that looks like a missing cover.
        """
        row = self._conn.execute(
            "SELECT id, provider, provider_item_id, item_url, artist, title,"
            "       art_url, crate_no, position, state"
            " FROM discovery_items WHERE id = ?",
            (item_id,),
        ).fetchone()
        return dict(row) if row is not None else None

    def crate_items(self, crate_no: int) -> list[dict[str, Any]]:
        """The cards of one crate, in slot order.

        Carries everything a card renders so the UI needs no second lookup, and
        parses seed_json here so every consumer sees the same shape. A malformed
        blob costs that card its structured provenance, not the whole snapshot --
        ``why`` is stored separately and still reads correctly.
        """
        rows = self._conn.execute(
            "SELECT id, provider, provider_item_id, item_url, artist, title,"
            "       art_url, label, release_date, criterion, why, seed_json,"
            "       crate_no, position, state, first_seen_at"
            " FROM discovery_items WHERE crate_no = ? ORDER BY position",
            (crate_no,),
        ).fetchall()
        out: list[dict[str, Any]] = []
        for row in rows:
            item = dict(row)
            raw = item.pop("seed_json", None)
            try:
                seed = json.loads(raw) if raw else {}
            except (ValueError, TypeError):
                seed = {}
            item["seed"] = seed if isinstance(seed, dict) else {}
            out.append(item)
        return out

    def in_library(
        self, provider_item_id: str, artist: str = "", title: str = ""
    ) -> bool:
        """True if the user already owns this album.

        Matches on bandcamp_collection.tralbum_id first -- the identity the discovery
        surfaces actually carry -- then falls back to a NOCASE (band_name, item_title)
        comparison for rows whose tralbum_id was never backfilled.

        Never matches on tracks_with_stats-derived columns: that view picks a
        preferred source at read time, so its file_path/sale_item_id are unstable as
        lookup keys (KAMP-552/554).
        """
        if provider_item_id:
            row = self._conn.execute(
                "SELECT 1 FROM bandcamp_collection WHERE tralbum_id = ? LIMIT 1",
                (str(provider_item_id),),
            ).fetchone()
            if row is not None:
                return True
        if artist and title:
            row = self._conn.execute(
                "SELECT 1 FROM bandcamp_collection"
                " WHERE band_name = ? COLLATE NOCASE"
                "   AND item_title = ? COLLATE NOCASE LIMIT 1",
                (artist, title),
            ).fetchone()
            if row is not None:
                return True
        return False

    # Owned albums that discovery can actually fetch from: the Bandcamp page URL
    # comes from the collection ledger, joined the same way _NAMED_ALBUM_FROM does
    # it. A seed with no album_url is useless to a fetcher, so these filter them
    # out at the source rather than making every caller remember to.
    _SEED_ALBUM_SELECT = """
            SELECT a.id, a.album_artist, a.album, bc.album_url, bc.tralbum_id,
                   a.last_played_at
            FROM albums a
            JOIN bandcamp_collection bc ON bc.sale_item_id = a.sale_item_id"""

    @staticmethod
    def _seed_album_rows(rows: "Sequence[Any]") -> list["SeedAlbum"]:
        return [
            SeedAlbum(
                album_id=int(r["id"]),
                album_artist=r["album_artist"],
                album=r["album"],
                album_url=r["album_url"],
                tralbum_id=r["tralbum_id"] or "",
                last_played_at=(
                    float(r["last_played_at"])
                    if r["last_played_at"] is not None
                    else None
                ),
            )
            for r in rows
            if r["album_url"]
        ]

    def recently_played_albums(
        self, days: int = 30, limit: int = 50
    ) -> list["SeedAlbum"]:
        """Return fetchable owned albums played within the last *days*.

        Ordered most-recent first. Note the source signal is written at track START
        (record_track_started), so "played" here means "began playing", not
        "listened through".

        Only albums with a Bandcamp ``album_url`` are returned: discovery seeds
        must be fetchable, and a local-only album has no page to read
        recommendations from.
        """
        cutoff = _time.time() - days * 86400
        rows = self._conn.execute(
            self._SEED_ALBUM_SELECT + """
            WHERE a.last_played_at IS NOT NULL AND a.last_played_at >= ?
            ORDER BY a.last_played_at DESC
            LIMIT ?
            """,
            (cutoff, limit),
        ).fetchall()
        return self._seed_album_rows(rows)

    def favorite_albums(self, limit: int = 50) -> list["SeedAlbum"]:
        """Return fetchable owned albums the user has favorited."""
        rows = self._conn.execute(
            self._SEED_ALBUM_SELECT + """
            WHERE a.favorite = 1
            ORDER BY a.last_track_added_at DESC
            LIMIT ?
            """,
            (limit,),
        ).fetchall()
        return self._seed_album_rows(rows)

    def favorite_artists_with_pages(self, limit: int = 25) -> list["SeedArtist"]:
        """Return artists the user has favorited an album by, with a fetchable page.

        ``bandcamp_collection`` stores no band URL, so the artist page is derived
        from the subdomain of an owned album's URL — ``https://<sub>.bandcamp.com``
        plus ``/music``. Albums on Bandcamp Pro custom domains yield no usable
        subdomain and are skipped; that is ~1% of a real collection, and those
        hosts would 422 through the Electron relay anyway.
        """
        rows = self._conn.execute(
            """
            SELECT a.album_artist AS name,
                   MIN(bc.album_url) AS album_url,
                   COUNT(*) AS owned_count
            FROM albums a
            JOIN bandcamp_collection bc ON bc.sale_item_id = a.sale_item_id
            WHERE a.favorite = 1 AND bc.album_url != ''
            GROUP BY a.album_artist COLLATE NOCASE
            ORDER BY owned_count DESC
            LIMIT ?
            """,
            (limit,),
        ).fetchall()
        out: list[SeedArtist] = []
        for r in rows:
            page = _artist_page_from_album_url(r["album_url"])
            if page:
                out.append(
                    SeedArtist(
                        name=r["name"],
                        artist_page=page,
                        owned_count=int(r["owned_count"]),
                    )
                )
        return out

    def albums_purchased_between(
        self, earliest: float, latest: float, limit: int = 25
    ) -> list["SeedAlbum"]:
        """Fetchable owned albums bought inside a window, newest purchase first.

        ``bandcamp_collection.added_at`` is Bandcamp's own ``purchased`` field
        rather than the time kamp synced, so a window around this date last year
        is a real anniversary (KAMP-658). Note the caller supplies the window: the
        clock stays out of here so the query is a pure range read.

        An album bought but never downloaded has no ``albums`` row and so is not
        returned — the same limitation every seed accessor has, since a seed the
        user does not own locally is still fetchable but is not a shelf fact.
        """
        rows = self._conn.execute(
            self._SEED_ALBUM_SELECT + """
            WHERE bc.added_at BETWEEN ? AND ?
            ORDER BY bc.added_at DESC
            LIMIT ?
            """,
            (earliest, latest, limit),
        ).fetchall()
        return self._seed_album_rows(rows)

    def played_artists_with_pages(
        self, limit: int = 25, owned_count: int | None = None
    ) -> list["SeedArtist"]:
        """Artists the user actually plays, most-played first, with a page (KAMP-658).

        The counterpart to :meth:`favorite_artists_with_pages`, which ranks by how
        many albums were *starred*. This ranks by ``artists.play_time`` — the
        accumulated seconds the user has spent on them — so it reaches an artist
        they play constantly and never got round to favouriting.

        ``owned_count`` here is the number of albums by them **in the Bandcamp
        collection**, not in the library as a whole, which is the same definition
        favorite_artists_with_pages uses. A criterion keying on "you only have the
        one" must word its clerk line to match that: a record bought elsewhere
        does not count.

        Pass *owned_count* to filter on it **inside the query**, and that is not a
        convenience (KAMP-690). Filtering the returned list instead applies the
        LIMIT first, so "the twenty artists you play most who you own one album
        by" silently became "however many of your twenty most-played artists
        happen to own-count one" — four, on a library holding 235 of them. The
        LIMIT then means what it says.

        Joined through ``albums.artist_id`` rather than by name — the column is
        FK'd to ``artists.id`` and backfilled at index time, so it is the
        authoritative link and avoids a second COLLATE NOCASE name match.
        """
        having = "" if owned_count is None else "HAVING owned_count = :owned"
        rows = self._conn.execute(
            f"""
            SELECT ar.name       AS name,
                   ar.play_time  AS play_time,
                   MIN(bc.album_url) AS album_url,
                   COUNT(*)      AS owned_count
            FROM albums a
            JOIN bandcamp_collection bc ON bc.sale_item_id = a.sale_item_id
            JOIN artists ar ON ar.id = a.artist_id
            WHERE bc.album_url != '' AND ar.play_time > 0
            GROUP BY ar.id
            {having}
            ORDER BY ar.play_time DESC
            LIMIT :limit
            """,
            {"limit": limit, "owned": owned_count},
        ).fetchall()
        out: list[SeedArtist] = []
        for r in rows:
            page = _artist_page_from_album_url(r["album_url"])
            if page:
                out.append(
                    SeedArtist(
                        name=r["name"],
                        artist_page=page,
                        owned_count=int(r["owned_count"]),
                        play_time=float(r["play_time"]),
                    )
                )
        return out

    def taste_genres(self, limit: int = 25) -> list[tuple[str, int]]:
        """Return (genre, track_count) across the library, most common first.

        Unions the canonical track_genres with the Bandcamp per-album keyword cache.
        The keywords are read directly and unconditionally: they are only promoted
        into track_genres when tagging.bandcamp_genres is enabled AND only on an
        album's first index, so a config-gated read here would make a user's taste
        invisible purely because a tagging preference is off.

        Keywords are parsed in Python rather than with SQLite's JSON1 functions --
        JSON1 is used nowhere else in this codebase, and dev (SQLite 3.51) and CI
        (Python 3.11's older SQLite) disagree often enough that a JSON1 query here
        would be unverifiable locally.
        """
        counts: dict[str, int] = {}
        display: dict[str, str] = {}

        for r in self._conn.execute("""
            SELECT g.name AS name, COUNT(*) AS n
            FROM track_genres tg JOIN genres g ON g.id = tg.genre_id
            GROUP BY g.id
            """).fetchall():
            key = r["name"].casefold()
            counts[key] = counts.get(key, 0) + int(r["n"])
            display.setdefault(key, r["name"])

        for r in self._conn.execute(
            "SELECT keywords FROM bandcamp_collection"
            " WHERE keywords IS NOT NULL AND keywords != ''"
        ).fetchall():
            try:
                tags = json.loads(r["keywords"])
            except (json.JSONDecodeError, TypeError):
                continue
            if not isinstance(tags, list):
                continue
            for tag in tags:
                if not isinstance(tag, str) or not tag.strip():
                    continue
                key = tag.strip().casefold()
                counts[key] = counts.get(key, 0) + 1
                display.setdefault(key, tag.strip())

        ranked = sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))
        return [(display[k], n) for k, n in ranked[:limit]]

    def taste_labels(
        self, min_albums: int = 2, limit: int = 25
    ) -> list[tuple[str, int]]:
        """Return (label, album_count) for labels with at least *min_albums* owned.

        Grouped NOCASE because albums.label is unnormalized free text with no alias
        table -- "Ghostly" and "ghostly" are one label. The display casing is
        whichever spelling SQLite happens to surface for the group; harmless here,
        since this feeds seed selection rather than anything canonical.
        """
        rows = self._conn.execute(
            """
            SELECT label, COUNT(*) AS n
            FROM albums
            WHERE label IS NOT NULL AND TRIM(label) != ''
            GROUP BY label COLLATE NOCASE
            HAVING COUNT(*) >= ?
            ORDER BY n DESC, label
            LIMIT ?
            """,
            (min_albums, limit),
        ).fetchall()
        return [(r["label"], int(r["n"])) for r in rows]

    def collection_purchase_dates(self) -> list[tuple[str, float]]:
        """Return (tralbum_id, added_at) for owned albums with a known purchase date."""
        rows = self._conn.execute(
            "SELECT tralbum_id, added_at FROM bandcamp_collection"
            " WHERE tralbum_id != '' AND added_at > 0 ORDER BY added_at DESC"
        ).fetchall()
        return [(r["tralbum_id"], float(r["added_at"])) for r in rows]

    # ------------------------------------------------------------------
    # Settings (application configuration)
    # ------------------------------------------------------------------

    def get_setting(self, key: str) -> str | None:
        """Return the stored value for *key*, or None if absent."""
        row = self._conn.execute(
            "SELECT value FROM settings WHERE key = ?", (key,)
        ).fetchone()
        return row["value"] if row else None

    def set_setting(self, key: str, value: str) -> None:
        """Persist a config key/value, replacing any existing row."""
        self._conn.execute(
            """
            INSERT INTO settings (key, value) VALUES (?, ?)
            ON CONFLICT(key) DO UPDATE SET value = excluded.value
            """,
            (key, value),
        )
        self._conn.commit()

    def get_all_settings(self) -> dict[str, str]:
        """Return all stored config key/value pairs."""
        rows = self._conn.execute("SELECT key, value FROM settings").fetchall()
        return {r["key"]: r["value"] for r in rows}

    def upsert_track(self, track: Track) -> None:
        """Insert or replace a single track record keyed on file_path."""
        self.upsert_many([track])

    def upsert_many(self, tracks: list[Track]) -> None:
        """Insert or replace multiple tracks in a single transaction.

        Wrapped in rollback discipline: a mid-flight failure (FK violation, a
        locked database after the busy timeout, disk error) must not leave the
        partial writes uncommitted on this thread-local connection, or the next
        unrelated commit() would flush them (the KAMP-527 deferred-commit bug,
        also fixed in remove_download).
        """
        if not tracks:
            return
        try:
            self._upsert_many(tracks)
        except Exception:
            self._conn.rollback()
            self._drop_review_notice()
            raise

    def _upsert_many(self, tracks: list[Track]) -> None:
        """Body of upsert_many; see the wrapper for rollback discipline."""
        # KAMP-789: take the write lock BEFORE reading which uris already have a
        # track. sqlite3 only opens a transaction at the first DML, so for a
        # blank-album batch (no album/artist INSERT in step 1) the id_map SELECT
        # ran outside any transaction: two concurrent scans both saw "uri
        # unknown", both INSERTed a tracks row, and the second source upsert
        # re-pointed the uri at its own row, stranding the first as a source-less
        # ghost. BEGIN IMMEDIATE (not a scan-level lock) covers every caller:
        # the scanner, the Bandcamp syncer and anything else that upserts.
        if not self._conn.in_transaction:
            self._conn.execute("BEGIN IMMEDIATE")
        named = [t for t in tracks if t.album]

        # KAMP-523: resolve Bandcamp provenance up front. A track carrying a
        # KAMP_SALE_ITEM_ID tag (written by the download pipeline) links to its
        # album by *identity*, never by the fragile (album_artist, album) string
        # match — so a downloaded album re-attaches to its streaming origin even
        # when the tagger rewrote the names beyond whitespace/case. Only ids that
        # are actually present in bandcamp_collection are trusted (a stale tag on
        # a file the user moved elsewhere falls back to the string match, and the
        # FK on albums.sale_item_id can never be violated).
        # ALL tracks, not just `named`: a standalone single ships with no album
        # tag (album == ""), so it is excluded from `named` — but it still
        # carries a provenance stamp and must re-attach to its streaming origin
        # by identity (KAMP-523 single case). Its empty album just means it links
        # to an *existing* album row rather than minting one.
        prov_sids = {t.sale_item_id for t in tracks if t.sale_item_id}
        valid_sids: set[str] = set()
        existing_album_by_sid: dict[str, int] = {}
        if prov_sids:
            sid_list = list(prov_sids)
            sid_ph = ",".join("?" * len(sid_list))
            valid_sids = {
                r[0]
                for r in self._conn.execute(
                    "SELECT sale_item_id FROM bandcamp_collection"
                    f" WHERE sale_item_id IN ({sid_ph})",
                    sid_list,
                ).fetchall()
            }
            for r in self._conn.execute(
                f"SELECT id, sale_item_id FROM albums WHERE sale_item_id IN ({sid_ph})",
                sid_list,
            ).fetchall():
                # setdefault: the partial UNIQUE index makes this at most one row
                # per id post-migration; if an un-healed fork still has two, the
                # lowest id wins deterministically.
                existing_album_by_sid.setdefault(r["sale_item_id"], r["id"])

        def _provenanced(t: Track) -> bool:
            return bool(t.sale_item_id) and t.sale_item_id in valid_sids

        # A provenanced track whose album already exists by identity must NOT
        # spawn a name-keyed album row — that duplicate album (and its duplicate
        # artist row) is exactly the fork this ticket prevents.
        def _needs_name_album(t: Track) -> bool:
            return not (_provenanced(t) and t.sale_item_id in existing_album_by_sid)

        # Step 1: upsert parent album rows for named albums. INSERT OR IGNORE so
        # existing album metadata (e.g. favorite flag) is never overwritten here.
        seen: set[tuple[str, str]] = set()
        album_params: list[
            tuple[str, str, str, int, str, str, str, str, float | None]
        ] = []
        for t in named:
            if not _needs_name_album(t):
                continue
            key = (t.album_artist.lower(), t.album.lower())
            if key not in seen:
                seen.add(key)
                album_params.append(
                    (
                        t.album_artist,
                        t.album,
                        t.release_date,
                        int(t.embedded_art),
                        t.mb_release_id,
                        t.genre,
                        t.label,
                        t.source,
                        t.date_added,
                    )
                )
        if album_params:
            # Ensure each album_artist has an artists row before inserting albums.
            artist_names = list(
                {p[0] for p in album_params if p[0] and p[0] != "Various Artists"}
            )
            # Also ensure track-level artists from Various Artists albums have rows.
            va_track_artists = list(
                {
                    t.artist
                    for t in named
                    if t.album_artist == "Various Artists" and t.artist
                }
            )
            all_artist_names = list(set(artist_names + va_track_artists))
            self._conn.executemany(
                "INSERT OR IGNORE INTO artists (name) VALUES (?)",
                [(n,) for n in all_artist_names],
            )
            self._conn.executemany(
                """
                INSERT OR IGNORE INTO albums
                    (album_artist, album, release_date, embedded_art, mb_release_id,
                     genre, label, source, date_added)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                album_params,
            )
            # Wire artist_id on any albums rows that are missing it. The name match
            # is COLLATE NOCASE (KAMP-545): with the case-insensitive artists index,
            # a differently-cased album_artist resolves to the single canonical
            # artist row instead of failing the BINARY compare and leaving
            # artist_id NULL (which would orphan the album from every artist filter).
            self._conn.execute("""
                UPDATE albums SET artist_id = (
                    SELECT id FROM artists WHERE name = album_artist COLLATE NOCASE
                )
                WHERE artist_id IS NULL
                """)

        # Step 2 (KAMP-552): upsert track rows keyed on track_sources.uri, not the
        # dropped tracks.file_path. Dedupe the incoming batch by canonical uri (last
        # wins, matching the old ON CONFLICT), resolve which uris already have a
        # track via their source row, INSERT brand-new tracks one at a time to
        # capture the id, and UPDATE the rest by id. The old
        # `excluded.file_path LIKE 'bandcamp://%'` streaming-field preservation
        # becomes a local-vs-stream split (kind from _derive_source_fields), since
        # without ON CONFLICT there is no `excluded` pseudo-row.
        by_uri: dict[str, Track] = {}
        for t in tracks:
            by_uri[_canonical_track_uri(t.file_path)] = t
        id_map: dict[str, int] = {}
        uri_list = list(by_uri)
        if uri_list:
            uri_ph = ",".join("?" * len(uri_list))
            for r in self._conn.execute(
                f"SELECT uri, track_id FROM track_sources WHERE uri IN ({uri_ph})",
                uri_list,
            ).fetchall():
                id_map[r["uri"]] = r["track_id"]

        existing_local: list[tuple[int, Track]] = []
        existing_stream: list[tuple[int, Track]] = []
        # KAMP-586: (track_id, genre_names) to write into the normalized
        # track_genres table. A directly-constructed Track carries genre but an
        # empty genres list, so bridge from the scalar; the readers populate
        # genres from the file's native multi-value tag.
        genre_writes: list[tuple[int, list[str]]] = []

        def _genre_names(t: Track) -> list[str]:
            return t.genres if t.genres else ([t.genre] if t.genre.strip() else [])

        # KAMP-840: uris this upsert inserts a track for (uri -> new id).
        new_ids: dict[str, int] = {}
        for uri, t in by_uri.items():
            _u, kind, _prov, _pid = _derive_source_fields(
                t.file_path, t.source, t.sale_item_id
            )
            if uri in id_map:
                is_stream = kind == "stream"
                bucket = existing_stream if is_stream else existing_local
                bucket.append((id_map[uri], t))
                names = _genre_names(t)
                # Stream re-sync: skip an empty incoming list to preserve a
                # user's genre edits, mirroring genre=COALESCE(NULLIF(?,'')).
                if not (is_stream and not names):
                    genre_writes.append((id_map[uri], names))
            else:
                cur = self._conn.execute(
                    "INSERT INTO tracks"
                    " (title, artist, album_artist, album, release_date,"
                    "  track_number, disc_number, mb_release_id, mb_recording_id,"
                    f"  date_added, genre, label, {', '.join(DETAIL_FIELDS)})"
                    " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?"
                    f"{', ?' * len(DETAIL_FIELDS)})",
                    (*_track_to_params(t), *_detail_params(t)),
                )
                id_map[uri] = cur.lastrowid  # type: ignore[assignment]
                new_ids[uri] = id_map[uri]
                genre_writes.append((id_map[uri], _genre_names(t)))
        # KAMP-838: remember which album each re-read local track belonged to,
        # before Step 3 re-links it. A tag edit that merges a split album moves
        # tracks to another row; the album they left needs its aggregates
        # recomputed, or, once empty, removing (it would list as a 0-track card).
        prior_album_of = self._album_ids_of([tid for tid, _t in existing_local])
        # KAMP-840: the tag values of the tracks this upsert re-reads, before it
        # writes them, so the provenance step can tell which fields changed.
        uris_of: dict[int, list[str]] = {}
        for uri, tid in id_map.items():
            if uri not in new_ids:
                uris_of.setdefault(tid, []).append(uri)
        tags_before = self._tag_values(list(uris_of), TAG_FIELDS)
        # Identity/catalog fields, positional for both UPDATE batches (id last).
        _upd = lambda tid, t: (
            t.title,
            t.artist,
            t.album_artist,
            t.album,
            t.release_date,
            t.track_number,
            t.disc_number,
            t.mb_release_id,
            t.mb_recording_id,
            t.genre,
            t.label,
            tid,
        )
        if existing_local:
            # Local re-scan: overwrite every catalog field (date_added / last_played
            # intentionally untouched — original scan date and record_played() own them).
            self._conn.executemany(
                "UPDATE tracks SET title=?, artist=?, album_artist=?, album=?,"
                " release_date=?, track_number=?, disc_number=?, mb_release_id=?,"
                " mb_recording_id=?, genre=?, label=?,"
                f" {', '.join(f'{n}=?' for n in DETAIL_FIELDS)} WHERE id=?",
                [
                    (*_upd(tid, t)[:-1], *_detail_params(t), tid)
                    for tid, t in existing_local
                ],
            )
        if existing_stream:
            # Streaming re-sync: preserve user-edited release_date/genre/label when the
            # incoming Bandcamp value is empty (Bandcamp never sends these fields).
            # The detail columns are left out (KAMP-737's rule): a stream knows none
            # of them, and the row may hold what its downloaded file says.
            self._conn.executemany(
                "UPDATE tracks SET title=?, artist=?, album_artist=?, album=?,"
                " release_date=COALESCE(NULLIF(?,''), release_date),"
                " track_number=?, disc_number=?, mb_release_id=?, mb_recording_id=?,"
                " genre=COALESCE(NULLIF(?,''), genre),"
                " label=COALESCE(NULLIF(?,''), label) WHERE id=?",
                [_upd(tid, t) for tid, t in existing_stream],
            )

        # KAMP-586: sync the normalized genres/track_genres tables. Must run
        # before Step 4 (_refresh_album_aggregates reads track_genres for the
        # album genre union). _set_track_genres also rewrites the denormalized
        # tracks.genre to its canonical "; "-joined form.
        for tid, names in genre_writes:
            self._set_track_genres(tid, names)

        # Step 3: assign album_id on the track rows we just inserted/updated.
        file_paths = [_canonical_track_uri(t.file_path) for t in named]

        # Step 3a (KAMP-523): link provenanced tracks by identity. Resolve each
        # trusted sale_item_id to its album — adopting the existing streaming
        # album where present, else stamping the id onto the newly-created
        # name-keyed row so the download and its origin share one album row.
        prov_paths: set[str] = set()
        prov_album_ids: set[int] = set()
        if valid_sids:
            prov_targets: dict[str, int] = {}
            for sid in prov_sids & valid_sids:
                if sid in existing_album_by_sid:
                    prov_targets[sid] = existing_album_by_sid[sid]
                    continue
                # No album carries this id yet. We can only mint/adopt one from a
                # track that HAS a name; a nameless single (album == "") with no
                # existing album row is left unlinked rather than creating a blank
                # album — in practice its streaming origin row already exists.
                rep = next(
                    (t for t in tracks if t.sale_item_id == sid and t.album), None
                )
                if rep is None:
                    continue
                # Stamp the id onto the just-inserted name-keyed row (or an
                # existing un-provenanced local row with the same names).
                self._conn.execute(
                    "UPDATE albums SET sale_item_id = ?"
                    " WHERE album_artist = ? COLLATE NOCASE"
                    "   AND album        = ? COLLATE NOCASE"
                    "   AND (sale_item_id IS NULL OR sale_item_id = ?)",
                    (sid, rep.album_artist, rep.album, sid),
                )
                row = self._conn.execute(
                    "SELECT id FROM albums WHERE sale_item_id = ?", (sid,)
                ).fetchone()
                if row is not None:
                    prov_targets[sid] = row["id"]
            # Link every provenanced track (named or nameless) to its album by id.
            for t in tracks:
                if not (_provenanced(t) and t.sale_item_id in prov_targets):
                    continue
                fp = _canonical_track_uri(t.file_path)
                prov_paths.add(fp)
                prov_album_ids.add(prov_targets[t.sale_item_id])
                self._conn.execute(
                    "UPDATE tracks SET album_id = ? WHERE id = ?",
                    (prov_targets[t.sale_item_id], id_map[fp]),
                )

        # Step 3a' removed (KAMP-552): track-level provenance for standalone singles
        # is recorded on track_sources.provider_item_id now (written by Step 5 via
        # _derive_source_fields), not the dropped tracks.sale_item_id column.

        # Step 3b: link the remaining (un-provenanced) tracks by name. TRIM on
        # both sides folds the leading/trailing-whitespace divergence that used
        # to fork albums (belt-and-suspenders behind the identity link above).
        plain_ids = [id_map[fp] for fp in file_paths if fp not in prov_paths]
        if plain_ids:
            placeholders = ",".join("?" * len(plain_ids))
            self._conn.execute(
                f"""
                UPDATE tracks SET album_id = (
                    SELECT a.id FROM albums a
                    WHERE TRIM(a.album_artist) = TRIM(tracks.album_artist) COLLATE NOCASE
                      AND TRIM(a.album)        = TRIM(tracks.album)        COLLATE NOCASE
                )
                WHERE id IN ({placeholders})
                  AND album != ''
                """,
                plain_ids,
            )

        # Step 3c (KAMP-529): attach un-provenanced loose local singles. A
        # standalone single's local file has an empty album tag, so Step 3b
        # skips it (album != '') and it has no album row to sid-link — it lingers
        # as a loose track duplicating the streaming single. Re-link it to its
        # streaming single-album by identity (local.title == the single-album's
        # album field). Shared with the v42 migration via one helper.
        single_ids = [
            id_map[_canonical_track_uri(t.file_path)]
            for t in tracks
            if t.source == "local"
            and not t.album.strip()
            and t.album_artist.strip()
            and t.title.strip()
            and not _provenanced(t)
        ]
        touched_from_singles = self._attach_loose_local_singles(single_ids)

        # KAMP-840: record where the values came from. After every write to
        # the tag columns above (Step 2, the genre rewrite, the single attach)
        # and before Step 6, whose merges carry the new rows' sources.
        changed = self._record_scanned_tag_sources(new_ids, tags_before, uris_of)
        # KAMP-841: a member track whose tag state moved makes its review
        # stale, unless its own review's undo wrote exactly this. Only tracks
        # with a hashed field changed: an mtime-only rescan (changed empty)
        # and a genre-only change run no statement against the review tables.
        self._note_review_tag_changes(
            [t for t, names in changed.items() if set(names) & _REVIEW_HASHED],
            honour_expected=True,
        )

        # Step 4: collect the touched album ids (refresh is deferred to after Step 5,
        # below). Include albums reached only through provenance linking
        # (prov_album_ids) and single re-linking (touched_from_singles) — a nameless
        # single's target album is not in file_paths (built from named), yet its
        # source/aggregates must be recomputed now that a local track attached to it.
        # The aggregate refresh must run AFTER track_sources is populated (Step 5):
        # _refresh_album_aggregates derives the album's art/source from the
        # tracks_with_stats view, which reads track_sources (KAMP-539) — refreshing
        # first would resolve every new track to source-less type defaults.
        touched_album_ids: set[int] = set(prov_album_ids) | touched_from_singles
        if file_paths:
            named_ids = [id_map[fp] for fp in file_paths]
            all_placeholders = ",".join("?" * len(named_ids))
            touched_album_ids.update(
                r[0]
                for r in self._conn.execute(
                    f"SELECT DISTINCT album_id FROM tracks"
                    f" WHERE id IN ({all_placeholders}) AND album_id IS NOT NULL",
                    named_ids,
                ).fetchall()
            )

        # Step 5 (KAMP-540/539): keep the canonical child tables in sync. Every
        # upserted track gets a refreshed track_sources row whose per-source
        # columns come from the incoming Track (NOT read back from the tracks row,
        # so the tracks per-source columns can be dropped in 539) and, if it has
        # none yet, a default track_stats row (INSERT OR IGNORE so a re-scan never
        # resets favorite/play_count; a brand-new track starts at 0/0/NULL).
        # KAMP-552: the track_id comes from id_map (resolved/inserted in Step 2), so
        # this no longer reads it back through the dropped tracks.file_path.
        src_params: list[tuple[Any, ...]] = []
        stats_params: list[tuple[int]] = []
        for uri, t in by_uri.items():
            _uri, kind, provider, provider_item_id = _derive_source_fields(
                t.file_path, t.source, t.sale_item_id
            )
            tid = id_map[uri]
            src_params.append(
                (
                    tid,
                    kind,
                    provider,
                    provider_item_id,
                    uri,
                    t.ext,
                    t.duration,
                    int(t.embedded_art),
                    t.file_mtime,
                    int(t.is_available),
                    t.stream_url,
                    t.stream_url_expires_at,
                )
            )
            stats_params.append((tid,))
        if src_params:
            self._conn.executemany(
                "INSERT INTO track_sources"
                " (track_id, kind, provider, provider_item_id, uri, ext, duration,"
                "  embedded_art, file_mtime, is_available, stream_url,"
                "  stream_url_expires_at)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)"
                " ON CONFLICT(uri) DO UPDATE SET"
                # track_id is deliberately NOT updated: id_map already resolved
                # each existing uri to its own track, so re-pointing only ever
                # fired in the concurrent-insert race (KAMP-789), where it
                # stranded the loser's tracks row without a source.
                "   kind = excluded.kind,"
                "   provider = excluded.provider,"
                "   provider_item_id = excluded.provider_item_id,"
                "   ext = excluded.ext, duration = excluded.duration,"
                "   embedded_art = excluded.embedded_art,"
                "   file_mtime = excluded.file_mtime,"
                "   is_available = excluded.is_available,"
                # Preserve a cached CDN URL when the incoming row has none — a
                # metadata re-index (fetch_album_tracks never populates stream_url)
                # must not wipe it (mirrors the pre-539 tracks upsert COALESCE).
                "   stream_url = COALESCE(excluded.stream_url, stream_url),"
                "   stream_url_expires_at ="
                "     COALESCE(excluded.stream_url_expires_at, stream_url_expires_at)",
                src_params,
            )
            self._conn.executemany(
                "INSERT OR IGNORE INTO track_stats"
                " (track_id, favorite, play_count, last_played)"
                " VALUES (?, 0, 0, NULL)",
                stats_params,
            )
            # Step 6 (KAMP-541): attach a newly-scanned file to its existing
            # canonical track (merging the fork) instead of leaving a duplicate
            # streaming+local pair. No-op when there is no stream-only sibling.
            self._reconcile_scanned_tracks(list(by_uri))

        # Step 4 (deferred from above): now that track_sources is populated,
        # recompute the touched albums' denormalized aggregates (art/source/counts),
        # which _refresh_album_aggregates derives from the tracks_with_stats view.
        # KAMP-838: the albums re-read tracks came from count as touched, but
        # only while they still hold a track. The aggregates over zero tracks
        # are NULL, and release_date/embedded_art/play_count_avg are NOT NULL,
        # so refreshing an emptied album raises and rolls back the whole upsert.
        touched_album_ids |= set(prior_album_of.values())
        populated = self._album_ids_with_tracks(touched_album_ids)
        if populated:
            self._refresh_album_aggregates(sorted(populated))
        self._prune_albums_emptied_by_move(
            set(prior_album_of.values()) - populated, prior_album_of
        )
        # KAMP-841: a track that joined a reviewed album (a new one, or one
        # retagged into it) makes the stored evidence wrong. After Step 6, so
        # a download merged into its stream sibling doesn't count as growth.
        joined = list(new_ids.values()) + [
            t for t, names in changed.items() if {"album", "album_artist"} & set(names)
        ]
        if joined:
            self._check_review_growth(self._album_ids_of(joined).values())

        # Rebuild the FTS index so new/updated tracks are immediately searchable.
        self._rebuild_fts()
        self._conn.commit()
        self._flush_review_notice()
        if self.on_fields_changed:
            self.on_fields_changed(
                {
                    "track.artist",
                    "track.album",
                    "track.genre",
                    "track.source",
                    "track.year",
                }
            )

    def _refresh_album_aggregates(self, album_ids: list[int]) -> None:
        """Recompute denormalized album columns from the album's tracks.

        Refreshes source/art/counts/dates and backfills sale_item_id from
        bandcamp_collection. Shared by upsert_many Step 4 and the v42
        single-attach migration: without this an album whose source was
        'bandcamp' keeps reading as remote after a local track attaches, so the
        grid never reflects the newly-owned copy.
        """
        if not album_ids:
            return
        id_placeholders = ",".join("?" * len(album_ids))
        self._conn.execute(
            f"""
            UPDATE albums SET
                embedded_art   = (SELECT MAX(t.embedded_art)  FROM tracks_with_stats t WHERE t.album_id = albums.id),
                date_added     = (SELECT MIN(t.date_added)    FROM tracks t WHERE t.album_id = albums.id),
                last_played_at = (SELECT MAX(t.last_played)   FROM tracks_with_stats t WHERE t.album_id = albums.id),
                art_version    = (SELECT MAX(CASE WHEN t.source = 'local' THEN t.file_mtime END)
                                  FROM tracks_with_stats t WHERE t.album_id = albums.id),
                play_count_avg = (SELECT CAST(SUM(t.play_count) AS REAL) / COUNT(*)
                                  FROM tracks_with_stats t WHERE t.album_id = albums.id),
                source         = {_ALBUM_SOURCE_SUBQUERY},
                release_date   = (SELECT MAX(t.release_date)   FROM tracks t WHERE t.album_id = albums.id),
                genre          = COALESCE((SELECT GROUP_CONCAT(name, '; ') FROM
                                    (SELECT DISTINCT g.name FROM track_genres tg
                                       JOIN genres g ON g.id = tg.genre_id
                                       JOIN tracks t ON t.id = tg.track_id
                                     WHERE t.album_id = albums.id ORDER BY g.name COLLATE NOCASE)), ''),
                label          = (SELECT MAX(t.label)          FROM tracks t WHERE t.album_id = albums.id),
                mb_release_id  = (SELECT MAX(t.mb_release_id)  FROM tracks t WHERE t.album_id = albums.id)
            WHERE id IN ({id_placeholders})
            """,
            album_ids,
        )
        # Backfill sale_item_id from bandcamp_collection for albums that were just
        # inserted without it. Covers the streaming-sync order where
        # upsert_collection_item fires before upsert_many, so the UPDATE inside
        # upsert_collection_item is a no-op (no albums row yet at that point).
        self._conn.execute(
            f"""
            UPDATE albums SET sale_item_id = (
                SELECT bc.sale_item_id FROM bandcamp_collection bc
                WHERE bc.band_name  = albums.album_artist COLLATE NOCASE
                  AND bc.item_title = albums.album        COLLATE NOCASE
                LIMIT 1
            )
            WHERE id IN ({id_placeholders})
              AND sale_item_id IS NULL
            """,
            album_ids,
        )

    def tracks_without_details(self) -> list[tuple[int, Path]]:
        """(track id, file) for file tracks with a detail column never read."""
        never_read = " OR ".join(f"t.{name} IS NULL" for name in DETAIL_FIELDS)
        return [
            (r["id"], Path(r["uri"]))
            for r in self._conn.execute(
                "SELECT t.id, s.uri FROM tracks t"
                " JOIN track_sources s ON s.track_id = t.id AND s.kind = 'file'"
                f" WHERE {never_read} ORDER BY s.is_available DESC, s.id"
            )
        ]

    def fill_missing_details(self, tracks: "Mapping[int, Track]") -> None:
        """Write each track's detail fields where the column is still NULL.

        Only there: a value set since (an edit, a scan in another process) is
        newer than what was read. No provenance is recorded, because a file's
        own value is import and a missing row says so.
        """
        fills = ", ".join(f"{name} = COALESCE({name}, ?)" for name in DETAIL_FIELDS)
        self._conn.executemany(
            f"UPDATE tracks SET {fills} WHERE id = ?",
            [(*_detail_params(t), tid) for tid, t in tracks.items()],
        )
        self._conn.commit()

    def _album_ids_of(self, track_ids: list[int]) -> dict[int, int]:
        """Map each of *track_ids* that is linked to an album to its album id."""
        if not track_ids:
            return {}
        ph = ",".join("?" * len(track_ids))
        return {
            r["id"]: r["album_id"]
            for r in self._conn.execute(
                f"SELECT id, album_id FROM tracks"
                f" WHERE id IN ({ph}) AND album_id IS NOT NULL",
                track_ids,
            ).fetchall()
        }

    def _album_ids_with_tracks(self, album_ids: set[int]) -> set[int]:
        """The subset of *album_ids* that at least one track still links to."""
        if not album_ids:
            return set()
        ids = sorted(album_ids)
        ph = ",".join("?" * len(ids))
        return {
            r[0]
            for r in self._conn.execute(
                f"SELECT DISTINCT album_id FROM tracks WHERE album_id IN ({ph})", ids
            ).fetchall()
        }

    def _prune_albums_emptied_by_move(
        self, album_ids: set[int], prior_album_of: dict[int, int]
    ) -> None:
        """Delete the local albums a re-link just emptied (KAMP-838).

        Scoped to *album_ids* (albums that lost their last track in this
        upsert), not a library-wide sweep, so an upsert never removes a row
        it didn't empty. Runs inside the caller's transaction.

        Same guard as ``prune_empty_albums``: a ``sale_item_id`` row may
        legitimately have no tracks and is kept. The album's ``favorite`` is
        the one piece of user data on a local album row (track favorites and
        play counts sit on the track rows, which moved). It is carried to the
        album that took *all* of the emptied album's tracks; when they went
        to more than one album, choosing one would be a guess and deleting
        the row would drop the favorite, so that row is kept.
        """
        for album_id in sorted(album_ids):
            row = self._conn.execute(
                "SELECT favorite, sale_item_id FROM albums WHERE id = ?"
                " AND NOT EXISTS (SELECT 1 FROM tracks WHERE album_id = albums.id)",
                (album_id,),
            ).fetchone()
            if row is None or row["sale_item_id"] is not None:
                continue
            if row["favorite"]:
                moved = [tid for tid, aid in prior_album_of.items() if aid == album_id]
                targets = set(self._album_ids_of(moved).values())
                if len(targets) != 1:
                    logger.info(
                        "Kept emptied favorite album %d: its tracks went to %d albums",
                        album_id,
                        len(targets),
                    )
                    continue
                self._conn.execute(
                    "UPDATE albums SET favorite = 1 WHERE id = ?", (targets.pop(),)
                )
            self._conn.execute("DELETE FROM albums WHERE id = ?", (album_id,))
            logger.info("Removed album %d: a tag edit moved all its tracks", album_id)

    def _attach_loose_local_singles(
        self, track_ids: "list[int] | None" = None
    ) -> set[int]:
        """Attach un-provenanced loose local singles to their streaming single-album (KAMP-529).

        A standalone Bandcamp single's local file carries an empty album tag, so
        the (album_artist, album) name-match in ``_upsert_many`` (Step 3b) skips
        it and it has no album row to sid-link — it lingers as a loose track that
        duplicates the streaming single kamp indexes for the same purchase. The
        streaming single is a 1-track album whose ``album`` field equals the item
        title, so the match key already lives there: ``local.title`` ==
        ``streaming_single_album.album``.

        Attach only on an *unambiguous* identity match: non-empty
        album_artist/title, the streaming side is a genuine 1-track ``bandcamp``
        single, and exactly one candidate exists on each side of the
        (album_artist, title) pair — otherwise skip and log. ``sale_item_id`` is
        deliberately NOT stamped on the local row: the album already carries it,
        and stamping a never-downloaded row would create a second claimant for
        the KAMP-523 download re-attach path. Shared by the scan path and the v42
        migration so the two never drift.

        When *track_ids* is given, only those local rows are considered (scan
        path); ``None`` scans every loose local single (one-shot migration).
        Idempotent: an attached single gains an album_id and drops out of the
        candidate set. Returns the set of album_ids that gained a track.
        """
        params: list[Any] = []
        scope = ""
        if track_ids is not None:
            if not track_ids:
                return set()
            # KAMP-552: scope by the just-upserted track ids (from id_map), not the
            # dropped tracks.file_path. track_sources rows do not exist yet at this
            # point in upsert_many (Step 5 populates them), so id is the only key.
            scope = f" AND t.id IN ({','.join('?' * len(track_ids))})"
            params = list(track_ids)
        candidates = self._conn.execute(
            f"""
            SELECT t.id, t.album_artist, t.title
            FROM tracks t
            WHERE {_eff_source("t")} = 'local'
              AND t.album_id IS NULL
              AND TRIM(t.album) = ''
              AND TRIM(t.album_artist) != ''
              AND TRIM(t.title) != ''
              {scope}
            """,
            params,
        ).fetchall()

        touched: set[int] = set()
        for c in candidates:
            # Ambiguity guard (DB-wide, not batch-scoped): more than one loose
            # local single sharing this (album_artist, title) is not safe to
            # auto-attach — leave all of them untouched.
            local_dupes = self._conn.execute(
                f"""
                SELECT COUNT(*) FROM tracks
                WHERE {_eff_source("tracks")} = 'local' AND album_id IS NULL
                  AND TRIM(album) = ''
                  AND TRIM(album_artist) = TRIM(?) COLLATE NOCASE
                  AND TRIM(title)        = TRIM(?) COLLATE NOCASE
                """,
                (c["album_artist"], c["title"]),
            ).fetchone()[0]
            if local_dupes != 1:
                logger.info(
                    "KAMP-529 single-attach: skipping ambiguous local single"
                    " (%s - %s): %d loose candidates",
                    c["album_artist"],
                    c["title"],
                    local_dupes,
                )
                continue
            # Streaming single-album: exactly one track, a bandcamp row, whose
            # album equals this single's title under the same artist.
            matches = self._conn.execute(
                f"""
                SELECT a.id FROM albums a
                WHERE TRIM(a.album_artist) = TRIM(?) COLLATE NOCASE
                  AND TRIM(a.album)        = TRIM(?) COLLATE NOCASE
                  AND (SELECT COUNT(*) FROM tracks x WHERE x.album_id = a.id) = 1
                  AND EXISTS (
                        SELECT 1 FROM tracks x
                        WHERE x.album_id = a.id AND {_eff_source("x")} = 'bandcamp'
                      )
                """,
                (c["album_artist"], c["title"]),
            ).fetchall()
            if len(matches) != 1:
                if len(matches) > 1:
                    logger.info(
                        "KAMP-529 single-attach: skipping ambiguous streaming"
                        " match for (%s - %s): %d candidate albums",
                        c["album_artist"],
                        c["title"],
                        len(matches),
                    )
                continue
            album_id = matches[0]["id"]
            # Align track_number/disc to the streaming track so per-track joins
            # (favorite/play-count inheritance, remove_download) line up, and stamp
            # the album's canonical name onto the (previously album-less) single so
            # it stops rendering as its own "missing album" grid card — setting
            # album_id alone leaves album='' and the loose card persists (KAMP-529).
            stream = self._conn.execute(
                "SELECT track_number, disc_number FROM tracks"
                f" WHERE album_id = ? AND {_eff_source('tracks')} = 'bandcamp' LIMIT 1",
                (album_id,),
            ).fetchone()
            alb = self._conn.execute(
                "SELECT album_artist, album FROM albums WHERE id = ?", (album_id,)
            ).fetchone()
            self._conn.execute(
                "UPDATE tracks SET album_id = ?, track_number = ?, disc_number = ?,"
                " album = ?, album_artist = ? WHERE id = ?",
                (
                    album_id,
                    stream["track_number"],
                    stream["disc_number"],
                    alb["album"],
                    alb["album_artist"],
                    c["id"],
                ),
            )
            touched.add(album_id)
            logger.info(
                "KAMP-529 single-attach: linked local single '%s - %s'"
                " (track id %d) to streaming album %d",
                c["album_artist"],
                c["title"],
                c["id"],
                album_id,
            )
        return touched

    def _rename_file_source(
        self, old_path: "Path | str", new_path: "Path | str", new_mtime: float
    ) -> None:
        """Repoint a track's file track_sources.uri (and mtime) after it moves on disk.

        The scanner reads indexed file paths from track_sources (kind='file',
        KAMP-541), so a tag-edit / album rename that physically moved a file must
        update its file source uri in lock-step with tracks.file_path. Otherwise
        the next scan sees the old uri as a vanished file (remove_track drops the
        source — deleting a local-only track and its stats) and the new path as
        unindexed (re-fork). Also carries the post-move file_mtime, which the
        callers used to write to tracks.file_mtime (dropped in KAMP-539). Caller
        owns the commit.
        """
        self._conn.execute(
            "UPDATE track_sources SET uri = ?, file_mtime = ?"
            " WHERE kind = 'file' AND uri = ?",
            (str(new_path), new_mtime, str(old_path)),
        )

    def move_track(
        self,
        old_path: Path,
        new_path: Path,
        new_title: str,
        new_mtime: float,
        *,
        tag_sources: "TagSourceChanges | None" = None,
    ) -> None:
        """Update file_path and title for a track, preserving id and all stats.

        Called by the tag-edit endpoint after a file is physically moved on
        disk.  The row's primary stats (date_added, play_count, last_played,
        favorite, mb IDs) are intentionally unchanged. The track's file source
        uri is repointed alongside file_path (see _rename_file_source).

        *tag_sources* (KAMP-840) is recorded in the same transaction. It
        defaults to nothing because the scanner calls this too, for a file
        moved outside Kamp, which is not a user edit.
        """
        # KAMP-552: resolve the track by its file source uri (old path) before that
        # source is repointed, then update by id. tracks.file_path is kept in sync
        # until the v51 drop; track_sources.uri is the authoritative key.
        tid = self._resolve_track_id(old_path)
        if tid is not None:
            self._conn.execute(
                "UPDATE tracks SET title = ? WHERE id = ?",
                (new_title, tid),
            )
        self._rename_file_source(old_path, new_path, new_mtime)
        # KAMP-841: the stale check runs even with no sources (the scanner's
        # moved-by-MBID call over a user title passes none; review F2).
        self._record_edit_tag_sources(tag_sources, [tid] if tid is not None else [])
        self._rebuild_fts()
        self._conn.commit()
        self._flush_review_notice()

    def rename_album_track(
        self,
        old_path: Path,
        new_path: Path,
        new_album: str,
        new_album_artist: str,
        new_mtime: float,
    ) -> None:
        """Update file_path, album, and album_artist for a track after an album-level rename.

        Like move_track but also rewrites the album and album_artist columns.
        Primary stats (date_added, play_count, last_played, favorite) are unchanged.
        Called once per track during PATCH /api/v1/albums/tags fan-out.
        """
        tid = self._resolve_track_id(old_path)  # KAMP-552: resolve before repoint
        if tid is not None:
            self._conn.execute(
                """UPDATE tracks
                   SET album = ?, album_artist = ?
                   WHERE id = ?""",
                (new_album, new_album_artist, tid),
            )
        self._rename_file_source(old_path, new_path, new_mtime)
        self._record_edit_tag_sources(None, [tid] if tid is not None else [])
        self._rebuild_fts()
        self._conn.commit()
        self._flush_review_notice()

    def rename_album_tracks_bulk(
        self,
        path_pairs: list[tuple[Path, Path]],
        new_album: str,
        new_album_artist: str,
        new_mtime: float,
        old_album_artist: str | None = None,
        *,
        tag_sources: "TagSourceChanges | None" = None,
    ) -> None:
        """Update all tracks in the album in one transaction with a single FTS rebuild.

        *tag_sources* (KAMP-840) is recorded in the same transaction. The
        caller keys it by the tracks of *path_pairs*, the ones this updates.

        Used after a directory-level rename where all files move atomically and only
        the DB rows need to be re-pointed.  Stats columns are untouched.

        old_album_artist, when provided, also updates the per-track artist column
        for any row where artist = old_album_artist (i.e. single-artist albums
        where TPE1 == TPE2).

        Also updates the albums row so album_artist/album stay in sync. Raises
        sqlite3.IntegrityError if new_album_artist/new_album already exists in
        the albums table (i.e. a rename collision — callers should catch and 409).
        """
        # Determine the album_id from the first old path's track row (KAMP-552:
        # resolve via the file source uri, not the soon-dropped tracks.file_path).
        album_id: int | None = None
        if path_pairs:
            first_tid = self._resolve_track_id(path_pairs[0][0])
            if first_tid is not None:
                r = self._conn.execute(
                    "SELECT album_id FROM tracks WHERE id = ?", (first_tid,)
                ).fetchone()
                album_id = r["album_id"] if r else None

        touched: list[int] = []
        try:
            for old_path, new_path in path_pairs:
                tid = self._resolve_track_id(old_path)  # before source repoint
                if tid is not None:
                    touched.append(tid)
                    self._conn.execute(
                        """UPDATE tracks
                           SET album = ?,
                               album_artist = ?,
                               artist = CASE WHEN ? IS NOT NULL AND artist = ? THEN ? ELSE artist END
                           WHERE id = ?""",
                        (
                            new_album,
                            new_album_artist,
                            old_album_artist,
                            old_album_artist,
                            new_album_artist,
                            tid,
                        ),
                    )
                self._rename_file_source(old_path, new_path, new_mtime)
            # Update the albums row. The UNIQUE (album_artist, album) COLLATE NOCASE
            # constraint raises IntegrityError if the new name already exists.
            if album_id is not None:
                self._conn.execute(
                    "UPDATE albums SET album_artist = ?, album = ? WHERE id = ?",
                    (new_album_artist, new_album, album_id),
                )
            elif new_album and touched:
                # Tracks without an album tag have no row to rename (KAMP-848).
                self._link_to_new_album(touched, new_album_artist, new_album)
            self._record_edit_tag_sources(tag_sources, touched)
            self._rebuild_fts()
            self._conn.commit()
        except Exception:
            self._conn.rollback()
            self._drop_review_notice()
            raise
        self._flush_review_notice()

    def _link_to_new_album(
        self, track_ids: list[int], album_artist: str, album: str
    ) -> None:
        """Give *track_ids* the albums row a scan of their new tags would make.

        A plain INSERT: an album of that name raises IntegrityError, the same
        collision renaming onto it does. Caller's transaction.
        """
        if album_artist and album_artist != "Various Artists":
            self._conn.execute(
                "INSERT OR IGNORE INTO artists (name) VALUES (?)", (album_artist,)
            )
        album_id = int(
            self._conn.execute(
                "INSERT INTO albums (album_artist, album, artist_id) VALUES (?, ?,"
                " (SELECT id FROM artists WHERE name = ? COLLATE NOCASE))",
                (album_artist, album, album_artist),
            ).lastrowid
            or 0
        )
        self._conn.executemany(
            "UPDATE tracks SET album_id = ? WHERE id = ?",
            [(album_id, tid) for tid in track_ids],
        )
        self._refresh_album_aggregates([album_id])

    def local_album_tracks(self, track: Track) -> list[Track]:
        """Every track with a local file in *track*'s album, itself included.

        What a batch must hold to rename the album (KAMP-848). Streaming
        tracks have no file to move, so they don't count. Tracks without an
        album tag have no albums row; the ones sharing the exact same album
        artist are the group a rename of that empty album would mean.
        """
        where, args = (
            ("album_id = ?", (track.album_id,))
            if track.album_id
            else (
                "album_id IS NULL AND album = ? AND album_artist = ?",
                (track.album, track.album_artist),
            )
        )
        rows = self._conn.execute(
            f"SELECT * FROM tracks_with_stats WHERE {where}"
            " ORDER BY disc_number, track_number",
            args,
        ).fetchall()
        return [t for t in map(_row_to_track, rows) if not t.is_remote]

    def apply_tag_edits(
        self,
        edits: Mapping[int, Mapping[str, Any]],
        *,
        tag_sources: "TagSourceChanges | None" = None,
    ) -> None:
        """Record tag-only edits of several tracks in one transaction (KAMP-848).

        *edits* maps a track id to ``{column: value}``, with ``genres`` as a
        list. DB only: the files are written already, or a deferred op owes
        them. Never moves a track between albums, so a changed album name
        belongs to :meth:`rename_album_tracks_bulk`.

        Everything that follows from a tag change lands in the same commit:
        the album's aggregates, the search index, *tag_sources* (KAMP-840)
        and the review stale check (KAMP-841).
        """
        unknown = {n for values in edits.values() for n in values} - _EDIT_COLUMNS
        if unknown:
            raise ValueError(f"cannot record {sorted(unknown)}")
        if not edits:
            return

        def body() -> None:
            for track_id, values in edits.items():
                columns = {n: v for n, v in values.items() if n != "genres"}
                if columns:
                    # Names come from _EDIT_COLUMNS, never from the caller.
                    assigned = ", ".join(f"{name} = ?" for name in columns)
                    self._conn.execute(
                        f"UPDATE tracks SET {assigned} WHERE id = ?",
                        (*columns.values(), track_id),
                    )
                if "genres" in values:
                    self._set_track_genres(track_id, list(values["genres"]))
            ids = list(edits)
            self._refresh_album_aggregates(
                sorted(set(self._album_ids_of(ids).values()))
            )
            self._record_edit_tag_sources(tag_sources, ids)
            for track_id in ids:
                self._refresh_track_fts_row(track_id)

        self._in_write_txn(body)
        fields = {
            _MAGIC_FIELDS[n]
            for values in edits.values()
            for n in values
            if n in _MAGIC_FIELDS
        }
        if fields and self.on_fields_changed:
            self.on_fields_changed(fields)

    # ------------------------------------------------------------------
    # Deferred ops (KAMP-309)
    # ------------------------------------------------------------------

    def queue_deferred_op(self, op_type: str, track_id: int, payload_json: str) -> int:
        """Insert or replace a pending deferred operation for *track_id*.

        UNIQUE(track_id) means a second edit while the first is still pending
        replaces the earlier row so only the newest user intent survives to drain.
        Returns the row id of the inserted/replaced row.
        """
        import time as _t

        cur = self._conn.execute(
            "INSERT OR REPLACE INTO deferred_ops"
            " (op_type, track_id, payload_json, created_at) VALUES (?,?,?,?)",
            (op_type, track_id, payload_json, _t.time()),
        )
        self._conn.commit()
        return cur.lastrowid  # type: ignore[return-value]

    def merge_deferred_op(self, track_id: int, payload: Mapping[str, Any]) -> int:
        """Queue *payload* on top of what *track_id* still has pending (KAMP-848).

        The one way an edit is deferred. Read and replace share a write
        transaction, or two edits landing together would each merge into the
        same old row and one would be lost. Returns the row id; the attempt
        count starts over, because this is a new edit.
        """

        def body() -> int:
            merged = merge_payloads(self.deferred_payload(track_id) or {}, payload)
            cur = self._conn.execute(
                "INSERT OR REPLACE INTO deferred_ops"
                " (op_type, track_id, payload_json, created_at) VALUES (?,?,?,?)",
                (op_type_for(merged), track_id, json.dumps(merged), _time.time()),
            )
            return int(cur.lastrowid or 0)

        op_id: int = self._in_write_txn(body)
        return op_id

    def forget_deferred_fields(
        self, track_id: int, names: Collection[str], path: Path
    ) -> None:
        """Drop *names* from *track_id*'s pending op: the file, at *path*, has them.

        Call it after every direct tag write (KAMP-848), or the drain restores
        the older value. Costs one indexed read when nothing is pending.
        """
        if self.deferred_payload(track_id) is None:
            return
        self._in_write_txn(
            lambda: self._forget_deferred_fields_locked(track_id, names, path)
        )

    def _forget_deferred_fields_locked(
        self, track_id: int, names: Collection[str], path: Path
    ) -> None:
        """:meth:`forget_deferred_fields` inside the caller's transaction."""
        payload = self.deferred_payload(track_id)
        if payload is None:
            return
        left = without_written(payload, names, path)
        if left is None:
            self._conn.execute("DELETE FROM deferred_ops WHERE track_id=?", (track_id,))
        elif left != payload:
            self._conn.execute(
                "UPDATE deferred_ops SET op_type=?, payload_json=? WHERE track_id=?",
                (op_type_for(left), json.dumps(left), track_id),
            )

    def deferred_payload(self, track_id: int) -> dict[str, Any] | None:
        """What *track_id* still owes its file (see ``deferred_ops``), or None."""
        row = self._conn.execute(
            "SELECT payload_json FROM deferred_ops WHERE track_id=?", (track_id,)
        ).fetchone()
        return json.loads(row["payload_json"]) if row is not None else None

    def local_file_path(self, track_id: int) -> Path | None:
        """Where *track_id*'s file is now, or None when it has no local file."""
        sources = self._file_sources([track_id])
        return Path(sources[0][1]) if sources else None

    def pending_deferred_ops_for_track(self, track_id: int) -> list[DeferredOp]:
        """Return pending ops for *track_id* in insertion order."""
        rows = self._conn.execute(
            "SELECT * FROM deferred_ops WHERE track_id=? ORDER BY id ASC",
            (track_id,),
        ).fetchall()
        return [_row_to_deferred_op(r) for r in rows]

    def recheck_rows(self) -> list[LibraryTrackRow]:
        """Every local file source, as Re-check groups them (KAMP-838).

        ``bandcamp`` is any provenance sign the DB holds: a Bandcamp file
        source, an album ``sale_item_id`` (which also covers pre-KAMP-523
        downloads linked by name), or a stream source on the same track
        (a collapsed download). ``deferred`` is a pending deferred tag op.
        Either keeps the unit untouched, so they are read here, in one query.
        """
        rows = self._conn.execute(f"""
            SELECT t.id AS track_id, t.album_id, s.uri,
                   COALESCE(a.album_artist, t.album_artist) AS album_artist,
                   COALESCE(a.album, t.album) AS album,
                   {_bandcamp_owned_expr("t", "a")} AS bandcamp,
                   EXISTS (SELECT 1 FROM deferred_ops d WHERE d.track_id = t.id)
                       AS deferred
            FROM track_sources s
            JOIN tracks t ON t.id = s.track_id
            LEFT JOIN albums a ON a.id = t.album_id
            WHERE s.kind = 'file'
            ORDER BY s.uri
            """).fetchall()
        return [
            LibraryTrackRow(
                track_id=r["track_id"],
                album_id=r["album_id"],
                album_artist=r["album_artist"],
                album=r["album"],
                path=r["uri"],
                bandcamp=bool(r["bandcamp"]),
                deferred=bool(r["deferred"]),
            )
            for r in rows
        ]

    def track_is_bandcamp_owned(self, track_id: int) -> bool:
        """Whether Kamp owns *track_id*'s metadata through Bandcamp (KAMP-868).

        The same predicate as Re-check's ``bandcamp`` (KAMP-838), so a
        replacement and Re-check can't disagree about which tracks to leave
        alone. A missing track is not owned.
        """
        row = self._conn.execute(
            f"SELECT {_bandcamp_owned_expr('t', 'a')} AS owned FROM tracks t"
            " LEFT JOIN albums a ON a.id = t.album_id WHERE t.id = ?",
            (track_id,),
        ).fetchone()
        return bool(row is not None and row["owned"])

    def all_pending_deferred_ops(self) -> list[DeferredOp]:
        """Return all pending ops ordered by creation time.

        ORDER BY created_at ASC is mandatory — it ensures chained edits for the
        same track execute in the user's intended sequence and gives deterministic
        behaviour for testing.
        """
        rows = self._conn.execute(
            "SELECT * FROM deferred_ops ORDER BY created_at ASC, id ASC"
        ).fetchall()
        return [_row_to_deferred_op(r) for r in rows]

    def complete_deferred_op(self, op_id: int) -> None:
        """Delete a deferred op row after successful execution."""
        self._conn.execute("DELETE FROM deferred_ops WHERE id=?", (op_id,))
        self._conn.commit()

    def fail_deferred_op(self, op_id: int, error: str) -> None:
        """Bump attempt count and record *error* without deleting the row."""
        self._conn.execute(
            "UPDATE deferred_ops SET attempts=attempts+1, last_error=? WHERE id=?",
            (error, op_id),
        )
        self._conn.commit()

    def list_pending_deferred_ops_summary(self) -> list[dict[str, Any]]:
        """Return minimal {op_id, track_id} dicts for frontend reconciliation."""
        rows = self._conn.execute(
            "SELECT id, track_id FROM deferred_ops ORDER BY id ASC"
        ).fetchall()
        return [{"op_id": r["id"], "track_id": r["track_id"]} for r in rows]

    # ------------------------------------------------------------------
    # Pending ingest — download → pipeline provenance handoff (KAMP-523)
    # ------------------------------------------------------------------

    def add_pending_ingest(
        self, artifact_path: str, sale_item_id: str, tralbum_id: str = ""
    ) -> None:
        """Record that *artifact_path* is a Bandcamp download of *sale_item_id*.

        INSERT OR REPLACE on the UNIQUE(artifact_path) so a re-download of the
        same artifact path refreshes the identity rather than erroring.
        """
        import time as _t

        self._conn.execute(
            "INSERT OR REPLACE INTO pending_ingest"
            " (artifact_path, sale_item_id, tralbum_id, created_at) VALUES (?,?,?,?)",
            (artifact_path, sale_item_id, tralbum_id, _t.time()),
        )
        self._conn.commit()

    def pending_ingest_for_path(self, artifact_path: str) -> PendingIngest | None:
        """Return the pending-ingest row for *artifact_path*, or None.

        The pipeline receives the watch-folder path it was triggered on; this
        looks the provenance up before any extraction/move mutates the path.
        """
        row = self._conn.execute(
            "SELECT * FROM pending_ingest WHERE artifact_path=?",
            (artifact_path,),
        ).fetchone()
        return _row_to_pending_ingest(row) if row is not None else None

    def clear_pending_ingest(self, artifact_path: str) -> None:
        """Delete the pending-ingest row for *artifact_path* (idempotent).

        Called from the pipeline's finally/quarantine paths so a completed or
        failed ingest never leaves a stale handoff behind.
        """
        self._conn.execute(
            "DELETE FROM pending_ingest WHERE artifact_path=?", (artifact_path,)
        )
        self._conn.commit()

    def sweep_orphan_pending_ingest(self) -> int:
        """Delete pending-ingest rows whose artifact no longer exists on disk.

        Guards against rows left behind by a crash/restart between download and
        ingest. Returns the number of rows removed. Called once at daemon start.
        """
        rows = self._conn.execute(
            "SELECT id, artifact_path FROM pending_ingest"
        ).fetchall()
        stale = [r["id"] for r in rows if not Path(r["artifact_path"]).exists()]
        if stale:
            placeholders = ",".join("?" * len(stale))
            self._conn.execute(
                f"DELETE FROM pending_ingest WHERE id IN ({placeholders})", stale
            )
            self._conn.commit()
        return len(stale)

    # ------------------------------------------------------------------
    # Download queue (KAMP-408; state machine KAMP-564)
    #
    # A queue row is one of three states: 'queued' | 'downloading' | 'failed'.
    # A completed download is DELETEd (no 'done' state) — the Downloads view has
    # only Now Downloading / Queued / Failed sections. `position` orders items
    # within the queued section and is reorderable; the downloading item is fixed
    # at the top. See the download_queue DDL for column semantics.
    # ------------------------------------------------------------------

    _DOWNLOAD_STATES = ("queued", "downloading", "failed")

    def _next_download_position(self) -> int:
        """Return MAX(position)+1 so a new/retried item lands at the end."""
        row = self._conn.execute(
            "SELECT COALESCE(MAX(position), 0) + 1 AS next FROM download_queue"
        ).fetchone()
        return int(row["next"])

    def enqueue_download(
        self,
        provider_item_id: str,
        *,
        provider: str = "bandcamp",
        album_name: str | None = None,
        album_artist: str | None = None,
        artwork_ref: str | None = None,
        size_bytes: int | None = None,
        size_is_estimate: bool = True,
        redownload_url: str | None = None,
    ) -> None:
        """Add (*provider*, *provider_item_id*) to the download queue as 'queued'.

        *provider_item_id* is the service's opaque item id (a Bandcamp sale_item_id
        today); *provider* defaults to 'bandcamp'. INSERT OR IGNORE makes this
        idempotent — re-enqueuing an already-present item is a no-op (regardless of
        its current state) so double-clicks don't produce duplicate work. The
        optional album snapshot / size are stored on the row so the UI card renders
        without a join; callers that only have an id may omit them.

        *redownload_url* (KAMP-575) is the Bandcamp download-page link for the item,
        stored so the download worker and size-backfill reuse it instead of
        re-fetching the whole collection per item. Omit it when unavailable (the
        download path then falls back to a one-off collection re-fetch).
        """
        self._conn.execute(
            """
            INSERT OR IGNORE INTO download_queue
                (provider, provider_item_id, status, position,
                 album_name, album_artist, artwork_ref, size_bytes, size_is_estimate,
                 redownload_url)
            VALUES (?, ?, 'queued', ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                provider,
                provider_item_id,
                self._next_download_position(),
                album_name,
                album_artist,
                artwork_ref,
                size_bytes,
                1 if size_is_estimate else 0,
                redownload_url,
            ),
        )
        self._conn.commit()

    def dequeue_download(
        self, provider_item_id: str, *, provider: str = "bandcamp"
    ) -> None:
        """Remove an item from the queue (e.g. after a completed download)."""
        self._conn.execute(
            "DELETE FROM download_queue " "WHERE provider = ? AND provider_item_id = ?",
            (provider, provider_item_id),
        )
        self._conn.commit()

    def pending_downloads(self, *, provider: str = "bandcamp") -> list[str]:
        """Return all queued provider_item_ids in FIFO order (oldest first).

        Used on daemon restart to replay any downloads that survived a shutdown.
        Preserved for the KAMP-408 single-album worker; returns every row for
        *provider* regardless of state, ordered by the original queued_at/id FIFO.
        """
        rows = self._conn.execute(
            "SELECT provider_item_id FROM download_queue "
            "WHERE provider = ? ORDER BY queued_at ASC, id ASC",
            (provider,),
        ).fetchall()
        return [r["provider_item_id"] for r in rows]

    def next_queued_download(self, *, provider: str = "bandcamp") -> str | None:
        """Return the next item to download: the lowest-position 'queued' row.

        The dequeue-next-in-order pick for the processing loop. Returns None when
        no item is currently queued (an in-flight 'downloading' item is skipped).
        """
        row = self._conn.execute(
            """
            SELECT provider_item_id FROM download_queue
             WHERE provider = ? AND status = 'queued'
             ORDER BY position ASC, id ASC
             LIMIT 1
            """,
            (provider,),
        ).fetchone()
        return None if row is None else str(row["provider_item_id"])

    def queued_downloads_missing_size(self, *, provider: str = "bandcamp") -> list[str]:
        """Return provider_item_ids of 'queued' items that have no size yet.

        Drives the KAMP-574 background size-backfill: only 'queued' rows with a
        NULL size_bytes are returned (downloading/failed/already-sized rows are
        excluded), front-of-queue first, so an estimate is never written over the
        exact Content-Length an in-flight download will set.
        """
        rows = self._conn.execute(
            """
            SELECT provider_item_id FROM download_queue
             WHERE provider = ? AND status = 'queued' AND size_bytes IS NULL
             ORDER BY position ASC, id ASC
            """,
            (provider,),
        ).fetchall()
        return [str(r["provider_item_id"]) for r in rows]

    def mark_downloading(
        self, provider_item_id: str, *, provider: str = "bandcamp"
    ) -> None:
        """Transition an item to 'downloading' and clear any prior error."""
        self._conn.execute(
            "UPDATE download_queue SET status = 'downloading', error_text = NULL "
            "WHERE provider = ? AND provider_item_id = ?",
            (provider, provider_item_id),
        )
        self._conn.commit()

    def mark_download_failed(
        self,
        provider_item_id: str,
        error_text: str,
        *,
        provider: str = "bandcamp",
        clear_url: bool = True,
    ) -> None:
        """Transition an item to 'failed', recording *error_text* for the card.

        Also clears redownload_url (KAMP-575): if the stored link was the cause
        (stale/dead), a subsequent retry finds no URL and re-fetches a fresh one,
        healing the item without any inline stale-vs-ratelimit guesswork.

        Pass ``clear_url=False`` when the failure cannot implicate the link —
        a rate limit, above all. Discarding a good URL there forced the retry
        onto the slow per-item collection walk, against the very endpoint that
        was rate-limiting us (KAMP-639).
        """
        sql = (
            "UPDATE download_queue SET status = 'failed', error_text = ?"
            + (", redownload_url = NULL" if clear_url else "")
            + " WHERE provider = ? AND provider_item_id = ?"
        )
        self._conn.execute(sql, (error_text, provider, provider_item_id))
        self._conn.commit()

    def requeue_download(
        self, provider_item_id: str, *, provider: str = "bandcamp"
    ) -> None:
        """Return an in-flight item to 'queued' **in place**, clearing its error.

        Unlike :meth:`retry_download` this keeps the row's position, because the
        item did nothing wrong — the drain is pausing on an account-wide rate
        limit and will resume it where it stands (KAMP-639).
        """
        self._conn.execute(
            "UPDATE download_queue SET status = 'queued', error_text = NULL "
            "WHERE provider = ? AND provider_item_id = ?",
            (provider, provider_item_id),
        )
        self._conn.commit()

    def mark_download_done(
        self, provider_item_id: str, *, provider: str = "bandcamp"
    ) -> None:
        """Complete an item: remove it from the queue (done has no row state)."""
        self.dequeue_download(provider_item_id, provider=provider)

    def reset_downloading_to_queued(self, *, provider: str = "bandcamp") -> int:
        """Re-queue any items left in 'downloading' by an interrupted run.

        Called once on daemon startup: a crash/kill mid-download leaves a row in
        'downloading', which ``next_queued_download`` never returns, so it would
        stall forever. Flipping it back to 'queued' (position unchanged, so it
        keeps its place at the head) lets the processing loop resume it first.
        Returns the number of rows reset.
        """
        cur = self._conn.execute(
            "UPDATE download_queue SET status = 'queued' "
            "WHERE provider = ? AND status = 'downloading'",
            (provider,),
        )
        self._conn.commit()
        return cur.rowcount

    def retry_download(
        self, provider_item_id: str, *, provider: str = "bandcamp"
    ) -> None:
        """Re-queue a failed item at the END of the queue, clearing its error.

        No-op if the id is not present. Retry-to-end matches the epic: a retried
        item goes behind everything currently queued.
        """
        self._conn.execute(
            "UPDATE download_queue "
            "SET status = 'queued', error_text = NULL, position = ? "
            "WHERE provider = ? AND provider_item_id = ?",
            (self._next_download_position(), provider, provider_item_id),
        )
        self._conn.commit()

    def cancel_download(
        self, provider_item_id: str, *, provider: str = "bandcamp"
    ) -> None:
        """Cancel/remove an item from the queue (Queued or Failed card X).

        Named to avoid colliding with :meth:`remove_download`, which reverts an
        already-downloaded album back to streaming — a different operation.
        """
        self.dequeue_download(provider_item_id, provider=provider)

    def set_download_size(
        self,
        provider_item_id: str,
        size_bytes: int | None,
        *,
        provider: str = "bandcamp",
        is_estimate: bool = True,
    ) -> None:
        """Set the file size for an item.

        Per the KAMP-563 spike: an approximate pre-download value (is_estimate=True,
        from the download page's size_mb) is overwritten by the exact Content-Length
        (is_estimate=False) once the download starts.
        """
        self._conn.execute(
            "UPDATE download_queue SET size_bytes = ?, size_is_estimate = ? "
            "WHERE provider = ? AND provider_item_id = ?",
            (size_bytes, 1 if is_estimate else 0, provider, provider_item_id),
        )
        self._conn.commit()

    def set_download_redownload_url(
        self, provider_item_id: str, redownload_url: str, *, provider: str = "bandcamp"
    ) -> None:
        """Store the download-page link on a queue row (KAMP-575).

        Lets the download worker fill URLs with a single collection fetch per drain
        (see prefetch_redownload_urls) so it can then download every item via the
        fast path instead of re-fetching the collection once per item.
        """
        self._conn.execute(
            "UPDATE download_queue SET redownload_url = ? "
            "WHERE provider = ? AND provider_item_id = ?",
            (redownload_url, provider, provider_item_id),
        )
        self._conn.commit()

    def reorder_download_queue(
        self, ordered_provider_item_ids: list[str], *, provider: str = "bandcamp"
    ) -> None:
        """Reassign queued-item positions for *provider* to the given order.

        *ordered_provider_item_ids* must be exactly the current set of 'queued'
        items for *provider* (a permutation) — the currently-'downloading' item is
        fixed at the top and is never part of the ordering. Raises ValueError on any
        mismatch so a stale UI reorder is rejected rather than silently corrupting
        order.
        """
        current = [
            str(r["provider_item_id"])
            for r in self._conn.execute(
                "SELECT provider_item_id FROM download_queue "
                "WHERE provider = ? AND status = 'queued'",
                (provider,),
            ).fetchall()
        ]
        if sorted(ordered_provider_item_ids) != sorted(current):
            raise ValueError(
                "reorder_download_queue requires exactly the current queued items; "
                f"got {ordered_provider_item_ids!r}, queued={current!r}"
            )
        for pos, pid in enumerate(ordered_provider_item_ids, start=1):
            self._conn.execute(
                "UPDATE download_queue SET position = ? "
                "WHERE provider = ? AND provider_item_id = ?",
                (pos, provider, pid),
            )
        self._conn.commit()

    def download_queue_items(self) -> list[dict[str, Any]]:
        """Return every queue row as a dict, in display order for the Downloads view.

        Ordered downloading → queued (by position) → failed, so the caller can slice
        into the three UI sections. Each dict carries all columns (provider,
        provider_item_id, status, position, size, error, album snapshot, …).
        """
        rows = self._conn.execute("""
            SELECT provider, provider_item_id, queued_at, status, position,
                   size_bytes, size_is_estimate, error_text,
                   album_name, album_artist, artwork_ref
              FROM download_queue
             ORDER BY CASE status
                        WHEN 'downloading' THEN 0
                        WHEN 'queued'      THEN 1
                        WHEN 'failed'      THEN 2
                        ELSE 3
                      END,
                      position ASC, queued_at ASC, id ASC
            """).fetchall()
        return [
            {
                "provider": r["provider"],
                "provider_item_id": r["provider_item_id"],
                "queued_at": r["queued_at"],
                "status": r["status"],
                "position": r["position"],
                "size_bytes": r["size_bytes"],
                "size_is_estimate": bool(r["size_is_estimate"]),
                "error_text": r["error_text"],
                "album_name": r["album_name"],
                "album_artist": r["album_artist"],
                "artwork_ref": r["artwork_ref"],
            }
            for r in rows
        ]

    def get_download_item(
        self, provider_item_id: str, *, provider: str = "bandcamp"
    ) -> dict[str, Any] | None:
        """Return one queue row as a dict, or None if absent (KAMP-575).

        The download worker uses this to recover the stored ``redownload_url`` plus
        the album snapshot (``album_name``/``album_artist`` = band/title) so it can
        download without re-fetching the collection.
        """
        r = self._conn.execute(
            """
            SELECT provider, provider_item_id, status, position,
                   size_bytes, size_is_estimate, error_text,
                   album_name, album_artist, artwork_ref, redownload_url
              FROM download_queue
             WHERE provider = ? AND provider_item_id = ?
            """,
            (provider, provider_item_id),
        ).fetchone()
        if r is None:
            return None
        return {
            "provider": r["provider"],
            "provider_item_id": r["provider_item_id"],
            "status": r["status"],
            "position": r["position"],
            "size_bytes": r["size_bytes"],
            "size_is_estimate": bool(r["size_is_estimate"]),
            "error_text": r["error_text"],
            "album_name": r["album_name"],
            "album_artist": r["album_artist"],
            "artwork_ref": r["artwork_ref"],
            "redownload_url": r["redownload_url"],
        }

    def download_redownload_urls(
        self, *, provider: str = "bandcamp"
    ) -> dict[str, str | None]:
        """Map provider_item_id → stored redownload_url for all queued rows (KAMP-575).

        Lets the size-backfill reuse stored links instead of re-fetching the whole
        collection. A value is None when the row has no stored URL.
        """
        rows = self._conn.execute(
            "SELECT provider_item_id, redownload_url FROM download_queue "
            "WHERE provider = ? AND status = 'queued'",
            (provider,),
        ).fetchall()
        return {str(r["provider_item_id"]): r["redownload_url"] for r in rows}

    def update_track_after_album_drain(
        self,
        track_id: int,
        new_path: Path,
        album: str,
        album_artist: str,
        new_artist: str | None,
        mtime: float,
        *,
        tag_sources: "TagSourceChanges | None" = None,
    ) -> None:
        """Update a single track's path + album tags after a deferred album_retag drains.

        *tag_sources* (KAMP-840) is recorded in the same transaction.
        """
        self._conn.execute(
            "UPDATE tracks SET album=?, album_artist=? WHERE id=?",
            (album, album_artist, track_id),
        )
        # KAMP-552: identity/path is track_sources.uri now — repoint the file
        # source's uri (and mtime) to the drained location so the derived view path
        # follows the move. file_mtime moved to track_sources in KAMP-539.
        self._conn.execute(
            "UPDATE track_sources SET uri=?, file_mtime=? WHERE kind='file' AND track_id=?",
            (_canonical_track_uri(str(new_path)), mtime, track_id),
        )
        if new_artist is not None:
            self._conn.execute(
                "UPDATE tracks SET artist=? WHERE id=?",
                (new_artist, track_id),
            )
        self._record_edit_tag_sources(tag_sources, [track_id])
        # Rebuild FTS for the affected row.
        self._refresh_track_fts_row(track_id)
        self._conn.commit()
        self._flush_review_notice()

    def remove_track(self, file_path: Path) -> None:
        """Remove a local file from the index (KAMP-541).

        Drops the file's `track_sources` row. The canonical `tracks` row is
        deleted only when no source remains — a track that still has a stream
        source survives (reverting to stream-only) instead of being cascade-
        deleted along with its stream source and stats (the KAMP-527 data-loss
        class). Legacy fallback: a pre-collapse row with no source is deleted by
        `file_path` as before.
        """
        uri = str(file_path)
        src = self._conn.execute(
            "SELECT track_id FROM track_sources WHERE uri = ? AND kind = 'file'",
            (uri,),
        ).fetchone()
        if src is not None:
            track_id = src["track_id"]
            self._conn.execute(
                "DELETE FROM track_sources WHERE uri = ? AND kind = 'file'", (uri,)
            )
            remaining = self._conn.execute(
                "SELECT COUNT(*) FROM track_sources WHERE track_id = ?", (track_id,)
            ).fetchone()[0]
            if remaining == 0:
                self._conn.execute("DELETE FROM tracks WHERE id = ?", (track_id,))
            else:
                # Keep the track; realign its legacy columns to a surviving source
                # so file_path/source reads stay coherent and the freed local path
                # can be re-added later without a UNIQUE collision.
                self._sync_tracks_row_to_preferred_source(track_id)
        # KAMP-552: no file source at this uri → nothing to remove. The pre-collapse
        # "delete a source-less tracks row by file_path" fallback is unreachable now
        # (every track carries a source since KAMP-540) and the file_path column is
        # gone, so there is no id/uri to resolve such a row by.
        # Sync FTS — rebuilding is simpler than per-row deletes with FTS5 content tables.
        self._rebuild_fts()
        self._conn.commit()
        if self.on_fields_changed:
            self.on_fields_changed(
                {
                    "track.artist",
                    "track.album",
                    "track.genre",
                    "track.source",
                    "track.year",
                    "track.favorite",
                    "track.play_count",
                    "track.last_played",
                }
            )

    def prune_empty_albums(self) -> int:
        """Delete purely-local album rows that no longer have any tracks (KAMP-522).

        When the user deletes an album folder from disk, the scan removes the
        track rows but leaves the parent ``albums`` row orphaned; it then shows
        up in the UI as a ghost card with zero tracks. This sweeps those rows.

        The ``sale_item_id IS NULL`` guard is load-bearing: Bandcamp-backed rows
        (preorders, fetch-failed streaming albums, downloaded purchases) can
        legitimately have zero *local* tracks and must survive — a forked album
        also keeps its ``bandcamp://`` rows, so ``NOT EXISTS`` protects it too.
        Returns the number of album rows removed.
        """
        cur = self._conn.execute(
            "DELETE FROM albums WHERE sale_item_id IS NULL"
            " AND NOT EXISTS (SELECT 1 FROM tracks WHERE tracks.album_id = albums.id)"
        )
        self._conn.commit()
        return cur.rowcount

    def all_tracks(self) -> list[Track]:
        """Return all library tracks in insertion order (wishlist tracks excluded,
        KAMP-810: they aren't the user's)."""
        rows = self._conn.execute(
            "SELECT * FROM tracks_with_stats WHERE is_wishlist = 0"
        ).fetchall()
        return [_row_to_track(r) for r in rows]

    def top_tracks(self, limit: int) -> list[Track]:
        """Return the top *limit* tracks by play_count descending, excluding unplayed.

        Owned tracks only (KAMP-810): this is "your top tracks", and a wishlist
        record you're auditioning isn't yours yet.
        """
        rows = self._conn.execute(
            "SELECT * FROM tracks_with_stats WHERE play_count > 0 AND is_wishlist = 0"
            " ORDER BY play_count DESC LIMIT ?",
            (limit,),
        ).fetchall()
        return [_row_to_track(r) for r in rows]

    def _resolve_track_id(self, uri: "Path | str") -> "int | None":
        """Resolve *uri* to the id of the track any of its sources delivers (KAMP-552).

        A track is addressable by any of its track_sources uris — a queued
        bandcamp:// stream uri, or a local file path — regardless of which
        delivery the caller holds (this is why it matches ANY source kind, not
        the availability-ordered preferred-source pick used for display). After
        the KAMP-541 collapse a live client can still hold a delivery uri for a
        track that has since collapsed onto another source; both uris resolve to
        the one surviving row. A moved file's *old* path was repointed on the
        source so it matches nothing → None, leaving the caller's write a
        harmless no-op exactly as before. Returns None when no source matches.
        """
        key = _canonical_track_uri(uri)
        row = self._conn.execute(
            "SELECT track_id FROM track_sources WHERE uri = ? LIMIT 1", (key,)
        ).fetchone()
        return row["track_id"] if row is not None else None

    def _write_track_stats(
        self, track_id: "int | None", **values: "float | int | None"
    ) -> None:
        """Upsert absolute stat value(s) into track_stats for *track_id* (KAMP-552).

        Writes track_stats directly by id — the sole source of truth since
        KAMP-539 dropped the legacy tracks stat columns. Absolute values (never a
        relative delta), so it survives the KAMP-541 collapse. No-op when
        *track_id* is None (the uri matched no source); creates the track_stats
        row if a scan/backfill has not yet. *values* keys are internal
        column-name literals (favorite/last_played), never user input.
        """
        if track_id is None:
            return
        import time

        cols = list(values)
        col_list = ", ".join(cols)
        value_slots = ", ".join("?" for _ in cols)
        assigns = ", ".join(f"{c} = excluded.{c}" for c in cols)
        self._conn.execute(
            f"INSERT INTO track_stats (track_id, {col_list}, updated_at)"
            f" VALUES (?, {value_slots}, ?)"
            f" ON CONFLICT(track_id) DO UPDATE SET {assigns},"
            f" updated_at = excluded.updated_at",
            (track_id, *values.values(), time.time()),
        )

    def _increment_play_count(self, track_id: "int | None") -> None:
        """Increment track_stats.play_count for *track_id* (KAMP-539/552).

        In-table increment (seeds play_count=1 when the track_stats row is absent)
        so it never reads a stale value. No-op when *track_id* is None.
        """
        if track_id is None:
            return
        import time

        self._conn.execute(
            "INSERT INTO track_stats (track_id, play_count, updated_at)"
            " VALUES (?, 1, ?)"
            " ON CONFLICT(track_id) DO UPDATE SET play_count = play_count + 1,"
            " updated_at = excluded.updated_at",
            (track_id, time.time()),
        )

    def record_track_started(self, file_path: Path) -> None:
        """Record the current time as last_played for the track at *file_path*.

        Called when a track begins playing so that Last Played sort order
        reflects when listening last occurred rather than when it ended.
        No-op if the path is not in the index. Also propagates the timestamp
        to the parent album row's last_played_at aggregate.
        """
        import time

        now = time.time()
        tid = self._resolve_track_id(file_path)
        self._write_track_stats(tid, last_played=now)
        # Keep album aggregate in sync.
        self._conn.execute(
            """
            UPDATE albums SET last_played_at = ?
            WHERE id = (SELECT album_id FROM tracks WHERE id = ?)
              AND (last_played_at IS NULL OR last_played_at < ?)
            """,
            (now, tid, now),
        )
        self._conn.commit()
        if self.on_fields_changed:
            self.on_fields_changed({"track.last_played"})

    def record_played(self, file_path: Path) -> None:
        """Increment play_count for the track at *file_path*.

        Called when a track reaches natural end-of-file. Only play_count is
        updated here; last_played is managed exclusively by record_track_started().
        Also refreshes the parent album's play_count_avg.
        """
        tid = self._resolve_track_id(file_path)
        # Increment play_count in track_stats BEFORE recomputing the album average
        # — that recompute reads play_count through the tracks_with_stats view
        # (i.e. from track_stats), so the write must land first or the average
        # sees the stale value.
        self._increment_play_count(tid)
        self._conn.execute(
            """
            UPDATE albums SET play_count_avg = (
                SELECT CAST(SUM(t.play_count) AS REAL) / COUNT(*)
                FROM tracks_with_stats t WHERE t.album_id = albums.id
            )
            WHERE id = (SELECT album_id FROM tracks WHERE id = ?)
            """,
            (tid,),
        )
        self._conn.commit()
        if self.on_fields_changed:
            self.on_fields_changed({"track.play_count"})

    def record_play_time(self, file_path: Path, elapsed_seconds: float) -> None:
        """Add *elapsed_seconds* to the play_time of the artist for the track at *file_path*.

        Called periodically by the daemon's state-saver on track switch and on shutdown.
        Orthogonal to record_played: that updates tracks.play_count; this updates artists.play_time.
        For Various Artists albums, credits the track-level artist instead of the album artist.
        """
        key = _canonical_track_uri(file_path)
        row = self._conn.execute(
            "SELECT t.artist, t.album_artist FROM track_sources s"
            " JOIN tracks t ON t.id = s.track_id WHERE s.uri = ? LIMIT 1",
            (key,),
        ).fetchone()
        if row is None:
            return
        artist_name = (
            row["artist"]
            if row["album_artist"] == "Various Artists"
            else row["album_artist"]
        )
        if not artist_name:
            return
        # Ensure the artist row exists (needed for track-level artists from VA albums).
        self._conn.execute(
            "INSERT OR IGNORE INTO artists (name) VALUES (?)", (artist_name,)
        )
        # COLLATE NOCASE (KAMP-545): the INSERT OR IGNORE above is a no-op when a
        # case-variant row already exists, so a BINARY match here would update zero
        # rows and silently drop the play_time. Match the canonical row regardless
        # of casing.
        self._conn.execute(
            "UPDATE artists SET play_time = play_time + ? WHERE name = ? COLLATE NOCASE",
            (elapsed_seconds, artist_name),
        )
        self._conn.commit()

    def top_artists(self, limit: int) -> "list[ArtistInfo]":
        """Return the top *limit* artists by play_time descending, excluding unplayed."""
        rows = self._conn.execute(
            """
            SELECT ar.name, ar.play_time,
                   (SELECT album FROM albums
                    WHERE artist_id = ar.id
                    ORDER BY play_count_avg DESC LIMIT 1) AS top_album
            FROM artists ar
            WHERE ar.play_time > 0
            ORDER BY ar.play_time DESC
            LIMIT ?
            """,
            (limit,),
        ).fetchall()
        return [
            ArtistInfo(
                name=r["name"], play_time=r["play_time"], top_album=r["top_album"]
            )
            for r in rows
        ]

    def get_stats(self, top_tracks_limit: int = 3) -> LibraryStats:
        """Return aggregate library and listening statistics."""
        c = self._conn
        # The library's tracks: wishlist tracks aren't owned (KAMP-810). Their
        # plays still count in total_plays and artist play time (KAMP-804).
        track_count = c.execute(
            f"SELECT COUNT(*) FROM tracks t WHERE NOT {_wishlist_only('t')}"
        ).fetchone()[0]
        # The albums table contains only real albums; virtual "missing_album" entries
        # are synthesised at query time from tracks with empty album tags — they are
        # not stored here, so no filter is required.
        album_count = c.execute("SELECT COUNT(*) FROM albums").fetchone()[0]
        # Count distinct album_artist values, matching the user-visible artists()
        # list — a pruned album's artist row lingers in the artists table (its
        # play_time still feeds total_play_seconds), so counting that table would
        # drift above the shown artist list after a deletion (KAMP-522).
        artist_count = c.execute(
            "SELECT COUNT(DISTINCT album_artist) FROM albums"
        ).fetchone()[0]
        total_seconds = c.execute(
            "SELECT COALESCE(SUM(play_time), 0) FROM artists"
        ).fetchone()[0]
        total_plays = c.execute(
            "SELECT COALESCE(SUM(play_count), 0) FROM tracks_with_stats"
        ).fetchone()[0]
        albums_played = c.execute(
            "SELECT COUNT(*) FROM albums WHERE play_count_avg > 0"
        ).fetchone()[0]
        top_artist_row = c.execute(
            "SELECT name, play_time FROM artists"
            " WHERE play_time > 0 ORDER BY play_time DESC LIMIT 1"
        ).fetchone()
        return LibraryStats(
            track_count=track_count,
            album_count=album_count,
            artist_count=artist_count,
            total_play_seconds=float(total_seconds),
            total_track_plays=int(total_plays),
            albums_played=albums_played,
            top_artist_name=top_artist_row["name"] if top_artist_row else None,
            top_artist_seconds=(
                float(top_artist_row["play_time"]) if top_artist_row else None
            ),
            top_tracks=self.top_tracks(top_tracks_limit),
        )

    def set_favorite(self, file_path: "Path | str", favorite: bool) -> None:
        """Set or clear the favorite flag for the track at *file_path*.

        *file_path* may be a track's own file_path or any of its delivery uris
        (a queued bandcamp:// stream uri whose track has since collapsed onto its
        local file); _resolve_track_id redirects the latter to the surviving
        row so the favorite lands on the canonical track (KAMP-541).
        """
        tid = self._resolve_track_id(file_path)
        self._write_track_stats(tid, favorite=int(favorite))
        self._conn.commit()
        if self.on_fields_changed:
            self.on_fields_changed({"track.favorite"})

    # -- Multi-value genre (KAMP-586) ---------------------------------------

    def _set_track_genres(self, track_id: int, names: list[str]) -> str:
        """Replace *track_id*'s genres; return the canonical "; "-joined string.

        The single chokepoint for genre-to-DB writes (KAMP-586). Strips blanks,
        dedups case-insensitively (first-seen casing becomes canonical via the
        NOCASE-unique genres table), rewrites the track's track_genres rows, and
        syncs the denormalized tracks.genre so the normalized and display forms
        never drift. Caller commits.

        NOTE (KAMP-601): this updates tracks.genre but does NOT refresh the FTS
        index. Runtime callers must reindex afterwards (apply_genres calls
        _refresh_track_fts_row; the scanner's upsert_many ends in _rebuild_fts) or
        genre search goes stale. It is intentionally left out here because this
        also runs inside the v56 migration backfill, where _refresh_track_fts_row
        is forbidden — future runtime producers (KAMP-587/588/591) must reindex.
        """
        seen: dict[str, str] = {}
        for raw in names:
            name = raw.strip()
            if not name:
                continue
            # KAMP-607: route a merged-away genre to its target before dedup, so
            # scan, Last.fm enrichment, manual edits, and bandcamp keywords all
            # land on the surviving genre. No chains exist (enforced at merge
            # creation), so a single hop suffices. Same .casefold() folding as the
            # dedup below, so the map and the dedup can never disagree.
            name = self._merge_map.get(name.casefold(), name)
            if name.casefold() not in seen:
                seen[name.casefold()] = name

        self._conn.execute("DELETE FROM track_genres WHERE track_id = ?", (track_id,))
        canonical: list[str] = []
        for name in seen.values():
            self._conn.execute(
                "INSERT OR IGNORE INTO genres (name) VALUES (?)", (name,)
            )
            row = self._conn.execute(
                "SELECT id, name FROM genres WHERE name = ? COLLATE NOCASE", (name,)
            ).fetchone()
            self._conn.execute(
                "INSERT OR IGNORE INTO track_genres (track_id, genre_id) VALUES (?, ?)",
                (track_id, row["id"]),
            )
            canonical.append(row["name"])  # canonical casing from the genres table
        joined = "; ".join(sorted(canonical, key=str.casefold))
        self._conn.execute(
            "UPDATE tracks SET genre = ? WHERE id = ?", (joined, track_id)
        )
        return joined

    def apply_genres(
        self,
        track_ids: list[int],
        genres: list[str],
        *,
        mode: str = "replace",
    ) -> None:
        """Apply *genres* to every track in *track_ids* (DB only — no file I/O).

        The shared write path for the genre sprint (KAMP-586). ``replace`` sets
        each track's genres to exactly *genres*; ``merge`` adds them to whatever
        the track already has. Refreshes the affected albums' genre union and
        signals magic-playlist recompute. File writes are the caller's job (the
        album-meta endpoint writes them in its is_remote-guarded loop).

        NOTE: ``merge`` is a seam for later producers (KAMP-587/588/591); it is
        mechanism-tested only and its dedup/casing contract firms up when its
        first consumer lands.
        """
        if not track_ids:
            return
        for track_id in track_ids:
            if mode == "merge":
                existing = [
                    r["name"]
                    for r in self._conn.execute(
                        "SELECT g.name FROM track_genres tg"
                        " JOIN genres g ON g.id = tg.genre_id"
                        " WHERE tg.track_id = ?",
                        (track_id,),
                    ).fetchall()
                ]
                self._set_track_genres(track_id, existing + genres)
            else:
                self._set_track_genres(track_id, genres)
        # Refresh the album-genre union for the affected albums.
        placeholders = ",".join("?" for _ in track_ids)
        album_ids = [
            r["album_id"]
            for r in self._conn.execute(
                f"SELECT DISTINCT album_id FROM tracks"
                f" WHERE id IN ({placeholders}) AND album_id IS NOT NULL",
                track_ids,
            ).fetchall()
        ]
        for album_id in album_ids:
            self._refresh_album_genre(album_id)
        # Keep the FTS genre column current so an edited genre is immediately
        # searchable (KAMP-601), mirroring update_track_artist. Per-row reindex,
        # not a full _rebuild_fts, since apply_genres can be an album/library-wide
        # bulk call. Before the commit so genre + FTS land atomically.
        for track_id in track_ids:
            self._refresh_track_fts_row(track_id)
        self._conn.commit()
        if self.on_fields_changed:
            self.on_fields_changed({"track.genre"})

    def _refresh_album_genre(self, album_id: int) -> None:
        """Recompute one album's denormalized genre as the DISTINCT track union.

        SQLite forbids GROUP_CONCAT(DISTINCT x, sep), so the distinct set is
        collected in a subquery first. Caller commits.
        """
        self._conn.execute(
            "UPDATE albums SET genre = COALESCE("
            "  (SELECT GROUP_CONCAT(name, '; ') FROM"
            "     (SELECT DISTINCT g.name FROM track_genres tg"
            "        JOIN genres g ON g.id = tg.genre_id"
            "        JOIN tracks t ON t.id = tg.track_id"
            "      WHERE t.album_id = ? ORDER BY g.name COLLATE NOCASE)), '')"
            " WHERE id = ?",
            (album_id, album_id),
        )

    def all_genres(self) -> list[str]:
        """Return every genre applied to at least one track, sorted (KAMP-586).

        Backs the album-edit autocomplete and the genre sidebar (KAMP-550).
        A genre whose last track link was removed is an orphan: its
        ``genres``-table row lingers (``_set_track_genres`` only INSERTs OR
        IGNOREs, never deletes) but it must not appear in the list, or a genre
        no album carries would haunt the sidebar. Joining ``track_genres``
        drops orphans and keeps this list consistent with the per-album genre
        sets, which are already derived from ``track_genres``.
        """
        return [
            r["name"]
            for r in self._conn.execute(
                "SELECT DISTINCT g.name FROM genres g"
                " JOIN track_genres tg ON tg.genre_id = g.id"
                " ORDER BY g.name COLLATE NOCASE"
            ).fetchall()
        ]

    def genres_for_track(self, track_id: int) -> list[str]:
        """Canonical genre names linked to *track_id*, sorted NOCASE (KAMP-606).

        Reads the normalized track_genres rows so callers get exact canonical
        casing without re-parsing the denormalized "; "-joined tracks.genre
        (a genre name may itself contain "; ").
        """
        return [
            r["name"]
            for r in self._conn.execute(
                "SELECT g.name FROM track_genres tg"
                " JOIN genres g ON g.id = tg.genre_id"
                " WHERE tg.track_id = ?"
                " ORDER BY g.name COLLATE NOCASE",
                (track_id,),
            ).fetchall()
        ]

    def remove_genre(self, name: str) -> int:
        """Remove *name* from every track and delete it from the vocabulary (KAMP-606).

        Strips the genre from all tagged tracks' normalized rows (and the
        denormalized tracks.genre, via the _set_track_genres chokepoint), deletes
        the now-orphaned genres row, and refreshes the affected albums' genre
        union plus the FTS index. DB only — the caller writes the stripped tag to
        the audio files (the DELETE endpoint's is_remote-guarded loop), exactly
        as apply_genres leaves file I/O to its caller. Returns the number of
        tracks that carried the genre (0 if there is no such genre).
        """
        row = self._conn.execute(
            "SELECT id FROM genres WHERE name = ? COLLATE NOCASE", (name,)
        ).fetchone()
        if row is None:
            return 0
        genre_id = row["id"]
        track_ids = [
            r["track_id"]
            for r in self._conn.execute(
                "SELECT track_id FROM track_genres WHERE genre_id = ?", (genre_id,)
            ).fetchall()
        ]
        # Affected albums, snapshotted before the mutation.
        album_ids: list[int] = []
        if track_ids:
            placeholders = ",".join("?" for _ in track_ids)
            album_ids = [
                r["album_id"]
                for r in self._conn.execute(
                    f"SELECT DISTINCT album_id FROM tracks"
                    f" WHERE id IN ({placeholders}) AND album_id IS NOT NULL",
                    track_ids,
                ).fetchall()
            ]
        # Rewrite each track's genres to everything BUT the removed one. Deriving
        # the survivors from track_genres (canonical rows), never from splitting
        # the "; "-joined tracks.genre, keeps casing exact and is immune to a
        # genre name that itself contains the delimiter.
        for tid in track_ids:
            remaining = [
                r["name"]
                for r in self._conn.execute(
                    "SELECT g.name FROM track_genres tg"
                    " JOIN genres g ON g.id = tg.genre_id"
                    " WHERE tg.track_id = ? AND tg.genre_id != ?",
                    (tid, genre_id),
                ).fetchall()
            ]
            self._set_track_genres(tid, remaining)
        # Delete the now-orphaned vocabulary row (the issue wants it gone from the
        # DB, not merely hidden by all_genres' JOIN). Its track_genres rows are
        # already gone via the rewrites above, so ON DELETE CASCADE is a no-op.
        self._conn.execute("DELETE FROM genres WHERE id = ?", (genre_id,))
        # KAMP-607: if this genre was a merge target, deleting its genres row
        # cascades (ON DELETE CASCADE on genre_merges.target_id) the merges pointing
        # at it, so its sources become un-merged. Refresh the cached map to match.
        for album_id in album_ids:
            self._refresh_album_genre(album_id)
        for tid in track_ids:
            self._refresh_track_fts_row(tid)
        self._conn.commit()
        self._load_merge_map()
        if self.on_fields_changed:
            self.on_fields_changed({"track.genre"})
        return len(track_ids)

    def _load_merge_map(self) -> None:
        """Refresh the in-memory genre merge map from genre_merges (KAMP-607).

        Keyed on source.casefold() -> target NAME, resolving target_id through the
        genres table so the map follows a rename of the target automatically. Same
        folding as _set_track_genres' dedup. Reassigns the whole dict (one atomic
        reference swap) so background scan/enrichment threads reading the map never
        see a torn state — no lock needed.
        """
        self._merge_map = {
            r["source"].casefold(): r["target"]
            for r in self._conn.execute(
                "SELECT gm.source AS source, g.name AS target"
                " FROM genre_merges gm JOIN genres g ON g.id = gm.target_id"
            ).fetchall()
        }

    def list_genre_merges(self) -> list[dict[str, str]]:
        """All active genre merges as {source, target}, sorted by source (KAMP-607)."""
        return [
            {"source": r["source"], "target": r["target"]}
            for r in self._conn.execute(
                "SELECT gm.source AS source, g.name AS target"
                " FROM genre_merges gm JOIN genres g ON g.id = gm.target_id"
                " ORDER BY gm.source COLLATE NOCASE"
            ).fetchall()
        ]

    def remove_genre_merge(self, source: str) -> None:
        """Delete the merge rule for *source* (KAMP-610).

        Future-only: inbound *source* tags stop mapping to the target, but tracks
        already retagged under the rule keep the target (no retroactive un-tag).
        Refreshes the in-memory map. No-op if there is no such rule.
        """
        self._conn.execute(
            "DELETE FROM genre_merges WHERE source = ? COLLATE NOCASE", (source,)
        )
        self._conn.commit()
        self._load_merge_map()

    def add_allowlist_entry(self, name: str) -> None:
        """Add a user entry to the genre allow list (KAMP-610).

        Persisted overlay merged on top of the shipped data/genres.txt at load
        time (daemon-side). Case-insensitively unique; a blank name is rejected.
        """
        name = name.strip()
        if not name:
            raise ValueError("genre name is required")
        if ";" in name:
            raise ValueError("genre names cannot contain ';'")
        self._conn.execute(
            "INSERT OR IGNORE INTO genre_allowlist_extras (name) VALUES (?)", (name,)
        )
        self._conn.commit()

    def list_allowlist_extras(self) -> list[str]:
        """User-added allow-list entries, sorted NOCASE (KAMP-610)."""
        return [
            r["name"]
            for r in self._conn.execute(
                "SELECT name FROM genre_allowlist_extras ORDER BY name COLLATE NOCASE"
            ).fetchall()
        ]

    def clear_allowlist_extras(self) -> None:
        """Revert the allow list to the shipped default by dropping all extras (KAMP-610)."""
        self._conn.execute("DELETE FROM genre_allowlist_extras")
        self._conn.commit()

    def validate_genre_merge(self, source: str, target: str) -> None:
        """Raise ValueError if merging *source* into *target* is not allowed (KAMP-607).

        No self-merge and no chains: a merge target may not itself be a source,
        and a source may not already be a target of another merge.
        """
        source = source.strip()
        target = target.strip()
        if not source or not target:
            raise ValueError("source and target are required")
        if source.casefold() == target.casefold():
            raise ValueError("a genre cannot be merged into itself")
        if self._conn.execute(
            "SELECT 1 FROM genre_merges WHERE source = ? COLLATE NOCASE", (target,)
        ).fetchone():
            raise ValueError(
                "the target is already merged into another genre (no chains)"
            )
        if self._conn.execute(
            "SELECT 1 FROM genre_merges gm JOIN genres g ON g.id = gm.target_id"
            " WHERE g.name = ? COLLATE NOCASE",
            (source,),
        ).fetchone():
            raise ValueError("the source is a merge target and cannot be merged")

    def create_genre_merge(self, source: str, target: str) -> int:
        """Merge *source* into *target* (KAMP-607).

        Records the source->target rule, retroactively retags every track
        carrying the source to the target (DB only — the caller writes the mapped
        tag to the files, like remove_genre), and deletes the now-orphaned source
        vocabulary row. Returns the number of retagged tracks. Re-validates
        internally. Caller need not commit.
        """
        self.validate_genre_merge(source, target)
        source = source.strip()
        target = target.strip()
        # Resolve the target to a genres.id (create the row if the survivor didn't
        # exist yet — the retro-retag below would create it anyway). target_id is an
        # FK, so the merge follows a later rename and cascades away on removal.
        self._conn.execute("INSERT OR IGNORE INTO genres (name) VALUES (?)", (target,))
        target_id = self._conn.execute(
            "SELECT id FROM genres WHERE name = ? COLLATE NOCASE", (target,)
        ).fetchone()["id"]
        # Replace any existing rule for this source, then refresh the cache so the
        # retro-retag below maps source -> target through _set_track_genres.
        self._conn.execute(
            "DELETE FROM genre_merges WHERE source = ? COLLATE NOCASE", (source,)
        )
        self._conn.execute(
            "INSERT INTO genre_merges (source, target_id) VALUES (?, ?)",
            (source, target_id),
        )
        self._load_merge_map()
        src_row = self._conn.execute(
            "SELECT id FROM genres WHERE name = ? COLLATE NOCASE", (source,)
        ).fetchone()
        track_ids: list[int] = []
        album_ids: list[int] = []
        if src_row is not None:
            genre_id = src_row["id"]
            track_ids = [
                r["track_id"]
                for r in self._conn.execute(
                    "SELECT track_id FROM track_genres WHERE genre_id = ?", (genre_id,)
                ).fetchall()
            ]
            if track_ids:
                placeholders = ",".join("?" for _ in track_ids)
                album_ids = [
                    r["album_id"]
                    for r in self._conn.execute(
                        f"SELECT DISTINCT album_id FROM tracks"
                        f" WHERE id IN ({placeholders}) AND album_id IS NOT NULL",
                        track_ids,
                    ).fetchall()
                ]
            # Re-applying each track's current genres routes source -> target via
            # the freshly-loaded map inside _set_track_genres.
            for tid in track_ids:
                self._set_track_genres(tid, self.genres_for_track(tid))
            # The source is now orphaned (no track links it). Drop its vocab row;
            # the string-keyed merge rule keeps mapping future inbound source.
            self._conn.execute("DELETE FROM genres WHERE id = ?", (genre_id,))
        for album_id in album_ids:
            self._refresh_album_genre(album_id)
        for tid in track_ids:
            self._refresh_track_fts_row(tid)
        self._conn.commit()
        if self.on_fields_changed:
            self.on_fields_changed({"track.genre"})
        return len(track_ids)

    def validate_genre_rename(self, old: str, new: str) -> None:
        """Raise ValueError if renaming *old* to *new* is not allowed (KAMP-608).

        *old* isn't inspected here (rename_genre no-ops on an absent genre); this
        guards *new*.
        """
        new = new.strip()
        if not new:
            raise ValueError("new genre name is required")
        if ";" in new:
            raise ValueError("genre names cannot contain ';'")
        # Renaming ONTO a merged-away name would land the file tag on `new` but the
        # DB on that name's merge target (via _set_track_genres) — a silent file/DB
        # divergence. Reject and point the user at the surviving genre.
        target = self._merge_map.get(new.casefold())
        if target is not None:
            raise ValueError(
                f"'{new}' is merged into '{target}'; edit '{target}' instead"
            )

    def rename_genre(self, old: str, new: str) -> int:
        """Rename genre *old* to *new*, applied to every tagged track (KAMP-608).

        DB only — the caller writes the new tag to the files (like remove_genre).
        Renaming onto an existing genre folds *old* into it (a one-time union, not
        a persistent merge rule). Returns the number of retagged tracks (0 if
        *old* has no genre). Re-validates internally.
        """
        self.validate_genre_rename(old, new)
        new = new.strip()
        old_row = self._conn.execute(
            "SELECT id FROM genres WHERE name = ? COLLATE NOCASE", (old,)
        ).fetchone()
        if old_row is None:
            return 0
        old_id = old_row["id"]
        # Snapshot the affected tracks + albums before the retag loop mutates
        # track_genres under us.
        track_ids = [
            r["track_id"]
            for r in self._conn.execute(
                "SELECT track_id FROM track_genres WHERE genre_id = ?", (old_id,)
            ).fetchall()
        ]
        album_ids: list[int] = []
        if track_ids:
            placeholders = ",".join("?" for _ in track_ids)
            album_ids = [
                r["album_id"]
                for r in self._conn.execute(
                    f"SELECT DISTINCT album_id FROM tracks"
                    f" WHERE id IN ({placeholders}) AND album_id IS NOT NULL",
                    track_ids,
                ).fetchall()
            ]
        existing = self._conn.execute(
            "SELECT id FROM genres WHERE name = ? COLLATE NOCASE", (new,)
        ).fetchone()
        if existing is not None and existing["id"] != old_id:
            # Collision: fold `old` into the existing survivor (one-time union). The
            # survivor's canonical casing wins — _set_track_genres resolves `new` to
            # the existing row.
            for tid in track_ids:
                replaced = [
                    new if g.casefold() == old.casefold() else g
                    for g in self.genres_for_track(tid)
                ]
                self._set_track_genres(tid, replaced)
            # Keep any KAMP-607 merges that targeted `old` valid by re-pointing them
            # at the survivor, then drop the now-orphaned `old` vocab row.
            self._conn.execute(
                "UPDATE genre_merges SET target_id = ? WHERE target_id = ?",
                (existing["id"], old_id),
            )
            self._conn.execute("DELETE FROM genres WHERE id = ?", (old_id,))
        else:
            # In-place rename (brand-new name, or a case-only change to the same
            # row). The id is unchanged, so a genre_merges.target_id pointing at it
            # follows automatically.
            self._conn.execute("UPDATE genres SET name = ? WHERE id = ?", (new, old_id))
            # Resync each track's denormalized "; "-joined string to the new name.
            for tid in track_ids:
                self._set_track_genres(tid, self.genres_for_track(tid))
        for album_id in album_ids:
            self._refresh_album_genre(album_id)
        for tid in track_ids:
            self._refresh_track_fts_row(tid)
        self._conn.commit()
        # An in-place rename of a merge target changes its resolved name; a collision
        # re-pointed target_ids. Either way, refresh the cached map.
        self._load_merge_map()
        if self.on_fields_changed:
            self.on_fields_changed({"track.genre"})
        return len(track_ids)

    def update_album_meta(
        self,
        album_artist: str,
        album: str,
        *,
        genre: str | None = None,
        label: str | None = None,
        release_date: str | None = None,
        mb_release_id: str | None = None,
        tag_sources: "TagSourceChanges | None" = None,
    ) -> list[Track]:
        """Write genre, label, release_date, and/or mb_release_id to every track in *album*.

        Returns the updated Track objects.  Only the provided (non-None) fields
        are changed; the others are left as-is in the database.

        *tag_sources* (KAMP-840) is committed with the update. It may name
        ``genre`` too: the album-meta endpoint writes genres through
        ``apply_genres`` and this call follows it, so the record lands here
        even when no scalar field changes. A user ``release_date`` here is
        the marker KAMP-759 lacked for telling an edit from a synced date.
        """
        # Recorded first so it shares a transaction with the UPDATE below; the
        # early returns commit it on their own.
        self._record_tag_sources(tag_sources or {})
        sets: list[str] = []
        params: list[object] = []
        if genre is not None:
            sets.append("genre = ?")
            params.append(genre)
        if label is not None:
            sets.append("label = ?")
            params.append(label)
        if release_date is not None:
            sets.append("release_date = ?")
            params.append(release_date)
        if mb_release_id is not None:
            sets.append("mb_release_id = ?")
            params.append(mb_release_id)
        if not sets:
            self._conn.commit()
            return self.tracks_for_album(album_artist, album)
        album_id = self._album_id(album_artist, album)
        if album_id is None:
            self._conn.commit()
            return []
        params.append(album_id)
        self._conn.execute(
            f"UPDATE tracks SET {', '.join(sets)} WHERE album_id = ?",
            params,
        )
        # KAMP-841: the edit's stale check, after the UPDATE it checks. The
        # provenance above is recorded first for the early returns.
        self._note_review_tag_changes(
            [
                r[0]
                for r in self._conn.execute(
                    "SELECT id FROM tracks WHERE album_id = ?", (album_id,)
                )
            ],
            honour_expected=False,
        )
        # Keep the albums row in sync with track-level metadata fields.
        album_sets: list[str] = []
        album_meta: list[object] = []
        for col, val in [
            ("genre", genre),
            ("label", label),
            ("release_date", release_date),
            ("mb_release_id", mb_release_id),
        ]:
            if val is not None:
                album_sets.append(f"{col} = ?")
                album_meta.append(val)
        if album_sets:
            album_meta.append(album_id)
            self._conn.execute(
                f"UPDATE albums SET {', '.join(album_sets)} WHERE id = ?",
                album_meta,
            )
        self._conn.commit()
        self._flush_review_notice()
        return self.tracks_for_album(album_artist, album)

    def mark_album_art_embedded(
        self, album_artist: str, album: str, file_paths: list[Path]
    ) -> None:
        """Mark successfully art-embedded tracks as having art and update their mtime.

        Sets ``embedded_art=1`` and ``file_mtime`` to the current time for
        every track whose path appears in *file_paths*.  Only tracks matching
        both the album identity and the given paths are touched — other tracks
        in the album (e.g. those skipped due to a playback lock) are left as-is.
        """
        import time

        now = time.time()
        album_id = self._album_id(album_artist, album)
        if album_id is None:
            return
        str_paths = [str(p) for p in file_paths]
        placeholders = ",".join("?" * len(str_paths))
        # Write the file source's art fields in track_sources (KAMP-539) — the uri
        # of a file source is the on-disk path, so the given paths address them
        # directly; the legacy tracks.embedded_art/file_mtime the view derives.
        self._conn.execute(
            f"UPDATE track_sources SET embedded_art = 1, file_mtime = ?"
            f" WHERE kind = 'file' AND uri IN ({placeholders})"
            f" AND track_id IN (SELECT id FROM tracks WHERE album_id = ?)",
            [now, *str_paths, album_id],
        )
        # Update the album row's aggregate art fields.
        self._conn.execute(
            "UPDATE albums SET embedded_art = 1, art_version = ? WHERE id = ?",
            (now, album_id),
        )
        self._conn.commit()

    def update_track_mb_recording_id(
        self,
        track_id: int,
        mb_recording_id: str,
        *,
        tag_sources: "TagSourceChanges | None" = None,
    ) -> Track | None:
        """Write mb_recording_id to a single track in the database.

        Returns the updated Track, or None if the track_id is not found.
        *tag_sources* (KAMP-840) lands in the same commit.
        """
        self._conn.execute(
            "UPDATE tracks SET mb_recording_id = ? WHERE id = ?",
            (mb_recording_id, track_id),
        )
        self._record_edit_tag_sources(tag_sources, [track_id])
        self._conn.commit()
        self._flush_review_notice()
        row = self._conn.execute(
            "SELECT * FROM tracks_with_stats WHERE id = ?", (track_id,)
        ).fetchone()
        return _row_to_track(row) if row else None

    def toggle_album_favorite(
        self, album_artist: str, album: str, favorite: bool
    ) -> None:
        """Set or clear the favorite flag on the album row."""
        self._conn.execute(
            "UPDATE albums SET favorite = ? WHERE album_artist = ? COLLATE NOCASE AND album = ? COLLATE NOCASE",
            (int(favorite), album_artist, album),
        )
        self._conn.commit()
        if self.on_fields_changed:
            self.on_fields_changed({"album.favorite"})

    def _album_genre_maps(
        self, album_ids: list[int] | None = None
    ) -> tuple[dict[int, list[str]], dict[int, list[str]]]:
        """Return (genres_by_album, genres_by_track) for ``albums()`` (KAMP-550).

        *album_ids* (KAMP-615): when given, ``genres_by_album`` is scoped to just
        those albums (for ``top_albums()``, which returns only named albums), and
        ``genres_by_track`` comes back empty — the scoped callers have no
        missing-album entries. ``None`` computes both maps for the whole library.

        Both map to a NOCASE-sorted list of genre names. ``genres.name`` is
        already the single canonical casing, so each list is duplicate-free.

        Split into two SQL-aggregated passes (KAMP-615) instead of one 78k-row
        (track x genre) scan + Python dedup, which held the GIL and collapsed
        under the concurrent startup fan-out (8 concurrent albums() = ~18s):

        - ``genres_by_album`` uses ``SELECT DISTINCT album_id, name`` so SQLite
          collapses each album's genres to one row per (album, genre); the
          Python side just appends.
        - ``genres_by_track`` is fetched ONLY for missing-album tracks
          (``album = ''``). INVARIANT: it is only ever indexed by an
          ``albums()`` missing-album ``missing_track_id``, and the main UNION
          defines those entries as exactly ``WHERE t.album = ''`` — the same
          predicate — so this restriction is behaviour-preserving. Do not index
          this map by an arbitrary track id.

        The ``, g.name`` tie-break after ``COLLATE NOCASE`` makes ordering
        deterministic across SQLite versions (dev 3.51 vs the bundled/CI older
        build) for any hypothetical case-variant genres.
        """
        if album_ids is not None:
            scope = f" AND t.album_id IN ({','.join('?' * len(album_ids))})"
            params: tuple[int, ...] = tuple(album_ids)
        else:
            scope, params = "", ()
        genres_by_album: dict[int, list[str]] = {}
        if album_ids is None or album_ids:
            for gr in self._conn.execute(
                "SELECT DISTINCT t.album_id AS aid, g.name AS name"
                " FROM track_genres tg"
                " JOIN genres g ON g.id = tg.genre_id"
                " JOIN tracks t ON t.id = tg.track_id"
                " WHERE t.album_id IS NOT NULL"
                + scope
                + " ORDER BY g.name COLLATE NOCASE, g.name",
                params,
            ).fetchall():
                genres_by_album.setdefault(gr["aid"], []).append(gr["name"])
        genres_by_track: dict[int, list[str]] = {}
        if album_ids is None:
            for gr in self._conn.execute(
                "SELECT t.id AS tid, g.name AS name"
                " FROM track_genres tg"
                " JOIN genres g ON g.id = tg.genre_id"
                " JOIN tracks t ON t.id = tg.track_id"
                " WHERE t.album = ''"
                " ORDER BY g.name COLLATE NOCASE, g.name"
            ).fetchall():
                genres_by_track.setdefault(gr["tid"], []).append(gr["name"])
        return genres_by_album, genres_by_track

    def albums(
        self, sort: str = "album_artist", sort_dir: str | None = None
    ) -> list[AlbumInfo]:
        """Return one AlbumInfo per album (named albums from the albums table,
        plus one virtual entry per track that has no album tag).

        Named albums are read directly from the ``albums`` table with a minimal
        LEFT JOIN to ``tracks`` for per-track aggregates (track_count,
        has_favorite_track). Missing-album tracks each appear as their own entry
        via a UNION ALL branch, unchanged from the pre-KAMP-418 behaviour.

        *sort* must be one of: ``album_artist`` (default), ``album``,
        ``date_added``, ``last_played``, ``most_played``.  Unknown values fall
        back to ``album_artist``.

        *sort_dir* must be ``"asc"`` or ``"desc"``; ``None`` (default) uses the
        natural direction for the chosen sort key (ASC for text fields, DESC for
        date/play fields) so the historical ordering is preserved.
        """
        clause = _SORT_CLAUSES.get(sort, _SORT_CLAUSES["album_artist"])
        if sort_dir in ("asc", "desc"):
            dir_sql = sort_dir.upper()
        else:
            dir_sql = _DEFAULT_SORT_DIR.get(sort, "ASC")
        order_by = clause.format(dir=dir_sql)
        rows = self._conn.execute(f"""
            SELECT
                {_NAMED_ALBUM_COLUMNS}
            {_NAMED_ALBUM_FROM}
            GROUP BY a.id
            UNION ALL
            -- Missing-album tracks: each track with album='' appears as its own
            -- virtual entry; file_path is the unique identifier for these entries.
            SELECT
                0                   AS album_id,
                t.id                AS missing_track_id,
                t.album_artist,
                t.title             AS album,
                t.release_date,
                {_EFFECTIVE_SOURCE_EXPR} AS album_source,
                NULL                AS sale_item_id,
                0                   AS is_favorite,
                t.date_added        AS sort_date_added,
                t.last_played       AS sort_last_played,
                CAST(t.play_count AS REAL) AS sort_play_count_avg,
                NULLIF(t.release_date, '')  AS sort_release_date,
                t.file_mtime        AS art_version,
                t.embedded_art      AS has_art,
                1                   AS missing_album,
                t.file_path,
                1                   AS track_count,
                t.favorite          AS has_favorite_track,
                0                   AS in_bc,
                0                   AS is_preorder,
                0                   AS num_streamable_tracks,
                ''                  AS album_url,
                NULL                AS display_album,
                NULL                AS display_album_artist,
                t.title             AS sort_album
            FROM tracks_with_stats t
            WHERE t.album = ''
              -- KAMP-810: a wishlist release with an empty title has no album
              -- row either, and must not become a missing-album card.
              AND t.is_wishlist = 0
            ORDER BY {order_by}
            """).fetchall()  # noqa: S608 — order_by is from a whitelist, not user input
        # Per-album genre union (KAMP-550), resolved once for the whole result.
        genres_by_album, genres_by_track = self._album_genre_maps()
        return [
            self._album_info_from_row(r, genres_by_album, genres_by_track) for r in rows
        ]

    @staticmethod
    def _album_info_from_row(
        r: sqlite3.Row,
        genres_by_album: dict[int, list[str]],
        genres_by_track: dict[int, list[str]],
    ) -> AlbumInfo:
        """Map one albums()/top_albums() result row to an AlbumInfo.

        The single AlbumInfo construction site (KAMP-550) shared by both queries
        so a new field can't be added to one and forgotten on the other. Rows
        from the named branch (missing_album=0) resolve genres by album_id; the
        missing-album branch resolves by missing_track_id.
        """
        return AlbumInfo(
            album_id=r["album_id"],
            missing_track_id=r["missing_track_id"],
            album_artist=r["album_artist"],
            album=r["album"],
            release_date=r["release_date"],
            track_count=r["track_count"],
            has_art=bool(r["has_art"]),
            missing_album=bool(r["missing_album"]),
            file_path=r["file_path"],
            art_version=r["art_version"],
            added_at=r["sort_date_added"],
            last_played_at=r["sort_last_played"],
            play_count_avg=r["sort_play_count_avg"] or 0.0,
            favorite=bool(r["is_favorite"]),
            has_favorite_track=bool(r["has_favorite_track"]),
            source=r["album_source"],
            has_remote_tracks=r["album_source"] != "local",
            in_bandcamp_collection=bool(r["in_bc"]),
            is_preorder=bool(r["is_preorder"]),
            num_streamable_tracks=r["num_streamable_tracks"],
            album_url=r["album_url"] or "",
            sale_item_id=r["sale_item_id"],
            display_album=r["display_album"],
            display_album_artist=r["display_album_artist"],
            genres=(
                genres_by_track.get(r["missing_track_id"], [])
                if r["missing_album"]
                else genres_by_album.get(r["album_id"], [])
            ),
        )

    def top_albums(
        self, metric: str, limit: int | None = None, since: float | None = None
    ) -> list[AlbumInfo]:
        """Return the top named albums by *metric* (KAMP-615).

        *metric* is a key of ``_TOP_ALBUM_METRICS`` (``most_played`` /
        ``last_played``); anything else raises ``ValueError``. *limit* caps the
        count (``None`` = all matching). *since* (unix seconds), for
        ``last_played`` only, restricts to plays at or after that time (the Last
        Played module's day-window).

        This is the fast path behind the home modules that previously fetched the
        entire ``albums()`` result and sliced it client-side — repeatedly, on
        every track change — which forced a whole-library aggregate + genre pass
        each time. Here the ranking reads the denormalized ``albums`` table
        directly (no per-track view materialization), then the AlbumInfo columns
        and genres are computed for ONLY the top-N albums. Unlike ``albums()``
        this returns named albums only: missing-album (untagged) tracks never
        appear in these modules.
        """
        try:
            col, presence = _TOP_ALBUM_METRICS[metric]
        except KeyError:
            raise ValueError(f"unknown top-albums metric: {metric!r}") from None
        where = presence
        params: list[Any] = []
        if metric == "last_played" and since is not None:
            where += " AND last_played_at >= ?"
            params.append(since)
        # Rank cheaply off the denormalized albums columns. Tie-break matches the
        # _SORT_CLAUSES secondary key so ordering is identical to albums().
        sql = (
            f"SELECT id FROM albums WHERE {where}"  # noqa: S608 - col/where are whitelisted
            f" ORDER BY {col} DESC, album_artist COLLATE NOCASE"
        )
        if limit is not None:
            sql += " LIMIT ?"
            params.append(limit)
        ids = [r["id"] for r in self._conn.execute(sql, params).fetchall()]
        if not ids:
            return []
        placeholders = ",".join("?" * len(ids))
        rows = self._conn.execute(
            f"SELECT {_NAMED_ALBUM_COLUMNS} {_NAMED_ALBUM_FROM}"  # noqa: S608 - constant projection
            f" WHERE a.id IN ({placeholders}) GROUP BY a.id",
            ids,
        ).fetchall()
        by_id = {r["album_id"]: r for r in rows}
        genres_by_album, genres_by_track = self._album_genre_maps(ids)
        # IN() does not preserve order — re-emit in the ranked id order.
        return [
            self._album_info_from_row(by_id[i], genres_by_album, genres_by_track)
            for i in ids
            if i in by_id
        ]

    def artists(self) -> list[str]:
        """Return a sorted, deduplicated list of album_artist values.

        Queries the albums table (~1k rows) rather than tracks (~10k rows).
        COLLATE NOCASE on the albums.UNIQUE constraint means no case duplicates exist.
        """
        rows = self._conn.execute(
            "SELECT DISTINCT album_artist FROM albums ORDER BY album_artist COLLATE NOCASE"
        ).fetchall()
        return [r["album_artist"] for r in rows]

    def _album_id(self, album_artist: str, album: str) -> int | None:
        """Return the albums.id for the given (album_artist, album) pair, or None."""
        row = self._conn.execute(
            "SELECT id FROM albums WHERE album_artist = ? COLLATE NOCASE AND album = ? COLLATE NOCASE",
            (album_artist, album),
        ).fetchone()
        return row["id"] if row else None

    def album_name_exists(self, album_artist: str, album: str) -> bool:
        """Return True if any albums row matches (album_artist, album) case-insensitively."""
        return self._album_id(album_artist, album) is not None

    def tracks_for_album(self, album_artist: str, album: str) -> list[Track]:
        """Return tracks for a given album sorted by disc then track number.

        KAMP-541: after the collapse there is one canonical row per track (its
        local file and stream both live in track_sources), so the old local-wins
        de-dup filter is gone — every album row is returned.
        """
        album_id = self._album_id(album_artist, album)
        if album_id is None:
            return []
        rows = self._conn.execute(
            "SELECT * FROM tracks_with_stats WHERE album_id = ?"
            " ORDER BY disc_number, track_number",
            (album_id,),
        ).fetchall()
        return [_row_to_track(r) for r in rows]

    def tracks_for_genre(self, name: str) -> list[Track]:
        """Every track carrying *name* (NOCASE), as Track objects (KAMP-606).

        Backs the remove-genre endpoint's file-write loop, which needs each
        track's file_path + is_remote. Matches on the normalized track_genres
        link, not the denormalized string.
        """
        rows = self._conn.execute(
            "SELECT t.* FROM tracks_with_stats t"
            " JOIN track_genres tg ON tg.track_id = t.id"
            " JOIN genres g ON g.id = tg.genre_id"
            " WHERE g.name = ? COLLATE NOCASE"
            " ORDER BY t.id",
            (name,),
        ).fetchall()
        return [_row_to_track(r) for r in rows]

    def tracks_for_playlist(self, playlist_id: int) -> list[Track]:
        """Return Track objects for a playlist in playlist order."""
        rows = self._conn.execute(
            """
            SELECT t.*
            FROM playlist_tracks pt
            JOIN tracks_with_stats t ON t.id = pt.track_id
            WHERE pt.playlist_id = ?
            ORDER BY pt.position ASC
            """,
            (playlist_id,),
        ).fetchall()
        return [_row_to_track(r) for r in rows]

    def indexed_paths(self) -> set[Path]:
        """Return the set of local file paths currently in the index.

        KAMP-541: reads the `kind='file'` sources from track_sources, not
        `tracks WHERE source='local'`. After a track is collapsed its local file
        lives as a source of a canonical row whose `tracks.file_path` may be the
        streaming uri — enumerating file sources keeps that path "indexed" so the
        scanner does not re-fork a duplicate row for it. Stream sources are
        excluded (their uri is not a real filesystem path).
        """
        rows = self._conn.execute(
            "SELECT uri FROM track_sources WHERE kind = 'file'"
        ).fetchall()
        return {Path(r["uri"]) for r in rows}

    def indexed_paths_with_mtime(self) -> dict[Path, float | None]:
        """Return a mapping of local indexed file paths to their stored file_mtime.

        KAMP-541: reads `kind='file'` sources from track_sources (see
        indexed_paths). Stream sources are excluded — their URI is not a real
        filesystem path.
        """
        rows = self._conn.execute(
            "SELECT uri, file_mtime FROM track_sources WHERE kind = 'file'"
        ).fetchall()
        return {Path(r["uri"]): r["file_mtime"] for r in rows}

    def get_track_by_path(self, path: "str | Path") -> "Track | None":
        """Return the track for *path*, or None if not indexed.

        Accepts both Path objects and plain strings. Strings are used directly
        as the lookup key to avoid Path normalization corrupting remote URIs
        (e.g. Path("bandcamp://999/3") collapses to "bandcamp:/999/3" on POSIX).
        """
        # KAMP-552: resolve identity through track_sources.uri (any kind), never
        # through the view's derived file_path — that derives from the preferred
        # source, which is availability-ordered, so a track whose local file went
        # unavailable would surface its stream uri and a lookup by the local path
        # would miss. Matching any source uri finds the track by whichever delivery
        # the caller holds (a queued bandcamp:// stream uri, or a local path). A
        # moved/renamed local file's *old* path was repointed on its source, so it
        # matches nothing and still resolves to None.
        key = path if isinstance(path, str) else str(path)
        tid = self._resolve_track_id(key)
        if tid is None:
            return None
        row = self._conn.execute(
            "SELECT * FROM tracks_with_stats WHERE id = ?", (tid,)
        ).fetchone()
        return _row_to_track(row) if row else None

    def get_track_by_id(self, track_id: int) -> "Track | None":
        """Return the track with *track_id*, or None if not indexed."""
        row = self._conn.execute(
            "SELECT * FROM tracks_with_stats WHERE id = ?", (track_id,)
        ).fetchone()
        return _row_to_track(row) if row else None

    def get_track_by_recording_id(self, mb_recording_id: str) -> "Track | None":
        """Return the first track with *mb_recording_id*, or None."""
        if not mb_recording_id:
            return None
        row = self._conn.execute(
            "SELECT * FROM tracks_with_stats WHERE mb_recording_id = ?",
            (mb_recording_id,),
        ).fetchone()
        return _row_to_track(row) if row else None

    def download_overrides_for_sale_item(self, sale_item_id: str) -> DownloadOverrides:
        """Return the effective album names + user title edits for a download (KAMP-523).

        The ingest pipeline applies these to the downloaded files so a download
        carries the same (album_artist, album) as its streaming origin — using
        the metadata we already have instead of re-deriving it. album_artist and
        album are the *effective* names: the user's display_* override if set,
        else the synced album row's canonical value, else the bandcamp_collection
        band_name/item_title (which always exists for a download). This is what
        gives a standalone single its album name (Bandcamp singles ship with no
        album tag, so the file would otherwise land album-less and fork off a
        second card — KAMP-523 single case).

        titles carries per-track user renames keyed by track_number; a
        track_number appearing on more than one disc is dropped (ambiguous)
        rather than risk mis-applying a title across discs.

        Returns empty names only when the item is unknown (no album row and no
        collection row) — the caller then keeps the file's own tags.
        """
        album = self._conn.execute(
            "SELECT id, album, album_artist, display_album, display_album_artist"
            " FROM albums WHERE sale_item_id = ?",
            (sale_item_id,),
        ).fetchone()

        # KAMP-588: the Bandcamp tags cached on the collection row (independent of
        # any albums row) — stamped into the downloaded files as genres.
        kw_row = self._conn.execute(
            "SELECT keywords FROM bandcamp_collection WHERE sale_item_id = ?",
            (sale_item_id,),
        ).fetchone()
        genres: list[str] = (
            json.loads(kw_row["keywords"]) if kw_row and kw_row["keywords"] else []
        )

        titles: dict[int, str] = {}
        artists: dict[int, str] = {}
        if album is not None:

            def _collect(column: str) -> dict[int, str]:
                # Per-track overrides keyed by track_number; a number that
                # appears on more than one disc is ambiguous and dropped
                # (avoids cross-disc misapply).
                out: dict[int, str] = {}
                ambiguous: set[int] = set()
                for r in self._conn.execute(
                    f"SELECT track_number, {column} FROM tracks"
                    f" WHERE album_id = ? AND {_eff_source('tracks')} = 'bandcamp'"
                    f"   AND {column} IS NOT NULL AND {column} != ''",
                    (album["id"],),
                ).fetchall():
                    tno = r["track_number"]
                    if tno in out:
                        ambiguous.add(tno)
                    out[tno] = r[column]
                for tno in ambiguous:
                    out.pop(tno, None)
                return out

            titles = _collect("display_title")
            artists = _collect("display_artist")
            # KAMP-759: read the date from the stream tracks, not
            # albums.release_date. patch_release_date_for_remote_album updates
            # tracks without refreshing the album aggregate, so the album row
            # can still hold the year a backfill has since replaced.
            date_row = self._conn.execute(
                "SELECT MAX(release_date) FROM tracks"
                f" WHERE album_id = ? AND {_eff_source('tracks')} = 'bandcamp'",
                (album["id"],),
            ).fetchone()
            return DownloadOverrides(
                album_artist=album["display_album_artist"] or album["album_artist"],
                album=album["display_album"] or album["album"],
                titles=titles,
                artists=artists,
                genres=genres,
                release_date=(date_row[0] or "") if date_row else "",
            )

        # No synced album row (downloaded without syncing streaming rows): fall
        # back to the collection ledger, which the downloader always wrote. It
        # stores no release date, so the file keeps its own (KAMP-759 scope cut).
        bc = self._conn.execute(
            "SELECT band_name, item_title FROM bandcamp_collection"
            " WHERE sale_item_id = ?",
            (sale_item_id,),
        ).fetchone()
        if bc is None:
            return DownloadOverrides(album_artist="", album="", titles={})
        return DownloadOverrides(
            album_artist=(bc["band_name"] or "").strip(),
            album=(bc["item_title"] or "").strip(),
            titles=titles,
            genres=genres,
        )

    def search(self, query: str) -> list[Track]:
        """Full-text search across title, artist, album_artist, and album.

        Returns tracks ranked by relevance (best match first).
        Returns an empty list when *query* is blank.
        """
        fts_expr = _make_fts_query(query)
        if not fts_expr:
            return []
        rows = self._conn.execute(
            """
            SELECT t.*
            FROM tracks_fts f
            JOIN tracks_with_stats t ON f.rowid = t.id
            LEFT JOIN albums al ON al.id = t.album_id
            WHERE tracks_fts MATCH ?
              -- KAMP-541: the collapse leaves one canonical row per track, so the
              -- KAMP-529 local-wins de-dup filter is no longer needed.
              -- KAMP-810: search is over the library. Filtered here, at the one
              -- FTS reader, not in _rebuild_fts, which also runs in early
              -- migrations that predate track_sources.
              AND t.is_wishlist = 0
            ORDER BY (t.favorite OR COALESCE(al.favorite, 0)) DESC, f.rank
            """,
            (fts_expr,),
        ).fetchall()
        return [_row_to_track(r) for r in rows]

    # Source expression reused by both playlist search methods.  Matches the
    # album source computation: 'mixed' when both local and non-local tracks are
    # present; otherwise the sole source value, defaulting to 'local' if empty.
    # Reads track_sources via _EFFECTIVE_SOURCE_EXPR instead of tracks.source
    # (KAMP-542) — behavior-identical, since post-collapse tracks.source equals a
    # track's effective source. Correlated on the outer `t` (LEFT JOIN tracks t).
    _PLAYLIST_SOURCE_EXPR = f"""
        CASE
            WHEN COUNT(CASE WHEN {_EFFECTIVE_SOURCE_EXPR} = 'local' THEN 1 END) > 0
             AND COUNT(CASE WHEN {_EFFECTIVE_SOURCE_EXPR} != 'local' THEN 1 END) > 0
            THEN 'mixed'
            WHEN COUNT(CASE WHEN {_EFFECTIVE_SOURCE_EXPR} = 'local' THEN 1 END) > 0
            THEN 'local'
            WHEN COUNT(t.id) = 0 THEN 'local'
            ELSE MIN({_EFFECTIVE_SOURCE_EXPR})
        END
    """

    def search_playlists(self, query: str) -> list[dict[str, Any]]:
        """Full-text search over playlist titles.

        Returns playlists ranked by relevance, each with a computed ``source``
        field ('local', 'bandcamp', or 'mixed'). Returns an empty list when
        *query* is blank.
        """
        fts_expr = _make_fts_query(query)
        if not fts_expr:
            return []
        rows = self._conn.execute(
            f"""
            SELECT p.id, p.title, p.favorite, p.created_at, p.updated_at,
                   p.last_played_at,
                   COUNT(pt.id) AS track_count,
                   {self._PLAYLIST_SOURCE_EXPR} AS source
            FROM playlists_fts f
            JOIN playlists p ON f.rowid = p.id
            LEFT JOIN playlist_tracks pt ON pt.playlist_id = p.id
            LEFT JOIN tracks t ON t.id = pt.track_id
            WHERE playlists_fts MATCH ?
            GROUP BY p.id
            ORDER BY p.favorite DESC, f.rank
            """,
            (fts_expr,),
        ).fetchall()
        return [_playlist_row_to_dict(r) for r in rows]

    def playlists_for_tracks(self, track_ids: list[int]) -> list[dict[str, Any]]:
        """Return deduplicated playlists that contain any of the given track IDs.

        Each result includes a computed ``source`` field. Returns an empty list
        when *track_ids* is empty.
        """
        if not track_ids:
            return []
        placeholders = ",".join("?" * len(track_ids))
        rows = self._conn.execute(
            f"""
            SELECT p.id, p.title, p.favorite, p.created_at, p.updated_at,
                   p.last_played_at,
                   COUNT(DISTINCT pt_all.id) AS track_count,
                   {self._PLAYLIST_SOURCE_EXPR} AS source
            FROM playlist_tracks pt_match
            JOIN playlists p ON p.id = pt_match.playlist_id
            -- Count all tracks in the playlist (not just the matched ones).
            LEFT JOIN playlist_tracks pt_all ON pt_all.playlist_id = p.id
            LEFT JOIN tracks t ON t.id = pt_all.track_id
            WHERE pt_match.track_id IN ({placeholders})
            GROUP BY p.id
            ORDER BY p.favorite DESC, p.title COLLATE NOCASE
            """,
            track_ids,
        ).fetchall()
        return [_playlist_row_to_dict(r) for r in rows]

    def save_player_state(self, track_id: int, position: float) -> None:
        """Persist the current track id and playback position.

        The value is stored in the (legacy-named) track_path column as the
        stringified track id (KAMP-536 queue-by-id). load_player_state() reads
        it back and callers resolve it via get_track_by_id; a legacy path value
        written by an older build is still resolvable via get_track_by_path.
        """
        self._conn.execute(
            """
            INSERT INTO player_state (id, track_path, position) VALUES (1, ?, ?)
            ON CONFLICT(id) DO UPDATE SET
                track_path = excluded.track_path,
                position   = excluded.position
            """,
            (str(track_id), position),
        )
        self._conn.commit()

    def clear_player_state(self) -> None:
        """Remove the persisted player state (e.g. after the queue is exhausted)."""
        self._conn.execute("DELETE FROM player_state WHERE id = 1")
        self._conn.commit()

    def load_player_state(self) -> "tuple[str, float] | None":
        """Return (track_ref, position) from the last session, or None.

        *track_ref* is the current track's id as a string (KAMP-536); a legacy
        build may have stored a path/URI instead. Returned raw so the caller can
        resolve it (digit string → get_track_by_id, otherwise get_track_by_path)
        without Path() normalizing a remote bandcamp:// URI.
        """
        row = self._conn.execute(
            "SELECT track_path, position FROM player_state WHERE id = 1"
        ).fetchone()
        return (row["track_path"], row["position"]) if row else None

    def save_queue_state(
        self,
        track_ids: "Sequence[int]",
        order: list[int],
        pos: int,
        shuffle: bool,
        repeat: str,
    ) -> None:
        """Persist the queue in original load order with playback permutation.

        *track_ids* are track ids in original load order (KAMP-536 queue-by-id);
        the later collapse migration repoints these with a plain id update.
        """
        import json

        payload = json.dumps([int(t) for t in track_ids])
        order_payload = json.dumps(order)
        self._conn.execute(
            """
            INSERT INTO queue_state (id, tracks, order_json, pos, shuffle, repeat)
            VALUES (1, ?, ?, ?, ?, ?)
            ON CONFLICT(id) DO UPDATE SET
                tracks     = excluded.tracks,
                order_json = excluded.order_json,
                pos        = excluded.pos,
                shuffle    = excluded.shuffle,
                repeat     = excluded.repeat
            """,
            (payload, order_payload, pos, int(shuffle), repeat),
        )
        self._conn.commit()

    def load_queue_state(
        self,
    ) -> "tuple[list[int | str], list[int], int, bool, str] | None":
        """Return (entries_in_original_order, order, pos, shuffle, repeat_mode) or None.

        *entries* are track ids (KAMP-536 queue-by-id). A DB last written by an
        older build yields legacy path strings instead; entries are returned as
        parsed JSON (ints or strs) so the caller resolves each by type — int via
        get_track_by_id, str via get_track_by_path (protecting bandcamp:// URIs
        from Path normalization).
        """
        import json

        row = self._conn.execute(
            "SELECT tracks, order_json, pos, shuffle, repeat FROM queue_state WHERE id = 1"
        ).fetchone()
        if not row:
            return None
        entries: list[int | str] = list(json.loads(row["tracks"]))
        raw_order = row["order_json"]
        order: list[int] = (
            json.loads(raw_order) if raw_order else list(range(len(entries)))
        )
        raw_repeat = row["repeat"]
        repeat: str = (
            raw_repeat if raw_repeat in ("off", "queue", "album", "single") else "off"
        )
        return entries, order, row["pos"], bool(row["shuffle"]), repeat

    def clear_queue_state(self) -> None:
        """Remove the persisted queue state (e.g. after the queue is exhausted)."""
        self._conn.execute("DELETE FROM queue_state WHERE id = 1")
        self._conn.commit()

    def close(self) -> None:
        # Take a snapshot and drop the list before closing anything. conn.close()
        # allocates, which can run a _ConnHolder finalizer for a thread that has
        # just exited; _retire_conn then removes from this same list, and since
        # the lock is reentrant it would not block — mutating the list while it
        # was being iterated. Closing outside the lock also keeps the lock off
        # the stack during the allocation-heavy part (KAMP-720).
        with self._all_conns_lock:
            conns = list(self._all_conns)
            self._all_conns.clear()
        for conn in conns:
            conn.close()

    # ------------------------------------------------------------------
    # Extension library writes + audit log
    # ------------------------------------------------------------------

    def apply_metadata_update(
        self,
        extension_id: str,
        mbid: str,
        fields: dict[str, str | int],
    ) -> None:
        """Log and apply a metadata update mutation from an extension.

        Reads the current field values before writing so the audit log
        captures a meaningful old_value. Only fields in
        _WRITABLE_TRACK_FIELDS are applied; others are silently discarded
        so extensions cannot touch internal columns (e.g. embedded_art,
        play_count).

        The audit entry is written in the same transaction as the UPDATE
        so the log is always consistent with the applied state (AC #2).
        """
        row = self._conn.execute(
            "SELECT * FROM tracks WHERE mb_recording_id = ?", (mbid,)
        ).fetchone()
        old_fields: dict[str, Any] = {}
        if row:
            for k in fields:
                if k in row.keys():
                    old_fields[k] = row[k]

        # Write audit entry before the mutation (AC #2).
        self._conn.execute(
            """
            INSERT INTO extension_audit_log
                (extension_id, track_mbid, operation, old_value, new_value, timestamp)
            VALUES (?, ?, 'update_metadata', ?, ?, ?)
            """,
            (
                extension_id,
                mbid,
                json.dumps(old_fields),
                json.dumps(dict(fields)),
                _time.time(),
            ),
        )

        # Validate against the allowlist — load-bearing; do not remove.
        # Column names are interpolated directly into SQL; any name outside
        # this set must raise, not be silently skipped.
        unknown = set(fields) - _WRITABLE_TRACK_FIELDS
        if unknown:
            raise ValueError(f"Unexpected column names in metadata update: {unknown}")

        safe = {k: v for k, v in fields.items() if k in _WRITABLE_TRACK_FIELDS}
        if row and safe:
            set_clause = ", ".join(f"{k} = ?" for k in safe)
            params: list[Any] = [*safe.values(), mbid]
            # KAMP-841: read before the UPDATE, which may rewrite the id.
            touched = [
                r[0]
                for r in self._conn.execute(
                    "SELECT id FROM tracks WHERE mb_recording_id = ?", (mbid,)
                )
            ]
            self._conn.execute(
                f"UPDATE tracks SET {set_clause} WHERE mb_recording_id = ?",
                params,
            )
            # KAMP-841: an extension is "another tool": its change makes a
            # member's review stale now, not at the next open (review F18). It
            # still records no provenance (KAMP-840 follow-up 6).
            self._note_review_tag_changes(touched, honour_expected=False)
        self._conn.commit()
        self._flush_review_notice()

    def apply_set_artwork(
        self,
        extension_id: str,
        mbid: str,
        mime_type: str,
    ) -> None:
        """Log and apply a set_artwork mutation from an extension.

        Records the old embedded_art flag in the audit log, then marks
        the track as having embedded art. The mime_type is stored in
        new_value for informational purposes.

        The audit entry is written in the same transaction as the UPDATE
        (AC #2).
        """
        row = self._conn.execute(
            "SELECT embedded_art FROM tracks_with_stats WHERE mb_recording_id = ?",
            (mbid,),
        ).fetchone()
        old_embedded_art: bool | None = bool(row["embedded_art"]) if row else None

        self._conn.execute(
            """
            INSERT INTO extension_audit_log
                (extension_id, track_mbid, operation, old_value, new_value, timestamp)
            VALUES (?, ?, 'set_artwork', ?, ?, ?)
            """,
            (
                extension_id,
                mbid,
                json.dumps({"embedded_art": old_embedded_art}),
                json.dumps({"mime_type": mime_type}),
                _time.time(),
            ),
        )
        if row:
            self._conn.execute(
                "UPDATE track_sources SET embedded_art = 1"
                " WHERE kind = 'file' AND track_id IN"
                " (SELECT id FROM tracks WHERE mb_recording_id = ?)",
                (mbid,),
            )
        self._conn.commit()

    def rollback_extension(self, extension_id: str) -> int:
        """Revert all library writes performed by *extension_id*.

        Reads the audit log for the given extension and reverses each
        entry in reverse-chronological order (newest write undone first)
        so the final state matches the pre-extension library state.

        Returns the number of mutations reverted.
        """
        rows = self._conn.execute(
            """
            SELECT track_mbid, operation, old_value
            FROM extension_audit_log
            WHERE extension_id = ?
            ORDER BY timestamp DESC, id DESC
            """,
            (extension_id,),
        ).fetchall()

        reverted = 0
        for row in rows:
            op = row["operation"]
            mbid = row["track_mbid"]
            old: dict[str, Any] = json.loads(row["old_value"])

            if op == "update_metadata":
                # Audit log entries are written by apply_metadata_update, which
                # already validated keys against _WRITABLE_TRACK_FIELDS. Raise
                # here too so a corrupt/tampered log entry cannot inject column names.
                unknown = set(old) - _WRITABLE_TRACK_FIELDS
                if unknown:
                    raise ValueError(f"Unexpected column names in audit log: {unknown}")
                safe = {k: v for k, v in old.items() if k in _WRITABLE_TRACK_FIELDS}
                if safe:
                    set_clause = ", ".join(f"{k} = ?" for k in safe)
                    params = [*safe.values(), mbid]
                    self._conn.execute(
                        f"UPDATE tracks SET {set_clause} WHERE mb_recording_id = ?",
                        params,
                    )
            elif op == "set_artwork":
                embedded_art = old.get("embedded_art")
                if embedded_art is not None:
                    self._conn.execute(
                        "UPDATE track_sources SET embedded_art = ?"
                        " WHERE kind = 'file' AND track_id IN"
                        " (SELECT id FROM tracks WHERE mb_recording_id = ?)",
                        (int(embedded_art), mbid),
                    )
            reverted += 1

        self._conn.commit()
        return reverted

    def has_been_processed_by(self, extension_id: str, mb_recording_id: str) -> bool:
        """Return True if *extension_id* has a prior audit log entry for *mb_recording_id*.

        Used by the invocation policy to enforce the single-invocation guarantee:
        the host checks this before offering a track to an extension so that
        re-scan events do not trigger redundant mutations.
        """
        row = self._conn.execute(
            "SELECT 1 FROM extension_audit_log WHERE extension_id = ? AND track_mbid = ? LIMIT 1",
            (extension_id, mb_recording_id),
        ).fetchone()
        return row is not None

    def mark_processed_by(self, extension_id: str, mb_recording_id: str) -> None:
        """Record that *extension_id* has processed *mb_recording_id*.

        Writes a sentinel audit log entry so that has_been_processed_by()
        returns True and the post-scan invoker skips this track.  Used by
        the pipeline to mark built-in extensions (MusicBrainz tagger,
        Cover Art Archive) that run in-process during ingest — their results
        would otherwise be redundantly re-fetched on every library re-scan.
        """
        self._conn.execute(
            """
            INSERT INTO extension_audit_log
                (extension_id, track_mbid, operation, old_value, new_value, timestamp)
            VALUES (?, ?, 'pipeline', '{}', '{}', ?)
            """,
            (extension_id, mb_recording_id, _time.time()),
        )
        self._conn.commit()

    def audit_log_for(self, extension_id: str) -> list[dict[str, Any]]:
        """Return all audit log rows for *extension_id* in ascending order.

        Primarily useful for inspection and testing.
        """
        rows = self._conn.execute(
            """
            SELECT id, extension_id, track_mbid, operation,
                   old_value, new_value, timestamp
            FROM extension_audit_log
            WHERE extension_id = ?
            ORDER BY timestamp ASC, id ASC
            """,
            (extension_id,),
        ).fetchall()
        return [dict(r) for r in rows]

    # ------------------------------------------------------------------
    # Playlists (KAMP-441)
    # ------------------------------------------------------------------

    def create_playlist(self, title: str) -> dict[str, Any]:
        """Create a new empty playlist and return its row as a dict."""
        import time as _time

        now = _time.time()
        cur = self._conn.execute(
            "INSERT INTO playlists (title, favorite, created_at, updated_at) VALUES (?, 0, ?, ?)",
            (title, now, now),
        )
        new_id = cur.lastrowid
        self._conn.execute(
            "INSERT INTO playlists_fts(rowid, title) VALUES (?, ?)", (new_id, title)
        )
        self._conn.commit()
        return {
            "id": new_id,
            "title": title,
            "favorite": False,
            "track_count": 0,
            "created_at": now,
            "updated_at": now,
        }

    def get_playlists(self) -> list[dict[str, Any]]:
        """Return all playlists with their track counts, ordered by title."""
        rows = self._conn.execute("""
            SELECT p.id, p.title, p.favorite, p.created_at, p.updated_at,
                   p.last_played_at,
                   CASE
                     WHEN mpc.playlist_id IS NOT NULL
                       THEN COALESCE(mpc.cached_track_count, 0)
                     ELSE COUNT(pt.id)
                   END AS track_count
            FROM playlists p
            LEFT JOIN playlist_tracks pt ON pt.playlist_id = p.id
            LEFT JOIN magic_playlist_criteria mpc ON mpc.playlist_id = p.id
            GROUP BY p.id
            ORDER BY p.title COLLATE NOCASE
            """).fetchall()
        return [
            {
                "id": r["id"],
                "title": r["title"],
                "favorite": bool(r["favorite"]),
                "track_count": r["track_count"],
                "created_at": r["created_at"],
                "updated_at": r["updated_at"],
                "last_played_at": r["last_played_at"],
            }
            for r in rows
        ]

    def get_playlist(self, playlist_id: int) -> dict[str, Any] | None:
        """Return a single playlist row plus track_count, or None if absent."""
        row = self._conn.execute(
            """
            SELECT p.id, p.title, p.favorite, p.created_at, p.updated_at,
                   p.last_played_at,
                   CASE
                     WHEN mpc.playlist_id IS NOT NULL
                       THEN COALESCE(mpc.cached_track_count, 0)
                     ELSE COUNT(pt.id)
                   END AS track_count
            FROM playlists p
            LEFT JOIN playlist_tracks pt ON pt.playlist_id = p.id
            LEFT JOIN magic_playlist_criteria mpc ON mpc.playlist_id = p.id
            WHERE p.id = ?
            GROUP BY p.id
            """,
            (playlist_id,),
        ).fetchone()
        if not row:
            return None
        return {
            "id": row["id"],
            "title": row["title"],
            "favorite": bool(row["favorite"]),
            "track_count": row["track_count"],
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
            "last_played_at": row["last_played_at"],
        }

    def record_playlist_played(self, playlist_id: int) -> None:
        """Write the current time as last_played_at for the given playlist."""
        now = _time.time()
        self._conn.execute(
            "UPDATE playlists SET last_played_at = ? WHERE id = ?",
            (now, playlist_id),
        )
        self._conn.commit()

    def get_playlist_tracks(self, playlist_id: int) -> list[dict[str, Any]]:
        """Return tracks in a playlist ordered by position.

        Each dict contains all Track fields plus the playlist-specific
        ``playlist_track_id`` (playlist_tracks.id) and ``position``.
        """
        rows = self._conn.execute(
            """
            SELECT pt.id AS playlist_track_id, pt.position,
                   t.id, t.file_path, t.title, t.artist, t.album_artist, t.album,
                   t.release_date, t.track_number, t.disc_number, t.ext, t.embedded_art,
                   t.mb_release_id, t.mb_recording_id, t.genre, t.label,
                   t.favorite, t.play_count, t.last_played, t.date_added,
                   t.source, t.is_available, t.duration,
                   -- KAMP-613: canonical album identity from the albums row (keyed on
                   -- album_id), so the UI can build album cards whose art/nav resolve
                   -- correctly after a rename — NOT from the track's mutable album tag.
                   -- LEFT JOIN so untagged tracks (album_id NULL) are not dropped.
                   t.album_id,
                   a.album_artist AS canonical_album_artist,
                   a.album        AS canonical_album,
                   a.display_album, a.display_album_artist, a.art_version
            FROM playlist_tracks pt
            JOIN tracks_with_stats t ON t.id = pt.track_id
            LEFT JOIN albums a ON a.id = t.album_id
            WHERE pt.playlist_id = ?
            ORDER BY pt.position ASC
            """,
            (playlist_id,),
        ).fetchall()
        return [self._playlist_track_row_to_dict(r) for r in rows]

    @staticmethod
    def _playlist_track_row_to_dict(r: sqlite3.Row) -> dict[str, Any]:
        """Map a playlist / magic-playlist track row to the PlaylistTrackOut dict.

        Shared by get_playlist_tracks and get_magic_playlist_tracks so the two
        never drift (KAMP-554 sibling-divergence trap). KAMP-613 identity
        contract: ``album_artist``/``album`` are the track's mutable TAG — for
        track-row display only, NEVER album identity; ``canonical_*`` (from the
        albums row via album_id) is the art/nav key; ``display_*`` is render-only.
        ``album_id``/``canonical_*`` are NULL for untagged (missing-album) tracks.
        """
        return {
            "playlist_track_id": r["playlist_track_id"],
            "position": r["position"],
            "id": r["id"],
            "file_path": r["file_path"],
            "title": r["title"],
            "artist": r["artist"],
            "album_artist": r["album_artist"],
            "album": r["album"],
            "release_date": r["release_date"],
            "track_number": r["track_number"],
            "disc_number": r["disc_number"],
            "ext": r["ext"],
            "embedded_art": bool(r["embedded_art"]),
            "mb_release_id": r["mb_release_id"],
            "mb_recording_id": r["mb_recording_id"],
            "genre": r["genre"],
            "label": r["label"],
            "favorite": bool(r["favorite"]),
            "play_count": r["play_count"],
            "last_played": r["last_played"],
            "date_added": r["date_added"],
            "source": r["source"],
            "is_available": bool(r["is_available"]),
            "duration": r["duration"],
            # KAMP-613: canonical album identity (album_id -> albums row).
            "album_id": r["album_id"],
            "canonical_album_artist": r["canonical_album_artist"],
            "canonical_album": r["canonical_album"],
            "display_album": r["display_album"],
            "display_album_artist": r["display_album_artist"],
            "album_art_version": r["art_version"],
        }

    def album_identity_for_ids(self, album_ids: "set[int]") -> "dict[int, sqlite3.Row]":
        """Batch-fetch canonical album identity rows keyed by ``albums.id`` (KAMP-633).

        Returns ``{album_id: row}`` where each row carries the canonical
        ``album_artist``/``album`` (the art/nav identity key, NOT the track's
        mutable tag), the ``display_*`` overrides, and ``art_version``.  Used by
        ``_tracks_out``/``_track_out`` (server.py) to stamp canonical album
        identity onto ``TrackOut`` so the queue cards and "Go to Album" resolve
        correctly after a rename — mirroring the KAMP-613 playlist join.

        Empty input short-circuits: a bare ``IN ()`` is a SQLite syntax error.
        """
        if not album_ids:
            return {}
        placeholders = ",".join("?" * len(album_ids))
        rows = self._conn.execute(
            "SELECT id, album_artist, album, display_album, display_album_artist,"
            f" art_version FROM albums WHERE id IN ({placeholders})",
            list(album_ids),
        ).fetchall()
        return {r["id"]: r for r in rows}

    def add_track_to_playlist(self, playlist_id: int, file_path: str) -> None:
        """Append a track to the end of a playlist.

        No-op if the *file_path* uri matches no track source (KAMP-552: resolved
        through track_sources by any delivery uri, not the dropped tracks.file_path).
        """
        import time as _time

        track_id = self._resolve_track_id(file_path)
        if track_id is None:
            return
        next_pos = self._conn.execute(
            "SELECT COALESCE(MAX(position) + 1, 0) FROM playlist_tracks WHERE playlist_id = ?",
            (playlist_id,),
        ).fetchone()[0]
        self._conn.execute(
            "INSERT INTO playlist_tracks (playlist_id, track_id, position) VALUES (?, ?, ?)",
            (playlist_id, track_id, next_pos),
        )
        self._conn.execute(
            "UPDATE playlists SET updated_at = ? WHERE id = ?",
            (_time.time(), playlist_id),
        )
        self._conn.commit()

    def remove_track_from_playlist(
        self, playlist_id: int, playlist_track_id: int
    ) -> None:
        """Remove a single playlist_tracks row and compact positions."""
        import time as _time

        pos_row = self._conn.execute(
            "SELECT position FROM playlist_tracks WHERE id = ? AND playlist_id = ?",
            (playlist_track_id, playlist_id),
        ).fetchone()
        if not pos_row:
            return
        removed_pos = pos_row["position"]
        self._conn.execute(
            "DELETE FROM playlist_tracks WHERE id = ? AND playlist_id = ?",
            (playlist_track_id, playlist_id),
        )
        # Compact: shift every row after the removed position down by 1
        self._conn.execute(
            "UPDATE playlist_tracks SET position = position - 1"
            " WHERE playlist_id = ? AND position > ?",
            (playlist_id, removed_pos),
        )
        self._conn.execute(
            "UPDATE playlists SET updated_at = ? WHERE id = ?",
            (_time.time(), playlist_id),
        )
        self._conn.commit()

    def reorder_playlist_tracks(self, playlist_id: int, track_ids: list[int]) -> None:
        """Rewrite positions so playlist_tracks.id rows appear in *track_ids* order.

        *track_ids* must contain every playlist_tracks.id that belongs to
        *playlist_id*.  Raises ValueError if the set does not match.
        """
        import time as _time

        existing = {
            r["id"]
            for r in self._conn.execute(
                "SELECT id FROM playlist_tracks WHERE playlist_id = ?", (playlist_id,)
            ).fetchall()
        }
        if set(track_ids) != existing:
            raise ValueError(
                f"track_ids {set(track_ids)} does not match playlist {playlist_id} rows {existing}"
            )
        for new_pos, pt_id in enumerate(track_ids):
            self._conn.execute(
                "UPDATE playlist_tracks SET position = ? WHERE id = ?", (new_pos, pt_id)
            )
        self._conn.execute(
            "UPDATE playlists SET updated_at = ? WHERE id = ?",
            (_time.time(), playlist_id),
        )
        self._conn.commit()

    def set_playlist_favorite(self, playlist_id: int, favorite: bool) -> None:
        """Set or clear the favorite flag for *playlist_id*."""
        import time as _time

        self._conn.execute(
            "UPDATE playlists SET favorite = ?, updated_at = ? WHERE id = ?",
            (int(favorite), _time.time(), playlist_id),
        )
        self._conn.commit()

    def rename_playlist(self, playlist_id: int, title: str) -> None:
        """Rename *playlist_id*."""
        import time as _time

        self._conn.execute(
            "UPDATE playlists SET title = ?, updated_at = ? WHERE id = ?",
            (title, _time.time(), playlist_id),
        )
        self._conn.execute("DELETE FROM playlists_fts WHERE rowid = ?", (playlist_id,))
        self._conn.execute(
            "INSERT INTO playlists_fts(rowid, title) VALUES (?, ?)",
            (playlist_id, title),
        )
        self._conn.commit()

    def delete_playlist(self, playlist_id: int) -> None:
        """Delete *playlist_id* and all its playlist_tracks rows (via CASCADE)."""
        self._conn.execute("DELETE FROM playlists_fts WHERE rowid = ?", (playlist_id,))
        self._conn.execute("DELETE FROM playlists WHERE id = ?", (playlist_id,))
        self._conn.commit()

    def set_playlist_cover(
        self, playlist_id: int, data: bytes
    ) -> dict[str, Any] | None:
        """Write *data* as the cover image for *playlist_id* and bump updated_at.

        Stores the file at <db_dir>/playlist_art/<playlist_id>.jpg.
        Returns the updated playlist row dict, or None if the playlist does not exist.
        """
        pl = self.get_playlist(playlist_id)
        if pl is None:
            return None
        art_dir = self._db_path.parent / "playlist_art"
        art_dir.mkdir(exist_ok=True)
        (art_dir / f"{playlist_id}.jpg").write_bytes(data)
        now = _time.time()
        self._conn.execute(
            "UPDATE playlists SET updated_at = ? WHERE id = ?", (now, playlist_id)
        )
        self._conn.commit()
        return self.get_playlist(playlist_id)

    def get_playlist_cover(self, playlist_id: int) -> bytes | None:
        """Return the raw bytes of the stored cover art, or None if not set."""
        path = self._db_path.parent / "playlist_art" / f"{playlist_id}.jpg"
        if path.exists():
            return path.read_bytes()
        return None

    # ------------------------------------------------------------------
    # Magic playlist criteria (KAMP-459)
    # ------------------------------------------------------------------

    def create_magic_playlist(self, title: str, criteria: MagicCriteria) -> int:
        """Create a new magic playlist and return its id.

        Writes to playlists, playlists_fts, and magic_playlist_criteria
        atomically so the playlist is always coherent on read.
        """
        now = _time.time()
        cur = self._conn.execute(
            "INSERT INTO playlists (title, favorite, created_at, updated_at) VALUES (?, 0, ?, ?)",
            (title, now, now),
        )
        new_id = cur.lastrowid
        self._conn.execute(
            "INSERT INTO playlists_fts(rowid, title) VALUES (?, ?)", (new_id, title)
        )
        self._conn.execute(
            "INSERT INTO magic_playlist_criteria (playlist_id, criteria_json) VALUES (?, ?)",
            (new_id, json.dumps(criteria.to_dict())),
        )
        self._conn.commit()
        return new_id  # type: ignore[return-value]

    def get_magic_playlist_criteria(self, playlist_id: int) -> MagicCriteria | None:
        """Return the MagicCriteria for a magic playlist, or None if it is not magic."""
        row = self._conn.execute(
            "SELECT criteria_json FROM magic_playlist_criteria WHERE playlist_id = ?",
            (playlist_id,),
        ).fetchone()
        if row is None:
            return None
        return MagicCriteria.from_dict(json.loads(row["criteria_json"]))

    def update_magic_playlist_criteria(
        self, playlist_id: int, criteria: MagicCriteria
    ) -> None:
        """Replace the criteria for an existing magic playlist and clear evaluated_at.

        Raises ValueError if playlist_id has no magic_playlist_criteria row.
        """
        cur = self._conn.execute(
            "UPDATE magic_playlist_criteria"
            " SET criteria_json = ?, evaluated_at = NULL WHERE playlist_id = ?",
            (json.dumps(criteria.to_dict()), playlist_id),
        )
        if cur.rowcount == 0:
            raise ValueError(f"playlist {playlist_id} is not a magic playlist")
        self._conn.commit()

    def evaluate_magic_playlist(self, playlist_id: int) -> list[int]:
        """Return track IDs matching the magic playlist criteria.

        Returns an empty list when the playlist does not exist or has no
        criteria row.  A LEFT JOIN on albums is added only when the criteria
        reference album-level fields so the common case avoids the extra join.
        """
        # Lazy import avoids a circular dependency: criteria.py imports the
        # dataclasses (MagicCriteria etc.) defined in this module.
        criteria = self.get_magic_playlist_criteria(playlist_id)
        if criteria is None:
            return []
        where_fragment, params, album_join = _magic_where(criteria)
        sql = (
            f"SELECT tracks.id FROM tracks_with_stats AS tracks {album_join}"
            f" WHERE {where_fragment} ORDER BY tracks.id"
        )
        rows = self._conn.execute(sql, params).fetchall()
        return [r[0] for r in rows]

    def get_magic_playlist_tracks(self, playlist_id: int) -> list[dict[str, Any]]:
        """Return full track dicts for a magic playlist, evaluated on the fly.

        Returns the same shape as ``get_playlist_tracks`` but with
        ``playlist_track_id=None`` and ``position=0`` since magic tracks are
        not stored in ``playlist_tracks``.  Returns an empty list when the
        playlist has no criteria row.
        """
        criteria = self.get_magic_playlist_criteria(playlist_id)
        if criteria is None:
            return []
        where_fragment, params, album_join = _magic_where(criteria)
        sql = f"""
            SELECT NULL AS playlist_track_id, 0 AS position,
                   tracks.id, tracks.file_path, tracks.title, tracks.artist,
                   tracks.album_artist, tracks.album, tracks.release_date,
                   tracks.track_number, tracks.disc_number, tracks.ext,
                   tracks.embedded_art, tracks.mb_release_id, tracks.mb_recording_id,
                   tracks.genre, tracks.label, tracks.favorite, tracks.play_count,
                   tracks.last_played, tracks.date_added,
                   tracks.source, tracks.is_available, tracks.duration,
                   -- KAMP-613: canonical album identity from the albums row (see
                   -- _playlist_track_row_to_dict). Aliased `a` so it never collides
                   -- with the criteria's own optional `albums` join above.
                   tracks.album_id,
                   a.album_artist AS canonical_album_artist,
                   a.album        AS canonical_album,
                   a.display_album, a.display_album_artist, a.art_version
            FROM tracks_with_stats AS tracks {album_join}
            LEFT JOIN albums a ON a.id = tracks.album_id
            WHERE {where_fragment} AND tracks.is_available = 1
            ORDER BY tracks.id
        """
        rows = self._conn.execute(sql, params).fetchall()
        # Cache the evaluated count so get_playlists can show it immediately.
        import time as _t  # noqa: PLC0415

        self._conn.execute(
            "UPDATE magic_playlist_criteria"
            " SET cached_track_count = ?, evaluated_at = ? WHERE playlist_id = ?",
            (len(rows), _t.time(), playlist_id),
        )
        self._conn.commit()
        return [self._playlist_track_row_to_dict(r) for r in rows]

    def get_playlist_module_content(
        self,
        playlist_id: int,
        contents: str,
        sort: str,
        limit: int,
    ) -> list[dict[str, Any]]:
        """Return albums, artists, or tracks for a playlist module.

        ``contents`` is one of 'albums', 'artists', 'tracks'.
        ``sort`` is one of 'random', 'last_played', 'recently_added', 'most_played'.
        Works for both static (playlist_tracks) and magic playlists.
        Returns an empty list when the playlist does not exist.
        """
        # Check existence.
        exists = self._conn.execute(
            "SELECT 1 FROM playlists WHERE id = ?", (playlist_id,)
        ).fetchone()
        if exists is None:
            return []

        # Resolve track ID set.
        is_magic = self._conn.execute(
            "SELECT 1 FROM magic_playlist_criteria WHERE playlist_id = ?",
            (playlist_id,),
        ).fetchone()
        if is_magic:
            track_ids = self.evaluate_magic_playlist(playlist_id)
        else:
            rows = self._conn.execute(
                "SELECT track_id FROM playlist_tracks WHERE playlist_id = ?",
                (playlist_id,),
            ).fetchall()
            track_ids = [r[0] for r in rows]

        if not track_ids:
            return []

        placeholders = ",".join("?" * len(track_ids))

        _ALBUM_SORT = {
            "random": "ORDER BY RANDOM()",
            "last_played": "ORDER BY a.last_played_at DESC NULLS LAST",
            "recently_added": "ORDER BY a.date_added DESC",
            "most_played": "ORDER BY a.play_count_avg DESC",
        }
        _TRACK_SORT = {
            "random": "ORDER BY RANDOM()",
            "last_played": "ORDER BY t.last_played DESC NULLS LAST",
            "recently_added": "ORDER BY t.date_added DESC",
            "most_played": "ORDER BY t.play_count DESC",
        }
        # Artist sort is derived from the playlist tracks in scope.
        _ARTIST_SORT = {
            "random": "ORDER BY RANDOM()",
            "last_played": "ORDER BY artist_last_played DESC NULLS LAST",
            "recently_added": "ORDER BY artist_recently_added DESC",
            "most_played": "ORDER BY ar.play_time DESC",
        }

        if contents == "albums":
            order = _ALBUM_SORT.get(sort, "ORDER BY RANDOM()")
            rows = self._conn.execute(
                f"""
                SELECT
                    a.album_artist, a.album, a.release_date, a.play_count_avg,
                    a.date_added, a.last_played_at, a.embedded_art, a.art_version,
                    a.display_album, a.display_album_artist, a.source, a.sale_item_id,
                    COUNT(t.id) AS track_count
                FROM albums a
                JOIN tracks t ON t.album_id = a.id
                WHERE a.id IN (
                    SELECT DISTINCT album_id FROM tracks WHERE id IN ({placeholders})
                )
                GROUP BY a.id
                {order}
                LIMIT ?
                """,
                (*track_ids, limit),
            ).fetchall()
            return [
                {
                    "album_artist": r["album_artist"],
                    "album": r["album"],
                    "release_date": r["release_date"] or "",
                    "track_count": r["track_count"],
                    "has_art": bool(r["embedded_art"]) or r["source"] == "bandcamp",
                    "missing_album": False,
                    "file_path": "",
                    "art_version": r["art_version"],
                    "added_at": r["date_added"],
                    "last_played_at": r["last_played_at"],
                    "play_count_avg": r["play_count_avg"] or 0.0,
                    "favorite": False,
                    "has_favorite_track": False,
                    "source": r["source"] or "local",
                    "has_remote_tracks": r["source"] != "local",
                    "sale_item_id": r["sale_item_id"],
                    "is_preorder": False,
                    "album_url": "",
                    "display_album": r["display_album"],
                    "display_album_artist": r["display_album_artist"],
                }
                for r in rows
            ]

        if contents == "artists":
            order = _ARTIST_SORT.get(sort, "ORDER BY RANDOM()")
            rows = self._conn.execute(
                f"""
                SELECT
                    ar.name, ar.play_time,
                    MAX(t.last_played) AS artist_last_played,
                    MAX(t.date_added) AS artist_recently_added,
                    (SELECT album FROM albums
                     WHERE artist_id = ar.id
                     ORDER BY play_count_avg DESC LIMIT 1) AS top_album
                FROM artists ar
                JOIN albums a ON a.artist_id = ar.id
                JOIN tracks_with_stats t ON t.album_id = a.id
                WHERE t.id IN ({placeholders}) AND a.artist_id IS NOT NULL
                GROUP BY ar.id
                {order}
                LIMIT ?
                """,
                (*track_ids, limit),
            ).fetchall()
            return [
                {
                    "name": r["name"],
                    "play_time": r["play_time"],
                    "top_album": r["top_album"],
                }
                for r in rows
            ]

        # Default: tracks.
        order = _TRACK_SORT.get(sort, "ORDER BY RANDOM()")
        rows = self._conn.execute(
            f"""
            SELECT
                t.id, t.file_path, t.title, t.artist, t.album_artist, t.album,
                t.release_date, t.track_number, t.disc_number, t.ext, t.embedded_art,
                t.mb_release_id, t.mb_recording_id, t.genre, t.label,
                t.favorite, t.play_count, t.last_played, t.source, t.is_available, t.duration
            FROM tracks_with_stats t
            WHERE t.id IN ({placeholders})
            {order}
            LIMIT ?
            """,
            (*track_ids, limit),
        ).fetchall()
        return [
            {
                "playlist_track_id": None,
                "position": 0,
                "id": r["id"],
                "file_path": r["file_path"],
                "title": r["title"],
                "artist": r["artist"],
                "album_artist": r["album_artist"],
                "album": r["album"],
                "release_date": r["release_date"],
                "track_number": r["track_number"],
                "disc_number": r["disc_number"],
                "ext": r["ext"],
                "embedded_art": bool(r["embedded_art"]),
                "mb_release_id": r["mb_release_id"],
                "mb_recording_id": r["mb_recording_id"],
                "genre": r["genre"],
                "label": r["label"],
                "favorite": bool(r["favorite"]),
                "play_count": r["play_count"],
                "last_played": r["last_played"],
                "source": r["source"],
                "is_available": bool(r["is_available"]),
                "duration": r["duration"],
            }
            for r in rows
        ]

    def count_magic_criteria(self, criteria: "MagicCriteria") -> int:
        """Return the number of tracks that match *criteria* without fetching them."""
        where_fragment, params, album_join = _magic_where(criteria)
        sql = f"SELECT COUNT(*) FROM tracks_with_stats AS tracks {album_join} WHERE {where_fragment}"
        row = self._conn.execute(sql, params).fetchone()
        return int(row[0])

    def list_all_magic_criteria(self) -> list[tuple[int, "MagicCriteria"]]:
        """Return ``(playlist_id, MagicCriteria)`` pairs for every magic playlist.

        Used by the server to build the field_index at startup and after CRUD.
        """
        rows = self._conn.execute(
            "SELECT playlist_id, criteria_json FROM magic_playlist_criteria"
        ).fetchall()
        return [
            (r["playlist_id"], MagicCriteria.from_dict(json.loads(r["criteria_json"])))
            for r in rows
        ]


# Track fields that extensions are permitted to write via apply_metadata_update.
# Excludes internal columns (embedded_art, play_count, last_played, etc.) so
# extensions cannot corrupt playback state or override quality signals.
_WRITABLE_TRACK_FIELDS: frozenset[str] = frozenset(
    {
        "title",
        "artist",
        "album_artist",
        "album",
        "release_date",
        "track_number",
        "disc_number",
        "mb_release_id",
    }
)


def _relayable_hosts(urls: Iterable[str], source: str) -> frozenset[str]:
    """The strict-parsed hosts of *urls* that the relay may reach (KAMP-638/813).

    Shared by the collection and wishlist reads so both trusted sources apply
    the identical parse: a second copy is how one of them would drift.
    """
    hosts: set[str] = set()
    for url in urls:
        host = strict_https_host(url)
        if host is None:
            logger.debug("%s: not relayable: %r", source, url)
        else:
            hosts.add(host)
    return frozenset(hosts)


def _canonical_track_uri(path: "Path | str") -> str:
    """Return the canonical file_path key for *path*.

    For bandcamp:// URIs, normalises the single-slash POSIX form (bandcamp:/)
    and Windows backslash form (bandcamp:\\) back to the canonical double-slash
    form (bandcamp://) used throughout the codebase.  Local paths pass through
    unchanged.

    Only paths whose string representation *starts* with "bandcamp:" are
    treated as remote URIs; a local path that merely contains "bandcamp:" in a
    subdirectory name is left as-is.

    This mirrors the identically-named function in kamp_core.playback; it is
    defined here separately to avoid a circular import (playback imports Track
    from this module).
    """
    s = str(path)
    if s.startswith("bandcamp:"):
        rest = s.split("bandcamp:", 1)[1].lstrip("/\\").replace("\\", "/")
        return "bandcamp://" + rest
    return s


def _pending_uri_key(path: "Path | str") -> str:
    """The key a pending tag source is stored under (KAMP-840).

    The canonical uri, NFC-normalised: the writer names a file the way it
    rendered it (NFC), while the scanner reports the on-disk spelling, which
    HFS+ and older APFS volumes store decomposed (NFD). Both sides go through
    this, so the two spellings of one name meet.
    """
    import unicodedata

    return unicodedata.normalize("NFC", _canonical_track_uri(path))


def _bandcamp_owned_expr(track: str, album: str) -> str:
    """SQL truth value: is the track aliased *track* Bandcamp's (KAMP-838)?

    Any provenance sign the DB holds: a Bandcamp file source (a provider or
    an item id), the album's ``sale_item_id`` (which also covers
    pre-KAMP-523 downloads linked by name), or a stream source on the track
    (a collapsed download). It never reads the view's ``sale_item_id``,
    which comes from the read-time-unstable preferred source. *album* is
    the alias of a LEFT JOINed ``albums`` row. Shared by Re-check and the
    replacement overlay (KAMP-868).
    """
    return (
        "(EXISTS (SELECT 1 FROM track_sources bs WHERE bs.track_id = "
        f"{track}.id AND (bs.kind = 'stream' OR (bs.kind = 'file' AND"
        " (bs.provider != '' OR bs.provider_item_id IS NOT NULL))))"
        f" OR {album}.sale_item_id IS NOT NULL)"
    )


def _chunks(items: "Sequence[Any]", size: int = 500) -> "list[list[Any]]":
    """*items* in lists of at most *size*: SQLite caps bound parameters."""
    return [list(items[i : i + size]) for i in range(0, len(items), size)]


def _decision_json(decision: Any) -> dict[str, Any]:
    """KAMP-839's decision as stored JSON: its ``to_json()``, or a mapping.

    Duck-typed so the store imports nothing from album_evidence; the
    decision's own codec stays the one source of its shape.
    """
    to_json = getattr(decision, "to_json", None)
    data = cr.to_jsonable(to_json() if callable(to_json) else decision)
    if not isinstance(data, dict):
        raise TypeError(f"a decision must be a mapping, got {type(data).__name__}")
    return data


def review_evidence(payload: Mapping[str, Any]) -> dict[str, Any]:
    """A review row's ``evidence`` from a writer's payload.

    The one shape for every writer of a flagged album's review: the import's
    pending row (KAMP-862) and Re-check's apply (KAMP-863) both pass their
    payload's ``evidence`` (the album's), ``not_undoable`` and
    ``candidates`` through here, so the Review API reads them alike.
    """
    return {
        "album": payload.get("evidence"),
        "not_undoable": list(payload.get("not_undoable", [])),
        # KAMP-845 (evidence version 2): the top ranked releases. A row an
        # older pipeline left has none, and reads as a version 1 row would
        # (the best release in the evidence).
        "candidates": list(payload.get("candidates", [])),
    }


def _review_change(value: "cr.ReviewChange | Mapping[str, Any]") -> cr.ReviewChange:
    if isinstance(value, cr.ReviewChange):
        return value
    return cr.ReviewChange(
        track_id=int(value["track_id"]),
        field=str(value["field"]),
        previous=value["previous"],
        new=value["new"],
        previous_source=str(value.get("previous_source", "import")),
    )


#: Stands in for a track the write phase returned no result for.
_NO_RESULT = cr.UndoTrackResult(track_id=0, path="", status=cr.UNDO_FAILED)


#: Stands in for a track the accept's write phase returned no result for.
_NO_APPLY = cr.AcceptTrackResult(track_id=0, path="", status=cr.ACCEPT_FAILED)


def _accept_result_json(result: cr.AcceptTrackResult) -> dict[str, Any]:
    """One track's accept result for last_apply_json (the re-read aside)."""
    return {
        "track_id": result.track_id,
        "path": result.path,
        "status": result.status,
        "code": result.code,
        "message": result.message,
        "written": list(result.written),
        "failed": list(result.failed),
    }


def _undo_result_json(result: cr.UndoTrackResult) -> dict[str, Any]:
    """One track's undo result for last_undo_json (the re-read Track aside)."""
    return {
        "track_id": result.track_id,
        "path": result.path,
        "status": result.status,
        "code": result.code,
        "message": result.message,
        "restored": list(result.restored),
        "already": list(result.already),
        "conflicts": list(result.conflicts),
        "failed": list(result.failed),
    }


def _derive_source_fields(
    file_path: "Path | str", source: str, sale_item_id: "str | None"
) -> "tuple[str, str, str, str | None]":
    """Map a legacy tracks row onto its canonical track_sources fields (KAMP-540).

    Returns (uri, kind, provider, provider_item_id) per design note §3:
    - uri: the canonical file_path (bandcamp:// slash forms normalised).
    - kind: 'file' for a local file, else 'stream'.
    - provider: 'bandcamp' for a streamed row or a download-provenanced local
      file (has a sale_item_id); '' for an unaffiliated rip.
    - provider_item_id: the sale_item_id; for a pure streaming row (which stores
      the id only in its bandcamp://<sid>/<n> URI, not tracks.sale_item_id) the
      id is parsed back out of the URI.

    Shared by the v45 backfill and upsert_many so the scan and the migration
    derive identical rows.
    """
    uri = _canonical_track_uri(file_path)
    kind = "file" if source == "local" else "stream"
    provider = "bandcamp" if (source == "bandcamp" or sale_item_id) else ""
    provider_item_id = sale_item_id or None
    if (
        provider == "bandcamp"
        and not provider_item_id
        and uri.startswith("bandcamp://")
    ):
        provider_item_id = uri[len("bandcamp://") :].split("/", 1)[0] or None
    return uri, kind, provider, provider_item_id


def _track_to_params(
    t: Track,
) -> tuple[
    str,
    str,
    str,
    str,
    str,
    int,
    int,
    str,
    str,
    float | None,
    str,
    str,
]:
    # Identity/catalog columns only — the per-source columns (ext/embedded_art/
    # file_mtime/source/stream_url*/is_available/duration) live in track_sources
    # and were dropped from tracks in KAMP-539; the upsert populates them there.
    # KAMP-552: file_path is dropped too — identity is track_sources.uri, written
    # separately in the upsert's source-populate step.
    return (
        t.title,
        t.artist,
        t.album_artist,
        t.album,
        t.release_date,
        t.track_number,
        t.disc_number,
        t.mb_release_id,
        t.mb_recording_id,
        t.date_added,
        t.genre,
        t.label,
    )


def _detail_params(t: Track) -> tuple[int | str, ...]:
    """*t*'s detail columns (KAMP-850), in DETAIL_FIELDS order."""
    values = (getattr(t, name) for name in DETAIL_FIELDS)
    return tuple(int(v) if isinstance(v, bool) else v for v in values)


def _row_to_deferred_op(row: sqlite3.Row) -> DeferredOp:
    return DeferredOp(
        id=row["id"],
        op_type=row["op_type"],
        track_id=row["track_id"],
        payload_json=row["payload_json"],
        created_at=row["created_at"],
        attempts=row["attempts"],
        last_error=row["last_error"],
    )


def _row_to_pending_ingest(row: sqlite3.Row) -> PendingIngest:
    return PendingIngest(
        id=row["id"],
        artifact_path=row["artifact_path"],
        sale_item_id=row["sale_item_id"],
        tralbum_id=row["tralbum_id"],
        created_at=row["created_at"],
    )


def _detail_attrs(row: sqlite3.Row, names: "Collection[str]") -> dict[str, Any]:
    """The Track attributes of *row*'s detail columns; NULL reads as blank."""
    values = {
        name: (row[name] if name in names else None) or blank
        for name, blank in DETAIL_BLANKS.items()
    }
    return {**values, "compilation": bool(values["compilation"])}


def _row_to_track(row: sqlite3.Row) -> Track:
    names = row.keys()
    # DB rows store canonical bandcamp:// form (ensured by _track_to_params and
    # migration v22). Path() on POSIX still collapses the double-slash to single,
    # but all callers that need a stable string key use _canonical_track_uri() or
    # get_track_by_path(str) rather than str(track.file_path), so this is safe.
    return Track(
        id=row["id"],
        file_path=Path(row["file_path"]),
        # Apply display overrides (KAMP-467): if the user has set a display value,
        # use it in place of the Bandcamp-sourced canonical value.  The override is
        # NULL for local tracks and for streaming tracks the user has not edited.
        title=row["display_title"] or row["title"],
        artist=row["display_artist"] or row["artist"],
        album_artist=row["display_album_artist"] or row["album_artist"],
        album=row["display_album"] or row["album"],
        release_date=row["release_date"],
        track_number=row["track_number"],
        disc_number=row["disc_number"],
        ext=row["ext"],
        embedded_art=bool(row["embedded_art"]),
        mb_release_id=row["mb_release_id"],
        mb_recording_id=row["mb_recording_id"],
        # KAMP-634: carry the canonical album FK so identity lookups (e.g. search
        # album matching) never key on the mutable album TAG. Guarded because a
        # few callers build from partial/synthetic rows without the column; every
        # row is a sqlite3.Row (row_factory), so .keys() is always valid.
        album_id=row["album_id"] if "album_id" in names else 0,
        genre=row["genre"],
        label=row["label"],
        date_added=row["date_added"],
        last_played=row["last_played"],
        favorite=bool(row["favorite"]),
        play_count=row["play_count"],
        file_mtime=row["file_mtime"],
        source=row["source"],
        stream_url=row["stream_url"],
        stream_url_expires_at=row["stream_url_expires_at"],
        is_available=bool(row["is_available"]),
        duration=row["duration"],
        sale_item_id=row["sale_item_id"] or "",
        **_detail_attrs(row, names),
    )


def _playlist_row_to_dict(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "id": row["id"],
        "title": row["title"],
        "favorite": bool(row["favorite"]),
        "track_count": row["track_count"],
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
        "last_played_at": row["last_played_at"],
        "source": row["source"],
    }


# ---------------------------------------------------------------------------
# Artwork extraction
# ---------------------------------------------------------------------------


def extract_art(path: Path) -> tuple[bytes, str] | None:
    """Extract the first embedded cover image from an audio file.

    Returns (data, mime_type) or None if no art is found or the file
    cannot be read.  Supports MP3, M4A, FLAC, and OGG.
    """
    suffix = path.suffix.lower()
    try:
        if suffix == ".mp3":
            tags = id3.ID3(str(path))
            for key in tags:
                if key.startswith("APIC"):
                    frame = tags[key]
                    return bytes(frame.data), str(frame.mime)
        elif suffix == ".m4a":  # pragma: no branch
            audio = mutagen.mp4.MP4(str(path))
            covr = (audio.tags or {}).get("covr")  # type: ignore[call-overload]
            if covr:
                img = covr[0]
                mime = (
                    "image/jpeg"
                    if img.imageformat == mutagen.mp4.MP4Cover.FORMAT_JPEG
                    else "image/png"
                )
                return bytes(img), mime
        elif suffix == ".flac":
            audio = mutagen.flac.FLAC(str(path))
            if audio.pictures:
                pic = audio.pictures[0]
                return bytes(pic.data), str(pic.mime)
        elif suffix == ".ogg":
            import base64

            from mutagen.flac import Picture

            audio = mutagen.oggvorbis.OggVorbis(str(path))
            blocks = (audio.tags or {}).get("metadata_block_picture", [])  # type: ignore[call-overload]
            if blocks:
                pic = Picture(base64.b64decode(blocks[0]))
                return bytes(pic.data), str(pic.mime)
    except Exception:
        pass
    return None


# ---------------------------------------------------------------------------
# Tag readers — one per format
# ---------------------------------------------------------------------------


def _is_io_failure(exc: BaseException) -> bool:
    """True when *exc* is (or wraps) an OS-level read failure (KAMP-798).

    mutagen's file loaders re-raise an ``OSError`` such as ``PermissionError``
    as ``MutagenError(oserror)``, so the original sits in ``args`` rather than
    in the class hierarchy. Parse errors never carry an ``OSError``.
    """
    return isinstance(exc, OSError) or any(isinstance(a, OSError) for a in exc.args)


def _parse_num(value: str) -> int:
    """Parse "5" or "5/12" into 5; return 0 on failure."""
    try:
        return int(value.split("/")[0])
    except (ValueError, IndexError):
        return 0


def _read_details(
    read: "Callable[[Any], detail_tags.FileDetails]", tags: Any, path: Path
) -> dict[str, Any]:
    """The Track attributes of *tags*' detail fields (KAMP-850).

    An odd tag among them costs the details, never the track: one file that
    fails to read must not take the song out of the library.
    """
    try:
        return read(tags).columns()
    except Exception:
        logger.warning("Could not read the detail tags of %s", path, exc_info=True)
        return {}


def _read_mp3_tags(path: Path) -> Track:
    # KAMP-798: a failed read means "unknown", never "empty". OSError (a locked
    # or momentarily unavailable file, e.g. cloud-synced) propagates so the
    # scanner indexes nothing and retries next scan; a blank row would store the
    # file's mtime and never be re-read. A 0-byte file (sync placeholder) also
    # has no ID3 header but is not "untagged", so it is treated the same way.
    # Parse errors keep the blank fallback so a playable but odd file still shows.
    if path.stat().st_size == 0:
        raise OSError(f"empty file, tags not readable yet: {path}")
    try:
        tags = id3.ID3(str(path))
    except Exception as exc:
        if _is_io_failure(exc):
            raise
        tags = id3.ID3()

    # mutagen.mp3.MP3 parses the MPEG stream (required for duration); kept
    # separate from the ID3 read above to avoid raising on fake test files.
    try:
        duration = mutagen.mp3.MP3(str(path)).info.length
    except Exception:
        duration = 0.0

    def _str(frame_key: str) -> str:
        frame = tags.get(frame_key)
        if not frame:
            return ""
        # ID3 text frames may encode multiple values separated by \x00.
        # Replace with " / " for human-readable display.
        return str(frame).replace("\x00", " / ")

    artist = _str("TPE1")
    # Multi-value genre (KAMP-586): a TCON frame's .text is already the list of
    # separate values; the legacy `genre` string keeps its " / "-join for display.
    _tcon = tags.get("TCON")
    genres = [str(g).strip() for g in (_tcon.text if _tcon else []) if str(g).strip()]
    return Track(
        file_path=path,
        ext="mp3",
        artist=artist,
        album_artist=_str("TPE2") or artist,  # fall back to artist when TPE2 absent
        album=_str("TALB"),
        release_date=_str("TDRC"),
        title=_str("TIT2"),
        track_number=_parse_num(_str("TRCK")),
        disc_number=_parse_num(_str("TPOS")) or 1,
        embedded_art=any(k.startswith("APIC") for k in tags),
        mb_release_id=_str("TXXX:MusicBrainz Album Id")
        or _str("TXXX:MusicBrainz Release Id"),
        mb_recording_id=read_recording_mbid(tags),
        genre=_str("TCON"),
        genres=genres,
        label=_str("TPUB"),
        duration=duration,
        sale_item_id=_str("TXXX:KAMP_SALE_ITEM_ID"),
        **_read_details(detail_tags.read_id3, tags, path),
    )


def _read_m4a_tags(path: Path) -> Track:
    audio = None
    try:
        audio = mutagen.mp4.MP4(str(path))
        tags = audio.tags or {}
    except Exception as exc:
        # KAMP-798: unreadable is not untagged; see _read_mp3_tags.
        if _is_io_failure(exc):
            raise
        tags = {}

    try:
        duration = float(audio.info.length) if audio is not None else 0.0
    except Exception:
        duration = 0.0

    def _s(key: str) -> str:
        vals = tags.get(key)
        if not vals:
            return ""
        v = vals[0]
        # MP4FreeForm (MBID fields) needs decoding
        return v.decode() if isinstance(v, (bytes, bytearray)) else str(v)

    trkn = tags.get("trkn")
    track_number = trkn[0][0] if trkn else 0
    disk = tags.get("disk")
    disc_number = disk[0][0] if disk else 1

    artist = _s("\xa9ART")
    # Multi-value genre (KAMP-586): \xa9gen is a list of values.
    _gen_vals = tags.get("\xa9gen") or []
    genres = [str(v).strip() for v in _gen_vals if str(v).strip()]
    return Track(
        file_path=path,
        ext="m4a",
        artist=artist,
        album_artist=_s("aART") or artist,  # fall back to artist when aART absent
        album=_s("\xa9alb"),
        release_date=_s("\xa9day"),
        title=_s("\xa9nam"),
        track_number=track_number,
        disc_number=disc_number or 1,
        embedded_art=bool(tags.get("covr")),
        mb_release_id=_s("----:com.apple.iTunes:MusicBrainz Album Id")
        or _s("----:com.apple.iTunes:MusicBrainz Release Id"),
        mb_recording_id=_s("----:com.apple.iTunes:MusicBrainz Track Id"),
        genre=_s("\xa9gen"),
        genres=genres,
        label=_s("----:com.apple.iTunes:LABEL"),
        duration=duration,
        sale_item_id=_s("----:com.apple.iTunes:KAMP_SALE_ITEM_ID"),
        **_read_details(detail_tags.read_mp4, tags, path),
    )


def _read_vorbis_tags(path: Path, *, is_flac: bool) -> Track:
    """Read tags from a FLAC or OGG Vorbis file."""
    audio = None
    try:
        if is_flac:
            audio = mutagen.flac.FLAC(str(path))
        else:
            audio = mutagen.oggvorbis.OggVorbis(str(path))
        # Vorbis comment keys are case-insensitive; real mutagen VCFLACDict/
        # VCommentDict yields lowercase keys from dict(), so normalise to
        # uppercase so that _s("ARTIST") etc. always find a match.
        tags: dict[str, list[str]] = {
            k.upper(): (v if isinstance(v, list) else [v])
            for k, v in dict(audio.tags or {}).items()
        }
        pictures = getattr(audio, "pictures", [])
    except Exception as exc:
        # KAMP-798: unreadable is not untagged; see _read_mp3_tags.
        if _is_io_failure(exc):
            raise
        tags = {}
        pictures = []

    try:
        duration = float(audio.info.length) if audio is not None else 0.0
    except Exception:
        duration = 0.0

    def _s(key: str) -> str:
        vals = tags.get(key)
        return vals[0] if vals else ""

    artist = _s("ARTIST")
    # Multi-value genre (KAMP-586): Vorbis allows repeated GENRE comments; the
    # dict above normalized them to a list.
    genres = [str(g).strip() for g in tags.get("GENRE", []) if str(g).strip()]
    return Track(
        file_path=path,
        ext="flac" if is_flac else "ogg",
        artist=artist,
        album_artist=_s("ALBUMARTIST")
        or artist,  # fall back to artist when ALBUMARTIST absent
        album=_s("ALBUM"),
        release_date=_s("DATE"),
        title=_s("TITLE"),
        track_number=_parse_num(_s("TRACKNUMBER")),
        disc_number=_parse_num(_s("DISCNUMBER")) or 1,
        embedded_art=bool(pictures),
        mb_release_id=_s("MUSICBRAINZ_ALBUMID"),
        mb_recording_id=_s("MUSICBRAINZ_TRACKID"),
        genre=_s("GENRE"),
        genres=genres,
        label=_s("LABEL") or _s("ORGANIZATION"),
        duration=duration,
        sale_item_id=_s("KAMP_SALE_ITEM_ID"),
        **_read_details(detail_tags.read_vorbis, tags, path),
    )


def write_title_to_file(path: Path, title: str) -> None:
    """Write a new title tag to an audio file without touching other tags."""
    _require_existing_file(path)
    suffix = path.suffix.lower()
    if suffix == ".mp3":
        tags = _load_id3_for_write(path)
        tags["TIT2"] = id3.TIT2(encoding=3, text=title)
        tags.save(str(path))
    elif suffix == ".m4a":
        audio = mutagen.mp4.MP4(str(path))
        if audio.tags is None:
            audio.add_tags()
        audio.tags["\xa9nam"] = [title]  # type: ignore[index]
        audio.save()
    elif suffix == ".flac":
        audio = mutagen.flac.FLAC(str(path))
        if audio.tags is None:
            audio.add_tags()
        audio.tags["TITLE"] = [title]  # type: ignore[index]
        audio.save()
    elif suffix == ".ogg":
        audio = mutagen.oggvorbis.OggVorbis(str(path))
        if audio.tags is None:
            audio.add_tags()
        audio.tags["TITLE"] = [title]  # type: ignore[index]
        audio.save()
    else:
        raise ValueError(f"Unsupported format for title write: {path.suffix}")


def write_artist_to_file(path: Path, artist: str) -> None:
    """Write a new per-track artist tag to an audio file without touching other tags.

    Tag-only (KAMP-582): artist edits never rename/move the file — see the
    tags PATCH for the rename machinery that titles need and artists don't.
    """
    _require_existing_file(path)
    suffix = path.suffix.lower()
    if suffix == ".mp3":
        tags = _load_id3_for_write(path)
        tags["TPE1"] = id3.TPE1(encoding=3, text=artist)
        tags.save(str(path))
    elif suffix == ".m4a":
        audio = mutagen.mp4.MP4(str(path))
        if audio.tags is None:
            audio.add_tags()
        audio.tags["\xa9ART"] = [artist]  # type: ignore[index]
        audio.save()
    elif suffix == ".flac":
        audio = mutagen.flac.FLAC(str(path))
        if audio.tags is None:
            audio.add_tags()
        audio.tags["ARTIST"] = [artist]  # type: ignore[index]
        audio.save()
    elif suffix == ".ogg":
        audio = mutagen.oggvorbis.OggVorbis(str(path))
        if audio.tags is None:
            audio.add_tags()
        audio.tags["ARTIST"] = [artist]  # type: ignore[index]
        audio.save()
    else:
        raise ValueError(f"Unsupported format for artist write: {path.suffix}")


def write_album_tags_to_file(
    path: Path,
    album: str | None,
    album_artist: str | None,
    artist: str | None = None,
) -> None:
    """Write album and album_artist tags to an audio file without touching other tags.

    None leaves a tag alone.

    artist, when provided, also updates the per-track artist tag (TPE1 / ©ART /
    ARTIST).  Pass it when track.artist matched the old album_artist so that
    renaming a single-artist album keeps the per-track tag in sync.
    """
    _require_existing_file(path)
    suffix = path.suffix.lower()
    if suffix == ".mp3":
        tags = _load_id3_for_write(path)
        if album is not None:
            tags["TALB"] = id3.TALB(encoding=3, text=album)
        if album_artist is not None:
            tags["TPE2"] = id3.TPE2(encoding=3, text=album_artist)
        if artist is not None:
            tags["TPE1"] = id3.TPE1(encoding=3, text=artist)
        tags.save(str(path))
    elif suffix == ".m4a":
        audio = mutagen.mp4.MP4(str(path))
        if audio.tags is None:
            audio.add_tags()
        if album is not None:
            audio.tags["\xa9alb"] = [album]  # type: ignore[index]
        if album_artist is not None:
            audio.tags["aART"] = [album_artist]  # type: ignore[index]
        if artist is not None:
            audio.tags["\xa9ART"] = [artist]  # type: ignore[index]
        audio.save()
    elif suffix == ".flac":
        audio = mutagen.flac.FLAC(str(path))
        if audio.tags is None:
            audio.add_tags()
        if album is not None:
            audio.tags["ALBUM"] = [album]  # type: ignore[index]
        if album_artist is not None:
            audio.tags["ALBUMARTIST"] = [album_artist]  # type: ignore[index]
        if artist is not None:
            audio.tags["ARTIST"] = [artist]  # type: ignore[index]
        audio.save()
    elif suffix == ".ogg":
        audio = mutagen.oggvorbis.OggVorbis(str(path))
        if audio.tags is None:
            audio.add_tags()
        if album is not None:
            audio.tags["ALBUM"] = [album]  # type: ignore[index]
        if album_artist is not None:
            audio.tags["ALBUMARTIST"] = [album_artist]  # type: ignore[index]
        if artist is not None:
            audio.tags["ARTIST"] = [artist]  # type: ignore[index]
        audio.save()
    else:
        raise ValueError(f"Unsupported format for album tag write: {path.suffix}")


def write_meta_tags_to_file(
    path: Path,
    *,
    genre: str | None = None,
    genres: list[str] | None = None,
    label: str | None = None,
    release_date: str | None = None,
    mb_release_id: str | None = None,
) -> None:
    """Write genre, label, release_date, and/or mb_release_id to an audio file without moving it.

    Only the fields that are not None are written; the others are left
    unchanged on disk.  This is a tag-only operation — no file rename occurs.

    Genre is multi-value (KAMP-586): pass *genres* (a list) to write native
    multi-value tags; the legacy scalar *genre* is accepted for back-compat and
    treated as a single-element list. An empty list clears the genre tag.
    """
    # Resolve to one effective genre list (None = leave unchanged).
    genre_list: list[str] | None
    if genres is not None:
        genre_list = [g for g in genres if g.strip()]
    elif genre is not None:
        genre_list = [genre] if genre.strip() else []
    else:
        genre_list = None

    _require_existing_file(path)
    suffix = path.suffix.lower()
    if suffix == ".mp3":
        tags = _load_id3_for_write(path)
        if genre_list is not None:
            tags.delall("TCON")
            if genre_list:
                tags["TCON"] = id3.TCON(encoding=3, text=genre_list)
        if label is not None:
            tags["TPUB"] = id3.TPUB(encoding=3, text=label)
        if release_date is not None:
            tags["TDRC"] = id3.TDRC(encoding=3, text=release_date)
        if mb_release_id:
            tags["TXXX:MusicBrainz Album Id"] = id3.TXXX(
                encoding=3, desc="MusicBrainz Album Id", text=mb_release_id
            )
        elif mb_release_id is not None:
            # Both spellings: the reader falls back to the second (KAMP-850).
            tags.delall("TXXX:MusicBrainz Album Id")
            tags.delall("TXXX:MusicBrainz Release Id")
        tags.save(str(path))
    elif suffix == ".m4a":
        audio = mutagen.mp4.MP4(str(path))
        if audio.tags is None:
            audio.add_tags()
        if genre_list is not None:
            if genre_list:
                audio.tags["\xa9gen"] = genre_list  # type: ignore[index]
            else:
                audio.tags.pop("\xa9gen", None)  # type: ignore[union-attr]
        if label is not None:
            audio.tags["----:com.apple.iTunes:LABEL"] = [  # type: ignore[index]
                mutagen.mp4.MP4FreeForm(label.encode())
            ]
        if release_date is not None:
            audio.tags["\xa9day"] = [release_date]  # type: ignore[index]
        if mb_release_id:
            audio.tags["----:com.apple.iTunes:MusicBrainz Album Id"] = [  # type: ignore[index]
                mutagen.mp4.MP4FreeForm(mb_release_id.encode())
            ]
        elif mb_release_id is not None:
            for name in ("MusicBrainz Album Id", "MusicBrainz Release Id"):
                audio.tags.pop(f"----:com.apple.iTunes:{name}", None)  # type: ignore[union-attr]
        audio.save()
    elif suffix in (".flac", ".ogg"):
        audio = (
            mutagen.flac.FLAC(str(path))
            if suffix == ".flac"
            else mutagen.oggvorbis.OggVorbis(str(path))
        )
        if audio.tags is None:
            audio.add_tags()
        if genre_list is not None:
            if genre_list:
                audio.tags["GENRE"] = genre_list  # type: ignore[index]
            elif "GENRE" in audio.tags:  # type: ignore[operator]
                # Not pop(key, None): a Vorbis comment's pop takes no default,
                # so clearing the genres of a FLAC or OGG raised TypeError.
                del audio.tags["GENRE"]  # type: ignore[union-attr]
        if label is not None:
            audio.tags["LABEL"] = [label]  # type: ignore[index]
        if release_date is not None:
            audio.tags["DATE"] = [release_date]  # type: ignore[index]
        if mb_release_id:
            audio.tags["MUSICBRAINZ_ALBUMID"] = [mb_release_id]  # type: ignore[index]
        elif mb_release_id is not None and "MUSICBRAINZ_ALBUMID" in audio.tags:  # type: ignore[operator]
            del audio.tags["MUSICBRAINZ_ALBUMID"]  # type: ignore[union-attr]
        audio.save()
    else:
        raise ValueError(f"Unsupported format for meta tag write: {path.suffix}")


def write_track_mbid_to_file(path: Path, *, mb_recording_id: str) -> None:
    """Write a MusicBrainz recording ID to an audio file without moving it.

    "" removes it, older spellings included. Tag-only: no file rename occurs.
    """
    _require_existing_file(path)
    suffix = path.suffix.lower()
    if suffix == ".mp3":
        tags = _load_id3_for_write(path)
        set_recording_mbid(tags, mb_recording_id)
        tags.save(str(path))
    elif suffix == ".m4a":
        audio = mutagen.mp4.MP4(str(path))
        if audio.tags is None:
            audio.add_tags()
        key = "----:com.apple.iTunes:MusicBrainz Track Id"
        if mb_recording_id:
            audio.tags[key] = [  # type: ignore[index]
                mutagen.mp4.MP4FreeForm(mb_recording_id.encode())
            ]
        else:
            audio.tags.pop(key, None)  # type: ignore[union-attr]
        audio.save()
    elif suffix in (".flac", ".ogg"):
        audio = (
            mutagen.flac.FLAC(str(path))
            if suffix == ".flac"
            else mutagen.oggvorbis.OggVorbis(str(path))
        )
        if audio.tags is None:
            audio.add_tags()
        if mb_recording_id:
            audio.tags["MUSICBRAINZ_TRACKID"] = [mb_recording_id]  # type: ignore[index]
        else:
            for key in ("MUSICBRAINZ_TRACKID", "MUSICBRAINZ_RECORDINGID"):
                if key in audio.tags:  # type: ignore[operator]
                    del audio.tags[key]  # type: ignore[union-attr]
        audio.save()
    else:
        raise ValueError(f"Unsupported format for MBID tag write: {path.suffix}")


#: The ``tracks`` columns (plus the ``genres`` list) write_fields_to_file takes.
FILE_FIELDS: tuple[str, ...] = (
    "title",
    "artist",
    "album",
    "album_artist",
    "release_date",
    "label",
    "genres",
    "mb_release_id",
    "mb_recording_id",
    "track_number",
    "disc_number",
    *DETAIL_FIELDS,
)
_META_FIELDS = ("genres", "label", "release_date", "mb_release_id")
#: The ones the import repair's writer takes. It keeps a pair whole ("3/12"
#: renumbered to 4 stays "/12"), so a number and its total go in one call.
_PAIR_FIELDS = (
    "track_number",
    "track_total",
    "disc_number",
    "disc_total",
    "compilation",
)


def write_fields_to_file(path: Path, fields: Mapping[str, Any]) -> None:
    """Write *fields* (:data:`FILE_FIELDS` names) to an audio file's tags.

    The one place an in-app edit reaches a file (KAMP-848): the single-field
    endpoints, the batch and the deferred-op drain all call it. None means
    "leave alone", as it does for the writers below. Tags only, never a rename.

    Numbers and the detail fields go first: theirs are the strict ID3 loads, so
    a damaged header raises ``TagWriteRefused`` before another writer starts a
    fresh tag block over it.
    """
    unknown = sorted(fields.keys() - set(FILE_FIELDS))
    if unknown:
        raise ValueError(f"cannot write {unknown}; writable: {FILE_FIELDS}")
    given = {name: value for name, value in fields.items() if value is not None}

    pairs: dict[str, PatchValue] = {n: given[n] for n in _PAIR_FIELDS if n in given}
    if pairs:
        result = write_track_fields(path, pairs)
        if result.unsatisfiable:
            # The batch refuses this; a queued edit can still meet a file that
            # lost its number since.
            logger.warning(
                "Not written to %s, there is no number to attach it to: %s",
                path,
                ", ".join(result.unsatisfiable),
            )
    details = {n: given[n] for n in detail_tags.TEXT_TAGS if n in given}
    if details:
        write_detail_fields(path, details)
    if "album" in given or "album_artist" in given:
        write_album_tags_to_file(
            path,
            given.get("album"),
            given.get("album_artist"),
            artist=given.get("artist"),
        )
    elif "artist" in given:
        write_artist_to_file(path, given["artist"])
    if "title" in given:
        write_title_to_file(path, given["title"])
    if any(name in given for name in _META_FIELDS):
        write_meta_tags_to_file(
            path, **{name: given.get(name) for name in _META_FIELDS}
        )
    if "mb_recording_id" in given:
        write_track_mbid_to_file(path, mb_recording_id=given["mb_recording_id"])


def _read_tags(path: Path) -> Track | None:
    """Dispatch to the appropriate tag reader; return None on unrecognised format.

    Populates ``date_added`` from the file's birthtime/ctime so the library
    scanner can persist when each track first appeared on disk.
    """
    suffix = path.suffix.lower()
    # KAMP-798: stat before the read. A file that changes mid-read then keeps
    # the older mtime against the older tags, so the next scan re-reads it.
    mtime = _get_mtime(path)
    try:
        if suffix == ".mp3":
            track = _read_mp3_tags(path)
        elif suffix == ".m4a":
            track = _read_m4a_tags(path)
        elif suffix == ".flac":
            track = _read_vorbis_tags(path, is_flac=True)
        elif suffix == ".ogg":
            track = _read_vorbis_tags(path, is_flac=False)
        else:
            return None
        track.date_added = _get_date_added(path)
        track.file_mtime = mtime
        return track
    except Exception:
        logger.warning("Could not read tags from %s", path, exc_info=True)
    return None


def read_indexable_track(path: Path) -> Track | None:
    """One file as the scanner indexes it: its tags, plus a folder cover.

    The scanner's per-file read. Undo's write phase (KAMP-841) calls it for
    the files it wrote, so the DB step that follows needs no file I/O.
    """
    track = _read_tags(path)
    if track is not None and not track.embedded_art and _has_cover_file(path.parent):
        track.embedded_art = True
    return track


# ---------------------------------------------------------------------------
# Scanner
# ---------------------------------------------------------------------------


#: Files per transaction of the detail backfill. The files are read outside it,
#: so a large library never holds the write lock for the whole pass.
_DETAIL_BACKFILL_BATCH = 200


class LibraryScanner:
    """Walk a library directory and keep the LibraryIndex in sync."""

    def __init__(self, index: LibraryIndex) -> None:
        self._index = index

    def scan(
        self,
        library_path: Path,
        on_progress: Callable[[int, int, "Track | None"], None] | None = None,
    ) -> ScanResult:
        """Scan *library_path* recursively and update the index.

        New files are read and added. Files whose mtime has changed since the
        last scan are re-read so tag edits (e.g. adding cover art) are picked
        up automatically. Index entries whose files no longer exist on disk are
        removed.

        *on_progress*, if provided, is called after each processed file's tags
        are read with (current, total, track) where total = number of files to
        index (new + updated) and track is the parsed Track (or None if parsing
        failed).
        """
        if not library_path.exists():
            return ScanResult(added=0, removed=0, unchanged=0)

        on_disk: set[Path] = {
            p
            for p in library_path.rglob("*")
            if p.is_file() and p.suffix.lower() in _AUDIO_SUFFIXES
        }
        indexed = self._index.indexed_paths_with_mtime()
        in_index = set(indexed.keys())

        to_add = on_disk - in_index

        # Re-read any existing file whose mtime differs from what was stored.
        # A None stored mtime (pre-v6 rows) is treated as changed so they get
        # backfilled on the first scan after the migration.
        to_update: set[Path] = set()
        for path in on_disk & in_index:
            current_mtime = _get_mtime(path)
            if current_mtime is None:
                continue  # can't stat — leave it alone
            if indexed[path] != current_mtime:
                to_update.add(path)

        to_process = to_add | to_update
        total = len(to_process)
        tracks_to_upsert: list[Track] = []
        for current, path in enumerate(to_process, start=1):
            track = read_indexable_track(path)
            if track is not None:
                tracks_to_upsert.append(track)
            else:
                logger.warning("Skipped unreadable file: %s", path)
            if on_progress is not None:
                on_progress(current, total, track)

        # Defence in depth: if a "new" file shares a mb_recording_id with a
        # track that is about to be removed (i.e. the file was moved outside
        # Kamp), update the existing row's path rather than creating a duplicate.
        removed_paths = in_index - on_disk
        removed_by_mbid: dict[str, Track] = {}
        for p in removed_paths:
            t = self._index.get_track_by_path(p)
            if t is not None and t.mb_recording_id:
                removed_by_mbid[t.mb_recording_id] = t

        reconciled_old_paths: set[Path] = set()
        reconciled_new_paths: set[Path] = set()
        for track in tracks_to_upsert:
            if track.file_path not in to_add or not track.mb_recording_id:
                continue
            old = removed_by_mbid.get(track.mb_recording_id)
            if old is None:
                continue
            # KAMP-840: a file moved outside Kamp is an outside change, so a
            # new title from it is import, and a user title keeps protection.
            title_source = (
                scanned_source(self._index.tag_sources(old.id)["title"], None)
                if old.title != track.title
                else None
            )
            self._index.move_track(
                old.file_path,
                track.file_path,
                track.title,
                track.file_mtime or 0.0,
                tag_sources=(
                    {old.id: {"title": title_source}} if title_source else None
                ),
            )
            logger.info(
                "Reconciled moved track by recording id: %s → %s",
                old.file_path,
                track.file_path,
            )
            reconciled_old_paths.add(old.file_path)
            reconciled_new_paths.add(track.file_path)

        upsert_subset = [
            t for t in tracks_to_upsert if t.file_path not in reconciled_new_paths
        ]
        self._index.upsert_many(upsert_subset)

        # KAMP-553: the old inherit_remote_favorites/_play_counts pass on
        # newly_added was proven dead — the reconcile merge inside upsert_many
        # (KAMP-541) always collapses a scanned local file onto its bandcamp://
        # sibling first, MAX-carrying favorite/play_count, so there was never a
        # second row left for inherit to write to. Both functions were deleted.
        newly_added = [t for t in upsert_subset if t.file_path in to_add]
        added = len(newly_added) + len(reconciled_new_paths)
        updated = len([t for t in upsert_subset if t.file_path in to_update])

        removed = 0
        for path in removed_paths:
            if path not in reconciled_old_paths:
                self._index.remove_track(path)
                removed += 1

        # A removal may have emptied an album; prune the now-orphaned local
        # rows so a deleted album folder disappears entirely (KAMP-522) rather
        # than lingering as a zero-track ghost. Only when something was removed
        # — idle scans never touch the albums table. An *update* that empties
        # an album (a tag edit merging a split album, KAMP-838) is pruned inside
        # upsert_many, scoped to the albums it emptied: a library-wide sweep here
        # would also delete the favorite album it deliberately keeps when the
        # moved tracks went to more than one album.
        if removed:
            pruned = self._index.prune_empty_albums()
            if pruned:
                logger.info("Pruned %d empty album(s) after scan removals", pruned)

        unchanged = len(on_disk & in_index) - len(to_update)

        self._backfill_details(on_disk)

        # KAMP-862: an imported album's review waits for the scan that
        # indexes its tracks. Every scan tries, and the gate decides.
        self._index.apply_pending_reviews()

        return ScanResult(
            added=added,
            removed=removed,
            unchanged=unchanged,
            updated=updated,
            new_tracks=newly_added,
        )

    def _backfill_details(self, on_disk: "Collection[Path]") -> None:
        """Read the detail fields of tracks no build has read them for (KAMP-850).

        An upgraded library has them NULL, and its files' mtimes have not moved,
        so the scan above never re-reads them. Clearing the stored mtimes would
        re-read everything into every column, over an edit still waiting for
        its file and into the open reviews. This fills NULLs only. One SELECT
        when there is nothing to do. A file that can't be read now stays NULL
        and is tried by the next scan.
        """
        todo = [
            (tid, path)
            for tid, path in self._index.tracks_without_details()
            if path in on_disk
        ]
        if not todo:
            return
        started = _time.monotonic()
        filled = 0
        for start in range(0, len(todo), _DETAIL_BACKFILL_BATCH):
            read = (
                (tid, read_indexable_track(path))
                for tid, path in todo[start : start + _DETAIL_BACKFILL_BATCH]
            )
            batch = {tid: track for tid, track in read if track is not None}
            self._index.fill_missing_details(batch)
            filled += len(batch)
        logger.info(
            "KAMP-850: read the detail tags of %d of %d tracks in %.1fs",
            filled,
            len(todo),
            _time.monotonic() - started,
        )
