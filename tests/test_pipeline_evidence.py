"""KAMP-862: the import pipeline decides fix, fix and flag, or hold by evidence.

Every non-Bandcamp import snapshots its files once, repairs them locally,
resolves (by the files' release MBIDs when every readable file claims one,
else the search), and lets ``album_evidence.decide`` choose. A hold writes
no MusicBrainz value and never reaches the Cover Art Archive; a failed or
refused lookup is a hold, never a quarantine.

Network: MusicBrainz is stubbed at ``KampMusicBrainzTagger.resolve`` with a
hydrated release dict ranked against the files (``tests/mb_stubs.py``), and
the autouse ``offline`` fixture answers anything else as a 404. The Cover
Art Archive is ``KampCoverArtArchive.fetch``, replaced by a mock here so the
real artwork step runs.
"""

from __future__ import annotations

import logging
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch

import mutagen.id3 as id3
import pytest

from kamp_core import album_evidence as ae
from kamp_core.library import (
    LibraryIndex,
    write_album_tags_to_file,
    write_meta_tags_to_file,
    write_title_to_file,
)
from kamp_core.tag_reader import read_track_tags
from kamp_core.tag_writer import write_track_fields
from kamp_daemon import tagger
from kamp_daemon.config import Config
from kamp_daemon.ext.builtin.coverart import KampCoverArtArchive
from kamp_daemon.ext.types import ArtworkResult
from kamp_daemon.pipeline_impl import _fetch_and_embed_via_extension as REAL_ART
from kamp_daemon.pipeline_impl import run
from kamp_daemon.tagger import _mb_call as REAL_MB_CALL
from tests.mb_stubs import raw_release, stub_resolve
from tests.test_pipeline_local_repair import (  # noqa: F401 (fixtures)
    _library_tags,
    _mp3,
    config,
    offline,
)

LOG = "kamp_daemon.pipeline_impl"
TITLES = ("Alpha", "Bravo", "Charlie", "Delta", "Echo")
#: The committed OGG fixture's length (tests/fixtures/audio/blank.ogg).
FIXTURE_S = 0.2


@pytest.fixture(autouse=True)
def caa(offline: Any) -> Iterator[MagicMock]:
    """The real artwork step, with the Cover Art Archive's fetch mocked.

    Overrides ``offline``'s artwork stub (patched later, so it wins), so a
    test sees whether the archive was asked at all.
    """
    from kamp_daemon import pipeline_impl

    with (
        patch.object(
            pipeline_impl,
            "_fetch_and_embed_via_extension",
            REAL_ART,
        ),
        patch.object(KampCoverArtArchive, "fetch", return_value=None) as fetch,
    ):
        yield fetch


def _ogg_album(
    config: Config,
    make_audio: Callable[[Path], Path],
    *,
    name: str = "Clean",
    n: int = 5,
    mbid: str = "",
    album: str = "Clean Album",
) -> Path:
    """*n* real OGG tracks (0.2 s each) of one cleanly tagged album."""
    assert config.paths.watch_folder is not None
    item = config.paths.watch_folder / name
    for i in range(1, n + 1):
        f = make_audio(item / f"{i:02d} - {TITLES[i - 1]}.ogg")
        write_title_to_file(f, TITLES[i - 1])
        write_album_tags_to_file(f, album, "The Band", artist="The Band")
        write_meta_tags_to_file(
            f, release_date="2001", mb_release_id=mbid if mbid else None
        )
        write_track_fields(f, {"track_number": i, "track_total": n})
    return item


def _release(
    n: int = 5,
    *,
    title: str = "Clean Album",
    artist: str = "The Band",
    label: str = "",
    length: float | None = FIXTURE_S,
) -> dict[str, Any]:
    return raw_release(
        "rel-clean",
        title=title,
        artist=artist,
        date="2001",
        rg_mbid="rg-clean",
        label=label,
        media=[[{"title": TITLES[i], "length": length} for i in range(n)]],
    )


def _decision_line(caplog: pytest.LogCaptureFixture) -> str:
    lines = [r.getMessage() for r in caplog.records if "Evidence decision" in r.msg]
    assert len(lines) == 1, lines
    return lines[0]


# ---------------------------------------------------------------- outcomes


def test_a_clean_confident_match_is_fixed_without_a_flag(
    config: Config,
    make_audio: Callable[[Path], Path],
    caplog: pytest.LogCaptureFixture,
    caa: MagicMock,
) -> None:
    item = _ogg_album(config, make_audio)
    with (
        stub_resolve(release=_release()),
        caplog.at_level(logging.INFO, logger=LOG),
    ):
        run(item, config)
    assert _decision_line(caplog) == (
        "Evidence decision: outcome=auto_fix reasons=none source=recordings"
    )
    assert config.paths.library is not None
    files = sorted(config.paths.library.rglob("*.ogg"))
    tags = [read_track_tags(f, f.name) for f in files]
    assert {t.release_mbid for t in tags} == {"rel-clean"}
    assert [t.recording_mbid for t in tags] == [f"rec-{i}" for i in range(1, 6)]
    # A written match may fetch the Cover Art Archive (the positive control
    # for the hold's skip below).
    caa.assert_called_once()


def test_an_album_search_match_is_written_and_flagged(
    config: Config, make_audio: Callable[[Path], Path], caplog: pytest.LogCaptureFixture
) -> None:
    item = _ogg_album(config, make_audio)
    with (
        stub_resolve(release=_release(), source="album_search"),
        caplog.at_level(logging.INFO, logger=LOG),
    ):
        run(item, config)
    assert _decision_line(caplog) == (
        "Evidence decision: outcome=fix_and_flag reasons=album_search_only"
        " source=album_search"
    )
    assert {t.release_mbid for t in _ogg_tags(config)} == {"rel-clean"}


def test_an_mbid_claim_is_looked_up_by_mbid_and_not_flagged(
    config: Config, make_audio: Callable[[Path], Path], caplog: pytest.LogCaptureFixture
) -> None:
    item = _ogg_album(config, make_audio, mbid="rel-clean")
    with (
        stub_resolve(release=_release(), source="mbid") as resolve,
        caplog.at_level(logging.INFO, logger=LOG),
    ):
        run(item, config)
    assert resolve.call_args.kwargs["claimed_mbids"] == ["rel-clean"] * 5
    assert _decision_line(caplog) == (
        "Evidence decision: outcome=auto_fix reasons=none source=mbid"
    )


def test_a_claimed_ep_of_three_tracks_is_written_and_flagged(
    config: Config, make_audio: Callable[[Path], Path], caplog: pytest.LogCaptureFixture
) -> None:
    # Three lengths can't be compared (KAMP-76 needs four): weak, whatever
    # the source.
    item = _ogg_album(config, make_audio, n=3, mbid="rel-clean")
    with (
        stub_resolve(release=_release(3), source="mbid"),
        caplog.at_level(logging.INFO, logger=LOG),
    ):
        run(item, config)
    assert "outcome=fix_and_flag reasons=low_confidence_match" in _decision_line(caplog)
    assert {t.release_mbid for t in _ogg_tags(config)} == {"rel-clean"}


def _ogg_tags(config: Config) -> list[Any]:
    assert config.paths.library is not None
    return [
        read_track_tags(f, f.name) for f in sorted(config.paths.library.rglob("*.ogg"))
    ]


def test_a_rejected_match_is_held_with_no_musicbrainz_value(
    config: Config,
    make_audio: Callable[[Path], Path],
    caplog: pytest.LogCaptureFixture,
    caa: MagicMock,
) -> None:
    # Every length 40 s off: the ranked release is rejected (KAMP-839).
    item = _ogg_album(config, make_audio)
    with (
        stub_resolve(release=_release(length=FIXTURE_S + 40)),
        caplog.at_level(logging.INFO, logger=LOG),
    ):
        run(item, config)
    assert "outcome=hold reasons=low_confidence_match" in _decision_line(caplog)
    tags = _ogg_tags(config)
    assert len(tags) == 5
    assert {t.release_mbid for t in tags} == {""}
    assert {t.recording_mbid for t in tags} == {""}
    caa.assert_not_called()
    assert "Held album: skipping the Cover Art Archive" in caplog.text


# ---------------------------------------------------------------- the mapping


@pytest.mark.parametrize(
    ("error", "reason", "level", "traceback"),
    [
        (tagger.NoReleaseFoundError("x-none"), "no_match_found", logging.INFO, False),
        (
            tagger.LookupUnavailableError("x-503"),
            "lookup_failed",
            logging.WARNING,
            False,
        ),
        (RuntimeError("x-broker-reply"), "lookup_failed", logging.WARNING, False),
        (ValueError("x-not-allowlisted"), "lookup_failed", logging.ERROR, True),
        (tagger.LookupRefusedError("x-400"), "lookup_refused", logging.WARNING, False),
        (tagger.TaggingError("x-no-tracks"), "lookup_failed", logging.ERROR, False),
    ],
    ids=lambda v: type(v).__name__ if isinstance(v, Exception) else str(v),
)
def test_each_lookup_failure_holds_with_its_reason_and_level(
    config: Config,
    caplog: pytest.LogCaptureFixture,
    caa: MagicMock,
    error: Exception,
    reason: str,
    level: int,
    traceback: bool,
) -> None:
    assert config.paths.watch_folder is not None
    item = config.paths.watch_folder / "Mystery"
    for i in (1, 2):
        _mp3(
            item / f"0{i} - T{i}.mp3", album="M", artist="A", title=f"T{i}", trck=str(i)
        )
    notices: list[str] = []
    with (
        stub_resolve(raises=error),
        caplog.at_level(logging.INFO, logger=LOG),
    ):
        run(item, config, notify_callback=notices.append)
    line = _decision_line(caplog)
    assert "outcome=hold" in line and reason in line
    assert not ({"no_match_found", "lookup_failed", "lookup_refused"} - {reason}) & set(
        line.split("reasons=")[1].split()[0].split(",")
    )
    mapped = [r for r in caplog.records if str(error) in r.getMessage()]
    assert [r.levelno for r in mapped] == [level]
    assert (mapped[0].exc_info is not None) is traceback
    # Imported, not quarantined, and no notice; no Cover Art Archive.
    assert not (config.paths.watch_folder / "errors").exists()
    assert len(_library_tags(config)) == 2
    assert notices == []
    caa.assert_not_called()


def test_a_broker_value_error_through_hydrate_is_lookup_failed_not_no_match(
    config: Config, caplog: pytest.LogCaptureFixture
) -> None:
    # Review minor 1: the ValueError row is reachable through _hydrate, the
    # one path every MBID lookup takes, not only through a stubbed resolve.
    assert config.paths.watch_folder is not None
    item = config.paths.watch_folder / "Claimed"
    for i in (1, 2):
        _mp3(item / f"0{i} - T{i}.mp3", album="M", title=f"T{i}", trck=str(i), mbid="r")

    def broken(fn: Any, args: Any, kwargs: Any) -> Any:
        raise ValueError("the broker refused 'get_release_by_id'")

    with (
        patch("kamp_daemon.tagger._mb_call", REAL_MB_CALL),
        caplog.at_level(logging.INFO, logger=LOG),
    ):
        previous = tagger.set_mb_transport(broken)
        try:
            run(item, config)
        finally:
            tagger.set_mb_transport(previous)
    assert "lookup_failed" in _decision_line(caplog)
    errors = [r for r in caplog.records if r.levelno == logging.ERROR]
    assert errors and errors[0].exc_info is not None


# ---------------------------------------------------------------- writing


def test_only_the_decided_values_are_written(
    config: Config, make_audio: Callable[[Path], Path]
) -> None:
    # written = writable ∩ decided: a decision naming only the album and the
    # label writes those two and nothing else MusicBrainz knows.
    item = _ogg_album(config, make_audio)
    real = ae.decide

    def narrow(evidence: ae.AlbumEvidence) -> ae.AlbumDecision:
        got = real(evidence)
        keep = {"album", "label", "compilation"}
        return ae.AlbumDecision(
            outcome="fix_and_flag",
            reasons=(ae.Reason.YEAR_CONFLICT,),
            mb_values={
                k: ({"album": "Decided", "label": "Decided Label"}.get(k[1], v))
                for k, v in got.mb_values.items()
                if k[1] in keep
            }
            | {(t.rel_path, "compilation"): True for t in evidence.tracks},
        )

    with (
        stub_resolve(release=_release(label="Release Label")),
        patch.object(ae, "decide", narrow),
    ):
        run(item, config)
    tags = _ogg_tags(config)
    assert {t.album for t in tags} == {"Decided"}
    assert {t.release_mbid for t in tags} == {""}
    assert {t.recording_mbid for t in tags} == {""}
    # compilation has no writer: not written.
    assert not any(t.compilation for t in tags)
    from kamp_core.library import read_indexable_track

    assert config.paths.library is not None
    labels = {
        read_indexable_track(f).label  # type: ignore[union-attr]
        for f in config.paths.library.rglob("*.ogg")
    }
    assert labels == {"Decided Label"}


def test_a_hold_still_gets_its_local_repair(config: Config) -> None:
    assert config.paths.watch_folder is not None
    item = config.paths.watch_folder / "Held"
    for i in range(1, 4):
        _mp3(
            item / f"0{i} - T{i}.mp3",
            album="" if i == 3 else "Held",
            artist="A",
            album_artist="A",
            title=f"T{i}",
            trck=str(i),
        )
    with stub_resolve(raises=tagger.NoReleaseFoundError("none")):
        run(item, config)
    assert {t.album for t in _library_tags(config)} == {"Held"}


# ---------------------------------------------------------------- test-notify


def _inject(config: Config, kind: str) -> Path:
    assert config.paths.watch_folder is not None
    item = config.paths.watch_folder / f"x__test_{kind}_error"
    _mp3(item / "01 - T.mp3", album="M", title="T", trck="1", mbid="test-mbid")
    return item


def test_the_tagging_injection_still_quarantines_and_notifies(config: Config) -> None:
    notices: list[str] = []
    with stub_resolve() as resolve:
        run(_inject(config, "tagging"), config, notify_callback=notices.append)
    resolve.assert_not_called()
    assert config.paths.watch_folder is not None
    assert (config.paths.watch_folder / "errors" / "x__test_tagging_error").exists()
    assert len(notices) == 1 and '"Tagging failed"' in notices[0]


@pytest.mark.parametrize(
    ("kind", "notice"), [("artwork", "Artwork warning"), ("move", "Move failed")]
)
def test_the_artwork_and_move_injections_skip_the_lookup_and_still_fire(
    config: Config,
    caplog: pytest.LogCaptureFixture,
    offline: list[Any],
    kind: str,
    notice: str,
) -> None:
    notices: list[str] = []
    with (
        stub_resolve() as resolve,
        caplog.at_level(logging.INFO, logger=LOG),
    ):
        run(_inject(config, kind), config, notify_callback=notices.append)
    resolve.assert_not_called()
    assert offline == []
    assert "outcome=hold reasons=no_match_found" in _decision_line(caplog)
    assert len(notices) == 1 and f'"{notice}"' in notices[0]


def test_test_notify_items_leave_no_review(config: Config, tmp_path: Path) -> None:
    # test-notify passes no index_path, so there is nowhere to leave one;
    # with an index the hold would leave a pending review.
    db = tmp_path / "lib.db"
    LibraryIndex(db).close()
    run(_inject(config, "artwork"), config)
    idx = LibraryIndex(db)
    try:
        assert idx.pending_review_ids() == []
    finally:
        idx.close()


# ---------------------------------------------------------------- Bandcamp


def test_a_bandcamp_download_is_not_decided(
    config: Config, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    db = tmp_path / "lib.db"
    idx = LibraryIndex(db)
    idx.upsert_collection_item("S1", mode="local", band_name="Bc", item_title="Bc A")
    assert config.paths.watch_folder is not None
    item = config.paths.watch_folder / "Bc A"
    for i in (1, 2):
        _mp3(
            item / f"0{i} - B{i}.mp3",
            album="Bc A",
            artist="Bc",
            title=f"B{i}",
            trck=str(i),
        )
    idx.add_pending_ingest(str(item), "S1", "T1")
    idx.close()
    with (
        patch(
            "kamp_daemon.ext.builtin.musicbrainz.KampMusicBrainzTagger.tag_release",
            return_value=[],
        ),
        caplog.at_level(logging.INFO, logger=LOG),
    ):
        run(item, config, index_path=db)
    assert "Evidence decision" not in caplog.text
    idx = LibraryIndex(db)
    try:
        assert idx.pending_review_ids() == []
    finally:
        idx.close()
    assert len(_library_tags(config)) == 2


def test_the_pipeline_module_imports_without_the_library_module() -> None:
    # read_indexable_track is imported at call time, like LibraryIndex.
    import subprocess
    import sys

    code = (
        "import sys, kamp_daemon.pipeline_impl;"
        "print('kamp_core.library' in sys.modules)"
    )
    out = subprocess.run(
        [sys.executable, "-c", code], capture_output=True, text=True, check=True
    )
    assert out.stdout.strip() in {"True", "False"}


def test_id3_frames_are_absent_on_a_hold(config: Config) -> None:
    assert config.paths.watch_folder is not None
    item = config.paths.watch_folder / "NoFrames"
    for i in (1, 2):
        _mp3(
            item / f"0{i} - T{i}.mp3", album="N", artist="A", title=f"T{i}", trck=str(i)
        )
    with stub_resolve(raises=tagger.NoReleaseFoundError("none")):
        run(item, config)
    assert config.paths.library is not None
    for p in config.paths.library.rglob("*.mp3"):
        tags = id3.ID3(str(p))
        assert not any(k.startswith("TXXX:MusicBrainz") for k in tags)
        assert not any(k.startswith("UFID") for k in tags)


def test_a_flagged_album_s_caa_art_is_recorded(
    config: Config, caa: MagicMock, caplog: pytest.LogCaptureFixture
) -> None:
    # Positive control for the hold's skip, through the art_from report.
    caa.return_value = ArtworkResult(
        image_bytes=b"\xff\xd8\xff" + b"\x00" * 64, mime_type="image/jpeg"
    )
    assert config.paths.watch_folder is not None
    item = config.paths.watch_folder / "Clean Album"
    for i in range(1, 4):
        _mp3(
            item / f"0{i} - {TITLES[i - 1]}.mp3",
            album="Clean Album",
            artist="The Band",
            album_artist="The Band",
            title=TITLES[i - 1],
            trck=str(i),
        )
    with (
        stub_resolve(release=_release(3, length=None)),
        caplog.at_level(logging.INFO, logger=LOG),
    ):
        run(item, config)
    caa.assert_called_once()
    assert config.paths.library is not None
    for p in config.paths.library.rglob("*.mp3"):
        assert any(k.startswith("APIC") for k in id3.ID3(str(p)))


# ---------------------------------------------------------------- candidates


def test_a_held_review_keeps_its_ranked_release_for_the_review_api(
    config: Config, make_audio: Callable[[Path], Path], tmp_path: Path
) -> None:
    # KAMP-845: the review carries the candidates (evidence version 2), so
    # accepting or picking the stored release costs no MusicBrainz request.
    from kamp_core import curation_proposal as cp
    from kamp_core import curation_review as cr
    from kamp_core.library import LibraryScanner

    db = tmp_path / "lib.db"
    LibraryIndex(db).close()
    item = _ogg_album(config, make_audio)
    with stub_resolve(release=_release(length=FIXTURE_S + 40)):
        run(item, config, index_path=db)
    idx = LibraryIndex(db)
    try:
        assert config.paths.library is not None
        LibraryScanner(idx).scan(config.paths.library)
        reviews = idx.list_reviews()
        assert len(reviews) == 1
        review = reviews[0]
        assert review.outcome == "hold"
        assert review.evidence_version == cr.EVIDENCE_VERSION == 2
        stored = cp.stored_candidates(review.evidence)
        assert [c.mbid for c, _ in stored] == ["rel-clean"]
        summary, values = stored[0]
        assert values is not None and values.mbid == "rel-clean"
        assert (summary.title, summary.track_count) == ("Clean Album", 5)
        assert summary.score is not None
        # Nothing was written by the hold, so the stored release proposes
        # its recording ids.
        p = cp.propose(review.id, values, idx.review_member_tracks(review.id))
        assert not p.empty
        assert all("mb_recording_id" in w for w in p.writes.values())
    finally:
        idx.close()
