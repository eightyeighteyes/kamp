"""KAMP-846 seed child: save the harness's reviews into a scratch library.

Run by ``kamp846_needs_review`` under the daemon's own guarded env, never
imported by it, so the ``LibraryIndex`` it opens is the scratch one and can't
reach the keychain. The daemon has scanned the files by then: a review saved
now is hashed against the tags the scan read, so it stays open.

    python kamp846_seed_child.py <library.db> <reviews.json>
"""

from __future__ import annotations

import json
import sys
from pathlib import Path


def main(argv: list[str]) -> int:
    from kamp_core.library import LibraryIndex

    index = LibraryIndex(Path(argv[0]))
    try:
        for spec in json.loads(Path(argv[1]).read_text(encoding="utf-8")):
            rid = index.save_review(
                spec["track_ids"],
                decision=spec["decision"],
                evidence=spec["evidence"],
                changes=spec["changes"],
            )
            if spec["dismissed"]:
                index.dismiss_review(rid)
    finally:
        index.close()
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
