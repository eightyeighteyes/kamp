"""One log line for every MusicBrainz refusal (KAMP-892).

Real musicbrainzngs against a loopback server that answers from a script, so
each test sees what upstream's own retry loop does with the wrapper in place.
When a 503 is asked again is tests/test_mb_retry.py's (KAMP-895).
Nothing here reaches musicbrainz.org.
"""

from __future__ import annotations

import inspect
import logging
import threading
import time
import types
import urllib.error
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Callable, Iterator

import musicbrainzngs
import pytest

from kamp_daemon import mb_broker, mb_http_log

mbz: Any = musicbrainzngs.musicbrainz

_OK = (
    b'<?xml version="1.0" encoding="UTF-8"?>'
    b'<metadata xmlns="http://musicbrainz.org/ns/mmd-2.0#"></metadata>'
)
_JSON = b'{"error": "Your requests are exceeding the allowable rate limit."}'
_XML = (
    b'<?xml version="1.0" encoding="UTF-8"?><error>'
    b"<text>Your requests are exceeding the allowable rate limit.</text>"
    b"<text>Please see the documentation.</text></error>"
)
_MBID = "00000000-0000-4000-8000-000000000001"

Answer = tuple[int, dict[str, str], bytes]


def _refusal(
    status: int = 503, body: bytes = _JSON, headers: dict[str, str] | None = None
) -> Answer:
    return (status, headers or {}, body)


class Server:
    """Answers each request with the next scripted answer, then 200s (or the
    last answer for ever, when *repeat* is set)."""

    def __init__(self) -> None:
        self.script: list[Answer] = []
        self.repeat = False
        self.requests: list[str] = []
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self) -> None:  # noqa: N802 - http.server API
                outer.requests.append(self.path)
                answer: Answer = (200, {}, _OK)
                if outer.script:
                    keep = outer.repeat and len(outer.script) == 1
                    answer = outer.script[0] if keep else outer.script.pop(0)
                status, headers, body = answer
                self.send_response(status)
                for name, value in headers.items():
                    self.send_header(name, value)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args: Any) -> None:
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.server.daemon_threads = True
        threading.Thread(
            target=self.server.serve_forever,
            kwargs={"poll_interval": 0.05},
            daemon=True,
        ).start()

    @property
    def host(self) -> str:
        return f"127.0.0.1:{self.server.server_address[1]}"

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()


@pytest.fixture
def sleeps(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    """Record musicbrainzngs's back-off instead of waiting it out."""
    taken: list[float] = []
    fake = types.SimpleNamespace(sleep=taken.append, time=time.time)
    monkeypatch.setattr(mbz, "time", fake)
    return taken


@pytest.fixture
def server(monkeypatch: pytest.MonkeyPatch, sleeps: list[float]) -> Iterator[Server]:
    s = Server()
    monkeypatch.setattr(mbz, "hostname", s.host)
    monkeypatch.setattr(mbz, "https", False)
    monkeypatch.setattr(mbz, "do_rate_limit", False)
    monkeypatch.setattr(mbz, "_useragent", "kamp-test/0 ( refusal log test )")
    monkeypatch.setattr(mbz, "_client", "kamp-test-0")
    yield s
    s.close()


@pytest.fixture(autouse=True)
def _upstream_safe_read(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    # Start each test unwrapped: another module may have installed already.
    monkeypatch.setattr(mbz, "_safe_read", inspect.unwrap(mbz._safe_read))
    caplog.set_level(logging.INFO, logger="kamp_daemon.mb_http_log")


def _lines(caplog: pytest.LogCaptureFixture) -> list[str]:
    return [
        r.getMessage() for r in caplog.records if r.name == "kamp_daemon.mb_http_log"
    ]


def _search() -> Any:
    return musicbrainzngs.search_releases(artist="Secretartist", limit=1)


class TestRefusalLines:
    def test_each_503_is_one_info_line_with_every_field(
        self, server: Server, caplog: pytest.LogCaptureFixture
    ) -> None:
        headers = {
            "Retry-After": "1",
            "X-RateLimit-Zone": "global",
            "X-RateLimit-Who": "everyone",
        }
        server.script = [_refusal(headers=headers), _refusal(headers=headers)]
        mb_http_log.install()
        _search()
        message = "'Your requests are exceeding the allowable rate limit.'"
        assert _lines(caplog) == [
            f"MusicBrainz refused: status=503 fn=search_releases attempt={n} "
            f"zone=global who=everyone retry_after=1 error={message}"
            for n in (1, 2)
        ]
        assert {
            r.levelno for r in caplog.records if r.name.endswith("mb_http_log")
        } == {logging.INFO}
        assert "Secretartist" not in "".join(_lines(caplog))

    def test_the_attempt_number_restarts_with_each_call(
        self, server: Server, caplog: pytest.LogCaptureFixture
    ) -> None:
        mb_http_log.install()
        for _ in range(2):
            server.script = [_refusal()]
            _search()
        assert [" attempt=1 " in line for line in _lines(caplog)] == [True, True]

    def test_a_429_is_logged(
        self, server: Server, caplog: pytest.LogCaptureFixture
    ) -> None:
        server.script = [_refusal(429)]
        mb_http_log.install()
        _search()
        assert len(_lines(caplog)) == 1
        assert "status=429" in _lines(caplog)[0]

    @pytest.mark.parametrize("status", [500, 502, 404])
    def test_other_statuses_are_not(
        self, status: int, server: Server, caplog: pytest.LogCaptureFixture
    ) -> None:
        server.script = [_refusal(status)]
        mb_http_log.install()
        if status == 404:
            with pytest.raises(musicbrainzngs.ResponseError):
                _search()
        else:
            _search()
        assert _lines(caplog) == []

    @pytest.mark.parametrize(
        "call, name",
        [
            (_search, "search_releases"),
            (
                lambda: musicbrainzngs.search_recordings(recording="x", limit=1),
                "search_recordings",
            ),
            (
                lambda: musicbrainzngs.get_release_by_id(_MBID),
                "get_release_by_id",
            ),
            (
                lambda: musicbrainzngs.get_recording_by_id(_MBID),
                "get_recording_by_id",
            ),
        ],
    )
    def test_the_function_is_named_from_the_url(
        self,
        call: Callable[[], Any],
        name: str,
        server: Server,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        server.script = [_refusal()]
        mb_http_log.install()
        call()
        assert f" fn={name} " in _lines(caplog)[0]
        assert {name} <= mb_broker.ALLOWED


class TestServerText:
    def _line(
        self, server: Server, caplog: pytest.LogCaptureFixture, answer: Answer
    ) -> str:
        server.script = [answer]
        mb_http_log.install()
        _search()
        (line,) = _lines(caplog)
        return line

    def test_xml_error_texts_are_read(
        self, server: Server, caplog: pytest.LogCaptureFixture
    ) -> None:
        line = self._line(server, caplog, _refusal(body=_XML))
        assert line.endswith(
            "error='Your requests are exceeding the allowable rate limit. "
            "Please see the documentation.'"
        )

    def test_anything_else_is_quoted_as_it_came(
        self, server: Server, caplog: pytest.LogCaptureFixture
    ) -> None:
        line = self._line(server, caplog, _refusal(body=b"<html>Busy \xff</p>"))
        assert "error='<html>Busy " in line

    def test_missing_headers_and_body_are_dashes(
        self, server: Server, caplog: pytest.LogCaptureFixture
    ) -> None:
        line = self._line(server, caplog, _refusal(body=b""))
        assert line.endswith("zone=- who=- retry_after=- error='-'")

    def test_newlines_and_control_bytes_cannot_forge_a_line(
        self, server: Server, caplog: pytest.LogCaptureFixture
    ) -> None:
        answer = _refusal(
            body=b'{"error": "one\\n\\ntwo \\u001b[31mred"}',
            headers={"X-RateLimit-Zone": "a\x1bb\t\tc"},
        )
        line = self._line(server, caplog, answer)
        assert "\n" not in line and "\x1b" not in line
        assert "zone=ab c " in line
        assert "one two " in line

    def test_long_text_is_cut(
        self, server: Server, caplog: pytest.LogCaptureFixture
    ) -> None:
        answer = _refusal(body=b"y" * 100_000, headers={"Retry-After": "9" * 5000})
        assert len(self._line(server, caplog, answer)) < 800


class TestNothingElseChanges:
    def test_a_persistent_500_costs_the_same_and_raises_the_same(
        self,
        server: Server,
        sleeps: list[float],
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        server.script, server.repeat = [_refusal(500)], True
        mb_http_log.install()
        with pytest.raises(musicbrainzngs.NetworkError) as raised:
            _search()
        assert raised.value.message == "retried 8 times"
        assert raised.value.cause.code == 500
        assert len(server.requests) == 8
        assert sleeps == [2.0, 4.0, 6.0, 8.0, 10.0, 12.0, 14.0]
        assert _lines(caplog) == []
        assert mb_http_log.total() >= 8

    def test_a_persistent_503_says_what_it_spent_and_keeps_its_cause(
        self, server: Server, caplog: pytest.LogCaptureFixture
    ) -> None:
        # The limiter is off here, so the waits are 0 and the count ends it.
        server.script, server.repeat = [_refusal()], True
        mb_http_log.install()
        with pytest.raises(musicbrainzngs.NetworkError) as raised:
            _search()
        assert raised.value.message.startswith("gave up after 20 requests in ")
        assert raised.value.cause.code == 503
        assert len(server.requests) == len(_lines(caplog)) == 20
        assert " attempt=20 " in _lines(caplog)[-1]

    def test_an_unreadable_body_changes_nothing(
        self,
        server: Server,
        caplog: pytest.LogCaptureFixture,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        def boom(*args: Any) -> bytes:
            raise OSError("stalled")

        monkeypatch.setattr(urllib.error.HTTPError, "read", boom, raising=False)
        server.script = [_refusal()]
        mb_http_log.install()
        _search()
        assert len(server.requests) == 2
        assert _lines(caplog)[0].endswith("error='-'")

    def test_the_signature_is_upstreams(self) -> None:
        mb_http_log.install()
        params = inspect.signature(mbz._safe_read, follow_wrapped=False).parameters
        upstream = inspect.signature(mbz._safe_read).parameters
        assert list(params) == list(upstream)
        assert [p.default for p in params.values()] == [
            p.default for p in upstream.values()
        ]


class TestInstallOnce:
    def test_twice_logs_once(
        self, server: Server, caplog: pytest.LogCaptureFixture
    ) -> None:
        mb_http_log.install()
        mb_http_log.install()
        server.script = [_refusal()]
        _search()
        assert len(_lines(caplog)) == 1

    def test_the_brokers_wrapper_is_not_wrapped_again(
        self, server: Server, caplog: pytest.LogCaptureFixture
    ) -> None:
        before = mbz._safe_read
        undo = mb_broker.apply_config(
            mb_broker.BrokerConfig(rate_limit=False, retry_delay_s=0.0)
        )
        try:
            mb_http_log.install()
            server.script = [_refusal()]
            _search()
            assert len(_lines(caplog)) == 1
        finally:
            undo()
        assert mbz._safe_read is before
