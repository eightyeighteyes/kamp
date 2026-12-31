"""KAMP-863: the Re-check preview cache's pools and expiry."""

from __future__ import annotations

from kamp_core.recheck import RecheckUnit
from kamp_core.recheck_cache import POOLS, RecheckPreviewCache

UNIT = RecheckUnit(root="/x", files=("a.mp3",), albums=(("B", "X"),))


def _cache(now: list[float]) -> RecheckPreviewCache:
    return RecheckPreviewCache(clock=lambda: now[0])


def _put(cache: RecheckPreviewCache, token: str, origin: str) -> None:
    cache.put(token, unit=UNIT, lookup=None, plan={"token": token}, origin=origin)


def test_a_cli_run_never_evicts_a_ui_preview() -> None:
    cache = _cache([0.0])
    _put(cache, "ui-1", "ui")
    for i in range(40):  # a --all --apply run: one preview per unit
        _put(cache, f"cli-{i}", "cli")
    assert cache.get("ui-1") is not None
    assert cache.get("cli-39") is not None and cache.get("cli-0") is None
    assert len(cache) == 1 + POOLS["cli"][0]


def test_each_pool_is_lru_at_its_own_size() -> None:
    cache = _cache([0.0])
    size = POOLS["ui"][0]
    for i in range(size + 1):
        _put(cache, f"ui-{i}", "ui")
        if i == 0:
            continue
        assert cache.get("ui-1") is not None  # kept fresh by every read
    assert cache.get("ui-0") is None and cache.get("ui-1") is not None


def test_entries_expire_per_pool() -> None:
    now = [0.0]
    cache = _cache(now)
    _put(cache, "ui", "ui")
    _put(cache, "cli", "cli")
    now[0] = POOLS["cli"][1] + 1
    assert cache.get("cli") is None and cache.get("ui") is not None
    now[0] = POOLS["ui"][1] + 1
    assert cache.get("ui") is None and len(cache) == 0


def test_pop_forgets_a_token_everywhere() -> None:
    cache = _cache([0.0])
    _put(cache, "t", "ui")
    _put(cache, "t", "cli")
    cache.pop("t")
    assert cache.get("t") is None
