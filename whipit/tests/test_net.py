import socket
import urllib.error

import pytest

from whipit.net import (
    _create_ipv4_connection,
    _host_ok,
    _IPv4HTTPHandler,
    _IPv4HTTPSHandler,
    _LockedRedirects,
    fetch_bounded,
    is_strict_https_url,
)


def test_host_ok_validates_https_and_domains():
    suffixes = ("github.com", "githubusercontent.com")
    assert _host_ok("https://github.com/foo", suffixes) is True
    assert _host_ok("https://api.github.com/foo", suffixes) is True
    assert _host_ok("https://objects.githubusercontent.com/bar", suffixes) is True
    assert _host_ok("http://github.com/foo", suffixes) is False
    assert _host_ok("https://evil-github.com/foo", suffixes) is False
    assert _host_ok("https://github.com.attacker.com/foo", suffixes) is False
    assert _host_ok("file:///etc/passwd", suffixes) is False
    assert _host_ok(None, suffixes) is False


def test_is_strict_https_url_rejects_tricks_and_non_ascii():
    suffixes = ("discogs.com", "musicbrainz.org")
    assert is_strict_https_url("https://www.discogs.com/release/123", suffixes) is True
    assert is_strict_https_url("https://musicbrainz.org/release/abc", suffixes) is True
    assert is_strict_https_url("https://discogs.com:443/release/1", suffixes) is True

    # Userinfo / backslash parser confusion
    assert is_strict_https_url(r"https://evil.example\@discogs.com/x", suffixes) is False
    assert is_strict_https_url("https://user:pass@discogs.com/release/1", suffixes) is False
    assert is_strict_https_url("https://discogs.com:8080/release/1", suffixes) is False
    assert is_strict_https_url("https://discogs.com/test\r\n", suffixes) is False
    assert is_strict_https_url("https://discogs.com/test space", suffixes) is False
    assert is_strict_https_url("https://dіscogs.com/release/1", suffixes) is False
    assert is_strict_https_url(None, suffixes) is False


def test_locked_redirects_blocks_unauthorized_redirect():
    handler = _LockedRedirects(("github.com",))
    with pytest.raises(urllib.error.URLError, match="Blocked redirect"):
        handler.redirect_request(None, None, 302, "Found", {}, "https://evil.com/payload")


def test_fetch_bounded_rejects_unauthorized_host():
    with pytest.raises(ValueError, match="URL host not allowed"):
        fetch_bounded("https://evil.com/test", {}, ("github.com",), 1000)


def test_fetch_bounded_rejects_oversized_payload(monkeypatch):
    class MockResponse:
        def __init__(self):
            pass
        def __enter__(self):
            return self
        def __exit__(self, *args):
            pass
        def read(self, n=-1):
            return b"A" * 2000

    monkeypatch.setattr("urllib.request.urlopen", lambda req, timeout=12.0: MockResponse())
    with pytest.raises(ValueError, match="exceeds size limit"):
        fetch_bounded("https://github.com/test", {}, ("github.com",), max_bytes=1000)


def test_create_ipv4_connection_prefers_ipv4_and_falls_back_to_ipv6(monkeypatch):
    seen_families = []
    connected = []

    def mock_getaddrinfo(host, port, family, socktype):
        seen_families.append(family)
        if family == socket.AF_INET:
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", port))]
        return [(socket.AF_INET6, socket.SOCK_STREAM, 6, "", ("2606:2800:220:1::248", port, 0, 0))]

    class FakeSocket:
        def __init__(self, af, socktype, proto):
            self.af = af
            self.timeout = None
            self.closed = False

        def settimeout(self, t):
            self.timeout = t

        def connect(self, sa):
            connected.append((self.af, sa))

        def close(self):
            self.closed = True

    monkeypatch.setattr("whipit.net.socket.getaddrinfo", mock_getaddrinfo)
    monkeypatch.setattr("whipit.net.socket.socket", FakeSocket)

    sock = _create_ipv4_connection(("musicbrainz.org", 443), timeout=7.5)
    assert sock.af == socket.AF_INET
    assert sock.timeout == 7.5
    assert seen_families == [socket.AF_INET]
    assert connected == [(socket.AF_INET, ("93.184.216.34", 443))]

    # Fall back to AF_INET6 when AF_INET has no A records
    seen_families.clear()
    connected.clear()

    def ipv6_only_getaddrinfo(host, port, family, socktype):
        seen_families.append(family)
        if family == socket.AF_INET:
            raise socket.gaierror("No address associated with hostname")
        return [(socket.AF_INET6, socket.SOCK_STREAM, 6, "", ("::1", port, 0, 0))]

    monkeypatch.setattr("whipit.net.socket.getaddrinfo", ipv6_only_getaddrinfo)
    sock6 = _create_ipv4_connection(("ipv6only.example", 443), timeout=5.0)
    assert sock6.af == socket.AF_INET6
    assert seen_families == [socket.AF_INET, socket.AF_INET6]
    assert connected == [(socket.AF_INET6, ("::1", 443, 0, 0))]


def test_create_ipv4_connection_preserves_connect_error_when_ipv6_missing(monkeypatch):
    def mock_getaddrinfo(host, port, family, socktype):
        if family == socket.AF_INET:
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("192.0.2.1", port))]
        raise socket.gaierror("Address family for hostname not supported")

    class FailingSocket:
        def __init__(self, af, socktype, proto):
            self.closed = False

        def settimeout(self, t):
            pass

        def connect(self, sa):
            raise TimeoutError("timed out")

        def close(self):
            self.closed = True

    monkeypatch.setattr("whipit.net.socket.getaddrinfo", mock_getaddrinfo)
    monkeypatch.setattr("whipit.net.socket.socket", FailingSocket)

    with pytest.raises(TimeoutError, match="timed out"):
        _create_ipv4_connection(("musicbrainz.org", 443), timeout=3.0)


def test_fetch_bounded_registers_ipv4_handlers(monkeypatch):
    seen_handlers = []

    class FakeResp:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            pass

        def geturl(self):
            return "https://musicbrainz.org/ws/2/release/123"

        def read(self, n):
            return b"OK"

    class FakeOpener:
        def open(self, req, timeout=12.0):
            return FakeResp()

    def spy_build_opener(*handlers):
        seen_handlers.extend(handlers)
        return FakeOpener()

    monkeypatch.setattr("urllib.request.build_opener", spy_build_opener)
    data = fetch_bounded("https://musicbrainz.org/ws/2/release/123", {}, ("musicbrainz.org",), max_bytes=128)
    assert data == b"OK"
    assert any(isinstance(h, _LockedRedirects) for h in seen_handlers)
    assert any(isinstance(h, _IPv4HTTPHandler) for h in seen_handlers)
    assert any(isinstance(h, _IPv4HTTPSHandler) for h in seen_handlers)
