"""git_url_guard.py — Anti-SSRF validation for user-supplied git remote URLs.

Agnostic helpers (no I/O, no DNS resolution, no logging) that extract the
host from a git remote URL and reject hosts that point to the local machine
or to non-public networks (loopback, RFC 1918, link-local / cloud metadata,
CGNAT, reserved, multicast...).

Supported URL shapes:
  - scp-like:        ``[user@]host:path``            e.g. ``git@github.com:org/repo.git``
  - URL with scheme: ``scheme://[user@]host[:port]/path``  (ssh, https, git, ...)
  - bracketed IPv6:  ``git@[::1]:repo`` / ``ssh://git@[::1]:22/repo``

Local paths (``/srv/repo``, ``./repo``, ``file://...``) have no host and are
rejected by ``ensure_public_git_url``.

Only IP *literals* are classified; hostnames are NOT resolved (by design, so
internal hostnames such as a corporate GitLab keep working). Legacy numeric
IPv4 forms accepted by resolvers (``127.1``, ``0x7f000001``, ``2130706433``)
are normalised before classification.
"""
from __future__ import annotations

import ipaddress
import re
import socket
from typing import Optional, Union

_IPAddress = Union[ipaddress.IPv4Address, ipaddress.IPv6Address]

BLOCKED_HOSTNAMES: frozenset[str] = frozenset({
    "localhost",
    "localhost.localdomain",
    "ip6-localhost",
    "ip6-loopback",
    "metadata.google.internal",
})

_SCHEME_RE = re.compile(r"^[A-Za-z][A-Za-z0-9+.\-]*://")
_SCP_RE = re.compile(r"^(?:[^@/\[\]]*@)?(\[[^\]]*\]|[^:/\[\]]*):")
_LEGACY_IPV4_RE = re.compile(r"^[0-9a-fA-FxX.]+$")


class UnsafeGitUrlError(ValueError):
    """Raised when a git URL has no host or targets a non-public host."""


def extract_git_host(url: str) -> str:
    """Extract the lower-cased host of a git remote URL.

    Args:
        url: Remote URL in scp-like or ``scheme://`` form.

    Returns:
        The host without userinfo, port or IPv6 brackets (``""`` if none).
    """
    value = str(url or "").strip()
    scheme = _SCHEME_RE.match(value)
    if scheme:
        authority = re.split(r"[/?#]", value[scheme.end():], maxsplit=1)[0]
        authority = authority.rsplit("@", 1)[-1]
    else:
        # scp-like: a colon must appear before any slash, otherwise git
        # treats the value as a local path (which has no host).
        match = _SCP_RE.match(value)
        if not match:
            return ""
        authority = match.group(1)
    return _strip_port(authority).strip().rstrip(".").lower()


def _strip_port(authority: str) -> str:
    """Remove userinfo, IPv6 brackets and port from an authority component.

    Args:
        authority: ``host``, ``host:port``, ``[v6]``, ``[v6]:port`` or ``[user@host:port]``.

    Returns:
        The bare host.
    """
    if authority.startswith("["):
        end = authority.find("]")
        inner = (authority[1:end] if end != -1 else authority[1:]).rsplit("@", 1)[-1]
        # IPv6 literals always contain 2+ colons; a single colon is a port.
        return inner.split(":", 1)[0] if inner.count(":") == 1 else inner
    return authority.split(":", 1)[0]


def parse_ip_literal(host: str) -> Optional[_IPAddress]:
    """Parse ``host`` as an IP literal, including legacy numeric IPv4 forms.

    Args:
        host: Bare host (no brackets, no port).

    Returns:
        The IP address, or ``None`` if ``host`` is a hostname.
    """
    candidate = host.split("%", 1)[0]  # drop IPv6 zone id (fe80::1%eth0)
    try:
        return ipaddress.ip_address(candidate)
    except ValueError:
        pass
    if _LEGACY_IPV4_RE.match(candidate):
        try:
            return ipaddress.IPv4Address(socket.inet_aton(candidate))
        except (OSError, ValueError):
            return None
    return None


def is_non_public_ip(ip: _IPAddress) -> bool:
    """Return True if ``ip`` is not a globally routable unicast address.

    Args:
        ip: IPv4 or IPv6 address (IPv4-mapped IPv6 is unwrapped).

    Returns:
        True for loopback, private, link-local, CGNAT, reserved, unspecified,
        documentation and multicast ranges.
    """
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    return (not ip.is_global) or ip.is_multicast


def ensure_public_git_url(url: str) -> str:
    """Validate that a git remote URL does not target a local/private host.

    Args:
        url: User-supplied git remote URL.

    Returns:
        The stripped URL, unchanged otherwise.

    Raises:
        UnsafeGitUrlError: if the URL has no host, the host looks like a CLI
            option, is a blocked hostname or a non-public IP literal.
    """
    value = str(url or "").strip()
    host = extract_git_host(value)
    if not host:
        raise UnsafeGitUrlError("git URL must include a host")
    if host.startswith("-"):
        raise UnsafeGitUrlError("invalid git host")
    if host in BLOCKED_HOSTNAMES or host.endswith(".localhost"):
        raise UnsafeGitUrlError("private network URLs not allowed")
    ip = parse_ip_literal(host)
    if ip is not None and is_non_public_ip(ip):
        raise UnsafeGitUrlError("private network URLs not allowed")
    return value
