"""Kamp's one MusicBrainz identity (KAMP-861).

The daemon, the pipeline worker, the extension worker and the MusicBrainz
broker all send this User-Agent. Before KAMP-861 four call sites built it
from two version sources, and the workers' source raised
``PackageNotFoundError`` when no package metadata was installed.

musicbrainzngs is imported lazily, so the extension worker can apply the
identity without pulling the tagger (and mutagen) into a sandboxed process.
"""

from __future__ import annotations

import importlib.metadata
import tomllib
from pathlib import Path

#: Not user-configurable: MusicBrainz asks every client to identify the
#: software and give a stable contact address.
APP_NAME = "kamp"
CONTACT = "tedd.e.terry+kamp@gmail.com"

# pyproject.toml sits one level above the package and is the canonical
# version, kept current by release-please. It wins over importlib.metadata,
# which reads the *installed* package and can be stale in a source checkout
# next to an older install.
_PYPROJECT = Path(__file__).resolve().parent.parent / "pyproject.toml"


def kamp_version() -> str:
    """The running Kamp's version: pyproject (marked ``-dev``), then the
    installed metadata, then ``"unknown"``. Never raises, because a worker
    must not fail an import over a version string."""
    try:
        if _PYPROJECT.exists():
            with open(_PYPROJECT, "rb") as f:
                data = tomllib.load(f)
            # Poetry's [tool.poetry] table, or a PEP 621 [project] table.
            version = data.get("tool", {}).get("poetry", {}).get("version") or data.get(
                "project", {}
            ).get("version")
            return str(version or "unknown") + "-dev"
    except (OSError, tomllib.TOMLDecodeError):
        pass
    try:
        return importlib.metadata.version(APP_NAME)
    except importlib.metadata.PackageNotFoundError:
        return "unknown"


def user_agent() -> str:
    """The exact User-Agent header musicbrainzngs sends after
    :func:`apply_user_agent` (its own format, which embeds its version)."""
    import musicbrainzngs

    mb_version = musicbrainzngs.musicbrainz._version
    return (
        f"{APP_NAME}/{kamp_version()} python-musicbrainzngs/{mb_version} ( {CONTACT} )"
    )


def apply_user_agent() -> None:
    """Set Kamp's identity on this process's musicbrainzngs.

    Spawn workers start with a clean interpreter, so each one calls this
    itself; the parent's setting does not carry over. Every process that
    calls MusicBrainz comes through here, so refusal logging is installed
    here too (KAMP-892).
    """
    import musicbrainzngs

    from .mb_http_log import install

    musicbrainzngs.set_useragent(APP_NAME, kamp_version(), CONTACT)
    install()
