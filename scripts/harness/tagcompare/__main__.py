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

``--albums 'Druqs*'`` and ``--limit N`` cut the fixture down for a dev
loop. The scratch dir is never deleted; its path is printed at the end.
Exit status: 0 ok, 1 a check failed, 2 usage, 3 the guard refused.
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

from ..isolation import REPO_ROOT
from .fixture import DEFAULT_SOURCE
from .mbcache import MIN_INTERVAL, MUSICBRAINZ_URL
from .run import DEFAULT_CACHE, RunOptions, run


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
    args = parser.parse_args(argv)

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
        )
    )


if __name__ == "__main__":
    sys.exit(main())
