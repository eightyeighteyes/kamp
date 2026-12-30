"""``python -m scripts.harness.tagcompare run``: compare Kamp's tagging (KAMP-834).

Copies the read-only source fixture into a scratch dir, runs Kamp's real
import pipeline on the copy in a guarded child, computes a Picard-rule
reference through a cached, rate-limited MusicBrainz layer, and writes
per-album and per-track CSVs plus a summary into ``<scratch>/report``.

Run from the repo root::

    # Online: the first run fills the cache (about 2,200 requests, ~40 min
    # for the full Soulseek fixture). --user-agent is required and is the
    # identity MusicBrainz sees; there is no default.
    .venv/bin/python -m scripts.harness.tagcompare run \\
        --user-agent 'kamp-tagcompare/1 ( you@example.com )'

    # Offline: every request must already be cached; a miss fails the run.
    .venv/bin/python -m scripts.harness.tagcompare run --offline \\
        --compare-with <first run's scratch dir>

    # A tag transform on the original files only: no Kamp child, no cache,
    # no network (KAMP-835).
    .venv/bin/python -m scripts.harness.tagcompare run \\
        --states original,transform \\
        --transform kamp_core.album_normalizer:harness_transform

    # The evidence model (KAMP-839): controls against the stand-in, then
    # the fixture against the cache; counts per outcome and reason, and
    # how many albums could not be measured.
    .venv/bin/python -m scripts.harness.tagcompare run --offline \\
        --states original,evidence

    # Also run beets (KAMP-854), from a venv the user installed once
    # (beets_side.install_commands()); --beets-controls-only offline until
    # the cache has beets' JSON entries.
    .venv/bin/python -m scripts.harness.tagcompare run --offline \\
        --beets-python ~/.cache/kamp-tagcompare/beets-2.15.0/venv/bin/python \\
        --beets-controls-only

``--albums 'Druqs*'`` and ``--limit N`` cut the fixture down for a dev
loop. The scratch dir is never deleted; its path is printed at the end.
Exit status: 0 ok, 1 a check failed, 2 usage, 3 the guard refused.
"""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

from ..isolation import REPO_ROOT
from .beets_side import BEETS_VERSION, MUTANTS, default_beets_python
from .evidence import EVIDENCE_STATES, run_evidence_cli
from .fixture import DEFAULT_SOURCE
from .mbcache import MIN_INTERVAL, MUSICBRAINZ_URL
from .report import STATES as FULL_STATES
from .run import DEFAULT_CACHE, RunOptions, run
from .transform import TRANSFORM_STATES, run_transform_cli


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m scripts.harness.tagcompare")
    sub = parser.add_subparsers(dest="command", required=True)
    r = sub.add_parser("run", help="run one comparison")
    r.add_argument("--fixture", type=Path, default=DEFAULT_SOURCE)
    r.add_argument("--scratch", type=Path, default=None, help="a new, empty dir")
    r.add_argument("--cache", type=Path, default=DEFAULT_CACHE)
    r.add_argument("--offline", action="store_true", help="fail on any cache miss")
    r.add_argument(
        "--user-agent",
        default="",
        help="required online: the User-Agent MusicBrainz sees,"
        " e.g. 'kamp-tagcompare/1 ( you@example.com )'",
    )
    r.add_argument(
        "--upstream",
        default=MUSICBRAINZ_URL,
        help="MusicBrainz base URL (a loopback stand-in for testing)",
    )
    r.add_argument(
        "--min-interval",
        type=float,
        default=MIN_INTERVAL,
        help=f"seconds between upstream requests (>= {MIN_INTERVAL} unless loopback)",
    )
    r.add_argument("--albums", default="", help="fnmatch glob on album folder names")
    r.add_argument("--limit", type=int, default=0, help="first N album folders")
    r.add_argument("--production-library", type=Path, default=None)
    r.add_argument("--production-watch", type=Path, default=None)
    r.add_argument("--code-dir", type=Path, default=REPO_ROOT)
    r.add_argument(
        "--compare-with",
        type=Path,
        default=None,
        help="an earlier run's scratch dir; its report must be identical",
    )
    r.add_argument(
        "--states",
        default=",".join(FULL_STATES),
        help="original,transform: measure --transform on the original files"
        " only (no Kamp child, no MusicBrainz cache, no network);"
        " original,evidence: the KAMP-839 evidence model",
    )
    r.add_argument(
        "--transform",
        default="",
        help="module:function, e.g. kamp_core.album_normalizer:harness_transform",
    )
    r.add_argument(
        "--recheck",
        action="store_true",
        help="KAMP-838: after the import, Re-check the library with --code-dir",
    )
    r.add_argument(
        "--recheck-preview",
        action="store_true",
        help="with --recheck: plan only; every file must stay byte-identical",
    )
    r.add_argument(
        "--import-code-dir",
        type=Path,
        default=None,
        help="the tree the import runs (with --recheck: a pre-836 worktree)",
    )
    r.add_argument(
        "--beets-python",
        type=Path,
        default=os.environ.get("KAMP_BEETS_PYTHON") or None,
        help="KAMP-854: also run beets, with this venv interpreter (outside"
        f" the repo; e.g. {default_beets_python()}); env KAMP_BEETS_PYTHON",
    )
    r.add_argument(
        "--beets-config-mutant",
        default="",
        choices=["", *MUTANTS],
        help="positive control: break beets' config the named way",
    )
    r.add_argument(
        "--beets-controls-only",
        action="store_true",
        help="beets on the control albums only (offline, before the fill)",
    )
    r.add_argument(
        "--beets-any-version",
        action="store_true",
        help=f"accept a beets other than the pinned {BEETS_VERSION}",
    )
    r.add_argument(
        "--beets-online-only",
        action="store_true",
        help="the reference and Kamp read the cache offline; only beets' real"
        " pass may go upstream (refill beets' JSON in a filled cache)",
    )
    r.add_argument(
        "--requests",
        action="store_true",
        help="KAMP-856: count MusicBrainz requests per album; an offline miss"
        " truncates that album instead of stopping the run",
    )
    r.add_argument(
        "--requests-baseline",
        type=Path,
        default=None,
        help="an earlier --requests run's scratch dir; no album may exceed it",
    )
    r.add_argument(
        "--ignore-lookup-query",
        action="append",
        default=[],
        metavar="PARAM",
        help="KAMP-866: a release-lookup query parameter the baseline rule"
        " leaves out (inc, when a change only adds an include); ignoring inc"
        " also requires artist-credits on every lookup",
    )
    args = parser.parse_args(argv)
    if args.requests_baseline is not None and not args.requests:
        print("usage: --requests-baseline needs --requests")
        return 2
    if args.ignore_lookup_query and args.requests_baseline is None:
        print("usage: --ignore-lookup-query needs --requests-baseline")
        return 2
    beets_flags = (
        args.beets_config_mutant
        or args.beets_controls_only
        or args.beets_any_version
        or args.beets_online_only
    )
    if beets_flags and args.beets_python is None:
        print("usage: the --beets-* options need --beets-python")
        return 2
    if args.beets_online_only and (args.offline or args.beets_controls_only):
        print("usage: --beets-online-only is an online beets real pass")
        return 2
    if args.beets_python is not None and args.recheck:
        print("usage: --beets-python and --recheck are separate runs")
        return 2
    if (args.recheck_preview or args.import_code_dir) and not args.recheck:
        print("usage: --recheck-preview and --import-code-dir need --recheck")
        return 2
    if args.recheck and args.import_code_dir is None:
        # The controls' expectations assume a library nothing repaired yet.
        print("usage: --recheck needs --import-code-dir (a pre-836 tree)")
        return 2

    states = tuple(s.strip() for s in args.states.split(","))
    if args.requests and (states != FULL_STATES or args.recheck):
        print("usage: --requests is for the full run (no --states, no --recheck)")
        return 2
    if states == EVIDENCE_STATES:
        if args.transform or args.recheck or args.beets_python is not None:
            print("usage: --states original,evidence is a run of its own")
            return 2
        return run_evidence_cli(
            RunOptions(
                source=args.fixture.expanduser().resolve(),
                scratch=args.scratch,
                cache=args.cache.expanduser(),
                offline=args.offline,
                user_agent=args.user_agent,
                upstream=args.upstream,
                min_interval=args.min_interval,
                albums=args.albums,
                limit=args.limit,
                production_library=args.production_library,
                production_watch=args.production_watch,
                code_dir=args.code_dir.resolve(),
            )
        )
    if states == TRANSFORM_STATES:
        if not args.transform:
            print("usage: --states original,transform needs --transform")
            return 2
        opts = RunOptions(
            source=args.fixture.expanduser().resolve(),
            scratch=args.scratch,
            albums=args.albums,
            limit=args.limit,
            production_library=args.production_library,
            production_watch=args.production_watch,
            code_dir=args.code_dir.resolve(),
            transform=args.transform,
        )
        return run_transform_cli(opts)
    if states != FULL_STATES or args.transform:
        # A transform column in the full (Kamp child) run is not built yet.
        print(
            f"usage: --states is {','.join(FULL_STATES)} (default) or"
            f" {','.join(TRANSFORM_STATES)}; --transform only with the latter"
        )
        return 2

    return run(
        RunOptions(
            source=args.fixture.expanduser().resolve(),
            scratch=args.scratch,
            cache=args.cache.expanduser(),
            offline=args.offline,
            user_agent=args.user_agent,
            upstream=args.upstream,
            min_interval=args.min_interval,
            albums=args.albums,
            limit=args.limit,
            production_library=args.production_library,
            production_watch=args.production_watch,
            code_dir=args.code_dir.resolve(),
            compare_with=args.compare_with,
            recheck=args.recheck,
            recheck_preview=args.recheck_preview,
            import_code_dir=(
                args.import_code_dir.resolve() if args.import_code_dir else None
            ),
            beets_python=(
                Path(args.beets_python).expanduser() if args.beets_python else None
            ),
            beets_mutant=args.beets_config_mutant,
            beets_controls_only=args.beets_controls_only,
            beets_any_version=args.beets_any_version,
            beets_online_only=args.beets_online_only,
            requests=args.requests,
            requests_baseline=(
                args.requests_baseline.expanduser().resolve()
                if args.requests_baseline
                else None
            ),
            requests_ignore_query=tuple(args.ignore_lookup_query),
        )
    )


if __name__ == "__main__":
    sys.exit(main())
