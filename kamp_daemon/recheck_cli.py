"""``kamp recheck``: preview, and optionally apply, Re-check from the shell (KAMP-838).

Preview is the default and writes nothing. ``--apply`` writes exactly what
the preview printed, unit by unit:

- **Daemon running:** each unit is applied through the daemon's
  ``POST /api/v1/albums/recheck/apply`` with this preview's token. An
  in-place tag write fires no library-watcher event, so a write made here
  would leave the daemon's DB stale until something else triggered a scan;
  the daemon also knows the playing and queued-next files, which it leaves
  alone. Reachability is tested by connecting, not by a pidfile (a stale
  pidfile after a crash would otherwise mean no scan anywhere).
- **No daemon:** written in this process, then one library scan.

Every apply appends the old values of every field it wrote to a JSON
journal in the state directory, so a library-wide run can be undone by hand
(there is no undo command yet).

Reads the library path from the settings table directly rather than
``Config.load``: that would also load stored credentials, which a tag
repair has no use for.
"""

from __future__ import annotations

import argparse
import datetime
import json
import sys
from collections import Counter
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Protocol, TextIO

from kamp_core.recheck import (
    RecheckUnit,
    apply_unit,
    build_units,
    plan_unit,
    reason_text,
    to_json,
    unit_for_album,
)
from kamp_core.tag_provenance import recheck_plan_fields, recheck_written

DEFAULT_DAEMON_URL = "http://127.0.0.1:47483"
APPLY_PATH = "/api/v1/albums/recheck/apply"
JOURNAL_DIR = "recheck-journal"


class _Response(Protocol):
    status_code: int

    def json(self) -> Any: ...


#: ``post(url, json=..., headers=..., timeout=...)``; raises ConnectionError
#: (or a subclass) when nothing listens.
PostFn = Callable[..., _Response]


class DaemonUnreachable(Exception):
    """Nothing answered at the daemon URL."""


@dataclass
class RecheckOptions:
    album_artist: str | None = None
    album: str | None = None
    all: bool = False
    apply: bool = False
    daemon_url: str = DEFAULT_DAEMON_URL


def add_parser(subparsers: Any) -> argparse.ArgumentParser:
    """Register ``recheck`` on the ``kamp`` subcommand parser."""
    parser: argparse.ArgumentParser = subparsers.add_parser(
        "recheck",
        help=(
            "Re-check tags of albums already in the library and show the"
            " repairs; nothing is written without --apply."
        ),
    )
    parser.add_argument("--album-artist", metavar="NAME", default=None)
    parser.add_argument("--album", metavar="TITLE", default=None)
    parser.add_argument(
        "--all", action="store_true", help="Re-check every album in the library."
    )
    parser.add_argument(
        "--apply",
        action="store_true",
        help="Write the previewed changes (journal of old values in the state dir).",
    )
    # For the harness's scratch daemon; users never need it.
    parser.add_argument(
        "--daemon-url", default=DEFAULT_DAEMON_URL, help=argparse.SUPPRESS
    )
    return parser


def options_from_args(args: argparse.Namespace) -> RecheckOptions | None:
    """The options, or None when the selector is missing or mixed."""
    one = bool(args.album_artist and args.album)
    if args.all == one or (args.all and (args.album_artist or args.album)):
        return None
    return RecheckOptions(
        album_artist=args.album_artist,
        album=args.album,
        all=args.all,
        apply=args.apply,
        daemon_url=args.daemon_url,
    )


# ---------------------------------------------------------------- printing


def _label(unit: RecheckUnit) -> str:
    names = ", ".join(f"{a} / {b}" for a, b in unit.albums) or unit.root
    return f"{names}  ({unit.root})"


def _print_plan(out: TextIO, unit: RecheckUnit, data: dict[str, Any]) -> None:
    print(_label(unit), file=out)
    for f in data["files"]:
        print(f"  {f['path']}", file=out)
        for c in f["changes"]:
            print(
                f"    {c['field']}: {_shown(c['old'])} -> {_shown(c['new'])}", file=out
            )
        for n in f["not_changed"]:
            print(f"    {n['field']}: not changed ({n['reason']})", file=out)
    if data["refused"]:
        refused = ", ".join(r["reason"] for r in data["refused"])
        print(f"  Not guessed: {refused}", file=out)


def _shown(value: Any) -> str:
    return "(blank)" if value in (None, "") else str(value)


# ---------------------------------------------------------------- applying


def _apply_via_daemon(
    post: PostFn,
    options: RecheckOptions,
    token: str | None,
    unit: RecheckUnit,
    plan_token: str,
) -> dict[str, Any]:
    album_artist, album = unit.albums[0]
    headers = {"X-Kamp-Token": token} if token else {}
    try:
        resp = post(
            options.daemon_url.rstrip("/") + APPLY_PATH,
            json={"album_artist": album_artist, "album": album, "token": plan_token},
            headers=headers,
            timeout=180,
        )
    except ConnectionError as exc:
        raise DaemonUnreachable(str(exc)) from exc
    try:
        body = resp.json()
    except ValueError:
        body = {}  # a 401 or a proxy error page has no JSON body
    if resp.status_code == 200:
        result: dict[str, Any] = body
        return result
    detail = body.get("detail") if isinstance(body, dict) else None
    return {"status": "error", "error": f"daemon answered {resp.status_code}: {detail}"}


def _journal_entries(data: dict[str, Any]) -> list[dict[str, Any]]:
    if "root" not in data:
        return []  # the daemon refused: nothing was written
    root = Path(data["root"])
    old = {
        (f["path"], c["field"]): c for f in data.get("files", []) for c in f["changes"]
    }
    entries = []
    for w in data.get("written", []):
        for name in w["fields"]:
            change = old.get((w["path"], name), {})
            entries.append(
                {
                    "path": str(root / w["path"]),
                    "field": name,
                    "old": change.get("old"),
                    "new": change.get("new"),
                }
            )
    return entries


def run_recheck(
    options: RecheckOptions,
    *,
    index: Any,
    library_path: Path | None,
    state_dir: Path,
    post: PostFn | None,
    auth_token: str | None,
    scan: Callable[[Path], Any] | None = None,
    out: TextIO = sys.stdout,
    err: TextIO = sys.stderr,
) -> int:
    """Preview (and with ``options.apply`` write) Re-check; the exit code.

    0: done; 1: a write failed or a unit went stale; 2: album not found.
    """
    units = build_units(index.recheck_rows())
    if options.all:
        selected = units
    else:
        assert options.album_artist is not None and options.album is not None
        found = unit_for_album(units, options.album_artist, options.album)
        if found is None:
            print(
                f"No local album {options.album_artist} / {options.album} in the library.",
                file=err,
            )
            return 2
        selected = [found]

    skipped: Counter[str] = Counter()
    planned: list[tuple[RecheckUnit, dict[str, Any]]] = []
    for i, unit in enumerate(selected, start=1):
        data = to_json(plan_unit(unit))
        if options.all and i % 50 == 0:
            print(f"Checked {i}/{len(selected)} albums", file=err)
        if data["skip"]:
            skipped[data["skip_reason"]] += 1
            if not options.all:
                print(f"{_label(unit)}\n  Skipped: {data['skip_reason']}", file=out)
            continue
        if data["change_count"] or data["files"]:
            _print_plan(out, unit, data)
            planned.append((unit, data))
        elif not options.all:
            print(f"{_label(unit)}\n  Nothing to change.", file=out)

    changes = sum(d["change_count"] for _, d in planned)
    files = sum(len(d["files"]) for _, d in planned)
    print(
        f"\n{len(selected)} album group(s) checked: {changes} change(s) to"
        f" {files} file(s) in {len(planned)}; {sum(skipped.values())} skipped.",
        file=out,
    )
    for reason, count in sorted(skipped.items()):
        print(f"  Skipped {count}: {reason}", file=out)
    if not options.apply:
        if changes:
            print("Nothing written. Add --apply to write these changes.", file=out)
        return 0
    to_apply = [(u, d) for u, d in planned if d["change_count"]]
    if not to_apply:
        return 0
    return _apply_all(
        to_apply,
        options=options,
        index=index,
        library_path=library_path,
        state_dir=state_dir,
        post=post,
        auth_token=auth_token,
        scan=scan,
        out=out,
    )


def _apply_all(
    to_apply: list[tuple[RecheckUnit, dict[str, Any]]],
    *,
    options: RecheckOptions,
    index: Any,
    library_path: Path | None,
    state_dir: Path,
    post: PostFn | None,
    auth_token: str | None,
    scan: Callable[[Path], Any] | None,
    out: TextIO,
) -> int:
    stamp = datetime.datetime.now().strftime("%Y%m%d-%H%M%S-%f")
    journal_path = state_dir / JOURNAL_DIR / f"recheck-{stamp}.json"
    journal: list[dict[str, Any]] = []
    via_daemon = post is not None
    failures = 0
    for unit, data in to_apply:
        result: dict[str, Any] | None = None
        if via_daemon:
            assert post is not None
            try:
                result = _apply_via_daemon(
                    post, options, auth_token, unit, data["token"]
                )
            except DaemonUnreachable:
                via_daemon = False
                print("Kamp is not running: writing here, then scanning.", file=out)
        if result is None:
            result = _apply_here(index, unit, data)
        failures += _report(out, unit, result)
        entries = _journal_entries(result)
        if entries:
            journal.extend(entries)
            # Rewritten after every unit, so a crash mid-run keeps the record.
            journal_path.parent.mkdir(parents=True, exist_ok=True)
            journal_path.write_text(json.dumps(journal, indent=1), encoding="utf-8")
    if journal:
        print(f"Old values saved to {journal_path}", file=out)
    if not via_daemon and scan is not None and library_path is not None:
        scan(library_path)
        print("Library scanned.", file=out)
    return 1 if failures else 0


def _apply_here(index: Any, unit: RecheckUnit, data: dict[str, Any]) -> dict[str, Any]:
    """Write one unit in this process, recording its fields as heuristic.

    KAMP-840: the plan in *data* names exactly what the apply will write, so
    those rows are left before the write (for the scan that follows) and the
    ones the apply did not write (stale, locked, failed) are dropped after.
    Recording never stops the repair: a lost row reads as import.
    """
    root = Path(unit.root)
    planned = recheck_plan_fields(data)
    try:
        index.add_pending_tag_sources(
            (root / rel, name, "heuristic") for rel, name in planned
        )
    except Exception:  # noqa: BLE001
        planned = []
    result: dict[str, Any] | None = None
    try:
        result = to_json(apply_unit(unit, expected_token=data["token"]))
        return result
    finally:
        written = recheck_written(result or {})
        try:
            index.discard_pending_tag_sources(
                (root / rel, name)
                for rel, name in planned
                if (rel, name) not in written
            )
        except Exception:  # noqa: BLE001
            pass


def _report(out: TextIO, unit: RecheckUnit, result: dict[str, Any]) -> int:
    """Print one unit's outcome; the number of problems it had."""
    status = result.get("status")
    if status == "applied":
        written = len(result.get("written", []))
        print(f"{_label(unit)}: wrote {written} file(s)", file=out)
        for f in result.get("failed", []):
            print(f"  Not written: {f['path']}: {f['error']}", file=out)
        for s in result.get("skipped", []):
            print(f"  Left alone: {s['path']}: {s['reason']}", file=out)
        return len(result.get("failed", []))
    if status == "stale":
        print(f"{_label(unit)}: files changed since the preview; run again.", file=out)
    elif status == "skipped":
        print(f"{_label(unit)}: skipped: {result.get('skip_reason')}", file=out)
        return 0
    else:
        print(f"{_label(unit)}: {result.get('error', status)}", file=out)
    return 1


# ---------------------------------------------------------------- entry


def main(args: argparse.Namespace) -> int:  # pragma: no cover - wiring only
    """``kamp recheck``: real DB, real daemon URL, real scanner."""
    import requests

    from kamp_core.library import LibraryIndex, LibraryScanner

    from .config import _state_dir, token_path

    options = options_from_args(args)
    if options is None:
        print(
            "kamp recheck: give --album-artist and --album, or --all", file=sys.stderr
        )
        return 2
    state = _state_dir()
    index = LibraryIndex(state / "library.db")
    try:
        raw = index.get_setting("paths.library")
        library = Path(raw).expanduser() if raw else None
        token_file = token_path()
        token = token_file.read_text().strip() if token_file.exists() else None

        def post(url: str, **kwargs: Any) -> Any:
            try:
                return requests.post(url, **kwargs)
            except requests.ConnectionError as exc:
                raise ConnectionError(str(exc)) from exc

        return run_recheck(
            options,
            index=index,
            library_path=library,
            state_dir=state,
            post=post,
            auth_token=token,
            scan=lambda p: LibraryScanner(index).scan(p),
        )
    finally:
        index.close()
