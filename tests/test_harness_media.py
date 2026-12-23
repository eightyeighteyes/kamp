"""KAMP-815: synthetic albums and the slow HTTP audio server."""

from __future__ import annotations

import struct
import time
import urllib.error
import urllib.request
from pathlib import Path

import mutagen.flac
import mutagen.id3 as id3
import mutagen.mp3
import pytest

from scripts.harness.media import (
    SlowAudioServer,
    build_library,
    encode_audio,
    find_mpv,
)


def _fake_mp3(path: Path, seconds: float, fmt: str) -> None:
    # Valid ID3 container without real MPEG frames (root CLAUDE.md: Testing).
    path.write_bytes(b"\xff\xfb" * 64)
    id3.ID3().save(str(path))


def _fake_flac(path: Path, seconds: float, fmt: str) -> None:
    """A FLAC header with just a STREAMINFO block: enough for mutagen to tag."""
    total = int(44100 * seconds)
    packed = (44100 << 44) | (1 << 41) | (15 << 36) | total
    info = struct.pack(">HH", 4096, 4096) + b"\x00" * 6 + struct.pack(">Q", packed)
    info += b"\x00" * 16
    header = bytes([0x80]) + len(info).to_bytes(3, "big")  # last block, STREAMINFO
    path.write_bytes(b"fLaC" + header + info)


def _no_open(*_: object, **__: object) -> None:
    raise AssertionError("the library builder must not use mutagen.File")


def test_build_library_writes_id3_tags(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("mutagen.File", _no_open)
    lib = build_library(
        tmp_path / "library", {"AlbumA": 4, "AlbumB": 2}, encoder=_fake_mp3
    )

    assert len(lib.tracks) == 6
    third = next(t for t in lib.tracks if t.album == "AlbumA" and t.index == 2)
    tags = id3.ID3(str(third.path))
    assert str(tags["TIT2"]) == "AlbumA 3"
    assert str(tags["TPE1"]) == "Harness"
    assert str(tags["TPE2"]) == "Harness"
    assert str(tags["TALB"]) == "AlbumA"
    assert str(tags["TRCK"]) == "3/4"
    assert lib.title("AlbumB", 1) == "AlbumB 2"
    # The encoded source is kept outside the library so a scan can't see it.
    assert all(p.suffix == ".mp3" for p in (tmp_path / "library").rglob("*.*"))
    assert len(list((tmp_path / "library").rglob("*.mp3"))) == 6


def test_build_library_writes_vorbis_comments_for_flac(tmp_path: Path) -> None:
    lib = build_library(
        tmp_path / "library",
        {"Lossless": 2},
        artist="Someone",
        fmt="flac",
        encoder=_fake_flac,
    )
    tags = mutagen.flac.FLAC(str(lib.tracks[1].path)).tags
    assert tags is not None
    assert tags["title"] == ["Lossless 2"]
    assert tags["artist"] == ["Someone"]
    assert tags["albumartist"] == ["Someone"]
    assert tags["album"] == ["Lossless"]
    assert tags["tracknumber"] == ["2"]
    assert tags["tracktotal"] == ["2"]


def test_build_library_encodes_once_per_format(tmp_path: Path) -> None:
    calls: list[Path] = []

    def counting(path: Path, seconds: float, fmt: str) -> None:
        calls.append(path)
        _fake_mp3(path, seconds, fmt)

    build_library(tmp_path / "library", {"A": 3, "B": 3}, encoder=counting)
    assert len(calls) == 1


def test_build_library_refuses_tones_too_short_to_be_gapless(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="15"):
        build_library(tmp_path / "library", {"A": 1}, seconds=5, encoder=_fake_mp3)


# ---------------------------------------------------------------- slow server


@pytest.fixture
def audio_dir(tmp_path: Path) -> Path:
    d = tmp_path / "served"
    d.mkdir()
    (d / "track.mp3").write_bytes(bytes(range(256)) * 40)
    return d


def _get(url: str, headers: dict[str, str] | None = None) -> tuple[int, bytes]:
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    req = urllib.request.Request(url, headers=headers or {})
    try:
        with opener.open(req, timeout=10) as resp:
            return resp.status, resp.read()
    except urllib.error.HTTPError as exc:
        return exc.code, b""


# Windows' timer ticks at ~15.6 ms, so time.sleep(0.3) can be observed as
# slightly under 0.3 s (0.297 s seen on CI). Allow a few ticks of slack; the
# control below still proves a latency-free server lands well under the bar.
_LATENCY_S = 0.3
_MIN_OBSERVED_S = _LATENCY_S - 0.05


def test_slow_server_injects_latency_and_serves_bytes(audio_dir: Path) -> None:
    with SlowAudioServer(audio_dir, latency_s=_LATENCY_S) as srv:
        t0 = time.perf_counter()
        status, body = _get(srv.url("track.mp3"))
        elapsed = time.perf_counter() - t0
    assert status == 200
    assert body == (audio_dir / "track.mp3").read_bytes()
    assert elapsed >= _MIN_OBSERVED_S
    assert srv.requests[0].status == 200


def test_slow_server_control_without_latency_is_fast(audio_dir: Path) -> None:
    with SlowAudioServer(audio_dir, latency_s=0.0) as srv:
        t0 = time.perf_counter()
        _get(srv.url("track.mp3"))
        assert time.perf_counter() - t0 < _MIN_OBSERVED_S


def test_slow_server_expires_urls_past_ttl(audio_dir: Path) -> None:
    with SlowAudioServer(audio_dir, latency_s=0, ttl_s=10) as srv:
        fresh, _ = _get(srv.url("track.mp3"))
        stale, _ = _get(srv.url("track.mp3", ts=time.time() - 100))
    assert fresh == 200  # control: a fresh URL still works
    assert stale == 410


def test_slow_server_404s_under_missing(audio_dir: Path) -> None:
    with SlowAudioServer(audio_dir, latency_s=0) as srv:
        status, _ = _get(f"{srv.base_url}/missing/track.mp3")
    assert status == 404


def test_slow_server_honours_range_requests(audio_dir: Path) -> None:
    # mpv seeks a stream with Range requests; without them a seek re-downloads.
    with SlowAudioServer(audio_dir, latency_s=0) as srv:
        status, body = _get(srv.url("track.mp3"), {"Range": "bytes=10-19"})
    assert status == 206
    assert body == (audio_dir / "track.mp3").read_bytes()[10:20]


# ---------------------------------------------------------------- real encode


@pytest.mark.harness
@pytest.mark.parametrize("fmt", ["mp3", "flac"])
def test_real_encode_has_the_requested_length(tmp_path: Path, fmt: str) -> None:
    out = encode_audio(tmp_path / f"tone.{fmt}", 16, kind="tone", fmt=fmt)
    if fmt == "mp3":
        length = mutagen.mp3.MP3(str(out)).info.length
    else:
        length = mutagen.flac.FLAC(str(out)).info.length
    assert abs(length - 16) <= 0.5
    assert find_mpv().exists()
