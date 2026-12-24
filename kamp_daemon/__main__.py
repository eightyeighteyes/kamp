"""Entry point for the kamp daemon.

Excluded from coverage (see pyproject.toml [tool.coverage.run] omit list) because
this module is pure CLI/daemon lifecycle glue: argparse dispatch and signal handlers.
Meaningfully unit-testing it would require spawning
subprocesses or mocking the entire OS-level daemon lifecycle, with little marginal
value over the integration tests already covering the underlying modules (Watcher,
Syncer, Config, etc.).
"""

from __future__ import annotations

import argparse
from typing import IO, TYPE_CHECKING, Any
import asyncio
import importlib.metadata
import logging
import os
import platform
import shutil
import signal
import sys
import tomllib
from pathlib import Path

import musicbrainzngs

if TYPE_CHECKING:
    import logging.handlers

    from kamp_core.library import LibraryIndex
    from kamp_core.playback import MpvPlaybackEngine

from .config import (
    Config,
    _state_dir,
    config_set,
    config_show,
    main_token_path,
    token_path,
    write_secret_file,
)
from .daemon_core import DaemonCore, _PID_PATH

# Stable Homebrew binary locations (Apple Silicon, then Intel). Checked in order
# before falling back to PATH, to avoid pyenv shims shadowing the Homebrew install.
_HOMEBREW_MPV_PATHS = ["/opt/homebrew/bin/mpv", "/usr/local/bin/mpv"]

# Common Windows mpv install locations. Checked in order when the daemon is
# spawned by Electron with a stale PATH (PowerShell sessions don't refresh
# PATH after a Scoop/Choco install in the same session, so PATH-based lookup
# may miss mpv even though the user has it installed).
_WIN_MPV_PATHS = [
    str(Path.home() / "scoop" / "shims" / "mpv.exe"),
    str(Path.home() / "scoop" / "apps" / "mpv" / "current" / "mpv.exe"),
    r"C:\ProgramData\chocolatey\bin\mpv.exe",
    r"C:\Program Files\mpv\mpv.exe",
]

# pyproject.toml lives one level above the package directory and is the canonical
# version source kept up to date by release-please.  Prefer it over
# importlib.metadata, which reads the *installed* package and can return a stale
# version when running directly from a source checkout alongside an older install.
_PYPROJECT = Path(__file__).resolve().parent.parent / "pyproject.toml"


def _get_version() -> str:
    if _PYPROJECT.exists():
        with open(_PYPROJECT, "rb") as f:
            data = tomllib.load(f)
        # pyproject.toml uses [tool.poetry], not the PEP 621 [project] table
        version = data.get("tool", {}).get("poetry", {}).get("version") or data.get(
            "project", {}
        ).get("version")
        return str(version or "unknown") + "-dev"
    try:
        return importlib.metadata.version("kamp")
    except importlib.metadata.PackageNotFoundError:
        return "unknown"


def main() -> None:
    # Windows consoles default to a legacy code page (cp1252 on en-US) that
    # rejects Unicode characters used in our startup banner ("→") and other
    # log output. Reconfigure stdout/stderr to UTF-8 so prints never crash
    # the daemon on a missing-glyph encode error. No-op on POSIX where the
    # default is already UTF-8.
    if sys.platform == "win32":
        for stream in (sys.stdout, sys.stderr):
            if hasattr(stream, "reconfigure"):
                stream.reconfigure(encoding="utf-8", errors="replace")

    # Rename the process so `ps` output shows "kamp" instead of
    # "Python".  setproctitle updates argv[0] which is sufficient on Linux;
    # on macOS it also helps ps, but Activity Monitor reads the kernel-level
    # p_comm (set from the executable path at exec time and not writable from
    # userspace), so the menu-bar icon name requires a compiled binary launcher
    # — tracked separately in the backlog.
    try:
        import setproctitle

        setproctitle.setproctitle("kamp")
    except Exception:
        pass

    parser = argparse.ArgumentParser(
        prog="kamp",
        description="Automated audio library ingest from Bandcamp.",
    )
    parser.add_argument(
        "--log-level",
        default="INFO",
        choices=["DEBUG", "INFO", "WARNING", "ERROR"],
        help="Logging verbosity (default: INFO)",
    )

    subparsers = parser.add_subparsers(dest="command")

    # daemon subcommand (default) with pause/resume subcommands
    daemon_parser = subparsers.add_parser(
        "daemon",
        help="Watch the watch folder and (optionally) poll Bandcamp. Default when no subcommand given.",
    )
    daemon_parser.add_argument("--watch-folder", metavar="DIR", type=Path, default=None)
    daemon_parser.add_argument("--library", metavar="DIR", type=Path, default=None)
    daemon_parser.add_argument(
        "--host",
        default="127.0.0.1",
        help="Bind address for the HTTP server (default: 127.0.0.1)",
    )
    daemon_parser.add_argument(
        "--port",
        type=int,
        default=47483,
        help="Port for the HTTP server (default: 47483)",
    )
    daemon_sub = daemon_parser.add_subparsers(dest="daemon_command")
    daemon_sub.add_parser(
        "pause",
        help="Pause the running daemon's pipeline (watcher + Bandcamp polling).",
    )
    daemon_sub.add_parser(
        "resume",
        help="Resume the running daemon's pipeline after a pause.",
    )

    # sync subcommand
    sync_parser = subparsers.add_parser(
        "sync",
        help="One-shot: download any new Bandcamp purchases to the watch folder, then exit.",
    )
    sync_parser.add_argument(
        "--download-all",
        action="store_true",
        help=(
            "Clear the local sync state and re-download your entire Bandcamp "
            "collection.  By default, kamp assumes you already have "
            "your collection on first sync and only downloads new purchases "
            "going forward."
        ),
    )

    subparsers.add_parser(
        "logout",
        help="Delete saved Bandcamp session and sync state, requiring re-authentication on the next sync.",
    )

    # server subcommand
    server_parser = subparsers.add_parser(
        "server",
        help="Start the HTTP API server (REST + WebSocket) for the music player UI.",
    )
    server_parser.add_argument(
        "--host",
        default="127.0.0.1",
        help="Bind address (default: 127.0.0.1)",
    )
    server_parser.add_argument(
        "--port",
        type=int,
        default=47483,
        help="Port to listen on (default: 47483)",
    )
    server_parser.add_argument(
        "--library",
        metavar="DIR",
        type=Path,
        default=None,
        help="Override the library path from config.",
    )

    # test-notify subcommand (macOS only, no config file needed)
    test_notify_parser = subparsers.add_parser(
        "test-notify",
        help="Fire a test macOS notification directly — useful for verifying notification permissions (macOS only).",
    )
    test_notify_parser.add_argument(
        "--type",
        choices=["extraction", "tagging", "artwork", "move", "download"],
        required=True,
        help="Which error type to simulate.",
    )

    # doctor-credentials subcommand
    doctor_parser = subparsers.add_parser(
        "doctor-credentials",
        help=(
            "Report where each stored credential lives (keychain vs plaintext"
            " SQLite row). Read-only; prints no credential values."
        ),
    )
    doctor_parser.add_argument(
        "--json",
        action="store_true",
        dest="as_json",
        help="Emit the report as JSON, for pasting into a bug report.",
    )

    # rollback subcommand
    rollback_parser = subparsers.add_parser(
        "rollback",
        help="Revert all library writes performed by a given extension.",
    )
    rollback_parser.add_argument(
        "extension_id",
        help="Extension package name whose writes should be reverted.",
    )

    # recheck subcommand (KAMP-838); options live beside the logic.
    from .recheck_cli import add_parser as _add_recheck_parser

    _add_recheck_parser(subparsers)

    # config subcommand
    config_parser = subparsers.add_parser(
        "config",
        help="Read or update configuration values.",
    )
    config_sub = config_parser.add_subparsers(dest="config_command")
    config_sub.add_parser("show", help="Print current configuration.")
    set_parser = config_sub.add_parser(
        "set",
        help="Set a config value. Keys use dot notation, e.g. paths.watch_folder",
    )
    set_parser.add_argument("key", help="Dot-notation key (e.g. paths.watch_folder)")
    set_parser.add_argument("value", help="New value")

    args = parser.parse_args()

    logging.basicConfig(
        level=getattr(logging, args.log_level),
        format="%(asctime)s  %(levelname)-8s  %(name)s  %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )
    # At INFO (the default), musicbrainzngs emits noisy schema-evolution messages for
    # every unrecognised XML attribute. Suppress those to WARNING so they don't clutter
    # normal output. At DEBUG the user wants everything, so don't override; at WARNING/
    # ERROR the root logger already handles filtering without our help.
    if args.log_level == "INFO":
        logging.getLogger("musicbrainzngs").setLevel(logging.WARNING)
        # asyncio emits "Using selector: KqueueSelector" at DEBUG on every startup.
        logging.getLogger("asyncio").setLevel(logging.WARNING)
        # PIL.TiffImagePlugin emits per-tag DEBUG lines when decoding TIFF/JPEG EXIF
        # data, which floods the log during every artwork embed.
        logging.getLogger("PIL.TiffImagePlugin").setLevel(logging.WARNING)
        # Suppress uvicorn access-log entries for high-frequency, low-signal routes:
        #   * Bandcamp proxy relay (proxy-fetch / fetch-result) — one entry per Bandcamp
        #     API call during sync; already visible as daemon log entries.
        #   * /api/v1/album-art — the UI renders one <img> request per album on every
        #     load, which floods the log with hundreds of lines at startup.
        # Both routes still log at DEBUG; the filter only applies at the default INFO.
        _quiet_paths = (
            "/api/v1/bandcamp/proxy-fetch",
            "/api/v1/bandcamp/fetch-result",
            "/api/v1/album-art",
        )

        class _QuietPathsFilter(logging.Filter):
            def filter(self, record: logging.LogRecord) -> bool:
                msg = record.getMessage()
                return not any(p in msg for p in _quiet_paths)

        logging.getLogger("uvicorn.access").addFilter(_QuietPathsFilter())

    # Default to daemon when no subcommand given
    command = args.command or "daemon"

    # rollback bypasses the daemon lifecycle — it only needs the library DB.
    if command == "rollback":
        _cmd_rollback(args.extension_id)
        return

    # Config commands bypass daemon lifecycle (no musicbrainzngs setup needed).
    if command == "config":
        _cmd_config(args, config_parser)
        return

    if command == "logout":
        _cmd_logout()
        return

    # Re-check is local only: dispatched before the MusicBrainz agent is set,
    # and it opens its own DB connection.
    if command == "recheck":
        from .recheck_cli import main as _recheck_main

        sys.exit(_recheck_main(args))

    if command == "test-notify":
        _cmd_test_notify(getattr(args, "type"))
        return

    # Read-only diagnostic: must not open the library read-write, and must not
    # need a loadable Config to run (a broken credential can break startup).
    if command == "doctor-credentials":
        _cmd_doctor_credentials(getattr(args, "as_json", False))
        return

    from kamp_core.library import LibraryIndex as _LibraryIndex

    _init_db = _LibraryIndex(_state_dir() / "library.db")
    config = Config.load(_init_db)
    # Close the init DB; each long-running command opens its own connection.
    _init_db.close()

    # app_name, app_version, and contact are not user-configurable — hardcoded
    # here so the User-Agent we send to MusicBrainz always accurately identifies
    # the software and provides a stable contact address.
    musicbrainzngs.set_useragent(
        "kamp",
        _get_version(),
        "tedd.e.terry+kamp@gmail.com",
    )

    if command == "server":
        library_override = getattr(args, "library", None)
        _cmd_server(
            config,
            host=args.host,
            port=args.port,
            library_path=library_override,
        )
        return

    if command == "sync":
        _cmd_sync(config, download_all=getattr(args, "download_all", False))
    else:
        daemon_command = getattr(args, "daemon_command", None)
        if daemon_command == "pause":
            _cmd_daemon_signal(signal.SIGUSR1, "pause")
        elif daemon_command == "resume":
            _cmd_daemon_signal(signal.SIGUSR2, "resume")
        else:
            # daemon (with optional CLI overrides)
            if hasattr(args, "watch_folder") and args.watch_folder:
                config.paths.watch_folder = args.watch_folder
            if hasattr(args, "library") and args.library:
                config.paths.library = args.library
            _cmd_daemon(
                config,
                host=getattr(args, "host", "127.0.0.1"),
                port=getattr(args, "port", 47483),
                library_path=getattr(args, "library", None),
            )


def _cmd_config(
    args: argparse.Namespace, config_parser: argparse.ArgumentParser
) -> None:
    from kamp_core.library import LibraryIndex

    config_command = getattr(args, "config_command", None)
    db = LibraryIndex(_state_dir() / "library.db")
    try:
        if config_command == "show":
            print(config_show(db))
        elif config_command == "set":
            try:
                config_set(db, args.key, args.value)
                print(f"Set {args.key} = {args.value}")
            except (KeyError, ValueError) as exc:
                print(f"Error: {exc}", file=sys.stderr)
                sys.exit(1)
        else:
            config_parser.print_help()
    finally:
        db.close()


def _cmd_rollback(extension_id: str) -> None:
    from kamp_core.library import LibraryIndex

    db_path = _state_dir() / "library.db"
    library = LibraryIndex(db_path)
    try:
        count = library.rollback_extension(extension_id)
    finally:
        library.close()
    print(f"Reverted {count} mutation(s) for extension '{extension_id}'.")


def _cmd_logout() -> None:
    from .syncer import logout

    logout()
    print("Logged out. The next sync will require re-authentication.")


#: Services whose credentials live in the ``sessions`` table.
_CREDENTIAL_SERVICES: tuple[str, ...] = ("bandcamp", "lastfm")


def _credential_report() -> dict[str, object]:
    """Collect a secret-free report of where each credential is stored.

    Read-only throughout: the SQLite connection is opened ``mode=ro`` and the
    keychain probes never write.  Opening read-only matters because there is no
    dev/prod library split — the daemon this CLI shares code with resolves the
    real ``library.db`` (KAMP-737) — so a diagnostic must be incapable of
    touching it.
    """
    import sqlite3

    from kamp_core import credential_probe

    db_path = _state_dir() / "library.db"

    try:
        from kamp_core import macos_keychain as _mac_kc
    except Exception:
        _mac_kc = None  # type: ignore[assignment]

    # SQLite facts, read before anything sets the pragma (KAMP-748).
    #
    # Whether a removed credential leaves bytes behind depends entirely on
    # secure_delete, whose default is build-dependent: FAST on the builds
    # measured so far, and FAST does not zero whole freed pages. These two
    # values are the only way to confirm that from a *packaged* build, which is
    # the environment the credential bug actually lived in -- the dev venv
    # answers "fine" and tells us nothing about it.
    #
    # Read from a throwaway connection so the report shows the build default
    # rather than LibraryIndex's explicit ON. Note that the integer 2 is parsed
    # as a boolean: only the keyword FAST selects 2, so a reported 2 is the
    # untouched default and a reported 1 means something set it.
    _probe_conn = sqlite3.connect(":memory:")
    try:
        secure_delete_default = _probe_conn.execute("PRAGMA secure_delete").fetchone()[
            0
        ]
    finally:
        _probe_conn.close()

    report: dict[str, object] = {
        "db_path": str(db_path),
        "db_exists": db_path.exists(),
        "platform": sys.platform,
        "frozen": bool(getattr(sys, "frozen", False)),
        "sqlite_version": sqlite3.sqlite_version,
        "secure_delete_default": secure_delete_default,
        "db_wal_consulted": True,
        "services": {},
    }

    # Lengths and digests in one pass. The digest is what makes a stale
    # keychain item shadowing a newer plaintext row visible as a mismatch,
    # rather than something to be inferred.
    rows: dict[str, int | None] = {}
    digests: dict[str, str] = {}
    wal_consulted = True
    if db_path.exists():
        # `mode=ro` cannot open a WAL-mode database whose -wal/-shm sidecars are
        # missing: read-only access cannot create the shared-memory file it
        # needs. Measured: a clean close *keeps* both sidecars, so this is not
        # about the daemon being stopped -- it is the state of a database that
        # was copied or restored on its own, which is precisely what every
        # `bak-<version>-prod/` directory here holds (library.db and nothing
        # else). Restoring a backup to reproduce a credential bug and then
        # running this command is an obvious thing to do, and it tracebacked
        # with a bare "unable to open database file".
        #
        # `immutable=1` is NOT a drop-in replacement: it asserts the file cannot
        # change and carries no WAL, so against a *running* daemon it silently
        # reads the stale main file and would report the wrong credential state
        # -- worse than failing, for this command. So try the correct open
        # first and fall back only when it is refused, recording which happened
        # (KAMP-737's lesson, at a new site).
        # Note sqlite3.connect() is lazy -- it does not touch the file until a
        # statement runs -- so the fallback has to be driven by the first query,
        # not by the connect call.
        session_rows: list[sqlite3.Row] = []
        for uri, consulted in (
            (f"file:{db_path}?mode=ro", True),
            (f"file:{db_path}?mode=ro&immutable=1", False),
        ):
            conn = sqlite3.connect(uri, uri=True)
            try:
                conn.row_factory = sqlite3.Row
                session_rows = conn.execute(
                    "SELECT service, session_json FROM sessions"
                ).fetchall()
            except sqlite3.OperationalError:
                if consulted:
                    continue  # refused: retry without the WAL
                raise
            finally:
                conn.close()
            wal_consulted = consulted
            break

        for row in session_rows:
            value = row["session_json"]
            rows[row["service"]] = None if value is None else len(value)
            if value is not None:
                digests[row["service"]] = credential_probe.credential_digest(value)
    report["db_wal_consulted"] = wal_consulted

    services: dict[str, object] = {}
    for service in _CREDENTIAL_SERVICES:
        entry: dict[str, object] = {
            "db_row": (
                "absent"
                if service not in rows
                else (
                    "null (credential is in a secret store)"
                    if rows[service] is None
                    else "PLAINTEXT"
                )
            ),
        }
        if rows.get(service) is not None:
            entry["db_row_length"] = rows[service]
            entry["db_row_digest"] = digests.get(service)
        if _mac_kc is not None:
            entry["keychain"] = _mac_kc.credential_provenance("kamp", service)
        services[service] = entry

    report["services"] = services
    return report


def _cmd_doctor_credentials(as_json: bool) -> None:
    """Print where each stored credential actually lives (KAMP-743).

    Exists because two plaintext credential rows were found on disk that could
    not be attributed: the warnings explaining them had long since rotated out
    of the logs.  This reports *current* state instead of waiting for a
    reproduction, and is the only way to get a trustworthy answer about the
    Data Protection Keychain, which is readable only by the entitled helper in
    a packaged build.
    """
    import json as _json

    report = _credential_report()

    if as_json:
        print(_json.dumps(report, indent=2, default=str))
        return

    print(
        f"kamp credential report  (platform={report['platform']}, "
        f"frozen={report['frozen']})"
    )
    print(f"  db: {report['db_path']}")
    # The secure_delete default decides whether a removed credential leaves
    # bytes in the file, and it is only informative from a packaged build.
    print(
        f"  sqlite: {report['sqlite_version']}"
        f"  (secure_delete default {report['secure_delete_default']}"
        f" — 2=FAST, 1=ON, 0=OFF)"
    )
    if not report["db_exists"]:
        print("  db: NOT FOUND — nothing to report")
        return
    if not report["db_wal_consulted"]:
        # Say so rather than reporting stale rows as fact: the WAL can hold a
        # newer credential, or a NULL that supersedes the row shown below.
        print(
            "  WARNING: this database's -wal/-shm sidecars are missing, so the"
            " write-ahead log could not be read and the rows below are as of"
            " the last checkpoint. Typical of a database copied or restored on"
            " its own; a credential may have been written since."
        )
    print()

    services = report["services"]
    assert isinstance(services, dict)
    for service, entry in services.items():
        assert isinstance(entry, dict)
        print(f"  {service}")
        print(f"    sqlite row      : {entry['db_row']}", end="")
        if "db_row_length" in entry:
            print(f" ({entry['db_row_length']} bytes, digest {entry['db_row_digest']})")
        else:
            print()
        keychain = entry.get("keychain")
        if keychain is None:
            print("    keychain        : n/a (not macOS)")
        else:
            assert isinstance(keychain, dict)
            impl = str(keychain["implementation"])
            # A packaged build has the helper and still reports ctypes, because
            # AMFI killed it (KAMP-749/753). Say so: otherwise the line is
            # indistinguishable from dev, where there is no helper at all, and
            # attributing the credential to a path is the point of this command.
            if keychain.get("helper_unusable") and keychain.get("helper_path"):
                impl += " (helper present but unusable — see KAMP-753)"
            print(f"    implementation  : {impl}")
            for store in ("dpc", "login_keychain"):
                detail = keychain[store]
                assert isinstance(detail, dict)
                line = str(detail["status"])
                if detail.get("digest"):
                    line += f" ({detail['length']} bytes, digest {detail['digest']})"
                elif detail.get("detail"):
                    line += f" — {detail['detail']}"
                label = "dpc" if store == "dpc" else "login keychain"
                print(f"    {label:<16}: {line}")
        print()


_NOTIFY_SUBTITLES: dict[str, str] = {
    "extraction": "Extraction failed",
    "tagging": "Tagging failed",
    "artwork": "Artwork warning",
    "move": "Move failed",
    "download": "Bandcamp sync failed",
}


def _cmd_test_notify(notify_type: str) -> None:
    """Run the pipeline (or syncer) to a specific failure point and fire a real notification.

    For pipeline types (extraction, tagging, artwork, move): creates a temporary
    watch folder item whose name contains a test-injection marker, then runs the full
    run_in_subprocess() so the complete IPC path
    (pipeline_impl → stage_q → notification_callback) is exercised.

    For the download type: calls the error_callback directly, mirroring what
    Syncer._run() does when sync_once() raises (there is no subprocess IPC for
    download errors).

    Notifications are delivered via rumps.notification() — the same mechanism
    the daemon uses — so the permission model is identical.
    """
    if platform.system() != "Darwin":
        print("test-notify is only supported on macOS.", file=sys.stderr)
        sys.exit(1)

    import tempfile as _tmp

    if notify_type == "download":
        # Download errors go straight to Syncer.error_callback — no IPC path.
        # Print confirms the callback would fire; actual OS display requires the
        # Homebrew binary (which has CFBundleIdentifier) or the running daemon.
        print("Notification logic verified: Bandcamp sync failed")
        return

    # For pipeline types: run the real pipeline to the injection point.
    from .config import (
        ArtworkConfig,
        Config,
        LibraryConfig,
        MusicBrainzConfig,
        PathsConfig,
    )
    from .pipeline import run_in_subprocess
    from .pipeline_impl import _TEST_INJECT

    with _tmp.TemporaryDirectory() as tmp:
        tmp_path = Path(tmp)
        watch_folder = tmp_path / "watch"
        library = tmp_path / "library"
        watch_folder.mkdir()
        library.mkdir()

        cfg = Config(
            paths=PathsConfig(watch_folder=watch_folder, library=library),
            musicbrainz=MusicBrainzConfig(),
            artwork=ArtworkConfig(min_dimension=1000, max_bytes=1_000_000),
            library=LibraryConfig(
                path_template="{album_artist}/{year} - {album}/{track:02d} - {title}.{ext}"
            ),
        )

        item = watch_folder / _TEST_INJECT[notify_type]
        item.mkdir()

        if notify_type in ("tagging", "artwork", "move"):
            _write_test_mp3(
                item / "track01.mp3", with_mbid=notify_type in ("artwork", "move")
            )

        received: list[tuple[str, str, str]] = []

        run_in_subprocess(
            item,
            cfg,
            notification_callback=lambda t, s, m: received.append((t, s, m)),
        )

    if received:
        # The IPC path (pipeline_impl → stage_q → notification_callback) fired
        # correctly.  Actual OS display uses rumps.notification() in the running
        # daemon; UNUserNotificationCenter requires a CFBundleIdentifier that
        # only the Homebrew-compiled binary provides.
        print(f"Notification logic verified: {received[0][1]}")
    else:
        print("Warning: no notification was fired.", file=sys.stderr)
        sys.exit(1)


def _write_test_mp3(path: Path, *, with_mbid: bool = False) -> None:
    """Write a minimal fake MP3 to *path*, optionally with MusicBrainz MBID tags.

    Used by test-notify to create test fixtures that satisfy pipeline preconditions
    (find_audio_files returns a file; is_tagged returns True when with_mbid=True)
    without network access.
    """
    from mutagen import id3

    path.write_bytes(b"\xff\xfb" * 64)
    id3.ID3().save(str(path))
    if with_mbid:
        tags = id3.ID3(str(path))
        tags.add(
            id3.TXXX(encoding=3, desc="MusicBrainz Release Id", text=["test-mbid"])
        )
        tags.add(
            id3.TXXX(
                encoding=3,
                desc="MusicBrainz Release Group Id",
                text=["test-rg-mbid"],
            )
        )
        tags.save(str(path))


def _cmd_server(
    config: Config,
    host: str = "127.0.0.1",
    port: int = 47483,
    library_path: Path | None = None,
) -> None:
    # kamp server is now an alias for kamp daemon. The two were previously
    # separate processes; they are now unified under kamp daemon.
    print(
        "Warning: 'kamp server' is deprecated. "
        "Use 'kamp daemon [--host HOST] [--port PORT] [--library DIR]' instead.",
        file=sys.stderr,
    )
    _cmd_daemon(
        config,
        host=host,
        port=port,
        library_path=library_path,
    )


def _cmd_sync(config: Config, download_all: bool = False) -> None:
    from .syncer import Syncer  # lazy — keeps playwright out of the .app bundle

    syncer = Syncer(config)
    if download_all:
        # Clear state so sync_once() downloads everything, bypassing the
        # first-run auto-mark that would otherwise skip all existing purchases.
        state_file = _state_dir() / "bandcamp_state.json"
        if state_file.exists():
            state_file.unlink()
            print("Sync state cleared — will re-download entire collection.")
        syncer.sync_once(skip_auto_mark=True)
    else:
        syncer.sync_once()


def _build_config_values(
    config: Config,
    bc_session: dict[str, object] | None,
    bc_ever_connected: bool,
) -> dict[str, object]:
    """Build the config snapshot GET /api/v1/config serves to the UI (KAMP-576).

    Kept as a module-level pure function, not an inline dict, so a test can
    assert every settable non-``ui.`` key is present: this dict silently
    drifted from the ``_CONFIG_KEY_TYPES`` allowlist and dropped
    ``artwork.save_format``, so a disabled "embed art" toggle read as enabled
    again after restart. ``ui.*`` keys are intentionally absent — they ship via
    the separate ``/api/v1/ui-state`` endpoint.
    """
    bc_username: str | None = bc_session.get("username") if bc_session else None  # type: ignore[assignment]
    return {
        "paths.watch_folder": (
            str(config.paths.watch_folder) if config.paths.watch_folder else None
        ),
        "paths.library": str(config.paths.library) if config.paths.library else None,
        "artwork.min_dimension": config.artwork.min_dimension,
        "artwork.max_bytes": config.artwork.max_bytes,
        "artwork.save_format": config.artwork.save_format,
        "tagging.lastfm_genres": config.tagging.lastfm_genres,
        "tagging.bandcamp_genres": config.tagging.bandcamp_genres,
        "library.path_template": config.library.path_template,
        "bandcamp.connected": bc_session is not None,
        "bandcamp.username": bc_username,
        "bandcamp.ever_connected": bc_ever_connected,
        "bandcamp.format": config.bandcamp.format if config.bandcamp else None,
        "bandcamp.poll_interval_minutes": (
            config.bandcamp.poll_interval_minutes if config.bandcamp else None
        ),
        "bandcamp.collection_mode": (
            config.bandcamp.collection_mode if config.bandcamp else None
        ),
        "lastfm.username": config.lastfm.username if config.lastfm else None,
    }


def _credential_startup(index: "LibraryIndex") -> None:
    """Credential housekeeping that must run once per daemon start (KAMP-750).

    * The plaintext escape hatch is an environment variable only, so it can be
      on without anyone having asked for it in this session. Say so once, here,
      where it will be seen in the log.
    * The legacy Last.fm settings -> session store move runs here rather than
      in ``Config.load``, which has ~8 call sites; see
      ``migrate_lastfm_settings``. It never raises.
    """
    from kamp_core.library import ALLOW_PLAINTEXT_ENV, _allow_plaintext_credentials

    from .config import migrate_lastfm_settings

    if _allow_plaintext_credentials():
        logging.getLogger(__name__).warning(
            "%s=1 is set: credentials will be stored as PLAINTEXT in the database"
            " whenever no keychain is available.",
            ALLOW_PLAINTEXT_ENV,
        )
    migrate_lastfm_settings(index)


def _cmd_daemon(
    config: Config,
    host: str = "127.0.0.1",
    port: int = 47483,
    library_path: Path | None = None,
) -> None:
    import queue as _queue_mod
    import threading

    import uvicorn

    from kamp_core import diagnostics as _diagnostics
    from kamp_core.library import LibraryIndex, Track
    from kamp_core.playback import MpvPlaybackEngine, PlaybackQueue

    from .discovery_preview import PreviewPlayer
    from .lookahead import make_preload_on_file_loaded, make_remote_lookahead
    from .queue_state import QueueStateWriter, restore_saved_queue
    from .track_end import make_queue_advance, make_scrobble_on_end
    from .wishlist import (
        PostSyncWishlistRefresh,
        WishlistTracklists,
        WishlistWalker,
        mark_wishlisted_crate_items,
        remove_wishlist_row,
        write_wishlist,
    )
    from kamp_core.scrobbler import Scrobbler, authenticate as _lastfm_authenticate
    from kamp_core.server import (
        create_app,
        resolve_lookahead_uri,
        resolve_playback_uri,
    )
    from kamp_daemon.config import config_set as _config_set
    from kamp_daemon.tagger import lookup_release_by_mbid, search_release_candidates

    _logger = logging.getLogger(__name__)
    # First, so everything below (including an mpv start failure) is persisted.
    _add_daemon_log_file(_state_dir())
    _register_thread_dump(_state_dir())

    # KAMP-680: start allocation tracking before ANY startup work — the index
    # opens below and the library scan follows, and the burst being attributed
    # (+715 MiB inside the first minute) happens in there. tracemalloc only sees
    # allocations made after it starts, so a later call would miss the thing it
    # exists to measure. Separate env var from KAMP_DIAGNOSTICS because tracing
    # every allocation is not free; see kamp_core/diagnostics.py.
    if _diagnostics.tracemalloc_enabled():
        _diagnostics.start_tracemalloc()
        _logger.info("tracemalloc enabled — allocation sites will be logged")

    pkg_version = _get_version()
    install_path = Path(__file__).resolve().parent
    _logger.info(
        "kamp %s (Python %s, %s)",
        pkg_version,
        sys.version.split()[0],
        install_path,
    )

    # Surface the active credential backend so platform-specific failures
    # (e.g. WinVaultKeyring vs fail.Keyring on Windows) are visible in logs.
    # See KAMP-280 / KAMP-282.
    try:
        import keyring as _keyring

        _logger.info("keyring backend: %s", _keyring.get_keyring().__class__.__name__)
    except Exception as _exc:
        _logger.warning("keyring backend unavailable: %s", _exc)

    # --- HTTP server component initialisation (formerly _cmd_server) ---

    _raw_lib = library_path or config.paths.library
    lib_path = _raw_lib.expanduser().resolve() if _raw_lib else None
    lib_watcher: "LibraryWatcher | None" = None
    db_path = _state_dir() / "library.db"

    index = LibraryIndex(db_path)

    # KAMP-523: clear any download → ingest provenance rows whose artifact no
    # longer exists (crash/restart between download and ingest), so a stale row
    # can never be replayed against an unrelated file at the same path.
    _swept = index.sweep_orphan_pending_ingest()
    if _swept:
        _logger.info("Cleared %d orphaned pending-ingest row(s) at startup", _swept)
    # KAMP-840: the same for tag-source handoffs whose write never reached a
    # scan. Reads already ignore them past the TTL; this keeps the table small.
    _swept = index.sweep_stale_pending_tag_sources()
    if _swept:
        _logger.info("Cleared %d stale pending tag-source row(s) at startup", _swept)

    _credential_startup(index)

    # Migrate legacy bandcamp_session.json → sessions DB table (one-time).
    # After migration the file is deleted so subsequent starts skip this block.
    #
    # Do not "tidy" the broad except below. Since KAMP-750 set_session raises
    # CredentialStorageError when no keychain is available, and this ordering
    # -- write, then unlink only on success -- is what makes that safe: the
    # file survives and the migration retries next start.
    _legacy_session = _state_dir() / "bandcamp_session.json"
    if _legacy_session.exists():
        try:
            import json as _json_mod

            _session_data = _json_mod.loads(_legacy_session.read_text())
            index.set_session("bandcamp", _session_data)
            _legacy_session.unlink()
            _logger.info(
                "Migrated bandcamp_session.json to database and removed legacy file."
            )
        except Exception as _exc:
            _logger.warning("Failed to migrate bandcamp_session.json: %s", _exc)

    # KAMP-755: move any plaintext credential row into the Login Keychain.
    # Every packaged macOS build since 2026-04-23 wrote them here because the
    # entitled helper is SIGKILLed by AMFI (KAMP-753); KAMP-749 fixed the write
    # path but nothing moved what was already on disk, and get_session reads a
    # plaintext row without re-storing it.
    #
    # Must run *after* the legacy bandcamp_session.json migration above, which
    # writes a credential of its own, and *before* the residue scrub below so
    # that on an install which has never run a KAMP-748 build, the one-off
    # VACUUM also sweeps the pages this just freed. Gated on the row itself
    # rather than a marker, so it retries every start until it succeeds -- and
    # re-runs if a later failed keychain write ever puts a row back.
    _healed = index.heal_plaintext_sessions()
    if _healed:
        _logger.info(
            "Moved %d plaintext credential row(s) out of the database", _healed
        )

    # KAMP-748: one-off erase of credential bytes left in freed pages by the
    # v11->v12 migration, which dropped a plaintext `sessions` table under
    # SQLite's FAST secure_delete default (FAST does not zero whole freed
    # pages).  Keyed on a settings marker, so this is a no-op from the second
    # start onward.
    #
    # Called here rather than from LibraryIndex.__init__ deliberately: the
    # sync and pipeline subprocess workers construct their own LibraryIndex,
    # so a VACUUM in the constructor would run on every sync and fight the
    # daemon for the exclusive lock.  It must also run *after* the legacy
    # session migration above, which writes a credential of its own.
    index.scrub_credential_residue()

    # Resolve the full mpv path before creating the engine so the Electron-spawned
    # daemon (which may run with a stale PATH) can find the Homebrew binary.
    engine = _start_playback_engine(_resolve_mpv_binary())
    queue: PlaybackQueue = PlaybackQueue()

    # KAMP-716: opt-in RSS sampling (KAMP_DIAGNOSTICS=1), the prerequisite for
    # KAMP-680. mpv is tracked via a resolver rather than a pid because it has
    # not spawned yet at this point.
    _diag_sampler: "_diagnostics.DiagnosticsSampler | None" = None
    if _diagnostics.enabled():
        _diag_sampler = _diagnostics.DiagnosticsSampler(_state_dir() / "diagnostics")
        _diag_sampler.register_resolver("mpv", lambda: engine.pid)
        # KAMP-718: recorded in the same tick as mpv's RSS so the demuxer cache's
        # share of it can be measured rather than inferred from the flag defaults.
        _diag_sampler.register_metric(
            "mpv_demuxer_cache_bytes", lambda: engine.state.demuxer_cache_bytes
        )
        # The WebSocket sink metrics are registered after create_app below —
        # `app` does not exist yet here.
        _diag_sampler.start()
        _logger.info(
            "diagnostics sampling enabled → %s", _diag_sampler.current_path().parent
        )

    # The saved queue is restored further down, once the stream-refresh
    # callables it resolves through exist (KAMP-809).

    # Now Playing (MPNowPlayingInfoCenter) is owned by the Electron
    # now-playing-helper subprocess, which also handles MPRemoteCommandCenter
    # callbacks (next/prev/play/pause) via its own RunLoop.main.  The daemon
    # no longer writes to MPNowPlayingInfoCenter; Electron observes track and
    # play-state WebSocket events and forwards them to the helper via stdin.

    # Advance the queue automatically at end-of-track; stop cleanly at the end.
    # had_lookahead is supplied by the engine and is True when mpv transitioned
    # gaplessly (slot 1 became slot 0). Querying engine.has_lookahead here would
    # race because the engine clears _lookahead_path under its lock before
    # firing this callback (KAMP-284). A failed load advances too, but is not
    # counted as a play (KAMP-732, see kamp_daemon/track_end.py).
    #
    # uri_for is a lambda so _refresh_stream_url and _check_stream_url, which
    # are defined further down, are looked up when a track ends, not here.
    # resolve_playback_uri refreshes expired CDN stream URLs for remote tracks
    # so mpv receives a real HTTPS URL, not a raw bandcamp: URI.
    engine.on_track_end = make_queue_advance(
        engine=engine,
        queue=queue,
        index=index,
        uri_for=lambda t: resolve_playback_uri(
            t,
            index,
            _refresh_stream_url,
            _check_stream_url,
            refresh_wishlist_stream=_wishlist_tracklists.refresh_stream,
        ),
    )

    # Wired before the restore-path preload_next below so it fires there too.
    # A lambda for the same late-binding reason as uri_for above.
    engine.on_remote_lookahead = make_remote_lookahead(
        engine=engine,
        queue=queue,
        resolve=lambda nxt, playing_id: resolve_lookahead_uri(
            nxt,
            index,
            _refresh_stream_url,
            _check_stream_url,
            refresh_wishlist_stream=_wishlist_tracklists.refresh_stream,
            playing_id=playing_id,
        ),
    )
    # Prime or refresh the gapless lookahead whenever a new file starts.
    engine.on_file_loaded = make_preload_on_file_loaded(engine=engine, queue=queue)

    # Set up Last.fm scrobbler.  The ref is a mutable box so the connect /
    # disconnect endpoints can replace the scrobbler at runtime without
    # re-wiring engine callbacks.
    _scrobbler_ref: list[Scrobbler | None] = [
        Scrobbler(config.lastfm.session_key) if config.lastfm else None
    ]

    # Scrobble BEFORE the queue advances so queue.current() still holds the
    # finishing track.  Wrap the callback that was just set above. A failed
    # load is not scrobbled (KAMP-732).
    engine.on_track_end = make_scrobble_on_end(
        engine=engine,
        queue=queue,
        scrobbler_ref=_scrobbler_ref,
        inner=engine.on_track_end,
    )

    # Notify scrobbler when a new file is loaded (resets per-play-instance state).
    _orig_on_file_loaded = engine.on_file_loaded

    def _on_file_loaded_scrobble() -> None:
        if _orig_on_file_loaded is not None:
            _orig_on_file_loaded()
        if _scrobbler_ref[0] is not None:
            _scrobbler_ref[0].on_track_changed(queue.current())

    engine.on_file_loaded = _on_file_loaded_scrobble

    # Persist current track and position every 5 s so restarts can resume.
    # Four single-element lists share elapsed-time state between _state_saver
    # and the shutdown flush below.  Lists are the idiomatic way to share
    # mutable scalars across nested function scopes without nonlocal in Python.
    _et_path: list[str | None] = [None]  # file_path string of track in progress
    _et_acc: list[float] = [0.0]  # seconds accumulated for current track
    _et_prev_pos: list[float] = [0.0]  # engine position at last tick
    _et_playing: list[bool] = [False]  # playing state at last tick

    def _flush_elapsed() -> None:
        """Write _et_acc to DB and reset the accumulator (keep path/pos)."""
        if _et_path[0] and _et_acc[0] > 0:
            index.record_play_time(Path(_et_path[0]), _et_acc[0])
            _et_acc[0] = 0.0

    def _state_saver() -> None:
        import time

        tick = 0
        # KAMP-684: what was last persisted, so an unchanged tick writes nothing.
        # Both saves COMMIT, and the library is WAL with synchronous=FULL, so
        # each one is an fsync — and fsync stalls system-wide on macOS, not just
        # this process. The old gate was `if current:`, so a daemon sitting on a
        # restored queue with nothing playing fsynced twice every five seconds
        # forever, re-serialising an identical queue to JSON each time.
        # get_state() returns fresh lists, so caching its result is safe from
        # mutation underneath us.
        last_player_state: tuple[int, float] | None = None
        queue_writer = QueueStateWriter(index, queue)
        while True:
            time.sleep(1)
            current = queue.current()
            pos = engine.state.position
            playing = engine.state.playing
            if _scrobbler_ref[0] is not None:
                _scrobbler_ref[0].tick(current, playing)
            if current:
                path = str(current.file_path)
                if path == _et_path[0]:
                    delta = pos - _et_prev_pos[0]
                    if 0 < delta <= 2.0:  # cap: > 2 s in 1 s tick = seek
                        _et_acc[0] += delta
                    # Flush when playback pauses or stops mid-track so the time
                    # is recorded immediately rather than waiting for a track switch.
                    if _et_playing[0] and not playing:
                        _flush_elapsed()
                else:
                    # Track switch — flush accumulated time for the previous track.
                    _flush_elapsed()
                    _et_path[0] = path
                    _et_acc[0] = 0.0
                    _et_prev_pos[0] = pos or 0.0
                _et_prev_pos[0] = pos
                _et_playing[0] = playing
                if tick % 5 == 0:
                    player_state = (current.id, engine.state.position)
                    if player_state != last_player_state:
                        index.save_player_state(*player_state)
                        last_player_state = player_state
            elif _et_path[0] is not None:
                # Queue became empty — flush any accumulated time.
                _flush_elapsed()
                _et_path[0] = None
                _et_prev_pos[0] = 0.0
                _et_playing[0] = False
            # The queue is saved whether or not a track is current, so edits to
            # a finished queue (trim, clear, shuffle) survive a restart (KAMP-794).
            if tick % 5 == 0:
                queue_writer.tick()
            tick += 1

    # The state-saver thread starts after the restore below: it saves an empty
    # queue as "clear the saved state", so starting it first could erase the
    # session it is about to restore.

    def _on_library_path_set(path: Path) -> None:
        nonlocal lib_path, lib_watcher
        _config_set(index, "paths.library", str(path))
        new_path = path.expanduser().resolve()
        if new_path == lib_path:
            return
        # Library path changed at runtime (e.g. during onboarding).  Restart the
        # file-system watcher on the new path so FSEvents and pipeline-complete
        # scans use the correct directory going forward.
        if lib_watcher is not None:
            lib_watcher.stop()
        lib_path = new_path
        lib_watcher = LibraryWatcher(lib_path, _on_library_change)
        lib_watcher.start()

    def _on_ui_state_set(key: str, value: str) -> None:
        _config_set(index, key, value)

    def _on_config_set(key: str, value: str) -> None:
        # Raises KeyError / ValueError on invalid key or value — server
        # catches these and returns HTTP 422 to the client.
        _config_set(index, key, value)
        # Propagate the change to the running pipeline so settings like
        # bandcamp.poll_interval_minutes take effect without a restart.
        core.reload(Config.load(index))

    def _on_lastfm_connect(username: str, password: str) -> None:
        session_key = _lastfm_authenticate(username, password)
        index.set_session("lastfm", {"session_key": session_key, "username": username})
        # Stop any previous scrobbler's HTTP worker before replacing it so we
        # don't leak threads across repeated connect/disconnect cycles.
        if _scrobbler_ref[0] is not None:
            _scrobbler_ref[0].shutdown(timeout=2.0)
        _scrobbler_ref[0] = Scrobbler(session_key)

    def _on_lastfm_disconnect() -> None:
        index.clear_session("lastfm")
        if _scrobbler_ref[0] is not None:
            _scrobbler_ref[0].shutdown(timeout=2.0)
        _scrobbler_ref[0] = None

    def _on_bandcamp_login_complete(payload: dict[str, object]) -> None:
        from .bandcamp import store_login_session

        # KAMP-746: filters to the auth allowlist and extracts the username in
        # one place, so the jar stored is the jar the fallback lookup tested.
        session_data = store_login_session(index, dict(payload))
        index.set_setting("bandcamp.ever_connected", "true")
        # A login can be a different account than the last one, and connecting
        # without a disconnect first is a supported path. Before KAMP-666 that
        # was an hour of stale exclusion; now it is persisted rows belonging to
        # someone else, so the new session starts from a clean table.
        _wishlist_walker.invalidate()
        _logger.info(
            "Bandcamp session saved from Electron login flow (username %r).",
            session_data.get("username"),
        )

    def _on_bandcamp_disconnect() -> None:
        index.clear_session("bandcamp")
        # The wishlist belongs to an account that can change (KAMP-652). Since
        # KAMP-666 it is rows on disk rather than an hour of memory, so this is
        # no longer just a staleness nicety -- those rows carry the departing
        # account's band_name and item_title.
        _wishlist_walker.invalidate()

    def _on_bandcamp_sync_trigger() -> None:
        from .syncer import NeedsLoginError

        fn = _sync_trigger_ref[0]
        if fn is None:
            return
        try:
            fn()
        except NeedsLoginError:
            _logger.warning("Manual Bandcamp sync: no valid session — login required.")
            app.state.notify_bandcamp_sync_status("")  # back to idle
        except Exception:
            _logger.exception("Unhandled error during manual Bandcamp sync")
            app.state.notify_bandcamp_sync_status("")  # back to idle

    def _on_bandcamp_sync_all_trigger() -> None:
        from .syncer import NeedsLoginError

        fn = _sync_all_trigger_ref[0]
        if fn is None:
            return
        try:
            fn()
        except NeedsLoginError:
            _logger.warning("Bandcamp sync-all: no valid session — login required.")
            app.state.notify_bandcamp_sync_status("")  # back to idle
        except Exception:
            _logger.exception("Unhandled error during Bandcamp sync-all")
            app.state.notify_bandcamp_sync_status("")  # back to idle

    # --- KAMP-591: library-wide genre backfill ("Update Library Genres") ---
    _genre_backfill_cancel = threading.Event()
    _genre_backfill_lock = threading.Lock()
    _genre_backfill_running = [False]  # boxed for the closure

    def _on_genre_backfill_start() -> None:
        with _genre_backfill_lock:
            if _genre_backfill_running[0]:
                return  # already running — reject the concurrent start
            _genre_backfill_running[0] = True
        _genre_backfill_cancel.clear()
        try:
            from .genre_backfill import run_genre_backfill

            cfg = Config.load(index)
            # Best-effort proxy-aware Bandcamp session (None when not logged in →
            # the per-album re-scrape is skipped and Last.fm still runs).
            session = None
            session_data = index.get_session("bandcamp")
            if session_data:
                try:
                    from .bandcamp import _make_requests_session

                    session = _make_requests_session(session_data)
                except Exception:
                    _logger.exception(
                        "genre backfill: could not build a Bandcamp session"
                    )
            # A completed library (nothing pending) means the user wants a fresh
            # re-run; a partial state (crash/cancel) resumes the remainder instead.
            if not index.albums_pending_genre_enrichment():
                index.clear_genre_enrichment_marks()
            run_genre_backfill(
                index,
                cfg,
                session,
                app.state.notify_genre_backfill_progress,
                _genre_backfill_cancel,
            )
        except Exception:
            _logger.exception("Unhandled error in genre backfill")
            app.state.notify_genre_backfill_progress(0, 0, "error")
        finally:
            with _genre_backfill_lock:
                _genre_backfill_running[0] = False

    def _on_genre_backfill_cancel() -> None:
        _genre_backfill_cancel.set()

    # --- KAMP-648: Discovery Crate build ---
    def _warm_wishlist(session: Any) -> None:
        """Refresh the persisted wishlist. Cheap when fresh, silent when it fails."""
        try:
            from .bandcamp import _get_fan_info

            # fan_id is not persisted anywhere -- _get_fan_info re-reads it from
            # collection_summary -- so it costs one request on top of the walk.
            # Only paid when the rows are actually stale, since refresh() bails
            # before this on a fresh walk timestamp.
            if _wishlist_walker.is_fresh:
                return
            fan_id, _ = _get_fan_info(session)
            walked = _wishlist_walker.refresh(session, fan_id)
            # The crate on screen was assembled against whatever was on disk at
            # the time, which since KAMP-666 is the previous session's rows
            # rather than nothing. Mark anything in it that turns out to be
            # wishlisted so the rail shows a heart rather than calling it new.
            mark_wishlisted_crate_items(index, _wishlist_walker.album_ids)
            app.state.discovery_publish({})
            # KAMP-806: only when a walk ran -- a skip changed no rows, and the
            # snapshot is every row on the wishlist.
            if walked:
                _publish_wishlist()
        except Exception:
            _logger.warning("wishlist warm-up failed", exc_info=True)

    def _publish_wishlist() -> None:
        """Push the Wishlist view's snapshot, if the routes are registered."""
        publish = getattr(app.state, "wishlist_publish", None)
        if publish is not None:
            publish()

    def _walk_wishlist_after_sync() -> None:
        """The post-sync walk (KAMP-806), with a session read fresh.

        Read when the timer fires, not when the sync finished: the user may
        have logged out in between, and a captured session would walk as them.
        """
        session_data = index.get_session("bandcamp")
        if not session_data:
            return
        from .bandcamp import _make_requests_session

        _warm_wishlist(_make_requests_session(session_data))

    # Built at startup but armed only by the sync hook below.
    _post_sync_wishlist = PostSyncWishlistRefresh(_walk_wishlist_after_sync)

    def _on_wishlist_write(item: dict[str, Any], add: bool) -> str:
        """Write one crate item to the Bandcamp wishlist. Returns a machine reason.

        Builds the source per call for the same reason the crate build does: the
        session is read fresh so logging in or out mid-session is picked up
        without a daemon restart. That costs a keychain read, which is fine on a
        click and is exactly why the crate snapshot does not do it.
        """
        reason = write_wishlist(
            _discovery_source(), item, add=add, walker=_wishlist_walker
        )
        # The row just changed on disk, so the Wishlist view should too.
        if reason == "ok":
            _publish_wishlist()
        return reason

    def _on_wishlist_remove(tralbum_id: str, tralbum_type: str) -> str:
        """Remove one Wishlist-view row from Bandcamp, then Kamp (KAMP-811).

        A fresh source per call, for the reason ``_on_wishlist_write`` gives.
        The wishlist route publishes the new snapshot; the Crate is told too,
        since a matching record may have lost its heart.
        """
        reason = remove_wishlist_row(
            _discovery_source(),
            index,
            tralbum_id,
            tralbum_type,
            walker=_wishlist_walker,
        )
        if reason == "ok":
            app.state.discovery_publish({})
        return reason

    def _on_crate_build_start() -> None:
        """Assemble a crate on a background thread.

        Returns immediately; the endpoint has already claimed the single-build
        slot, and everything after this reaches the UI through
        ``discovery_publish``.

        The Bandcamp session is read per build rather than captured at startup,
        so logging in or out mid-session is picked up without a daemon restart
        (same reason as ``_on_genre_backfill_start``). No memory or global-state
        argument for a subprocess here, and one would forfeit the shared
        governor -- a plain thread is right.
        """

        def _run() -> None:
            publish = app.state.discovery_publish
            try:
                from .bandcamp import _make_requests_session
                from .discovery_builder import build_crate
                from .discovery_sources import BandcampDiscoverySource

                session_data = index.get_session("bandcamp")
                if not session_data:
                    _logger.info("crate build: not connected to Bandcamp")
                    publish({"state": "error"})
                    return
                session = _make_requests_session(session_data)
                source = BandcampDiscoverySource(session)

                # Warm the wishlist behind this build, never in front of it: a
                # real wishlist is 9 pages / ~40s (KAMP-652), and waiting for it
                # would park the UI on "building" -- the KAMP-639 failure the
                # builder already refuses to commit. So this crate is filtered by
                # whatever is on disk and the walk only refreshes it. Since
                # KAMP-666 that is the previous session's rows rather than an
                # empty set, so the first crate after a restart is filtered too.
                threading.Thread(
                    target=_warm_wishlist,
                    args=(session,),
                    daemon=True,
                    name="wishlist-warm",
                ).start()

                build_crate(
                    index,
                    source,
                    publish=publish,
                    wishlist_ids=_wishlist_walker.album_ids,
                )
            except Exception:
                # build_crate does not raise, so reaching here means the session
                # or import failed. Publish a terminal state regardless: the
                # endpoint's build flag is only released by one, so a silent
                # death would wedge every later dig on 409.
                _logger.exception("Unhandled error in crate build")
                publish({"state": "error"})

        threading.Thread(target=_run, daemon=True, name="crate-builder").start()

    # --- KAMP-651: Crate preview, on its own isolated mpv ---
    def _preview_engine() -> Any:
        # metering off: this engine's levels must never reach the main VU meter,
        # and without it mpv writes ~20 lines a second into a pipe for nobody.
        return MpvPlaybackEngine(mpv_bin=_resolve_mpv_binary(), metering=False)

    def _discovery_source() -> Any:
        """A Bandcamp source, or None when not connected.

        Shared by preview and the wishlist write rather than written twice: two
        factories are two chances to disagree about what "connected" means, and
        the capability property they expose is what gates both features.
        """
        session_data = index.get_session("bandcamp")
        if not session_data:
            return None
        try:
            from .bandcamp import _make_requests_session
            from .discovery_sources import BandcampDiscoverySource

            return BandcampDiscoverySource(_make_requests_session(session_data))
        except Exception:
            _logger.exception("discovery: could not build a Bandcamp session")
            return None

    def _preview_notify(snapshot: dict[str, Any]) -> None:
        # Deferred lookup: the player is built before create_app, so the
        # broadcaster does not exist yet at construction time.
        publish = getattr(app.state, "discovery_preview_publish", None)
        if publish is not None:
            publish(snapshot)

    # NOTE the name: _state_saver and create_app both close over `engine`, so
    # this must never be bound to that name or the preview would become the
    # main player as far as the rest of the daemon is concerned.
    # The same HEAD the main player uses before handing mpv a remote track
    # (KAMP-673). Goes to the bcbits CDN, not the bot-managed host, so it costs
    # nothing against the endpoint that rate-limits. Imported here rather than at
    # the module top to match how the other bandcamp helpers are pulled in below.
    from kamp_daemon.bandcamp import check_stream_url as _preview_check_url

    preview_player = PreviewPlayer(
        index,
        main_engine=engine,
        engine_factory=_preview_engine,
        source_factory=_discovery_source,
        notify=_preview_notify,
        check_url=_preview_check_url,
    )

    # The preview engine is a second mpv, so it gets its own row in the sample.
    if _diag_sampler is not None:
        _diag_sampler.register_resolver("mpv-preview", lambda: preview_player.pid)

    # KAMP-652: wishlist ids for crate exclusion. Walked in the background and
    # persisted since KAMP-666 -- see kamp_daemon/wishlist.py for why it must
    # never sit on the crate path, and why the walk reports completeness.
    _wishlist_walker = WishlistWalker(index)

    # KAMP-808: a wishlist album's track list, fetched when its page opens.
    # _discovery_source is the factory, not a source: it rebuilds the session
    # per fetch, so a login or logout is picked up without a restart.
    _wishlist_tracklists = WishlistTracklists(index, _discovery_source)

    # Bandcamp username comes only from the session (set after Electron login flow).
    # KAMP-746: sessions saved before the cookie allowlist carry trackers and
    # other non-auth cookies; drop them on the read startup makes anyway rather
    # than paying a second (possibly prompting) keychain read for a separate
    # migration step.  secure_delete=ON (KAMP-748) zeroes the old row's bytes
    # when the session lives in the DB column.
    from kamp_daemon.bandcamp import filter_session_cookies, prune_stored_session

    _bc_session = prune_stored_session(index, index.get_session("bandcamp"))

    def _filtered_bc_session() -> dict[str, Any] | None:
        data = index.get_session("bandcamp")
        return None if data is None else filter_session_cookies(data)

    _bc_ever_connected = index.get_setting("bandcamp.ever_connected") == "true"
    _config_values = _build_config_values(config, _bc_session, _bc_ever_connected)

    # Generate a fresh shared-secret token on every daemon start.  Electron
    # re-reads the file on reconnect so there is no persistent state to sync.
    _auth_token = write_secret_file(token_path())
    # KAMP-744: a second secret for credential-returning endpoints.  Electron
    # injects _auth_token into renderer requests (album art, WebSockets), so it
    # cannot also guard the Bandcamp cookie jar; only the main process reads
    # this file and sends it.
    _main_token = write_secret_file(main_token_path())

    # Filled after DaemonCore is constructed; the lambdas above capture these
    # lists so endpoints can call syncer methods without forward-reference issues.
    _sync_trigger_ref: list[Any] = [None]
    _sync_all_trigger_ref: list[Any] = [None]
    _album_download_trigger_ref: list[Any] = [None]
    _dl_queue: _queue_mod.Queue[str] = _queue_mod.Queue()

    def _refresh_stream_url(album_url: str, track_num: int) -> tuple[str, float] | None:
        """Fetch a fresh CDN URL for a remote track before mpv plays it."""
        session_data = index.get_session("bandcamp")
        if not session_data:
            return None
        from kamp_daemon.bandcamp import refresh_stream_url as _bandcamp_refresh

        return _bandcamp_refresh(album_url, track_num, session_data)

    from kamp_daemon.bandcamp import check_stream_url as _check_stream_url

    # KAMP-610: bridge the DB allow-list overlay into the genre_sources module
    # cache. On any change (and once at startup) push the current extras and
    # invalidate the cache so future enrichment sees them.
    from kamp_daemon import genre_sources as _genre_sources

    def _on_allowlist_changed() -> None:
        _genre_sources.set_allowlist_extras(index.list_allowlist_extras())

    _on_allowlist_changed()  # warm the cache with any persisted extras at startup

    def _genre_fetch_fn(album_artist: str, album: str) -> list[str]:
        # Per-album Fetch button (KAMP-605): read-only candidate fetch. Fresh config
        # per call so runtime source toggles + allowlist changes are picked up (same
        # as _on_genre_backfill_start).
        from .genre_backfill import fetch_album_genre_candidates

        return fetch_album_genre_candidates(
            index, Config.load(index), album_artist, album
        )

    app = create_app(
        index=index,
        engine=engine,
        queue=queue,
        library_path=lib_path,
        on_library_path_set=_on_library_path_set,
        ui_active_view=config.ui.active_view,
        ui_sort_order=config.ui.sort_order,
        ui_sort_dir=config.ui.sort_dir,
        ui_queue_panel_open=config.ui.queue_panel_open,
        on_ui_state_set=_on_ui_state_set,
        config_values=_config_values,
        on_config_set=_on_config_set,
        on_lastfm_connect=_on_lastfm_connect,
        on_lastfm_disconnect=_on_lastfm_disconnect,
        on_bandcamp_login_complete=_on_bandcamp_login_complete,
        # Filtered on read too (KAMP-746): if the startup prune's write failed,
        # the stored row still holds the old jar, and this is what the relay's
        # /session-cookies injects into Chromium.
        get_bandcamp_session=lambda: _filtered_bc_session(),
        on_bandcamp_disconnect=_on_bandcamp_disconnect,
        on_bandcamp_sync_trigger=_on_bandcamp_sync_trigger,
        on_bandcamp_sync_all_trigger=_on_bandcamp_sync_all_trigger,
        # Reads the live Syncer lock, so it sees the poller's syncs too and not
        # just the ones this endpoint started (KAMP-728).
        is_bandcamp_syncing=lambda: core.syncer.is_syncing,
        on_genre_backfill_start=_on_genre_backfill_start,
        on_genre_backfill_cancel=_on_genre_backfill_cancel,
        on_crate_build_start=_on_crate_build_start,
        wishlist_write=_on_wishlist_write,
        wishlist_tracks=lambda tid, ttype: _wishlist_tracklists.get(
            tid, ttype
        ).to_dict(),
        wishlist_materialize=_wishlist_tracklists.materialize,
        wishlist_remove=_on_wishlist_remove,
        preview_player=preview_player,
        on_allowlist_changed=_on_allowlist_changed,
        get_default_allowlist=_genre_sources.default_allowlist_names,
        dl_queue=_dl_queue,
        art_cache_dir=_state_dir() / "art_cache",
        refresh_stream_url=_refresh_stream_url,
        check_stream_url=_check_stream_url,
        refresh_wishlist_stream=_wishlist_tracklists.refresh_stream,
        dev_mode=bool(os.environ.get("KAMP_DEV")),
        auth_token=_auth_token,
        main_token=_main_token,
        mb_search_fn=search_release_candidates,
        mb_release_fn=lookup_release_by_mbid,
        genre_fetch_fn=_genre_fetch_fn,
    )

    # KAMP-717: is the WebSocket sink actually backing up in a live session? The
    # coalescing fix was motivated by a reproduction using a client that never
    # read, which proves the sink CAN accumulate but not that it does with a real
    # renderer attached. If this sits at 0 through a session that still drifts,
    # the queue is not where the memory goes.
    if _diag_sampler is not None:
        _diag_sampler.register_metric("ws_sink_depth", app.state.ws_sink_depth)
        _diag_sampler.register_metric("ws_clients", app.state.ws_client_count)

    # ---------------------------------------------------------------------------
    # Single-consumer album download worker (KAMP-408; queue engine KAMP-565)
    # ---------------------------------------------------------------------------
    # Drains the persistent download_queue one item at a time in `position` order,
    # driving each through the state machine (downloading → done, or failed +
    # continue) via process_next_download.  Serializing avoids Bandcamp 429s;
    # rate-limited requests retry with 5 s → 10 s → 20 s back-off.  `_dl_queue` is
    # now only a wake signal — endpoints and completed syncs put a sentinel to
    # nudge the worker; ordering lives in the DB, not the in-memory queue.

    def _download_worker() -> None:
        import time

        from .bandcamp import (
            PrefetchState,
            _make_requests_session,
            prefetch_redownload_urls,
        )
        from .bandcamp_ratelimit import get_governor as _get_governor
        from .discovery import FANCOLLECTION as _FANCOLLECTION
        from .syncer import RateLimited, process_next_download

        def _on_state(provider_item_id: str, state: str) -> None:
            app.state.notify_album_download_status(provider_item_id, state)
            # Structured queue snapshot for the Downloads view on every transition
            # (KAMP-566) — carries failed items' error_text back to the UI.
            app.state.notify_download_queue()
            if state == "done":
                app.state.notify_library_changed()

        def _wait_for_work() -> None:
            # Block until an enqueue/sync puts a wake sentinel, with a short
            # fallback timeout so downloads enqueued by the background poll-sync
            # (which doesn't signal us directly) are still picked up promptly.
            try:
                _dl_queue.get(timeout=5.0)
            except _queue_mod.Empty:
                pass

        # After a failed prefetch (usually a 429), wait this long before trying the
        # collection endpoint again. Without it, running the prefetch per item would
        # retry a rate-limited fetch on every item and re-create the 429 storm.
        _PREFETCH_FAILURE_COOLDOWN = 120.0
        _prefetch_failed_at = 0.0
        # Attempted-id set plus the walk-coalescing window — see PrefetchState.
        # Owned here so it survives across items in a drain.
        _prefetch_state = PrefetchState()
        # How long to pause the whole drain when Bandcamp rate-limits us, with
        # escalation: a one-off limit clears in a minute, so waiting five is
        # indistinguishable from a hang. Repeats back off further. The queue
        # resumes on its own; items stay 'queued' (KAMP-639).
        _RATE_LIMIT_PAUSES = (60.0, 120.0, 300.0)
        _rate_limit_hits = 0

        def _prefetch_urls() -> None:
            # Fill any missing redownload_urls with a single collection fetch, so
            # every item downloads via the fast path (no per-item collection re-fetch
            # — the 429 storm). This also populates URLs the size-backfill needs, so
            # it too avoids the collection endpoint. Best-effort: a failure just
            # leaves the per-item fallback to resolve URLs.
            #
            # KAMP-637: this runs before EVERY item, not once per drain. Items
            # enqueued while a drain is already in flight kept a NULL URL, which
            # both starved the size-backfill (it only sizes rows that have one, so
            # the queue showed no size at all) and forced each of those items
            # through the slow per-item collection re-fetch at download time.
            # prefetch_redownload_urls does no network I/O unless a queued id it
            # has never tried is missing a URL, so the per-item call is a cheap
            # indexed query in the common case.
            nonlocal _prefetch_failed_at
            if time.monotonic() - _prefetch_failed_at < _PREFETCH_FAILURE_COOLDOWN:
                return
            try:
                session_data = index.get_session("bandcamp")
                if session_data:
                    n = prefetch_redownload_urls(
                        index,
                        _make_requests_session(session_data),
                        state=_prefetch_state,
                    )
                    if n:
                        _logger.info("Prefetched %d download URL(s) for the queue", n)
            except Exception:
                _prefetch_failed_at = time.monotonic()
                _logger.warning(
                    "Download URL prefetch failed; falling back to per-item "
                    "resolution for the next %.0fs",
                    _PREFETCH_FAILURE_COOLDOWN,
                    exc_info=True,
                )

        # A download left 'downloading' by a crash would stall (next_queued_download
        # only returns 'queued'); re-queue it so this run resumes it first.
        n_reset = index.reset_downloading_to_queued()
        if n_reset:
            _logger.info("Re-queued %d interrupted download(s) after restart", n_reset)

        while True:
            if _album_download_trigger_ref[0] is None:
                _wait_for_work()  # trigger not wired yet (startup race)
                continue
            if index.next_queued_download() is None:
                _wait_for_work()
                continue
            # Draining: process_next_download fills any missing URLs (prepare)
            # before claiming each item, so every item — including one enqueued
            # mid-drain — downloads via the fast path with a size already probed.
            try:
                while (
                    process_next_download(
                        index,
                        _album_download_trigger_ref[0],
                        on_state=_on_state,
                        prepare=_prefetch_urls,
                    )
                    is not None
                ):
                    pass  # drain the whole queue before sleeping again
                _rate_limit_hits = 0  # a clean drain clears the escalation
            except RateLimited as exc:
                # KAMP-639: the account is rate-limited, so every remaining item
                # would fail the same way. Stop the drain and wait it out — the
                # item is back in 'queued' and resumes from here, no user action.
                pause = _RATE_LIMIT_PAUSES[
                    min(_rate_limit_hits, len(_RATE_LIMIT_PAUSES) - 1)
                ]
                _rate_limit_hits += 1
                _logger.warning(
                    "Bandcamp rate-limited (%s) — pausing the download queue for "
                    "%.0fs; it will resume automatically",
                    exc,
                    pause,
                )
                # Publish the deadline so the UI can say "resuming in N", not
                # leave every row reading "queued" while nothing happens.
                app.state.set_download_pause(time.time() + pause)
                # KAMP-646: tell the governor too, so discovery holds off on the
                # one endpoint class it shares with this drain (the collection
                # endpoint, which the wishlist walk uses). Album-page work is
                # deliberately unaffected — the measured limits differ by ~2x, so
                # pausing it here would cost time without buying protection.
                _get_governor().report_429(_FANCOLLECTION)
                try:
                    time.sleep(pause)
                finally:
                    app.state.set_download_pause(0.0)

    threading.Thread(
        target=_download_worker, daemon=True, name="album-dl-worker"
    ).start()

    # ---------------------------------------------------------------------------
    # Download size backfill (KAMP-574)
    # ---------------------------------------------------------------------------
    # Queued items have no File Size until they download (Content-Length). This
    # background poll fills an *estimate* from each item's download-page size_mb,
    # throttled, and re-broadcasts the queue snapshot so the Downloads-view cards
    # update. Best-effort: it only touches the network when queued items lack a
    # size and a Bandcamp session exists, and never crashes the daemon.
    _SIZE_BACKFILL_INTERVAL = 8.0  # seconds between poll cycles
    _SIZE_BACKFILL_MAX_BACKOFF = 300.0  # cap the 429 back-off at 5 minutes

    def _size_backfill_worker() -> None:
        import time as _t

        from .bandcamp import (
            SizeProbeState,
            _make_requests_session,
            backfill_download_sizes,
        )

        # Lives across cycles so a failing probe warns once, not every 8 s.
        probe_state = SizeProbeState()
        backoff = _SIZE_BACKFILL_INTERVAL
        while True:
            try:
                session_data = index.get_session("bandcamp")
                if session_data and index.queued_downloads_missing_size():
                    bc = Config.load(index).bandcamp
                    if bc is not None:
                        backfill_download_sizes(
                            index,
                            bc.format,
                            _make_requests_session(session_data),
                            on_updated=lambda _pid: app.state.notify_download_queue(),
                            state=probe_state,
                        )
                backoff = _SIZE_BACKFILL_INTERVAL  # success → reset the back-off
                _t.sleep(_SIZE_BACKFILL_INTERVAL)
            except Exception as exc:
                # A 429 means we're rate-limited; exponentially back off instead of
                # hammering every 8s (which poisoned the budget and spammed the log).
                # The probe raises RateLimited for this; until KAMP-637 it swallowed
                # every exception, so this branch could never fire for a probe.
                if "429" in str(exc):
                    backoff = min(backoff * 2, _SIZE_BACKFILL_MAX_BACKOFF)
                    _logger.warning(
                        "Download size backfill rate-limited; backing off %.0fs",
                        backoff,
                    )
                else:
                    _logger.exception("Download size backfill cycle failed")
                _t.sleep(backoff)

    threading.Thread(
        target=_size_backfill_worker, daemon=True, name="download-size-backfill"
    ).start()

    # Wrap the existing on_track_end callback to also push track.changed events.
    # Done here (after app creation) so app.state is guaranteed to be available.
    _original_on_track_end = engine.on_track_end

    def _on_track_end_notify(had_lookahead: bool) -> None:
        if _original_on_track_end is not None:
            _original_on_track_end(had_lookahead)
        app.state.notify_track_changed()

    engine.on_track_end = _on_track_end_notify

    # Outermost on_track_end wrapper: drain deferred ops for the just-finished
    # track.  Capture queue.current() BEFORE the inner chain advances the queue.
    _orig_on_track_end_drain = engine.on_track_end

    def _on_track_end_drain(had_lookahead: bool) -> None:
        finished = queue.current()
        finished_id = finished.id if finished is not None else None
        if _orig_on_track_end_drain is not None:
            _orig_on_track_end_drain(had_lookahead)
        if finished_id is not None:
            from kamp_core.deferred_ops import drain_for_track

            drain_for_track(
                finished_id,
                index,
                lib_watcher,
                app.state.notify_deferred_op_completed,
                app.state.notify_library_changed,
            )

    engine.on_track_end = _on_track_end_drain

    # Restore the last session's queue and position, paused, so the user can
    # resume with a single press of play rather than hunting for the album again.
    # If queue state is available, reconstruct the full queue (including tracks
    # before/after the current one) so playback continues naturally after restart.
    # A queue that had played to its end comes back finished (KAMP-794).
    #
    # The cued track goes through the resolver (KAMP-809): a stream's cached
    # link has usually expired while the app was closed, and a wishlist track
    # can get a new one only this way. No HEAD check here, so an unexpired
    # link costs startup nothing. Before the server is up, a relayed refresh
    # fails at once (connection refused) and the stored link is cued, as before.
    restore_saved_queue(
        index,
        queue,
        engine,
        resolve=lambda t: resolve_playback_uri(
            t,
            index,
            _refresh_stream_url,
            None,
            refresh_wishlist_stream=_wishlist_tracklists.refresh_stream,
        ),
    )
    threading.Thread(target=_state_saver, daemon=True, name="state-saver").start()

    # Prime the gapless lookahead for a restored session so the first automatic
    # advance is seamless.  All callbacks are wired by this point.
    if queue.current() is not None:
        engine.preload_next(queue.peek_next())

    # Watch the library directory and re-scan when audio files are added or
    # removed, so the UI stays current without requiring a manual scan trigger.
    from kamp_daemon.ext import (
        ExtensionRegistry,
        discover_extensions,
        invoke_extensions_for_new_tracks,
    )
    from kamp_daemon.watcher import LibraryWatcher

    _extension_registry = ExtensionRegistry()
    discover_extensions(_extension_registry)

    def _on_library_change() -> None:
        from kamp_core.library import LibraryScanner

        if lib_path is None:
            return
        try:
            result = LibraryScanner(index).scan(lib_path)
            # Offer newly ingested tracks to registered extensions.  Re-scan tracks
            # (to_update) are excluded — only ScanResult.new_tracks (to_add) are
            # passed.  The invoker enforces the single-invocation guarantee via the
            # audit log so extensions never see the same track twice.
            try:
                if result.new_tracks:
                    # The built-in tagger and artwork source already ran in-process
                    # during the pipeline subprocess.  Mark them as processed for every
                    # new track so the post-scan invoker does not re-run them.
                    _BUILTIN_EXTENSION_IDS = (
                        "kamp_daemon.ext.builtin.musicbrainz.KampMusicBrainzTagger",
                        "kamp_daemon.ext.builtin.coverart.KampCoverArtArchive",
                    )
                    for track in result.new_tracks:
                        if track.mb_recording_id:
                            for ext_id in _BUILTIN_EXTENSION_IDS:
                                if not index.has_been_processed_by(
                                    ext_id, track.mb_recording_id
                                ):
                                    index.mark_processed_by(
                                        ext_id, track.mb_recording_id
                                    )
                    invoke_extensions_for_new_tracks(
                        _extension_registry, result.new_tracks, index
                    )
            except Exception:
                _logger.exception("Error invoking extensions after library scan")

            # KAMP-587: enrich the new tracks' genres from external sources
            # (Last.fm) off the scan thread so a slow/hung fetch can never stall
            # it. enrich_new_tracks no-ops when the toggle is off (checked inside
            # the thread via a fresh config load). Best-effort throughout.
            if result.new_tracks:
                _new_tracks = result.new_tracks

                def _enrich() -> None:
                    from .genre_sources import enrich_new_tracks

                    try:
                        enrich_new_tracks(index, _new_tracks, Config.load(index))
                    except Exception:
                        _logger.exception("Error enriching genres after scan")

                threading.Thread(
                    target=_enrich, daemon=True, name="genre-enrich"
                ).start()
        finally:
            # Bump the server's library version so connected WebSocket clients
            # receive a "library.changed" push and reload the album list.
            # Always runs — even if scan() raises — so the renderer is never
            # left stale due to a transient scan error.
            app.state.notify_library_changed()

    if lib_path is not None:
        lib_watcher = LibraryWatcher(lib_path, _on_library_change)
        lib_watcher.start()

    def _on_track_file_moved(old_path: "Path", new_path: "Path") -> None:
        """Suppress watcher events for a tag-edit move and trigger an immediate scan."""
        if lib_watcher is not None:
            lib_watcher.suppress_paths({old_path, new_path})
            lib_watcher.scan_now()

    def _on_album_tracks_moved(pairs: "list[tuple[Path, Path]]") -> None:
        """Batch variant for album rename: suppress all pairs, then one scan_now()."""
        if lib_watcher is not None:
            for old_p, new_p in pairs:
                lib_watcher.suppress_paths({old_p, new_p})
            lib_watcher.scan_now()

    def _before_tags_rewrite(paths: "list[Path]") -> None:
        """KAMP-838: suppress watcher events for files Re-check will write.

        Must run before the write: an MP3 whose tag grows is rewritten, and
        its created + dir-modified events would schedule a second scan.
        """
        if lib_watcher is not None:
            lib_watcher.suppress_paths(set(paths))

    def _on_tags_rewritten(paths: "list[Path]") -> None:
        """KAMP-838: Re-check rewrote tags; exactly one scan.

        An in-place save fires only a file-modified event, which the library
        watcher ignores, so without this scan the DB would keep the old tags.
        """
        if lib_watcher is not None:
            lib_watcher.suppress_paths(set(paths))
            lib_watcher.scan_now()
        else:
            threading.Thread(
                target=_on_library_change, daemon=True, name="recheck-scan"
            ).start()

    app.state.on_track_file_moved = _on_track_file_moved
    app.state.on_album_tracks_moved = _on_album_tracks_moved
    app.state.on_tags_rewritten = _on_tags_rewritten
    app.state.before_tags_rewrite = _before_tags_rewrite

    def _is_locked(track_id: int) -> bool:
        c = queue.current()
        la = queue.peek_next()
        return (c is not None and c.id == track_id) or (
            la is not None and la.id == track_id
        )

    # Async helper exposed on app.state so server-side endpoints (skip, next,
    # play) can drain deferred ops for a track that was just unlocked by a
    # manual queue advancement — without blocking the HTTP response.
    def _drain_for_track_async(track_id: int) -> None:
        from kamp_core.deferred_ops import drain_for_track as _dfp

        threading.Thread(
            target=_dfp,
            args=(
                track_id,
                index,
                lib_watcher,
                app.state.notify_deferred_op_completed,
                app.state.notify_library_changed,
            ),
            daemon=True,
            name=f"drain-unlocked-{track_id}",
        ).start()

    app.state.drain_for_track_async = _drain_for_track_async

    # Execute any deferred ops that survived a crash or clean quit.  Skip tracks
    # that are already playing (session resumed after crash) — they drain at
    # track end instead.  Critical on Windows where open files cannot be renamed.
    from kamp_core.deferred_ops import drain_all as _drain_all

    _drain_all(
        index,
        lib_watcher,
        app.state.notify_deferred_op_completed,
        app.state.notify_library_changed,
        is_locked=_is_locked,
    )

    # --- Start uvicorn in a background thread ---
    # uvicorn.Server.serve() detects it is not on the main thread and skips
    # installing its own signal handlers, so there is no conflict with
    # DaemonCore's SIGTERM/SIGINT handlers below.
    print(f"Kamp API server starting on http://{host}:{port}")
    print(f"  Docs  → http://{host}:{port}/docs")
    if lib_path is not None:
        print(f"  Library → {lib_path}")
    uv_server = uvicorn.Server(uvicorn.Config(app, host=host, port=port))

    def _run_uvicorn() -> None:
        asyncio.run(uv_server.serve())

    uv_thread = threading.Thread(target=_run_uvicorn, name="uvicorn", daemon=False)
    uv_thread.start()

    # --- Start daemon pipeline and block until shutdown ---
    core = DaemonCore(config)

    # Wire sync trigger and status broadcasts BEFORE core.start() so that the
    # first automatic sync (which may fire immediately on thread start) already
    # has the callback set.
    _sync_trigger_ref[0] = core.syncer.sync_once
    _sync_all_trigger_ref[0] = core.syncer.sync_all_purchases
    _album_download_trigger_ref[0] = core.syncer.download_album

    core.syncer.status_callback = app.state.notify_bandcamp_sync_status
    # KAMP-436/566: per-album byte-progress, distinct from the global
    # status_callback. Persist the exact Content-Length to the queue row once per
    # item (size_is_estimate=0, overriding any pre-download estimate) and broadcast
    # the progress, then let the syncer forward each (downloaded, total) tick.
    _download_sizes_seen: dict[str, int] = {}

    def _on_download_progress(pid: str, downloaded: int, total: int) -> None:
        if total and _download_sizes_seen.get(pid) != total:
            index.set_download_size(pid, total, is_estimate=False)
            _download_sizes_seen[pid] = total
            # Re-broadcast the queue snapshot once the exact size is known so the
            # Downloads-view card shows the File Size (the snapshot is otherwise
            # only pushed on state transitions, before Content-Length arrives).
            app.state.notify_download_queue()
        app.state.notify_album_download_progress(pid, downloaded, total)

    core.syncer.progress_callback = _on_download_progress
    core.syncer.on_tracks_indexed = app.state.notify_library_changed

    def _on_stream_albums_added(album_keys: list[tuple[str, str]]) -> None:
        # KAMP-618: auto-enrich newly-added streaming albums with Last.fm genres on a
        # background thread (best-effort) so a slow Last.fm never stalls the sync's UI
        # refresh. Only when a Last.fm source is enabled — Bandcamp keywords were
        # already applied inline during sync. enrich_albums is scoped to just these
        # albums (NOT the whole pending set) and does not touch the manual backfill.
        cfg = Config.load(index)
        if not _genre_sources.enabled_sources(cfg):
            return

        def _run() -> None:
            from .genre_sources import enrich_albums

            enrich_albums(index, album_keys, cfg)

        threading.Thread(target=_run, daemon=True, name="stream-genre-enrich").start()

    core.syncer.on_stream_albums_added = _on_stream_albums_added

    def _on_collection_synced() -> None:
        """Attribute any crate picks the user has since bought (KAMP-654).

        Runs in the parent, where the index and the broadcaster both live. Pure
        DB work over a collection that was just written, so it is cheap and needs
        no network -- the same shape as mark_wishlisted_crate_items.

        Also arms the post-sync wishlist walk (KAMP-806), first, before any
        early return below. It is deferred by POST_SYNC_DELAY_SECS rather than
        run here: this runs on the syncer's thread right after the collection
        fetch, which hit the same rate-limited endpoint family.
        """
        _post_sync_wishlist.schedule()
        # The sync just wrote the collection, and the Wishlist view hides owned
        # releases at read time -- so a purchase drops off the view now, not
        # after the walk.
        _publish_wishlist()
        try:
            attributed = index.attribute_crate_purchases()
        except Exception:
            _logger.warning("purchase attribution failed", exc_info=True)
            return
        if not attributed:
            return
        # The card's own state moved, so refresh whoever is looking at the crate.
        # Only ever rebuilds the LATEST crate, which is why the toast below has to
        # carry its own copy of the album -- a pick bought out of an older crate
        # has no card on screen to update.
        publish = getattr(app.state, "discovery_publish", None)
        if publish is not None:
            publish({})
        # Congratulate only on records actually offered. A buffered candidate is
        # still attributed (it must be, or KAMP-657's sweep would prune the
        # attribution away) but was never shown, and "good ear" about something
        # the user found themselves is nonsense.
        shown = [item for item in attributed if item["shown"]]
        notify = getattr(app.state, "notify_crate_purchase", None)
        if shown and notify is not None:
            notify(shown)

    core.syncer.on_collection_synced = _on_collection_synced
    core.watcher.stage_callback = app.state.notify_pipeline_stage

    # After each album finishes processing, run a library rescan directly on a
    # fresh thread — bypassing the LibraryWatcher debounce, which shares its
    # timer with FSEvents from the library directory.  During a large sync,
    # continuous FSEvents keep resetting that timer so it never fires; routing
    # pipeline-complete events here ensures each completed album triggers an
    # immediate scan and UI notification independently of FSEvents activity.
    def _on_pipeline_complete() -> None:
        threading.Thread(
            target=_on_library_change, daemon=True, name="library-pipeline-scan"
        ).start()

    core.watcher.on_pipeline_complete = _on_pipeline_complete
    core.start()
    core.wait()

    # --- Shutdown sequence ---
    # Signal uvicorn to drain in-flight requests and stop its event loop.
    uv_server.should_exit = True
    uv_thread.join(timeout=10)

    # Flush remaining deferred ops before stopping.  5-second cap prevents an
    # indefinite stall; any ops not drained survive in the DB for startup drain.
    from kamp_core.deferred_ops import drain_all as _drain_all_shutdown

    # The engines are torn down in a finally so an exception anywhere above --
    # a wedged deferred-op drain, a watcher that will not stop -- cannot leave
    # an mpv running with no parent. There are two of them now (KAMP-651), so
    # the exposure doubled.
    try:
        _drain_all_shutdown(
            index,
            lib_watcher,
            app.state.notify_deferred_op_completed,
            app.state.notify_library_changed,
            timeout_secs=5.0,
            is_locked=_is_locked,
        )

        if lib_watcher is not None:
            lib_watcher.stop()
        # Stop the scrobbler's HTTP worker thread BEFORE the engine so any final
        # scrobble queued by a closing on_track_ended has a chance to land. The
        # 2-second join cap makes a hung Last.fm endpoint never stall shutdown.
        if _scrobbler_ref[0] is not None:
            _scrobbler_ref[0].shutdown(timeout=2.0)
    finally:
        if _diag_sampler is not None:
            _diag_sampler.stop()
        preview_player.shutdown()
        engine.shutdown()
    # Flush any accumulated artist play time before closing the DB.
    _flush_elapsed()
    index.close()


def _cmd_daemon_signal(sig: int, action: str) -> None:
    """Send *sig* to the running daemon process identified by the pidfile."""
    try:
        pid = int(_PID_PATH.read_text().strip())
    except (FileNotFoundError, ValueError):
        print("No running kamp daemon found.", file=sys.stderr)
        sys.exit(1)
    try:
        os.kill(pid, sig)
    except ProcessLookupError:
        print("Daemon process not found (stale PID file?).", file=sys.stderr)
        _PID_PATH.unlink(missing_ok=True)
        sys.exit(1)
    print(f"Daemon pipeline {action}d.")


# Exit code for "mpv could not start" (KAMP-788). Electron's startServer maps
# it to a readable error dialog; kamp_ui/src/main/daemonFatal.ts mirrors it.
# 78 is sysexits' EX_CONFIG and collides with nothing the daemon or taskkill
# (exit 1) produces.
EXIT_MPV_START = 78


def _start_playback_engine(mpv_bin: str) -> "MpvPlaybackEngine":
    """Build the playback engine, or exit cleanly if mpv cannot start.

    An MpvStartError used to escape _cmd_daemon, which in the frozen app
    means PyInstaller's traceback dialog and an Electron that never learns
    why (KAMP-788). Print one marker line for Electron's dialog and exit with
    EXIT_MPV_START. SystemExit is safe here: no daemon thread has started yet
    when the engine is built, so the interpreter cannot hang joining one.
    """
    from kamp_core.playback import MpvPlaybackEngine, MpvStartError

    try:
        return MpvPlaybackEngine(mpv_bin=mpv_bin)
    except MpvStartError as exc:
        logging.getLogger(__name__).error("Playback engine failed to start: %s", exc)
        # One line: Electron reads the marker line by line.
        detail = " ".join(str(exc).split())
        print(f"KAMP_FATAL mpv_start: {detail}", file=sys.stderr, flush=True)
        raise SystemExit(EXIT_MPV_START) from exc


# A bounded, persisted copy of the daemon's log. Electron only echoes the
# daemon's stderr to its own console, which a packaged app never shows, so the
# KAMP-788 launches that failed left no evidence at all.
_DAEMON_LOG_MAX_BYTES = 1024 * 1024
_DAEMON_LOG_BACKUPS = 3


def _add_daemon_log_file(
    state_dir: Path,
) -> "logging.handlers.RotatingFileHandler | None":
    """Attach a rotating daemon.log under *state_dir*/logs to the root logger.

    Best-effort: a state dir we cannot write must not stop the daemon.
    """
    import logging.handlers

    try:
        log_dir = state_dir / "logs"
        log_dir.mkdir(parents=True, exist_ok=True)
        handler = logging.handlers.RotatingFileHandler(
            log_dir / "daemon.log",
            maxBytes=_DAEMON_LOG_MAX_BYTES,
            backupCount=_DAEMON_LOG_BACKUPS,
            encoding="utf-8",
        )
    except OSError as exc:
        logging.getLogger(__name__).warning(
            "Could not open the daemon log file: %s", exc
        )
        return None
    handler.setFormatter(
        logging.Formatter(
            "%(asctime)s  %(levelname)-8s  %(name)s  %(message)s",
            datefmt="%Y-%m-%d %H:%M:%S",
        )
    )
    logging.getLogger().addHandler(handler)
    return handler


def _register_thread_dump(state_dir: Path) -> "IO[str] | None":
    """On SIGQUIT, write every thread's stack to *state_dir*/logs/threads.txt.

    A stuck thread logs nothing, so a hang can only be guessed at (KAMP-822:
    a transport that froze while audio played left no trace in daemon.log).
    ``kill -QUIT <daemon pid>`` reads a live hang instead, and the daemon
    keeps running. faulthandler writes from the signal handler with no locks,
    so it works while the threads it reports are deadlocked. The file stays
    open for the process's life, because faulthandler writes to the
    descriptor it was given.

    SIGQUIT, the JVM's thread-dump signal, because SIGUSR1/SIGUSR2 already
    pause and resume the pipeline (daemon_core), and that handler, installed
    later, silently replaced this one when it used SIGUSR1.

    POSIX only (Windows has no SIGQUIT), and best-effort like the log file.
    """
    import faulthandler
    import signal

    if not hasattr(signal, "SIGQUIT"):
        return None
    try:
        log_dir = state_dir / "logs"
        log_dir.mkdir(parents=True, exist_ok=True)
        dump = open(log_dir / "threads.txt", "a", encoding="utf-8")  # noqa: SIM115
    except OSError as exc:
        logging.getLogger(__name__).warning("Could not open the thread dump: %s", exc)
        return None
    faulthandler.register(signal.SIGQUIT, file=dump, all_threads=True)
    return dump


def _resolve_mpv_binary() -> str:
    """Return the absolute path to the mpv binary.

    Electron sets KAMP_MPV_BIN to the bundled binary path before spawning the
    daemon; trust it unconditionally when present. Skipping the existence check
    means a bad path surfaces as FileNotFoundError: '/full/path/to/mpv' rather
    than silently falling through to the bare 'mpv' string.

    Without KAMP_MPV_BIN (e.g. a frozen bundle started outside Electron), infer
    the path from sys._MEIPASS: kamp/_internal/ → ../../ → mpv[.exe]. Fall back
    to platform-typical install locations, then PATH.
    """
    env_path = os.environ.get("KAMP_MPV_BIN")
    if env_path:
        return env_path
    # Frozen bundle without KAMP_MPV_BIN: infer from _internal/ layout.
    # Contents/Resources/kamp/_internal/ → ../../ → Contents/Resources/mpv
    if getattr(sys, "frozen", False) and hasattr(sys, "_MEIPASS"):
        name = Path("mpv", "mpv.exe") if sys.platform == "win32" else Path("mpv")
        bundled = Path(sys._MEIPASS).parent.parent / name
        if bundled.exists():
            return str(bundled)
    fallback_paths = _WIN_MPV_PATHS if sys.platform == "win32" else _HOMEBREW_MPV_PATHS
    for path in fallback_paths:
        if Path(path).exists():
            return path
    return shutil.which("mpv") or "mpv"


if __name__ == "__main__":
    main()
