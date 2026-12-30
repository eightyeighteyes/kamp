"""The Kamp side of a tag-compare run: one guarded child process (KAMP-834).

Started by ``kamp_side.run_child`` as ``python child.py <config.json>`` under
``harness_env``, so ``sitecustomize`` has already refused non-loopback
traffic, the keychain and production state. This script then narrows the
network further and proves it did before any Kamp code runs:

1. A socket-level port allowlist: only the MusicBrainz cache server's
   loopback port. musicbrainzngs uses urllib, not requests, so a requests
   patch alone would constrain nothing that talks to MusicBrainz; and the
   user's real Kamp listens on loopback 47483, so "loopback only" is not
   enough either.
2. ``requests`` refused outright except to the cache port (the pipeline's
   only requests use is the Cover Art Archive, which then fails the
   non-fatal way, as ``ArtworkError``). The refusal is a
   ``requests.ConnectionError`` subclass, the one type ``artwork.py``
   catches.
3. A self-test: urllib and requests must both be refused for a TEST-NET
   literal (``192.0.2.1``, never routed) and for a loopback *probe* port the
   parent listens on (never 47483). Anything else exits 70 before the
   pipeline.

The guards themselves live in ``scripts/harness/netguard.py`` (KAMP-854),
loaded by path, so this child, Re-check's and the beets child share one
copy.

Then: scan the copied watch tree into scratch DB #1 (how Kamp would index
the files as they are), run ``pipeline_impl.run`` on every item in order,
in process (no daemon, no spawn), and scan the scratch library into DB #2.
Results go to JSON lines in the output directory.

Run by path, not as a module, so it imports only the standard library,
requests, musicbrainzngs and the Kamp tree under test (which may predate
the harness).
"""

from __future__ import annotations

import importlib.util
import inspect
import json
import logging
import os
import re
import sys
import time
import traceback
from collections import Counter
from pathlib import Path
from types import ModuleType
from typing import Any, Callable

#: Same status the harness guard uses for "refused to start" (sitecustomize).
FATAL_EXIT = 70


def _load_netguard() -> ModuleType:
    # By path: this script runs as a file, and scripts/ is not a package.
    name = "kamp_harness_netguard"
    if name in sys.modules:
        return sys.modules[name]
    path = Path(__file__).resolve().parents[1] / "netguard.py"
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


_netguard: Any = _load_netguard()
install_port_guard = _netguard.install_port_guard
install_requests_guard = _netguard.install_requests_guard
self_test = _netguard.self_test
_refused = _netguard.refused


def _fatal(message: str) -> None:
    sys.stderr.write(f"KAMP_HARNESS_FATAL: {message}\n")
    sys.stderr.flush()
    os._exit(FATAL_EXIT)


def _marker_present() -> bool:
    directory = os.environ.get("KAMP_HARNESS_MARKER_DIR", "")
    return (
        bool(directory) and (Path(directory) / f"harness-loaded.{os.getpid()}").exists()
    )


def _dump_index(db: Path, root: Path, out: Path) -> None:
    from kamp_core.library import LibraryIndex, LibraryScanner

    index = LibraryIndex(db)
    try:
        LibraryScanner(index).scan(root)
        rows = [
            {
                "file_path": str(t.file_path),
                "album": t.album,
                "album_artist": t.album_artist,
                "artist": t.artist,
                "title": t.title,
                "track_number": t.track_number,
                "disc_number": t.disc_number,
                "release_date": t.release_date,
                "mb_release_id": t.mb_release_id,
                "mb_recording_id": t.mb_recording_id,
            }
            for t in index.all_tracks()
        ]
        albums = [
            {"album_artist": a.album_artist, "album": a.album} for a in index.albums()
        ]
    finally:
        index.close()
    out.write_text(
        json.dumps({"tracks": rows, "albums": albums}, sort_keys=True),
        encoding="utf-8",
    )


class _Capture(logging.Handler):
    def __init__(self) -> None:
        super().__init__(logging.INFO)
        self.messages: list[str] = []

    def emit(self, record: logging.LogRecord) -> None:
        try:
            self.messages.append(record.getMessage())
        except Exception:  # noqa: BLE001 - a bad format string is not fatal
            self.messages.append(str(record.msg))


#: Log phrases from pipeline_impl.run, first match wins. Coupled to log
#: text on purpose (there is no outcome API); "unknown" is the fallback.
_OUTCOMES = (
    ("Tagging failed", "quarantined: lookup failed"),
    ("Extraction failed", "quarantined: extraction failed"),
    ("No audio files found", "quarantined: no audio files"),
    ("Move failed", "quarantined: move failed"),
    # Trees before KAMP-862 (the conflict gate and the all-tagged skip).
    ("MusicBrainz tags conflict", "conflict-skip"),
    ("All files already tagged", "skipped-already-tagged"),
    # KAMP-862: the evidence decision. A hold is imported, not quarantined;
    # a hold caused by an offline miss is still a miss (the miss rule reads
    # the request log's 400s, not this outcome).
    ("Evidence decision: outcome=hold", "held"),
    ("Evidence decision: outcome=fix_and_flag", "fixed-and-flagged"),
    ("Pipeline complete", "tagged"),
)


def _outcome(messages: list[str]) -> str:
    for phrase, outcome in _OUTCOMES:
        if any(phrase in m for m in messages):
            return outcome
    return "unknown"


#: KAMP-836's per-item summary line ("Local repair: N change(s) to M file(s)").
_LOCAL_REPAIR = re.compile(r"^Local repair: (\d+) change")


def _local_repair(messages: list[str]) -> str:
    """How many fields the local repair wrote, "exempt", or "" (no repair).

    "" is what a Kamp tree from before KAMP-836 gives (it never logs the
    line), so a before/after run can tell "repaired nothing" from "never
    tried". A repair that failed logs no count either.
    """
    for m in messages:
        if m.startswith("Local repair: skipped"):
            return "exempt"
        match = _LOCAL_REPAIR.match(m)
        if match:
            return match.group(1)
    return ""


#: KAMP-76's per-album choice ("Release scoring: chose <mbid> score=0.990
#: margin=0.010 candidates=3[ close-runner-up]"), logged by
#: ``tagger.choose_release``. Coupled to log text, like ``_OUTCOMES``.
_RELEASE_SCORE = re.compile(
    r"^Release scoring: chose (\S+) score=([\d.]+) margin=([\d.]+|none)"
    r" candidates=(\d+)( close-runner-up)?"
)


def _release_score(messages: list[str]) -> dict[str, Any] | None:
    """The first scored choice in *messages*, or None.

    None is what a Kamp tree from before KAMP-76 gives, and what tier 2 or
    an already-tagged skip gives on any tree: nothing was scored.
    """
    for m in messages:
        match = _RELEASE_SCORE.match(m)
        if match:
            margin = match.group(3)
            return {
                "mbid": match.group(1),
                "score": float(match.group(2)),
                "margin": None if margin == "none" else float(margin),
                "candidates": int(match.group(4)),
                "close_runner_up": bool(match.group(5)),
            }
    return None


# ---------------------------------------------------------------- shared steps
# The evidence child (KAMP-839) runs the same guard, MusicBrainz setup, Config
# and per-item pipeline call through these, so there is one copy of each.


def start_guarded(cfg: dict[str, Any]) -> None:
    """Refuse to run outside the harness guard; allow only the cache port."""
    if os.environ.get("KAMP_HARNESS") != "1" or not _marker_present():
        _fatal("the harness guard (sitecustomize) is not active in this process")
    if cfg.get("port_guard", True):
        install_port_guard({int(cfg["cache_port"])})
        install_requests_guard(int(cfg["cache_port"]))
    leaks = self_test(int(cfg["probe_port"]))
    if leaks:
        _fatal(f"network self-test failed, not refused: {leaks}")


def point_musicbrainz(cfg: dict[str, Any]) -> None:
    import musicbrainzngs

    # The identity only reaches the loopback cache; the cache applies the
    # user-chosen upstream identity itself.
    musicbrainzngs.set_useragent("kamp-tagcompare-child", "0", "loopback-only")
    musicbrainzngs.set_hostname(f"127.0.0.1:{int(cfg['cache_port'])}", use_https=False)
    # The cache server rate-limits upstream; a client-side limit would only
    # slow cache hits.
    musicbrainzngs.set_rate_limit(False)


def build_config(watch: Path, library: Path) -> Any:
    """The daemon Config the pipeline runs with (a kamp_daemon Config)."""
    from kamp_daemon.config import (
        _CONFIG_DEFAULTS,
        ArtworkConfig,
        Config,
        LibraryConfig,
        MusicBrainzConfig,
        PathsConfig,
    )

    # Built directly: Config.load reads a Last.fm session from the credential
    # store and writes defaults into the DB.
    return Config(
        paths=PathsConfig(watch_folder=watch, library=library),
        musicbrainz=MusicBrainzConfig(),
        artwork=ArtworkConfig(
            min_dimension=int(_CONFIG_DEFAULTS["artwork.min_dimension"]),
            max_bytes=int(_CONFIG_DEFAULTS["artwork.max_bytes"]),
        ),
        library=LibraryConfig(path_template=_CONFIG_DEFAULTS["library.path_template"]),
    )


def run_item(
    name: str,
    watch: Path,
    config: Any,
    stage_callback: Callable[..., None] | None = None,
) -> dict[str, Any]:
    """Run the real pipeline on one watch item; its record (never raises).

    *stage_callback* reaches ``pipeline_impl.run`` only on a tree whose
    ``run`` takes one, so an older tree still runs."""
    from kamp_daemon import pipeline_impl

    root = logging.getLogger()
    capture = _Capture()
    root.addHandler(capture)
    error = ""
    repair = ""
    score: dict[str, Any] | None = None
    kwargs: dict[str, Any] = {}
    if stage_callback is not None and (
        "stage_callback" in inspect.signature(pipeline_impl.run).parameters
    ):
        kwargs["stage_callback"] = stage_callback
    try:
        pipeline_impl.run(watch / name, config, index_path=None, **kwargs)
        outcome = _outcome(capture.messages)
    except Exception as exc:  # noqa: BLE001 - a crash is a result
        outcome = f"crashed: {type(exc).__name__}"
        error = "".join(traceback.format_exception(exc))[-2000:]
    finally:
        root.removeHandler(capture)
        repair = _local_repair(capture.messages)
        score = _release_score(capture.messages)
    if outcome == "unknown" and (watch / "errors" / name).exists():
        outcome = "quarantined: unknown"
    record: dict[str, Any] = {
        "item": name,
        "outcome": outcome,
        "error": error,
        "local_repair": repair,
    }
    if score is not None:
        record["release_score"] = score
    return record


#: KAMP-856: each item's MusicBrainz requests carry ``<ITEM_APP>/<NNN>``
#: (NNN its index in ``cfg["items"]``), so the parent can put every request
#: the cache server logged on its album. Loopback only: the cache sends its
#: own identity upstream. Mirrored by ``requests_report.ITEM_APP``.
ITEM_APP = "kamp-tagcompare-item"


def item_user_agent(index: int) -> tuple[str, str, str]:
    """``musicbrainzngs.set_useragent`` arguments for item *index*."""
    return ITEM_APP, f"{index:03d}", "loopback-only"


def count_refused_requests() -> Counter[str]:
    """Count, per host, the ``requests`` calls to a real host.

    Installed after the self-test, so only the pipeline's own requests
    count: the Cover Art Archive. KAMP-874: netguard's one request writer,
    in memory. It counts every attempt to a host that is neither loopback
    nor TEST-NET, before it is sent; in this child the guard refuses every
    such attempt, so the count is the refusals it used to count.
    """
    counts: Counter[str] = _netguard.record_requests(None)
    return counts


def main(config_path: str) -> int:
    cfg = json.loads(Path(config_path).read_text(encoding="utf-8"))
    start_guarded(cfg)
    point_musicbrainz(cfg)
    import musicbrainzngs

    refused = count_refused_requests() if cfg.get("port_guard", True) else Counter()
    backoff: list[float] = []
    if cfg.get("requests_mode"):
        # --requests runs on past offline misses, and _mb_call backs off
        # 1 + 2 + 4 s on each: count the back-off instead of sleeping it
        # (this process only, like the evidence child).
        time.sleep = lambda seconds: backoff.append(float(seconds))

    watch, library, out = Path(cfg["watch"]), Path(cfg["library"]), Path(cfg["out"])
    out.mkdir(parents=True, exist_ok=True)
    config = build_config(watch, library)

    _dump_index(Path(cfg["db_watch"]), watch, out / "index_watch.json")

    logging.getLogger().setLevel(logging.INFO)
    with (
        open(out / "outcomes.jsonl", "w", encoding="utf-8") as fh,
        open(out / "requests_items.jsonl", "w", encoding="utf-8") as items_fh,
    ):
        for index, name in enumerate(cfg["items"]):
            musicbrainzngs.set_useragent(*item_user_agent(index))
            refused.clear()
            del backoff[:]
            stages: list[list[Any]] = []
            started = time.monotonic()

            def on_stage(stage: str, *_args: Any) -> None:
                # "" is the pipeline's terminal reset, not a stage.
                if stage:
                    stages.append([stage, round(time.monotonic() - started, 4)])

            fh.write(json.dumps(run_item(name, watch, config, on_stage)) + "\n")
            fh.flush()
            items_fh.write(
                json.dumps(
                    {
                        "item": name,
                        "index": index,
                        "seconds": round(time.monotonic() - started, 4),
                        "stages": stages,
                        "refused": dict(refused),
                        "backoff_seconds": sum(backoff),
                    }
                )
                + "\n"
            )
            items_fh.flush()

    _dump_index(Path(cfg["db_library"]), library, out / "index_library.json")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1]))
