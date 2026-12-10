"""Drive the download queue and time when each queued item gets a size (KAMP-637).

Run by ``scripts/measure_size_backfill.ps1`` against a daemon whose state dir is
a throwaway copy, never the real one (KAMP-737). It queues *items* collection
albums, polls ``GET /api/v1/downloads`` and records when each row first carries
a ``size_bytes``, and whether that size is the backfill's estimate or the exact
Content-Length written once the item started downloading. Anything still in the
queue at the end is cancelled so the drain stops.

The distinction matters: a size that only ever appears as ``downloading`` /
exact means the pre-probe produced nothing, which is the KAMP-637 symptom.
"""

from __future__ import annotations

import argparse
import json
import sqlite3
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

BASE = "http://127.0.0.1:47483"


def _request(method: str, path: str, token: str) -> Any:
    req = urllib.request.Request(
        BASE + path, method=method, headers={"X-Kamp-Token": token}
    )
    with urllib.request.urlopen(req, timeout=30) as resp:
        body = resp.read()
    return json.loads(body) if body else None


def _pick_items(db: Path, n: int) -> list[tuple[str, str]]:
    # Read-only: the daemon owns this copy while it runs.
    conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    try:
        rows = conn.execute(
            "SELECT sale_item_id, band_name || ' - ' || item_title"
            "  FROM bandcamp_collection WHERE mode = 'remote'"
            " ORDER BY random() LIMIT ?",
            (n,),
        ).fetchall()
    finally:
        conn.close()
    return [(str(r[0]), str(r[1])) for r in rows]


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--state-dir", type=Path, required=True)
    ap.add_argument("--items", type=int, default=6)
    ap.add_argument("--seconds", type=int, default=180)
    ap.add_argument("--out", type=Path, required=True)
    args = ap.parse_args()

    token = (args.state_dir / ".token").read_text(encoding="utf-8").strip()
    items = _pick_items(args.state_dir / "library.db", args.items)
    if not items:
        print("no remote collection items to queue", file=sys.stderr)
        return 1

    t0 = time.monotonic()
    names = dict(items)
    for sid, name in items:
        _request("POST", f"/api/v1/bandcamp/collection/{sid}/download", token)
        print(f"queued {sid}  {name}")

    # pid -> what we observed
    seen: dict[str, dict[str, Any]] = {
        sid: {"name": names[sid], "statuses": [], "size_at": None} for sid in names
    }
    while time.monotonic() - t0 < args.seconds:
        snap = _request("GET", "/api/v1/downloads", token)
        now = round(time.monotonic() - t0, 1)
        for row in snap["items"]:
            rec = seen.get(row["provider_item_id"])
            if rec is None:
                continue
            if not rec["statuses"] or rec["statuses"][-1][1] != row["status"]:
                rec["statuses"].append((now, row["status"]))
                print(f"{now:6.1f}s {row['provider_item_id']} -> {row['status']}")
            if rec["size_at"] is None and row["size_bytes"] is not None:
                rec.update(
                    size_at=now,
                    size_bytes=row["size_bytes"],
                    size_is_estimate=row["size_is_estimate"],
                    status_when_sized=row["status"],
                )
                print(
                    f"{now:6.1f}s {row['provider_item_id']} sized "
                    f"{row['size_bytes']} estimate={row['size_is_estimate']} "
                    f"while {row['status']}"
                )
        present = {r["provider_item_id"] for r in snap["items"]}
        for sid, rec in seen.items():
            if sid not in present and (
                not rec["statuses"] or rec["statuses"][-1][1] != "gone"
            ):
                rec["statuses"].append((now, "gone"))
                print(f"{now:6.1f}s {sid} -> gone (done or removed)")
        time.sleep(2)

    for sid in names:
        try:
            _request("DELETE", f"/api/v1/downloads/{sid}", token)
        except urllib.error.URLError:
            pass

    estimated = [s for s, r in seen.items() if r.get("size_is_estimate")]
    print(
        f"\n{len(estimated)}/{len(seen)} items received an estimated size "
        "while queued"
    )
    args.out.write_text(json.dumps(seen, indent=2), encoding="utf-8")
    return 0


if __name__ == "__main__":
    sys.exit(main())
