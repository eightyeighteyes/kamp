"""KAMP-829 throwaway probe: is the Windows CI suite fsync-bound or CPU-bound?

Lives only on the throwaway measurement branch. ASCII only.
"""

import multiprocessing
import os
import sqlite3
import tempfile
import time


def sqlite_commits(sync: str, n: int = 300) -> float:
    with tempfile.TemporaryDirectory() as d:
        con = sqlite3.connect(os.path.join(d, "p.db"))
        con.execute(f"PRAGMA synchronous={sync}")
        con.execute("CREATE TABLE t (a INTEGER)")
        t = time.perf_counter()
        for i in range(n):
            con.execute("INSERT INTO t VALUES (?)", (i,))
            con.commit()
        el = time.perf_counter() - t
        con.close()
        return el


def fsync_files(n: int = 300) -> float:
    with tempfile.TemporaryDirectory() as d:
        t = time.perf_counter()
        for i in range(n):
            with open(os.path.join(d, f"f{i}"), "wb") as fh:
                fh.write(b"x")
                fh.flush()
                os.fsync(fh.fileno())
        return time.perf_counter() - t


def burn(_: int) -> float:
    t = time.perf_counter()
    x = 0
    for i in range(3_000_000):
        x += i * i
    return time.perf_counter() - t


if __name__ == "__main__":
    print("cpu_count", os.cpu_count())
    for sync in ("FULL", "NORMAL", "OFF"):
        print(
            f"probe sqlite 300 commits synchronous={sync}: {sqlite_commits(sync):.3f}s"
        )
    print(f"probe 300 write+fsync files: {fsync_files():.3f}s")
    print(f"probe cpu 1 process: {burn(0):.3f}s")
    t = time.perf_counter()
    with multiprocessing.Pool(4) as pool:
        per = pool.map(burn, range(4))
    wall = time.perf_counter() - t
    print(f"probe cpu 4 processes wall: {wall:.3f}s each: {[round(p, 3) for p in per]}")
