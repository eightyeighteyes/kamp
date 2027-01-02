"""Shared pytest fixtures.

Keep the test suite away from the developer's real state directory and macOS
keychain, give every test a credential store that actually works, and make
small real audio containers for tag round trips.
"""

from __future__ import annotations

import os
import shutil
import sqlite3
import struct
from pathlib import Path
from typing import Any, Callable, Iterator

import keyring
import keyring.errors
import pytest
from keyring.backend import KeyringBackend

from tests import isolated_home

# At import, not in a fixture: test modules import kamp during collection, and
# nothing above this line may import it either (KAMP-891).
_TEST_HOME = isolated_home.activate()

_SYNC_ENV = "KAMP_TEST_SQLITE_SYNCHRONOUS"


def pytest_unconfigure(config: pytest.Config) -> None:
    # Errors ignored: Windows cannot delete a database something still holds.
    shutil.rmtree(_TEST_HOME, ignore_errors=True)


def pytest_configure(config: pytest.Config) -> None:
    """Turn SQLite fsync off for the whole suite (KAMP-853).

    ``synchronous`` only affects power-loss durability, which no test exercises,
    and Windows CI paid ~20 ms per commit for it (python-windows test step
    ~700 s -> ~200 s in the KAMP-829 spike). It is an environment variable, set
    here rather than in a fixture, for two reasons: spawn workers inherit
    ``os.environ`` but not a monkeypatched function, and a session fixture
    cannot use ``monkeypatch``. ``LibraryIndex._make_conn`` reads it per
    connection and honours only the literal ``OFF``.
    """
    config.addinivalue_line(
        "markers",
        "sqlite_synchronous_full: leave SQLite at its build-default synchronous mode "
        "(no suite override) for this test "
        "(it inspects raw db/-wal bytes or the pragma itself)",
    )
    os.environ[_SYNC_ENV] = "OFF"


@pytest.fixture(autouse=True)
def sqlite_synchronous_off(
    request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch
) -> Iterator[None]:
    """Give the ~70 bare ``sqlite3.connect`` calls in the suite OFF too.

    The env override only reaches ``LibraryIndex``. Old-schema fixtures in
    test_library.py open raw connections and commit, and would still fsync.
    Tests marked ``sqlite_synchronous_full`` get neither the wrapper nor the
    env var, so they see exactly what production sees.
    """
    if request.node.get_closest_marker("sqlite_synchronous_full"):
        monkeypatch.delenv(_SYNC_ENV, raising=False)
        yield
        return

    real_connect = sqlite3.connect

    def connect(*args: Any, **kwargs: Any) -> sqlite3.Connection:
        conn = real_connect(*args, **kwargs)
        # Best effort and silent: the wrapper must stay transparent. A database
        # SQLite refuses to open (a read-only copy of a WAL file, say) fails on
        # its first statement, and a test that expects that failure to land on
        # *its* statement must still see it there.
        try:
            conn.execute("PRAGMA synchronous=OFF")
        except sqlite3.Error:
            pass
        return conn

    monkeypatch.setattr(sqlite3, "connect", connect)
    yield


@pytest.fixture
def ticking_clock(monkeypatch: pytest.MonkeyPatch) -> Callable[[], float]:
    """Make ``time.time()`` advance by one second per call, deterministically.

    A test that needs event B stamped strictly after event A must not rely on
    the wall clock: Windows' ``time.time()`` ticks every ~15.6 ms, and with
    fsync off (KAMP-853) consecutive writes share a tick. Returns the clock so
    a test can read the value of the next tick.
    """
    now = [1_000_000.0]

    def tick() -> float:
        now[0] += 1.0
        return now[0]

    monkeypatch.setattr("time.time", tick)
    return tick


class MemoryKeyring(KeyringBackend):
    """A keyring backend that round-trips, held in a dict for one test.

    keyring ships no in-memory backend, so this is the minimal one: the three
    calls ``LibraryIndex`` makes, with keyring's own "missing item" semantics
    (``None`` on read, ``PasswordDeleteError`` on delete).
    """

    priority = 1  # type: ignore[assignment]

    def __init__(self) -> None:
        super().__init__()
        self.store: dict[tuple[str, str], str] = {}

    def get_password(self, service: str, username: str) -> str | None:
        return self.store.get((service, username))

    def set_password(self, service: str, username: str, password: str) -> None:
        self.store[(service, username)] = password

    def delete_password(self, service: str, username: str) -> None:
        try:
            del self.store[(service, username)]
        except KeyError:
            raise keyring.errors.PasswordDeleteError(username) from None


@pytest.fixture(autouse=True)
def working_secret_store(monkeypatch: pytest.MonkeyPatch) -> Iterator[MemoryKeyring]:
    """Route every incidental ``set_session`` through a store that works.

    Before KAMP-750 the suite ran entirely on the plaintext fallback: the
    fixture below makes the real macOS keychain answer not-found, Linux CI has
    only keyring's ``fail`` backend, so ``set_session`` "succeeded" by writing
    plaintext into the DB. Now that it fails closed, that environment would
    make every login, sync and config test raise ``CredentialStorageError``.

    Both platform references in ``library`` are nulled so the keyring branch
    serves all three CI OSes identically. ``_mac_kc`` is deliberately NOT a
    fake by default: ``heal_plaintext_sessions`` switches on whenever it is
    non-None. Tests exercising the macOS or Windows branch patch
    ``kamp_core.library._mac_kc`` / ``_win_cred`` themselves, which takes
    precedence (mocker undoes its patches before this fixture tears down).

    Do NOT set ``KAMP_ALLOW_PLAINTEXT_CREDENTIALS`` here: that would put the
    default path out of reach of every test, recreating what KAMP-750 removed.
    """
    from kamp_core import library

    monkeypatch.setattr(library, "_mac_kc", None)
    monkeypatch.setattr(library, "_win_cred", None)
    monkeypatch.delenv("KAMP_ALLOW_PLAINTEXT_CREDENTIALS", raising=False)
    backend = MemoryKeyring()
    previous = keyring.get_keyring()
    keyring.set_keyring(backend)
    try:
        yield backend
    finally:
        keyring.set_keyring(previous)


# Security.framework entry points in kamp_core.macos_keychain. Patching at this
# level — rather than at get_password/set_password — leaves the module's own
# branch logic (DPC vs Login Keychain, status-code handling, the timeout
# wrapper) under test; only the syscall at the bottom is replaced.
_SECURITY_ENTRY_POINTS = (
    "_SecItemAdd",
    "_SecItemCopyMatching",
    "_SecItemUpdate",
    "_SecItemDelete",
)


@pytest.fixture(autouse=True)
def no_real_keychain(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Make the real macOS keychain answer "no such item" to every test.

    Before KAMP-749, nothing in a released build ever reached the Login
    Keychain, so these calls hit an *empty* store and returned
    errSecItemNotFound silently. Now that credentials actually land there, any
    test that reads one gets a modal SecurityAgent prompt instead: Login
    Keychain ACLs are binary-hash based (TASK-167), and the item the packaged
    app writes trusts that app's binary, not the dev interpreter running
    pytest. 17 tests reach this code via `get_session` -> `get_password`
    (test_main, test_syncer, test_diagnostics), none of them deliberately —
    they just build a Config or a Syncer.

    Unguarded that is three separate problems: the suite blocks on a dialog
    (bounded to 10s per call since KAMP-749, so it stalls rather than hangs),
    it asks the developer to hand their real Bandcamp credential to a test, and
    the result depends on whether they clicked Allow at some point in the past.

    errSecItemNotFound is the honest stand-in: it is what dev genuinely saw
    before, and it keeps every caller on the DB-fallback path the tests were
    written against. A test that wants keychain behaviour patches a higher-level
    seam (`_read_raw`, `get_password`) in its own body, which takes precedence
    over this fixture.
    """
    try:
        from kamp_core import macos_keychain
    except Exception:
        # Not macOS, or Security.framework unavailable — nothing to guard.
        yield
        return

    not_found = macos_keychain._ERR_SEC_ITEM_NOT_FOUND

    def _absent(*_args: object, **_kwargs: object) -> int:
        return not_found

    for name in _SECURITY_ENTRY_POINTS:
        if hasattr(macos_keychain, name):
            monkeypatch.setattr(macos_keychain, name, _absent)

    yield


_AUDIO_FIXTURES = Path(__file__).parent / "fixtures" / "audio"


def _write_fake_flac(path: Path) -> None:
    """A FLAC header with only a STREAMINFO block (mutagen reads and saves it)."""
    packed = (44100 << 44) | (1 << 41) | (15 << 36) | 44100
    info = struct.pack(">HH", 4096, 4096) + b"\x00" * 6 + struct.pack(">Q", packed)
    info += b"\x00" * 16
    path.write_bytes(b"fLaC" + bytes([0x80]) + len(info).to_bytes(3, "big") + info)


def _write_audio(path: Path) -> Path:
    """A small, tag-free, real container for *path*'s suffix.

    MP3 is the root CLAUDE.md fake (no MPEG frames); FLAC a bare STREAMINFO;
    OGG and M4A are 0.2 s of silence made once with ffmpeg and committed
    (``tests/fixtures/audio``), since mutagen can't create those containers
    and CI has no encoder. Real containers, so a tag write is a real write.
    """
    import mutagen.id3 as id3

    path.parent.mkdir(parents=True, exist_ok=True)
    suffix = path.suffix.lower()
    if suffix == ".mp3":
        path.write_bytes(b"\xff\xfb" * 64)
        id3.ID3().save(str(path))
    elif suffix == ".flac":
        _write_fake_flac(path)
    elif suffix in (".ogg", ".m4a"):
        shutil.copyfile(_AUDIO_FIXTURES / f"blank{suffix}", path)
    else:
        raise ValueError(f"no audio fixture for {suffix}")
    return path


@pytest.fixture
def make_audio() -> Callable[[Path], Path]:
    """``make_audio(path)`` writes a tag-free real container and returns it."""
    return _write_audio
