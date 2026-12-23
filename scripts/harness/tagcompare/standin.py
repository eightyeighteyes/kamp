"""A loopback stand-in for the MusicBrainz web service (KAMP-834).

Serves a synthetic catalogue (``tests/fixtures/musicbrainz/catalogue.json``,
or releases built in code) as MusicBrainz ``/ws/2`` XML, so the cache, the
reference stage and Kamp's own tagger can be exercised end to end without a
single request to musicbrainz.org. It answers the three calls the harness
and Kamp make:

- ``GET /ws/2/release/<mbid>``: the full release (media, tracks, recordings,
  artist credits, release group); unknown ids answer 404.
- ``GET /ws/2/release/?query=release:(..) artist:(..)``: a release search.
- ``GET /ws/2/recording/?query=recording:(..) ...``: a recording search whose
  hits list the releases carrying that recording.

Matching is a deliberately small exact-title match on normalised text; it is
a test double, not a search engine. Anything else answers 400.

:class:`ProbeListener` is the other stand-in: a loopback port that answers
HTTP 200 and counts connections. The Kamp child's refusal self-test aims at
it, never at 47483, where the user's real Kamp listens.
"""

from __future__ import annotations

import json
import re
import threading
import unicodedata
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Iterable, Mapping
from urllib.parse import parse_qs, urlsplit
from xml.sax.saxutils import escape, quoteattr

from ..isolation import REPO_ROOT

#: The committed synthetic catalogue.
FIXTURE_CATALOGUE = REPO_ROOT / "tests" / "fixtures" / "musicbrainz" / "catalogue.json"

_NS = (
    'xmlns="http://musicbrainz.org/ns/mmd-2.0#"'
    ' xmlns:ns2="http://musicbrainz.org/ns/ext#-2.0"'
)


_DISC_SUFFIX = re.compile(r" (?:disc|disk|cd) ?\d{1,2}$")


def _norm(value: str) -> str:
    text = unicodedata.normalize("NFC", value).casefold()
    return " ".join(re.sub(r"[^\w\s]", " ", text).split())


@dataclass
class Catalogue:
    """Releases keyed by MBID, in the catalogue.json shape."""

    releases: dict[str, dict[str, Any]] = field(default_factory=dict)

    @classmethod
    def load(cls, path: Path = FIXTURE_CATALOGUE) -> "Catalogue":
        data = json.loads(path.read_text(encoding="utf-8"))
        return cls.of(data["releases"])

    @classmethod
    def of(cls, releases: Iterable[Mapping[str, Any]]) -> "Catalogue":
        return cls({r["id"]: dict(r) for r in releases})

    def merged(self, other: "Catalogue") -> "Catalogue":
        return Catalogue({**self.releases, **other.releases})

    # ------------------------------------------------------------ rendering

    def release_xml(self, mbid: str) -> bytes | None:
        rel = self.releases.get(mbid)
        if rel is None:
            return None
        return _doc(_release(rel, full=True, score=None))

    def search_releases_xml(self, query: str) -> bytes:
        terms = _lucene_terms(query)
        want_title = _norm(terms.get("release", ""))
        want_artist = _norm(terms.get("artist", ""))
        # MusicBrainz's search ignores an extra "(Disc 1)" in the query; so
        # does the stand-in, for the disc-titles control (KAMP-837).
        bare_title = _DISC_SUFFIX.sub("", want_title)
        hits: list[tuple[int, str]] = []
        for mbid, rel in self.releases.items():
            if not want_title or _norm(rel["title"]) not in (want_title, bare_title):
                continue
            credit = _norm(_credit_phrase(rel["artist_credit"]))
            score = 100 if not want_artist or credit == want_artist else 80
            hits.append((score, mbid))
        hits.sort(key=lambda h: (-h[0], h[1]))
        body = "".join(_release(self.releases[m], full=False, score=s) for s, m in hits)
        return _doc(
            f'<release-list count="{len(hits)}" offset="0">{body}</release-list>'
        )

    def search_recordings_xml(self, query: str) -> bytes:
        title = _norm(_lucene_terms(query).get("recording", ""))
        recordings: dict[str, tuple[dict[str, Any], list[str]]] = {}
        for mbid in sorted(self.releases):
            for medium in self.releases[mbid]["media"]:
                for track in medium["tracks"]:
                    if title and _norm(track["title"]) == title:
                        rec_id = track["recording_id"]
                        entry = recordings.setdefault(rec_id, (track, []))
                        entry[1].append(mbid)
        body = ""
        for rec_id in sorted(recordings):
            track, rels = recordings[rec_id]
            release_list = "".join(
                f"<release id={quoteattr(m)}><title>"
                f"{escape(self.releases[m]['title'])}</title></release>"
                for m in rels
            )
            body += (
                f'<recording id={quoteattr(rec_id)} ns2:score="100">'
                f"<title>{escape(track['title'])}</title>"
                f"<length>{int(track['length'])}</length>"
                f'<release-list count="{len(rels)}">{release_list}</release-list>'
                "</recording>"
            )
        return _doc(
            f'<recording-list count="{len(recordings)}" offset="0">{body}</recording-list>'
        )


def _doc(inner: str) -> bytes:
    return (
        f'<?xml version="1.0" encoding="UTF-8"?><metadata {_NS}>{inner}</metadata>'
    ).encode("utf-8")


def _credit_phrase(credit: list[Mapping[str, str]]) -> str:
    return "".join(c["name"] + c.get("joinphrase", "") for c in credit)


def _artist_credit(credit: list[Mapping[str, str]]) -> str:
    parts = []
    for c in credit:
        join = c.get("joinphrase")
        attr = f" joinphrase={quoteattr(join)}" if join else ""
        parts.append(
            f"<name-credit{attr}><name>{escape(c['name'])}</name>"
            f"<artist id={quoteattr(c['artist_id'])}><name>{escape(c['name'])}</name>"
            f"<sort-name>{escape(c.get('sort_name', c['name']))}</sort-name>"
            "</artist></name-credit>"
        )
    return f"<artist-credit>{''.join(parts)}</artist-credit>"


def _release(rel: Mapping[str, Any], *, full: bool, score: int | None) -> str:
    rg = rel["release_group"]
    score_attr = f' ns2:score="{score}"' if score is not None else ""
    media = rel["media"]
    total = sum(len(m["tracks"]) for m in media)
    medium_xml = ""
    for m in media:
        tracks = m["tracks"]
        if full:
            track_xml = "".join(
                f"<track id={quoteattr(t['recording_id'] + '-t')}>"
                f"<position>{i}</position><number>{escape(t['number'])}</number>"
                f"<title>{escape(t['title'])}</title><length>{int(t['length'])}</length>"
                f"{_artist_credit(t['artist_credit']) if t.get('artist_credit') else ''}"
                f"<recording id={quoteattr(t['recording_id'])}>"
                f"<title>{escape(t['title'])}</title><length>{int(t['length'])}</length>"
                "</recording></track>"
                for i, t in enumerate(tracks, start=1)
            )
            tl = (
                f'<track-list count="{len(tracks)}" offset="0">{track_xml}</track-list>'
            )
        else:
            tl = f'<track-list count="{len(tracks)}"/>'
        medium_xml += (
            f"<medium><position>{int(m['position'])}</position>"
            f"<format>{escape(m.get('format', ''))}</format>{tl}</medium>"
        )
    count_xml = "" if full else f"<track-count>{total}</track-count>"
    return (
        f"<release id={quoteattr(rel['id'])}{score_attr}>"
        f"<title>{escape(rel['title'])}</title>"
        f"<status>{escape(rel.get('status', ''))}</status>"
        f"<date>{escape(rel.get('date', ''))}</date>"
        f"<country>{escape(rel.get('country', ''))}</country>"
        f"{_artist_credit(rel['artist_credit'])}"
        f"<release-group id={quoteattr(rg['id'])} type={quoteattr(rg.get('primary_type', ''))}>"
        f"<title>{escape(rel['title'])}</title>"
        f"<first-release-date>{escape(rg.get('first_release_date', ''))}</first-release-date>"
        f"<primary-type>{escape(rg.get('primary_type', ''))}</primary-type>"
        "</release-group>"
        f'<medium-list count="{len(media)}">{count_xml}{medium_xml}</medium-list>'
        "</release>"
    )


def _lucene_terms(query: str) -> dict[str, str]:
    """``{"release": "x", ...}`` from musicbrainzngs' ``key:(value)`` query.

    musicbrainzngs lower-cases each value and backslash-escapes Lucene's
    special characters, including the parentheses that end a value.
    """
    terms: dict[str, str] = {}
    # A linear scan, not a regex: ``([a-z]+):\(`` retried from every start
    # position is quadratic on a long run of letters, and the query arrives
    # over HTTP. The key scan is bounded by ``i`` so no character is read
    # backwards twice.
    i = 0
    while i < len(query):
        k = query.find(":(", i)
        if k == -1:
            break
        s = k
        while s > i and "a" <= query[s - 1] <= "z":
            s -= 1
        if s == k:  # empty key: not a term, keep looking after this ":("
            i = k + 1
            continue
        j, value = k + 2, []
        while j < len(query) and query[j] != ")":
            if query[j] == "\\" and j + 1 < len(query):
                j += 1
            value.append(query[j])
            j += 1
        terms[query[s:k]] = "".join(value)
        i = j + 1
    return terms


# ---------------------------------------------------------------- servers


class StandInMusicBrainz:
    """The catalogue behind a loopback HTTP server; a context manager.

    ``requests`` records every path served, and ``user_agents`` every
    User-Agent seen, so a test can assert exactly what reached "upstream".
    ``force_status`` maps a path prefix to a status to answer instead (503
    for the retry tests).
    """

    def __init__(self, catalogue: Catalogue) -> None:
        self.catalogue = catalogue
        self.requests: list[str] = []
        self.user_agents: list[str] = []
        self.force_status: dict[str, int] = {}
        self._lock = threading.Lock()
        self._server: ThreadingHTTPServer | None = None

    @property
    def port(self) -> int:
        assert self._server is not None
        return int(self._server.server_address[1])

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    def respond(self, path: str) -> tuple[int, bytes]:
        for prefix, status in self.force_status.items():
            if path.startswith(prefix):
                return status, b"<error><text>forced</text></error>"
        parts = urlsplit(path)
        query = parse_qs(parts.query).get("query", [""])[0]
        if parts.path.rstrip("/") == "/ws/2/release" and query:
            return 200, self.catalogue.search_releases_xml(query)
        if parts.path.rstrip("/") == "/ws/2/recording" and query:
            return 200, self.catalogue.search_recordings_xml(query)
        m = re.fullmatch(r"/ws/2/release/([0-9a-f-]{36})", parts.path)
        if m:
            body = self.catalogue.release_xml(m.group(1))
            if body is None:
                return 404, b"<error><text>Not Found</text></error>"
            return 200, body
        return 400, b"<error><text>unsupported by the stand-in</text></error>"

    def __enter__(self) -> "StandInMusicBrainz":
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self) -> None:  # noqa: N802 - http.server API
                with outer._lock:
                    outer.requests.append(self.path)
                    outer.user_agents.append(self.headers.get("User-Agent", ""))
                status, body = outer.respond(self.path)
                self.send_response(status)
                self.send_header("Content-Type", "application/xml; charset=UTF-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args: Any) -> None:
                pass

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=self._server.serve_forever, daemon=True).start()
        return self

    def __exit__(self, *exc: object) -> None:
        if self._server is not None:
            self._server.shutdown()
            self._server.server_close()


class ProbeListener:
    """A loopback port that answers any request with 200 and counts them.

    The refusal self-test's target. A guarded child must never reach it, so
    after a run ``connections`` must be 0; the negative control (a child
    without the port guard) shows the same probe reaching it.
    """

    def __init__(self) -> None:
        self.connections = 0
        self._server: ThreadingHTTPServer | None = None

    @property
    def port(self) -> int:
        assert self._server is not None
        return int(self._server.server_address[1])

    def __enter__(self) -> "ProbeListener":
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def setup(self) -> None:
                outer.connections += 1
                super().setup()

            def _ok(self) -> None:
                self.send_response(200)
                self.send_header("Content-Length", "5")
                self.end_headers()
                self.wfile.write(b"probe")

            do_GET = _ok
            do_POST = _ok

            def log_message(self, *args: Any) -> None:
                pass

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=self._server.serve_forever, daemon=True).start()
        return self

    def __exit__(self, *exc: object) -> None:
        if self._server is not None:
            self._server.shutdown()
            self._server.server_close()
