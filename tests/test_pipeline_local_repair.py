"""KAMP-836: imports repair album tags locally before MusicBrainz.

Every non-Bandcamp import runs KAMP-835's normaliser over the watch item and
writes its patches field by field, before the (unchanged) MusicBrainz step:
on the "every file already has a release MBID" skip, on a conflicting
match, on a matched release, and before a no-release quarantine.

Network: MusicBrainz is stubbed at ``KampMusicBrainzTagger.resolve``
(``tests/mb_stubs.py``, KAMP-874) and artwork at ``_fetch_and_embed_via_extension``; nothing here leaves the
process.
"""

from __future__ import annotations

import dataclasses
import inspect
import logging
import os
import shutil
import time
from pathlib import Path
from typing import Any, Iterator
from unittest.mock import patch

import mutagen.id3 as id3
import pytest

from kamp_core.album_tags import TrackTags
from kamp_core.tag_reader import read_track_tags
from kamp_daemon import pipeline_impl
from kamp_daemon.config import (
    ArtworkConfig,
    Config,
    LibraryConfig,
    MusicBrainzConfig,
    PathsConfig,
)
from kamp_daemon.ext.abc import BaseTagger
from kamp_daemon.ext.types import TrackMetadata
from kamp_daemon.pipeline_impl import run
from kamp_daemon.tagger import ReleaseNotFoundError, TaggingError
from kamp_core import album_evidence
from kamp_daemon.tagger import NoReleaseFoundError
from tests.mb_stubs import raw_release, resolution_for, stub_resolve

TITLES = ("Alpha", "Bravo", "Charlie", "Delta", "Echo")


@pytest.fixture
def config(tmp_path: Path) -> Config:
    cfg = Config(
        paths=PathsConfig(watch_folder=tmp_path / "watch", library=tmp_path / "lib"),
        musicbrainz=MusicBrainzConfig(),
        artwork=ArtworkConfig(min_dimension=1000, max_bytes=5_000_000),
        library=LibraryConfig(
            path_template="{album_artist}/{album}/{track:02d} - {title}.{ext}"
        ),
    )
    assert cfg.paths.watch_folder is not None and cfg.paths.library is not None
    cfg.paths.watch_folder.mkdir(parents=True)
    cfg.paths.library.mkdir(parents=True)
    return cfg


#: Every request a test's import sent to the (blocked) MusicBrainz.
MB_REQUESTS: list[tuple[str, tuple[object, ...]]] = []


@pytest.fixture(autouse=True)
def offline() -> Iterator[list[tuple[str, tuple[object, ...]]]]:
    # The Cover Art Archive is a network call; artwork is not under test. And
    # nothing reaches MusicBrainz: since KAMP-862 an album whose files all
    # carry a release MBID is looked up by it, so a blocked lookup answers
    # as MusicBrainz does for a release it doesn't have (404). The album is
    # then held, which imports it as dropped, as the old "already tagged"
    # skip did. Each request is recorded, so a test can say how many.
    MB_REQUESTS.clear()

    def unknown(fn: object, *args: object, **_k: object) -> None:
        MB_REQUESTS.append((getattr(fn, "__name__", str(fn)), args))
        raise ReleaseNotFoundError("blocked in tests: MusicBrainz is offline")

    with (
        patch.object(pipeline_impl, "_fetch_and_embed_via_extension"),
        patch("kamp_daemon.tagger._mb_call", unknown),
    ):
        yield MB_REQUESTS


def _mp3(
    path: Path,
    *,
    album: str = "",
    album_artist: str = "",
    artist: str = "",
    title: str = "",
    trck: str = "",
    tpos: str = "",
    date: str = "",
    mbid: str = "",
    sale: str = "",
) -> Path:
    """A fake MP3 (root CLAUDE.md) with the given ID3 frames."""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"\xff\xfb" * 64)
    tags = id3.ID3()
    frames: list[Any] = [
        (id3.TALB, album),
        (id3.TPE2, album_artist),
        (id3.TPE1, artist),
        (id3.TIT2, title),
        (id3.TRCK, trck),
        (id3.TPOS, tpos),
        (id3.TDRC, date),
    ]
    for frame, value in frames:
        if value:
            tags.add(frame(encoding=3, text=[value]))
    if mbid:
        tags.add(id3.TXXX(encoding=3, desc="MusicBrainz Album Id", text=[mbid]))
    if sale:
        tags.add(id3.TXXX(encoding=3, desc="KAMP_SALE_ITEM_ID", text=[sale]))
    tags.save(str(path))
    return path


def _damaged_album(item: Path, *, mbid: str = "rel-1", n: int = 5) -> list[Path]:
    """One album: track 3 has no number, track 2 a stray year, 2 blank albums.

    File names are numbered, so the number comes back from the name, the
    total is the file count, 2001 wins the year and "Real Album" the album.
    """
    files = []
    for i in range(1, n + 1):
        files.append(
            _mp3(
                item / f"{i:02d} - {TITLES[i - 1]}.mp3",
                album="" if i in (4, 5) else "Real Album",
                album_artist="The Band",
                artist="The Band",
                title=TITLES[i - 1],
                trck="" if i == 3 else str(i),
                date="1987" if i == 2 else "2001",
                mbid=mbid,
            )
        )
    return files


def _library_tags(config: Config) -> list[TrackTags]:
    assert config.paths.library is not None
    root = config.paths.library
    return sorted(
        (
            read_track_tags(p, p.relative_to(root).as_posix())
            for p in root.rglob("*.mp3")
        ),
        key=lambda t: t.title,
    )


def _assert_repaired(tracks: list[TrackTags], n: int = 5) -> None:
    assert len(tracks) == n
    assert [t.track_number for t in tracks] == list(range(1, n + 1))
    assert {t.track_total for t in tracks} == {n}
    assert {t.date for t in tracks} == {"2001"}
    assert {t.album for t in tracks} == {"Real Album"}


def _release(
    n: int, *, artist: str, album: str, credits: list[str] | None = None
) -> dict[str, Any]:
    """The release ``_enriched`` describes, as a hydrated dict (KAMP-862's
    evidence step needs the release itself, not the tracks it enriches)."""
    return raw_release(
        "rel-mb",
        title=album,
        artist=artist,
        date="2001",
        rg_mbid="rg-mb",
        media=[
            [
                {
                    "title": TITLES[i - 1],
                    "recording": f"rec-{i}",
                    "artist": credits[i - 1] if credits else "",
                }
                for i in range(1, n + 1)
            ]
        ],
    )


def _enriched(n: int, *, artist: str, album: str) -> list[TrackMetadata]:
    return [
        TrackMetadata(
            title=TITLES[i - 1],
            artist=artist,
            album=album,
            album_artist=artist,
            release_date="2001",
            track_number=i,
            mbid=f"rec-{i}",
            release_mbid="rel-mb",
            release_group_mbid="rg-mb",
        )
        for i in range(1, n + 1)
    ]


# ---------------------------------------------------------------- every branch


def test_an_album_whose_files_all_carry_mbids_is_repaired_then_looked_up(
    config: Config,
    caplog: pytest.LogCaptureFixture,
    offline: list[tuple[str, tuple[object, ...]]],
) -> None:
    # KAMP-836 repaired before the is_tagged skip; KAMP-862 removed the
    # skip: the claimed release is looked up by MBID, once, with no search.
    assert config.paths.watch_folder is not None
    item = config.paths.watch_folder / "Real Album"
    _damaged_album(item)
    with caplog.at_level(logging.INFO, logger="kamp_daemon.pipeline_impl"):
        run(item, config)
    assert offline == [("get_release_by_id", ("rel-1",))]
    # The offline stand-in doesn't know rel-1: a hold, imported as repaired.
    assert "Evidence decision: outcome=hold" in caplog.text
    assert "no_match_found" in caplog.text
    # 1 number, 5 totals, 1 year, 2 albums.
    assert "Local repair: 9 change(s) to 5 file(s)" in caplog.text
    _assert_repaired(_library_tags(config))


def test_a_differently_named_match_is_written_and_flagged_after_the_repair(
    config: Config, caplog: pytest.LogCaptureFixture
) -> None:
    # KAMP-862 removed the conflict gate (which kept every tag when track
    # 1's artist or album differed). The same titles under other names score
    # weak, not rejected (KAMP-839), so the release is written and flagged.
    assert config.paths.watch_folder is not None
    item = config.paths.watch_folder / "Real Album"
    _damaged_album(item, mbid="")
    with (
        stub_resolve(release=_release(5, artist="Someone Else", album="Other Album")),
        caplog.at_level(logging.INFO, logger="kamp_daemon.pipeline_impl"),
    ):
        run(item, config)
    assert "Evidence decision: outcome=fix_and_flag" in caplog.text
    assert "low_confidence_match" in caplog.text
    tracks = _library_tags(config)
    assert {t.album for t in tracks} == {"Other Album"}
    assert {t.album_artist for t in tracks} == {"Someone Else"}
    # The repair still landed first: track 3's number and the totals.
    assert [t.track_number for t in tracks] == [1, 2, 3, 4, 5]
    assert {t.track_total for t in tracks} == {5}


def test_no_release_found_holds_the_album_with_local_repairs_applied(
    config: Config,
) -> None:
    # KAMP-862: no release is a hold, not a quarantine. The album is
    # imported with the local repairs (KAMP-836 open question 3) and no
    # MusicBrainz value.
    assert config.paths.watch_folder is not None
    item = config.paths.watch_folder / "Real Album"
    _damaged_album(item, mbid="")
    with stub_resolve(raises=NoReleaseFoundError("no match")):
        run(item, config)
    assert not (config.paths.watch_folder / "errors").exists()
    tracks = _library_tags(config)
    _assert_repaired(tracks)
    assert {t.release_mbid for t in tracks} == {""}


def test_musicbrainz_gets_the_original_hints_and_still_overwrites_a_match(
    config: Config,
) -> None:
    # Guard (passes on main): the MusicBrainz step is unchanged. It is handed
    # the hints read BEFORE the local repair, so its queries are byte-identical
    # to today's (the harness's offline cache keeps working), and a
    # non-conflicting match still overwrites core fields afterwards.
    assert config.paths.watch_folder is not None
    item = config.paths.watch_folder / "Real Album"
    _damaged_album(item, mbid="")
    seen: list[list[TrackMetadata]] = []

    def resolve(_self: Any, tracks: list[TrackMetadata], copy_keys: Any) -> Any:
        # A snapshot at call time: the pipeline repairs the files after.
        seen.append([dataclasses.replace(t) for t in tracks])
        return resolution_for(
            _release(5, artist="The Band", album="Real Album"),
            tracks,
            copy_keys,
            source="recordings",
        )

    with stub_resolve(side_effect=resolve):
        run(item, config)
    hints = sorted(seen[0], key=lambda t: t.title)
    assert [h.album for h in hints] == [
        "Real Album",
        "Real Album",
        "Real Album",
        "",
        "",
    ]
    # KAMP-837: the query fields (artist, title, album) are as dropped; the
    # position comes from the repaired file (track 3's number from its name).
    assert [h.track_number for h in hints] == [1, 2, 3, 4, 5]
    tracks = _library_tags(config)
    assert {t.release_mbid for t in tracks} == {"rel-mb"}
    # The release's own disc (KAMP-837: never forced; here a real
    # one-disc release pairs every file with disc 1 of 1).
    assert {t.disc_number for t in tracks} == {1}


def test_a_patch_written_compilation_flag_survives_the_musicbrainz_overwrite(
    config: Config,
) -> None:
    # Red on main (no TCMP is ever written). Guard 3 of the plan: the
    # normaliser's VA inference sets TCMP, and the MB write leaves it alone.
    #
    # KAMP-866: the files say "Various Artists" and MusicBrainz credits each
    # track. Before, this test's enriched tracks had the shape main produced
    # (track 1's artist as the release artist, "Artist 1" on a VA release),
    # which the gate passed only because it compared the enriched track
    # artist. The gate now reads the release artist (album_artist), which a
    # real lookup can never set apart from the files this way, so the drop is
    # the one shape a VA release passes the gate with.
    assert config.paths.watch_folder is not None
    item = config.paths.watch_folder / "Mix"
    for i in range(1, 4):
        _mp3(
            item / f"{i:02d} - {TITLES[i - 1]}.mp3",
            album="Mix",
            album_artist="Various Artists",
            artist="Various Artists",
            title=TITLES[i - 1],
            trck=f"{i}/3",
            date="2010",
        )
    release = _release(
        3,
        artist="Various Artists",
        album="Mix",
        credits=["Artist 1", "Artist 2", "Artist 3"],
    )
    with stub_resolve(release=release):
        run(item, config)
    tracks = _library_tags(config)
    assert len(tracks) == 3
    assert {t.compilation for t in tracks} == {True}
    assert {t.release_mbid for t in tracks} == {"rel-mb"}  # MB did write
    assert sorted(t.artist for t in tracks) == ["Artist 1", "Artist 2", "Artist 3"]


# ---------------------------------------------------------------- Bandcamp


def test_a_bandcamp_provenance_download_never_reaches_the_normaliser(
    tmp_path: Path, config: Config
) -> None:
    # Guard (on main the spy target doesn't exist). KAMP-523: we own a
    # download's metadata; the provenance branch must stay untouched.
    from kamp_core.library import LibraryIndex

    assert config.paths.watch_folder is not None
    db = tmp_path / "lib.db"
    idx = LibraryIndex(db)
    idx.upsert_collection_item("S1", mode="local", band_name="B", item_title="A")
    item = config.paths.watch_folder / "A"
    _damaged_album(item, mbid="")
    idx.add_pending_ingest(str(item), "S1", "T1")
    idx.close()
    with (
        patch.object(album_evidence, "build_album_evidence") as spy,
        stub_resolve(raises=Exception("offline")),
    ):
        run(item, config, index_path=db)
    spy.assert_not_called()
    assert {t.date for t in _library_tags(config)} == {"1987", "2001"}


def test_a_tag_visible_sale_id_exempts_the_album_from_local_writes(
    config: Config,
) -> None:
    # Guard (passes on main, which writes nothing): a stamped Bandcamp file
    # with no pending_ingest is still Bandcamp-owned (KAMP-835 rule 1).
    assert config.paths.watch_folder is not None
    item = config.paths.watch_folder / "Real Album"
    files = _damaged_album(item)
    tags = id3.ID3(str(files[0]))
    tags.add(id3.TXXX(encoding=3, desc="KAMP_SALE_ITEM_ID", text=["S9"]))
    tags.save(str(files[0]))
    with patch.object(
        pipeline_impl,
        "apply_patches_to_files",
        wraps=pipeline_impl.apply_patches_to_files,
    ) as writes:
        run(item, config)
    writes.assert_not_called()
    assert {t.date for t in _library_tags(config)} == {"1987", "2001"}


# ---------------------------------------------------------------- guards


def test_two_albums_in_one_item_get_no_album_or_year_patches(
    config: Config,
) -> None:
    # Guard 1 of the plan (passes on main, which writes nothing; fails with
    # the date guard removed): a watch item holding two albums must not have
    # every year flattened to the bigger album's.
    assert config.paths.watch_folder is not None
    item = config.paths.watch_folder / "Two Albums"
    for i in range(1, 6):
        _mp3(
            item / f"{i:02d} - A{i}.mp3",
            album="First",
            album_artist="Band",
            artist="Band",
            title=f"A{i}",
            trck=str(i),
            date="2001",
            mbid="rel-a",
        )
    for i in range(1, 4):
        _mp3(
            item / f"{i:02d} - B{i}.mp3",
            album="Second",
            album_artist="Band",
            artist="Band",
            title=f"B{i}",
            trck=str(i),
            date="1995",
            mbid="rel-b",
        )
    run(item, config)
    tracks = _library_tags(config)
    assert len(tracks) == 8
    by_album = {(t.album, t.date) for t in tracks}
    assert by_album == {("First", "2001"), ("Second", "1995")}


def test_a_single_file_drop_gets_no_file_count_total(config: Config) -> None:
    # Guard (passes on main): one dropped "01 ..." file is not a 1-track
    # album; a file-count total of 1 would be invented (review F).
    assert config.paths.watch_folder is not None
    item = config.paths.watch_folder / "Lone"
    _mp3(item / "01 - Alpha.mp3", album="Lone", artist="Band", title="Alpha", mbid="r")
    run(item, config)
    (track,) = _library_tags(config)
    assert track.track_number == 1  # from the file name
    assert track.track_total is None


def test_an_unnumbered_file_never_gets_a_total_without_a_number(
    config: Config,
) -> None:
    # Guard 2 (passes on main): the normaliser proposes a file-count total
    # even where it found no number; the writer has nothing to put it beside.
    assert config.paths.watch_folder is not None
    item = config.paths.watch_folder / "Unnumbered"
    for t in TITLES[:3]:
        _mp3(item / f"{t}.mp3", album="U", artist="Band", title=t, mbid="r")
    run(item, config)
    assert config.paths.library is not None
    moved = list(config.paths.library.rglob("*.mp3"))
    assert len(moved) == 3
    # No TRCK at all: not a number, not a "None/3" or "0/3" placeholder.
    assert not any("TRCK" in id3.ID3(str(p)) for p in moved)


def test_the_test_notify_tagging_injection_quarantines_untouched_files(
    config: Config,
) -> None:
    # Guard: `kamp test-notify --type tagging` must still quarantine the
    # item as dropped, before any repair is written.
    assert config.paths.watch_folder is not None
    item = config.paths.watch_folder / "x__test_tagging_error"
    files = _damaged_album(item, mbid="")
    before = {f.name: f.read_bytes() for f in files}
    run(item, config)
    quarantined = config.paths.watch_folder / "errors" / item.name
    assert {f.name: f.read_bytes() for f in quarantined.glob("*.mp3")} == before


# ---------------------------------------------------------------- KAMP-798/789


def test_unreadable_files_are_never_written_and_the_rest_are_repaired(
    tmp_path: Path, config: Config
) -> None:
    # Red on main for the repaired part. KAMP-798: a 0-byte placeholder and
    # a corrupt MP3 are read_ok=False, so they are never opened for writing.
    from kamp_core.library import LibraryIndex, LibraryScanner

    assert config.paths.watch_folder is not None and config.paths.library is not None
    item = config.paths.watch_folder / "Real Album"
    _damaged_album(item)
    empty = item / "06 - Foxtrot.mp3"
    empty.write_bytes(b"")
    corrupt = item / "07 - Golf.mp3"
    corrupt.write_bytes(b"ID3\x04\x00\x00\xff\xff\xff\xff" + b"\x00" * 64)
    if read_track_tags(corrupt, corrupt.name).read_ok:
        pytest.skip("this mutagen reads the junk header as a blank tag")
    old = {}
    for f in (empty, corrupt):
        st = f.stat()
        os.utime(f, ns=(st.st_atime_ns, st.st_mtime_ns - 1_000_000_000))
        old[f.name] = (f.read_bytes(), f.stat().st_mtime_ns)

    # The unreadable files carry no MBID, so the lookup runs; unreadable
    # files hold the album (KAMP-862), so MusicBrainz writes nothing itself.
    with stub_resolve(release=_release(5, artist="The Band", album="Real Album")):
        run(item, config)

    moved = {p.name: p for p in config.paths.library.rglob("*.mp3")}
    for name, (data, mtime) in old.items():
        target = next(p for n, p in moved.items() if name.split(" - ")[1] in n)
        assert (target.read_bytes(), target.stat().st_mtime_ns) == (data, mtime)
    readable = [t for t in _library_tags(config) if t.read_ok]
    # Unknown files present: no number or total is guessed (KAMP-835), but
    # the album and the year still are.
    assert {t.date for t in readable} == {"2001"}
    assert {t.album for t in readable} == {"Real Album"}

    idx = LibraryIndex(tmp_path / "scan.db")
    try:
        LibraryScanner(idx).scan(config.paths.library)
        albums = {r[0] for r in idx._conn.execute("SELECT album FROM tracks")}
    finally:
        idx.close()
    # The 0-byte placeholder is never indexed as a blank-album ghost; the
    # corrupt file legitimately is (the scanner's parse-error fallback).
    assert "Real Album" in albums


def test_a_file_that_vanishes_before_the_write_is_not_recreated(
    config: Config,
) -> None:
    # Guard (passes on main, which writes nothing). KAMP-789: the repair
    # carries on past the vanished file and never mints a tag-only stub.
    assert config.paths.watch_folder is not None
    item = config.paths.watch_folder / "Real Album"
    files = _damaged_album(item)
    victim = files[1]  # the stray-year track: it has a patch due
    real_read = pipeline_impl.read_album_tags

    def read_then_vanish(directory: Path, audio: list[Path]) -> list[TrackTags]:
        tracks = real_read(directory, audio)
        victim.unlink()
        return tracks

    with patch.object(pipeline_impl, "read_album_tags", read_then_vanish):
        run(item, config)
    assert not victim.exists()
    assert not any(p.name == victim.name for p in config.paths.watch_folder.rglob("*"))
    survivors = [t for t in _library_tags(config) if t.title != "Bravo"]
    assert {t.album for t in survivors} == {"Real Album"}


# ---------------------------------------------------------------- KAMP-759, loop


def test_repairs_show_in_tracks_and_albums_across_a_double_scan(
    tmp_path: Path, config: Config
) -> None:
    # Red on main. KAMP-759: the downgrade showed up on the *second* read of
    # a known file, so the scan runs twice with every mtime bumped between.
    from kamp_core.library import LibraryIndex, LibraryScanner

    assert config.paths.watch_folder is not None and config.paths.library is not None
    item = config.paths.watch_folder / "Real Album"
    _damaged_album(item)
    run(item, config)

    idx = LibraryIndex(tmp_path / "scan.db")
    try:
        scanner = LibraryScanner(idx)

        def state() -> tuple[set[tuple[Any, ...]], set[tuple[Any, ...]]]:
            tracks = {
                tuple(r)
                for r in idx._conn.execute(
                    "SELECT album, album_artist, release_date, track_number"
                    " FROM tracks_with_stats"
                )
            }
            albums = {
                tuple(r)
                for r in idx._conn.execute(
                    "SELECT album, album_artist, release_date FROM albums"
                )
            }
            return tracks, albums

        scanner.scan(config.paths.library)
        first = state()
        for p in config.paths.library.rglob("*.mp3"):
            st = p.stat()
            os.utime(p, ns=(st.st_atime_ns, st.st_mtime_ns + 1_000_000_000))
        scanner.scan(config.paths.library)
        second = state()
    finally:
        idx.close()
    assert first == second
    tracks, albums = second
    assert tracks == {("Real Album", "The Band", "2001", n) for n in range(1, 6)}
    assert albums == {("Real Album", "The Band", "2001")}


def test_a_second_pass_over_the_output_writes_nothing(
    tmp_path: Path, config: Config
) -> None:
    # The loop guard: KAMP-835 is a fixed point and the writer skips
    # satisfied fields, so re-importing Kamp's own output changes no byte.
    assert config.paths.watch_folder is not None and config.paths.library is not None
    item = config.paths.watch_folder / "Real Album"
    _damaged_album(item)
    run(item, config)

    again = config.paths.watch_folder / "Again"
    again.mkdir()
    before: dict[str, tuple[bytes, int]] = {}
    for p in config.paths.library.rglob("*.mp3"):
        shutil.copy2(p, again / p.name)
        before[p.name] = (
            (again / p.name).read_bytes(),
            (again / p.name).stat().st_mtime_ns,
        )
    second_lib = tmp_path / "lib2"
    config.paths.library = second_lib
    reports = []
    real_apply = pipeline_impl.apply_patches_to_files

    def counting(directory: Path, patches: Any) -> Any:
        report = real_apply(directory, patches)
        reports.append(report)
        return report

    with patch.object(pipeline_impl, "apply_patches_to_files", counting):
        run(again, config)
    assert [r.changes for r in reports] in ([], [0])
    after = {
        p.name: (p.read_bytes(), p.stat().st_mtime_ns)
        for p in second_lib.rglob("*.mp3")
    }
    assert after == before


# ---------------------------------------------------------------- extensions


def test_the_extension_api_is_unchanged() -> None:
    # Guard: KAMP-836 must not change what third-party taggers see. KAMP-837
    # appends four defaulted fields (disc, totals, original date) at the end,
    # and KAMP-76 one more (duration), so positional construction of the
    # first eleven is unchanged.
    assert [f.name for f in dataclasses.fields(TrackMetadata)] == [
        "title",
        "artist",
        "album",
        "album_artist",
        "release_date",
        "track_number",
        "mbid",
        "release_mbid",
        "release_group_mbid",
        "genre",
        "label",
        "disc_number",
        "total_discs",
        "total_tracks",
        "original_date",
        "duration",
    ]
    assert BaseTagger.__abstractmethods__ == frozenset({"tag"})
    assert list(inspect.signature(BaseTagger.tag_release).parameters) == [
        "self",
        "tracks",
    ]


def _wait_for(predicate: Any, timeout: float = 15.0) -> None:
    deadline = time.monotonic() + timeout
    while not predicate():
        if time.monotonic() > deadline:
            raise AssertionError("timed out waiting for the watcher")
        time.sleep(0.02)


def test_a_watch_folder_drop_runs_once_and_a_redrop_writes_nothing(
    tmp_path: Path, config: Config, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The watcher path, without a real Observer (FSEvents/inotify timing is
    # flaky across three OSes): the pipeline runs in process where the daemon
    # would spawn it, and every in-place repair write is followed by the
    # watch-root event an observer would deliver. In flight, none of them may
    # schedule a second run; a re-drop of Kamp's own output writes nothing.
    from watchdog.events import DirModifiedEvent

    from kamp_core.library import LibraryIndex, LibraryScanner
    from kamp_daemon import watcher

    assert config.paths.watch_folder is not None and config.paths.library is not None
    watch = config.paths.watch_folder
    monkeypatch.setattr(watcher, "_SETTLE_SECONDS", 0.01)
    handler = watcher._WatchHandler(config)
    completions: list[Path] = []
    handler.on_pipeline_complete = lambda: completions.append(Path())
    scheduled_in_flight: list[int] = []
    reports: list[Any] = []
    real_apply = pipeline_impl.apply_patches_to_files

    def apply_then_event(directory: Path, patches: Any) -> Any:
        report = real_apply(directory, patches)
        reports.append(report)
        handler.on_modified(DirModifiedEvent(str(watch)))
        scheduled_in_flight.append(len(handler._pending))
        return report

    def in_process(path: Path, cfg: Config, **kw: Any) -> None:
        run(path, cfg, _on_directory=kw.get("_on_directory"))

    monkeypatch.setattr(watcher, "run_in_subprocess", in_process)
    monkeypatch.setattr(pipeline_impl, "apply_patches_to_files", apply_then_event)
    try:
        item = watch / "Real Album"
        _damaged_album(item)
        handler._schedule(item)
        _wait_for(lambda: len(completions) == 1 and not handler._in_flight)
        time.sleep(0.2)  # well past the settle time: nothing else may fire
        assert len(completions) == 1 and not handler._pending
        assert scheduled_in_flight == [0]
        assert reports[0].changes == 9

        idx = LibraryIndex(tmp_path / "scan.db")
        try:
            LibraryScanner(idx).scan(config.paths.library)
            first = sorted(
                tuple(r)
                for r in idx._conn.execute(
                    "SELECT album, album_artist, release_date, track_number"
                    " FROM tracks"
                )
            )
            # Re-drop the output into a fresh library: no write, same rows.
            again = watch / "Again"
            again.mkdir()
            copies = {}
            for p in config.paths.library.rglob("*.mp3"):
                shutil.copy2(p, again / p.name)
                copies[p.name] = (again / p.name).read_bytes()
            second_lib = tmp_path / "lib2"
            handler._config = dataclasses.replace(
                config,
                paths=PathsConfig(watch_folder=watch, library=second_lib),
            )
            handler._schedule(again)
            _wait_for(lambda: len(completions) == 2 and not handler._in_flight)
            assert reports[1].changes == 0
            assert {p.name: p.read_bytes() for p in second_lib.rglob("*.mp3")} == copies
        finally:
            idx.close()
        idx2 = LibraryIndex(tmp_path / "scan2.db")
        try:
            LibraryScanner(idx2).scan(second_lib)
            rows = sorted(
                tuple(r)
                for r in idx2._conn.execute(
                    "SELECT album, album_artist, release_date, track_number"
                    " FROM tracks"
                )
            )
        finally:
            idx2.close()
        assert rows == first
        assert first == [("Real Album", "The Band", "2001", n) for n in range(1, 6)]
    finally:
        handler._pipeline_pool.shutdown(wait=True)
