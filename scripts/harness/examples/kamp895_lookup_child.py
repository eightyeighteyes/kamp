"""KAMP-895 lookup child: one tree's MusicBrainz client, broker included.

Run by ``kamp895_busy_retries`` under ``harness_env`` (the tree under test
first on PYTHONPATH), never imported by it: the parent's own ``kamp_daemon``
is the branch's, and the point is to run the tree's. It starts that tree's
real broker process with production's settings and calls the tagger as an
import, or a review pick, does. The parent serves MusicBrainz and keeps the
log of what arrived.

    python kamp895_lookup_child.py <mode> <mbid> <other mbid> <count> <watch> <out.json>

- ``lookups``: *count* import lookups of *mbid*, one after another.
- ``click``: one review pick of *mbid*, then *watch* seconds of waiting, so
  anything an abandoned call still sends is seen.
- ``queued-click``: an import lookup of *other mbid*, and 1.5 s later a pick
  of *mbid*, which waits behind it; *watch* seconds from the pick.
"""

from __future__ import annotations

import json
import logging
import sys
import threading
import time
from pathlib import Path
from typing import Any, Callable


class _ServedFrom(logging.Handler):
    """Where the broker process's own code was loaded from: its log records
    carry the path, so a broker running another tree shows."""

    def __init__(self) -> None:
        super().__init__()
        self.paths: set[str] = set()

    def emit(self, record: logging.LogRecord) -> None:
        if "mb-broker: " in record.getMessage():
            self.paths.add(record.pathname)


def _timed(call: Callable[[], Any]) -> dict[str, Any]:
    start = time.time()
    error = ""
    try:
        call()
    except Exception as exc:  # noqa: BLE001 - the failure is the measurement
        error = f"{type(exc).__name__}: {exc}"
    return {"start": start, "end": time.time(), "error": error}


def main(argv: list[str]) -> int:
    mode, mbid, other, count, watch, out = argv
    import musicbrainzngs

    import kamp_daemon
    from kamp_daemon import mb_broker, mb_identity, tagger

    served = _ServedFrom()
    logger = logging.getLogger("kamp_daemon.mb_broker")
    logger.setLevel(logging.DEBUG)
    logger.addHandler(served)
    mb_identity.apply_user_agent()
    supervisor = mb_broker.BrokerSupervisor(mb_broker.BrokerEndpoint.create())
    supervisor.start()
    calls: list[dict[str, Any]] = []
    try:
        if not supervisor.started.wait(30):
            print("the broker never started", file=sys.stderr)
            return 1

        def use(priority: mb_broker.Priority) -> None:
            tagger.set_mb_transport(
                mb_broker.BrokerTransport(supervisor.endpoint, priority)
            )

        def lookup(which: str) -> dict[str, Any]:
            return _timed(
                lambda: tagger._mb_call(musicbrainzngs.get_release_by_id, which)
            )

        if mode == "lookups":
            use(mb_broker.Priority.BATCH)
            calls = [lookup(mbid) for _ in range(int(count))]
        else:
            use(mb_broker.Priority.BATCH)
            if mode == "queued-click":
                threading.Thread(target=lookup, args=(other,), daemon=True).start()
                time.sleep(1.5)
            use(mb_broker.Priority.INTERACTIVE)
            clicked = time.time()
            done: list[dict[str, Any]] = []

            def click() -> None:
                done.append(_timed(lambda: tagger.fetch_release_raw_once(mbid)))

            picker = threading.Thread(target=click, daemon=True)
            picker.start()
            if mode == "click":
                picker.join(float(watch) + 120)
                time.sleep(float(watch))
            else:
                time.sleep(float(watch))
            calls = done or [{"start": clicked, "end": None, "error": "unanswered"}]
    finally:
        supervisor.stop()
    Path(out).write_text(
        json.dumps(
            {
                "kamp_daemon": kamp_daemon.__file__,
                "broker": sorted(served.paths),
                "calls": calls,
            }
        ),
        encoding="utf-8",
    )
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
