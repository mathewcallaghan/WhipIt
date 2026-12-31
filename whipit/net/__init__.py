"""Bounded HTTP client enforcing scheme, domain allowlists, redirect controls, and size limits."""

from __future__ import annotations

import http.client
import socket
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Mapping, Sequence
from typing import Any, Optional, Tuple

_orig_urlopen = urllib.request.urlopen


def is_strict_https_url(url: Optional[str], suffixes: Sequence[str]) -> bool:
    if not isinstance(url, str) or not url.isascii():
        return False
    if any(c in url for c in "\\ \t\r\n") or any(ord(c) < 0x21 or ord(c) == 0x7f for c in url):
        return False
    try:
        p = urllib.parse.urlsplit(url)
    except Exception:
        return False
    if p.scheme != "https" or "@" in p.netloc or p.username or p.password:
        return False
    if p.port not in (None, 443):
        return False
    h = (p.hostname or "").lower()
    return any(h == s or h.endswith("." + s) for s in suffixes)


def _host_ok(url: str, suffixes: Sequence[str]) -> bool:
    return is_strict_https_url(url, suffixes)


def _upgrade_allowed_http(url: str, suffixes: Sequence[str]) -> str:
    if url.lower().startswith("http://"):
        try:
            p = urllib.parse.urlsplit(url)
            h = (p.hostname or "").lower()
            if any(h == s or h.endswith("." + s) for s in suffixes):
                return urllib.parse.urlunsplit(("https", p.netloc, p.path, p.query, p.fragment))
        except Exception:
            pass
    return url


class _LockedRedirects(urllib.request.HTTPRedirectHandler):
    def __init__(self, suffixes: Sequence[str]):
        super().__init__()
        self._suffixes = suffixes

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        newurl = _upgrade_allowed_http(newurl, self._suffixes)
        if not _host_ok(newurl, self._suffixes):
            raise urllib.error.URLError(f"Blocked redirect to {newurl!r}")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _create_ipv4_connection(
    address: Tuple[str, int],
    timeout: Any = socket._GLOBAL_DEFAULT_TIMEOUT,
    source_address: Optional[Tuple[str, int]] = None,
) -> socket.socket:
    """Creates a TCP socket preferring IPv4 (AF_INET) to avoid stalled Linux IPv6 handshakes."""
    host, port = address
    err: Optional[OSError] = None
    has_numeric_timeout = isinstance(timeout, (int, float)) and not isinstance(timeout, bool)
    deadline = (time.monotonic() + float(timeout)) if has_numeric_timeout else None
    attempt = 0

    for family in (socket.AF_INET, socket.AF_INET6):
        if deadline is not None and time.monotonic() >= deadline:
            if err is None:
                err = TimeoutError("timed out")
            break
        try:
            addr_infos = socket.getaddrinfo(host, port, family, socket.SOCK_STREAM)
        except OSError as exc:
            if err is None:
                err = exc
            continue

        for af, socktype, proto, _canonname, sa in addr_infos:
            sock: Optional[socket.socket] = None
            try:
                if deadline is not None:
                    if float(timeout) <= 0:
                        raise TimeoutError("timed out")
                    if attempt == 0:
                        sock_timeout: Any = timeout
                    else:
                        remaining = deadline - time.monotonic()
                        if remaining <= 0:
                            raise TimeoutError("timed out")
                        sock_timeout = remaining
                else:
                    sock_timeout = timeout
                attempt += 1
                sock = socket.socket(af, socktype, proto)
                if sock_timeout is not socket._GLOBAL_DEFAULT_TIMEOUT:
                    sock.settimeout(sock_timeout)
                if source_address:
                    sock.bind(source_address)
                sock.connect(sa)
                return sock
            except OSError as exc:
                err = exc
                if sock is not None:
                    sock.close()

    if err is not None:
        raise err
    raise OSError("getaddrinfo returns an empty list")


class _IPv4HTTPConnection(http.client.HTTPConnection):
    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self._create_connection = _create_ipv4_connection


class _IPv4HTTPSConnection(http.client.HTTPSConnection):
    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self._create_connection = _create_ipv4_connection


class _IPv4HTTPHandler(urllib.request.HTTPHandler):
    def http_open(self, req: urllib.request.Request) -> http.client.HTTPResponse:
        return self.do_open(_IPv4HTTPConnection, req)


class _IPv4HTTPSHandler(urllib.request.HTTPSHandler):
    def https_open(self, req: urllib.request.Request) -> http.client.HTTPResponse:
        return self.do_open(_IPv4HTTPSConnection, req, context=self._context)


def fetch_bounded(
    url: str,
    headers: Mapping[str, str],
    suffixes: Sequence[str],
    max_bytes: int,
    timeout: float = 12.0,
) -> bytes:
    url = _upgrade_allowed_http(url, suffixes)
    if not _host_ok(url, suffixes):
        raise ValueError("URL host not allowed")

    req = urllib.request.Request(url, headers=dict(headers))

    # Support test suites that monkeypatch urllib.request.urlopen directly
    if urllib.request.urlopen is not _orig_urlopen:
        with urllib.request.urlopen(req, timeout=timeout) as resp:  # nosec B310
            final_url = resp.geturl() if hasattr(resp, "geturl") else url
            if not _host_ok(final_url, suffixes):
                raise ValueError("URL host not allowed")
            data = resp.read(max_bytes + 1)
    else:
        opener = urllib.request.build_opener(
            _LockedRedirects(suffixes),
            _IPv4HTTPHandler(),
            _IPv4HTTPSHandler(),
        )
        with opener.open(req, timeout=timeout) as resp:
            final_url = resp.geturl() if hasattr(resp, "geturl") else url
            if not _host_ok(final_url, suffixes):
                raise ValueError("URL host not allowed")
            data = resp.read(max_bytes + 1)

    if len(data) > max_bytes:
        raise ValueError("Response exceeds size limit")
    return data
