"""The one place that knows how an MP3 stores a MusicBrainz recording id.

Picard writes the recording id to ``UFID:http://musicbrainz.org`` (and uses
``TXXX:MusicBrainz Release Track Id`` for the *release track* id, a different
thing). Kamp's own writers used two TXXX spellings and its scanner read a third
combination, so ``mb_recording_id`` came back empty for MP3s Kamp tagged itself
(KAMP-860). Every writer and reader goes through here so they cannot drift.
"""

from __future__ import annotations

import mutagen.id3 as id3

UFID_OWNER = "http://musicbrainz.org"
_UFID_KEY = f"UFID:{UFID_OWNER}"
# Older Kamp builds wrote these. Read them (the Recording Id spelling is the
# more specific one), and drop them on write so a file never holds two writers'
# values that could disagree.
_LEGACY_KEYS = (
    "TXXX:MusicBrainz Recording Id",
    "TXXX:MusicBrainz Track Id",
)


def _txxx_text(tags: id3.ID3, key: str) -> str:
    frame = tags.get(key)
    return str(frame.text[0]) if frame is not None and frame.text else ""


def read_recording_mbid(tags: id3.ID3) -> str:
    """The recording id in *tags*: UFID first, then the legacy TXXX frames."""
    ufid = tags.get(_UFID_KEY)
    if ufid is not None:
        # Only our owner's UFID counts; the key already encodes the owner.
        value = str(ufid.data.decode("utf-8", errors="replace")).strip()
        if value:
            return value
    for key in _LEGACY_KEYS:
        legacy = _txxx_text(tags, key)
        if legacy:
            return legacy
    return ""


def set_recording_mbid(tags: id3.ID3, mbid: str) -> None:
    """Store *mbid* as Picard's UFID and remove the legacy frames.

    "" removes the id from all of them.
    """
    for key in _LEGACY_KEYS:
        tags.delall(key)
    tags.delall(_UFID_KEY)
    if mbid:
        tags.add(id3.UFID(owner=UFID_OWNER, data=mbid.encode("utf-8")))
