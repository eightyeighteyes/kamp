"""KAMP-854: the stdlib-only network guard a child loads by path under ``-I``.

The beets child runs in a venv with no Kamp, no keyring and no
``sitecustomize`` behind it, so ``scripts/harness/netguard.py`` is its only
guard. Each test loads the module the way that child does (by file path,
``python -I``) in a fresh interpreter, because the guard patches the socket
module for the whole process. External probes aim at TEST-NET literals
(RFC 5737), never at a real host, so a guard bug costs nothing.
"""

from __future__ import annotations

import os
import subprocess
import sys
import textwrap

from scripts.harness.isolation import REPO_ROOT
from scripts.harness.tagcompare.standin import ProbeListener

NETGUARD = REPO_ROOT / "scripts" / "harness" / "netguard.py"

_LOAD = f"""
import importlib.util, socket, sys
spec = importlib.util.spec_from_file_location("netguard", {str(NETGUARD)!r})
ng = importlib.util.module_from_spec(spec)
sys.modules["netguard"] = ng
spec.loader.exec_module(ng)
"""


def _run(code: str, *, proxy: bool = True) -> subprocess.CompletedProcess[str]:
    env = {k: v for k, v in os.environ.items() if "proxy" not in k.lower()}
    if proxy:
        # The dead proxy every harness child gets (isolation._DEAD_PROXY).
        env.update(
            http_proxy="http://127.0.0.1:9",
            https_proxy="http://127.0.0.1:9",
            HTTP_PROXY="http://127.0.0.1:9",
            HTTPS_PROXY="http://127.0.0.1:9",
            no_proxy="127.0.0.1,localhost",
            NO_PROXY="127.0.0.1,localhost",
        )
    return subprocess.run(
        [sys.executable, "-I", "-c", _LOAD + textwrap.dedent(code)],
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
    )


def test_the_module_imports_only_the_standard_library() -> None:
    # Loaded under -I in a venv that has no Kamp: a kamp or keyring import
    # would fail there, silently unguarded if it were sitecustomize.
    result = _run(
        "banned = ('kamp_core', 'kamp_daemon', 'keyring', 'requests')\n"
        "print(sorted(m for m in sys.modules if m.split('.')[0] in banned))"
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "[]"


def test_layer_one_blocks_non_loopback_connects_and_dns() -> None:
    result = _run("""
        ng.install_network_guard()
        s = socket.socket(); s.settimeout(0.5)
        try:
            s.connect(("192.0.2.1", 80))
        except Exception as e:
            print(type(e).__name__, "harness blocked" in str(e))
        try:
            socket.getaddrinfo("musicbrainz.org", 443)
        except Exception as e:
            print(type(e).__name__, "harness blocked" in str(e))
        print(len(socket.getaddrinfo("127.0.0.1", 80)) > 0)
        """)
    assert result.stdout.split() == [
        "HarnessNetworkBlocked",
        "True",
        "HarnessNetworkBlocked",
        "True",
        "True",
    ], result.stderr


def test_layer_two_allows_only_the_cache_port_on_loopback() -> None:
    with ProbeListener() as allowed, ProbeListener() as other:
        result = _run(f"""
            ng.install_port_guard({{{allowed.port}}})
            for port in ({allowed.port}, {other.port}):
                s = socket.socket(); s.settimeout(2)
                try:
                    s.connect(("127.0.0.1", port))
                    print("connected")
                except Exception as e:
                    print("harness blocked" in str(e))
                s.close()
            s = socket.socket(); s.settimeout(0.5)
            try:
                s.connect(("192.0.2.1", {allowed.port}))
            except Exception as e:
                print("harness blocked" in str(e))
            """)
        assert result.stdout.split() == ["connected", "True", "True"], result.stderr
        assert other.connections == 0


def test_the_self_test_passes_only_with_both_layers() -> None:
    with ProbeListener() as probe:
        guarded = _run(f"""
            ng.install_network_guard()
            ng.install_port_guard({{1}})
            ng.install_requests_guard(1)
            print(ng.self_test({probe.port}))
            """)
        assert guarded.stdout.strip() == "[]", guarded.stderr
        assert probe.connections == 0
        # Positive control: layer 1 alone lets the loopback probe through,
        # so the same self-test must name it, and the probe sees it.
        layer_one = _run(f"""
            ng.install_network_guard()
            print(ng.self_test({probe.port}))
            """)
        assert "loopback probe" in layer_one.stdout, layer_one.stderr
        assert probe.connections > 0


def test_a_plain_refusal_is_not_mistaken_for_the_guard() -> None:
    # Port 9 refuses on its own; the self-test must not count that.
    result = _run(
        """
        import urllib.request
        print(ng.refused(lambda: urllib.request.urlopen("http://127.0.0.1:9/", timeout=2)))
        """,
        proxy=False,
    )
    assert result.stdout.strip() == "False", result.stderr
