"""Tests for kamp_daemon.mover."""

from pathlib import Path
from unittest.mock import MagicMock, patch

import mutagen.flac
import mutagen.id3 as id3
import mutagen.mp4
import pytest

from kamp_core.album_tags import TrackTags
from kamp_daemon.mover import (
    MoveError,
    _cleanup_watch_folder,
    _destination,
    _same_song,
    move_to_library,
)

TEMPLATE = "{album_artist}/{year} - {album}/{track:02d} - {title}.{ext}"


def _make_mp3(path: Path, **tags: str) -> None:
    """Write a minimal ID3-tagged MP3 stub."""
    t = id3.ID3()
    if "album_artist" in tags:
        t["TPE2"] = id3.TPE2(encoding=3, text=tags["album_artist"])
    if "album" in tags:
        t["TALB"] = id3.TALB(encoding=3, text=tags["album"])
    if "release_date" in tags:
        t["TDRC"] = id3.TDRC(encoding=3, text=tags["release_date"])
    if "track" in tags:
        t["TRCK"] = id3.TRCK(encoding=3, text=tags["track"])
    if "title" in tags:
        t["TIT2"] = id3.TIT2(encoding=3, text=tags["title"])
    if "artist" in tags:
        t["TPE1"] = id3.TPE1(encoding=3, text=tags["artist"])
    if "recording" in tags:
        t.add(
            id3.TXXX(
                encoding=3, desc="MusicBrainz Recording Id", text=tags["recording"]
            )
        )
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"\xff\xfb" * 64)
    t.save(str(path))


class TestDestination:
    def test_slash_in_title_does_not_create_extra_directory(
        self, tmp_path: Path
    ) -> None:
        """A '/' in a track title must be replaced, not treated as a path separator."""
        mp3 = tmp_path / "01.mp3"
        _make_mp3(
            mp3,
            album_artist="Aesop Rock",
            album="Bazooka Tooth",
            release_date="2003",
            track="1",
            title="N.Y. Electric / Hunter Interlude",
        )

        library = tmp_path / "library"
        result = _destination(mp3, library, TEMPLATE)

        # The title slash must not split into a subdirectory
        assert result.parent == library / "Aesop Rock" / "2003 - Bazooka Tooth"
        assert "/" not in result.name

    def test_sanitizes_colon_and_question_mark_in_tags(self, tmp_path: Path) -> None:
        """Other unsafe chars (: ?) in tag values are also replaced."""
        mp3 = tmp_path / "01.mp3"
        _make_mp3(
            mp3,
            album_artist="Artist",
            album="Album: The Sequel",
            release_date="2020",
            track="1",
            title="Track?",
        )

        library = tmp_path / "library"
        result = _destination(mp3, library, TEMPLATE)

        # Inspect only the path components rendered from tags — the absolute
        # prefix on Windows includes the drive letter (e.g. "C:") which is not
        # a sanitization target.
        rendered = result.relative_to(library)
        assert ":" not in str(rendered)
        assert "?" not in str(rendered)


def _song(**kw: object) -> TrackTags:
    base: dict[str, object] = {"rel_path": "x.mp3", "artist": "Band", "title": "Intro"}
    base.update(kw)
    return TrackTags(**base)  # type: ignore[arg-type]


class TestSameSong:
    """KAMP-837: the user's rule. Same song overwrites, else a suffix."""

    @pytest.mark.parametrize(
        ("a", "b", "same"),
        [
            ({"recording_mbid": "r1"}, {"recording_mbid": "R1"}, True),
            # MBIDs decide when both have one, even over equal names.
            ({"recording_mbid": "r1"}, {"recording_mbid": "r2"}, False),
            ({"duration": 100.0}, {"duration": 101.9}, True),
            ({"duration": 100.0}, {"duration": 102.5}, False),
            ({"duration": 100.0}, {}, False),  # one length unknown
            ({}, {}, True),  # both unknown, names equal
            ({"title": "Intro"}, {"title": "intro "}, True),
            ({"title": "Intro"}, {"title": "Outro"}, False),
            ({"artist": "Band"}, {"artist": "Other"}, False),
            ({"artist": "", "album_artist": "Band"}, {}, True),
            ({"title": ""}, {"title": ""}, False),  # nothing to compare
            ({"read_ok": False}, {}, False),
            # One MBID only: fall back to the names.
            ({"recording_mbid": "r1"}, {}, True),
        ],
    )
    def test_same_song(
        self, a: dict[str, object], b: dict[str, object], same: bool
    ) -> None:
        assert _same_song(_song(**a), _song(**b)) is same
        assert _same_song(_song(**b), _song(**a)) is same


class TestCleanup:
    def test_removes_directory_with_leftover_non_audio_files(
        self, tmp_path: Path
    ) -> None:
        """Watch folder item dir is fully removed even when non-audio files remain."""
        watch_dir = tmp_path / "Artist - Album"
        watch_dir.mkdir()
        (watch_dir / "cover.jpg").write_bytes(b"fake image")
        (watch_dir / "booklet.pdf").write_bytes(b"fake pdf")

        _cleanup_watch_folder(watch_dir)

        assert not watch_dir.exists()

    def test_does_not_raise_when_directory_is_missing(self, tmp_path: Path) -> None:
        """OSError from rmtree is caught; cleanup never raises."""
        _cleanup_watch_folder(tmp_path / "nonexistent")


class TestM4ADestination:
    def _mock_mp4(self, **tags: object) -> MagicMock:
        """Return a mock mutagen.mp4.MP4 with the given tag values."""
        mp4 = MagicMock()
        t4: dict[str, object] = {}
        if "artist" in tags:
            t4["\xa9ART"] = [tags["artist"]]
        if "album_artist" in tags:
            t4["aART"] = [tags["album_artist"]]
        if "album" in tags:
            t4["\xa9alb"] = [tags["album"]]
        if "release_date" in tags:
            t4["\xa9day"] = [tags["release_date"]]
        if "track" in tags:
            t4["trkn"] = [(tags["track"], 0)]
        if "disc" in tags:
            t4["disk"] = [(tags["disc"], 0)]
        if "title" in tags:
            t4["\xa9nam"] = [tags["title"]]
        mp4.tags = t4
        return mp4

    def test_m4a_tags_are_read(self, tmp_path: Path) -> None:
        """_destination reads tags from an M4A file via mutagen.mp4."""
        m4a = tmp_path / "01.m4a"
        m4a.write_bytes(b"")  # content doesn't matter — MP4 is mocked

        with patch(
            "kamp_daemon.mover.mutagen.mp4.MP4",
            return_value=self._mock_mp4(
                artist="Artist",
                album_artist="Album Artist",
                album="My Album",
                release_date="2021",
                track=3,
                disc=1,
                title="My Track",
            ),
        ):
            library = tmp_path / "library"
            result = _destination(m4a, library, TEMPLATE)

        assert result.parent == library / "Album Artist" / "2021 - My Album"
        assert result.name == "03 - My Track.m4a"

    def test_m4a_falls_back_to_defaults_when_tags_absent(self, tmp_path: Path) -> None:
        """_destination uses fallback values when M4A tags are empty."""
        m4a = tmp_path / "track.m4a"
        m4a.write_bytes(b"")

        mock_mp4 = MagicMock()
        mock_mp4.tags = {}  # empty tag dict

        with patch("kamp_daemon.mover.mutagen.mp4.MP4", return_value=mock_mp4):
            library = tmp_path / "library"
            result = _destination(m4a, library, TEMPLATE)

        assert "Unknown Artist" in str(result)
        assert "Unknown Album" in str(result)

    def test_m4a_no_tags_object_falls_back(self, tmp_path: Path) -> None:
        """_destination handles mp4.tags being None gracefully."""
        m4a = tmp_path / "track.m4a"
        m4a.write_bytes(b"")

        mock_mp4 = MagicMock()
        mock_mp4.tags = None

        with patch("kamp_daemon.mover.mutagen.mp4.MP4", return_value=mock_mp4):
            library = tmp_path / "library"
            result = _destination(m4a, library, TEMPLATE)

        assert "Unknown Artist" in str(result)


class TestFlacDestination:
    def _mock_flac(self, **tags: object) -> MagicMock:
        """Return a mock mutagen.flac.FLAC with Vorbis comment dict."""
        flac = MagicMock()
        vorbis: dict[str, list[object]] = {}
        if "artist" in tags:
            vorbis["ARTIST"] = [tags["artist"]]
        if "album_artist" in tags:
            vorbis["ALBUMARTIST"] = [tags["album_artist"]]
        if "album" in tags:
            vorbis["ALBUM"] = [tags["album"]]
        if "release_date" in tags:
            vorbis["DATE"] = [tags["release_date"]]
        if "track" in tags:
            vorbis["TRACKNUMBER"] = [tags["track"]]
        if "disc" in tags:
            vorbis["DISCNUMBER"] = [tags["disc"]]
        if "title" in tags:
            vorbis["TITLE"] = [tags["title"]]
        flac.tags = vorbis
        return flac

    def test_flac_tags_are_read(self, tmp_path: Path) -> None:
        """_destination reads Vorbis comments from a FLAC file via mutagen.flac."""
        flac_file = tmp_path / "01.flac"
        flac_file.write_bytes(b"")  # content doesn't matter — FLAC is mocked

        with patch(
            "kamp_daemon.mover.mutagen.flac.FLAC",
            return_value=self._mock_flac(
                artist="Artist",
                album_artist="Album Artist",
                album="My Album",
                release_date="2021",
                track="3",
                disc="1",
                title="My Track",
            ),
        ):
            library = tmp_path / "library"
            result = _destination(flac_file, library, TEMPLATE)

        assert result.parent == library / "Album Artist" / "2021 - My Album"
        assert result.name == "03 - My Track.flac"

    def test_flac_tracknumber_with_slash_is_parsed(self, tmp_path: Path) -> None:
        """TRACKNUMBER in 'N/total' format is parsed correctly."""
        flac_file = tmp_path / "05.flac"
        flac_file.write_bytes(b"")

        with patch(
            "kamp_daemon.mover.mutagen.flac.FLAC",
            return_value=self._mock_flac(
                album_artist="Band",
                album="Record",
                release_date="2019",
                track="5/12",
                title="Fifth",
            ),
        ):
            library = tmp_path / "library"
            result = _destination(flac_file, library, TEMPLATE)

        assert result.name == "05 - Fifth.flac"

    def test_flac_falls_back_to_defaults_when_tags_absent(self, tmp_path: Path) -> None:
        """_destination uses fallback values when FLAC tags dict is empty."""
        flac_file = tmp_path / "track.flac"
        flac_file.write_bytes(b"")

        mock_flac = MagicMock()
        mock_flac.tags = {}  # empty Vorbis comment dict

        with patch("kamp_daemon.mover.mutagen.flac.FLAC", return_value=mock_flac):
            library = tmp_path / "library"
            result = _destination(flac_file, library, TEMPLATE)

        assert "Unknown Artist" in str(result)
        assert "Unknown Album" in str(result)

    def test_flac_no_tags_object_falls_back(self, tmp_path: Path) -> None:
        """_destination handles flac.tags being None gracefully."""
        flac_file = tmp_path / "track.flac"
        flac_file.write_bytes(b"")

        mock_flac = MagicMock()
        mock_flac.tags = None

        with patch("kamp_daemon.mover.mutagen.flac.FLAC", return_value=mock_flac):
            library = tmp_path / "library"
            result = _destination(flac_file, library, TEMPLATE)

        assert "Unknown Artist" in str(result)


class TestOggDestination:
    def _mock_ogg(self, **tags: object) -> MagicMock:
        """Return a mock mutagen.oggvorbis.OggVorbis with Vorbis comment dict."""
        ogg = MagicMock()
        vorbis: dict[str, list[object]] = {}
        if "artist" in tags:
            vorbis["ARTIST"] = [tags["artist"]]
        if "album_artist" in tags:
            vorbis["ALBUMARTIST"] = [tags["album_artist"]]
        if "album" in tags:
            vorbis["ALBUM"] = [tags["album"]]
        if "release_date" in tags:
            vorbis["DATE"] = [tags["release_date"]]
        if "track" in tags:
            vorbis["TRACKNUMBER"] = [tags["track"]]
        if "disc" in tags:
            vorbis["DISCNUMBER"] = [tags["disc"]]
        if "title" in tags:
            vorbis["TITLE"] = [tags["title"]]
        ogg.tags = vorbis
        return ogg

    def test_ogg_tags_are_read(self, tmp_path: Path) -> None:
        """_destination reads Vorbis comments from an OGG file."""
        ogg_file = tmp_path / "01.ogg"
        ogg_file.write_bytes(b"")

        with patch(
            "kamp_daemon.mover.mutagen.oggvorbis.OggVorbis",
            return_value=self._mock_ogg(
                artist="Artist",
                album_artist="Album Artist",
                album="My Album",
                release_date="2021",
                track="3",
                disc="1",
                title="My Track",
            ),
        ):
            library = tmp_path / "library"
            result = _destination(ogg_file, library, TEMPLATE)

        assert result.parent == library / "Album Artist" / "2021 - My Album"
        assert result.name == "03 - My Track.ogg"

    def test_ogg_tracknumber_with_slash_is_parsed(self, tmp_path: Path) -> None:
        """TRACKNUMBER in 'N/total' format is parsed correctly."""
        ogg_file = tmp_path / "05.ogg"
        ogg_file.write_bytes(b"")

        with patch(
            "kamp_daemon.mover.mutagen.oggvorbis.OggVorbis",
            return_value=self._mock_ogg(
                album_artist="Band",
                album="Record",
                release_date="2019",
                track="5/12",
                title="Fifth",
            ),
        ):
            library = tmp_path / "library"
            result = _destination(ogg_file, library, TEMPLATE)

        assert result.name == "05 - Fifth.ogg"

    def test_ogg_falls_back_to_defaults_when_tags_absent(self, tmp_path: Path) -> None:
        """_destination uses fallback values when OGG tags dict is empty."""
        ogg_file = tmp_path / "track.ogg"
        ogg_file.write_bytes(b"")

        mock_ogg = MagicMock()
        mock_ogg.tags = {}

        with patch(
            "kamp_daemon.mover.mutagen.oggvorbis.OggVorbis", return_value=mock_ogg
        ):
            library = tmp_path / "library"
            result = _destination(ogg_file, library, TEMPLATE)

        assert "Unknown Artist" in str(result)
        assert "Unknown Album" in str(result)

    def test_ogg_no_tags_object_falls_back(self, tmp_path: Path) -> None:
        """_destination handles ogg.tags being None gracefully."""
        ogg_file = tmp_path / "track.ogg"
        ogg_file.write_bytes(b"")

        mock_ogg = MagicMock()
        mock_ogg.tags = None

        with patch(
            "kamp_daemon.mover.mutagen.oggvorbis.OggVorbis", return_value=mock_ogg
        ):
            library = tmp_path / "library"
            result = _destination(ogg_file, library, TEMPLATE)

        assert "Unknown Artist" in str(result)


class TestMoveToLibrary:
    def test_moves_files_and_cleans_watch_dir(self, tmp_path: Path) -> None:
        """move_to_library moves all files and removes the watch folder item dir."""
        watch_dir = tmp_path / "Artist - Album"
        watch_dir.mkdir()
        mp3 = watch_dir / "01.mp3"
        _make_mp3(
            mp3,
            album_artist="Artist",
            album="Album",
            release_date="2021",
            track="1",
            title="Song",
        )
        library = tmp_path / "library"
        library.mkdir()

        dests = move_to_library([mp3], watch_dir, library, TEMPLATE)

        assert len(dests) == 1
        assert dests[0].exists()
        assert not watch_dir.exists()

    def test_raises_move_error_on_failure(self, tmp_path: Path) -> None:
        """move_to_library raises MoveError when shutil.move fails."""
        watch_dir = tmp_path / "Artist - Album"
        watch_dir.mkdir()
        mp3 = watch_dir / "01.mp3"
        _make_mp3(
            mp3,
            album_artist="Artist",
            album="Album",
            release_date="2021",
            track="1",
            title="Song",
        )
        library = tmp_path / "library"

        with patch("kamp_daemon.mover.shutil.move", side_effect=OSError("disk full")):
            with pytest.raises(MoveError, match="disk full"):
                move_to_library([mp3], watch_dir, library, TEMPLATE)

    def _pair(self, tmp_path: Path, title_a: str, title_b: str) -> list[Path]:
        """Disc 1 and Disc 2 track 1, both rendering to one template path."""
        files = []
        for d, title in ((1, title_a), (2, title_b)):
            path = tmp_path / "item" / f"Disc {d}" / "01.mp3"
            path.parent.mkdir(parents=True)
            _make_mp3(
                path,
                album_artist="Artist",
                album="Album",
                release_date="2021",
                track="1",
                title=title,
            )
            files.append(path)
        return files

    def test_two_files_of_one_batch_on_one_path_both_survive(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        # Red on main: the second move overwrote the first (KAMP-837: the
        # default template has no {disc}, and both discs open with "Intro").
        files = self._pair(tmp_path, "Intro", "Intro")
        contents = [f.read_bytes() for f in files]
        library = tmp_path / "library"
        with caplog.at_level("WARNING", logger="kamp_daemon.mover"):
            dests = move_to_library(files, tmp_path / "item", library, TEMPLATE)
        assert [d.name for d in dests] == ["01 - Intro.mp3", "01 - Intro (2).mp3"]
        assert [d.read_bytes() for d in dests] == contents
        assert "same library path" in caplog.text

    def test_a_case_only_difference_is_the_same_path(self, tmp_path: Path) -> None:
        # Red on main. APFS and NTFS fold case (and macOS normalises NFD), so
        # "Intro" and "INTRO" are one file there.
        files = self._pair(tmp_path, "Intro", "INTRO")
        library = tmp_path / "library"
        dests = move_to_library(files, tmp_path / "item", library, TEMPLATE)
        assert [d.name for d in dests] == ["01 - Intro.mp3", "01 - INTRO (2).mp3"]
        assert all(d.exists() for d in dests)

    def test_no_suffix_without_a_collision(self, tmp_path: Path) -> None:
        # Guard (passes on main).
        files = self._pair(tmp_path, "Intro", "Outro")
        library = tmp_path / "library"
        dests = move_to_library(files, tmp_path / "item", library, TEMPLATE)
        assert [d.name for d in dests] == ["01 - Intro.mp3", "01 - Outro.mp3"]

    # ------------------------------------------- a file already in the library

    def _collide(
        self, tmp_path: Path, existing: dict[str, str], incoming: dict[str, str]
    ) -> tuple[Path, Path, bytes, bytes]:
        """An existing library file and an incoming one on the same path."""
        common = dict(
            album_artist="Artist", album="Album", release_date="2021", track="1"
        )
        library = tmp_path / "library"
        dest = library / "Artist" / "2021 - Album" / "01 - Intro.mp3"
        _make_mp3(dest, **{**common, "title": "Intro", **existing})
        src = tmp_path / "item" / "01.mp3"
        _make_mp3(src, **{**common, "title": "Intro", **incoming})
        # Mark the incoming bytes so an overwrite is visible.
        with open(src, "ab") as fh:
            fh.write(b"incoming")
        return src, dest, dest.read_bytes(), src.read_bytes()

    def test_the_same_recording_overwrites_the_library_copy(
        self, tmp_path: Path
    ) -> None:
        # Guard (passes before the change): a re-import still replaces.
        src, dest, _, new = self._collide(
            tmp_path, {"recording": "rec-1"}, {"recording": "REC-1"}
        )
        dests = move_to_library(
            [src], tmp_path / "item", tmp_path / "library", TEMPLATE
        )
        assert dests == [dest]
        assert dest.read_bytes() == new
        assert sorted(p.name for p in dest.parent.iterdir()) == ["01 - Intro.mp3"]

    def test_the_same_artist_and_title_overwrites_the_library_copy(
        self, tmp_path: Path
    ) -> None:
        # Guard. Fake audio: neither length is readable, so both are unknown.
        src, dest, _, new = self._collide(
            tmp_path, {"artist": "Band"}, {"artist": " band "}
        )
        dests = move_to_library(
            [src], tmp_path / "item", tmp_path / "library", TEMPLATE
        )
        assert dests == [dest]
        assert dest.read_bytes() == new

    @pytest.mark.parametrize(
        ("existing", "incoming"),
        [
            ({"recording": "rec-1"}, {"recording": "rec-2"}),
            ({"artist": "Band"}, {"artist": "Other Band"}),
        ],
        ids=["other-recording", "other-artist"],
    )
    def test_a_different_song_gets_a_suffix_and_the_library_copy_stays(
        self,
        tmp_path: Path,
        caplog: pytest.LogCaptureFixture,
        existing: dict[str, str],
        incoming: dict[str, str],
    ) -> None:
        # Red before the change: the library copy was replaced (lost).
        src, dest, old, new = self._collide(tmp_path, existing, incoming)
        with caplog.at_level("WARNING", logger="kamp_daemon.mover"):
            dests = move_to_library(
                [src], tmp_path / "item", tmp_path / "library", TEMPLATE
            )
        assert [d.name for d in dests] == ["01 - Intro (2).mp3"]
        assert dest.read_bytes() == old
        assert dests[0].read_bytes() == new
        assert "a different song already in the library" in caplog.text

    def test_an_unreadable_library_file_is_never_replaced(self, tmp_path: Path) -> None:
        # Red before the change.
        src, dest, _, new = self._collide(tmp_path, {}, {})
        dest.write_bytes(b"")  # 0 bytes: unreadable
        dests = move_to_library(
            [src], tmp_path / "item", tmp_path / "library", TEMPLATE
        )
        assert [d.name for d in dests] == ["01 - Intro (2).mp3"]
        assert dest.exists() and dest.read_bytes() == b""
        assert dests[0].read_bytes() == new

    def test_a_repeat_import_lands_on_its_own_suffixed_copy(
        self, tmp_path: Path
    ) -> None:
        # Red before the change. The first import was suffixed past a
        # different song; importing it again replaces that copy, not a (3).
        src, dest, old, new = self._collide(
            tmp_path, {"recording": "rec-1"}, {"recording": "rec-2"}
        )
        earlier = dest.with_name("01 - Intro (2).mp3")
        _make_mp3(
            earlier,
            album_artist="Artist",
            album="Album",
            release_date="2021",
            track="1",
            title="Intro",
            recording="rec-2",
        )
        dests = move_to_library(
            [src], tmp_path / "item", tmp_path / "library", TEMPLATE
        )
        assert dests == [earlier]
        assert earlier.read_bytes() == new and dest.read_bytes() == old
        assert len(list(dest.parent.iterdir())) == 2

    def test_template_error_raises_move_error(self, tmp_path: Path) -> None:
        """_destination raises MoveError when the template references a missing key."""
        mp3 = tmp_path / "01.mp3"
        _make_mp3(
            mp3,
            album_artist="Artist",
            album="Album",
            release_date="2021",
            track="1",
            title="Song",
        )
        library = tmp_path / "library"
        bad_template = "{nonexistent_key}.{ext}"

        with pytest.raises(MoveError, match="Path template error"):
            _destination(mp3, library, bad_template)
