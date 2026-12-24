"""Run beets over stamped copies of the albums and compare (KAMP-854).

beets (https://beets.io) is the mature tagger Kamp's pipeline is measured
against: ``beet import`` with its musicbrainz plugin, quiet, autotag on,
on its own copy of every album. It runs in an isolated venv the **user**
installs (``install_commands()``); nothing here installs anything, and no
module CI imports loads beets.

Two passes per run, one after the other:

- ``controls``: the eight control albums, rebuilt as real (silent) MP3s,
  against their **own** stand-in and a scratch cache. They carry fake
  MBIDs, which must never reach the user's cache or musicbrainz.org.
- ``real``: the fixture's albums, through the run's ``CacheServer`` (the
  user's cache). Offline, beets' JSON requests are not in a cache Kamp's
  XML filled, so the first miss aborts the pass, like Kamp's child.

Each pass lives in ``<scratch>/run/beets/<pass>/``: ``in/`` (stamped
copies, never the fixture), ``library/``, ``beetsdir/config.yaml``,
``home/``, ``tmp/``, the probe log and the child's markers. The child
(``beets_child.py``) runs under ``python -I -u`` in that venv and installs
``netguard`` itself: there is no ``sitecustomize`` behind it.
"""

from __future__ import annotations

import json
import os
import shutil
import sys
import time
from collections import Counter
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, Callable, Collection, Mapping, Protocol, Sequence
from urllib.parse import urlsplit

from kamp_core.album_tags import TrackTags
from kamp_core.tag_compare import diff_album, differing_fields

from ..isolation import _DEAD_PROXY, REPO_ROOT
from ..process import ProcessTree
from .control_albums import BEETS_FIELDS, ControlSpec, control_catalogue
from .guard import ProductionPaths, _relation
from .mbcache import CacheRequest, CacheServer, MusicBrainzCache
from .reader import audio_files, read_tags, write_silent_mp3
from .report import BEETS_UPSTREAM_FAILED, AlbumResult
from .standin import ProbeListener, StandInMusicBrainz
from .stamp import write_stamp

#: The pinned beets the comparison was written against (beets >= 2.6 talks
#: JSON to MusicBrainz; the stand-in's JSON follows 2.15.0's reader).
BEETS_VERSION = "2.15.0"

#: The identity the controls' scratch cache sends its stand-in. Loopback only.
CONTROL_USER_AGENT = "kamp-tagcompare-beets-controls/0 ( loopback-only )"

HERE = Path(__file__).resolve().parent
BEETS_CHILD = HERE / "beets_child.py"
PROBE_PLUGIN = HERE / "beets_plugins" / "kampprobe.py"
NETGUARD = HERE.parent / "netguard.py"

#: The status a child uses for "refused to start" (netguard.FATAL_EXIT).
FATAL_EXIT = 70

#: ``--beets-config-mutant`` values (positive controls).
MUTANTS = ("no-musicbrainz",)

#: Upstream failures one pass may meet before it stops. Past this,
#: MusicBrainz is shedding load, and more requests are the wrong answer.
MAX_PASS_FAILURES = 15

#: The outcome of an album whose lookups met an upstream failure.
UPSTREAM_FAILED = BEETS_UPSTREAM_FAILED

#: Where a real beets would keep its config; a run must not create them.
#: Fixed at import, so a test's HOME patch can't hide a real one.
REAL_BEETS_DIRS: tuple[Path, ...] = (
    Path.home() / ".config" / "beets",
    Path.home() / "Library" / "Application Support" / "beets",
    Path.home() / "Library" / "Caches" / "beets",
)

#: Environment the beets child never inherits.
_STRIPPED_PREFIXES = ("ELECTRON_", "VSCODE_", "KAMP_", "BEETS", "PYTHON", "PIP_")
_STRIPPED_NAMES = ("NETRC", "CURL_CA_BUNDLE", "REQUESTS_CA_BUNDLE")


def default_beets_python(version: str = BEETS_VERSION) -> Path:
    venv = Path.home() / ".cache" / "kamp-tagcompare" / f"beets-{version}" / "venv"
    if sys.platform == "win32":
        return venv / "Scripts" / "python.exe"
    return venv / "bin" / "python"


def install_commands(version: str = BEETS_VERSION) -> str:
    """What the user runs once (the only network step; PyPI wheels only)."""
    python = default_beets_python(version)
    venv = python.parent.parent
    return "\n".join(
        [
            f"python3.13 -m venv {venv}",
            f"{python} -m pip install --isolated --only-binary=:all:"
            f" beets=={version}",
            f"{python} -m pip check",
        ]
    )


# ---------------------------------------------------------------- layout


@dataclass(frozen=True)
class BeetsPass:
    """One ``beet import`` run and everything it writes, under ``root``."""

    name: str
    root: Path

    @property
    def in_dir(self) -> Path:
        return self.root / "in"

    @property
    def library(self) -> Path:
        return self.root / "library"

    @property
    def beetsdir(self) -> Path:
        return self.root / "beetsdir"

    @property
    def config_path(self) -> Path:
        return self.beetsdir / "config.yaml"

    @property
    def home(self) -> Path:
        return self.root / "home"

    @property
    def tmp(self) -> Path:
        return self.root / "tmp"

    @property
    def plugin_dir(self) -> Path:
        return self.root / "plugins"

    @property
    def db(self) -> Path:
        return self.root / "library.db"

    @property
    def statefile(self) -> Path:
        return self.root / "state.pickle"

    @property
    def import_log(self) -> Path:
        return self.root / "import.log"

    @property
    def probe_log(self) -> Path:
        return self.root / "probe.jsonl"

    @property
    def out(self) -> Path:
        return self.root / "out"

    @property
    def markers(self) -> Path:
        return self.root / "markers"

    @property
    def log_path(self) -> Path:
        return self.root / "beets-child.log"

    def create(self) -> "BeetsPass":
        for d in (
            self.in_dir,
            # beets prompts for a missing library directory, and a prompt on
            # stdin=DEVNULL is a UserError: create it first.
            self.library,
            self.beetsdir,
            self.home,
            self.tmp,
            self.plugin_dir,
            self.out,
            self.markers,
        ):
            d.mkdir(parents=True, exist_ok=True)
        return self


def beets_config(p: BeetsPass, cache_port: int, *, mutant: str = "") -> dict[str, Any]:
    """beets' config for *p*: the cache only, every path in scratch.

    Absolute paths (relative ones resolve against the config dir). Never
    run with ``-C``: with ``write: yes`` it would rewrite the input tags.
    ``threaded: no`` keeps the order, and so the report, deterministic.
    """
    plugins = ["musicbrainz", "kampprobe"]
    if mutant == "no-musicbrainz":
        plugins = ["kampprobe"]
    elif mutant:
        raise ValueError(f"unknown beets config mutant {mutant!r}")
    return {
        "directory": str(p.library),
        "library": str(p.db),
        "statefile": str(p.statefile),
        "pluginpath": [str(p.plugin_dir)],
        "plugins": plugins,
        "threaded": False,
        "per_disc_numbering": True,
        "original_date": False,
        "musicbrainz": {
            # beets builds http://<host>/ws/2 without parsing the host.
            "host": f"127.0.0.1:{cache_port}",
            "https": False,
            "ratelimit": 100,
            "ratelimit_interval": 1.0,
            "search_limit": 5,
            "genres": False,
            "extra_tags": [],
        },
        "import": {
            "copy": True,
            "move": False,
            "link": False,
            "hardlink": False,
            "reflink": False,
            "write": True,
            "quiet": True,
            "quiet_fallback": "asis",
            "timid": False,
            "resume": False,
            "incremental": False,
            "autotag": True,
            "duplicate_action": "keep",
            "log": str(p.import_log),
        },
    }


def write_config(p: BeetsPass, cfg: Mapping[str, Any]) -> Path:
    """Write *cfg* as ``config.yaml``: JSON is YAML, and Kamp has no PyYAML."""
    p.beetsdir.mkdir(parents=True, exist_ok=True)
    p.config_path.write_text(json.dumps(cfg, indent=1) + "\n", encoding="utf-8")
    p.plugin_dir.mkdir(parents=True, exist_ok=True)
    # A copy in scratch, so beets' pluginpath never points into the repo.
    shutil.copyfile(PROBE_PLUGIN, p.plugin_dir / PROBE_PLUGIN.name)
    return p.config_path


def beets_env(p: BeetsPass, base: Mapping[str, str] | None = None) -> dict[str, str]:
    """The beets child's environment: scratch HOME/XDG/TMP, dead proxy.

    Nothing Python- or pip-specific is inherited (``-I`` ignores most of it
    anyway), nor NETRC (requests' ``trust_env`` reads it). The dead proxy
    sends any non-loopback request to 127.0.0.1:9, which the port guard
    refuses.
    """
    source = os.environ if base is None else base
    env = {
        k: v
        for k, v in source.items()
        if not k.upper().startswith(_STRIPPED_PREFIXES)
        and k.upper() not in _STRIPPED_NAMES
        and "proxy" not in k.lower()
    }
    env.update(
        {
            "HOME": str(p.home),
            "USERPROFILE": str(p.home),
            "BEETSDIR": str(p.beetsdir),
            "XDG_CONFIG_HOME": str(p.home / ".config"),
            "XDG_CACHE_HOME": str(p.home / ".cache"),
            "XDG_DATA_HOME": str(p.home / ".local" / "share"),
            "XDG_STATE_HOME": str(p.home / ".local" / "state"),
            "TMPDIR": str(p.tmp),
            "TEMP": str(p.tmp),
            "TMP": str(p.tmp),
            "PYTHONNOUSERSITE": "1",
            "KAMP_BEETS_PROBE_LOG": str(p.probe_log),
            "http_proxy": _DEAD_PROXY,
            "https_proxy": _DEAD_PROXY,
            "HTTP_PROXY": _DEAD_PROXY,
            "HTTPS_PROXY": _DEAD_PROXY,
            "no_proxy": "127.0.0.1,localhost",
            "NO_PROXY": "127.0.0.1,localhost",
        }
    )
    return env


def beets_install_problems(
    beets_python: Path, production: ProductionPaths, repo: Path = REPO_ROOT
) -> list[str]:
    """Why *beets_python* may not be used; empty when it may.

    The venv must live outside the repo (no third-party code where poetry,
    pytest or mypy would pick it up) and outside production.
    """
    problems: list[str] = []
    venv = beets_python.parent.parent
    rel = _relation(venv, repo)
    if rel in ("is", "is inside"):
        problems.append(f"beets venv {venv} {rel} the repo {repo}")
    for label, prod in production.named():
        rel = _relation(venv, prod)
        if rel is not None:
            problems.append(f"beets venv {venv} {rel} the production {label} {prod}")
    return problems


def real_beets_dirs() -> dict[str, bool]:
    """Which of the real beets config dirs exist (must not change)."""
    return {str(d): d.exists() for d in REAL_BEETS_DIRS}


# ---------------------------------------------------------------- the child


@dataclass
class BeetsResult:
    exit_code: int | None
    log: str = ""
    marker_ok: bool = False
    probe_connections: int = 0
    killed_for_abort: bool = False
    timed_out: bool = False
    records: list[dict[str, Any]] = field(default_factory=list)
    dump: dict[str, Any] = field(default_factory=dict)

    @property
    def refused(self) -> bool:
        return self.exit_code == FATAL_EXIT


class Runner(Protocol):
    """Runs one pass; :func:`run_beets` or a test's fake."""

    def __call__(
        self,
        p: BeetsPass,
        beets_python: Path,
        cache_port: int,
        *,
        abort: Callable[[], bool],
        timeout: float,
        any_version: bool,
    ) -> BeetsResult: ...


def parse_probe_log(path: Path) -> list[dict[str, Any]]:
    """The probe plugin's JSON lines; a torn last line is dropped."""
    if not path.exists():
        return []
    out: list[dict[str, Any]] = []
    for line in path.read_text(encoding="utf-8").splitlines():
        try:
            out.append(json.loads(line))
        except json.JSONDecodeError:
            continue
    return out


def run_beets(
    p: BeetsPass,
    beets_python: Path,
    cache_port: int,
    *,
    abort: Callable[[], bool] = lambda: False,
    timeout: float = 2 * 3600,
    any_version: bool = False,
    port_guard: bool = True,
) -> BeetsResult:
    """Run ``beet import`` for *p* in the guarded child; never raises on the
    child's failures, which are data in the result.

    *port_guard* False is the negative control only: layer 1 (no
    non-loopback, no DNS) stays on, and the child must refuse itself
    (exit 70) because its self-test reaches the parent's probe.
    """
    if cache_port == urlsplit(_DEAD_PROXY).port:
        # Allowing the dead proxy's port would let every proxied request
        # through to a plain refusal, and the self-test would (rightly) fail.
        raise ValueError(f"cache port {cache_port} is the dead proxy's port")
    env = beets_env(p)
    with ProbeListener() as probe:
        child_cfg = {
            "netguard": str(NETGUARD),
            "cache_port": cache_port,
            "probe_port": probe.port,
            "in_dir": str(p.in_dir),
            "db": str(p.db),
            "out": str(p.out),
            "markers": str(p.markers),
            "version": BEETS_VERSION,
            "any_version": any_version,
            "port_guard": port_guard,
        }
        cfg_path = p.root / "child-config.json"
        cfg_path.write_text(json.dumps(child_cfg, indent=1), encoding="utf-8")
        # -I: no PYTHONPATH, no user site, no script dir on sys.path;
        # -u because -I also ignores PYTHONUNBUFFERED.
        tree = ProcessTree(
            [str(beets_python), "-I", "-u", str(BEETS_CHILD), str(cfg_path)],
            cwd=p.root,
            env=env,
            log_path=p.log_path,
        )
        result = BeetsResult(exit_code=None)
        with tree:
            deadline = time.monotonic() + timeout
            while tree.poll() is None:
                if abort():
                    result.killed_for_abort = True
                    break
                if time.monotonic() > deadline:
                    result.timed_out = True
                    break
                time.sleep(0.2)
            pid = tree.pid
            result.exit_code = tree.poll()
        result.probe_connections = probe.connections
    result.marker_ok = (p.markers / f"beets-loaded.{pid}").exists()
    result.log = p.log_path.read_text(encoding="utf-8", errors="replace")
    result.records = parse_probe_log(p.probe_log)
    dump = p.out / "beets-db.json"
    if dump.exists():
        result.dump = json.loads(dump.read_text(encoding="utf-8"))
    return result


# ---------------------------------------------------------------- passes


def prepare_control_inputs(
    p: BeetsPass, src: Path, originals: Mapping[str, Sequence[TrackTags]]
) -> list[ControlSpec]:
    """Rebuild the controls as silent MP3s into ``in/``, stamped as Kamp's.

    Same builder, same file names, so the same harness ids
    (*originals* maps each control key to its tracks, ``rel_path`` and
    ``harness_id`` set): the beets copy differs from Kamp's only in
    carrying real MPEG frames.
    """
    from .control_albums import build_controls

    specs = build_controls(src, audio=write_silent_mp3)
    for spec in specs:
        ids = {t.rel_path: t.harness_id for t in originals.get(spec.key, [])}
        for path in audio_files(src / spec.key):
            rel = path.relative_to(src / spec.key).as_posix()
            dest = p.in_dir / spec.key / rel
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(path, dest)
            if rel in ids:
                write_stamp(dest, ids[rel])
    return specs


def prepare_real_inputs(p: BeetsPass, watch: Path, keys: Sequence[str]) -> None:
    """Copy the stamped working copies before the Kamp child moves them."""
    for key in keys:
        if (watch / key).is_dir():
            shutil.copytree(watch / key, p.in_dir / key)


@dataclass
class PassOutcome:
    beets_pass: BeetsPass
    result: BeetsResult
    #: What this pass asked the cache server, in order.
    requests: list[CacheRequest]
    #: User-Agents the pass's upstream saw (the controls' own stand-in).
    upstream_user_agents: list[str] | None = None
    mutant: str = ""


def run_pass(
    p: BeetsPass,
    server: CacheServer,
    runner: Runner,
    beets_python: Path,
    *,
    mutant: str = "",
    any_version: bool = False,
    abort: Callable[[], bool] = lambda: False,
    timeout: float = 2 * 3600,
) -> PassOutcome:
    """One pass through *server*; stops on *abort* or too many upstream failures.

    An upstream failure no longer stops the pass: live MusicBrainz lets the
    odd 503 through every back-off, and stopping on it left beets at 26 of
    132 albums. The album it hit is marked ``upstream failed`` afterwards
    (:func:`upstream_failed_keys`) and kept out of the comparison. More than
    :data:`MAX_PASS_FAILURES` failed lookups means MusicBrainz is shedding
    load, and the pass stops.
    """
    p.create()
    write_config(p, beets_config(p, server.port, mutant=mutant))
    failures = server.cache.stats.upstream_failures
    mark = len(server.requests)

    def stop() -> bool:
        return (
            abort()
            or server.cache.aborted.is_set()
            or server.cache.stats.upstream_failures - failures > MAX_PASS_FAILURES
        )

    result = runner(
        p,
        beets_python,
        server.port,
        abort=stop,
        timeout=timeout,
        any_version=any_version,
    )
    return PassOutcome(p, result, server.requests_since(mark), mutant=mutant)


def run_control_pass(
    p: BeetsPass,
    runner: Runner,
    beets_python: Path,
    *,
    cache_dir: Path,
    mutant: str = "",
    any_version: bool = False,
    timeout: float = 3600,
) -> PassOutcome:
    """The controls' pass, behind their own stand-in and scratch cache."""
    with (
        StandInMusicBrainz(control_catalogue()) as upstream,
        MusicBrainzCache(
            cache_dir,
            upstream=upstream.url,
            user_agent=CONTROL_USER_AGENT,
            min_interval=0.0,
        ) as cache,
        CacheServer(cache) as server,
    ):
        outcome = run_pass(
            p,
            server,
            runner,
            beets_python,
            mutant=mutant,
            any_version=any_version,
            timeout=timeout,
        )
        outcome.upstream_user_agents = list(upstream.user_agents)
    return outcome


def records_by_key(
    records: Sequence[Mapping[str, Any]], in_dir: Path
) -> dict[str, list[dict[str, Any]]]:
    """Probe ``choice`` records per album key (the first folder under in/).

    One album can become more than one beets task (beets splits a folder
    it can't group), so each key maps to a list.
    """
    out: dict[str, list[dict[str, Any]]] = {}
    root = Path(in_dir)
    for rec in records:
        if rec.get("event") != "choice":
            continue
        for raw in rec.get("task_paths", []):
            try:
                key = Path(raw).relative_to(root).parts[0]
            except (ValueError, IndexError):
                continue
            out.setdefault(key, []).append(dict(rec))
            break
    return out


def upstream_failed_keys(
    records: Sequence[Mapping[str, Any]],
    requests: Sequence[CacheRequest],
    in_dir: Path,
) -> list[str]:
    """Album keys whose lookups included a 5xx.

    beets runs unthreaded, so an album's requests fall after the previous
    album's ``choice`` record and at or before its own. beets logs a failed
    search and carries on with fewer candidates, so that album's decision
    is not beets' real one. A failure after the last record belongs to an
    album that never got one: it is already ``not imported``.
    """
    timed = []
    for rec in records:
        key = next(iter(records_by_key([rec], in_dir)), None)
        if key is not None and isinstance(rec.get("t"), (int, float)):
            timed.append((float(rec["t"]), key))
    timed.sort()
    failed: set[str] = set()
    for req in requests:
        if req.status < 500:
            continue
        owner = next((key for t, key in timed if req.at <= t), None)
        if owner is not None:
            failed.add(owner)
    return sorted(failed)


def outcome_of(records: Sequence[Mapping[str, Any]]) -> str:
    """``applied (strong)``, ``as-is (medium)``, ``skipped (none)``... or
    ``not imported`` when the probe never saw the album."""
    if not records:
        return "not imported"
    names = {"APPLY": "applied", "ASIS": "as-is", "SKIP": "skipped"}
    parts = []
    for rec in records:
        choice = str(rec.get("choice") or "none")
        parts.append(f"{names.get(choice, choice.lower())} ({rec.get('rec')})")
    return " + ".join(sorted(set(parts)))


def read_state(
    p: BeetsPass,
    id_owner: Mapping[str, str],
    reader: Callable[..., TrackTags] = read_tags,
) -> dict[str, dict[str, TrackTags]]:
    """beets' result per album key, mapped back by stamp.

    The library first; a file beets did not import (skipped) is read from
    ``in/``, untouched, as Kamp's quarantine is read from the watch folder.
    A harness id found in neither is lost (a broken reader or mapping).
    """
    state: dict[str, dict[str, TrackTags]] = {}
    for root in (p.library, p.in_dir):
        for path in audio_files(root):
            t = reader(path, path.relative_to(root).as_posix())
            owner = id_owner.get(t.harness_id)
            if owner is not None:
                state.setdefault(owner, {}).setdefault(t.harness_id, t)
    return state


def _detail(
    records: Sequence[Mapping[str, Any]], ref: Sequence[TrackTags]
) -> dict[str, Any]:
    rec: Mapping[str, Any] = records[-1] if records else {}
    ref_ids = sorted({t.release_mbid for t in ref if t.release_mbid})
    return {
        "rec": rec.get("rec"),
        "choice": rec.get("choice"),
        "distance": rec.get("distance"),
        "chosen": rec.get("chosen"),
        "candidates": rec.get("candidates", []),
        "reference_mbid": ref_ids[0] if len(ref_ids) == 1 else "",
        "tasks": len(records),
    }


def attach_beets(
    results: Sequence[AlbumResult],
    state: Mapping[str, Mapping[str, TrackTags]],
    by_key: Mapping[str, Sequence[Mapping[str, Any]]],
    *,
    failed: Collection[str] = (),
) -> None:
    """Add the ``beets`` state, its diff rows and outcome to each result.

    An album in *failed* gets the outcome ``upstream failed``; the report
    lists it and keeps it out of every beets count.
    """
    for r in results:
        found = state.get(r.key, {})
        r.states["beets"] = [
            replace(found[t.harness_id], rel_path=t.rel_path)
            for t in r.states["original"]
            if t.harness_id in found
        ]
        r.beets_lost = sorted(
            t.rel_path for t in r.states["original"] if t.harness_id not in found
        )
        # The classes still say "kamp_differs" for beets rows: the subject
        # is just named in the call (kamp_core.tag_compare stays as it is).
        r.beets_rows = diff_album(r.key, r.states, r.reference, subject="beets")
        records = by_key.get(r.key, [])
        r.beets_outcome = UPSTREAM_FAILED if r.key in failed else outcome_of(records)
        r.beets_detail = _detail(records, r.states.get("reference", []))


def control_check(spec: ControlSpec, r: AlbumResult) -> tuple[bool, str]:
    """A control after beets: exactly ``BEETS_FIELDS``, nothing lost, applied.

    The damage must also show in the original files, as for Kamp, so a
    beets that changed nothing fails every damaged control.
    """
    original = differing_fields(
        diff_album(r.key, r.states, r.reference, subject="original")
    )
    got = differing_fields(r.beets_rows)
    want = BEETS_FIELDS[spec.variant]
    ok = (
        original == set(spec.original_fields)
        and got == set(want)
        and not r.beets_lost
        and r.beets_outcome.startswith("applied")
    )
    return ok, (
        f"beets control {spec.variant}: after beets {sorted(got)} (expected"
        f" {sorted(want)}), outcome {r.beets_outcome!r}, lost={len(r.beets_lost)}"
    )


def pass_checks(outcome: PassOutcome, keys: Sequence[str]) -> list[tuple[bool, str]]:
    """The zero-upstream and completeness checks every pass must pass."""
    name = f"beets {outcome.beets_pass.name}"
    res = outcome.result
    reqs = outcome.requests
    checks = [
        (res.marker_ok, f"{name}: child ran under its own network guard"),
        (not res.refused, f"{name}: child passed its network self-test"),
        (res.probe_connections == 0, f"{name}: no connection reached the probe"),
        (
            not res.killed_for_abort,
            f"{name}: not stopped by a cache miss or more than"
            f" {MAX_PASS_FAILURES} upstream failures",
        ),
        (not res.timed_out, f"{name}: finished before its deadline"),
        (
            res.exit_code == 0,
            f"{name}: child exited 0 (got {res.exit_code})"
            + (f"\n{res.log[-1500:]}" if res.exit_code else ""),
        ),
        (
            bool(reqs),
            f"{name}: beets made {len(reqs)} MusicBrainz request(s)"
            + ("" if reqs else ": beets made no MusicBrainz request"),
        ),
        (
            all(r.fmt == "json" for r in reqs),
            f"{name}: every request asked for fmt=json",
        ),
        (
            all(r.path.startswith("/ws/2/") for r in reqs),
            f"{name}: every request was a /ws/2 path",
        ),
    ]
    if outcome.upstream_user_agents is not None:
        uas = set(outcome.upstream_user_agents)
        checks.append(
            (
                uas <= {CONTROL_USER_AGENT} and not any("beets/" in u for u in uas),
                f"{name}: upstream saw only the cache's identity {sorted(uas)}",
            )
        )
    seen = records_by_key(res.records, outcome.beets_pass.in_dir)
    missing = [k for k in keys if k not in seen]
    checks.append(
        (
            not missing,
            f"{name}: a probe record for every album"
            f" ({len(keys) - len(missing)}/{len(keys)}) {missing[:5]}",
        )
    )
    return checks


def beets_summary(results: Sequence[AlbumResult]) -> dict[str, Any]:
    """Outcome counts for run.json (the report has the full table)."""
    real = [r for r in results if not r.control]
    return {
        "outcomes": dict(sorted(Counter(r.beets_outcome for r in real).items())),
        "files_lost": sum(len(r.beets_lost) for r in real),
    }
