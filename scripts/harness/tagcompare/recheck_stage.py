"""The ``--recheck`` stage of a tag-compare run (KAMP-838).

Re-check repairs albums *already in the library*, and KAMP-836 controls are
repaired at import, so a damaged library is built first: the import child
runs a pre-836 tree (``--import-code-dir``, a ``controls.worktree``). Then
``recheck_child.py`` runs the branch tree over two scratch libraries:

- ``imported``: what the old import made of the drops (its mover renamed
  numberless tracks ``00 - Title`` and filed each year in its own folder);
- ``inplace``: the stamped drops copied as they were and scanned in place,
  a library Kamp never moved (original file names kept).

The parent reads both libraries again (``recheck`` state), compares them
with the state before Re-check, and checks the controls against what local
Re-check can and cannot repair after a pre-836 import (``RECHECK_FIELDS``).
"""

from __future__ import annotations

import hashlib
import json
import shutil
import sys
import time
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, Mapping

from kamp_core.album_tags import (
    TrackTags,
    distinct_years,
    missing_track_numbers,
    player_split_groups,
)

from ..controls import assert_imported_from
from ..isolation import ScratchLayout, harness_env
from ..process import ProcessTree
from .reader import audio_files, read_tags
from .standin import ProbeListener

CHILD = Path(__file__).resolve().parent / "recheck_child.py"
FATAL_EXIT = 70

_NUMBERS = frozenset({"track_number", "track_total"})
#: Fields that must still differ from the reference after a pre-836 import
#: (before Re-check): nothing was repaired at import.
IMPORT_FIELDS: Mapping[str, frozenset[str]] = {
    "untouched": frozenset(),
    "no-numbers": _NUMBERS,
    "year": frozenset({"date"}),
    "artist": frozenset({"album_artist"}),
    "unnumbered": _NUMBERS,
    "bandcamp": frozenset({"date"}),
    "disc-folders": frozenset({"disc_number", "disc_total"}),
    "disc-titles": frozenset({"album", "disc_number", "disc_total"}),
}
#: ...and after Re-check. no-numbers keeps its damage: the old mover named
#: the numberless files "00 - Title", so no file name gives the number back
#: (review F4). artist stays split: two artist folders, two units (F9).
#: disc-folders were flattened into one folder with duplicate numbers, so
#: no disc is invented; disc-titles get album and disc from the marker, but
#: a total needs discs 1..N in one unit.
RECHECK_FIELDS: Mapping[str, frozenset[str]] = {
    **IMPORT_FIELDS,
    "year": frozenset(),
    "disc-titles": frozenset({"disc_total"}),
}


@dataclass
class RecheckChild:
    exit_code: int | None
    libraries: dict[str, dict[str, Any]] = field(default_factory=dict)
    log: str = ""
    marker_ok: bool = False
    probe_connections: int = 0


def tree_hashes(root: Path) -> dict[str, str]:
    """sha256 of every audio file under *root*, by relative path."""
    return {
        p.relative_to(root).as_posix(): hashlib.sha256(p.read_bytes()).hexdigest()
        for p in audio_files(root)
    }


def copy_inplace(watch: Path, dest: Path) -> None:
    """The stamped drops, copied before the import consumes them."""
    shutil.copytree(watch, dest)


def run_recheck_child(
    layout: ScratchLayout,
    code_dir: Path,
    libraries: list[dict[str, str]],
    *,
    preview: bool,
    timeout: float = 3600,
) -> RecheckChild:
    env = harness_env(layout, code_dir)
    assert_imported_from(code_dir, env)
    out = layout.root / "recheck-out"
    out.mkdir(parents=True, exist_ok=True)
    with ProbeListener() as probe:
        config = {
            "probe_port": probe.port,
            "libraries": libraries,
            "out": str(out),
            "preview": preview,
        }
        config_path = layout.root / "recheck-config.json"
        config_path.write_text(json.dumps(config, indent=1), encoding="utf-8")
        log_path = layout.logs / "recheck-child.log"
        tree = ProcessTree(
            [sys.executable, str(CHILD), str(config_path)],
            cwd=code_dir,
            env=env,
            log_path=log_path,
        )
        result = RecheckChild(exit_code=None)
        with tree:
            deadline = time.monotonic() + timeout
            while tree.poll() is None and time.monotonic() < deadline:
                time.sleep(0.2)
            pid = tree.pid
            result.exit_code = tree.poll()
        result.probe_connections = probe.connections
    result.marker_ok = (layout.markers / f"harness-loaded.{pid}").exists()
    result.log = log_path.read_text(encoding="utf-8", errors="replace")
    for lib in libraries:
        path = out / f"recheck-{lib['name']}.json"
        if path.exists():
            result.libraries[lib["name"]] = json.loads(path.read_text("utf-8"))
    return result


def read_state(
    roots: list[Path],
    id_owner: Mapping[str, str],
    originals: Mapping[str, list[TrackTags]],
) -> dict[str, list[TrackTags]]:
    """Every album's tracks under *roots*, aligned to the original file names.

    The imported library's roots include the watch folder: a quarantined
    album stays there, and is "not lost" (Re-check never sees it).
    """
    by_key: dict[str, dict[str, TrackTags]] = {k: {} for k in originals}
    for root in roots:
        for path in audio_files(root):
            t = read_tags(path, path.relative_to(root).as_posix())
            owner = id_owner.get(t.harness_id)
            if owner is None:
                continue
            by_key[owner][t.harness_id] = t
    out: dict[str, list[TrackTags]] = {}
    for key, tracks in originals.items():
        found = by_key[key]
        out[key] = [
            replace(found[t.harness_id], rel_path=t.rel_path)
            for t in tracks
            if t.harness_id in found
        ]
    return out


def unit_outcomes(child_lib: Mapping[str, Any]) -> dict[str, int]:
    """How the units went: changed, unchanged, and each skip reason."""
    counts: dict[str, int] = {}
    for entry in child_lib.get("units", []):
        plan = entry["plan"]
        label = (
            f"skipped: {plan['skip_reason']}"
            if plan["skip"]
            else ("changed" if plan["change_count"] else "unchanged")
        )
        counts[label] = counts.get(label, 0) + 1
    return dict(sorted(counts.items()))


def refusals(child_lib: Mapping[str, Any]) -> dict[str, int]:
    counts: dict[str, int] = {}
    for entry in child_lib.get("units", []):
        for r in entry["plan"]["refused"]:
            counts[r["reason"]] = counts.get(r["reason"], 0) + 1
    return dict(sorted(counts.items()))


def metrics_table(
    real_keys: list[str],
    before: Mapping[str, list[TrackTags]],
    after: Mapping[str, list[TrackTags]],
) -> dict[str, dict[str, Any]]:
    """The 834 report's per-state metrics, before and after Re-check."""
    out: dict[str, dict[str, Any]] = {}
    for label, states in (("before", before), ("after", after)):
        per = {k: states[k] for k in real_keys if states.get(k)}
        split = [player_split_groups(t) for t in per.values()]
        missing = [missing_track_numbers(t) for t in per.values()]
        years = [len(distinct_years(t)) for t in per.values()]
        out[label] = {
            "albums": len(per),
            "albums_split_by_a_player": sum(1 for v in split if v),
            "extra_player_groups": sum(split),
            "albums_missing_track_numbers": sum(1 for v in missing if v),
            "tracks_missing_track_numbers": sum(missing),
            "albums_with_more_than_one_year": sum(1 for v in years if v > 1),
        }
    return out


def markdown(summary: Mapping[str, Any]) -> str:
    lines = ["# Re-check summary (KAMP-838)", ""]
    for name, lib in summary["libraries"].items():
        lines += [
            f"## {name}",
            "",
            "| metric | before | after |",
            "|---|---|---|",
        ]
        for metric, value in lib["metrics"]["before"].items():
            lines.append(f"| {metric} | {value} | {lib['metrics']['after'][metric]} |")
        lines += [
            "",
            f"Units: {lib['unit_outcomes']}.",
            f"Not guessed: {lib['refusals']}.",
            f"Files written: {lib['files_written']}; second pass changes:"
            f" {lib['second_pass_changes']}; DB stable after mtime bump:"
            f" {lib['db_stable_after_mtime_bump']}; albums {lib['albums_before']}"
            f" -> {lib['albums_after']}; empty albums after: {lib['empty_albums_after']}.",
            f"Files lost: {len(lib['files_lost'])}.",
            "",
        ]
    lines += ["Controls (imported library): " + ", ".join(summary["controls"]), ""]
    return "\n".join(lines)


def files_written(child_lib: Mapping[str, Any]) -> int:
    return sum(
        len(e.get("result", {}).get("written", [])) for e in child_lib.get("units", [])
    )
