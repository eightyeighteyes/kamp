"""KAMP-873 stress child: many processes open one library at once.

Run by ``kamp873_concurrent_opens`` under ``harness_env`` (the tree under
test first on PYTHONPATH, the guard's ``sitecustomize`` next), never
imported by it: the parent's own ``kamp_core`` is the branch's, and the
point is to run the tree's. Standard library plus ``kamp_core`` only.

    python kamp873_stress_child.py <db> <workers> <rounds> <out.json>

K spawn workers each run R rounds of ``barrier.wait()`` then
``LibraryIndex(db).close()``, recording any exception and each open's
start and end. A reader process loops ``SELECT COUNT(*) FROM
tracks_with_stats`` on one plain connection (the shape of an API reader)
until the workers finish, counting errors.
"""

from __future__ import annotations

import json
import multiprocessing as mp
import sqlite3
import sys
import time
from pathlib import Path
from typing import Any


def _worker(db: str, rounds: int, barrier: Any, out: Any) -> None:
    from kamp_core.library import LibraryIndex

    opens: list[dict[str, Any]] = []
    for r in range(rounds):
        try:
            barrier.wait(60)
        except Exception as exc:  # noqa: BLE001 - a broken barrier is data
            opens.append({"round": r, "error": f"barrier: {exc!r}"})
            break
        start = time.time()
        error = ""
        try:
            LibraryIndex(Path(db)).close()
        except Exception as exc:  # noqa: BLE001 - the failure under test
            error = f"{type(exc).__name__}: {exc}"
        opens.append({"round": r, "start": start, "end": time.time(), "error": error})
    out.put(opens)


def _reader(db: str, stop: Any, out: Any) -> None:
    ok = 0
    errors: list[str] = []
    conn = sqlite3.connect(db, timeout=30)
    try:
        while not stop.is_set():
            try:
                conn.execute("SELECT COUNT(*) FROM tracks_with_stats").fetchone()
                ok += 1
            except sqlite3.Error as exc:
                errors.append(f"{type(exc).__name__}: {exc}")
    finally:
        conn.close()
    out.put({"ok": ok, "errors": len(errors), "samples": sorted(set(errors))[:5]})


def main(argv: list[str]) -> int:
    db, workers, rounds, out_path = argv[0], int(argv[1]), int(argv[2]), argv[3]
    from kamp_core import library

    library.LibraryIndex(Path(db)).close()  # the schema and a first view
    ctx = mp.get_context("spawn")
    barrier = ctx.Barrier(workers)
    results: Any = ctx.Queue()
    reads: Any = ctx.Queue()
    stop = ctx.Event()
    reader = ctx.Process(target=_reader, args=(db, stop, reads))
    reader.start()
    procs = [
        ctx.Process(target=_worker, args=(db, rounds, barrier, results))
        for _ in range(workers)
    ]
    for p in procs:
        p.start()
    per_worker = [results.get(timeout=600) for _ in procs]
    for p in procs:
        p.join(60)
    stop.set()
    reader_result = reads.get(timeout=60)
    reader.join(60)
    Path(out_path).write_text(
        json.dumps(
            {
                "library": library.__file__,
                "opens": per_worker,
                "reader": reader_result,
            }
        ),
        encoding="utf-8",
    )
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
