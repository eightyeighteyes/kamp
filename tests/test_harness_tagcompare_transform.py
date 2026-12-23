"""KAMP-835: the tag-compare ``--transform`` mode, its controls and the reader.

Production is a set of stand-in dirs under tmp_path, so nothing here stats
or touches the user's real state, and no test opens a socket: the mode has
no Kamp child and no MusicBrainz cache.
"""

from __future__ import annotations

import json
import socket
import struct
from dataclasses import replace
from pathlib import Path
from typing import Any, Sequence
from unittest.mock import patch

import mutagen.flac
import pytest

from kamp_core.album_normalizer import harness_transform
from kamp_core.album_tags import TrackTags
from scripts.harness.controls import HarnessCannotFail
from scripts.harness.tagcompare import transform as tf
from scripts.harness.tagcompare.__main__ import main
from scripts.harness.tagcompare.guard import EXIT_REFUSED, ProductionPaths
from scripts.harness.tagcompare.reader import (
    audio_files,
    read_tags,
    write_fake_mp3,
    write_mp3_tags,
)
from scripts.harness.tagcompare.run import RunOptions

NORMALIZER = "kamp_core.album_normalizer:harness_transform"


# ---------------------------------------------------------------- fixtures


def _album(
    folder: Path, album: str, n: int, damage: dict[int, dict[str, Any]] | None = None
) -> None:
    damage = damage or {}
    for i in range(1, n + 1):
        path = folder / f"{i:02d} Track {i}.mp3"
        write_fake_mp3(path)
        tags = TrackTags(
            rel_path="",
            album=album,
            album_artist="Synthetic Band",
            artist="Synthetic Band",
            title=f"Track {i}",
            track_number=i,
            track_total=n,
            date="2004",
        )
        write_mp3_tags(path, replace(tags, **damage.get(i, {})))


@pytest.fixture
def source(tmp_path: Path) -> Path:
    src = tmp_path / "source"
    # Damaged: one album artist split off, one year off, numbers missing.
    _album(
        src / "uploader-a" / "Damaged Album",
        "Damaged Album",
        6,
        {
            1: {"album_artist": "Synthetic Band & Guest"},
            2: {"date": "1999"},
            3: {"track_number": None},
        },
    )
    _album(src / "uploader-b" / "Clean Album", "Clean Album", 3)
    return src


@pytest.fixture
def production(tmp_path: Path) -> ProductionPaths:
    state = tmp_path / "prod" / "state"
    lib = tmp_path / "prod" / "Music"
    watch = tmp_path / "prod" / "Incoming"
    for d in (state, lib, watch):
        d.mkdir(parents=True)
    return ProductionPaths(state, lib, watch)


@pytest.fixture
def no_network(monkeypatch: pytest.MonkeyPatch) -> None:
    def refuse(*_: object, **__: object) -> None:
        raise AssertionError("the transform mode opened a connection")

    monkeypatch.setattr(socket.socket, "connect", refuse)


def _opts(tmp_path: Path, production: ProductionPaths, **kw: Any) -> RunOptions:
    base: dict[str, Any] = {
        "source": tmp_path / "source",
        "production": production,
        "transform": NORMALIZER,
    }
    base.update(kw)
    return RunOptions(**base)


def _report(scratch: Path, name: str) -> Any:
    return json.loads((scratch / "report" / name).read_text(encoding="utf-8"))


# ---------------------------------------------------------------- controls


def _control_outcomes(
    tmp_path: Path, transform: tf.Transform
) -> dict[str, tuple[Sequence[TrackTags], tf.TransformResult]]:
    root = tmp_path / "controls"
    out: dict[str, tuple[Sequence[TrackTags], tf.TransformResult]] = {}
    for spec in tf.build_transform_controls(root):
        tracks = [
            read_tags(p, p.relative_to(root / spec.key).as_posix())
            for p in audio_files(root / spec.key)
        ]
        out[spec.variant] = (tracks, transform(tracks))
    return out


def test_the_normalizer_repairs_each_control_exactly(tmp_path: Path) -> None:
    lines = tf.check_transform_controls(
        _control_outcomes(tmp_path, tf.load_transform(NORMALIZER))
    )
    assert len(lines) == len(tf.TRANSFORM_CONTROLS)


def test_an_identity_transform_fails_the_controls(tmp_path: Path) -> None:
    with pytest.raises(HarnessCannotFail) as err:
        tf.check_transform_controls(_control_outcomes(tmp_path, tf.identity_transform))
    message = str(err.value)
    # The repair controls catch it, and so do the refusal and exempt ones.
    for variant in ("no-numbers", "year", "artist", "unnumbered", "bandcamp"):
        assert f"control {variant}:" in message
    assert "control untouched:" not in message


def test_a_transform_that_patches_everything_fails_the_refusal_controls(
    tmp_path: Path,
) -> None:
    def everything(tracks: Sequence[TrackTags]) -> tf.TransformResult:
        out = tuple(replace(t, album="Everything", track_number=7) for t in tracks)
        return tf.TransformResult(out, (), (), "")

    with pytest.raises(HarnessCannotFail) as err:
        tf.check_transform_controls(_control_outcomes(tmp_path, everything))
    for variant in ("untouched", "unnumbered", "bandcamp"):
        assert f"control {variant}:" in str(err.value)


def test_a_missing_control_fails() -> None:
    with pytest.raises(HarnessCannotFail, match="never ran"):
        tf.check_transform_controls({})


def test_load_transform_resolves_and_rejects() -> None:
    fn = tf.load_transform(NORMALIZER)
    result = fn([TrackTags(rel_path="a.mp3", album="A", artist="B", track_number=1)])
    assert isinstance(result, tf.TransformResult)
    for bad in ("kamp_core.album_normalizer", ":x", "mod:"):
        with pytest.raises(ValueError):
            tf.load_transform(bad)


def test_a_non_idempotent_transform_shows_second_pass_changes() -> None:
    def bang(tracks: Sequence[TrackTags]) -> tf.TransformResult:
        return tf.TransformResult(
            tuple(replace(t, album=t.album + "!") for t in tracks), (), (), ""
        )

    tracks = [TrackTags(rel_path="a.mp3", album="A")]
    assert tf.transform_album(bang, "k", tracks).second_pass == {
        ("a.mp3", "album", "A!!")
    }
    normalised = tf.transform_album(tf.load_transform(NORMALIZER), "k", tracks)
    assert normalised.second_pass == set()


# ---------------------------------------------------------------- reader


def _fake_flac(path: Path) -> None:
    packed = (44100 << 44) | (1 << 41) | (15 << 36) | 44100
    info = struct.pack(">HH", 4096, 4096) + b"\x00" * 6 + struct.pack(">Q", packed)
    info += b"\x00" * 16
    path.write_bytes(b"fLaC" + bytes([0x80]) + len(info).to_bytes(3, "big") + info)


def test_the_reader_reads_the_compilation_flag_back_in_every_format(
    tmp_path: Path,
) -> None:
    # A compilation patch KAMP-836 writes must read back, or every pass
    # would propose it again and the idempotence loop guard would break.
    mp3 = tmp_path / "a.mp3"
    write_fake_mp3(mp3)
    write_mp3_tags(mp3, TrackTags(rel_path="", album="A", compilation=True))
    assert read_tags(mp3, "a.mp3").compilation is True
    write_mp3_tags(mp3, TrackTags(rel_path="", album="A", compilation=False))
    assert read_tags(mp3, "a.mp3").compilation is False
    write_mp3_tags(mp3, TrackTags(rel_path="", album="A"))
    assert read_tags(mp3, "a.mp3").compilation is None

    flac = tmp_path / "a.flac"
    _fake_flac(flac)
    audio = mutagen.flac.FLAC(str(flac))
    audio.add_tags()
    assert audio.tags is not None
    audio.tags["COMPILATION"] = ["1"]
    audio.save()
    assert read_tags(flac, "a.flac").compilation is True

    m4a = tmp_path / "a.m4a"
    m4a.write_bytes(b"\x00" * 32)

    class FakeMP4:
        def __init__(self, _: str) -> None:
            self.tags = {"cpil": True}
            self.info = type("I", (), {"length": 1.0})()

    with patch("mutagen.mp4.MP4", FakeMP4):
        assert read_tags(m4a, "a.m4a").compilation is True


def test_the_writer_stamps_bandcamp_provenance(tmp_path: Path) -> None:
    path = tmp_path / "a.mp3"
    write_fake_mp3(path)
    write_mp3_tags(path, TrackTags(rel_path="", sale_item_id="42"))
    assert read_tags(path, "a.mp3").sale_item_id == "42"


# ---------------------------------------------------------------- whole run


def test_a_transform_run_repairs_reports_and_touches_nothing(
    tmp_path: Path, source: Path, production: ProductionPaths, no_network: None
) -> None:
    scratch = tmp_path / "run"
    before = {p: p.read_bytes() for p in source.rglob("*") if p.is_file()}
    assert tf.run_transform(_opts(tmp_path, production), scratch) == 0

    summary = _report(scratch, "transform.json")
    assert summary["albums"] == 2
    original, after = summary["states"]["original"], summary["states"]["transform"]
    assert original["albums_split_by_a_player"] == 1
    assert original["albums_missing_track_numbers"] == 1
    assert original["albums_with_more_than_one_year"] == 1
    assert after["albums_split_by_a_player"] == 0
    assert after["albums_missing_track_numbers"] == 0
    assert after["albums_with_more_than_one_year"] == 0
    assert summary["second_pass_changes"] == 0
    # The stripped TRCK took its total along; both come back.
    assert summary["changes_by_field"] == {
        "album_artist": 1,
        "date": 1,
        "track_number": 1,
        "track_total": 1,
    }
    assert summary["most_changed_albums"] == [
        {"album": "001 - Damaged Album", "changes": 4}
    ]
    info = _report(scratch, "run.json")
    assert info["checks_failed"] == [] and info["source_changes"] == []

    # Only the original copy exists: no working copy, no Kamp, no cache.
    assert sorted(p.name for p in scratch.iterdir()) == [
        "control-src",
        "original",
        "report",
    ]
    # The source is byte-identical and no uploader name reaches the report.
    assert {p: p.read_bytes() for p in source.rglob("*") if p.is_file()} == before
    for name in ("transform.json", "transform.md", "transform_albums.csv"):
        text = (scratch / "report" / name).read_text(encoding="utf-8")
        assert "uploader-a" not in text and "uploader-b" not in text
    changes = (scratch / "report" / "transform_changes.csv").read_text("utf-8")
    assert "001 - Damaged Album,02 Track 2.mp3,date,1999,2004" in changes


def test_an_identity_transform_fails_the_run(
    tmp_path: Path, source: Path, production: ProductionPaths, no_network: None
) -> None:
    scratch = tmp_path / "stub"
    opts = _opts(tmp_path, production)
    with patch.object(tf, "load_transform", lambda _: tf.identity_transform):
        assert tf.run_transform(opts, scratch) == 1
    failed = _report(scratch, "run.json")["checks_failed"]
    assert len(failed) == 1 and "transform controls failed" in failed[0]


def test_the_transform_run_refuses_a_scratch_in_the_watch_folder(
    tmp_path: Path, source: Path, production: ProductionPaths
) -> None:
    assert production.watch_folder is not None
    scratch = production.watch_folder / "kamp-tagtransform"
    assert tf.run_transform(_opts(tmp_path, production), scratch) == EXIT_REFUSED
    assert not scratch.exists()


def test_the_transform_run_refuses_a_used_scratch(
    tmp_path: Path, source: Path, production: ProductionPaths
) -> None:
    scratch = tmp_path / "used"
    scratch.mkdir()
    (scratch / "x").write_text("x", encoding="utf-8")
    assert tf.run_transform(_opts(tmp_path, production), scratch) == EXIT_REFUSED


def test_a_bad_transform_is_a_usage_error(
    tmp_path: Path, source: Path, production: ProductionPaths
) -> None:
    opts = _opts(tmp_path, production, transform="no_such_module_835:f")
    assert tf.run_transform(opts, tmp_path / "bad") == 2


# ---------------------------------------------------------------- CLI


def test_the_cli_runs_the_transform_mode(
    tmp_path: Path, source: Path, no_network: None
) -> None:
    code = main(
        [
            "run",
            "--fixture",
            str(source),
            "--scratch",
            str(tmp_path / "cli"),
            "--production-library",
            str(tmp_path / "prod-lib"),
            "--production-watch",
            str(tmp_path / "prod-watch"),
            "--states",
            "original,transform",
            "--transform",
            NORMALIZER,
        ]
    )
    assert code == 0
    assert (tmp_path / "cli" / "report" / "transform.md").exists()


@pytest.mark.parametrize(
    "args",
    [
        ["--states", "original,transform"],
        ["--transform", NORMALIZER],
        ["--states", "original,kamp"],
    ],
)
def test_the_cli_rejects_mismatched_states_and_transform(
    tmp_path: Path, args: list[str]
) -> None:
    assert main(["run", "--scratch", str(tmp_path / "x"), *args]) == 2
    assert not (tmp_path / "x").exists()


def test_harness_transform_matches_the_transform_contract() -> None:
    out, codes, labels, exempt = harness_transform([TrackTags(rel_path="a.mp3")])
    assert isinstance(out, tuple) and isinstance(codes, tuple)
    assert isinstance(labels, tuple) and isinstance(exempt, str)
