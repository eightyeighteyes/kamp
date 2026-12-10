"""Which remote hosts kamp will talk to, and the one rule for deciding (KAMP-649).

The host-matching rule was written twice before this module existed — once in
``kamp_core.server`` for the Electron proxy relay, once in
``kamp_daemon.discovery_sources`` with a comment noting it mirrored the first. A
third copy was about to be added for the crate art proxy, so it lives here now
and everyone imports it.

The rule is exact-match-or-subdomain, and the *exact* half is load-bearing: a
bare suffix test rejects ``bandcamp.com`` itself, which is where the discover API
lives, while a bare ``in`` test would accept ``evilbandcamp.com``.
"""

from __future__ import annotations

from urllib.parse import urlparse, urlsplit

_LABEL_CHARS = frozenset("abcdefghijklmnopqrstuvwxyz0123456789-")


def _is_plain_host(netloc: str) -> bool:
    """A bare DNS name: letters, digits, hyphens, at least one dot, no empty label.

    Checked label by label rather than by regex: the input is the caller's URL,
    and a nested-quantifier pattern can be driven into polynomial backtracking
    (CodeQL py/polynomial-redos). 253 is the DNS limit on a whole name.
    """
    labels = netloc.lower().split(".")
    return (
        len(netloc) <= 253
        and len(labels) >= 2
        and all(label and set(label) <= _LABEL_CHARS for label in labels)
    )


#: Hosts that may be reached through Electron's ``net.fetch``, which carries the
#: user's Bandcamp session cookies. Anything not listed here could be used by a
#: malicious extension or local process to exfiltrate those cookies.
ALLOWED_PROXY_HOSTS: frozenset[str] = frozenset(
    {"bandcamp.com", "f4.bcbits.com", "t4.bcbits.com"}
)

#: Hosts the crate art proxy will fetch images from. A strict subset of
#: ALLOWED_PROXY_HOSTS: the art CDN serves covers publicly with no cookies, while
#: bandcamp.com is an authenticated surface with no business answering an <img>.
#: Narrower is deliberate — the stored art_url is remote data, and
#: ``art_url_from_image`` passes through any string that starts with ``http``.
ART_HOSTS: frozenset[str] = frozenset({"f4.bcbits.com", "t4.bcbits.com"})

#: Hosts discovery will fetch pages and API responses from.
FETCHABLE_HOSTS: frozenset[str] = frozenset({"bandcamp.com"})


def host_allowed(url: str, hosts: frozenset[str]) -> bool:
    """True if *url*'s host is one of *hosts* or a subdomain of one."""
    return _matches((urlparse(url).hostname or "").lower(), hosts)


def _matches(host: str, hosts: frozenset[str]) -> bool:
    return any(host == h or host.endswith(f".{h}") for h in hosts)


def strict_https_host(url: str) -> str | None:
    """The lowercased host of *url*, or None unless *url* is unambiguous https.

    The relay validates a URL in Python and then Chromium fetches it, so the
    check is only as good as the agreement between the two parsers. They
    disagree at the edges: for ``https://evil.com\\@bandcamp.com/`` Python
    reports ``bandcamp.com`` while Chromium treats the backslash as a path
    separator and requests ``evil.com`` (KAMP-638). Rather than enumerate the
    differences, accept only an authority both read the same way: a bare DNS
    name, with no userinfo, port, percent-escape, backslash, IP literal or
    trailing dot. https only, because the relay returns the body to its caller.
    """
    try:
        parts = urlsplit(url)
    except ValueError:
        return None
    if parts.scheme.lower() != "https":
        return None
    if not _is_plain_host(parts.netloc):
        return None
    return parts.netloc.lower()


def proxy_host_allowed(
    host: str, static_hosts: frozenset[str], collection_hosts: frozenset[str]
) -> bool:
    """True if the relay may fetch from *host* (already parsed by strict_https_host).

    *static_hosts* keep the exact-or-subdomain rule. *collection_hosts* — the
    custom artist domains of albums in the user's Bandcamp collection — match
    exactly: an apex like ``snappedankles.com`` must not admit every subdomain
    of a domain the artist controls.
    """
    return _matches(host, static_hosts) or host in collection_hosts
