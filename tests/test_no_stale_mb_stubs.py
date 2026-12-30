"""No test stubs a MusicBrainz lookup the pipeline no longer calls (KAMP-874).

The pipeline's MusicBrainz step calls ``KampMusicBrainzTagger.resolve``,
which calls ``tagger.choose_release``. A test that still stubs
``tag_release`` or ``tagger.lookup_release_from_tracks`` on that path stubs
nothing: the real lookup runs (saved only by the offline guards), and an
``assert_not_called()`` on the stale stub passes vacuously. Stub through
``tests/mb_stubs.py`` instead.

The Bandcamp path (``_tag_known_bandcamp``, KAMP-523) still calls
``tag_release``, so its tests may stub it, and only they, by name below.
"""

from __future__ import annotations

import ast
from pathlib import Path

TESTS = Path(__file__).parent

#: (file, enclosing function) of every allowed ``tag_release`` stub: each
#: drives a KAMP-523 Bandcamp import, which calls ``tag_release``.
BANDCAMP_STUBS = frozenset(
    {
        (
            "test_pipeline.py",
            "test_writes_known_metadata_and_provenance_without_musicbrainz",
        ),
        ("test_pipeline.py", "test_writes_cached_bandcamp_genres_to_files"),
        ("test_pipeline.py", "test_disabled_bandcamp_genres_not_written_to_files"),
        (
            "test_pipeline.py",
            "test_records_mbid_and_keeps_bandcamp_names_without_overrides",
        ),
        ("test_pipeline.py", "test_nameless_single_gets_album_name_and_provenance"),
        ("test_pipeline.py", "_ingest"),
        (
            "test_tag_provenance_pipeline.py",
            "test_a_bandcamp_download_records_its_mbid_and_the_users_title",
        ),
        (
            "test_per_track_artist.py",
            "test_a_bandcamp_download_keeps_its_artists_byte_for_byte",
        ),
        (
            "test_same_song_user_fields.py",
            "test_a_bandcamp_download_over_a_plain_rip_behaves_as_before",
        ),
        ("test_pipeline_evidence.py", "test_a_bandcamp_download_is_not_decided"),
    }
)

_STALE_TARGETS = (
    "kamp_daemon.tagger.lookup_release_from_tracks",
    ".tag_release",
)


def _stale(node: ast.AST) -> str | None:
    """Why *node* is a stale stub of the lookup, or None."""
    if isinstance(node, ast.Call):
        func = node.func
        name = func.attr if isinstance(func, ast.Attribute) else getattr(func, "id", "")
        args = node.args
        if (
            name == "object"
            and len(args) >= 2
            and isinstance(args[1], ast.Constant)
            and args[1].value == "tag_release"
        ):
            return 'patch.object(..., "tag_release")'
        if name == "patch" and args and isinstance(args[0], ast.Constant):
            target = str(args[0].value)
            if target == _STALE_TARGETS[0] or target.endswith(_STALE_TARGETS[1]):
                return f"patch({target!r})"
    if isinstance(node, (ast.Assign, ast.AugAssign, ast.AnnAssign)):
        targets = node.targets if isinstance(node, ast.Assign) else [node.target]
        for t in targets:
            if (
                isinstance(t, ast.Attribute)
                and t.attr in ("return_value", "side_effect")
                and isinstance(t.value, ast.Attribute)
                and t.value.attr == "tag_release"
            ):
                return f".tag_release.{t.attr} assignment"
    return None


def stale_stubs(path: Path) -> list[tuple[str, str, int, str]]:
    """(file, enclosing function, line, why) for every stale stub in *path*."""
    tree = ast.parse(path.read_text(encoding="utf-8"))
    found: list[tuple[str, str, int, str]] = []

    def walk(node: ast.AST, func: str) -> None:
        for child in ast.iter_child_nodes(node):
            inner = (
                child.name
                if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef))
                else func
            )
            why = _stale(child)
            if why is not None:
                found.append((path.name, func, getattr(child, "lineno", 0), why))
            walk(child, inner)

    walk(tree, "")
    return found


def _scanned() -> list[Path]:
    return sorted(
        p
        for p in TESTS.glob("*.py")
        if p.name not in ("mb_stubs.py", Path(__file__).name)
    )


def test_no_test_stubs_a_lookup_the_pipeline_no_longer_calls() -> None:
    hits = [h for p in _scanned() for h in stale_stubs(p)]
    stale = [h for h in hits if (h[0], h[1]) not in BANDCAMP_STUBS]
    assert not stale, "stub through tests/mb_stubs.py instead:\n" + "\n".join(
        f"{f}:{line} in {fn or '<module>'}: {why}" for f, fn, line, why in stale
    )


def test_every_allowed_bandcamp_stub_still_exists() -> None:
    # An entry whose stub is gone would quietly allow a new stale one later.
    found = {(f, fn) for p in _scanned() for f, fn, _, _ in stale_stubs(p)}
    assert BANDCAMP_STUBS <= found, sorted(BANDCAMP_STUBS - found)


def test_the_scan_sees_every_shape(tmp_path: Path) -> None:
    # Positive control: each stale shape, and the vacuous assert_not_called
    # form, is reported with its enclosing test.
    sample = tmp_path / "test_sample.py"
    sample.write_text(
        "def test_a():\n"
        '    with patch.object(KampMusicBrainzTagger, "tag_release") as mb:\n'
        "        mb.assert_not_called()\n"
        "def test_b():\n"
        "    m.return_value.tag_release.side_effect = Exception('x')\n"
        "    m.return_value.tag_release.return_value = []\n"
        "def test_c():\n"
        '    patch("kamp_daemon.tagger.lookup_release_from_tracks", return_value=r)\n'
        "def test_d():\n"
        '    patch("kamp_daemon.ext.builtin.musicbrainz.KampMusicBrainzTagger.tag_release")\n'
        "def test_fine():\n"
        '    patch.object(KampMusicBrainzTagger, "resolve")\n'
        "    KampMusicBrainzTagger(ctx).tag_release(tracks)\n",
        encoding="utf-8",
    )
    hits = stale_stubs(sample)
    assert [(fn, line) for _, fn, line, _ in hits] == [
        ("test_a", 2),
        ("test_b", 5),
        ("test_b", 6),
        ("test_c", 8),
        ("test_d", 10),
    ]
