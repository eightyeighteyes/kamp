"""MusicBrainz lookup and audio tag writing via mutagen."""

from __future__ import annotations

import logging
import re
import time
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Sequence

import musicbrainzngs
import mutagen
import mutagen.flac
import mutagen.id3 as id3
import mutagen.mp3
import mutagen.mp4
import mutagen.oggvorbis

from kamp_core.album_normalizer import effective_release_date
from kamp_core.mp3_recording_mbid import set_recording_mbid
from kamp_core.release_scoring import (
    ObservedTrack,
    ReleaseRanking,
    could_be_conclusive,
    date_sort_key,
    fully_described,
    is_conclusive,
    page_may_be_cut,
    rank_releases,
    shortlist_hits,
    worth_looking_up,
)
from kamp_core.tag_writer import require_existing_file
from kamp_daemon import mb_http_log, mb_retry
from kamp_daemon.ext.types import TrackMetadata

logger = logging.getLogger(__name__)

# Matches iTunes-style edition suffixes in album names, e.g. "(Deluxe Edition)",
# "[Remastered]", "(Super Deluxe Version)".  Stripped before retrying a failed
# MusicBrainz search so that "Album (Deluxe Edition)" can still match "Album".
_EDITION_RE = re.compile(
    r"\s*[\(\[]"
    r"(deluxe|expanded|remastered|anniversary|special|super deluxe|"
    r"bonus track|explicit|clean|international)"
    r"[^\)\]]*[\)\]]",
    re.IGNORECASE,
)


# MusicBrainz `inc` parameters for every release lookup, the pipeline's and
# the album-edit picker's alike. `artist-credits` makes MusicBrainz credit
# each track (its own credit, else the release's), and a track's artist comes
# only from that credit (KAMP-583, KAMP-866). One list, not one per caller,
# because _parse_release is shared: a caller that omitted the include would
# silently yield TrackInfo.artist == "" and write no artist at all.
_RELEASE_INCLUDES = [
    "artists",
    "recordings",
    "release-groups",
    "labels",
    "artist-credits",
]


class TaggingError(Exception):
    pass


class ReleaseNotFoundError(TaggingError):
    """The requested MusicBrainz release does not exist (HTTP 404).

    Subclasses TaggingError so existing broad handlers keep working, while
    letting callers (e.g. the manual-lookup endpoints) distinguish a missing
    release from transient MB failures.
    """


# KAMP-874: the lookup failures, typed so a caller (KAMP-862's evidence
# step) can tell them apart without parsing messages. Each subclasses
# TaggingError directly, so every existing ``except TaggingError`` catches
# the same failures with the same messages. None is a ReleaseNotFoundError:
# ``_hydrate`` swallows that, and swallowing a refusal or an outage would
# change which release is chosen.


class NoReleaseFoundError(TaggingError):
    """The lookup ran and found no usable release (tier 2 found no
    candidate that hydrates and parses, or no claimed MBID resolved)."""


class LookupRefusedError(TaggingError):
    """MusicBrainz refused the request (HTTP 400/401). The same request
    gets the same answer, so it is never retried."""


class LookupUnavailableError(TaggingError):
    """MusicBrainz could not be reached: the request still failed after
    every retry."""


@dataclass
class ReleaseInfo:
    """Canonical metadata resolved from MusicBrainz."""

    mbid: str
    release_group_mbid: str
    title: str
    artist: str
    album_artist: str
    release_date: str
    tracks: dict[str, TrackInfo]  # keyed by filename stem (best-effort) or track number
    # Extended MusicBrainz fields (default to empty so existing callers don't break)
    artist_sort: str = ""
    album_artist_sort: str = ""
    artists: list[str] = field(default_factory=list)
    artist_mbids: list[str] = field(default_factory=list)
    album_artist_mbid: str = ""
    label: str = ""
    catalog_number: str = ""
    barcode: str = ""
    asin: str = ""
    release_type: str = ""
    release_status: str = ""
    release_country: str = ""
    original_date: str = ""
    script: str = ""
    total_discs: int = 1


@dataclass
class TrackInfo:
    number: int
    disc: int
    title: str
    recording_mbid: str = ""
    total_tracks: int = 0
    # Credited track artist (KAMP-583). Every lookup requests it through
    # _RELEASE_INCLUDES (KAMP-866); "" means the body carried no credit (an
    # old cache), which the writer reads as unknown, never as the release's.
    artist: str = ""


def read_release_mbids(path: Path) -> tuple[str, str]:
    """Return (release_mbid, release_group_mbid) from an already-tagged file.

    KAMP-862: the pipeline reads each file's release MBID with it; when
    every readable file claims one, the release is ranked by MBID
    (``rank_by_mbid``) instead of searched. Returns ("", "") on any read
    error.
    """
    try:
        suffix = path.suffix.lower()
        if suffix == ".mp3":
            tags = id3.ID3(str(path))
            rel = tags.get("TXXX:MusicBrainz Album Id") or tags.get(
                "TXXX:MusicBrainz Release Id"
            )
            rg = tags.get("TXXX:MusicBrainz Release Group Id")
            return str(rel) if rel else "", str(rg) if rg else ""
        if suffix == ".m4a":
            audio = mutagen.mp4.MP4(str(path))
            if audio.tags is None:
                return "", ""
            rel_vals = audio.tags.get(
                "----:com.apple.iTunes:MusicBrainz Album Id"
            ) or audio.tags.get("----:com.apple.iTunes:MusicBrainz Release Id")
            rg_vals = audio.tags.get(
                "----:com.apple.iTunes:MusicBrainz Release Group Id"
            )
            rel_mbid = rel_vals[0].decode() if rel_vals else ""  # type: ignore[union-attr]
            rg_mbid = rg_vals[0].decode() if rg_vals else ""  # type: ignore[union-attr]
            return rel_mbid, rg_mbid
        if suffix == ".flac":
            audio = mutagen.flac.FLAC(str(path))
            if audio.tags is None:
                return "", ""
            rel_vals = audio.tags.get("MUSICBRAINZ_ALBUMID")
            rg_vals = audio.tags.get("MUSICBRAINZ_RELEASEGROUPID")
            return (rel_vals[0] if rel_vals else ""), (rg_vals[0] if rg_vals else "")
        if suffix == ".ogg":
            ogg = mutagen.oggvorbis.OggVorbis(str(path))
            if ogg.tags is None:
                return "", ""
            rel_vals = ogg.tags.get("MUSICBRAINZ_ALBUMID")
            rg_vals = ogg.tags.get("MUSICBRAINZ_RELEASEGROUPID")
            return (rel_vals[0] if rel_vals else ""), (rg_vals[0] if rg_vals else "")
    except Exception:
        pass
    return "", ""


def read_track_metadata_from_file(path: Path) -> TrackMetadata:
    """Read basic track metadata from an audio file into a TrackMetadata object.

    Used by the pipeline host to build the input for BaseTagger.tag_release()
    before invoking an extension tagger.  Fields that cannot be read from the
    file are left as empty strings / 0.

    Args:
        path: Path to the audio file.

    Returns:
        TrackMetadata populated from the file's existing tags.
    """
    artist = ""
    title = ""
    album = ""
    album_artist = ""
    release_date = ""
    track_number = 0
    # KAMP-837: the disc the file says it is on (0 = none). The matcher keys
    # on (disc, track), so a disc-2 file never takes disc 1's metadata.
    disc_number = 0
    genre = ""
    label = ""
    # KAMP-76: the stream length (seconds; 0.0 = unknown), which the
    # MusicBrainz tagger compares with each candidate's track lengths.
    duration = 0.0
    suffix = path.suffix.lower()

    def _number(value: object) -> int:
        head = str(value).split("/")[0].strip()
        return int(head) if head.isdigit() else 0

    try:
        if suffix == ".mp3":
            tags = id3.ID3(str(path))
            artist = str(tags.get("TPE1")) if tags.get("TPE1") else ""
            album_artist = str(tags.get("TPE2")) if tags.get("TPE2") else artist
            album = str(tags.get("TALB")) if tags.get("TALB") else ""
            title = str(tags.get("TIT2")) if tags.get("TIT2") else ""
            release_date = str(tags.get("TDRC")) if tags.get("TDRC") else ""
            trck = tags.get("TRCK")
            if trck:
                parts = str(trck).split("/")
                track_number = int(parts[0]) if parts[0].isdigit() else 0
            tpos = tags.get("TPOS")
            if tpos:
                disc_number = _number(tpos)
            genre = str(tags.get("TCON")) if tags.get("TCON") else ""
            label = str(tags.get("TPUB")) if tags.get("TPUB") else ""
        elif suffix == ".m4a":
            audio = mutagen.mp4.MP4(str(path))
            duration = _stream_length(audio)
            if audio.tags is not None:
                t = audio.tags
                art_v = t.get("\xa9ART")
                # Fall back to sort-artist tag (soar) — some iTunes Store
                # purchases omit ©ART and only ship sort-order atoms.
                artist = str(art_v[0]) if art_v else str((t.get("soar") or [""])[0])
                aar_v = t.get("aART")
                album_artist = str(aar_v[0]) if aar_v else artist
                alb_v = t.get("\xa9alb")
                # Fall back to sort-album tag (soal).
                album = str(alb_v[0]) if alb_v else str((t.get("soal") or [""])[0])
                nam_v = t.get("\xa9nam")
                # Fall back to sort-name tag (sonm).
                title = str(nam_v[0]) if nam_v else str((t.get("sonm") or [""])[0])
                day_v = t.get("\xa9day")
                release_date = str(day_v[0]) if day_v else ""
                trkn_v = t.get("trkn")
                if trkn_v:
                    track_number = trkn_v[0][0]  # type: ignore[index]
                disk_v = t.get("disk")
                if disk_v:
                    disc_number = int(disk_v[0][0] or 0)  # type: ignore[index]
                gen_v = t.get("\xa9gen")
                genre = str(gen_v[0]) if gen_v else ""
                lbl_v = t.get("----:com.apple.iTunes:LABEL")
                if lbl_v:
                    raw = lbl_v[0]
                    label = (
                        raw.decode()
                        if isinstance(raw, (bytes, bytearray))
                        else str(raw)
                    )
        elif suffix == ".flac":
            audio_f = mutagen.flac.FLAC(str(path))
            duration = _stream_length(audio_f)
            if audio_f.tags is not None:
                tf = audio_f.tags
                art_v2 = tf.get("ARTIST")
                artist = art_v2[0] if art_v2 else ""
                aar_v2 = tf.get("ALBUMARTIST")
                album_artist = aar_v2[0] if aar_v2 else artist
                alb_v2 = tf.get("ALBUM")
                album = alb_v2[0] if alb_v2 else ""
                tit_v2 = tf.get("TITLE")
                title = tit_v2[0] if tit_v2 else ""
                yr_v2 = tf.get("DATE")
                release_date = yr_v2[0] if yr_v2 else ""
                trck_v2 = tf.get("TRACKNUMBER")
                if trck_v2:
                    t_s = trck_v2[0].split("/")[0]
                    track_number = int(t_s) if t_s.isdigit() else 0
                disc_v2 = tf.get("DISCNUMBER")
                if disc_v2:
                    disc_number = _number(disc_v2[0])
                gen_v2 = tf.get("GENRE")
                genre = gen_v2[0] if gen_v2 else ""
                lbl_v2 = tf.get("LABEL") or tf.get("ORGANIZATION")
                label = lbl_v2[0] if lbl_v2 else ""
        elif suffix == ".ogg":
            audio_o = mutagen.oggvorbis.OggVorbis(str(path))
            duration = _stream_length(audio_o)
            if audio_o.tags is not None:
                to = audio_o.tags
                art_v3 = to.get("ARTIST")
                artist = art_v3[0] if art_v3 else ""
                aar_v3 = to.get("ALBUMARTIST")
                album_artist = aar_v3[0] if aar_v3 else artist
                alb_v3 = to.get("ALBUM")
                album = alb_v3[0] if alb_v3 else ""
                tit_v3 = to.get("TITLE")
                title = tit_v3[0] if tit_v3 else ""
                yr_v3 = to.get("DATE")
                release_date = yr_v3[0] if yr_v3 else ""
                trck_v3 = to.get("TRACKNUMBER")
                if trck_v3:
                    t_s3 = trck_v3[0].split("/")[0]
                    track_number = int(t_s3) if t_s3.isdigit() else 0
                disc_v3 = to.get("DISCNUMBER")
                if disc_v3:
                    disc_number = _number(disc_v3[0])
                gen_v3 = to.get("GENRE")
                genre = gen_v3[0] if gen_v3 else ""
                lbl_v3 = to.get("LABEL") or to.get("ORGANIZATION")
                label = lbl_v3[0] if lbl_v3 else ""
    except Exception as exc:
        logger.debug("Could not read tags from %s: %s", path, exc)
    if suffix == ".mp3":
        # Separately from the tags: mutagen.mp3 parses the MPEG stream and
        # refuses files with no real frames, which must still give their tags.
        duration = _mp3_length(path)

    # Do not fall back to path.stem for title — an empty title causes the
    # extension tagger to skip tier-1 recording search for this track and
    # fall through to the album-level tier-2 search, which is the right
    # behaviour when the file has no title tag at all.
    return TrackMetadata(
        title=title,
        artist=artist,
        album=album,
        album_artist=album_artist or artist,
        release_date=release_date,
        track_number=track_number,
        mbid="",
        genre=genre,
        label=label,
        disc_number=disc_number,
        duration=duration,
    )


def _stream_length(audio: object) -> float:
    """``audio.info.length`` in seconds, or 0.0 when it isn't a number."""
    length = getattr(getattr(audio, "info", None), "length", None)
    if isinstance(length, (int, float)) and not isinstance(length, bool):
        return max(0.0, float(length))
    return 0.0


def _mp3_length(path: Path) -> float:
    """An MP3's length in seconds, 0.0 when its stream can't be read."""
    try:
        return _stream_length(mutagen.mp3.MP3(str(path)))
    except Exception as exc:
        logger.debug("Could not read the length of %s: %s", path, exc)
        return 0.0


def write_tags_from_track_metadata(
    path: Path,
    track: TrackMetadata,
    total_tracks: int | None = None,
    disc_number: int | None = None,
    total_discs: int | None = None,
    *,
    fallback_total_tracks: int = 0,
) -> None:
    """Write core track metadata from a TrackMetadata object to an audio file.

    Writes the fields available on TrackMetadata (title, artist, album,
    album_artist, release and original date, track and disc numbers with
    their totals, mbid/release_mbid/release_group_mbid). Extended
    MusicBrainz fields (artist_sort, label, barcode, etc.) are not written
    here — use tag_directory if those fields are needed.

    KAMP-837: numbers come from *track* unless passed explicitly (an
    explicit argument wins). A 0 is unknown and leaves the file's own value:
    no "0/N" track, no forced disc 1, and an unknown total keeps the total
    already in the file (KAMP-836's repair), then *fallback_total_tracks*.
    A date that only refines the given one (same date, finer) is kept
    (KAMP-759).

    Args:
        path: Path to the audio file to update.
        track: Enriched TrackMetadata returned by a BaseTagger.
        total_tracks: Track total override (for the "N/M" tag format).
        disc_number: Disc number override.
        total_discs: Disc total override.
        fallback_total_tracks: Track total when neither the track nor the
            file knows one.
    """
    # KAMP-789/836: the MP3 branch falls back to ID3() + save(), which would
    # mint a tag-only file at a vanished path.
    require_existing_file(path)
    numbers = _Numbers(
        track=track.track_number,
        track_total=track.total_tracks if total_tracks is None else total_tracks,
        disc=track.disc_number if disc_number is None else disc_number,
        disc_total=track.total_discs if total_discs is None else total_discs,
        fallback_track_total=fallback_total_tracks,
    )
    suffix = path.suffix.lower()
    if suffix == ".mp3":
        _write_mp3_tags_from_metadata(path, track, numbers)
    elif suffix == ".m4a":
        _write_m4a_tags_from_metadata(path, track, numbers)
    elif suffix == ".flac":
        _write_vorbis_tags_from_metadata(
            path, mutagen.flac.FLAC(str(path)), track, numbers
        )
    elif suffix == ".ogg":
        _write_vorbis_tags_from_metadata(
            path, mutagen.oggvorbis.OggVorbis(str(path)), track, numbers
        )
    else:
        logger.warning("Unsupported format for tag writing: %s", path)


@dataclass(frozen=True)
class _Numbers:
    """Track and disc numbers to write; 0 = unknown, keep the file's."""

    track: int
    track_total: int
    disc: int
    disc_total: int
    fallback_track_total: int = 0

    def track_pair(self, existing_total: int) -> tuple[int, int] | None:
        """(number, total) to write, or None to leave the field alone."""
        if not self.track:
            return None
        total = self.track_total or existing_total or self.fallback_track_total
        return self.track, total

    def disc_pair(self, existing_total: int) -> tuple[int, int] | None:
        if not self.disc:
            return None
        return self.disc, self.disc_total or existing_total


def _total_of(raw: object) -> int:
    """The total of an "n/N" string; 0 when there is none."""
    _, _, tail = str(raw).partition("/")
    tail = tail.strip()
    return int(tail) if tail.isdigit() else 0


def _track_text(pair: tuple[int, int]) -> str:
    return f"{pair[0]}/{pair[1]}" if pair[1] else str(pair[0])


def _disc_text(pair: tuple[int, int]) -> str:
    # "1", not "1/1", for a single disc: what Kamp has always written.
    return f"{pair[0]}/{pair[1]}" if pair[1] > 1 else str(pair[0])


def _keep_finer(existing: str, given: str) -> str:
    """*given*, unless *existing* is the same date at a finer precision."""
    return effective_release_date(existing, given) if given else ""


def _write_mp3_tags_from_metadata(
    path: Path, track: TrackMetadata, numbers: _Numbers
) -> None:
    try:
        tags = id3.ID3(str(path))
    except Exception:
        tags = id3.ID3()

    def text(key: str) -> str:
        return str(tags.get(key)) if tags.get(key) else ""

    tags["TPE1"] = id3.TPE1(encoding=3, text=track.artist)
    tags["TPE2"] = id3.TPE2(encoding=3, text=track.album_artist)
    tags["TALB"] = id3.TALB(encoding=3, text=track.album)
    tags["TIT2"] = id3.TIT2(encoding=3, text=track.title)
    release_date = _keep_finer(text("TDRC"), track.release_date)
    if release_date:
        tags["TDRC"] = id3.TDRC(encoding=3, text=release_date)
    original_date = _keep_finer(text("TDOR"), track.original_date)
    if original_date:
        # The live writer saves ID3v2.4, which has TDOR (v2.3 would not).
        tags["TDOR"] = id3.TDOR(encoding=3, text=original_date)

    trck = numbers.track_pair(_total_of(text("TRCK")))
    if trck:
        tags["TRCK"] = id3.TRCK(encoding=3, text=_track_text(trck))
    tpos = numbers.disc_pair(_total_of(text("TPOS")))
    if tpos:
        tags["TPOS"] = id3.TPOS(encoding=3, text=_disc_text(tpos))

    if track.release_mbid:
        tags["TXXX:MusicBrainz Album Id"] = id3.TXXX(
            encoding=3, desc="MusicBrainz Album Id", text=track.release_mbid
        )
    if track.release_group_mbid:
        tags["TXXX:MusicBrainz Release Group Id"] = id3.TXXX(
            encoding=3,
            desc="MusicBrainz Release Group Id",
            text=track.release_group_mbid,
        )
    if track.mbid:
        set_recording_mbid(tags, track.mbid)

    tags.save(str(path))
    logger.debug("Wrote metadata tags to MP3 %s", path)


def _write_m4a_tags_from_metadata(
    path: Path, track: TrackMetadata, numbers: _Numbers
) -> None:
    audio = mutagen.mp4.MP4(str(path))
    if audio.tags is None:
        audio.add_tags()
    assert audio.tags is not None
    tags: Any = audio.tags

    def free(name: str) -> str:
        raw = tags.get(f"----:com.apple.iTunes:{name}")
        return bytes(raw[0]).decode("utf-8", errors="replace") if raw else ""

    def pair_total(key: str) -> int:
        value = tags.get(key)
        return int(value[0][1] or 0) if value else 0

    tags["\xa9nam"] = [track.title]
    tags["\xa9ART"] = [track.artist]
    tags["aART"] = [track.album_artist]
    tags["\xa9alb"] = [track.album]
    day = tags.get("\xa9day")
    release_date = _keep_finer(str(day[0]) if day else "", track.release_date)
    if release_date:
        tags["\xa9day"] = [release_date]
    original_date = _keep_finer(free("ORIGINALDATE"), track.original_date)
    if original_date:
        tags["----:com.apple.iTunes:ORIGINALDATE"] = [
            mutagen.mp4.MP4FreeForm(original_date.encode())
        ]
        tags["----:com.apple.iTunes:ORIGINALYEAR"] = [
            mutagen.mp4.MP4FreeForm(original_date[:4].encode())
        ]

    trkn = numbers.track_pair(pair_total("trkn"))
    if trkn:
        tags["trkn"] = [trkn]
    disk = numbers.disc_pair(pair_total("disk"))
    if disk:
        tags["disk"] = [disk]

    for key, value in [
        ("----:com.apple.iTunes:MusicBrainz Album Id", track.release_mbid),
        (
            "----:com.apple.iTunes:MusicBrainz Release Group Id",
            track.release_group_mbid,
        ),
        ("----:com.apple.iTunes:MusicBrainz Track Id", track.mbid),
    ]:
        if value:
            tags[key] = [mutagen.mp4.MP4FreeForm(value.encode())]

    audio.save()
    logger.debug("Wrote metadata tags to M4A %s", path)


def _write_vorbis_tags_from_metadata(
    path: Path,
    audio: mutagen.flac.FLAC | mutagen.oggvorbis.OggVorbis,
    track: TrackMetadata,
    numbers: _Numbers,
) -> None:
    """FLAC and Ogg Vorbis: the same Vorbis comments."""
    if audio.tags is None:
        audio.add_tags()
    assert audio.tags is not None
    tags: Any = audio.tags

    def first(*keys: str) -> str:
        for key in keys:
            values = tags.get(key)
            if values:
                return str(values[0])
        return ""

    tags["TITLE"] = [track.title]
    tags["ARTIST"] = [track.artist]
    tags["ALBUMARTIST"] = [track.album_artist]
    tags["ALBUM"] = [track.album]
    release_date = _keep_finer(first("DATE"), track.release_date)
    if release_date:
        tags["DATE"] = [release_date]
    original_date = _keep_finer(first("ORIGINALDATE"), track.original_date)
    if original_date:
        tags["ORIGINALDATE"] = [original_date]
        # Year-only, for players that don't parse ORIGINALDATE.
        tags["ORIGINALYEAR"] = [original_date[:4]]

    def total(number_key: str, total_keys: tuple[str, str]) -> int:
        raw = _total_of(first(number_key))
        spelled = first(*total_keys)
        return raw or (int(spelled) if spelled.isdigit() else 0)

    def keep_in_step(total_keys: tuple[str, str], value: int) -> None:
        # A separate total key a player may read instead stays in step.
        for key in total_keys:
            if value and key in tags:
                tags[key] = [str(value)]

    track_keys = ("TRACKTOTAL", "TOTALTRACKS")
    trck = numbers.track_pair(total("TRACKNUMBER", track_keys))
    if trck:
        tags["TRACKNUMBER"] = [_track_text(trck)]
        keep_in_step(track_keys, trck[1])
    disc_keys = ("DISCTOTAL", "TOTALDISCS")
    disc = numbers.disc_pair(total("DISCNUMBER", disc_keys))
    if disc:
        tags["DISCNUMBER"] = [_disc_text(disc)]
        keep_in_step(disc_keys, disc[1])

    if track.release_mbid:
        tags["MUSICBRAINZ_ALBUMID"] = [track.release_mbid]
    if track.release_group_mbid:
        tags["MUSICBRAINZ_RELEASEGROUPID"] = [track.release_group_mbid]
    if track.mbid:
        tags["MUSICBRAINZ_TRACKID"] = [track.mbid]

    audio.save()
    logger.debug("Wrote metadata tags to %s %s", path.suffix.lstrip(".").upper(), path)


# KAMP-523: the private tag that carries Bandcamp provenance. The scanner reads
# it back (kamp_core.library._read_*_tags) and links the file to its album by
# identity, so a download re-attaches to its streaming origin even when the
# descriptive tags diverge.
_SALE_ITEM_ID_MP3 = "TXXX:KAMP_SALE_ITEM_ID"
_SALE_ITEM_ID_M4A = "----:com.apple.iTunes:KAMP_SALE_ITEM_ID"
_SALE_ITEM_ID_VORBIS = "KAMP_SALE_ITEM_ID"


def write_sale_item_id(path: Path, sale_item_id: str) -> None:
    """Stamp *sale_item_id* into a file's KAMP_SALE_ITEM_ID private tag.

    Written per codec, mirroring the MusicBrainz-ID tag conventions. A no-op
    for an empty id or an unsupported format (logged, not raised).
    """
    if not sale_item_id:
        return
    require_existing_file(path)  # KAMP-789/836: never mint a file
    suffix = path.suffix.lower()
    if suffix == ".mp3":
        try:
            tags = id3.ID3(str(path))
        except Exception:
            tags = id3.ID3()
        tags[_SALE_ITEM_ID_MP3] = id3.TXXX(
            encoding=3, desc="KAMP_SALE_ITEM_ID", text=sale_item_id
        )
        tags.save(str(path))
    elif suffix == ".m4a":
        audio = mutagen.mp4.MP4(str(path))
        if audio.tags is None:
            audio.add_tags()
        assert audio.tags is not None
        audio.tags[_SALE_ITEM_ID_M4A] = [mutagen.mp4.MP4FreeForm(sale_item_id.encode())]
        audio.save()
    elif suffix in (".flac", ".ogg"):
        audio = (
            mutagen.flac.FLAC(str(path))
            if suffix == ".flac"
            else mutagen.oggvorbis.OggVorbis(str(path))
        )
        if audio.tags is None:
            audio.add_tags()
        assert audio.tags is not None
        audio.tags[_SALE_ITEM_ID_VORBIS] = [sale_item_id]
        audio.save()
    else:
        logger.warning("Unsupported format for provenance tag: %s", path)


def _lookup_release_by_acoustid(
    audio_files: list[Path],
) -> tuple[ReleaseInfo, dict[Path, str]]:
    """Fingerprint each file via fpcalc, query AcoustID, vote on release MBID.

    Returns (ReleaseInfo, {file: acoustid_id}) so callers can write the
    AcoustID fingerprint ID back to each file.  Raises TaggingError if
    fpcalc is unavailable, the key is absent (dev build), or no matching
    releases are found.
    """
    from .acoustid import fingerprint_file, lookup_matches

    votes: Counter[str] = Counter()
    file_acoustid_ids: dict[Path, str] = {}

    for path in audio_files:
        fp = fingerprint_file(path)
        if fp is None:
            continue
        duration, fingerprint = fp
        matches = lookup_matches(duration, fingerprint)
        if matches:
            # Best match (highest score) → the AcoustID ID for this file
            file_acoustid_ids[path] = matches[0][0]
        for _acoustid_id, rec_mbids in matches[:3]:
            for rec_mbid in rec_mbids:
                result = _mb_call(
                    musicbrainzngs.get_recording_by_id, rec_mbid, includes=["releases"]
                )
                for rel in result["recording"].get("release-list", []):
                    if rel_id := rel.get("id"):
                        votes[rel_id] += 1

    if not votes:
        raise TaggingError("AcoustID found no matching releases")

    winning_mbid = votes.most_common(1)[0][0]
    logger.debug(
        "AcoustID reconciliation: winning release=%s (votes=%s)",
        winning_mbid,
        dict(votes.most_common(5)),
    )
    detail = _mb_call(
        musicbrainzngs.get_release_by_id,
        winning_mbid,
        includes=_RELEASE_INCLUDES,
    )
    return _parse_release(detail["release"]), file_acoustid_ids


def _write_acoustid_id(path: Path, acoustid_id: str) -> None:
    """Write the AcoustID fingerprint ID to the file's tags.

    Uses the standard ACOUSTID_ID field name for each format, matching
    the convention used by MusicBrainz Picard.
    """
    try:
        suffix = path.suffix.lower()
        if suffix == ".mp3":
            try:
                tags = id3.ID3(str(path))
            except Exception:
                tags = id3.ID3()
            tags["TXXX:Acoustid Id"] = id3.TXXX(
                encoding=3, desc="Acoustid Id", text=acoustid_id
            )
            tags.save(str(path))
        elif suffix == ".m4a":
            audio = mutagen.mp4.MP4(str(path))
            if audio.tags is None:
                return
            audio.tags["----:com.apple.iTunes:Acoustid Id"] = [
                mutagen.mp4.MP4FreeForm(acoustid_id.encode())
            ]
            audio.save()
        elif suffix == ".flac":
            audio_flac = mutagen.flac.FLAC(str(path))
            if audio_flac.tags is None:
                return
            audio_flac.tags["ACOUSTID_ID"] = [acoustid_id]
            audio_flac.save()
        elif suffix == ".ogg":
            audio_ogg = mutagen.oggvorbis.OggVorbis(str(path))
            if audio_ogg.tags is None:
                return
            audio_ogg.tags["ACOUSTID_ID"] = [acoustid_id]
            audio_ogg.save()
    except Exception:
        logger.debug("Could not write ACOUSTID_ID to %s", path)


def tag_directory(
    directory: Path,
    audio_files: list[Path],
) -> ReleaseInfo:
    """Look up the release on MusicBrainz and write tags to all audio files.

    Tier 0 — AcoustID fingerprint: waveform-based identification; works even
    with no tags.  Requires fpcalc (ships via the chromaprint Homebrew dep)
    and an embedded application key.  Silently skipped in dev builds.

    Tier 1 — per-track recording search: each file's existing artist/title/album
    tags are used to query MusicBrainz recordings; the most common release MBID
    across all tracks is selected.

    Tier 2 — album-level search: artist + album from the first file (or directory
    name heuristic).

    Returns the ReleaseInfo (including MBID) for the artwork step.
    Raises TaggingError on lookup failure or no audio files.
    """
    if not audio_files:
        raise TaggingError(f"No audio files found in {directory}")

    # Tier 0: AcoustID fingerprint
    try:
        release, acoustid_ids = _lookup_release_by_acoustid(audio_files)
        logger.info("AcoustID matched: %r (mbid=%s)", release.title, release.mbid)
        for audio_file in audio_files:
            _write_tags(audio_file, release)
            if acoustid_id := acoustid_ids.get(audio_file):
                _write_acoustid_id(audio_file, acoustid_id)
        return release
    except TaggingError as exc:
        logger.debug(
            "AcoustID lookup failed (%s); falling back to tag-based search", exc
        )

    # Tier 1: per-track MusicBrainz recording search
    try:
        release = _lookup_release_by_recordings(audio_files)
        logger.info(
            "Per-track reconciliation matched: %r (mbid=%s)",
            release.title,
            release.mbid,
        )
    except TaggingError as exc:
        logger.debug(
            "Per-track lookup failed (%s); falling back to album-level search", exc
        )
        artist, album = _read_existing_metadata(audio_files[0])
        logger.info("Searching MusicBrainz for artist=%r album=%r", artist, album)
        release = _search_release(artist, album)
        logger.info("Matched release: %r (mbid=%s)", release.title, release.mbid)

    for audio_file in audio_files:
        _write_tags(audio_file, release)

    return release


def _read_existing_metadata(path: Path) -> tuple[str, str]:
    """Extract artist and album from existing file tags.

    Uses format-specific tag readers to avoid parsing the audio stream,
    which can fail on files with minimal or synthetic audio data.
    """
    artist = ""
    album = ""

    try:
        suffix = path.suffix.lower()
        if suffix == ".mp3":
            mp3_tags = id3.ID3(str(path))
            tpe1 = mp3_tags.get("TPE1")
            talb = mp3_tags.get("TALB")
            artist = str(tpe1) if tpe1 else ""
            album = str(talb) if talb else ""
        elif suffix == ".m4a":
            mp4 = mutagen.mp4.MP4(str(path))
            if mp4.tags is not None:
                art_vals = mp4.tags.get("\xa9ART")
                alb_vals = mp4.tags.get("\xa9alb")
                artist = str(art_vals[0]) if art_vals else ""
                album = str(alb_vals[0]) if alb_vals else ""
        elif suffix == ".flac":
            flac = mutagen.flac.FLAC(str(path))
            if flac.tags is not None:
                art_vals = flac.tags.get("ARTIST")
                alb_vals = flac.tags.get("ALBUM")
                artist = art_vals[0] if art_vals else ""
                album = alb_vals[0] if alb_vals else ""
        elif suffix == ".ogg":
            ogg = mutagen.oggvorbis.OggVorbis(str(path))
            if ogg.tags is not None:
                art_vals = ogg.tags.get("ARTIST")
                alb_vals = ogg.tags.get("ALBUM")
                artist = art_vals[0] if art_vals else ""
                album = alb_vals[0] if alb_vals else ""
    except Exception as exc:
        logger.debug("Could not read tags from %s: %s", path, exc)

    if not artist and not album:
        # Fall back to filename heuristics: "Artist - Album/01 - Title.mp3"
        logger.debug("Falling back to directory name heuristic for %s", path)
        parts = path.parent.name.split(" - ", 1)
        if len(parts) == 2:
            artist, album = parts[0].strip(), parts[1].strip()

    logger.debug("Read metadata from %s: artist=%r album=%r", path, artist, album)

    if not artist and not album:
        raise TaggingError(
            f"Could not determine artist or album from {path} or its directory name"
        )

    return artist, album


def _read_track_metadata(path: Path) -> tuple[str, str, str]:
    """Extract artist, title, and album from existing file tags.

    Returns ("", "", "") on any read error so callers can safely skip the file.
    """
    artist = ""
    title = ""
    album = ""

    try:
        suffix = path.suffix.lower()
        if suffix == ".mp3":
            mp3_tags = id3.ID3(str(path))
            tpe1 = mp3_tags.get("TPE1")
            tit2 = mp3_tags.get("TIT2")
            talb = mp3_tags.get("TALB")
            artist = str(tpe1) if tpe1 else ""
            title = str(tit2) if tit2 else ""
            album = str(talb) if talb else ""
        elif suffix == ".m4a":
            mp4 = mutagen.mp4.MP4(str(path))
            if mp4.tags is not None:
                art_vals = mp4.tags.get("\xa9ART")
                nam_vals = mp4.tags.get("\xa9nam")
                alb_vals = mp4.tags.get("\xa9alb")
                artist = str(art_vals[0]) if art_vals else ""
                title = str(nam_vals[0]) if nam_vals else ""
                album = str(alb_vals[0]) if alb_vals else ""
        elif suffix == ".flac":
            flac = mutagen.flac.FLAC(str(path))
            if flac.tags is not None:
                art_vals = flac.tags.get("ARTIST")
                tit_vals = flac.tags.get("TITLE")
                alb_vals = flac.tags.get("ALBUM")
                artist = art_vals[0] if art_vals else ""
                title = tit_vals[0] if tit_vals else ""
                album = alb_vals[0] if alb_vals else ""
        elif suffix == ".ogg":
            ogg = mutagen.oggvorbis.OggVorbis(str(path))
            if ogg.tags is not None:
                art_vals = ogg.tags.get("ARTIST")
                tit_vals = ogg.tags.get("TITLE")
                alb_vals = ogg.tags.get("ALBUM")
                artist = art_vals[0] if art_vals else ""
                title = tit_vals[0] if tit_vals else ""
                album = alb_vals[0] if alb_vals else ""
    except Exception as exc:
        logger.debug("Could not read track metadata from %s: %s", path, exc)
        return "", "", ""

    return artist, title, album


def _lookup_release_by_recordings(audio_files: list[Path]) -> ReleaseInfo:
    """Look up each track via MusicBrainz recordings search, then reconcile to the
    most common release MBID across all tracks.

    Raises TaggingError if no tracks have title tags or no recording results were found.
    """
    votes: Counter[str] = Counter()

    for path in audio_files:
        artist, title, album = _read_track_metadata(path)
        if not title:
            logger.debug("Skipping per-track vote for %s: no title tag", path)
            continue

        logger.debug(
            "Per-track MB search: recording=%r artist=%r release=%r",
            title,
            artist,
            album,
        )
        result = _mb_call(
            musicbrainzngs.search_recordings,
            recording=title,
            artist=artist,
            release=album,
            limit=3,
        )
        recordings = result.get("recording-list", [])
        if not recordings:
            logger.debug("No recording results for %r by %r", title, artist)
            continue

        # Use only the top result; accumulate votes for every release it appears on
        top = recordings[0]
        for rel in top.get("release-list", []):
            rel_id = rel.get("id", "")
            if rel_id:
                votes[rel_id] += 1

    if not votes:
        raise TaggingError(
            "no per-track recording results found — falling back to album-level search"
        )

    winning_mbid = votes.most_common(1)[0][0]
    logger.debug(
        "Per-track reconciliation: winning release=%s (votes=%s)",
        winning_mbid,
        dict(votes.most_common(5)),
    )

    detail = _mb_call(
        musicbrainzngs.get_release_by_id,
        winning_mbid,
        includes=_RELEASE_INCLUDES,
    )
    return _parse_release(detail["release"])


@dataclass(frozen=True)
class ReleaseChoice:
    """The release a lookup chose, and its ranking (KAMP-76, KAMP-861).

    *ranking* is every hydrated candidate, best first, with its component
    scores, the margin and the close-runner-up flag. Since KAMP-861 every
    lookup path ranks; None remains only for callers that build a choice
    without one.

    *source* names the path: ``"album"`` (one album search that every title
    and length confirmed, KAMP-894), ``"recordings"`` (tier 1's per-track
    searches), ``"album_search"`` (tier 2, always one candidate, margin
    None) or ``"mbid"`` (:func:`rank_by_mbid`). A single-candidate path has
    no runner-up to compare, so a consumer may want to treat it apart.
    *best_raw* is the winner's hydrated release dict. *top_raws* are the
    ranked candidates' dicts, best first, at most :data:`_TOP_RAWS`: the
    review keeps them (KAMP-845) so "pick another release" needs no
    MusicBrainz request for them.
    """

    release: ReleaseInfo
    ranking: ReleaseRanking | None = None
    source: str = ""
    best_raw: dict[str, Any] | None = None
    top_raws: tuple[dict[str, Any], ...] = ()


def _as_observed(track: tuple[str, str, str] | ObservedTrack) -> ObservedTrack:
    if isinstance(track, ObservedTrack):
        return track
    artist, title, album = track
    return ObservedTrack(title=title, artist=artist, album=album)


def _tier_one_candidates(observed: list[ObservedTrack]) -> list[str]:
    """Release MBIDs to hydrate, best first, at most _MAX_MB_CANDIDATES.

    Each track's top recording hit votes for every release it is on. Rank
    by votes, then the earliest date any search result gave, then MBID:
    every edition of an album carries the same recordings, so their votes
    tie, and the old insertion-order tie-break picked whichever edition
    MusicBrainz listed first. The scorer then decides among these only.
    """
    votes: Counter[str] = Counter()
    dates: dict[str, str] = {}
    for t in observed:
        if not t.title:
            logger.debug("Skipping per-track vote: no title in provided metadata")
            continue
        result = _mb_call(
            musicbrainzngs.search_recordings,
            recording=t.title,
            artist=t.artist,
            release=t.album,
            limit=3,
        )
        recordings = result.get("recording-list", [])
        if not recordings:
            continue
        for rel in recordings[0].get("release-list", []):
            rel_id = rel.get("id", "")
            if not rel_id:
                continue
            votes[rel_id] += 1
            date = rel.get("date", "") or ""
            if date and date_sort_key(date) < date_sort_key(dates.get(rel_id, "")):
                dates[rel_id] = date
    ranked = sorted(
        votes, key=lambda m: (-votes[m], date_sort_key(dates.get(m, "")), m)
    )
    logger.debug("Per-track candidates: %s", [(m, votes[m]) for m in ranked[:10]])
    return ranked[:_MAX_MB_CANDIDATES]


#: Release bodies one lookup already has, by the MBID asked for; None is a
#: release that is gone or can't be parsed.
_Fetched = dict[str, dict[str, Any] | None]


def _hydrate(mbids: list[str], fetched: _Fetched | None = None) -> list[dict[str, Any]]:
    """Full release dicts for *mbids*, in order; missing and unparseable
    releases are skipped (the vinyl "A1" case is parsed, see _parse_release).
    A transient MusicBrainz failure still raises, as before KAMP-76: a
    network error must not quietly change which release is chosen.

    KAMP-862: only the body's parse is skipped on ValueError/KeyError. A
    ValueError from the transport itself (the broker refusing a function,
    a programming error) used to be swallowed here as "unparseable", so
    a broken broker read as "no release found"; it now propagates, like
    ``_first_usable_release`` always let it.

    KAMP-894: *fetched* holds what this lookup already asked for, answers
    and 404s alike, and is added to; nothing in it is requested again."""
    fetched = {} if fetched is None else fetched
    raws = (_release_body(mbid, fetched) for mbid in mbids)
    return [raw for raw in raws if raw is not None]


def _release_body(mbid: str, fetched: _Fetched) -> dict[str, Any] | None:
    """One release's full dict, or None if it is gone or can't be parsed.
    Any other failure raises (see :func:`_hydrate`)."""
    if mbid in fetched:
        return fetched[mbid]
    fetched[mbid] = None
    try:
        detail = _mb_call(
            musicbrainzngs.get_release_by_id, mbid, includes=_RELEASE_INCLUDES
        )
    except ReleaseNotFoundError:
        logger.debug("Candidate release %s not found; skipped", mbid)
        return None
    try:
        raw: dict[str, Any] = detail["release"]
        _parse_release(raw)
    except (ValueError, KeyError) as exc:
        logger.debug("Skipping candidate release %s: %s", mbid, exc)
        return None
    fetched[mbid] = raw
    return raw


#: Hits one album-first search asks for: the most MusicBrainz gives. It costs
#: the same one request as five, and an edition that isn't on the page can't
#: be shortlisted.
_ALBUM_FIRST_LIMIT = 100


def _album_first(
    observed: list[ObservedTrack], fetched: _Fetched
) -> ReleaseChoice | None:
    """The release one album search settles, or None to ask about each track.

    KAMP-894: a search per track costs a request per track, at one request
    a second. A well-tagged album is found by its name, and the files'
    titles and lengths then confirm the release or they don't.
    :func:`is_conclusive` is strict because None only costs requests, while
    a wrong yes hides an edition the per-track searches would have found.

    One search (two if an edition suffix has to go) and at most
    _MAX_MB_CANDIDATES lookups; the lookups are skipped when no hit could be
    conclusive. Every edition that could be a close runner-up is looked up,
    not only those with the right track count: one track more is still close,
    which the decision flags and the review offers.
    """
    if not fully_described(observed):
        return None
    first = observed[0]
    hits = _search_release_candidates_raw(
        first.album_artist or first.artist, first.album, _ALBUM_FIRST_LIMIT
    )
    short = [
        hit
        for hit in shortlist_hits(observed, hits, _MAX_MB_CANDIDATES)
        if worth_looking_up(hit)
    ]
    if not any(could_be_conclusive(hit) for hit in short):
        logger.debug("Album search: no edition fits; searching per track")
        return None
    if page_may_be_cut(observed, hits, _ALBUM_FIRST_LIMIT):
        logger.debug("Album search: more editions than one page; searching per track")
        return None
    # By the id that came back: the index still lists a merged release, which
    # answers as its target and would be its own close runner-up.
    raws = {
        str(raw.get("id", "")): raw
        for raw in _hydrate([hit.mbid for hit in short], fetched)
    }
    if not raws:
        return None
    best = rank_releases(observed, list(raws.values())).best
    if not is_conclusive(observed, raws[best.mbid], best):
        logger.debug("Album search: %s is not conclusive", best.mbid)
        return None
    return _ranked_choice(observed, list(raws.values()), "album")


def choose_release(
    tracks: Sequence[tuple[str, str, str] | ObservedTrack],
) -> ReleaseChoice:
    """Choose a MusicBrainz release for one album's tracks (KAMP-76).

    Album first (:func:`_album_first`, KAMP-894): one search by the album's
    name, used only when the files confirm its best release completely.
    Otherwise the tiers below run exactly as if it had not been asked,
    except that no release is looked up twice.

    Tier 1: per-track recording searches collect candidate releases
    (:func:`_tier_one_candidates`), up to _MAX_MB_CANDIDATES are hydrated,
    and :func:`kamp_core.release_scoring.rank_releases` picks the one the
    files' evidence supports best. Requests: one search per titled track
    plus at most _MAX_MB_CANDIDATES lookups (one before KAMP-76).

    Tier 2, when no track yields a candidate or none hydrates: the
    album-level search on the first track's artist and album, unchanged.

    *tracks* are :class:`ObservedTrack` (with lengths, discs and numbers,
    which the scorer uses) or bare ``(artist, title, album)`` tuples.
    Raises TaggingError if no release can be found.
    """
    if not tracks:
        raise TaggingError("No tracks provided for MusicBrainz lookup")
    observed = [_as_observed(t) for t in tracks]

    fetched: _Fetched = {}
    settled = _album_first(observed, fetched)
    if settled is not None:
        return settled

    raws = _hydrate(_tier_one_candidates(observed), fetched)
    if raws:
        return _ranked_choice(observed, raws, "recordings")

    # Tier 2: album-level artist + album search using first track's data
    first = observed[0]
    logger.debug(
        "No per-track candidates; falling back to album-level search:"
        " artist=%r album=%r",
        first.artist,
        first.album,
    )
    _release, raw = _search_release_with_raw(first.artist, first.album, fetched)
    # KAMP-861: scored as a single candidate, so the evidence decision sees
    # a real ranking (margin None) instead of "unranked", which it always
    # held. The search and its one lookup are unchanged; scoring is local.
    return _ranked_choice(observed, [raw], "album_search")


def _ranked_choice(
    observed: list[ObservedTrack], raws: list[dict[str, Any]], source: str
) -> ReleaseChoice:
    """Rank *raws* against *observed*, log the choice, and return it.

    ``rank_releases`` is read from the module global, so the tag-compare
    evidence child's spy on it fires on every path.
    """
    ranking = rank_releases(observed, raws)
    best = ranking.best
    margin = ranking.margin
    # Read by the tag-compare harness's child (score histogram); keep the
    # wording or update scripts/harness/tagcompare/child.py with it. The
    # path suffix goes last, after " close-runner-up", so that regex (which
    # is unanchored at the end) still reads the flag; tier 1 has none.
    logger.info(
        "Release scoring: chose %s score=%.3f margin=%s candidates=%d%s%s",
        best.mbid,
        best.score,
        "none" if margin is None else f"{margin:.3f}",
        len(ranking.ranked),
        " close-runner-up" if ranking.close_runner_up else "",
        "" if source == "recordings" else f" via={source}",
    )
    winner = next(r for r in raws if r.get("id") == best.mbid)
    by_id = {str(r.get("id", "")): r for r in raws}
    top = tuple(by_id[c.mbid] for c in ranking.ranked[:_TOP_RAWS] if c.mbid in by_id)
    return ReleaseChoice(_parse_release(winner), ranking, source, winner, top)


#: Ranked candidates a choice carries for the review (KAMP-845).
_TOP_RAWS = 3


def lookup_release_from_tracks(
    tracks: Sequence[tuple[str, str, str] | ObservedTrack],
) -> ReleaseInfo:
    """Look up a MusicBrainz release for one album's tracks.

    Equivalent to the tier-1 + tier-2 path in tag_directory, but accepts
    pre-parsed metadata instead of reading from audio files, and since
    KAMP-76 chooses among tier 1's candidates by evidence (see
    :func:`choose_release`, which also returns the ranking). Does not
    perform AcoustID fingerprinting (tier-0) since that requires audio data.

    Used by KampMusicBrainzTagger (the extension wrapper) which receives
    TrackMetadata objects and has no access to the underlying audio files.

    Raises:
        TaggingError: If no release can be found.
    """
    return choose_release(tracks).release


def rank_by_mbid(
    tracks: Sequence[tuple[str, str, str] | ObservedTrack],
    mbids: Sequence[str],
) -> ReleaseChoice:
    """Rank the releases the files claim by MBID (KAMP-861).

    Looks up each distinct MBID in first-seen order, at most
    _MAX_MB_CANDIDATES (one request each, no searches), and ranks what
    hydrates against *tracks*. A 404 or an unparseable release is skipped
    (via :func:`_hydrate`); a 400/401 or a request that fails after retries
    propagates (LookupRefusedError, LookupUnavailableError). A merged MBID
    comes back as its target, so
    candidates are de-duplicated by the returned id.

    What it proves: files tagged from the release they claim agree with it
    on album, artist and titles by construction, so only lengths and
    per-medium track counts are independent evidence. It catches a claim
    the files contradict, not a wrong claim the tags were copied from.

    Not called by the pipeline yet. KAMP-862 wires it into the all-tagged
    branch and must call it as ``tagger.rank_by_mbid`` (so the evidence
    harness's spy fires), read the observed tracks before the local repair,
    and bound its latency.

    Raises NoReleaseFoundError (never ReleaseNotFoundError) when no MBID
    resolves.
    """
    observed = [_as_observed(t) for t in tracks]
    distinct = list(dict.fromkeys(m for m in mbids if m))[:_MAX_MB_CANDIDATES]
    raws: list[dict[str, Any]] = []
    seen: set[str] = set()
    for raw in _hydrate(distinct):
        rid = str(raw.get("id", ""))
        if rid in seen:
            continue
        seen.add(rid)
        raws.append(raw)
    if not raws:
        raise NoReleaseFoundError("none of the files' release MBIDs resolved")
    return _ranked_choice(observed, raws, "mbid")


_MAX_MB_CANDIDATES = 5


def search_release_candidates(
    artist: str, album: str, limit: int = 10
) -> list[ReleaseInfo]:
    """Return up to *limit* shallow release candidates from ONE search call.

    Designed for the manual album-edit picker (KAMP-584): no per-candidate
    get_release_by_id hydration, so the whole lookup is a single rate-limited
    MB request.  Candidates carry only search-result fields (title, artist,
    date, label, type — all per-release optional in MB search results) and
    always have an empty ``tracks`` dict; callers hydrate a candidate on
    demand via lookup_release_by_mbid.
    """
    candidates: list[ReleaseInfo] = []
    for raw in _search_release_candidates_raw(artist, album, limit):
        try:
            candidates.append(_parse_release(raw))
        except (ValueError, KeyError) as exc:
            logger.debug("Skipping unparseable search result: %s", exc)
            continue
    return candidates


def lookup_release_by_mbid(mbid: str) -> ReleaseInfo:
    """Fetch and parse one release by MBID (full detail, including tracks).

    Raises ReleaseNotFoundError fast on HTTP 404 (no retry backoff — a
    missing release is deterministic).  Note that a merged MBID resolves to
    the merge target, so the returned ReleaseInfo.mbid may differ from the
    requested one; callers should use the returned id.

    Uses _RELEASE_INCLUDES, like every other lookup, so the picker shows
    each track's credited artist (KAMP-583) and the pipeline writes it
    (KAMP-866).
    """
    detail = _mb_call(
        musicbrainzngs.get_release_by_id,
        mbid,
        includes=_RELEASE_INCLUDES,
    )
    return _parse_release(detail["release"])


def fetch_release_raw_once(mbid: str) -> dict[str, Any]:
    """One release lookup with ONE transport call: no ``_mb_call`` retries.

    For a click (the Review API's "pick another release", KAMP-845). The
    KAMP-808 rule: a user click must not retry into an outage or a rate
    limit, because each retry escalates or resets the shared state the
    background work earned. A 404 raises ReleaseNotFoundError, a 400/401
    LookupRefusedError, anything else LookupUnavailableError (the caller
    starts its cooldown). Returns the raw release dict.

    Inside the one call a busy server is asked again, and musicbrainzngs
    retries its own failures, but only within ``mb_retry.click_limits``: at
    most 8 requests, and none once the caller has stopped waiting
    (``review_api.FETCH_DEADLINE_S``), wherever the call runs (KAMP-895).
    """
    try:
        with mb_retry.limited(mb_retry.click_limits()):
            detail = _transport(
                musicbrainzngs.get_release_by_id,
                (mbid,),
                {"includes": _RELEASE_INCLUDES},
            )
    except (musicbrainzngs.WebServiceError, musicbrainzngs.NetworkError) as exc:
        code = getattr(getattr(exc, "cause", None), "code", None)
        if code == 404:
            raise ReleaseNotFoundError(f"MusicBrainz has no release {mbid}") from exc
        if code in _NOT_RETRIED:
            raise LookupRefusedError(
                f"MusicBrainz refused the request (HTTP {code}): {exc}"
            ) from exc
        raise LookupUnavailableError(
            f"MusicBrainz request failed (one attempt): {exc}"
        ) from exc
    raw: dict[str, Any] = detail["release"]
    return raw


#: HTTP statuses _mb_call does not retry besides 404: a bad request and an
#: authentication failure answer the same every time. Not 429 (a rate
#: limit) and not 5xx, which are transient. musicbrainzngs retries most of
#: those up to 8 times itself, so a key that keeps failing costs up to 32
#: HTTP requests through the 4 attempts here. A 503 is handled apart.
_NOT_RETRIED = frozenset({400, 401})


#: How one ``_mb_call`` attempt reaches MusicBrainz: ``(fn, args, kwargs)``
#: to the response. KAMP-861: a daemon installs the broker client
#: (``mb_broker.BrokerTransport``) so every process shares one limiter.
MbTransport = Callable[[Callable[..., Any], tuple[Any, ...], dict[str, Any]], Any]


def _in_process(
    fn: Callable[..., Any], args: tuple[Any, ...], kwargs: dict[str, Any]
) -> Any:
    return fn(*args, **kwargs)


_transport: MbTransport = _in_process


def set_mb_transport(transport: MbTransport | None) -> MbTransport:
    """Install *transport* for this process (None: in process); returns the
    previous one so a worker can restore it in ``finally``."""
    global _transport
    previous = _transport
    _transport = transport or _in_process
    return previous


def get_mb_transport() -> MbTransport:
    return _transport


def _mb_call(fn: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
    """Call a musicbrainzngs function, retrying on transient errors with exponential backoff.

    Each attempt goes through the process's transport (in process unless a
    daemon installed the broker client, KAMP-861); the retry rules below
    apply to whatever it raises. The broker client sends only real
    allowlisted musicbrainzngs functions, so a spy that wraps *fn* in a
    closure (the tag-compare evidence child does) works only in process;
    a spy on the broker path must wrap the transport instead.

    All attempts together send at most ``mb_retry.LOOKUP_REQUESTS``
    (KAMP-895): each one is told what the ones before it left.
    """
    delay = 1.0
    max_retries = 3
    mb_http_log.reset_total()
    for attempt in range(max_retries + 1):
        try:
            with mb_retry.limited(mb_retry.import_limits(mb_http_log.total())):
                return _transport(fn, args, kwargs)
        except (musicbrainzngs.WebServiceError, musicbrainzngs.NetworkError) as exc:
            # A 404 is deterministic — retrying only burns the backoff delay.
            cause = getattr(exc, "cause", None)
            code = getattr(cause, "code", None)
            if code == 404:
                raise ReleaseNotFoundError(
                    f"MusicBrainz entity not found: {exc}"
                ) from exc
            if code in _NOT_RETRIED:
                # So is a 400/401 (KAMP-856): the same request gets the same
                # answer, so three retries were three wasted requests and 7 s
                # of back-off. Not ReleaseNotFoundError, which _hydrate would
                # swallow and so change the chosen release.
                raise LookupRefusedError(
                    f"MusicBrainz refused the request (HTTP {code}): {exc}"
                ) from exc
            if code == 503:
                # The call has already asked for as long as it may; four of
                # those in a row was the stacking KAMP-895 removed.
                raise LookupUnavailableError(
                    f"MusicBrainz is busy (HTTP 503): {exc}"
                ) from exc
            if (
                attempt == max_retries
                or mb_http_log.total() >= mb_retry.LOOKUP_REQUESTS
            ):
                raise LookupUnavailableError(
                    f"MusicBrainz request failed after {attempt} retries: {exc}"
                ) from exc
            logger.warning(
                "MusicBrainz request failed (attempt %d/%d), retrying in %gs: %s",
                attempt + 1,
                max_retries,
                delay,
                exc,
            )
            time.sleep(delay)
            delay *= 2


def _search_release(artist: str, album: str) -> ReleaseInfo:
    """Return the single best-matching release (see _first_usable_release)."""
    return _search_release_with_raw(artist, album)[0]


def _search_release_with_raw(
    artist: str, album: str, fetched: _Fetched | None = None
) -> tuple[ReleaseInfo, dict[str, Any]]:
    """The best-matching release and its hydrated dict, which tier 2's
    ranking scores (KAMP-861). Raises NoReleaseFoundError (never
    ReleaseNotFoundError) when no candidate hydrates and parses."""
    found = _first_usable_release(artist, album, fetched)
    if found is not None:
        return found
    raise NoReleaseFoundError(
        f"No parseable MusicBrainz release for artist={artist!r} album={album!r}"
    )


def _search_release_candidates_raw(
    artist: str, album: str, limit: int
) -> list[dict[str, Any]]:
    """Run one search_releases call and return raw result dicts sorted best-first.

    Retries once with any iTunes edition suffix stripped from the album name
    (e.g. "Abbey Road (Super Deluxe Edition)" → "Abbey Road") when the first
    attempt returns nothing.  Shared by the pipeline hydrate paths
    (_album_first, _first_usable_release) and the manual shallow path
    (search_release_candidates) so the retry and ordering logic never
    diverge.
    """
    logger.debug("MusicBrainz search: artist=%r release=%r", artist, album)
    result = _mb_call(
        musicbrainzngs.search_releases,
        artist=artist,
        release=album,
        limit=limit,
    )

    raw_releases: list[dict[str, Any]] = result.get("release-list", [])
    logger.debug("MusicBrainz returned %d result(s)", len(raw_releases))

    if not raw_releases:
        cleaned = _EDITION_RE.sub("", album).strip()
        if cleaned != album:
            logger.debug(
                "No results for %r; retrying with cleaned name %r", album, cleaned
            )
            result = _mb_call(
                musicbrainzngs.search_releases,
                artist=artist,
                release=cleaned,
                limit=limit,
            )
            raw_releases = result.get("release-list", [])

    # Sort candidates: highest score first; break ties by earliest release date so
    # original/digital releases (e.g. 2020-03-27) beat later vinyl reissues (2021-04-30).
    def _sort_key(r: dict[str, Any]) -> tuple[int, str]:
        score = int(r.get("ext:score", 0))
        date = r.get("date", "") or "9999"
        return (-score, date)

    return sorted(raw_releases, key=_sort_key)


def _first_usable_release(
    artist: str, album: str, fetched: _Fetched | None = None
) -> tuple[ReleaseInfo, dict[str, Any]] | None:
    """The first search result, best first, that hydrates and parses; None
    if none does.

    Composes the shared raw search with per-candidate get_release_by_id
    hydration (search_releases returns minimal data). It used to hydrate
    up to _MAX_MB_CANDIDATES and its one caller took the first, so up to
    four lookups per album went unused (KAMP-856). It now stops at the
    first usable one, which is the same release by construction. The
    search keeps its limit, so its request (and cache key) is unchanged.
    A failure on a later candidate it no longer fetches (a 404, a missing
    id, a request that fails after retries) used to escape and quarantine
    the album; now the album is tagged with the earlier release.

    KAMP-861: a 404 on a fetched candidate is skipped like an unparseable
    one. The search index can list a release that has since been deleted
    or merged, and that used to quarantine the album. Each 404 costs
    exactly one lookup; every other failure (400, 401, retries exhausted)
    still raises at once. When every candidate 404s the caller raises
    NoReleaseFoundError, never ReleaseNotFoundError.

    KAMP-894: *fetched* is as in :func:`_hydrate`.
    """
    fetched = {} if fetched is None else fetched
    for candidate in _search_release_candidates_raw(artist, album, _MAX_MB_CANDIDATES):
        raw = _release_body(candidate["id"], fetched)
        if raw is not None:
            return _parse_release(raw), raw
    return None


def _flatten_artist_credit(artist_credit: list[Any]) -> str:
    """Render a musicbrainzngs artist-credit list as its display string.

    musicbrainzngs returns a flat list alternating between name-credit dicts
    and joinphrase strings (e.g. [{"name": "Ali"}, " & ", {"name": "Charif"}]),
    so the display name is the walk over both. A credit dict may carry the
    printed name directly or only the nested artist's name.

    (musicbrainzngs computes the same thing as "artist-credit-phrase", but only
    when it parses real XML — our tests mock get_release_by_id and hand-write
    dicts, which never carry that key, so the walk stays ours.)
    """
    return "".join(
        (
            item
            if isinstance(item, str)
            else (item.get("name") or item.get("artist", {}).get("name", ""))
        )
        for item in artist_credit
    ).strip()


def _parse_release(raw: dict[str, Any]) -> ReleaseInfo:
    mbid: str = raw["id"]
    title: str = raw.get("title", "")
    release_date: str = raw.get("date", "")

    release_group = raw.get("release-group", {})
    release_group_mbid: str = release_group.get("id", "")
    release_type: str = release_group.get("primary-type", "")
    original_date: str = release_group.get("first-release-date", "")

    artist_credit = raw.get("artist-credit", [])
    credits = [c for c in artist_credit if isinstance(c, dict)]
    artists = [c.get("name") or c.get("artist", {}).get("name", "") for c in credits]
    artist = _flatten_artist_credit(artist_credit)
    album_artist = artist
    artist_sort = " ".join(c.get("artist", {}).get("sort-name", "") for c in credits)
    album_artist_sort = artist_sort
    artist_mbids = [c.get("artist", {}).get("id", "") for c in credits]
    album_artist_mbid = artist_mbids[0] if artist_mbids else ""

    # Label info — first entry wins; label may be absent (e.g. self-released)
    label_info_list = raw.get("label-info-list", [])
    label = ""
    catalog_number = ""
    if label_info_list:
        first = label_info_list[0]
        label = first.get("label", {}).get("name", "") if first.get("label") else ""
        catalog_number = first.get("catalog-number", "")

    medium_list = raw.get("medium-list", [])
    total_discs = len(medium_list) or 1

    tracks: dict[str, TrackInfo] = {}
    for medium in medium_list:
        disc_num = int(medium.get("position", 1))
        track_list = medium.get("track-list", [])
        total_tracks = len(track_list)
        for track_raw in track_list:
            # Vinyl releases use non-numeric track numbers like "A1", "B2".
            # Fall back to the 1-based position within the medium so the parser
            # does not crash; track matching for non-numeric tracks will rely on
            # position rather than the printed side+number.
            num_str = str(track_raw.get("number", ""))
            if num_str.isdigit():
                track_num = int(num_str)
            else:
                pos = track_raw.get("position", 0)
                track_num = int(pos) if str(pos).isdigit() else 0
            recording = track_raw.get("recording", {})
            key = f"{disc_num}-{track_num}"
            # Track-level credit is what this release prints for the track — the
            # compilation case, where it diverges from the release artist. Empty
            # when the body carries no credit (KAMP-583, KAMP-866).
            tracks[key] = TrackInfo(
                number=track_num,
                disc=disc_num,
                title=recording.get("title", ""),
                recording_mbid=recording.get("id", ""),
                total_tracks=total_tracks,
                artist=_flatten_artist_credit(track_raw.get("artist-credit", [])),
            )

    return ReleaseInfo(
        mbid=mbid,
        release_group_mbid=release_group_mbid,
        title=title,
        artist=artist,
        album_artist=album_artist,
        release_date=release_date,
        tracks=tracks,
        artist_sort=artist_sort,
        album_artist_sort=album_artist_sort,
        artists=artists,
        artist_mbids=artist_mbids,
        album_artist_mbid=album_artist_mbid,
        label=label,
        catalog_number=catalog_number,
        barcode=raw.get("barcode", ""),
        asin=raw.get("asin", ""),
        release_type=release_type,
        release_status=raw.get("status", ""),
        release_country=raw.get("country", ""),
        original_date=original_date,
        script=raw.get("text-representation", {}).get("script", ""),
        total_discs=total_discs,
    )


def _write_tags(path: Path, release: ReleaseInfo) -> None:
    """Write MusicBrainz-sourced tags to a single file."""
    track_info = _match_track(path, release)

    suffix = path.suffix.lower()
    if suffix == ".mp3":
        _write_mp3_tags(path, release, track_info)
    elif suffix == ".m4a":
        _write_m4a_tags(path, release, track_info)
    elif suffix == ".flac":
        _write_flac_tags(path, release, track_info)
    elif suffix == ".ogg":
        _write_ogg_tags(path, release, track_info)
    else:
        logger.warning("Unsupported format for tagging: %s", path)


def _match_track(path: Path, release: ReleaseInfo) -> TrackInfo | None:
    """Attempt to match a file to a TrackInfo by its existing track number tag."""
    disc = 1
    track_num = 0

    try:
        suffix = path.suffix.lower()
        if suffix == ".mp3":
            mp3_tags = id3.ID3(str(path))
            trck = mp3_tags.get("TRCK")
            if trck:
                parts = str(trck).split("/")
                track_num = int(parts[0]) if parts[0].isdigit() else 0
            tpos = mp3_tags.get("TPOS")
            if tpos:
                parts = str(tpos).split("/")
                disc = int(parts[0]) if parts[0].isdigit() else 1
        elif suffix == ".m4a":
            mp4 = mutagen.mp4.MP4(str(path))
            if mp4.tags is not None:
                trkn_vals = mp4.tags.get("trkn")
                if trkn_vals:
                    track_num = trkn_vals[0][0]  # type: ignore[index]
                disk_vals = mp4.tags.get("disk")
                if disk_vals:
                    disc = disk_vals[0][0]  # type: ignore[index]
        elif suffix == ".flac":
            flac = mutagen.flac.FLAC(str(path))
            if flac.tags is not None:
                trck_vals = flac.tags.get("TRACKNUMBER")
                if trck_vals:
                    trck_s = trck_vals[0].split("/")[0]
                    track_num = int(trck_s) if trck_s.isdigit() else 0
                disc_vals = flac.tags.get("DISCNUMBER")
                if disc_vals:
                    disc_s = disc_vals[0].split("/")[0]
                    disc = int(disc_s) if disc_s.isdigit() else 1
        elif suffix == ".ogg":
            ogg = mutagen.oggvorbis.OggVorbis(str(path))
            if ogg.tags is not None:
                trck_vals = ogg.tags.get("TRACKNUMBER")
                if trck_vals:
                    trck_s = trck_vals[0].split("/")[0]
                    track_num = int(trck_s) if trck_s.isdigit() else 0
                disc_vals = ogg.tags.get("DISCNUMBER")
                if disc_vals:
                    disc_s = disc_vals[0].split("/")[0]
                    disc = int(disc_s) if disc_s.isdigit() else 1
    except Exception:
        return None

    key = f"{disc}-{track_num}"
    return release.tracks.get(key)


def _write_mp3_tags(path: Path, release: ReleaseInfo, track: TrackInfo | None) -> None:
    try:
        tags = id3.ID3(str(path))
    except id3.ID3NoHeaderError:
        tags = id3.ID3()

    # Core tags
    tags["TPE1"] = id3.TPE1(encoding=3, text=release.artist)
    tags["TPE2"] = id3.TPE2(encoding=3, text=release.album_artist)
    tags["TALB"] = id3.TALB(encoding=3, text=release.title)
    tags["TDRC"] = id3.TDRC(encoding=3, text=release.release_date)
    tags["TXXX:MusicBrainz Album Id"] = id3.TXXX(
        encoding=3, desc="MusicBrainz Album Id", text=release.mbid
    )

    # Sort names
    if release.artist_sort:
        tags["TSOP"] = id3.TSOP(encoding=3, text=release.artist_sort)
    if release.album_artist_sort:
        tags["TSO2"] = id3.TSO2(encoding=3, text=release.album_artist_sort)

    # Multi-value artists (semicolon-joined per Picard convention)
    if release.artists:
        tags["TXXX:ARTISTS"] = id3.TXXX(
            encoding=3, desc="ARTISTS", text="; ".join(release.artists)
        )

    # MusicBrainz IDs
    if release.artist_mbids:
        tags["TXXX:MusicBrainz Artist Id"] = id3.TXXX(
            encoding=3,
            desc="MusicBrainz Artist Id",
            text="; ".join(release.artist_mbids),
        )
    if release.album_artist_mbid:
        tags["TXXX:MusicBrainz Album Artist Id"] = id3.TXXX(
            encoding=3,
            desc="MusicBrainz Album Artist Id",
            text=release.album_artist_mbid,
        )
    if release.release_group_mbid:
        tags["TXXX:MusicBrainz Release Group Id"] = id3.TXXX(
            encoding=3,
            desc="MusicBrainz Release Group Id",
            text=release.release_group_mbid,
        )

    # Release metadata
    if release.release_type:
        tags["TXXX:MusicBrainz Album Type"] = id3.TXXX(
            encoding=3, desc="MusicBrainz Album Type", text=release.release_type
        )
    if release.release_status:
        tags["TXXX:MusicBrainz Album Status"] = id3.TXXX(
            encoding=3, desc="MusicBrainz Album Status", text=release.release_status
        )
    if release.release_country:
        tags["TXXX:MusicBrainz Album Release Country"] = id3.TXXX(
            encoding=3,
            desc="MusicBrainz Album Release Country",
            text=release.release_country,
        )
    if release.original_date:
        tags["TDOR"] = id3.TDOR(encoding=3, text=release.original_date)
    if release.label:
        tags["TPUB"] = id3.TPUB(encoding=3, text=release.label)
    if release.catalog_number:
        tags["TXXX:CATALOGNUMBER"] = id3.TXXX(
            encoding=3, desc="CATALOGNUMBER", text=release.catalog_number
        )
    if release.barcode:
        tags["TXXX:BARCODE"] = id3.TXXX(
            encoding=3, desc="BARCODE", text=release.barcode
        )
    if release.asin:
        tags["TXXX:ASIN"] = id3.TXXX(encoding=3, desc="ASIN", text=release.asin)
    if release.script:
        tags["TXXX:SCRIPT"] = id3.TXXX(encoding=3, desc="SCRIPT", text=release.script)

    # Track and disc numbers with totals
    if track is not None:
        total_trck = (
            f"{track.number}/{track.total_tracks}"
            if track.total_tracks
            else str(track.number)
        )
        total_tpos = (
            f"{track.disc}/{release.total_discs}"
            if release.total_discs > 1
            else str(track.disc)
        )
        tags["TRCK"] = id3.TRCK(encoding=3, text=total_trck)
        tags["TPOS"] = id3.TPOS(encoding=3, text=total_tpos)
        tags["TIT2"] = id3.TIT2(encoding=3, text=track.title)
        if track.recording_mbid:
            set_recording_mbid(tags, track.recording_mbid)

    tags.save(str(path))
    logger.debug("Wrote MP3 tags to %s", path)


def _write_m4a_tags(path: Path, release: ReleaseInfo, track: TrackInfo | None) -> None:
    audio = mutagen.mp4.MP4(str(path))
    if audio.tags is None:
        audio.add_tags()

    assert audio.tags is not None

    def _ff(value: str) -> list[mutagen.mp4.MP4FreeForm]:
        """Wrap a string as a single-element MP4FreeForm list."""
        return [mutagen.mp4.MP4FreeForm(value.encode())]

    # Core tags
    audio.tags["\xa9ART"] = [release.artist]
    audio.tags["aART"] = [release.album_artist]
    audio.tags["\xa9alb"] = [release.title]
    audio.tags["\xa9day"] = [release.release_date]
    audio.tags["----:com.apple.iTunes:MusicBrainz Album Id"] = _ff(release.mbid)

    # Sort names
    if release.artist_sort:
        audio.tags["soar"] = [release.artist_sort]
    if release.album_artist_sort:
        audio.tags["soaa"] = [release.album_artist_sort]

    # Multi-value artists
    if release.artists:
        audio.tags["----:com.apple.iTunes:ARTISTS"] = _ff("; ".join(release.artists))

    # MusicBrainz IDs
    if release.artist_mbids:
        audio.tags["----:com.apple.iTunes:MusicBrainz Artist Id"] = _ff(
            "; ".join(release.artist_mbids)
        )
    if release.album_artist_mbid:
        audio.tags["----:com.apple.iTunes:MusicBrainz Album Artist Id"] = _ff(
            release.album_artist_mbid
        )
    if release.release_group_mbid:
        audio.tags["----:com.apple.iTunes:MusicBrainz Release Group Id"] = _ff(
            release.release_group_mbid
        )

    # Release metadata
    if release.release_type:
        audio.tags["----:com.apple.iTunes:MusicBrainz Album Type"] = _ff(
            release.release_type
        )
    if release.release_status:
        audio.tags["----:com.apple.iTunes:MusicBrainz Album Status"] = _ff(
            release.release_status
        )
    if release.release_country:
        audio.tags["----:com.apple.iTunes:MusicBrainz Album Release Country"] = _ff(
            release.release_country
        )
    if release.original_date:
        audio.tags["----:com.apple.iTunes:ORIGINALDATE"] = _ff(release.original_date)
        audio.tags["----:com.apple.iTunes:ORIGINALYEAR"] = _ff(
            release.original_date[:4]
        )
    if release.label:
        audio.tags["----:com.apple.iTunes:LABEL"] = _ff(release.label)
    if release.catalog_number:
        audio.tags["----:com.apple.iTunes:CATALOGNUMBER"] = _ff(release.catalog_number)
    if release.barcode:
        audio.tags["----:com.apple.iTunes:BARCODE"] = _ff(release.barcode)
    if release.asin:
        audio.tags["----:com.apple.iTunes:ASIN"] = _ff(release.asin)
    if release.script:
        audio.tags["----:com.apple.iTunes:SCRIPT"] = _ff(release.script)

    # Track and disc numbers with totals
    if track is not None:
        audio.tags["trkn"] = [(track.number, track.total_tracks)]
        audio.tags["disk"] = [(track.disc, release.total_discs)]
        audio.tags["\xa9nam"] = [track.title]
        if track.recording_mbid:
            audio.tags["----:com.apple.iTunes:MusicBrainz Track Id"] = _ff(
                track.recording_mbid
            )

    audio.save()
    logger.debug("Wrote M4A tags to %s", path)


def _assign_vorbis_tags(
    tags: Any, release: ReleaseInfo, track: TrackInfo | None
) -> None:
    """Write MusicBrainz metadata into a Vorbis comment dict (FLAC or OGG).

    Accepts any object that supports ``tags[key] = [value]`` assignment —
    both ``VCFLACDict`` (FLAC) and ``VComment`` (OGG Vorbis) qualify.
    """

    def _v(value: str) -> list[str]:
        return [value]

    # Core tags
    tags["ARTIST"] = _v(release.artist)
    tags["ALBUMARTIST"] = _v(release.album_artist)
    tags["ALBUM"] = _v(release.title)
    tags["DATE"] = _v(release.release_date)
    tags["MUSICBRAINZ_ALBUMID"] = _v(release.mbid)

    # Sort names
    if release.artist_sort:
        tags["ARTISTSORT"] = _v(release.artist_sort)
    if release.album_artist_sort:
        tags["ALBUMARTISTSORT"] = _v(release.album_artist_sort)

    # Multi-value artists
    if release.artists:
        tags["ARTISTS"] = _v("; ".join(release.artists))

    # MusicBrainz IDs
    if release.artist_mbids:
        tags["MUSICBRAINZ_ARTISTID"] = _v("; ".join(release.artist_mbids))
    if release.album_artist_mbid:
        tags["MUSICBRAINZ_ALBUMARTISTID"] = _v(release.album_artist_mbid)
    if release.release_group_mbid:
        tags["MUSICBRAINZ_RELEASEGROUPID"] = _v(release.release_group_mbid)

    # Release metadata
    if release.release_type:
        tags["MUSICBRAINZ_ALBUMTYPE"] = _v(release.release_type)
    if release.release_status:
        tags["MUSICBRAINZ_ALBUMSTATUS"] = _v(release.release_status)
    if release.release_country:
        tags["RELEASECOUNTRY"] = _v(release.release_country)
    if release.original_date:
        tags["ORIGINALDATE"] = _v(release.original_date)
        # ORIGINALYEAR is the year-only portion so players that don't parse
        # ORIGINALDATE still display the original year.
        tags["ORIGINALYEAR"] = _v(release.original_date[:4])
    if release.label:
        tags["LABEL"] = _v(release.label)
    if release.catalog_number:
        tags["CATALOGNUMBER"] = _v(release.catalog_number)
    if release.barcode:
        tags["BARCODE"] = _v(release.barcode)
    if release.asin:
        tags["ASIN"] = _v(release.asin)
    if release.script:
        tags["SCRIPT"] = _v(release.script)

    # Track and disc numbers — write number and total as separate tags per
    # the MusicBrainz Picard convention for Vorbis comments.
    if track is not None:
        tags["TRACKNUMBER"] = _v(str(track.number))
        if track.total_tracks:
            tags["TOTALTRACKS"] = _v(str(track.total_tracks))
        tags["DISCNUMBER"] = _v(str(track.disc))
        tags["TOTALDISCS"] = _v(str(release.total_discs))
        tags["TITLE"] = _v(track.title)
        if track.recording_mbid:
            tags["MUSICBRAINZ_TRACKID"] = _v(track.recording_mbid)


def _write_flac_tags(path: Path, release: ReleaseInfo, track: TrackInfo | None) -> None:
    audio = mutagen.flac.FLAC(str(path))
    if audio.tags is None:
        audio.add_tags()
    assert audio.tags is not None
    _assign_vorbis_tags(audio.tags, release, track)
    audio.save()
    logger.debug("Wrote FLAC tags to %s", path)


def _write_ogg_tags(path: Path, release: ReleaseInfo, track: TrackInfo | None) -> None:
    audio = mutagen.oggvorbis.OggVorbis(str(path))
    # OggVorbis always has a VComment block; no add_tags() call needed.
    if audio.tags is None:  # pragma: no cover — defensive guard
        return
    _assign_vorbis_tags(audio.tags, release, track)
    audio.save()
    logger.debug("Wrote OGG tags to %s", path)
