"""KAMP-837: multi-disc albums through the live import pipeline.

MusicBrainz is stubbed one level down, at ``lookup_release_from_tracks``,
so the real builtin tagger, matcher, writer and mover all run. Artwork is
stubbed (the autouse ``offline`` fixture from the KAMP-836 tests also
fails any test that reaches MusicBrainz).
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any, Iterator
from unittest.mock import patch

import mutagen.id3 as id3
import pytest

from kamp_core.album_tags import TrackTags
from kamp_core.tag_reader import read_track_tags
from kamp_daemon.config import Config
from kamp_daemon.ext.builtin.musicbrainz import KampMusicBrainzTagger
from kamp_daemon.ext.types import TrackMetadata
from kamp_daemon.pipeline_impl import run
from kamp_daemon.tagger import ReleaseInfo, TrackInfo
from tests.test_pipeline_local_repair import _mp3, config, offline  # noqa: F401

DISC_TITLES = (("One A", "One B", "One C"), ("Two A", "Two B", "Two C"))


def _release(
    media: tuple[tuple[str, ...], ...] = DISC_TITLES,
    *,
    date: str = "2001-10-22",
    original: str = "1999-04-01",
    artist: str = "Duo Example",
    title: str = "Two Disc Set",
) -> ReleaseInfo:
    tracks = {
        f"{d}-{n}": TrackInfo(
            number=n,
            disc=d,
            title=t,
            recording_mbid=f"rec-{d}-{n}",
            total_tracks=len(titles),
        )
        for d, titles in enumerate(media, start=1)
        for n, t in enumerate(titles, start=1)
    }
    return ReleaseInfo(
        mbid="rel-2cd",
        release_group_mbid="rg-2cd",
        title=title,
        artist=artist,
        album_artist=artist,
        release_date=date,
        tracks=tracks,
        original_date=original,
        total_discs=len(media),
    )


@pytest.fixture
def mb() -> Iterator[Any]:
    with patch(
        "kamp_daemon.tagger.lookup_release_from_tracks", return_value=_release()
    ) as lookup:
        yield lookup


def _two_disc_item(item: Path, *, tpos: bool = True) -> None:
    """Disc 1/ and Disc 2/, each numbered 1..3, file titles not MB's."""
    for d in (1, 2):
        for n in (1, 2, 3):
            _mp3(
                item / f"Disc {d}" / f"{n:02d} - file {d}-{n}.mp3",
                album="Two Disc Set",
                album_artist="Duo Example",
                artist="Duo Example",
                title=f"file {d}-{n}",
                trck=str(n),
                tpos=str(d) if tpos else "",
            )


def _library(config: Config) -> list[TrackTags]:  # noqa: F811
    assert config.paths.library is not None
    root = config.paths.library
    return sorted(
        (
            read_track_tags(p, p.relative_to(root).as_posix())
            for p in root.rglob("*.mp3")
        ),
        key=lambda t: (t.disc_number or 0, t.track_number or 0),
    )


def test_a_two_disc_album_keeps_every_file_and_its_own_disc(
    config: Config, mb: Any  # noqa: F811
) -> None:
    # Red on main: disc 2 took disc 1's titles, so three files rendered to
    # disc 1's library paths and overwrote them; every disc was forced to 1.
    assert config.paths.watch_folder is not None
    item = config.paths.watch_folder / "Two Disc Set"
    _two_disc_item(item)
    run(item, config)
    tracks = _library(config)
    assert len(tracks) == 6
    assert [(t.disc_number, t.disc_total) for t in tracks] == [(1, 2)] * 3 + [
        (2, 2)
    ] * 3
    assert [t.title for t in tracks] == [t for titles in DISC_TITLES for t in titles]
    assert [t.recording_mbid for t in tracks] == [
        f"rec-{d}-{n}" for d in (1, 2) for n in (1, 2, 3)
    ]
    assert {(t.track_total, t.original_date) for t in tracks} == {(3, "1999-04-01")}


def test_disc_folders_without_disc_tags_import_the_same_way(
    config: Config, mb: Any  # noqa: F811
) -> None:
    # Red on main. The local repair takes each disc from its folder, then
    # the matcher places the files by (disc, track).
    assert config.paths.watch_folder is not None
    item = config.paths.watch_folder / "Two Disc Set"
    _two_disc_item(item, tpos=False)
    run(item, config)
    tracks = _library(config)
    assert len(tracks) == 6
    assert [t.disc_number for t in tracks] == [1, 1, 1, 2, 2, 2]
    assert [t.title for t in tracks] == [t for titles in DISC_TITLES for t in titles]


def test_disc_folders_are_repaired_when_musicbrainz_is_skipped(
    config: Config,  # noqa: F811
) -> None:
    # Red on main: every file carries a release MBID, so MusicBrainz is
    # skipped and nothing told the discs apart.
    assert config.paths.watch_folder is not None
    item = config.paths.watch_folder / "Two Disc Set"
    for d in (1, 2):
        for n in (1, 2):
            _mp3(
                item / f"CD{d}" / f"{n:02d} - Song {d}-{n}.mp3",
                album="Two Disc Set",
                artist="Duo Example",
                title=f"Song {d}-{n}",
                trck=str(n),
                mbid="rel-2cd",
            )
    run(item, config)
    tracks = _library(config)
    assert [(t.disc_number, t.disc_total) for t in tracks] == [(1, 2)] * 2 + [
        (2, 2)
    ] * 2


def test_an_applied_musicbrainz_release_sets_the_disc_count_over_the_folders(
    config: Config,  # noqa: F811
) -> None:
    # The user's call: MusicBrainz wins when Kamp is confident, and
    # "confident" is the existing matcher and gate applying the release
    # (no new score). Two folders, a three-medium release: 3 is written.
    # Guard: the writer already let an applied total_discs win.
    assert config.paths.watch_folder is not None
    item = config.paths.watch_folder / "Two Disc Set"
    _two_disc_item(item, tpos=False)
    release = _release(DISC_TITLES + (("Bonus A",),))
    with patch("kamp_daemon.tagger.lookup_release_from_tracks", return_value=release):
        run(item, config)
    tracks = _library(config)
    assert [(t.disc_number, t.disc_total) for t in tracks] == [(1, 3)] * 3 + [
        (2, 3)
    ] * 3


def test_a_release_the_gate_skips_leaves_the_folder_disc_count(
    config: Config,  # noqa: F811
) -> None:
    # The other half: a release the conflict gate refuses is not applied,
    # so the folder count (2) stands, not the release's 3. Guard: the gate
    # is unchanged by KAMP-837.
    assert config.paths.watch_folder is not None
    item = config.paths.watch_folder / "Two Disc Set"
    _two_disc_item(item, tpos=False)
    release = _release(DISC_TITLES + (("Bonus A",),), artist="Someone Else")
    with patch("kamp_daemon.tagger.lookup_release_from_tracks", return_value=release):
        run(item, config)
    tracks = _library(config)
    assert len(tracks) == 6
    assert [(t.disc_number, t.disc_total) for t in tracks] == [(1, 2)] * 3 + [
        (2, 2)
    ] * 3
    assert {t.release_mbid for t in tracks} == {""}  # MB was not applied


def test_disc_marker_titles_import_as_one_album_with_two_discs(
    config: Config,  # noqa: F811
) -> None:
    # The user's call: strip "(Disc N)" from album titles. Red before the
    # rule: the titles stayed apart (no_dominant_value) and no disc was set,
    # so a player showed two albums. All in one folder, MusicBrainz skipped.
    assert config.paths.watch_folder is not None and config.paths.library is not None
    item = config.paths.watch_folder / "Marked"
    for d in (1, 2):
        for n in (1, 2):
            _mp3(
                item / f"{d}-{n:02d} - Song {d}-{n}.mp3",
                album=f"Marked (Disc {d})",
                artist="Duo Example",
                title=f"Song {d}-{n}",
                trck=f"{n}/2",
                mbid="rel-marked",
            )
    run(item, config)
    tracks = _library(config)
    assert {t.album for t in tracks} == {"Marked"}
    assert [(t.disc_number, t.disc_total) for t in tracks] == [(1, 2)] * 2 + [
        (2, 2)
    ] * 2
    assert len({p.parent for p in config.paths.library.rglob("*.mp3")}) == 1


def test_same_named_tracks_on_two_discs_are_both_kept(
    config: Config,  # noqa: F811
) -> None:
    # Red on main: "01 - Intro" on both discs rendered to one library path
    # (the template has no {disc}) and the second move replaced the first.
    assert config.paths.watch_folder is not None
    item = config.paths.watch_folder / "Two Disc Set"
    for d in (1, 2):
        _mp3(
            item / f"CD{d}" / "01 - Intro.mp3",
            album="Two Disc Set",
            artist="Duo Example",
            title="Intro",
            trck="1",
            mbid="rel-2cd",
        )
    run(item, config)
    tracks = _library(config)
    assert [(t.disc_number, t.title) for t in tracks] == [(1, "Intro"), (2, "Intro")]


def test_discs_read_back_into_one_album_across_a_double_scan(
    tmp_path: Path, config: Config, mb: Any  # noqa: F811
) -> None:
    # Red on main (one disc, three files lost). KAMP-759: the second read of
    # a known file is where a downgrade shows, so every mtime is bumped.
    from kamp_core.library import LibraryIndex, LibraryScanner

    assert config.paths.watch_folder is not None and config.paths.library is not None
    item = config.paths.watch_folder / "Two Disc Set"
    _two_disc_item(item)
    run(item, config)
    idx = LibraryIndex(tmp_path / "scan.db")
    try:
        scanner = LibraryScanner(idx)

        def state() -> tuple[list[tuple[Any, ...]], list[tuple[Any, ...]]]:
            tracks = sorted(
                tuple(r)
                for r in idx._conn.execute(
                    "SELECT disc_number, track_number, title FROM tracks"
                )
            )
            albums = sorted(
                tuple(r) for r in idx._conn.execute("SELECT album FROM albums")
            )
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
    assert tracks == [
        (d, n, DISC_TITLES[d - 1][n - 1]) for d in (1, 2) for n in (1, 2, 3)
    ]
    assert albums == [("Two Disc Set",)]


def test_an_unmatched_unnumbered_track_gets_no_zero_track_number(
    config: Config,  # noqa: F811
) -> None:
    # Red on main: an unmatched track was written TRCK "0/3".
    assert config.paths.watch_folder is not None and config.paths.library is not None
    item = config.paths.watch_folder / "Loose"
    for t in ("Morning", "Noon", "Night"):
        _mp3(item / f"{t}.mp3", album="Loose", artist="Band", title=t)
    # Same names as the files, so the conflict gate lets the write through.
    release = _release((("Morning", "Noon", "Night"),), artist="Band", title="Loose")
    with patch("kamp_daemon.tagger.lookup_release_from_tracks", return_value=release):
        run(item, config)
    moved = list(config.paths.library.rglob("*.mp3"))
    assert len(moved) == 3
    assert {str(id3.ID3(str(p))["TXXX:MusicBrainz Album Id"]) for p in moved} == {
        "rel-2cd"
    }
    assert not any("TRCK" in id3.ID3(str(p)) for p in moved)
    assert not any("TPOS" in id3.ID3(str(p)) for p in moved)


def test_a_full_file_date_survives_a_year_only_release_date(
    config: Config,  # noqa: F811
) -> None:
    # Red on main (KAMP-759): MusicBrainz's "2001" replaced "2001-10-22".
    assert config.paths.watch_folder is not None
    item = config.paths.watch_folder / "Two Disc Set"
    _two_disc_item(item)
    for p in item.rglob("*.mp3"):
        tags = id3.ID3(str(p))
        tags.add(id3.TDRC(encoding=3, text=["2001-10-22"]))
        tags.save(str(p))
    release = _release(date="2001")
    with patch("kamp_daemon.tagger.lookup_release_from_tracks", return_value=release):
        run(item, config)
    assert {t.date for t in _library(config)} == {"2001-10-22"}


def test_a_tagger_returning_old_shape_metadata_keeps_the_files_disc(
    config: Config,  # noqa: F811
) -> None:
    # Red on main: TPOS "2/2" became "1". The writer treats the new fields'
    # defaults as unknown. (Community taggers' return values never reach
    # this writer, KAMP-837 review: this pins the builtin/unknown path.)
    assert config.paths.watch_folder is not None
    item = config.paths.watch_folder / "Late Disc"
    for n in (1, 2):
        _mp3(
            item / f"{n:02d} - T{n}.mp3",
            album="Late Disc",
            artist="Band",
            title=f"T{n}",
            trck=f"{n}/2",
            tpos="2/2",
        )
    old_shape = [
        TrackMetadata(f"T{n}", "Band", "Late Disc", "Band", "2001", n, f"r{n}")
        for n in (1, 2)
    ]
    with patch.object(KampMusicBrainzTagger, "tag_release", return_value=old_shape):
        run(item, config)
    tracks = _library(config)
    assert [(t.disc_number, t.disc_total) for t in tracks] == [(2, 2), (2, 2)]
    assert [(t.track_number, t.track_total) for t in tracks] == [(1, 2), (2, 2)]
