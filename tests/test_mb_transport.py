"""The MusicBrainz transport seam in ``tagger._mb_call`` (KAMP-861).

``_mb_call`` keeps its signature and its retry rules, and hands each
attempt to a transport: in process by default, the broker client in a
daemon. These tests pin the default, the swap, that the retry rules apply
to whatever the transport raises, and that every function the tagger sends
is one the broker allows.
"""

from __future__ import annotations

import ast
import urllib.error
from email.message import Message
from pathlib import Path
from typing import Any, Callable, Iterator
from unittest.mock import patch

import musicbrainzngs
import pytest

from kamp_daemon import mb_broker, tagger

_TAGGER = Path(tagger.__file__)


@pytest.fixture(autouse=True)
def _restore_transport() -> Iterator[None]:
    before = tagger.get_mb_transport()
    yield
    tagger.set_mb_transport(before)


class TestDefaultTransport:
    def test_the_default_calls_the_function_in_process(self) -> None:
        seen: list[tuple[Any, ...]] = []

        def fn(*args: Any, **kwargs: Any) -> str:
            seen.append((args, kwargs))
            return "ok"

        assert tagger._mb_call(fn, "a", limit=3) == "ok"
        assert seen == [(("a",), {"limit": 3})]

    def test_setting_none_restores_in_process(self) -> None:
        tagger.set_mb_transport(lambda fn, a, k: "remote")
        tagger.set_mb_transport(None)
        assert tagger._mb_call(lambda: "local") == "local"


class TestSwappedTransport:
    def test_every_attempt_goes_through_the_transport(self) -> None:
        sent: list[tuple[Callable[..., Any], tuple[Any, ...], dict[str, Any]]] = []

        def transport(
            fn: Callable[..., Any], args: tuple[Any, ...], kwargs: dict[str, Any]
        ) -> Any:
            sent.append((fn, args, kwargs))
            return {"release": {"id": args[0]}}

        tagger.set_mb_transport(transport)
        assert tagger.get_mb_transport() is transport
        result = tagger._mb_call(musicbrainzngs.get_release_by_id, "r1", includes=[])
        assert result == {"release": {"id": "r1"}}
        assert sent == [(musicbrainzngs.get_release_by_id, ("r1",), {"includes": []})]

    def test_retry_rules_apply_to_what_the_transport_raises(self) -> None:
        calls = 0

        def transport(fn: Any, args: Any, kwargs: Any) -> Any:
            nonlocal calls
            calls += 1
            err = urllib.error.HTTPError("http://x", 404, "gone", Message(), None)
            raise musicbrainzngs.ResponseError(cause=err)

        tagger.set_mb_transport(transport)
        with pytest.raises(tagger.ReleaseNotFoundError):
            tagger._mb_call(musicbrainzngs.get_release_by_id, "r1")
        assert calls == 1

    def test_a_transient_transport_error_is_retried(self) -> None:
        calls = 0

        def transport(fn: Any, args: Any, kwargs: Any) -> Any:
            nonlocal calls
            calls += 1
            raise musicbrainzngs.NetworkError("broker queue deadline")

        tagger.set_mb_transport(transport)
        with patch("kamp_daemon.tagger.time.sleep"):
            with pytest.raises(tagger.TaggingError, match="after 3 retries"):
                tagger._mb_call(musicbrainzngs.get_release_by_id, "r1")
        assert calls == 4


def _mb_call_targets(source: str) -> list[str]:
    """Names of every ``musicbrainzngs.<fn>`` passed first to ``_mb_call``."""
    names: list[str] = []
    for node in ast.walk(ast.parse(source)):
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Name)
            and node.func.id == "_mb_call"
            and node.args
        ):
            first = node.args[0]
            if (
                isinstance(first, ast.Attribute)
                and isinstance(first.value, ast.Name)
                and first.value.id == "musicbrainzngs"
            ):
                names.append(first.attr)
            else:
                names.append(f"<not a musicbrainzngs function: {ast.dump(first)}>")
    return names


class TestTheBrokerAllowsEveryTaggerCall:
    def test_every_function_the_tagger_sends_is_allowed(self) -> None:
        targets = _mb_call_targets(_TAGGER.read_text(encoding="utf-8"))
        assert targets  # the scan found the calls at all
        assert set(targets) <= mb_broker.ALLOWED, set(targets) - mb_broker.ALLOWED

    def test_a_planted_call_outside_the_allowlist_is_flagged(self) -> None:
        planted = (
            "import musicbrainzngs\n"
            "def f():\n"
            "    _mb_call(musicbrainzngs.get_release_by_id, 'x')\n"
            "    _mb_call(musicbrainzngs.browse_releases, artist='y')\n"
        )
        targets = set(_mb_call_targets(planted))
        assert targets - mb_broker.ALLOWED == {"browse_releases"}
