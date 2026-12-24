"""KAMP-854: beets in the tag-compare harness, without beets.

CI never installs beets, so everything here runs against a fake runner
that stands in for the beets child: it reads the config the harness
built, asks the pass's cache server for the release (as JSON, with
beets' User-Agent, so the request log and zero-upstream checks are real),
and writes the release's tags the way an applied match would. The real
child is exercised only by the ``-m harness`` tests at the bottom, which
skip unless ``KAMP_BEETS_PYTHON`` names an installed beets venv.

Kept to unit and stage scope (no Kamp child) except one full run, because
these files also run on the Windows and sandbox-macos CI jobs.
"""

from __future__ import annotations

import ast
import json
import os
import sys
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import replace
from pathlib import Path
from typing import Any, Callable

import pytest

from kamp_core.album_tags import TrackTags
from kamp_core.release_match import reference_tags
from scripts.harness.isolation import REPO_ROOT, free_port
from scripts.harness.tagcompare import beets_side
from scripts.harness.tagcompare.beets_side import (
    CONTROL_USER_AGENT,
    BeetsPass,
    BeetsResult,
    attach_beets,
    beets_config,
    beets_env,
    beets_install_problems,
    control_check,
    outcome_of,
    parse_probe_log,
    pass_checks,
    prepare_control_inputs,
    read_state,
    records_by_key,
    run_control_pass,
)
from scripts.harness.tagcompare.control_albums import (
    BEETS_FIELDS,
    BEETS_REASONS,
    CONTROLS,
    build_controls,
    control_catalogue,
)
from scripts.harness.tagcompare.guard import ProductionPaths
from scripts.harness.tagcompare.reader import (
    audio_files,
    read_tags,
    write_mp3_tags,
    write_silent_mp3,
)
from scripts.harness.tagcompare.reference import CatalogueSource, reference_for
from scripts.harness.tagcompare.report import (
    BEETS_FILES,
    DETERMINISTIC_FILES,
    AlbumResult,
    compare_reports,
    write_report,
)
from scripts.harness.tagcompare.stamp import write_stamp
from scripts.harness.tagcompare.standin import Catalogue

BEETS_UA = "beets/2.15.0 https://beets.io/"


# ---------------------------------------------------------------- the fake


def make_fake_beets(catalogue: Catalogue) -> beets_side.Runner:
    """A beets stand-in: one lookup or search per album folder, then apply
    the release (strong) or copy as-is, and a probe record either way."""
    source = CatalogueSource(catalogue)

    def fake(
        p: BeetsPass,
        beets_python: Path,
        cache_port: int,
        *,
        abort: Callable[[], bool],
        timeout: float,
        any_version: bool,
    ) -> BeetsResult:
        cfg = json.loads(p.config_path.read_text(encoding="utf-8"))
        uses_mb = "musicbrainz" in cfg["plugins"]
        assert cfg["musicbrainz"]["host"] == f"127.0.0.1:{cache_port}"
        for album in sorted(d for d in p.in_dir.iterdir() if d.is_dir()):
            files = audio_files(album)
            tracks = [read_tags(f, f.relative_to(album).as_posix()) for f in files]
            release = None
            if uses_mb:
                mbids = {t.release_mbid for t in tracks if t.release_mbid}
                if len(mbids) == 1:
                    path = f"/ws/2/release/{mbids.pop()}?inc=media&fmt=json"
                else:
                    title = next((t.album for t in tracks if t.album), "")
                    q = urllib.parse.quote(f"release:({title.lower()})")
                    path = f"/ws/2/release?query={q}&limit=5&fmt=json"
                req = urllib.request.Request(
                    f"http://127.0.0.1:{cache_port}{path}",
                    headers={"User-Agent": BEETS_UA},
                )
                try:
                    data = json.loads(urllib.request.urlopen(req, timeout=10).read())
                except urllib.error.HTTPError:
                    data = {}
                hits = data.get("releases", [data] if "id" in data else [])
                if hits:
                    release = source.lookup(hits[0]["id"])
            choice, rec = ("APPLY", "strong") if release else ("ASIS", "none")
            tags = reference_tags(tracks, release) if release else tracks
            for f, t, tag in zip(files, tracks, tags):
                dest = p.library / album.name / f.relative_to(album)
                dest.parent.mkdir(parents=True, exist_ok=True)
                dest.write_bytes(f.read_bytes())
                if release:
                    write_mp3_tags(dest, tag)
                    write_stamp(dest, t.harness_id)
            record = {
                "event": "choice",
                "task_paths": [str(album)],
                "rec": rec,
                "choice": choice,
                "chosen": release["id"] if release else None,
                "distance": 0.0 if release else None,
                "candidates": [],
            }
            with open(p.probe_log, "a", encoding="utf-8") as fh:
                fh.write(json.dumps(record) + "\n")
        return BeetsResult(
            exit_code=0, marker_ok=True, records=parse_probe_log(p.probe_log)
        )

    return fake


# ---------------------------------------------------------------- config


def test_the_config_points_beets_at_the_cache_and_keeps_every_path_in_scratch(
    tmp_path: Path,
) -> None:
    p = BeetsPass("controls", tmp_path / "beets" / "controls")
    cfg = beets_config(p, 41234)
    json.dumps(cfg)  # written as JSON, which is YAML
    assert cfg["musicbrainz"]["host"] == "127.0.0.1:41234"
    assert cfg["musicbrainz"]["https"] is False
    assert cfg["plugins"] == ["musicbrainz", "kampprobe"]
    for key in ("directory", "library", "statefile"):
        assert Path(cfg[key]).is_relative_to(p.root)
    assert Path(cfg["import"]["log"]).is_relative_to(p.root)
    assert [Path(x) for x in cfg["pluginpath"]] == [p.plugin_dir]
    imp = cfg["import"]
    assert imp["copy"] and imp["write"] and imp["quiet"] and imp["autotag"]
    assert not (imp["move"] or imp["link"] or imp["hardlink"] or imp["reflink"])
    assert imp["quiet_fallback"] == "asis" and imp["duplicate_action"] == "keep"
    assert cfg["threaded"] is False and cfg["per_disc_numbering"] is True
    assert beets_config(p, 1, mutant="no-musicbrainz")["plugins"] == ["kampprobe"]
    with pytest.raises(ValueError):
        beets_config(p, 1, mutant="live-host")


def test_the_env_is_scratch_only_with_the_dead_proxy(tmp_path: Path) -> None:
    p = BeetsPass("real", tmp_path / "b")
    base = {
        "HOME": "/Users/someone",
        "PATH": "/usr/bin",
        "PYTHONPATH": "/x",
        "PYTHONHOME": "/y",
        "NETRC": "/Users/someone/.netrc",
        "ELECTRON_RUN_AS_NODE": "1",
        "KAMP_HARNESS": "1",
        "BEETSDIR": "/Users/someone/.config/beets",
        "https_proxy": "http://corp:3128",
        "PIP_INDEX_URL": "https://example.invalid/simple",
    }
    env = beets_env(p, base)
    for key in ("HOME", "BEETSDIR", "XDG_CONFIG_HOME", "TMPDIR"):
        assert Path(env[key]).is_relative_to(p.root), key
    for key in ("PYTHONPATH", "PYTHONHOME", "NETRC", "ELECTRON_RUN_AS_NODE"):
        assert key not in env
    assert "KAMP_HARNESS" not in env and "PIP_INDEX_URL" not in env
    assert env["https_proxy"] == env["HTTP_PROXY"] == "http://127.0.0.1:9"
    assert env["NO_PROXY"] == "127.0.0.1,localhost"
    assert env["PYTHONNOUSERSITE"] == "1" and env["PATH"] == "/usr/bin"
    assert Path(env["KAMP_BEETS_PROBE_LOG"]) == p.probe_log


def test_a_beets_venv_inside_the_repo_or_production_is_refused(
    tmp_path: Path,
) -> None:
    prod = ProductionPaths(tmp_path / "state", tmp_path / "Music", tmp_path / "In")
    inside = REPO_ROOT / ".beets-venv" / "bin" / "python"
    assert any("the repo" in x for x in beets_install_problems(inside, prod))
    in_lib = tmp_path / "Music" / "venv" / "bin" / "python"
    assert any("library" in x for x in beets_install_problems(in_lib, prod))
    outside = tmp_path / "cache" / "beets-2.15.0" / "venv" / "bin" / "python"
    assert beets_install_problems(outside, prod) == []
    # The default lives outside the repo, and the install is PyPI wheels only.
    assert beets_install_problems(beets_side.default_beets_python(), prod) == []
    assert "--only-binary=:all:" in beets_side.install_commands()


def test_no_module_ci_imports_loads_beets_at_module_level() -> None:
    # The probe plugin is the only file that may (it runs inside beets).
    here = REPO_ROOT / "scripts" / "harness"
    for path in sorted(here.rglob("*.py")):
        if path.name == "kampprobe.py":
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in tree.body:
            names: list[str] = []
            if isinstance(node, ast.Import):
                names = [a.name for a in node.names]
            elif isinstance(node, ast.ImportFrom) and node.module:
                names = [node.module]
            assert not any(n.split(".")[0] in ("beets", "beetsplug") for n in names), (
                path,
                names,
            )


def test_every_beets_control_expectation_has_a_reason() -> None:
    assert set(BEETS_FIELDS) == {s.variant for s in CONTROLS} == set(BEETS_REASONS)
    assert all(BEETS_REASONS.values())


# ---------------------------------------------------------------- probe log


def test_probe_records_map_to_album_keys_and_outcomes(tmp_path: Path) -> None:
    in_dir = tmp_path / "in"
    log = tmp_path / "probe.jsonl"
    lines = [
        {"event": "choice", "task_paths": [str(in_dir / "001 - A")], "rec": "strong", "choice": "APPLY"},  # fmt: skip
        {"event": "choice", "task_paths": [str(in_dir / "002 - B" / "Disc 1"), str(in_dir / "002 - B" / "Disc 2")], "rec": "medium", "choice": "ASIS"},  # fmt: skip
        {"event": "choice", "task_paths": ["/elsewhere/x"], "rec": "none", "choice": "SKIP"},  # fmt: skip
    ]
    log.write_text(
        "".join(json.dumps(x) + "\n" for x in lines) + '{"torn', encoding="utf-8"
    )
    records = parse_probe_log(log)
    assert len(records) == 3  # the torn last line is dropped
    by_key = records_by_key(records, in_dir)
    assert sorted(by_key) == ["001 - A", "002 - B"]
    assert outcome_of(by_key["001 - A"]) == "applied (strong)"
    assert outcome_of(by_key["002 - B"]) == "as-is (medium)"
    assert outcome_of([]) == "not imported"
    assert outcome_of([{"choice": "SKIP", "rec": "low"}]) == "skipped (low)"


# ---------------------------------------------------------------- upstream failures


def _req(at: float, status: int, path: str = "/ws/2/release?fmt=json") -> Any:
    from scripts.harness.tagcompare.mbcache import CacheRequest

    return CacheRequest(path, BEETS_UA, status=status, at=at)


def test_a_failed_request_marks_the_album_beets_was_on(tmp_path: Path) -> None:
    # beets is unthreaded: an album's lookups come after the previous
    # album's choice and before its own, so a 5xx in that window means
    # beets decided that album without part of its candidates.
    in_dir = tmp_path / "in"
    records = [
        {"event": "choice", "task_paths": [str(in_dir / "001 - A")], "t": 10.0},
        {"event": "choice", "task_paths": [str(in_dir / "002 - B")], "t": 20.0},
        {"event": "choice", "task_paths": [str(in_dir / "003 - C")], "t": 30.0},
    ]
    requests = [_req(5.0, 200), _req(15.0, 503), _req(16.0, 200), _req(25.0, 200)]
    failed = beets_side.upstream_failed_keys(records, requests, in_dir)
    assert failed == ["002 - B"]
    assert beets_side.upstream_failed_keys(records, requests[:1], in_dir) == []


def test_an_upstream_failed_album_is_counted_listed_and_kept_out_of_the_comparison(
    tmp_path: Path,
) -> None:
    from kamp_core.tag_compare import diff_album

    from scripts.harness.tagcompare.report import beets_section, summary_markdown

    originals, id_owner, refs, p = _control_setup(tmp_path)
    run_control_pass(
        p,
        make_fake_beets(control_catalogue()),
        tmp_path / "no-python",
        cache_dir=tmp_path / "control-cache",
    )
    results = []
    for k in sorted(originals):
        states = {
            "original": originals[k],
            "kamp_scan": [],
            "kamp": originals[k],
            "reference": refs[k].tracks,
        }
        r = AlbumResult(k, states, refs[k].info, "tagged")
        r.rows = diff_album(k, states, refs[k].info)
        results.append(r)
    failed_key, missing_key = results[0].key, results[1].key
    by_key = records_by_key(parse_probe_log(p.probe_log), p.in_dir)
    del by_key[missing_key]
    attach_beets(results, read_state(p, id_owner), by_key, failed=[failed_key])
    assert results[0].beets_outcome == "upstream failed"
    section = beets_section(results)
    assert section["compared"] == len(results) - 2
    assert section["excluded"] == {
        "not imported": [missing_key],
        "upstream failed": [failed_key],
    }
    # Kept out of every count, Kamp's included, so both columns cover the
    # same albums.
    assert sum(v["same"] + v["differ"] for v in section["kamp_vs_beets"].values()) == (
        sum(len(r.rows) for r in results[2:])
    )
    md = summary_markdown({**write_report(tmp_path / "r", results, 8, {}, beets=True)})
    assert f"upstream failed 1: {failed_key}" in md
    assert f"not imported 1: {missing_key}" in md


def test_a_pass_continues_past_an_upstream_failure_but_not_past_the_cap(
    tmp_path: Path,
) -> None:
    from scripts.harness.tagcompare.mbcache import CacheServer, MusicBrainzCache

    seen: list[bool] = []

    def runner(
        p: BeetsPass, py: Path, port: int, *, abort: Callable[[], bool], **_: Any
    ) -> BeetsResult:
        stats = server.cache.stats
        stats.upstream_failures += 1
        seen.append(abort())
        stats.upstream_failures += beets_side.MAX_PASS_FAILURES
        seen.append(abort())
        return BeetsResult(exit_code=0, marker_ok=True)

    with (
        MusicBrainzCache(tmp_path / "cache", offline=True) as cache,
        CacheServer(cache) as server,
    ):
        beets_side.run_pass(
            BeetsPass("real", tmp_path / "b"), server, runner, tmp_path / "py"
        )
    assert seen == [False, True]


# ---------------------------------------------------------------- controls


def _control_setup(
    tmp_path: Path,
) -> tuple[dict[str, list[TrackTags]], dict[str, str], dict[str, Any], BeetsPass]:
    """Controls as run.py prepares them, without the Kamp child."""
    src = tmp_path / "control-src"
    build_controls(src)
    originals: dict[str, list[TrackTags]] = {}
    id_owner: dict[str, str] = {}
    for spec in CONTROLS:
        prefix = spec.key.split(" - ", 1)[0]
        tracks = []
        for n, path in enumerate(audio_files(src / spec.key), start=1):
            hid = f"{prefix}-{n:03d}"
            rel = path.relative_to(src / spec.key).as_posix()
            tracks.append(read_tags(path, rel, hid))
            id_owner[hid] = spec.key
        originals[spec.key] = tracks
    source = CatalogueSource(control_catalogue())
    refs = {k: reference_for(t, source) for k, t in originals.items()}
    p = BeetsPass("controls", tmp_path / "beets" / "controls").create()
    prepare_control_inputs(p, tmp_path / "beets-control-src", originals)
    return originals, id_owner, refs, p


def _control_run(
    tmp_path: Path,
    *,
    mutant: str = "",
    reader: Callable[..., TrackTags] = read_tags,
    runner: beets_side.Runner | None = None,
    beets_python: Path | None = None,
) -> tuple[list[tuple[bool, str]], list[tuple[bool, str]]]:
    originals, id_owner, refs, p = _control_setup(tmp_path)
    outcome = run_control_pass(
        p,
        runner or make_fake_beets(control_catalogue()),
        beets_python or tmp_path / "no-python",
        cache_dir=tmp_path / "control-cache",
        mutant=mutant,
    )
    results = [
        AlbumResult(
            key=k,
            states={"original": originals[k], "reference": refs[k].tracks},
            reference=refs[k].info,
            outcome="",
            control=next(s.variant for s in CONTROLS if s.key == k),
        )
        for k in sorted(originals)
    ]
    attach_beets(
        results,
        read_state(p, id_owner, reader=reader),
        records_by_key(outcome.result.records, p.in_dir),
    )
    specs = {s.key: s for s in CONTROLS}
    return (
        pass_checks(outcome, sorted(originals)),
        [control_check(specs[r.key], r) for r in results],
    )


def test_the_beets_controls_are_real_mp3s_of_the_catalogue_lengths(
    tmp_path: Path,
) -> None:
    import mutagen.mp3

    build_controls(tmp_path / "c", audio=write_silent_mp3)
    lengths = []
    for path in audio_files(tmp_path / "c" / CONTROLS[0].key):
        lengths.append(round(mutagen.mp3.MP3(str(path)).info.length))
    assert lengths == [121, 122, 123, 124]


def test_a_control_pass_with_an_applying_beets_passes_every_check(
    tmp_path: Path,
) -> None:
    pass_results, controls = _control_run(tmp_path)
    assert [w for ok, w in pass_results if not ok] == []
    assert [w for ok, w in controls if not ok] == []
    assert any("8 MusicBrainz request" in w for _, w in pass_results)
    assert any(CONTROL_USER_AGENT in w for _, w in pass_results)


def test_positive_control_a_beets_without_musicbrainz_fails(tmp_path: Path) -> None:
    # --beets-config-mutant no-musicbrainz: the plugin is gone from the
    # config the harness writes, so nothing is looked up or applied.
    pass_results, controls = _control_run(tmp_path, mutant="no-musicbrainz")
    failed = [w for ok, w in pass_results if not ok]
    assert any("beets made no MusicBrainz request" in w for w in failed)
    # Every control fails: the damage survives, and nothing was applied.
    assert sum(not ok for ok, _ in controls) == len(CONTROLS)


def test_positive_control_a_stampless_reader_loses_every_control_file(
    tmp_path: Path,
) -> None:
    def stampless(path: Path, rel: str, hid: str = "") -> TrackTags:
        return replace(read_tags(path, rel, hid), harness_id=hid)

    _, controls = _control_run(tmp_path, reader=stampless)
    assert sum("lost=4" in w and not ok for ok, w in controls) == len(CONTROLS)


# ---------------------------------------------------------------- report


def test_beets_adds_report_files_and_leaves_kamps_untouched(tmp_path: Path) -> None:
    originals, id_owner, refs, p = _control_setup(tmp_path)
    run_control_pass(
        p,
        make_fake_beets(control_catalogue()),
        tmp_path / "no-python",
        cache_dir=tmp_path / "control-cache",
    )

    def results() -> list[AlbumResult]:
        # Controls stand in for real albums here: write_report only
        # reports real ones.
        out = []
        for k in sorted(originals):
            states = {
                "original": originals[k],
                "kamp_scan": [],
                "kamp": originals[k],
                "reference": refs[k].tracks,
            }
            r = AlbumResult(k, states, refs[k].info, "tagged")
            from kamp_core.tag_compare import diff_album

            r.rows = diff_album(k, states, refs[k].info)
            out.append(r)
        return out

    plain = results()
    write_report(tmp_path / "plain", plain, 8, {})
    with_beets = results()
    attach_beets(
        with_beets,
        read_state(p, id_owner),
        records_by_key(parse_probe_log(p.probe_log), p.in_dir),
    )
    summary = write_report(tmp_path / "beets", with_beets, 8, {}, beets=True)
    assert compare_reports(tmp_path / "plain", tmp_path / "beets") == [
        "summary.json",
        "summary.md",
    ]
    assert not any((tmp_path / "plain" / f).exists() for f in BEETS_FILES)
    assert all((tmp_path / "beets" / f).exists() for f in BEETS_FILES)
    # Without the beets section the summary is exactly Kamp's.
    plain_summary = json.loads((tmp_path / "plain" / "summary.json").read_text())
    assert {k: v for k, v in summary.items() if k != "beets"} == plain_summary
    for name in [f for f in DETERMINISTIC_FILES if f.endswith(".csv")]:
        assert (tmp_path / "plain" / name).read_bytes() == (
            tmp_path / "beets" / name
        ).read_bytes()
    assert summary["beets"]["outcomes"] == {"applied (strong)": 8}
    md = (tmp_path / "beets" / "summary.md").read_text(encoding="utf-8")
    assert md.startswith((tmp_path / "plain" / "summary.md").read_text())
    assert "## beets (KAMP-854)" in md
    header = (tmp_path / "beets" / "kamp_vs_beets.csv").read_text().splitlines()[0]
    assert header.startswith("album_key,field,kamp,beets,reference")


# ---------------------------------------------------------------- full run


@pytest.mark.skipif(
    sys.platform == "win32",
    reason="drives the real Kamp child; see test_harness_tagcompare_kamp_side",
)
def test_a_full_run_with_beets_reports_both_taggers(tmp_path: Path) -> None:
    from scripts.harness.tagcompare.run import RunOptions, run
    from scripts.harness.tagcompare.standin import StandInMusicBrainz

    src = tmp_path / "source" / "uploader-a" / "Clean Single Disc"
    titles = ["Opening Lines", "Second Thoughts", "Don't Look Back", "Closing Time"]
    for i, title in enumerate(titles, start=1):
        path = src / f"{i:02d} {title}.mp3"
        write_silent_mp3(path, 2000)
        write_mp3_tags(
            path,
            TrackTags(
                rel_path="",
                album="Clean Single Disc",
                album_artist="Synthetic Band",
                artist="Synthetic Band",
                title=title,
                track_number=i,
            ),
        )
    prod = ProductionPaths(tmp_path / "ps", tmp_path / "pl", tmp_path / "pw")
    catalogue = Catalogue.load()

    def full_run(up: StandInMusicBrainz, scratch: str, **kw: Any) -> int:
        return run(
            RunOptions(
                source=tmp_path / "source",
                scratch=tmp_path / scratch,
                cache=tmp_path / kw.pop("cache", "cache"),
                min_interval=0.0,
                production=prod,
                upstream=up.url,
                user_agent="kamp-tagcompare-test/0 ( harness-test )",
                beets_python=tmp_path / "venv" / "bin" / "python",
                beets_runner=make_fake_beets(catalogue.merged(control_catalogue())),
                **kw,
            )
        )

    with StandInMusicBrainz(catalogue) as up:
        code = full_run(up, "scratch")
        uas = set(up.user_agents)
        # --beets-online-only: on an empty cache, the reference's first
        # miss aborts the run offline, before Kamp or beets.
        mark = len(up.requests)
        empty = full_run(up, "scratch3", beets_online_only=True, cache="cache3")
        empty_paths = up.requests[mark:]
    info = json.loads((tmp_path / "scratch" / "report" / "run.json").read_text())
    assert code == 0, info["checks_failed"]
    assert not any("beets" in u for u in uas)  # beets' UA stayed on loopback
    assert set(info["beets"]["passes"]) == {"controls", "real"}
    assert info["beets"]["upstream_failed"] == []
    summary = json.loads((tmp_path / "scratch" / "report" / "summary.json").read_text())
    assert summary["beets"]["outcomes"] == {"applied (strong)": 1}
    assert summary["beets"]["compared"] == 1 and summary["beets"]["excluded"] == {}
    assert summary["beets"]["files_lost_after_beets"] == []
    assert len(summary["beets"]["controls"]) == len(CONTROLS)
    assert empty == 1 and empty_paths == []


# ------------------------------------------- the real child, minus beets

# The child's guard, self-test and marker run before it imports beets, so
# Kamp's own interpreter (stdlib + requests, like the beets venv) can run
# them for real. It then fails at `import beets`, which is the point: the
# guard is proven in CI without beets ever being installed.
_no_child_on_windows = pytest.mark.skipif(
    sys.platform == "win32",
    reason="child process runs are covered on macOS/Linux, as for Kamp's child",
)


@_no_child_on_windows
def test_the_beets_child_guards_itself_before_importing_beets(
    tmp_path: Path,
) -> None:
    p = BeetsPass("child", tmp_path / "c").create()
    # Not 9: that is the dead proxy, and allowing it would let the
    # self-test's TEST-NET probe "through" to a refusal that isn't ours
    # (the self-test then rightly fails).
    result = beets_side.run_beets(p, Path(sys.executable), free_port())
    assert result.marker_ok, result.log[-2000:]
    assert result.probe_connections == 0
    assert not result.refused
    assert result.exit_code not in (0, None)
    assert "No module named 'beets'" in result.log
    marker = next(p.markers.glob("beets-loaded.*"))
    assert json.loads(marker.read_text())["guards"] == ["network", "port", "requests"]


@_no_child_on_windows
def test_positive_control_the_beets_child_without_its_port_guard_refuses_itself(
    tmp_path: Path,
) -> None:
    # Layer 1 stays on, so the self-test reaches only the parent's loopback
    # probe (and TEST-NET via the dead proxy on 127.0.0.1:9), never a real
    # host. It must exit 70 before writing its marker.
    p = BeetsPass("guard-off", tmp_path / "g").create()
    result = beets_side.run_beets(
        p, Path(sys.executable), free_port(), port_guard=False
    )
    assert result.refused, result.log[-2000:]
    assert "network self-test failed" in result.log
    assert result.probe_connections > 0
    assert not result.marker_ok


# ---------------------------------------------------------------- e2e

_BEETS = os.environ.get("KAMP_BEETS_PYTHON", "")
needs_beets = pytest.mark.skipif(
    sys.platform == "win32" or not _BEETS or not Path(_BEETS).exists(),
    reason="needs the user's beets venv (KAMP_BEETS_PYTHON); never installed by"
    " the harness or CI",
)


@pytest.mark.harness
@needs_beets
def test_e2e_real_beets_passes_the_pass_checks_and_the_controls(
    tmp_path: Path,
) -> None:
    # The first run of this is where BEETS_FIELDS stop being hypotheses:
    # a failure here is fixed in control_albums with a written reason.
    pass_results, controls = _control_run(
        tmp_path, runner=beets_side.run_beets, beets_python=Path(_BEETS)
    )
    assert [w for ok, w in pass_results if not ok] == []
    assert [w for ok, w in controls if not ok] == []


@pytest.mark.harness
@needs_beets
def test_e2e_positive_control_real_beets_without_musicbrainz_fails(
    tmp_path: Path,
) -> None:
    pass_results, controls = _control_run(
        tmp_path,
        runner=beets_side.run_beets,
        beets_python=Path(_BEETS),
        mutant="no-musicbrainz",
    )
    failed = [w for ok, w in pass_results if not ok]
    assert any("beets made no MusicBrainz request" in w for w in failed)
    assert sum(not ok for ok, _ in controls) == len(CONTROLS)


@pytest.mark.harness
@needs_beets
def test_e2e_positive_control_files_beets_moved_need_the_stamp(
    tmp_path: Path,
) -> None:
    # beets rewrites every tag when it applies; only the stamp maps its
    # library back. A reader that can't see it must lose every file.
    def stampless(path: Path, rel: str, hid: str = "") -> TrackTags:
        return replace(read_tags(path, rel, hid), harness_id=hid)

    _, controls = _control_run(
        tmp_path,
        runner=beets_side.run_beets,
        beets_python=Path(_BEETS),
        reader=stampless,
    )
    assert sum("lost=4" in w and not ok for ok, w in controls) == len(CONTROLS)


@pytest.mark.harness
@needs_beets
def test_e2e_positive_control_the_child_in_the_beets_venv_without_its_port_guard(
    tmp_path: Path,
) -> None:
    p = BeetsPass("guard-off", tmp_path / "g").create()
    result = beets_side.run_beets(p, Path(_BEETS), free_port(), port_guard=False)
    assert result.refused, result.log[-2000:]
    assert "network self-test failed" in result.log
    assert result.probe_connections > 0 and not result.marker_ok
