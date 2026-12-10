"""Verify KAMP-638 end to end against a running daemon + Electron relay.

Driven by ``scripts/verify_custom_domain_relay.ps1``, which starts both against a
scratch copy of the state dir. Two subcommands:

``prepare``  (before the daemon starts) lists the collection's custom-domain
             albums and clears any page-unfetchable mark on them, so the startup
             stream sync retries every one of them.

``check``    (once the relay is up) does three things.
             1. Probes the relay. The controls are bandcamp.com (must relay) and
                two hostile URLs (must 422).
             2. For every custom-domain album, calls the daemon's own
                ``fetch_album_tracks`` through a real ``_ProxySession``: the exact
                call that used to 422. It must return tracks. A 404/410 page is a
                private release (KAMP-738), and is reported as a skip.
             3. Scans the daemon log for rejections or skips of those hosts, and
                reports (informationally) whether the startup sync has indexed
                them yet. The sync's timing scales with the collection, so that
                part is not a pass/fail gate.

Every relayed request uses the daemon's real User-Agent. This matters: Bandcamp
serves ``<artist>.bandcamp.com`` directly to a browser UA, but bounces any other
UA back to the custom domain, which 303s straight back. That loop ends in
net::ERR_TOO_MANY_REDIRECTS, and a probe with a made-up UA would report a
failure the daemon never sees.

Exits 0 only if every gate passes. Windows-only in practice: macOS/Linux dev
never takes the relay, so there is nothing to verify there.
"""

from __future__ import annotations

import argparse
import json
import sqlite3
import sys
import time
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import requests

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from kamp_core.proxy_hosts import ALLOWED_PROXY_HOSTS, host_allowed  # noqa: E402
from kamp_daemon.bandcamp import _UA, _ProxySession, fetch_album_tracks  # noqa: E402

RELAY = "http://127.0.0.1:47483/api/v1/bandcamp/proxy-fetch"

# (label, url, expected daemon status). The hostile URLs must never leave the
# daemon; bandcamp.com proves the relay itself works, so a failure below is
# about custom domains and not about a dead relay.
CONTROLS: list[tuple[str, str, int]] = [
    ("static control", "https://bandcamp.com/", 200),
    ("unknown host", "https://evil.example.com/", 422),
    ("parser split", "https://evil.com\\@bandcamp.com/", 422),
]


def _db(state_dir: Path, readonly: bool) -> sqlite3.Connection:
    path = (state_dir / "library.db").as_posix()
    uri = f"file:{path}?mode=ro" if readonly else f"file:{path}"
    conn = sqlite3.connect(uri, uri=True, timeout=30)
    conn.row_factory = sqlite3.Row
    return conn


def custom_domain_albums(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    """Collection rows whose album page is NOT on a static Bandcamp host."""
    rows = conn.execute(
        "SELECT sale_item_id, band_name, item_title, album_url"
        " FROM bandcamp_collection WHERE album_url != ''"
    ).fetchall()
    return [
        dict(r) for r in rows if not host_allowed(r["album_url"], ALLOWED_PROXY_HOSTS)
    ]


def stream_source_count(conn: sqlite3.Connection, sale_item_id: str) -> int:
    # Same match as LibraryIndex._has_stream_sources (both uri spellings).
    row = conn.execute(
        "SELECT COUNT(*) FROM track_sources WHERE kind = 'stream'"
        " AND (uri LIKE ? OR uri LIKE ?)",
        (f"bandcamp://{sale_item_id}/%", f"bandcamp:\\{sale_item_id}\\%"),
    ).fetchone()
    return int(row[0])


def cmd_prepare(args: argparse.Namespace) -> int:
    conn = _db(args.state_dir, readonly=False)
    albums = custom_domain_albums(conn)
    print(f"{len(albums)} custom-domain album(s) in the collection:")
    for a in albums:
        n = stream_source_count(conn, a["sale_item_id"])
        print(f"  {a['band_name']} - {a['item_title']}: {a['album_url']} ({n} streams)")
    # A past failure would make the sync skip the album for its retry window
    # (KAMP-738), and this run would then prove nothing. Scratch copy only.
    conn.execute(
        "UPDATE bandcamp_collection SET page_unfetchable_at = NULL"
        " WHERE sale_item_id IN (%s)" % ",".join("?" * len(albums)),
        [a["sale_item_id"] for a in albums],
    )
    conn.commit()
    conn.close()
    if not albums:
        print("Nothing to verify: no custom-domain albums in this collection.")
        return 2
    return 0


def relay(token: str, url: str) -> tuple[int, dict[str, Any] | str]:
    resp = requests.post(
        RELAY,
        json={
            "url": url,
            "method": "GET",
            "headers": {"User-Agent": _UA},
            "body": None,
        },
        headers={"X-Kamp-Token": token},
        timeout=75,
    )
    try:
        return resp.status_code, resp.json()
    except ValueError:
        return resp.status_code, resp.text


def cmd_check(args: argparse.Namespace) -> int:
    started = time.time()
    token = (args.state_dir / ".token").read_text().strip()
    report: dict[str, Any] = {"controls": [], "albums": [], "log": []}
    failures: list[str] = []

    print("\n== 1. Relay probes ==")
    # Wait for the relay before judging anything. Right after launch, relayed
    # requests can stall past the daemon's 60 s wait (504) while the renderer
    # loads album art (KAMP-637). That is a startup effect, not a KAMP-638 one.
    ready_by = time.time() + args.ready_seconds
    while True:
        status, _ = relay(token, CONTROLS[0][1])
        if status == 200 or time.time() > ready_by:
            break
        print(f"  relay not ready yet ({status}); retrying")
        time.sleep(5)
    for label, url, expect in CONTROLS:
        status, body = relay(token, url)
        inner = body.get("status") if isinstance(body, dict) else None
        ok = status == expect and (expect != 200 or inner == 200)
        print(
            f"  [{'PASS' if ok else 'FAIL'}] {label}: {url!r} -> {status} (page {inner})"
        )
        report["controls"].append({"label": label, "url": url, "status": status})
        if not ok:
            failures.append(f"{label}: expected {expect}, got {status}/{inner}")
    if report["controls"][0]["status"] != 200:
        # A dead relay makes every later result meaningless.
        print("  Static control failed: is Electron up and connected to the daemon?")

    conn = _db(args.state_dir, readonly=True)
    albums = custom_domain_albums(conn)

    print("\n== 2. fetch_album_tracks through the relay ==")
    session = _ProxySession()
    for a in albums:
        label = f"{a['band_name']} - {a['item_title']}"
        # Raw probe first, for the diagnosis if the real call fails.
        status, body = relay(token, a["album_url"])
        page = body.get("status") if isinstance(body, dict) else None
        text = str(body.get("body", "")) if isinstance(body, dict) else str(body)
        a.update(
            relay_status=status,
            page_status=page,
            final_url=body.get("url") if isinstance(body, dict) else None,
            body_head=text[:300],
        )
        try:
            tracks = fetch_album_tracks(
                a["album_url"],
                int(a["sale_item_id"]),
                a["band_name"],
                a["item_title"],
                session,
            )
            a["tracks"] = len(tracks)
        except Exception as exc:  # report every failure mode, don't stop
            a["tracks"] = 0
            a["error"] = f"{type(exc).__name__}: {exc}"
        if a["tracks"]:
            print(f"  [PASS] {label}: {a['tracks']} track(s) via {a['final_url']}")
        elif page in (404, 410):
            print(f"  [SKIP] {label}: private release (page {page})")
        else:
            print(f"  [FAIL] {label}: {a.get('error', 'no tracks')}")
            print(f"         relay: daemon {status}, page {page}: {text[:160]!r}")
            failures.append(f"{label}: daemon {status}, page {page}, {a.get('error')}")
    # Guard against a vacuous pass: if every album were skipped, nothing about
    # the fix would have been shown.
    if not any(a["tracks"] for a in albums):
        failures.append("no custom-domain album returned any track")

    print(f"\n== 3. Startup sync (informational, up to {args.seconds}s) ==")
    pending = {a["sale_item_id"] for a in albums if a["tracks"]}
    deadline = started + args.seconds
    while pending and time.time() < deadline:
        pending = {s for s in pending if not stream_source_count(conn, s)}
        if pending:
            time.sleep(3)
    for a in albums:
        a["streams"] = stream_source_count(conn, a["sale_item_id"])
        print(f"  {a['band_name']} - {a['item_title']}: {a['streams']} indexed")
    if pending:
        print(
            "  (the sync had not reached every album yet; that is timing, not a fault)"
        )
    conn.close()
    report["albums"] = albums
    hosts = {urlsplit(a["album_url"]).hostname for a in albums}
    bad = []
    for log in args.logs:
        if not log.exists():
            continue
        for line in log.read_text(encoding="utf-8", errors="replace").splitlines():
            rejected = "proxy-fetch rejected" in line or "skipping tracks" in line
            if rejected and any(h and h in line for h in hosts):
                bad.append(line.strip())
    report["log"] = bad
    if bad:
        failures.append(f"{len(bad)} log line(s) reject or skip a custom domain")
        for line in bad[:10]:
            print(f"  [FAIL] {line[:240]}")
    else:
        print("  [PASS] daemon log: no rejection or skip of a custom domain")

    args.out.write_text(json.dumps(report, indent=2, default=str))
    print(f"\nReport: {args.out}")
    if failures:
        print(f"\nFAIL ({len(failures)}):")
        for f in failures:
            print(f"  - {f}")
        return 1
    print("\nPASS: custom-domain albums fetch through the relay; hostile URLs 422.")
    return 0


def main() -> int:
    p = argparse.ArgumentParser(description=__doc__)
    sub = p.add_subparsers(dest="cmd", required=True)
    pp = sub.add_parser("prepare")
    pp.add_argument("--state-dir", type=Path, required=True)
    pc = sub.add_parser("check")
    pc.add_argument("--state-dir", type=Path, required=True)
    pc.add_argument("--seconds", type=int, default=240)
    pc.add_argument("--ready-seconds", type=int, default=180)
    pc.add_argument("--logs", type=Path, nargs="*", default=[])
    pc.add_argument("--out", type=Path, required=True)
    args = p.parse_args()
    return cmd_prepare(args) if args.cmd == "prepare" else cmd_check(args)


if __name__ == "__main__":
    sys.exit(main())
