"""Tests for kamp_daemon.config (DB-backed configuration)."""

import sys
from pathlib import Path

import keyring.errors
import pytest
from pytest_mock import MockerFixture

from kamp_core.library import LibraryIndex
from kamp_daemon.config import (
    _CONFIG_DEFAULTS,
    _CONFIG_KEY_TYPES,
    Config,
    LastfmConfig,
    BandcampConfig,
    config_set,
    config_show,
    migrate_lastfm_settings,
    write_secret_file,
)


@pytest.fixture()
def db(tmp_path: Path) -> LibraryIndex:
    """Return a fresh LibraryIndex backed by a temp DB.

    Credentials go to conftest's autouse in-memory keyring. This fixture used
    to force ``NoKeyringError`` and so ran on the plaintext fallback that
    KAMP-750 removed.
    """
    index = LibraryIndex(tmp_path / "library.db")
    yield index
    index.close()


# ---------------------------------------------------------------------------
# Config.write_defaults / Config.load
# ---------------------------------------------------------------------------


class TestWriteDefaults:
    def test_writes_all_default_keys(self, db: LibraryIndex) -> None:
        Config.write_defaults(db)
        settings = db.get_all_settings()
        assert len(settings) == len(_CONFIG_DEFAULTS)
        for key in _CONFIG_DEFAULTS:
            assert key in settings

    def test_does_not_overwrite_existing_keys(self, db: LibraryIndex) -> None:
        db.set_setting("paths.watch_folder", "/custom/staging")
        Config.write_defaults(db)
        assert db.get_setting("paths.watch_folder") == "/custom/staging"


class TestLoad:
    def test_load_with_defaults(self, db: LibraryIndex) -> None:
        Config.write_defaults(db)
        config = Config.load(db)
        # Paths have no default — they are None until the user sets them via onboarding.
        assert config.paths.watch_folder is None
        assert config.paths.library is None
        assert config.artwork.min_dimension == 1000
        assert config.artwork.max_bytes == 1_000_000
        assert config.bandcamp is not None
        assert config.bandcamp.format == "mp3-v0"
        assert config.bandcamp.poll_interval_minutes == 0
        assert config.lastfm is None
        assert config.ui.active_view == "home"
        assert config.ui.sort_order == "album_artist"
        assert config.ui.queue_panel_open == 0

    def test_tagging_lastfm_genres_default_true(self, db: LibraryIndex) -> None:
        # KAMP-587: on by default; ingested files gain genres out of the box.
        Config.write_defaults(db)
        config = Config.load(db)
        assert config.tagging.lastfm_genres is True

    def test_tagging_lastfm_genres_loads_false(self, db: LibraryIndex) -> None:
        Config.write_defaults(db)
        db.set_setting("tagging.lastfm_genres", "false")
        config = Config.load(db)
        assert config.tagging.lastfm_genres is False

    def test_tagging_bandcamp_genres_default_false(self, db: LibraryIndex) -> None:
        # Bandcamp album labels are opt-in: artist-supplied labels are free text,
        # so applying them unasked pollutes the genre list.
        Config.write_defaults(db)
        config = Config.load(db)
        assert config.tagging.bandcamp_genres is False

    def test_tagging_bandcamp_genres_loads_true(self, db: LibraryIndex) -> None:
        Config.write_defaults(db)
        db.set_setting("tagging.bandcamp_genres", "true")
        config = Config.load(db)
        assert config.tagging.bandcamp_genres is True

    def test_tagging_bandcamp_genres_loads_false(self, db: LibraryIndex) -> None:
        Config.write_defaults(db)
        db.set_setting("tagging.bandcamp_genres", "false")
        config = Config.load(db)
        assert config.tagging.bandcamp_genres is False

    def test_load_seeds_defaults_on_fresh_install(self, db: LibraryIndex) -> None:
        config = Config.load(db)
        assert config.bandcamp is not None
        assert config.bandcamp.poll_interval_minutes == 0

    def test_load_respects_custom_values(self, db: LibraryIndex) -> None:
        Config.write_defaults(db)
        db.set_setting("paths.watch_folder", "/my/staging")
        db.set_setting("artwork.min_dimension", "500")
        config = Config.load(db)
        # Compare via Path so the test is platform-neutral — Windows will
        # stringify with backslashes.
        assert config.paths.watch_folder == Path("/my/staging")
        assert config.artwork.min_dimension == 500

    def test_load_backfills_new_keys(self, db: LibraryIndex) -> None:
        # Simulate a DB from an older release missing a key.
        db.set_setting("paths.watch_folder", "/staging")
        db.set_setting("paths.library", "/library")
        # Missing all other keys — load() should back-fill defaults.
        config = Config.load(db)
        assert config.artwork.min_dimension == 1000

    def test_load_lastfm_when_session_present(self, db: LibraryIndex) -> None:
        Config.write_defaults(db)
        db.set_session("lastfm", {"session_key": "mysecret", "username": "myuser"})
        config = Config.load(db)
        assert config.lastfm is not None
        assert isinstance(config.lastfm, LastfmConfig)
        assert config.lastfm.username == "myuser"
        assert config.lastfm.session_key == "mysecret"

    def test_load_lastfm_none_when_no_session(self, db: LibraryIndex) -> None:
        Config.write_defaults(db)
        config = Config.load(db)
        assert config.lastfm is None


class TestMigrateLastfmSettings:
    """One-time move of a Last.fm session key out of the settings table.

    Lived inside ``Config.load`` until KAMP-750. ``Config.load`` runs from ~8
    call sites -- the sync worker, every config PATCH, per-album enrichment --
    so once ``set_session`` could fail, a keychain that stayed unavailable
    would have meant a keychain write (on macOS possibly a 10 s helper
    timeout) on every one of them.
    """

    def _seed(self, db: LibraryIndex) -> None:
        Config.write_defaults(db)
        db.set_setting("lastfm.username", "olduser")
        db.set_setting("lastfm.session_key", "oldkey")

    def test_migrates_into_session_store(self, db: LibraryIndex) -> None:
        self._seed(db)
        assert migrate_lastfm_settings(db) is True

        # Credentials must be cleared from the settings table after migration.
        assert db.get_setting("lastfm.session_key") == ""
        assert db.get_setting("lastfm.username") == ""
        session = db.get_session("lastfm")
        assert session == {"session_key": "oldkey", "username": "olduser"}
        config = Config.load(db)
        assert config.lastfm is not None
        assert config.lastfm.session_key == "oldkey"
        assert config.lastfm.username == "olduser"

    def test_noop_without_legacy_key(self, db: LibraryIndex) -> None:
        Config.write_defaults(db)
        assert migrate_lastfm_settings(db) is False
        assert db.get_session("lastfm") is None

    def test_store_failure_leaves_settings_for_next_start(
        self, db: LibraryIndex, mocker: MockerFixture
    ) -> None:
        self._seed(db)
        mocker.patch(
            "kamp_core.library.keyring.set_password",
            side_effect=keyring.errors.KeyringError("locked"),
        )
        assert migrate_lastfm_settings(db) is False  # must not raise

        assert db.get_setting("lastfm.session_key") == "oldkey"
        assert db.get_setting("lastfm.username") == "olduser"
        # Config still loads; scrobbling just stays off until it succeeds.
        assert Config.load(db).lastfm is None

    def test_config_load_never_touches_the_credential_store(
        self, db: LibraryIndex, mocker: MockerFixture
    ) -> None:
        self._seed(db)
        spy = mocker.spy(db, "set_session")
        Config.load(db)
        spy.assert_not_called()
        assert db.get_setting("lastfm.session_key") == "oldkey"


# ---------------------------------------------------------------------------
# first_run_setup / bandcamp_setup
# ---------------------------------------------------------------------------


class TestFirstRunSetup:
    def test_returns_config_with_user_values(
        self, db: LibraryIndex, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        inputs = iter(["~/staging", "~/lib"])
        monkeypatch.setattr("builtins.input", lambda _: next(inputs))
        config = Config.first_run_setup(db)
        assert "staging" in str(config.paths.watch_folder)
        assert "lib" in str(config.paths.library)

    def test_blank_input_uses_default(
        self, db: LibraryIndex, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr("builtins.input", lambda _: "")
        config = Config.first_run_setup(db)
        assert config.paths.watch_folder == Path("~/Music/staging").expanduser()
        assert config.paths.library == Path("~/Music").expanduser()

    def test_writes_all_defaults_to_db(
        self, db: LibraryIndex, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr("builtins.input", lambda _: "")
        Config.first_run_setup(db)
        settings = db.get_all_settings()
        # first_run_setup writes 2 path keys explicitly + all non-path defaults.
        assert len(settings) == len(_CONFIG_DEFAULTS) + 2

    def test_setup_then_load_round_trips(
        self, db: LibraryIndex, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        inputs = iter(["~/staging2", "~/lib2"])
        monkeypatch.setattr("builtins.input", lambda _: next(inputs))
        Config.first_run_setup(db)
        config = Config.load(db)
        assert "staging2" in str(config.paths.watch_folder)
        assert "lib2" in str(config.paths.library)


class TestBandcampSetup:
    def test_writes_format_and_poll_interval(
        self, db: LibraryIndex, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        Config.write_defaults(db)
        inputs = iter(["mp3-320", "60"])
        monkeypatch.setattr("builtins.input", lambda _: next(inputs))
        config = Config.bandcamp_setup(db)
        assert config.bandcamp is not None
        assert config.bandcamp.format == "mp3-320"
        assert config.bandcamp.poll_interval_minutes == 60


# ---------------------------------------------------------------------------
# config_show
# ---------------------------------------------------------------------------


class TestConfigShow:
    def test_includes_all_section_headers(self, db: LibraryIndex) -> None:
        Config.write_defaults(db)
        output = config_show(db)
        assert "[paths]" in output
        assert "[artwork]" in output
        assert "[library]" in output
        assert "[bandcamp]" in output
        assert "[ui]" in output
        # Last.fm credentials are in the session store, not config — no [lastfm] section.
        assert "[lastfm]" not in output
        # KAMP-589 removed the only musicbrainz key, so its section is gone too.
        assert "[musicbrainz]" not in output

    def test_includes_key_value_pairs(self, db: LibraryIndex) -> None:
        Config.write_defaults(db)
        output = config_show(db)
        assert "watch_folder" in output
        assert "min_dimension" in output

    def test_shows_updated_value_after_set(self, db: LibraryIndex) -> None:
        Config.write_defaults(db)
        config_set(db, "artwork.min_dimension", "500")
        output = config_show(db)
        assert "500" in output


# ---------------------------------------------------------------------------
# config_set
# ---------------------------------------------------------------------------


class TestConfigSet:
    def test_set_string_key(self, db: LibraryIndex) -> None:
        Config.write_defaults(db)
        # Use ~ so the path-validator accepts the value on Windows too —
        # `/new/staging` lacks a drive letter and is not absolute on Windows.
        config_set(db, "paths.watch_folder", "~/new/staging")
        assert db.get_setting("paths.watch_folder") == "~/new/staging"

    def test_set_int_key(self, db: LibraryIndex) -> None:
        Config.write_defaults(db)
        config_set(db, "artwork.min_dimension", "500")
        assert db.get_setting("artwork.min_dimension") == "500"

    def test_set_bool_key(self, db: LibraryIndex) -> None:
        # KAMP-587 re-adds bool config handling (removed in 589 when the last bool
        # key was deprecated); tagging.lastfm_genres is the new bool key.
        Config.write_defaults(db)
        config_set(db, "tagging.lastfm_genres", "true")
        assert db.get_setting("tagging.lastfm_genres") == "true"

    def test_set_bandcamp_genres_bool_key(self, db: LibraryIndex) -> None:
        Config.write_defaults(db)
        config_set(db, "tagging.bandcamp_genres", "false")
        assert db.get_setting("tagging.bandcamp_genres") == "false"

    def test_bool_wrong_value_raises_value_error(self, db: LibraryIndex) -> None:
        with pytest.raises(ValueError, match="requires true or false"):
            config_set(db, "tagging.lastfm_genres", "yes")

    def test_round_trip_load_after_set(self, db: LibraryIndex) -> None:
        Config.write_defaults(db)
        config_set(db, "paths.watch_folder", "~/round/trip")
        config = Config.load(db)
        # as_posix() always uses forward slashes — works on every platform.
        assert "round/trip" in config.paths.watch_folder.as_posix()

    def test_unknown_key_raises_key_error(self, db: LibraryIndex) -> None:
        with pytest.raises(KeyError, match="Unknown config key"):
            config_set(db, "paths.nonexistent", "x")

    def test_wrong_type_raises_value_error(self, db: LibraryIndex) -> None:
        with pytest.raises(ValueError, match="requires an integer"):
            config_set(db, "artwork.min_dimension", "not-an-int")

    def test_bandcamp_format_valid_value_succeeds(self, db: LibraryIndex) -> None:
        Config.write_defaults(db)
        config_set(db, "bandcamp.format", "flac")
        assert db.get_setting("bandcamp.format") == "flac"

    def test_bandcamp_format_invalid_value_raises(self, db: LibraryIndex) -> None:
        with pytest.raises(ValueError, match="Invalid value 'm5q'"):
            config_set(db, "bandcamp.format", "m5q")

    def test_bandcamp_format_error_lists_valid_choices(self, db: LibraryIndex) -> None:
        with pytest.raises(ValueError, match="mp3-v0"):
            config_set(db, "bandcamp.format", "bad")

    def test_ui_active_view_valid(self, db: LibraryIndex) -> None:
        Config.write_defaults(db)
        config_set(db, "ui.active_view", "now-playing")
        config = Config.load(db)
        assert config.ui.active_view == "now-playing"

    def test_ui_active_view_home_is_valid(self, db: LibraryIndex) -> None:
        Config.write_defaults(db)
        config_set(db, "ui.active_view", "home")
        config = Config.load(db)
        assert config.ui.active_view == "home"

    def test_ui_active_view_crate_is_valid(self, db: LibraryIndex) -> None:
        """Both allowlists must agree — server.py accepts the POST, config.py is
        what survives a restart."""
        Config.write_defaults(db)
        config_set(db, "ui.active_view", "crate")
        config = Config.load(db)
        assert config.ui.active_view == "crate"

    def test_ui_active_view_playlists_is_valid(self, db: LibraryIndex) -> None:
        """KAMP-795: Playlists is a top-level view that survives a restart."""
        Config.write_defaults(db)
        config_set(db, "ui.active_view", "playlists")
        config = Config.load(db)
        assert config.ui.active_view == "playlists"

    def test_ui_active_view_review_is_valid(self, db: LibraryIndex) -> None:
        """KAMP-846: Needs Review is a top-level view that survives a restart."""
        Config.write_defaults(db)
        config_set(db, "ui.active_view", "review")
        config = Config.load(db)
        assert config.ui.active_view == "review"

    def test_ui_sort_order_valid(self, db: LibraryIndex) -> None:
        Config.write_defaults(db)
        config_set(db, "ui.sort_order", "last_played")
        config = Config.load(db)
        assert config.ui.sort_order == "last_played"

    def test_ui_sort_dir_valid(self, db: LibraryIndex) -> None:
        Config.write_defaults(db)
        config_set(db, "ui.sort_dir", "desc")
        config = Config.load(db)
        assert config.ui.sort_dir == "desc"

    def test_deprecated_username_raises(self, db: LibraryIndex) -> None:
        with pytest.raises(KeyError, match="deprecated"):
            config_set(db, "bandcamp.username", "foo")

    def test_deprecated_cookie_file_raises(self, db: LibraryIndex) -> None:
        with pytest.raises(KeyError, match="deprecated"):
            config_set(db, "bandcamp.cookie_file", "/tmp/cookies.txt")

    def test_set_lastfm_username_raises_deprecated(self, db: LibraryIndex) -> None:
        with pytest.raises(KeyError, match="deprecated"):
            config_set(db, "lastfm.username", "newuser")

    def test_set_lastfm_session_key_raises_deprecated(self, db: LibraryIndex) -> None:
        with pytest.raises(KeyError, match="deprecated"):
            config_set(db, "lastfm.session_key", "newkey")

    def test_deprecated_trust_musicbrainz_raises(self, db: LibraryIndex) -> None:
        # KAMP-589: the trust-MusicBrainz option was removed; setting it hints.
        with pytest.raises(KeyError, match="deprecated"):
            config_set(db, "musicbrainz.trust-musicbrainz-when-tags-conflict", "true")

    def test_trust_musicbrainz_absent_from_key_types(self) -> None:
        assert (
            "musicbrainz.trust-musicbrainz-when-tags-conflict" not in _CONFIG_KEY_TYPES
        )

    def test_path_key_relative_raises(self, db: LibraryIndex) -> None:
        with pytest.raises(ValueError, match="requires an absolute path"):
            config_set(db, "paths.watch_folder", "relative/path")

    def test_path_key_dotdot_raises(self, db: LibraryIndex) -> None:
        with pytest.raises(ValueError, match="requires an absolute path"):
            config_set(db, "paths.watch_folder", "../escape")

    @pytest.mark.parametrize(
        "forbidden",
        (
            [
                r"C:\Windows",
                r"C:\Windows\System32",
                r"C:\Program Files",
                r"C:\Program Files (x86)",
                r"C:\ProgramData",
                r"C:\Users",
                "C:\\",
            ]
            if sys.platform == "win32"
            else [
                "/",
                "/etc",
                "/private/etc",
                "/System",
                "/usr",
                "/bin",
                "/Library",
                "/Applications",
            ]
        ),
    )
    def test_path_key_forbidden_root_raises(
        self, db: LibraryIndex, forbidden: str
    ) -> None:
        with pytest.raises(ValueError, match="not allowed"):
            config_set(db, "paths.watch_folder", forbidden)

    def test_path_key_tilde_accepted(self, db: LibraryIndex) -> None:
        Config.write_defaults(db)
        config_set(db, "paths.watch_folder", "~/Music/staging")
        assert db.get_setting("paths.watch_folder") == "~/Music/staging"

    def test_collection_mode_valid_values_accepted(self, db: LibraryIndex) -> None:
        Config.write_defaults(db)
        config_set(db, "bandcamp.collection_mode", "stream")
        assert db.get_setting("bandcamp.collection_mode") == "stream"
        config_set(db, "bandcamp.collection_mode", "download")
        assert db.get_setting("bandcamp.collection_mode") == "download"

    def test_collection_mode_invalid_value_raises(self, db: LibraryIndex) -> None:
        with pytest.raises(ValueError, match="Invalid value 'offline'"):
            config_set(db, "bandcamp.collection_mode", "offline")

    def test_collection_mode_default_is_download(self, db: LibraryIndex) -> None:
        Config.write_defaults(db)
        config = Config.load(db)
        assert config.bandcamp is not None
        assert config.bandcamp.collection_mode == "download"


class TestWriteSecretFile:
    """KAMP-744: daemon secrets are created 0600 with no world-readable window."""

    def test_returns_fresh_hex_token_and_writes_it(self, tmp_path: Path) -> None:
        path = tmp_path / "sub" / ".main-token"
        first = write_secret_file(path)
        assert path.read_text() == first
        assert len(first) == 64 and int(first, 16) >= 0
        second = write_secret_file(path)
        assert second != first
        assert path.read_text() == second

    @pytest.mark.skipif(
        sys.platform == "win32",
        reason="POSIX file-permission semantics (chmod / st_mode 0o600) do not "
        "apply on Windows; see KAMP-281 for Windows ACL hardening follow-up",
    )
    def test_file_is_owner_only(self, tmp_path: Path) -> None:
        path = tmp_path / ".main-token"
        path.write_text("old")
        path.chmod(0o644)
        write_secret_file(path)
        assert path.stat().st_mode & 0o777 == 0o600
