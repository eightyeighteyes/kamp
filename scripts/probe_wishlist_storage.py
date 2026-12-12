"""Probe how wishlist tracks behave under each storage model (KAMP-804).

Usage:
    poetry run python scripts/probe_wishlist_storage.py --snapshot <copy.db> \
        [--work <dir>]

<copy.db> must be a COPY of a library (never the live library.db: KAMP-737).
Every scenario copies it again into --work (default: a temp dir), so the
snapshot itself is never written. The script refuses any path inside the
daemon's state dir.

The code under test is whatever `kamp_core` is importable, i.e. this checkout.
On a branch that has not implemented a wishlist model, that is exactly the
"older build" a downgrade would run, which is what the leak section measures.

Sections:
  leaks      Plant one wishlist album as model A (intermingled: owned-shaped
             rows via upsert_many, keyed bandcamp://<tralbum_id>/<n>) and as
             model C (hybrid: tracks + track_sources + track_stats, no albums
             row, provider 'bandcamp_wishlist', bandcamp://wishlist/... uri),
             then report which read APIs show it.
             Positive control: model A must appear in albums().
  collide    Plant a model-A album whose names match an album the library
             already holds, and report whether it merges into it.
  resolver   resolve_playback_uri on each model's track with an expired and a
             fresh cached URL (stubbed network), plus the hazard a numeric
             tralbum_id would hit if it equalled an owned sale_item_id.
  promote    Model C purchase: naive sync (must fork: positive control), then
             promote-before-upsert (must keep ids, one album, stats).

Exit status is non-zero if a positive control fails to fire.
"""

from __future__ import annotations

import argparse
import shutil
import sqlite3
import sys
import tempfile
import time
from pathlib import Path
from typing import Callable

# Run as a plain script (`python scripts/...`), so put the repo root on the path.
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from kamp_core.library import (  # noqa: E402
    Condition,
    Group,
    LibraryIndex,
    MagicCriteria,
    Track,
)
from kamp_core.server import resolve_playback_uri  # noqa: E402

MARK = "Kamp804probe"  # distinctive token: FTS-searchable, never a real name
GENRE = "kamp804probegenre"
N_TRACKS = 3


def _refuse_live(path: Path) -> None:
    from kamp_daemon.config import _state_dir

    live = _state_dir().resolve()
    p = path.resolve()
    if p == live or live in p.parents:
        sys.exit(f"refusing to touch {p}: it is inside the live state dir {live}")


def _copy(snapshot: Path, work: Path, name: str) -> Path:
    dst = work / f"{name}.db"
    shutil.copyfile(snapshot, dst)
    return dst


def _unowned_wishlist_album(db: Path) -> tuple[str, str, str, str]:
    """A real wishlisted album by an artist the library knows nothing about.

    The artist must be absent too, or artist-level surfaces (artists(),
    top_artists) would read as leaks when the artist is merely already owned.
    """
    con = sqlite3.connect(db)
    row = con.execute(
        "SELECT w.tralbum_id, w.band_name, w.item_title, w.item_url"
        " FROM bandcamp_wishlist w"
        " WHERE w.tralbum_type = 'a'"
        "   AND w.tralbum_id NOT IN (SELECT tralbum_id FROM bandcamp_collection)"
        "   AND NOT EXISTS (SELECT 1 FROM albums a"
        "       WHERE a.album_artist = w.band_name COLLATE NOCASE)"
        "   AND NOT EXISTS (SELECT 1 FROM artists ar"
        "       WHERE ar.name = w.band_name COLLATE NOCASE)"
        "   AND NOT EXISTS (SELECT 1 FROM tracks t"
        "       WHERE t.artist = w.band_name COLLATE NOCASE)"
        " ORDER BY w.tralbum_id LIMIT 1"
    ).fetchone()
    con.close()
    if row is None:
        sys.exit("snapshot has no unowned, non-colliding wishlist album")
    return (str(row[0]), str(row[1]), str(row[2]), str(row[3]))


def _stream_tracks(uri_prefix: str, artist: str, title: str) -> list[Track]:
    """Tracks shaped exactly as fetch_album_tracks builds them."""
    return [
        Track(
            file_path=Path(f"{uri_prefix}/{n}"),
            title=f"{MARK} track {n}",
            artist=artist,
            album_artist=artist,
            album=title,
            release_date="2026-01-01",
            track_number=n,
            disc_number=1,
            ext="mp3",
            embedded_art=False,
            mb_release_id="",
            mb_recording_id="",
            source="bandcamp",
            date_added=time.time(),
            is_available=True,
            duration=180.0,
            genres=[GENRE],
        )
        for n in range(1, N_TRACKS + 1)
    ]


def plant_model_a(idx: LibraryIndex, tralbum_id: str, artist: str, title: str) -> None:
    """Intermingle as the existing stream sync would, with tralbum_id in the uri."""
    idx.upsert_many(_stream_tracks(f"bandcamp://{tralbum_id}", artist, title))
    for n in range(1, N_TRACKS + 1):
        idx.record_track_started(Path(f"bandcamp://{tralbum_id}/{n}"))
        idx.record_played(Path(f"bandcamp://{tralbum_id}/{n}"))


def c_uri(tralbum_id: str, n: int) -> str:
    return f"bandcamp://wishlist/a{tralbum_id}/{n}"


def plant_model_c(
    db: Path, tralbum_id: str, artist: str, title: str, cached_expiry: float
) -> list[int]:
    """Hybrid: real track rows with album_id NULL, no albums row, no FTS, no
    genres. Raw SQL because no build implements it yet."""
    con = sqlite3.connect(db)
    con.execute("PRAGMA foreign_keys=ON")
    ids: list[int] = []
    for n in range(1, N_TRACKS + 1):
        cur = con.execute(
            "INSERT INTO tracks (title, artist, album_artist, album, release_date,"
            " track_number, disc_number, date_added) VALUES (?,?,?,?,?,?,?,?)",
            (
                f"{MARK} track {n}",
                artist,
                artist,
                title,
                "2026-01-01",
                n,
                1,
                time.time(),
            ),
        )
        tid = int(cur.lastrowid or 0)
        ids.append(tid)
        con.execute(
            "INSERT INTO track_sources (track_id, kind, provider, provider_item_id,"
            " uri, ext, duration, stream_url, stream_url_expires_at)"
            " VALUES (?, 'stream', 'bandcamp_wishlist', ?, ?, 'mp3', 180, ?, ?)",
            (
                tid,
                f"a{tralbum_id}",
                c_uri(tralbum_id, n),
                "https://cdn.example/cached.mp3",
                cached_expiry,
            ),
        )
        con.execute(
            "INSERT INTO track_stats (track_id, play_count, last_played)"
            " VALUES (?, 2, ?)",
            (tid, time.time()),
        )
    con.commit()
    con.close()
    return ids


def where_visible(idx: LibraryIndex, artist: str, title: str) -> dict[str, bool]:
    """Which read APIs expose the planted album, as an older build sees it."""

    def has(tracks: list[Track]) -> bool:
        return any(MARK in t.title for t in tracks)

    pid = idx.create_magic_playlist(
        f"{MARK} magic",
        MagicCriteria(
            groups=[
                Group(
                    conditions=[Condition("track.source", "is", "bandcamp")],
                    match="all",
                )
            ],
            match="all",
        ),
    )
    magic_ids = set(idx.evaluate_magic_playlist(pid))
    marked_ids = {t.id for t in idx.all_tracks() if MARK in t.title}
    out = {
        "albums() grid": any(
            a.album.casefold() == title.casefold()
            and a.album_artist.casefold() == artist.casefold()
            for a in idx.albums()
        ),
        "top_albums(most_played)": any(
            a.album.casefold() == title.casefold()
            for a in idx.top_albums("most_played")
        ),
        "artists()": artist.casefold() in {a.casefold() for a in idx.artists()},
        "search() now": has(idx.search(MARK)),
        "all_tracks()": bool(marked_ids),
        "top_tracks()": has(idx.top_tracks(1_000_000)),
        "tracks_for_genre()": has(idx.tracks_for_genre(GENRE)),
        "magic playlist (source is bandcamp)": bool(magic_ids & marked_ids),
        "top_artists (play_time)": False,  # filled below
    }
    # search after the next scan: _rebuild_fts reads the base tracks table.
    idx._rebuild_fts()
    out["search() after next scan"] = has(idx.search(MARK))
    return out


def section_leaks(snapshot: Path, work: Path) -> bool:
    tralbum_id, artist, title, _url = _unowned_wishlist_album(snapshot)
    print(f"\n== leaks  (album: {artist!r} / {title!r}, tralbum_id {tralbum_id})")
    results: dict[str, dict[str, bool]] = {}

    db_a = _copy(snapshot, work, "leaks_a")
    idx = LibraryIndex(db_a)
    plant_model_a(idx, tralbum_id, artist, title)
    idx.record_play_time(Path(f"bandcamp://{tralbum_id}/1"), 600.0)
    results["A"] = where_visible(idx, artist, title)
    results["A"]["top_artists (play_time)"] = any(
        a.name.casefold() == artist.casefold() for a in idx.top_artists(5000)
    )
    idx.close()

    db_c = _copy(snapshot, work, "leaks_c")
    plant_model_c(db_c, tralbum_id, artist, title, cached_expiry=time.time() + 3600)
    idx = LibraryIndex(db_c)  # an older build opening hybrid data
    idx.record_play_time(Path(c_uri(tralbum_id, 1)), 600.0)
    results["C"] = where_visible(idx, artist, title)
    results["C"]["top_artists (play_time)"] = any(
        a.name.casefold() == artist.casefold() for a in idx.top_artists(5000)
    )
    idx.close()

    width = max(len(k) for k in results["A"])
    print(f"   {'surface'.ljust(width)}  A(intermingle)  C(hybrid)")
    for k in results["A"]:
        a, c = results["A"][k], results["C"][k]
        print(
            f"   {k.ljust(width)}  {'LEAKS' if a else '-':14}  {'LEAKS' if c else '-'}"
        )
    ok = results["A"]["albums() grid"]
    print(
        f"   positive control (A appears in albums()): {'fired' if ok else 'DID NOT FIRE'}"
    )
    return ok


def section_collide(snapshot: Path, work: Path) -> bool:
    con = sqlite3.connect(snapshot)
    row = con.execute(
        "SELECT w.tralbum_id, a.album_artist, a.album, a.id,"
        " (SELECT COUNT(*) FROM tracks t WHERE t.album_id = a.id)"
        " FROM bandcamp_wishlist w JOIN albums a"
        "   ON a.album_artist = w.band_name COLLATE NOCASE"
        "  AND a.album = w.item_title COLLATE NOCASE"
        " WHERE w.tralbum_type = 'a' AND a.sale_item_id IS NULL LIMIT 1"
    ).fetchone()
    con.close()
    print("\n== collide (model A, a wishlist album named like a local-only album)")
    if row is None:
        print("   no local-only collision in this snapshot; skipped")
        return True
    tralbum_id, artist, title, album_id, before = row
    db = _copy(snapshot, work, "collide_a")
    idx = LibraryIndex(db)
    idx.upsert_many(_stream_tracks(f"bandcamp://{tralbum_id}", artist, title))
    after = len(idx.tracks_for_album(artist, title))
    idx.close()
    con = sqlite3.connect(db)
    planted_rows = con.execute(
        "SELECT COUNT(*) FROM tracks WHERE title LIKE ?", (f"{MARK}%",)
    ).fetchone()[0]
    # Wishlist stream sources now hanging off the user's OWN tracks.
    grafted = con.execute(
        "SELECT COUNT(*) FROM track_sources s JOIN tracks t ON t.id = s.track_id"
        " WHERE t.album_id = ? AND s.uri LIKE ?",
        (album_id, f"bandcamp://{tralbum_id}/%"),
    ).fetchone()[0]
    con.close()
    print(
        f"   owned local-only album (id {album_id}, {before} tracks): after planting"
        f" {N_TRACKS} wishlist tracks it lists {after}; {planted_rows} planted rows"
        f" survive; {grafted} wishlist stream source(s) were grafted onto the"
        f" user's own tracks{' (SILENT MERGE)' if grafted else ''}"
    )
    return True


def section_resolver(snapshot: Path, work: Path) -> bool:
    print("\n== resolver (stubbed network; records what the old resolver asks for)")
    tralbum_id, artist, title, _url = _unowned_wishlist_album(snapshot)
    calls: list[tuple[str, int]] = []

    def refresh(album_url: str, n: int) -> tuple[str, float] | None:
        calls.append((album_url, n))
        return ("https://cdn.example/refreshed.mp3", time.time() + 86400)

    # The CDN answers an expired signed URL with a 4xx (KAMP-382 era: 410).
    expired_cdn = {"value": False}
    check: Callable[[str], int] = lambda _u: 410 if expired_cdn["value"] else 200

    for label, expiry in (("fresh cache", time.time() + 3600), ("expired cache", 0.0)):
        expired_cdn["value"] = expiry == 0.0
        db = _copy(snapshot, work, f"resolver_c_{label[:5]}")
        ids = plant_model_c(db, tralbum_id, artist, title, cached_expiry=expiry)
        idx = LibraryIndex(db)
        t = idx.get_track_by_id(ids[0])
        assert t is not None
        calls.clear()
        uri = resolve_playback_uri(t, idx, refresh, check)
        print(f"   C, {label}: mpv gets {uri!r}; refresh calls {calls}")
        idx.close()

    # The hazard a bare numeric uri carries: if a tralbum_id ever equals an
    # owned sale_item_id, the old resolver refreshes against the OWNED album.
    con = sqlite3.connect(snapshot)
    sid, owned_url = con.execute(
        "SELECT sale_item_id, album_url FROM bandcamp_collection"
        " WHERE album_url <> '' LIMIT 1"
    ).fetchone()
    con.close()
    db = _copy(snapshot, work, "resolver_hazard")
    idx = LibraryIndex(db)
    hazard = _stream_tracks(f"bandcamp://{sid}", artist, f"{title} (hazard)")
    hazard[0].file_path = Path(f"bandcamp://{sid}/99")
    idx.upsert_many(hazard[:1])
    t = idx.get_track_by_path(f"bandcamp://{sid}/99")
    assert t is not None
    expired_cdn["value"] = False
    calls.clear()
    resolve_playback_uri(t, idx, refresh, check)
    idx.close()
    fired = bool(calls) and calls[0][0] == owned_url
    print(
        f"   A, tralbum_id == owned sale_item_id {sid}: refresh asked for {calls}"
        f" -> {'the OWNED album page (hazard confirmed)' if fired else 'not the owned page'}"
    )
    return fired


def _album_rows(db: Path, artist: str, title: str) -> int:
    con = sqlite3.connect(db)
    n = con.execute(
        "SELECT COUNT(*) FROM albums WHERE album_artist = ? COLLATE NOCASE"
        " AND album = ? COLLATE NOCASE",
        (artist, title),
    ).fetchone()[0]
    con.close()
    return int(n)


def _marked_track_ids(db: Path) -> list[int]:
    con = sqlite3.connect(db)
    ids = [
        r[0]
        for r in con.execute(
            "SELECT id FROM tracks WHERE title LIKE ? ORDER BY id", (f"{MARK}%",)
        )
    ]
    con.close()
    return ids


def _buy(
    idx: LibraryIndex, sid: str, tralbum_id: str, artist: str, title: str, url: str
) -> None:
    idx.upsert_collection_item(
        sid,
        mode="remote",
        band_name=artist,
        item_title=title,
        album_url=url,
        tralbum_id=tralbum_id,
        synced_at=time.time(),
        added_at=time.time(),
    )


def promote_before_upsert(db: Path, sid: str, tralbum_id: str) -> int:
    """The proposed step, run by the stream sync before upsert_many for a new
    sale item: move each wishlist track onto the owned uri so the upsert
    updates it in place instead of inserting a twin."""
    con = sqlite3.connect(db)
    con.execute("PRAGMA foreign_keys=ON")
    moved = con.execute(
        "UPDATE track_sources"
        " SET provider = 'bandcamp', provider_item_id = ?,"
        "     uri = 'bandcamp://' || ? || '/' ||"
        "           (SELECT t.track_number FROM tracks t WHERE t.id = track_id),"
        "     stream_url = NULL, stream_url_expires_at = NULL"
        " WHERE provider = 'bandcamp_wishlist' AND provider_item_id = ?",
        (sid, sid, f"a{tralbum_id}"),
    ).rowcount
    con.commit()
    con.close()
    return int(moved)


def section_promote(snapshot: Path, work: Path) -> bool:
    tralbum_id, artist, title, url = _unowned_wishlist_album(snapshot)
    sid = "9" * 10  # a sale_item_id no real collection holds

    def owned() -> list[Track]:
        return _stream_tracks(f"bandcamp://{sid}", artist, title)

    print(f"\n== promote (model C purchase of {artist!r} / {title!r})")

    # Naive: the stream sync upserts the owned uris with no promotion step.
    db = _copy(snapshot, work, "promote_naive")
    wl_ids = plant_model_c(db, tralbum_id, artist, title, time.time() + 3600)
    idx = LibraryIndex(db)
    _buy(idx, sid, tralbum_id, artist, title, url)
    idx.upsert_many(owned())
    idx.upsert_many(owned())  # second sync
    idx.close()
    naive_ids = _marked_track_ids(db)
    forked = len(naive_ids) > len(wl_ids)
    print(
        f"   naive:    wishlist ids {wl_ids} -> tracks now {naive_ids},"
        f" albums {_album_rows(db, artist, title)}"
        f"  [positive control {'fired: FORKED' if forked else 'DID NOT FIRE'}]"
    )

    # Promote-before-upsert. The wishlist rows were materialized 30 days before
    # the purchase, so the album's "date added" shows which date wins.
    db = _copy(snapshot, work, "promote_fixed")
    wl_ids = plant_model_c(db, tralbum_id, artist, title, time.time() + 3600)
    materialized = time.time() - 30 * 86400
    purchased = time.time()
    con = sqlite3.connect(db)
    con.execute(
        "UPDATE tracks SET date_added = ? WHERE id IN (%s)"
        % ",".join("?" * len(wl_ids)),
        (materialized, *wl_ids),
    )
    con.commit()
    con.close()
    idx = LibraryIndex(db)
    pl = idx.create_playlist(f"{MARK} list")
    playlist_id = int(pl["id"])
    con = sqlite3.connect(db)
    con.execute(
        "INSERT INTO playlist_tracks (playlist_id, track_id, position) VALUES (?,?,0)",
        (playlist_id, wl_ids[0]),
    )
    con.commit()
    con.close()
    _buy(idx, sid, tralbum_id, artist, title, url)
    idx.close()
    idx = LibraryIndex(db)
    # KAMP-812 shipped the step: run the real method when this checkout has
    # it, else the prototype (so the probe still measures an older build).
    if hasattr(idx, "promote_wishlist_tracks"):
        moved = idx.promote_wishlist_tracks(sid, tralbum_id, "a", purchased)
    else:
        moved = promote_before_upsert(db, sid, tralbum_id)
    # The real sync order (sync_collection_stream): date correction for the
    # sale item's existing tracks, THEN the page fetch + upsert.
    for _sync in range(2):
        idx.update_remote_track_date_added(sid, purchased)
        idx.upsert_many(owned())
    tracks = [idx.get_track_by_id(i) for i in wl_ids]
    idx.close()
    ids_after = _marked_track_ids(db)
    albums = _album_rows(db, artist, title)
    con = sqlite3.connect(db)
    plays = [
        r[0]
        for r in con.execute(
            "SELECT play_count FROM track_stats WHERE track_id IN (%s) ORDER BY track_id"
            % ",".join("?" * len(wl_ids)),
            wl_ids,
        )
    ]
    in_playlist = con.execute(
        "SELECT COUNT(*) FROM playlist_tracks WHERE playlist_id = ? AND track_id = ?",
        (playlist_id, wl_ids[0]),
    ).fetchone()[0]
    date_added = con.execute(
        "SELECT date_added FROM albums WHERE album_artist = ? COLLATE NOCASE"
        " AND album = ? COLLATE NOCASE",
        (artist, title),
    ).fetchone()
    con.close()
    linked = all(t is not None and t.album_id for t in tracks)
    good = (
        ids_after == wl_ids
        and albums == 1
        and plays == [2] * N_TRACKS
        and in_playlist == 1
        and linked
    )
    album_date = date_added[0] if date_added else None
    which = (
        "purchase date"
        if album_date is not None and abs(album_date - purchased) < 5
        else "MATERIALIZATION date" if album_date is not None else "none"
    )
    print(
        f"   promoted: moved {moved} source(s); ids {wl_ids} -> {ids_after},"
        f" albums {albums}, album_id set {linked}, play_counts {plays},"
        f" playlist entry kept {bool(in_playlist)}, album date_added = {which}"
        f"  [{'PASS' if good else 'FAIL'}]"
    )
    return forked and good


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--snapshot", type=Path, required=True)
    ap.add_argument("--work", type=Path)
    args = ap.parse_args()
    _refuse_live(args.snapshot)
    work = args.work or Path(tempfile.mkdtemp(prefix="kamp804-"))
    _refuse_live(work)
    work.mkdir(parents=True, exist_ok=True)
    print(f"snapshot {args.snapshot}\nwork     {work}")
    controls = [
        section_leaks(args.snapshot, work),
        section_collide(args.snapshot, work),
        section_resolver(args.snapshot, work),
        section_promote(args.snapshot, work),
    ]
    if not all(controls):
        print("\nA positive control did not fire; the probe result is not trustworthy.")
        return 1
    print("\nAll positive controls fired.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
