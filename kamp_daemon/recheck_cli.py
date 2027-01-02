"""``kamp recheck``: preview, and optionally apply, Re-check from the shell.

KAMP-838 made it; KAMP-863 made it decide by evidence. By default each
album is looked up on MusicBrainz and gets an outcome (fixed, flagged or
held) with its reasons; ``--apply`` writes it, and a flagged or held album
gets a review row (``/api/v1/reviews``). ``--local-only`` is the KAMP-838
repair: no lookup, no outcome, no review rows, and fast.

- **Daemon running:** every unit goes through the daemon, one at a time:
  ``POST /api/v1/albums/recheck/preview?origin=cli`` (a BATCH lookup in the
  daemon's spawn child, through its MusicBrainz broker, so UI previews go
  first), then, with ``--apply``, ``POST .../apply`` with that preview's
  token, at once. The daemon holds the preview (its CLI pool never evicts a
  UI preview), so the apply writes exactly what was printed with no second
  lookup. A preview the daemon no longer holds (``preview_expired``, e.g.
  after a daemon restart) is previewed once more and applied only if it is
  unchanged. Reachability is tested by connecting, not by a pidfile.
- **No daemon:** the same steps in this process, with the lookup in a spawn
  child of its own (``recheck_worker``, never in this process), then one
  library scan at the end.

``--all`` without ``--apply`` still looks every album up (the CLI is
explicit about it), so it prints an estimate first: up to about 17 requests
per searched album at 1 request/s (KAMP-856), two to six for a well-tagged
one (KAMP-894). The old "preview everything, then
apply" step is gone with the lookup: ``--apply`` applies each album right
after its own preview. ``--local-only`` keeps both the speed and that step.

If MusicBrainz cannot be reached, the run stops (exit 1) before writing
that album: applying would only record a "could not be reached" hold for
every album that follows.

Every apply appends the old values of every field it wrote to a JSON
journal in the state directory, so a library-wide run can be undone by hand.

Reads the library path from the settings table directly rather than
``Config.load``: that would also load stored credentials, which a tag
repair has no use for.
"""

from __future__ import annotations

import argparse
import datetime
import json
import sys
import time
from collections import Counter
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Protocol, TextIO

from kamp_core.recheck import (
    RecheckUnit,
    apply_unit,
    build_units,
    mark_user_edits,
    plan_unit,
    to_json,
    unit_for_album,
)
from kamp_core.tag_provenance import recheck_plan_fields, recheck_written

DEFAULT_DAEMON_URL = "http://127.0.0.1:47483"
PREVIEW_PATH = "/api/v1/albums/recheck/preview"
APPLY_PATH = "/api/v1/albums/recheck/apply"
JOURNAL_DIR = "recheck-journal"
#: KAMP-856's measure: about 17 requests per searched album, at 1/s. An
#: upper estimate since KAMP-894, which settles well-tagged albums in two
#: to six; how many of a library's are can't be known before looking.
SECONDS_PER_ALBUM = 17.0
#: A CLI preview is a BATCH lookup in the daemon: past the worker's own
#: child timeout (recheck_worker.PLAN_TIMEOUT_SECONDS) plus a margin.
PREVIEW_TIMEOUT_S = 960.0

OUTCOME_WORDS = {
    "auto_fix": "Fixed",
    "fix_and_flag": "Fixed and flagged for review",
    "hold": "Held for review",
}


class _Response(Protocol):
    status_code: int

    def json(self) -> Any: ...


#: ``post(url, json=..., params=..., headers=..., timeout=...)``; raises
#: ConnectionError (or a subclass) when nothing listens.
PostFn = Callable[..., _Response]
#: ``kamp_daemon.recheck_worker.run_recheck_in_subprocess``'s signature.
RunnerFn = Callable[..., Any]


class DaemonUnreachable(Exception):
    """Nothing answered at the daemon URL."""


@dataclass
class RecheckOptions:
    album_artist: str | None = None
    album: str | None = None
    all: bool = False
    apply: bool = False
    local_only: bool = False
    daemon_url: str = DEFAULT_DAEMON_URL


def add_parser(subparsers: Any) -> argparse.ArgumentParser:
    """Register ``recheck`` on the ``kamp`` subcommand parser."""
    parser: argparse.ArgumentParser = subparsers.add_parser(
        "recheck",
        help=(
            "Re-check tags of albums already in the library against MusicBrainz"
            " and show the outcome and changes; nothing is written without --apply."
        ),
    )
    parser.add_argument("--album-artist", metavar="NAME", default=None)
    parser.add_argument("--album", metavar="TITLE", default=None)
    parser.add_argument(
        "--all",
        action="store_true",
        help=(
            "Re-check every album in the library. Each album is looked up on"
            " MusicBrainz (up to about 17 s an album), even without --apply."
        ),
    )
    parser.add_argument(
        "--apply",
        action="store_true",
        help=(
            "Write each album's changes right after its preview (journal of old"
            " values in the state dir); flagged and held albums get a review."
        ),
    )
    parser.add_argument(
        "--local-only",
        action="store_true",
        help=(
            "Only the quick local repair: no MusicBrainz lookup, no outcome,"
            " no review rows."
        ),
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
        local_only=bool(getattr(args, "local_only", False)),
        daemon_url=args.daemon_url,
    )


# ---------------------------------------------------------------- printing


def _label(unit: RecheckUnit) -> str:
    names = ", ".join(f"{a} / {b}" for a, b in unit.albums) or unit.root
    return f"{names}  ({unit.root})"


def _print_plan(out: TextIO, unit: RecheckUnit, data: dict[str, Any]) -> None:
    print(_label(unit), file=out)
    outcome = data.get("outcome")
    if outcome:
        reasons = ", ".join(r["text"] for r in data.get("reasons", []))
        release = data.get("release") or {}
        print(
            f"  {OUTCOME_WORDS.get(outcome, outcome)}"
            + (f": {reasons}" if reasons else "")
            + (
                f"  [MusicBrainz: {release.get('title')} ({release.get('mbid')})]"
                if release
                else ""
            ),
            file=out,
        )
    for f in data["files"]:
        print(f"  {f['path']}", file=out)
        for c in f["changes"]:
            mark = "  (you edited this)" if c.get("user") else ""
            source = "  [MusicBrainz]" if c.get("source") == "musicbrainz" else ""
            print(
                f"    {c['field']}: {_shown(c['old'])} -> {_shown(c['new'])}"
                f"{source}{mark}",
                file=out,
            )
        for n in f["not_changed"]:
            print(f"    {n['field']}: not changed ({n['reason']})", file=out)
    if data["refused"]:
        refused = ", ".join(r["reason"] for r in data["refused"])
        print(f"  Not guessed: {refused}", file=out)


def _shown(value: Any) -> str:
    return "(blank)" if value in (None, "") else str(value)


def _duration(seconds: float) -> str:
    if seconds < 90:
        return f"{seconds:.0f} s"
    if seconds < 5400:
        return f"{seconds / 60:.0f} min"
    return f"{seconds / 3600:.1f} h"


# ---------------------------------------------------------------- the daemon


def _post_daemon(
    post: PostFn,
    url: str,
    token: str | None,
    *,
    timeout: float,
    **kwargs: Any,
) -> tuple[int, Any]:
    headers = {"X-Kamp-Token": token} if token else {}
    try:
        resp = post(url, headers=headers, timeout=timeout, **kwargs)
    except ConnectionError as exc:
        raise DaemonUnreachable(str(exc)) from exc
    try:
        body = resp.json()
    except ValueError:
        body = {}  # a 401 or a proxy error page has no JSON body
    return resp.status_code, body


def _error(status: int, body: Any) -> dict[str, Any]:
    detail = body.get("detail") if isinstance(body, dict) else None
    if isinstance(detail, dict):
        detail = detail.get("message") or detail.get("code")
    return {"status": "error", "error": f"daemon answered {status}: {detail}"}


def _code(body: Any) -> str | None:
    detail = body.get("detail") if isinstance(body, dict) else None
    return detail.get("code") if isinstance(detail, dict) else None


def _apply_via_daemon(
    post: PostFn,
    options: RecheckOptions,
    token: str | None,
    unit: RecheckUnit,
    plan_token: str,
) -> dict[str, Any]:
    album_artist, album = unit.albums[0]
    status, body = _post_daemon(
        post,
        options.daemon_url.rstrip("/") + APPLY_PATH,
        token,
        timeout=180,
        json={
            "album_artist": album_artist,
            "album": album,
            "token": plan_token,
            "local_only": options.local_only,
        },
    )
    if status == 200:
        result: dict[str, Any] = body
        return result
    if _code(body) == "preview_expired":
        return {"status": "preview_expired"}
    return _error(status, body)


def _preview_via_daemon(
    post: PostFn, options: RecheckOptions, token: str | None, unit: RecheckUnit
) -> dict[str, Any]:
    album_artist, album = unit.albums[0]
    status, body = _post_daemon(
        post,
        options.daemon_url.rstrip("/") + PREVIEW_PATH,
        token,
        timeout=PREVIEW_TIMEOUT_S,
        params={"album_artist": album_artist, "album": album, "origin": "cli"},
    )
    if status == 200:
        data: dict[str, Any] = body
        return data
    return _error(status, body)


# ---------------------------------------------------------------- journal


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


class _Journal:
    def __init__(self, state_dir: Path) -> None:
        stamp = datetime.datetime.now().strftime("%Y%m%d-%H%M%S-%f")
        self.path = state_dir / JOURNAL_DIR / f"recheck-{stamp}.json"
        self.entries: list[dict[str, Any]] = []

    def add(self, result: dict[str, Any]) -> None:
        entries = _journal_entries(result)
        if entries:
            self.entries.extend(entries)
            # Rewritten after every unit, so a crash mid-run keeps the record.
            self.path.parent.mkdir(parents=True, exist_ok=True)
            self.path.write_text(json.dumps(self.entries, indent=1), encoding="utf-8")

    def report(self, out: TextIO) -> None:
        if self.entries:
            print(f"Old values saved to {self.path}", file=out)


# ---------------------------------------------------------------- entry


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
    runner: RunnerFn | None = None,
    clock: Callable[[], float] = time.monotonic,
) -> int:
    """Preview (and with ``options.apply`` write) Re-check; the exit code.

    0: done; 1: a write failed, a unit went stale or MusicBrainz could not
    be reached; 2: album not found. *runner* is the spawn worker (tests
    pass an inline one).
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
    common: dict[str, Any] = {
        "options": options,
        "index": index,
        "library_path": library_path,
        "state_dir": state_dir,
        "post": post,
        "auth_token": auth_token,
        "scan": scan,
        "out": out,
        "err": err,
    }
    if options.local_only:
        return _run_local_only(selected, **common)
    return _run_by_evidence(selected, runner=runner, clock=clock, **common)


# ---------------------------------------------------------------- by evidence


def _default_runner() -> RunnerFn:  # pragma: no cover - wiring only
    from .recheck_worker import run_recheck_in_subprocess

    return run_recheck_in_subprocess


def _run_by_evidence(
    selected: list[RecheckUnit],
    *,
    options: RecheckOptions,
    index: Any,
    library_path: Path | None,
    state_dir: Path,
    post: PostFn | None,
    auth_token: str | None,
    scan: Callable[[Path], Any] | None,
    out: TextIO,
    err: TextIO,
    runner: RunnerFn | None,
    clock: Callable[[], float],
) -> int:
    started = clock()
    if options.all:
        print(
            f"{len(selected)} album group(s) to check. Each one is looked up on"
            f" MusicBrainz (about {SECONDS_PER_ALBUM:.0f} s an album at 1 request/s):"
            f" up to {_duration(len(selected) * SECONDS_PER_ALBUM)}."
            " For the quick local-only repair, use --local-only.",
            file=err,
        )
    here = _Here(index, runner or _default_runner())
    via_daemon = post is not None
    counts: Counter[str] = Counter()
    journal = _Journal(state_dir)
    failures = 0
    wrote_here = False
    for i, unit in enumerate(selected, start=1):
        if options.all and i % 10 == 0:
            print(
                f"Checked {i}/{len(selected)} albums ({_duration(clock() - started)})",
                file=err,
            )
        data: dict[str, Any] | None = None
        if via_daemon:
            assert post is not None
            try:
                data = _preview_via_daemon(post, options, auth_token, unit)
            except DaemonUnreachable:
                via_daemon = False
                print("Kamp is not running: checking here, then scanning.", file=out)
        if data is None:
            data = here.preview(unit)
        if data.get("status") == "error":
            print(f"{_label(unit)}: {data['error']}", file=out)
            failures += 1
            continue
        if data["skip"]:
            counts["skipped"] += 1
            if not options.all:
                print(f"{_label(unit)}\n  Skipped: {data['skip_reason']}", file=out)
            continue
        if not data.get("musicbrainz", {}).get("available", True):
            wait = float(data["musicbrainz"].get("retry_after") or 0)
            print(
                f"{_label(unit)}\n  MusicBrainz could not be reached"
                + (f" (try again in {_duration(wait)})" if wait else "")
                + ". Stopped here; nothing more was written. Run again later, or"
                " use --local-only.",
                file=out,
            )
            failures += 1
            break
        outcome = str(data.get("outcome"))
        if data["change_count"] or data["files"] or outcome != "auto_fix":
            _print_plan(out, unit, data)
        elif not options.all:
            print(f"{_label(unit)}\n  Nothing to change.", file=out)
        if not (data["change_count"] or data.get("creates_review")):
            counts["unchanged"] += 1
            continue
        if not options.apply:
            counts[outcome] += 1
            continue
        if via_daemon:
            assert post is not None
            result = _apply_daemon_with_retry(post, options, auth_token, unit, data)
        else:
            result = here.apply(unit, data)
            wrote_here = True
        problems = _report(out, unit, result)
        failures += problems
        if result.get("status") == "applied":
            counts[outcome] += 1
        journal.add(result)
    journal.report(out)
    _summary(out, len(selected), counts, clock() - started, applied=options.apply)
    if wrote_here and scan is not None and library_path is not None:
        scan(library_path)
        print("Library scanned.", file=out)
    return 1 if failures else 0


def _apply_daemon_with_retry(
    post: PostFn,
    options: RecheckOptions,
    auth_token: str | None,
    unit: RecheckUnit,
    data: dict[str, Any],
) -> dict[str, Any]:
    """Apply *data*'s token; on ``preview_expired``, preview once more and
    apply only a preview identical to the one printed."""
    result = _apply_via_daemon(post, options, auth_token, unit, data["token"])
    if result.get("status") != "preview_expired":
        return result
    again = _preview_via_daemon(post, options, auth_token, unit)
    if again.get("token") != data["token"]:
        return {"status": "stale"}
    return _apply_via_daemon(post, options, auth_token, unit, again["token"])


def _summary(
    out: TextIO, total: int, counts: Counter[str], elapsed: float, *, applied: bool
) -> None:
    verbs = (
        ("auto_fix", "fixed" if applied else "to fix"),
        ("fix_and_flag", "fixed and flagged" if applied else "to fix and flag"),
        ("hold", "held" if applied else "to hold"),
        ("unchanged", "already right"),
        ("skipped", "skipped"),
    )
    parts = [f"{counts[key]} {word}" for key, word in verbs if counts[key]]
    print(
        f"\n{total} album group(s) checked in {_duration(elapsed)}"
        + (f": {', '.join(parts)}." if parts else "."),
        file=out,
    )
    if not applied and any(counts[k] for k in ("auto_fix", "fix_and_flag", "hold")):
        print("Nothing written. Add --apply to write these changes.", file=out)


class _Here:
    """No daemon: previews and applies in this process, the lookup in a
    spawn child (*runner*), the review rows through *index*."""

    def __init__(self, index: Any, runner: RunnerFn) -> None:
        self.index = index
        self.runner = runner
        self.lookups: dict[str, Any] = {}

    def preview(self, unit: RecheckUnit) -> dict[str, Any]:
        data, lookup = self.runner("plan", unit, priority="batch")
        ids = {rel: tid for rel, tid in zip(unit.files, unit.track_ids) if tid}
        sources = self.index.tag_sources_for(ids.values())
        mark_user_edits(data, {rel: sources.get(tid, {}) for rel, tid in ids.items()})
        if data.get("token"):
            self.lookups[data["token"]] = lookup
        result: dict[str, Any] = data
        return result

    def apply(self, unit: RecheckUnit, data: dict[str, Any]) -> dict[str, Any]:
        from kamp_core.recheck_apply import RecheckBusy, apply_recheck

        def run(u: RecheckUnit, token: str, locked: list[str], lookup: Any) -> Any:
            return self.runner("apply", u, token=token, locked=locked, lookup=lookup)

        try:
            return apply_recheck(
                self.index,
                unit,
                token=data["token"],
                plan=data,
                lookup=self.lookups.pop(data["token"], None),
                run_apply=run,
            )
        except RecheckBusy:
            return {
                "status": "error",
                "error": "a review of this album is being written; run again",
            }


# ---------------------------------------------------------------- local only


def _run_local_only(
    selected: list[RecheckUnit],
    *,
    options: RecheckOptions,
    index: Any,
    library_path: Path | None,
    state_dir: Path,
    post: PostFn | None,
    auth_token: str | None,
    scan: Callable[[Path], Any] | None,
    out: TextIO,
    err: TextIO,
) -> int:
    """KAMP-838's ``kamp recheck``: plan everything here, then apply."""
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
    journal = _Journal(state_dir)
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
        journal.add(result)
    journal.report(out)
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
