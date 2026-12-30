"""The Kamp side of an evidence run: one guarded child (KAMP-839).

Started by ``kamp_side.run_child(script=EVIDENCE_CHILD)`` like ``child.py``,
and reuses its guard, MusicBrainz setup, Config and per-item pipeline call
(``child.start_guarded`` and friends), so there is one copy of each.

For every item it runs the real ``pipeline_impl.run`` with spies on the
product's own seams, so nothing is re-implemented and the queries are
exactly the pipeline's:

- ``pipeline_impl.read_album_tags`` / ``assess_album``: the tracks as
  dropped (before the local repair) and the normaliser's assessment;
- ``tagger.choose_release`` and ``tagger.rank_by_mbid`` (KAMP-862's
  all-tagged lookup): whether a lookup happened at all, its
  ``ReleaseChoice`` (with KAMP-76's ranking) or its exception;
- ``album_evidence.build_album_evidence`` / ``decide`` (KAMP-862): the
  product's own evidence and decision, when the tree under test decides
  in the pipeline;
- ``tagger.rank_releases``: the hydrated candidate dicts, so the best
  release's own values reach the evidence;
- ``tagger._mb_call``: every HTTP status a MusicBrainz call failed with,
  retried or not (an offline cache miss answers 400);
- ``musicbrainz.match_release_tracks``: the product matcher's pairing of
  files to release tracks.

It records the product's decision when the pipeline made one (KAMP-862),
and otherwise (a tree that never calls ``decide``) builds the evidence and
the decision itself with the tree under test's ``kamp_core.album_evidence``.
The parent decides what is "not measured"; the child only records.

``time.sleep`` is a no-op in this process only: ``_mb_call`` backs off
1 + 2 + 4 s on every failed call, and an offline run's misses would
otherwise cost seven seconds each.
"""

from __future__ import annotations

import importlib
import inspect
import json
import logging
import sys
import time
import traceback
from dataclasses import asdict
from pathlib import Path
from typing import Any, Callable

# child.py sits beside this script (run by path, so its folder is on
# sys.path): one copy of the guards, the setup and the per-item run.
_child: Any = importlib.import_module("child")


def _codes(exc: BaseException) -> list[int]:
    """HTTP statuses anywhere in *exc*'s chain (musicbrainzngs keeps the
    urllib error as ``.cause``)."""
    out: list[int] = []
    seen: set[int] = set()
    stack: list[Any] = [exc]
    while stack:
        e = stack.pop()
        if e is None or id(e) in seen:
            continue
        seen.add(id(e))
        code = getattr(e, "code", None)
        if isinstance(code, int):
            out.append(code)
        stack += [getattr(e, "cause", None), e.__cause__, e.__context__]
    return out


class Spies:
    """Wraps the product's seams once; :meth:`reset` before each item."""

    def __init__(self) -> None:
        # Any: these are re-bound below, which is the point of a spy.
        pipeline_impl: Any = importlib.import_module("kamp_daemon.pipeline_impl")
        tagger: Any = importlib.import_module("kamp_daemon.tagger")
        mb_ext: Any = importlib.import_module("kamp_daemon.ext.builtin.musicbrainz")

        self.reset()
        spy = self

        read_album_tags = pipeline_impl.read_album_tags

        def read_spy(directory: Path, files: list[Path]) -> Any:
            tracks = read_album_tags(directory, files)
            if spy.tracks is None:
                spy.directory, spy.files, spy.tracks = directory, list(files), tracks
            return tracks

        # KAMP-862 trees assess inside build_album_evidence, not here.
        assess_album = getattr(pipeline_impl, "assess_album", None)

        def assess_spy(tracks: Any, **kw: Any) -> Any:
            assert assess_album is not None
            result = assess_album(tracks, **kw)
            if spy.normalization is None:
                spy.normalization = result
            return result

        def lookup_spy(fn: Callable[..., Any]) -> Callable[..., Any]:
            def spied(*args: Any, **kwargs: Any) -> Any:
                spy.lookup_called = True
                try:
                    spy.choice = fn(*args, **kwargs)
                except Exception as exc:
                    spy.lookup_error = f"{type(exc).__name__}: {exc}"[:500]
                    spy.codes += _codes(exc)
                    raise
                return spy.choice

            return spied

        choose_spy = lookup_spy(tagger.choose_release)
        rank_by_mbid = getattr(tagger, "rank_by_mbid", None)
        # The direct calls (run_direct) use the unspied function.
        self.rank_by_mbid = rank_by_mbid

        ae: Any = importlib.import_module("kamp_core.album_evidence")
        build = ae.build_album_evidence
        decide = ae.decide

        def build_spy(*args: Any, **kwargs: Any) -> Any:
            spy.last_evidence = build(*args, **kwargs)
            return spy.last_evidence

        def decide_spy(evidence: Any) -> Any:
            decision = decide(evidence)
            spy.product = (evidence, decision)
            return decision

        rank_releases = tagger.rank_releases

        def rank_spy(observed: Any, candidates: Any, **kw: Any) -> Any:
            spy.candidates = list(candidates)
            return rank_releases(observed, candidates, **kw)

        mb_call = tagger._mb_call

        # This spy wraps *fn* in a closure, which works only because harness
        # children keep the in-process transport: the broker client sends only
        # real musicbrainzngs functions (KAMP-861). A spy on the broker path
        # must wrap tagger.get_mb_transport() instead.
        def mb_call_spy(fn: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
            def attempt(*a: Any, **k: Any) -> Any:
                # KAMP-861: every attempt, by function, so a control can pin
                # its exact lookup count.
                spy.mb_calls.append(getattr(fn, "__name__", "?"))
                try:
                    return fn(*a, **k)
                except Exception as exc:
                    spy.codes += _codes(exc)
                    raise

            return mb_call(attempt, *args, **kwargs)

        match = mb_ext.match_release_tracks

        def match_spy(*args: Any, **kwargs: Any) -> Any:
            spy.matches = match(*args, **kwargs)
            return spy.matches

        pipeline_impl.read_album_tags = read_spy
        if assess_album is not None:
            pipeline_impl.assess_album = assess_spy
        tagger.choose_release = choose_spy
        if rank_by_mbid is not None:
            tagger.rank_by_mbid = lookup_spy(rank_by_mbid)
        ae.build_album_evidence = build_spy
        ae.decide = decide_spy
        tagger.rank_releases = rank_spy
        tagger._mb_call = mb_call_spy
        mb_ext.match_release_tracks = match_spy

    def reset(self) -> None:
        self.directory: Path | None = None
        self.files: list[Path] = []
        self.tracks: Any = None
        self.normalization: Any = None
        self.lookup_called = False
        self.choice: Any = None
        self.lookup_error = ""
        self.candidates: list[dict[str, Any]] = []
        self.codes: list[int] = []
        self.mb_calls: list[str] = []
        self.matches: Any = None
        self.last_evidence: Any = None
        #: (evidence, decision) the product's own decide() made (KAMP-862).
        self.product: Any = None

    def _pairing(self) -> dict[str, tuple[int, int]] | None:
        if self.matches is None or self.directory is None:
            return None
        return {
            f.relative_to(self.directory).as_posix(): (int(m.disc), int(m.number))
            for f, m in zip(self.files, self.matches)
            if m is not None
        }

    def evidence(self, provenance: dict[str, Any] | None) -> dict[str, Any]:
        """The item's evidence record (JSON values only)."""
        record: dict[str, Any] = {
            "lookup_called": self.lookup_called,
            "lookup_error": self.lookup_error,
            "http_codes": sorted(set(self.codes)),
            "mb_calls": list(self.mb_calls),
            "assessed": self.tracks is not None
            and (self.normalization is not None or self.product is not None),
            # Whose decision this is: the pipeline's own (KAMP-862) or the
            # child's rebuild for a tree that never calls decide().
            "decided_by": (
                "product" if self.product is not None and not provenance else "child"
            ),
        }
        if not record["assessed"]:
            return record
        try:
            record.update(self._decide(provenance))
        except Exception as exc:  # noqa: BLE001 - recorded, run goes on
            record["build_error"] = "".join(traceback.format_exception(exc))[-1500:]
        return record

    def _decide(self, provenance: dict[str, Any] | None) -> dict[str, Any]:
        ae: Any = importlib.import_module("kamp_core.album_evidence")
        # A control's synthetic provenance (E12) never reaches the pipeline,
        # which has none for a watch-folder file: rebuild with it instead.
        if self.product is not None and not provenance:
            evidence, decision = self.product
            return self._record(ae, evidence, decision)
        ranking = getattr(self.choice, "ranking", None)
        release = None
        if ranking is not None:
            best = next(r for r in self.candidates if r.get("id") == ranking.best.mbid)
            release = ae.release_values(best)
        # The keywords the tree under test has (the parent runs this child
        # against other trees too): KAMP-874 retired ``unranked`` and added
        # ``source``, which is passed so a decide() that read it would show.
        params = inspect.signature(ae.build_album_evidence).parameters
        tree_kwargs: dict[str, Any] = {}
        if "unranked" in params:
            tree_kwargs["unranked"] = self.choice is not None and ranking is None
        if "source" in params and ranking is not None:
            tree_kwargs["source"] = getattr(self.choice, "source", "")
        evidence = ae.build_album_evidence(
            self.tracks,
            ranking,
            release=release,
            normalization=self.normalization,
            provenance=provenance,
            pairing=self._pairing(),
            **tree_kwargs,
        )
        decision = ae.decide(evidence)
        return self._record(ae, evidence, decision)

    def _record(self, ae: Any, evidence: Any, decision: Any) -> dict[str, Any]:
        m = evidence.match
        return {
            "decision": decision.to_json(),
            "tier": m.tier,
            "completeness": asdict(evidence.completeness),
            "match": {
                "best_mbid": m.best.mbid if m.best else "",
                # KAMP-874's fields (older trees have neither).
                "source": getattr(m, "source", ""),
                "lookup": getattr(m, "lookup", "none"),
                "score": m.best.score if m.best else None,
                "evidence": m.best.evidence if m.best else None,
                "margin": m.margin,
                "close_runner_up": m.close_runner_up,
                "candidates": m.candidates,
                "release_track_count": m.release_track_count,
                "files": m.files,
                "per_medium": m.per_medium,
                "missing_tracks": m.missing_tracks,
                "extra_files": m.extra_files,
                "missing_media": list(m.missing_media),
                "durations_agree": m.durations_agree,
                "confidence": ae.match_confidence(m) if m.tier == "ranked" else "",
            },
            "constants": {
                "HOLD_BELOW": ae.HOLD_BELOW,
                "CONFIDENT_AT": ae.CONFIDENT_AT,
                "DURATION_AGREE_MIN": ae.DURATION_AGREE_MIN,
            },
        }


class _Lines(logging.Handler):
    def __init__(self) -> None:
        super().__init__(logging.INFO)
        self.lines: list[str] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.lines.append(record.getMessage())


def run_direct(calls: list[dict[str, Any]], spies: Spies) -> dict[str, Any]:
    """KAMP-861's ``tagger.rank_by_mbid``, called directly on a control's
    files (unspied, so the call is the direct one, not a pipeline lookup).
    A tree without it says so."""
    tagger: Any = importlib.import_module("kamp_daemon.tagger")
    rank = spies.rank_by_mbid
    results: dict[str, Any] = {}
    for call in calls:
        if rank is None:
            results[call["name"]] = {"missing": True}
            continue
        mb_ext: Any = importlib.import_module("kamp_daemon.ext.builtin.musicbrainz")
        files = sorted(Path(call["files"]).glob("*.mp3"))
        tracks = [tagger.read_track_metadata_from_file(p) for p in files]
        spies.reset()
        lines = _Lines()
        log = logging.getLogger("kamp_daemon.tagger")
        log.addHandler(lines)
        record: dict[str, Any] = {}
        try:
            choice = rank(mb_ext.observed_tracks(tracks), call["mbids"])
            ranking = choice.ranking
            record.update(
                source=choice.source,
                candidates=len(ranking.ranked),
                best=ranking.best.mbid,
                evidence=round(ranking.best.evidence, 6),
            )
        except Exception as exc:  # noqa: BLE001 - the result being measured
            record.update(error_type=type(exc).__name__, error=str(exc)[:500])
            spies.codes += _codes(exc)
        finally:
            log.removeHandler(lines)
        record.update(
            mb_calls=list(spies.mb_calls),
            http_codes=sorted(set(spies.codes)),
            log=lines.lines,
        )
        results[call["name"]] = record
    return results


def on_disk(library: Path, files: list[Path]) -> list[dict[str, Any]]:
    """KAMP-866: the tags this item's files carry in the library after the
    run, read with the tree under test's own reader, so a control checks
    what was written and not only what was decided."""
    from kamp_core.tag_reader import read_track_tags

    out = []
    for path in files:
        tags = read_track_tags(path, path.relative_to(library).as_posix())
        out.append(
            {
                "title": tags.title,
                "artist": tags.artist,
                "album_artist": tags.album_artist,
                "track_number": tags.track_number,
                "release_mbid": tags.release_mbid,
                "recording_mbid": tags.recording_mbid,
            }
        )
    return out


def main(config_path: str) -> int:
    cfg = json.loads(Path(config_path).read_text(encoding="utf-8"))
    _child.start_guarded(cfg)
    _child.point_musicbrainz(cfg)
    time.sleep = lambda _seconds: None  # this process only; see the docstring

    watch, library, out = Path(cfg["watch"]), Path(cfg["library"]), Path(cfg["out"])
    out.mkdir(parents=True, exist_ok=True)
    config = _child.build_config(watch, library)
    spies = Spies()
    provenance: dict[str, Any] = cfg.get("provenance", {})

    logging.getLogger().setLevel(logging.INFO)
    with open(out / "outcomes.jsonl", "w", encoding="utf-8") as fh:
        for name in cfg["items"]:
            spies.reset()
            before = set(library.rglob("*.mp3"))
            record = _child.run_item(name, watch, config)
            record["evidence"] = spies.evidence(provenance.get(name))
            record["evidence"]["on_disk"] = on_disk(
                library, sorted(set(library.rglob("*.mp3")) - before)
            )
            fh.write(json.dumps(record, sort_keys=True) + "\n")
            fh.flush()
    if cfg.get("direct"):
        direct = run_direct(cfg["direct"], spies)
        (out / "direct.json").write_text(
            json.dumps(direct, sort_keys=True, indent=1), encoding="utf-8"
        )
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1]))
