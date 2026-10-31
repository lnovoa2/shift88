"""Tests for git_url_guard — anti-SSRF validation of git remote URLs (OWASP A10)."""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

SCRIPTS_DIR = Path(__file__).resolve().parents[1] / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from git_url_guard import (  # noqa: E402
    UnsafeGitUrlError,
    ensure_public_git_url,
    extract_git_host,
    is_non_public_ip,
    parse_ip_literal,
)


@pytest.mark.parametrize("url, host", [
    ("git@github.com:org/repo.git", "github.com"),
    ("ssh://git@gitlab.com:22/org/repo.git", "gitlab.com"),
    ("https://user:p@ss@example.com/org/repo", "example.com"),
    ("git@host.example:org/repo@v1", "host.example"),
    ("git@[::1]:repo", "::1"),
    ("ssh://git@[2001:db8::1]:2222/repo", "2001:db8::1"),
    ("[git@10.0.0.1:22]:repo", "10.0.0.1"),
    ("git@GitHub.COM.:org/repo", "github.com"),
    ("/srv/git/repo", ""),
    ("./relative/repo", ""),
    ("file:///etc/passwd", ""),
    ("", ""),
])
def test_extract_git_host(url: str, host: str) -> None:
    assert extract_git_host(url) == host


@pytest.mark.parametrize("url", [
    "git@github.com:org/repo.git",
    "ssh://git@gitlab.com/org/repo.git",
    "https://github.com/org/repo.git",
    "git@gitlab.corp.internal:team/repo.git",  # internal hostname: not resolved by design
    "git@172.217.3.110:org/repo",               # public 172.x must not be blocked
    "git@8.8.8.8:org/repo",
])
def test_public_urls_are_accepted(url: str) -> None:
    assert ensure_public_git_url(f"  {url}  ") == url


@pytest.mark.parametrize("url", [
    "http://169.254.169.254/latest/meta-data",
    "git@10.0.0.1:org/repo",
    "git@192.168.1.5:org/repo",
    "git@172.16.0.1:org/repo",
    "git@172.31.255.255:org/repo",
    "git@100.64.0.1:org/repo",
    "git@127.0.0.1:org/repo",
    "git@0.0.0.0:org/repo",
    "ssh://git@[::1]/repo",
    "git@[::1]:repo",
    "ssh://git@[::ffff:127.0.0.1]/repo",
    "git@[fe80::1%eth0]:repo",
    "git@localhost:repo",
    "git@LOCALHOST.:repo",
    "git@foo.localhost:repo",
    "git@metadata.google.internal:repo",
    "git@127.1:repo",
    "git@2130706433:repo",
    "git@0x7f000001:repo",
    "https://u:p@10.1.1.1/repo",
])
def test_private_urls_are_rejected(url: str) -> None:
    with pytest.raises(UnsafeGitUrlError, match="private network"):
        ensure_public_git_url(url)


@pytest.mark.parametrize("url", ["/srv/repo", "file:///etc/passwd", "   "])
def test_urls_without_host_are_rejected(url: str) -> None:
    with pytest.raises(UnsafeGitUrlError, match="host"):
        ensure_public_git_url(url)


def test_option_like_host_is_rejected() -> None:
    with pytest.raises(UnsafeGitUrlError, match="invalid git host"):
        ensure_public_git_url("ssh://-oProxyCommand=touch%20x/repo")


def test_unsafe_git_url_error_is_value_error() -> None:
    assert issubclass(UnsafeGitUrlError, ValueError)


def test_parse_ip_literal_distinguishes_hostnames() -> None:
    assert parse_ip_literal("github.com") is None
    assert parse_ip_literal("cafe.de") is None
    assert str(parse_ip_literal("127.1")) == "127.0.0.1"
    assert str(parse_ip_literal("::1")) == "::1"


def test_is_non_public_ip() -> None:
    assert is_non_public_ip(parse_ip_literal("10.1.2.3"))  # type: ignore[arg-type]
    assert is_non_public_ip(parse_ip_literal("224.0.0.1"))  # type: ignore[arg-type]
    assert not is_non_public_ip(parse_ip_literal("140.82.112.3"))  # type: ignore[arg-type]
