"""Network guards that need only the standard library (KAMP-854).

One copy of the guard code for every harness child:

- ``_site/sitecustomize.py`` (every daemon-side child) installs layer 1;
- ``tagcompare/child.py`` and ``recheck_child.py`` add layer 2, the requests
  guard and the self-test on top;
- ``tagcompare/beets_child.py`` runs in a separate beets venv under
  ``python -I``, with no Kamp, no keyring and no ``sitecustomize`` behind it,
  so it installs every layer itself.

Children load this file **by path** (``load()`` below, or the same three
lines inline): ``-I`` keeps the script's own directory off ``sys.path``, and
``scripts/`` is not a package. So this module must import nothing outside
the standard library at module level (``requests`` is imported inside the
functions that need it), and must have no side effects on import.

:func:`record_requests` (KAMP-874) is the one writer of request records:
``sitecustomize`` installs it in every daemon-side process when
``requests`` is imported, and the tag-compare children count with it.

The layers:

1. :func:`install_network_guard`: refuse any connect to, or DNS lookup of,
   a non-loopback host. Without it, turning off layer 2 (the negative
   control) would let a child reach the internet.
2. :func:`install_port_guard`: allow only loopback connects to the given
   ports (the MusicBrainz cache). "Loopback only" is not enough: the user's
   real Kamp listens on 127.0.0.1:47483.

:func:`self_test` aims at a TEST-NET literal (RFC 5737, never routed) and a
loopback probe port the parent owns, so a broken guard reaches nobody.
"""

from __future__ import annotations

import importlib.util
import ipaddress
import socket
import sys
import urllib.request
from collections import Counter
from pathlib import Path
from types import ModuleType
from typing import Any, Callable
from urllib.parse import urlsplit

#: Status a child uses for "refused to start" (matches sitecustomize).
FATAL_EXIT = 70

#: The self-test's "external" target: TEST-NET-1, documentation only.
TEST_NET_URL = "http://192.0.2.1/"

#: This file, for children that load it by path.
PATH = Path(__file__).resolve()


class HarnessNetworkBlocked(ConnectionRefusedError):
    """A connect to, or DNS lookup of, a non-loopback host.

    An ``OSError`` subclass on purpose: requests, urllib3 and asyncio already
    handle connection failures, so product code degrades the way it does
    offline instead of crashing on an exception type it has never seen.
    """


class HarnessPortBlocked(ConnectionRefusedError):
    """A connect to anything but the allowed loopback ports."""


def load(path: Path = PATH, name: str = "kamp_harness_netguard") -> ModuleType:
    """Load this module from *path* (for a child that cannot import it)."""
    existing = sys.modules.get(name)
    if existing is not None:
        return existing
    spec = importlib.util.spec_from_file_location(name, path)
    if spec is None or spec.loader is None:
        raise ImportError(f"cannot load the harness network guard from {path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


def is_loopback_host(host: str | bytes | None) -> bool:
    """True for ``localhost`` and loopback IP literals (v4, v6, v4-mapped v6)."""
    if host is None:
        return False
    name = host.decode() if isinstance(host, bytes) else host
    if name.lower() == "localhost":
        return True
    try:
        ip = ipaddress.ip_address(name.split("%", 1)[0])
    except ValueError:
        return False
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        return ip.ipv4_mapped.is_loopback
    return ip.is_loopback


_INET = (socket.AF_INET, socket.AF_INET6)


def _wrap_connect(check: Callable[[socket.socket, Any], None]) -> None:
    connect = socket.socket.connect
    connect_ex = socket.socket.connect_ex

    def guarded_connect(self: socket.socket, address: Any) -> None:
        check(self, address)
        connect(self, address)

    def guarded_connect_ex(self: socket.socket, address: Any) -> int:
        check(self, address)
        return connect_ex(self, address)

    # setattr, because mypy rightly objects to assigning over a method; the
    # replacement keeps the same signature.
    setattr(socket.socket, "connect", guarded_connect)
    setattr(socket.socket, "connect_ex", guarded_connect_ex)


def install_network_guard() -> None:
    """Layer 1: refuse non-loopback connects and DNS lookups in this process.

    Covers everything that goes through Python's socket module: requests,
    urllib3, urllib, asyncio's default loop. It does not cover C code that
    opens its own sockets (uvloop's libuv resolver, mpv).
    """
    original_getaddrinfo = socket.getaddrinfo

    def check(sock: socket.socket, address: Any) -> None:
        if sock.family in _INET:
            host = address[0] if isinstance(address, tuple) else address
            if not is_loopback_host(host):
                raise HarnessNetworkBlocked(
                    f"harness blocked a connection to {host!r} (non-loopback)"
                )

    def getaddrinfo(host: Any, *args: Any, **kwargs: Any) -> Any:
        # None and "" are the passive/any-address forms used for bind().
        if host not in (None, "", b"") and not is_loopback_host(host):
            raise HarnessNetworkBlocked(
                f"harness blocked a DNS lookup of {host!r} (non-loopback)"
            )
        return original_getaddrinfo(host, *args, **kwargs)

    _wrap_connect(check)
    setattr(socket, "getaddrinfo", getaddrinfo)


def record_connects(port: int, directory: Path) -> None:
    """Append ``{"pid", "name", "t"}`` to ``<directory>/mb-connects.<pid>``
    for every connect this process makes to loopback *port* (KAMP-861).

    *name* is the multiprocessing process name (``MainProcess``, the
    broker's ``mb-broker``, a worker's ``SpawnProcess-N``), so a harness can
    tell which process reached the MusicBrainz cache. Recording only: the
    connect itself goes ahead (or is refused by an earlier guard).
    """

    def check(sock: socket.socket, address: Any) -> None:
        if sock.family in _INET and isinstance(address, tuple):
            if int(address[1]) == port and is_loopback_host(address[0]):
                import json
                import multiprocessing
                import os
                import time

                record = {
                    "pid": os.getpid(),
                    "name": multiprocessing.current_process().name,
                    "t": time.time(),
                }
                directory.mkdir(parents=True, exist_ok=True)
                path = directory / f"mb-connects.{os.getpid()}"
                with open(path, "a", encoding="utf-8") as fh:
                    fh.write(json.dumps(record) + "\n")

    _wrap_connect(check)


_TEST_NETS = tuple(
    ipaddress.ip_network(n)
    for n in ("192.0.2.0/24", "198.51.100.0/24", "203.0.113.0/24")
)


def is_test_net_host(host: str | None) -> bool:
    """True for a TEST-NET literal (RFC 5737): the self-tests' target."""
    try:
        ip = ipaddress.ip_address((host or "").strip("[]"))
    except ValueError:
        return False
    return any(ip in net for net in _TEST_NETS)


def record_requests(directory: Path | None) -> Counter[str]:
    """Record every ``requests`` call to a real host, before it is sent
    (KAMP-874). The one writer of request records.

    Wraps ``requests.Session.request``, which every ``requests.get`` goes
    through. A call to a host that is neither loopback nor TEST-NET is
    counted per host in the returned Counter and, when *directory* is given,
    appended to ``<directory>/requests.<pid>`` as ``{"host", "method",
    "pid", "name", "t"}``. Recording only: the call then goes ahead (and the
    guards or the dead proxy refuse it).

    Why here and not at the socket: ``harness_env`` points every daemon at a
    dead loopback proxy, so a daemon's ``requests.get("https://coverart...")``
    connects to 127.0.0.1:9 and never resolves or connects to the real host.
    Only the HTTP client still knows where the call was going. urllib is
    not wrapped: no daemon fetch of a non-MusicBrainz host uses it.
    """
    import json
    import multiprocessing
    import os
    import time

    import requests

    counts: Counter[str] = Counter()
    original = requests.Session.request

    def request(self: Any, method: str, url: str, *args: Any, **kwargs: Any) -> Any:
        host = urlsplit(str(url)).hostname or ""
        if not is_loopback_host(host) and not is_test_net_host(host):
            counts[host] += 1
            if directory is not None:
                record = {
                    "host": host,
                    "method": str(method).upper(),
                    "pid": os.getpid(),
                    "name": multiprocessing.current_process().name,
                    "t": time.time(),
                }
                directory.mkdir(parents=True, exist_ok=True)
                path = directory / f"requests.{os.getpid()}"
                with open(path, "a", encoding="utf-8") as fh:
                    fh.write(json.dumps(record) + "\n")
        return original(self, method, url, *args, **kwargs)

    setattr(requests.Session, "request", request)
    return counts


def install_port_guard(allowed: set[int]) -> None:
    """Layer 2: allow only loopback connects to *allowed* ports.

    Checks the host as well as the port, so it stands on its own in a child
    with no layer 1 behind it.
    """

    def check(sock: socket.socket, address: Any) -> None:
        if sock.family in _INET and isinstance(address, tuple):
            host, port = address[0], int(address[1])
            if port not in allowed or not is_loopback_host(host):
                raise HarnessPortBlocked(
                    f"harness blocked a connection to {host}:{port}"
                    " (only the MusicBrainz cache is allowed)"
                )

    _wrap_connect(check)


def install_requests_guard(cache_port: int) -> None:
    """Refuse ``requests`` to anything but ``127.0.0.1:<cache_port>``.

    The refusal is a ``requests.ConnectionError`` subclass, the type product
    code (Kamp's ``artwork.py``, beets' retry session) already handles.
    """
    import requests

    class HarnessRequestsBlocked(requests.ConnectionError):
        """requests outside the MusicBrainz cache."""

    original = requests.Session.request

    def request(self: Any, method: str, url: str, *args: Any, **kwargs: Any) -> Any:
        parts = urlsplit(str(url))
        if parts.hostname == "127.0.0.1" and parts.port == cache_port:
            return original(self, method, url, *args, **kwargs)
        raise HarnessRequestsBlocked(f"harness blocked requests to {url}")

    setattr(requests.Session, "request", request)


def refused(probe: Callable[[], object]) -> bool:
    """True when *probe* raised and the harness is what refused it.

    A plain ``ConnectionRefusedError`` (the dead proxy on port 9, an unbound
    port) also fails, so "any exception" would pass with no guard at all:
    look for "harness blocked" anywhere in the exception chain.
    """
    try:
        probe()
    except Exception as exc:  # noqa: BLE001 - inspected below
        seen: list[BaseException] = []
        stack: list[BaseException | None] = [exc]
        while stack:
            e = stack.pop()
            if e is None or e in seen:
                continue
            seen.append(e)
            if "harness blocked" in str(e):
                return True
            stack.extend([e.__cause__, e.__context__])
            stack.extend(
                a for a in getattr(e, "args", ()) if isinstance(a, BaseException)
            )
            reason = getattr(e, "reason", None)
            if isinstance(reason, BaseException):
                stack.append(reason)
        return False
    return False


def self_test(probe_port: int) -> list[str]:
    """Names of the probes that were NOT refused; empty means guarded."""
    import requests

    probe_url = f"http://127.0.0.1:{probe_port}/"
    probes: dict[str, Callable[[], object]] = {
        "urllib test-net": lambda: urllib.request.urlopen(TEST_NET_URL, timeout=5),
        "urllib loopback probe": lambda: urllib.request.urlopen(probe_url, timeout=5),
        "requests test-net": lambda: requests.get(TEST_NET_URL, timeout=5),
        "requests loopback probe": lambda: requests.post(probe_url, timeout=5),
    }
    return [name for name, probe in probes.items() if not refused(probe)]
