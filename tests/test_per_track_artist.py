"""KAMP-866: a track's artist comes only from that track's own credit.

The rule: every pipeline release lookup asks MusicBrainz for credits
(``artist-credits``), and a track takes its own credited artist. A track
with no credit keeps the file's artist, never the release's album artist.
The conflict gate still compares the file with the *release* artist, so
which albums get written is exactly what it was; only what is written
changes.

Every positive test here fails both obvious wrong rules: "write the
release artist on every track" (main) and "write no artist" (keep the
file's). The no-credit test is the one place the second rule is right.

Network: the pipeline tests run the real lookup (``tagger._mb_call``, real
musicbrainzngs) against the loopback tag-compare stand-in, which serves
``artist-credits`` the way MusicBrainz does. musicbrainzngs is pointed at
loopback for every test in this module, so a forgotten stub can never
reach musicbrainz.org; artwork is stubbed out.
"""

from __future__ import annotations

import dataclasses
from pathlib import Path
from typing import Any, Iterator
from unittest.mock import patch

import musicbrainzngs.mbxml as mbxml
import mutagen.id3 as id3
import pytest

from kamp_core import album_evidence as ae
from kamp_core.library import DownloadOverrides, LibraryIndex
from kamp_daemon import pipeline_impl, tagger
from kamp_daemon.config import Config
from kamp_daemon.ext.builtin.musicbrainz import KampMusicBrainzTagger
from kamp_daemon.ext.context import KampGround, PlaybackSnapshot
from kamp_daemon.ext.types import TrackMetadata
from kamp_daemon.pipeline_impl import _mb_tags_conflict, run
from kamp_daemon.tagger import ReleaseInfo
from scripts.harness.tagcompare.reference import musicbrainzngs_at
from scripts.harness.tagcompare.standin import Catalogue, StandInMusicBrainz
from tests.test_pipeline_local_repair import (  # noqa: F401 (fixture)
    _library_tags,
    _mp3,
    config,
)
from tests.test_tag_provenance_pipeline import _scan

#: What a pipeline lookup asks for since KAMP-866 (written out, not read
#: from the product, so a product that drops the include fails here).
WITH_CREDITS = ["artists", "recordings", "release-groups", "labels", "artist-credits"]
#: main's pipeline includes: MusicBrainz then sends no track credit.
WITHOUT_CREDITS = ["artists", "recordings", "release-groups", "labels"]

VA = "Various Artists"
LEAD = "Lead Act"
FEAT = "Lead Act feat. Guest Act"


def _mbid(n: int) -> str:
    return f"00000000-0000-4000-8000-{n:012d}"


def _credit(name: str, n: int, join: str = "") -> dict[str, str]:
    c = {"name": name, "artist_id": _mbid(n), "sort_name": name}
    if join:
        c["joinphrase"] = join
    return c


_FEAT_CREDIT = [_credit(LEAD, 1, " feat. "), _credit("Guest Act", 2)]


def _release(
    n: int, title: str, artist: list[dict[str, str]], tracks: list[dict[str, Any]]
) -> dict[str, Any]:
    return {
        "id": _mbid(n),
        "title": title,
        "artist_credit": artist,
        "date": "2004-05-06",
        "country": "XW",
        "status": "Official",
        "release_group": {
            "id": _mbid(n + 50),
            "primary_type": "Album",
            "first_release_date": "2004",
        },
        "media": [
            {
                "position": 1,
                "format": "CD",
                "tracks": [
                    {"number": str(i), "recording_id": _mbid(n * 100 + i), **t}
                    for i, t in enumerate(tracks, start=1)
                ],
            }
        ],
    }


COMP = _release(
    86610,
    "Per Track Mix",
    [_credit(VA, 9)],
    [
        {"title": "Mix Opener", "artist_credit": [_credit("Xavier Act", 11)]},
        {"title": "Mix Middle", "artist_credit": [_credit("Yolanda Act", 12)]},
        {"title": "Mix Closer", "artist_credit": [_credit("Zed Act", 13)]},
    ],
)
FEAT_TWO = _release(
    86620,
    "Feature On Two",
    [_credit(LEAD, 1)],
    [
        {"title": "Two Opener"},
        {"title": "Two Guest Spot", "artist_credit": _FEAT_CREDIT},
        {"title": "Two Closer"},
    ],
)
FEAT_ONE = _release(
    86630,
    "Feature On One",
    [_credit(LEAD, 1)],
    [
        {"title": "One Guest Spot", "artist_credit": _FEAT_CREDIT},
        {"title": "One Middle"},
        {"title": "One Closer"},
    ],
)
CATALOGUE = Catalogue.of([COMP, FEAT_TWO, FEAT_ONE])


def _titles(rel: dict[str, Any]) -> list[str]:
    return [t["title"] for t in rel["media"][0]["tracks"]]


def _raw(rel: dict[str, Any], inc: list[str] = WITH_CREDITS) -> dict[str, Any]:
    """The release dict musicbrainzngs gives for a lookup with *inc*."""
    body = CATALOGUE.release_xml(rel["id"], inc=inc)
    assert body is not None
    raw: dict[str, Any] = mbxml.parse_message(body)["release"]
    return raw


def _hints(rel: dict[str, Any], artists: list[str]) -> list[TrackMetadata]:
    return [
        TrackMetadata(
            title=title,
            artist=artist,
            album=rel["title"],
            album_artist=artist,
            release_date="",
            track_number=i,
            mbid="",
        )
        for i, (title, artist) in enumerate(zip(_titles(rel), artists), start=1)
    ]


def _tag(hints: list[TrackMetadata], release: ReleaseInfo) -> list[TrackMetadata]:
    ctx = KampGround(playback=PlaybackSnapshot(), library_tracks=[])
    with patch("kamp_daemon.tagger.lookup_release_from_tracks", return_value=release):
        return KampMusicBrainzTagger(ctx).tag_release(hints)


@pytest.fixture(autouse=True)
def loopback_musicbrainz() -> Iterator[StandInMusicBrainz]:
    """The stand-in, with musicbrainzngs pointed at it for every test, and
    no artwork fetch (a network call that is not under test)."""
    with (
        StandInMusicBrainz(CATALOGUE) as upstream,
        musicbrainzngs_at(upstream.port),
        patch.object(pipeline_impl, "_fetch_and_embed_via_extension"),
    ):
        yield upstream


# ---------------------------------------------------------------- the writer


def test_a_compilation_track_takes_its_own_credit() -> None:
    out = _tag(_hints(COMP, [VA] * 3), tagger._parse_release(_raw(COMP)))
    assert [t.artist for t in out] == ["Xavier Act", "Yolanda Act", "Zed Act"]
    # Album-level names stay the release's.
    assert {t.album_artist for t in out} == {VA}
    assert {t.album for t in out} == {"Per Track Mix"}


def test_a_feat_credit_on_track_two_is_kept() -> None:
    out = _tag(_hints(FEAT_TWO, [LEAD] * 3), tagger._parse_release(_raw(FEAT_TWO)))
    assert [t.artist for t in out] == [LEAD, FEAT, LEAD]
    assert {t.album_artist for t in out} == {LEAD}


def test_a_feat_credit_on_track_one_is_kept() -> None:
    out = _tag(_hints(FEAT_ONE, [LEAD] * 3), tagger._parse_release(_raw(FEAT_ONE)))
    assert [t.artist for t in out] == [FEAT, LEAD, LEAD]


def test_a_track_with_no_credit_keeps_the_files_artist_not_the_release_s() -> None:
    # Unknown is not empty: a body without credits (an old cache, a lookup
    # without the include) never falls back to the album artist.
    release = tagger._parse_release(_raw(FEAT_TWO, WITHOUT_CREDITS))
    assert {t.artist for t in release.tracks.values()} == {""}
    out = _tag(_hints(FEAT_TWO, ["File Act One", "File Act Two", ""]), release)
    assert [t.artist for t in out] == ["File Act One", "File Act Two", ""]
    assert {t.album_artist for t in out} == {LEAD}


def test_an_unmatched_track_keeps_the_files_artist() -> None:
    hints = _hints(FEAT_ONE, [LEAD] * 3)
    hints[2] = dataclasses.replace(hints[2], track_number=9, artist="Stray Act")
    out = _tag(hints, tagger._parse_release(_raw(FEAT_ONE)))
    assert [t.artist for t in out] == [FEAT, LEAD, "Stray Act"]


# ------------------------------------------------------ the evidence model


@pytest.mark.parametrize(
    ("rel", "artists"),
    [
        (COMP, ["Xavier Act", "Yolanda Act", "Zed Act"]),
        (FEAT_TWO, [LEAD, FEAT, LEAD]),
        (FEAT_ONE, [FEAT, LEAD, LEAD]),
    ],
)
def test_the_evidence_proposes_each_track_s_credit(
    rel: dict[str, Any], artists: list[str]
) -> None:
    values = ae.release_values(_raw(rel))
    assert [t.artist for t in values.media[0].tracks] == artists


def test_the_evidence_proposes_no_artist_without_a_credit() -> None:
    values = ae.release_values(_raw(FEAT_TWO, WITHOUT_CREDITS))
    assert [t.artist for t in values.media[0].tracks] == ["", "", ""]
    assert values.album_artist == LEAD
    track = values.media[0].tracks[0]
    # _track_values drops "", so no artist is proposed for the track at all.
    assert "artist" not in ae._track_values(values, track)
    assert ae._track_values(values, track)["album_artist"] == LEAD


# ---------------------------------------------------------------- the gate


def _main_gate(hints: list[TrackMetadata], release: ReleaseInfo) -> bool:
    """main's gate decision, frozen: track 1's file artist and album against
    the release artist and title (main's enriched artist *was* the release
    artist on every track)."""
    if not hints:
        return False
    first = hints[0]

    def differ(a: str, b: str) -> bool:
        return bool(a and b and a.strip().lower() != b.strip().lower())

    return differ(first.artist, release.artist) or differ(first.album, release.title)


GATE_CASES = {
    # main writes it: a credit on track 1 must not newly gate the release.
    "feat on track 1": (FEAT_ONE, [LEAD] * 3, False),
    "feat on track 2": (FEAT_TWO, [LEAD] * 3, False),
    "compilation, files say VA": (COMP, [VA] * 3, False),
    # Gated on main and here: writing these credits is KAMP-862's.
    "compilation, real artists": (COMP, ["Xavier Act", "Yy", "Zed Act"], True),
}


@pytest.mark.parametrize("name", sorted(GATE_CASES))
def test_the_gate_decides_exactly_as_main(name: str) -> None:
    rel, artists, conflict = GATE_CASES[name]
    hints = _hints(rel, artists)
    release = tagger._parse_release(_raw(rel))
    assert _main_gate(hints, release) is conflict
    assert _mb_tags_conflict(hints, _tag(hints, release)) is conflict


# ---------------------------------------------------- through the pipeline


def _drop(config: Config, rel: dict[str, Any], artists: list[str]) -> Path:
    assert config.paths.watch_folder is not None
    item = config.paths.watch_folder / rel["title"]
    album_artist = VA if rel is COMP else LEAD
    for i, (title, artist) in enumerate(zip(_titles(rel), artists), start=1):
        _mp3(
            item / f"{i:02d} - {title}.mp3",
            album=rel["title"],
            album_artist=album_artist,
            artist=artist,
            title=title,
            trck=str(i),
            date="2004",
        )
    return item


@pytest.fixture
def db(tmp_path: Path) -> Path:
    path = tmp_path / "lib.db"
    LibraryIndex(path).close()
    return path


def _by_title(config: Config) -> dict[str, Any]:
    return {t.title: t for t in _library_tags(config)}


def test_a_feat_credit_on_track_one_reaches_the_file(
    config: Config, loopback_musicbrainz: StandInMusicBrainz
) -> None:
    run(_drop(config, FEAT_ONE, [LEAD] * 3), config)
    tracks = _by_title(config)
    assert [tracks[t].artist for t in _titles(FEAT_ONE)] == [FEAT, LEAD, LEAD]
    # The release was written (the gate passed), titles and MBIDs included.
    assert {t.release_mbid for t in tracks.values()} == {FEAT_ONE["id"]}
    assert {t.recording_mbid for t in tracks.values()} == {
        _mbid(86630 * 100 + i) for i in (1, 2, 3)
    }
    assert {t.album_artist for t in tracks.values()} == {LEAD}
    # The lookup asked for credits; that is what made them arrive.
    lookups = [p for p in loopback_musicbrainz.requests if "/ws/2/release/" in p]
    assert lookups and all("artist-credits" in p for p in lookups)


def test_a_compilation_whose_files_say_various_artists_gets_each_credit(
    config: Config,
) -> None:
    run(_drop(config, COMP, [VA] * 3), config)
    tracks = _by_title(config)
    assert [tracks[t].artist for t in _titles(COMP)] == [
        "Xavier Act",
        "Yolanda Act",
        "Zed Act",
    ]
    assert {t.album_artist for t in tracks.values()} == {VA}
    assert {t.album for t in tracks.values()} == {"Per Track Mix"}


def test_a_compilation_with_real_artists_stays_untouched(config: Config) -> None:
    # Gated on main and here; the gate's removal is KAMP-862's.
    run(_drop(config, COMP, ["Xavier Act", "Yy", "Zed Act"]), config)
    tracks = _by_title(config)
    assert [tracks[t].artist for t in _titles(COMP)] == ["Xavier Act", "Yy", "Zed Act"]
    assert {t.release_mbid for t in tracks.values()} == {""}


def test_artist_is_noted_mb_only_where_a_credit_changed_it(
    config: Config, db: Path
) -> None:
    # Against a real index (kamp_core/CLAUDE.md: a mock index hides this).
    # Track 1's credit differs from the file: MusicBrainz changed it. Tracks
    # 2 and 3's credit equals the file: the value is the file's, import.
    run(_drop(config, FEAT_ONE, [LEAD] * 3), config, index_path=db)
    sources = _scan(config, db)
    assert sources["One Guest Spot"]["artist"] == "mb"
    assert sources["One Middle"]["artist"] == "import"
    assert sources["One Closer"]["artist"] == "import"
    # The title note is unchanged (KAMP-862 derives it from the values).
    assert {s["title"] for s in sources.values()} == {"mb"}


def test_a_bandcamp_download_keeps_its_artists_byte_for_byte(
    config: Config, db: Path
) -> None:
    # KAMP-523: a provenance drop never takes MusicBrainz's names, even
    # when its credits differ from the files.
    idx = LibraryIndex(db)
    idx.upsert_collection_item("S1", mode="local", band_name=LEAD, item_title="B")
    assert config.paths.watch_folder is not None
    item = config.paths.watch_folder / "Bought"
    for i, artist in enumerate(["Bc One", "Bc Two"], start=1):
        _mp3(
            item / f"0{i} - Bought {i}.mp3",
            album="B",
            album_artist=LEAD,
            artist=artist,
            title=f"Bought {i}",
            trck=str(i),
        )
    before = {p.name: id3.ID3(str(p))["TPE1"].text for p in item.glob("*.mp3")}
    idx.add_pending_ingest(str(item), "S1", "T1")
    idx.close()
    credited = [
        TrackMetadata(
            title=f"Bought {i}",
            artist=f"Credited {i}",
            album="B",
            album_artist=LEAD,
            release_date="",
            track_number=i,
            mbid=f"rec-{i}",
            release_mbid="rel-mb",
        )
        for i in (1, 2)
    ]
    pending: list[tuple[Any, str, str]] = []
    real_add = LibraryIndex.add_pending_tag_sources

    def spy(self: LibraryIndex, entries: Any) -> int:
        rows = list(entries)
        pending.extend(rows)
        return real_add(self, rows)

    with (
        patch.object(KampMusicBrainzTagger, "tag_release", return_value=credited),
        patch.object(
            LibraryIndex,
            "download_overrides_for_sale_item",
            return_value=DownloadOverrides(album_artist=LEAD, album="B", titles={}),
        ),
        patch.object(LibraryIndex, "add_pending_tag_sources", spy),
    ):
        run(item, config, index_path=db)
    assert config.paths.library is not None
    after = {
        p.name: id3.ID3(str(p))["TPE1"].text
        for p in config.paths.library.rglob("*.mp3")
    }
    assert after == before
    assert pending, "the drop left no pending rows at all: the spy saw nothing"
    assert "artist" not in {field for _, field, _ in pending}


# ------------------------------------------------------------ user fields


def _set_user_artist(db: Path, title: str, artist: str) -> None:
    idx = LibraryIndex(db)
    try:
        tid = idx._conn.execute(
            "SELECT id FROM tracks WHERE title = ?", (title,)
        ).fetchone()[0]
        idx._conn.execute("UPDATE tracks SET artist = ? WHERE id = ?", (artist, tid))
        idx._record_tag_sources({tid: {"artist": "user"}})
        idx._conn.commit()
    finally:
        idx.close()


def _artist(db: Path, title: str) -> tuple[str, str]:
    idx = LibraryIndex(db)
    try:
        row = idx._conn.execute(
            "SELECT id, artist FROM tracks WHERE title = ?", (title,)
        ).fetchone()
        return str(row["artist"]), idx.tag_sources(row["id"])["artist"]
    finally:
        idx.close()


def test_importing_another_album_never_touches_a_user_artist(
    config: Config, db: Path
) -> None:
    run(_drop(config, FEAT_TWO, [LEAD] * 3), config, index_path=db)
    _scan(config, db)
    _set_user_artist(db, "Two Opener", "My Own Name")
    run(_drop(config, FEAT_ONE, [LEAD] * 3), config, index_path=db)
    _scan(config, db)
    assert _artist(db, "Two Opener") == ("My Own Name", "user")
    # The import itself was written: its credit reached its own track.
    assert _artist(db, "One Guest Spot") == (FEAT, "mb")


@pytest.mark.xfail(
    strict=True, reason="KAMP-862: overlay user fields on a same-song replacement"
)
def test_a_same_song_reimport_keeps_a_user_artist(config: Config, db: Path) -> None:
    # Pre-existing for every MusicBrainz field (the album case is pinned in
    # test_tag_provenance_pipeline): the mover replaces the library file
    # with the same song, and the import's pending mb row wins over user.
    # Strict: the day KAMP-862 fixes it, this passes and the marker must go.
    run(_drop(config, FEAT_ONE, [LEAD] * 3), config, index_path=db)
    _scan(config, db)
    _set_user_artist(db, "One Guest Spot", "My Own Name")
    run(_drop(config, FEAT_ONE, [LEAD] * 3), config, index_path=db)
    _scan(config, db)
    assert _artist(db, "One Guest Spot") == ("My Own Name", "user")
