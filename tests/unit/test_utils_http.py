import http.server
import ssl
from typing import ClassVar
from urllib.error import HTTPError
from urllib.parse import urlsplit

import pytest

from kitup._utils import http as kitup_http

from .helpers import serve_http


def test_ssl_context_is_cached_per_validation_mode(monkeypatch):
    calls = 0

    def fake_create_default_context() -> ssl.SSLContext:
        nonlocal calls
        calls += 1
        return ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)

    monkeypatch.setattr(kitup_http.ssl, "create_default_context", fake_create_default_context)
    kitup_http._ssl_context.cache_clear()
    try:
        first = kitup_http._ssl_context(validate_certs=True)
        second = kitup_http._ssl_context(validate_certs=True)
        unvalidated = kitup_http._ssl_context(validate_certs=False)

        assert first is second
        assert calls == 1
        assert unvalidated is not first
        assert unvalidated.verify_mode == ssl.CERT_NONE
        assert not unvalidated.check_hostname
    finally:
        kitup_http._ssl_context.cache_clear()


class _CaptureHandler(http.server.BaseHTTPRequestHandler):
    """Capture the headers received by the target server."""

    captured_headers: ClassVar[dict[str, str]] = {}

    def do_GET(self) -> None:
        type(self).captured_headers = dict(self.headers)
        self.send_response(200)
        self.end_headers()
        self.wfile.write(b"ok")

    def log_message(self, *args: object) -> None:
        pass


def _make_redirect_handler(target_url: str) -> type[http.server.BaseHTTPRequestHandler]:
    """Build a handler that responds to every GET with a 302 to ``target_url``."""

    class _Redirect(http.server.BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            self.send_response(302)
            self.send_header("Location", target_url)
            self.end_headers()

        def log_message(self, *args: object) -> None:
            pass

    return _Redirect


def test_same_origin_redirect_preserves_sensitive_headers():
    """Same-origin redirects keep Authorization and Cookie headers."""

    class _SameOriginHandler(http.server.BaseHTTPRequestHandler):
        captured_headers: ClassVar[dict[str, str]] = {}

        def do_GET(self) -> None:
            if self.path == "/redirect":
                self.send_response(302)
                self.send_header("Location", "/final")
                self.end_headers()
            else:
                type(self).captured_headers = dict(self.headers)
                self.send_response(200)
                self.end_headers()
                self.wfile.write(b"ok")

        def log_message(self, *args: object) -> None:
            pass

    with serve_http(_SameOriginHandler) as base:
        _SameOriginHandler.captured_headers = {}
        kitup_http.open_url(
            f"{base}/redirect",
            headers={"Authorization": "Bearer token", "Cookie": "session=abc"},
            timeout=5,
            label="test",
            context="test",
        ).read()
    assert _SameOriginHandler.captured_headers.get("Authorization") == "Bearer token"
    assert _SameOriginHandler.captured_headers.get("Cookie") == "session=abc"


def test_cross_origin_port_redirect_strips_sensitive_headers():
    """Redirects to a different port on the same host strip sensitive headers."""
    with (
        serve_http(_CaptureHandler) as target,
        serve_http(_make_redirect_handler(f"{target}/final")) as source,
    ):
        _CaptureHandler.captured_headers = {}
        kitup_http.open_url(
            f"{source}/redirect",
            headers={
                "Authorization": "Bearer token",
                "Cookie": "session=abc",
                "Proxy-Authorization": "Basic proxy",
            },
            timeout=5,
            label="test",
            context="test",
        ).read()
    assert "Authorization" not in _CaptureHandler.captured_headers
    assert "Cookie" not in _CaptureHandler.captured_headers
    assert "Proxy-Authorization" not in _CaptureHandler.captured_headers


def test_custom_headers_not_stripped_on_cross_origin_redirect():
    """Custom headers are not treated as sensitive."""
    with (
        serve_http(_CaptureHandler) as target,
        serve_http(_make_redirect_handler(f"{target}/final")) as source,
    ):
        _CaptureHandler.captured_headers = {}
        kitup_http.open_url(
            f"{source}/redirect",
            headers={"X-Api-Key": "secret123", "Authorization": "Bearer token"},
            timeout=5,
            label="test",
            context="test",
        ).read()
    assert "Authorization" not in _CaptureHandler.captured_headers
    assert _CaptureHandler.captured_headers.get("X-Api-Key") == "secret123"


def test_redirect_to_ftp_scheme_rejected():
    """Redirects to ftp:// are rejected."""
    with serve_http(_make_redirect_handler("ftp://example.com/file")) as source:
        with pytest.raises(HTTPError, match="non-HTTP") as exc_info:
            kitup_http.open_url(
                f"{source}/redirect",
                headers={},
                timeout=5,
                label="test",
                context="test",
            )
        exc_info.value.close()


@pytest.mark.parametrize(
    ("old_url", "new_url", "expected"),
    [
        ("http://example.com/path", "http://other.com/path", True),
        ("http://example.com:8080/path", "http://example.com:9090/path", True),
        ("http://example.com/path", "http://example.com:80/path", False),
        ("https://example.com/path", "http://example.com/path", True),
        ("http://example.com/path", "https://example.com/path", False),
        ("http://example.com:8080/path", "https://example.com:8443/path", True),
        ("http://example.com:8080/path", "https://example.com:8080/path", True),
    ],
    ids=[
        "different-host",
        "different-port",
        "default-port-explicit-vs-implicit",
        "https-to-http-downgrade",
        "http-to-https-standard-ports",
        "http-to-https-nonstandard-ports",
        "http-to-https-same-nonstandard-port",
    ],
)
def test_origin_changed(old_url, new_url, expected):
    """Origin change detection follows scheme, host, and port semantics."""
    assert kitup_http._origin_changed(urlsplit(old_url), urlsplit(new_url)) is expected
