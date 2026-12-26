"""Shared HTTP response reading helpers."""

import http.client
import io
import ssl
from collections.abc import Callable, Mapping
from functools import cache
from typing import Any, BinaryIO, Final, override
from urllib.error import HTTPError, URLError
from urllib.parse import SplitResult, urlsplit
from urllib.request import HTTPRedirectHandler, HTTPSHandler, Request, build_opener

from ..errors import TaskFailed
from .file_primitives import CHUNK_SIZE

_SENSITIVE_HEADERS: Final = frozenset({"authorization", "cookie", "proxy-authorization"})
_HTTP_SCHEMES: Final = frozenset({"http", "https"})
_DEFAULT_PORTS: Final = {"http": 80, "https": 443}


class _SafeRedirectHandler(HTTPRedirectHandler):
    """Strip credentials on cross-origin redirects and reject non-HTTP(S) schemes.

    Follows typical HTTP client standards: sensitive headers are removed when
    the redirect target's origin differs from the request's. Custom headers
    are not treated as sensitive.
    """

    @override
    def redirect_request(
        self,
        req: Request,
        fp: Any,
        code: int,
        msg: str,
        headers: Any,
        newurl: str,
    ) -> Request | None:
        """Validate the redirect target and strip sensitive headers cross-origin."""
        redirected = super().redirect_request(req, fp, code, msg, headers, newurl)
        if redirected is None:
            return None

        old_parts = urlsplit(req.full_url)
        new_parts = urlsplit(redirected.full_url)

        if new_parts.scheme.lower() not in _HTTP_SCHEMES:
            raise HTTPError(
                req.full_url,
                code,
                f"refusing redirect to non-HTTP(S) scheme: {new_parts.scheme or '<missing>'}",
                headers,
                fp,
            )

        if _origin_changed(old_parts, new_parts):
            for name in list(redirected.headers):
                if name.lower() in _SENSITIVE_HEADERS:
                    del redirected.headers[name]

        return redirected


def _origin_changed(old: SplitResult, new: SplitResult) -> bool:
    """Return whether the redirect target's origin differs from the request's.

    An HTTP→HTTPS upgrade on the same host with standard ports is not
    considered an origin change.
    """
    if old.hostname != new.hostname:
        return True
    old_scheme = old.scheme.lower()
    new_scheme = new.scheme.lower()
    old_port = old.port or _DEFAULT_PORTS.get(old_scheme)
    new_port = new.port or _DEFAULT_PORTS.get(new_scheme)
    if old_scheme == new_scheme:
        return old_port != new_port
    if old_scheme == "http" and new_scheme == "https":
        return (old_port, new_port) != (80, 443)
    return True


def open_url(
    url: str, *, headers: Mapping[str, str], timeout: float, validate_certs: bool = True, label: str, context: str
) -> Any:
    """Open a GET request and translate transport errors into task failures.

    ``HTTPError`` is re-raised unchanged so callers can format protocol-specific
    responses such as GitHub rate limits.
    """
    # Keep the opener's default User-Agent header (Python-urllib/<version>).
    opener = build_opener(
        HTTPSHandler(context=_ssl_context(validate_certs=validate_certs)),
        _SafeRedirectHandler(),
    )
    request = Request(url, headers=dict(headers), method="GET")
    try:
        return opener.open(request, timeout=timeout)
    except HTTPError:
        raise
    except URLError as exc:
        if isinstance(exc.reason, TimeoutError):
            raise TaskFailed(f"{label} request timed out after {timeout:g}s for {context}") from exc
        raise TaskFailed(f"{label} request failed for {context}: {exc.reason}") from exc
    except TimeoutError as exc:
        raise TaskFailed(f"{label} request timed out after {timeout:g}s for {context}") from exc
    except (OSError, http.client.HTTPException) as exc:
        raise TaskFailed(f"{label} request failed for {context}: {exc}") from exc
    except ValueError as exc:
        raise TaskFailed(f"invalid {label} request for {context}: {exc}") from exc


def read_response(
    response: Any,
    sink: BinaryIO,
    *,
    max_bytes: int | None,
    label: str,
    context: str,
    on_chunk: Callable[[bytes], None] | None = None,
) -> None:
    """Read a response into ``sink``, enforcing size and length checks."""
    content_length = _content_length(response)
    if max_bytes is not None and content_length is not None and content_length > max_bytes:
        raise TaskFailed(f"{label} exceeds max_bytes ({content_length} > {max_bytes}): {context}")

    total = 0
    while True:
        try:
            chunk = response.read(CHUNK_SIZE)
        except TimeoutError as exc:
            raise TaskFailed(f"{label} timed out while reading: {context}") from exc
        except http.client.IncompleteRead as exc:
            raise TaskFailed(f"incomplete {label} for {context}: {exc}") from exc
        except (OSError, http.client.HTTPException) as exc:
            raise TaskFailed(f"{label} failed for {context}: {exc}") from exc
        if not chunk:
            break
        total += len(chunk)
        if max_bytes is not None and total > max_bytes:
            raise TaskFailed(f"{label} exceeds max_bytes ({max_bytes}): {context}")
        try:
            sink.write(chunk)
        except OSError as exc:
            raise TaskFailed(f"could not write {label} for {context}: {exc}") from exc
        if on_chunk is not None:
            on_chunk(chunk)

    if content_length is not None and total != content_length:
        raise TaskFailed(f"incomplete {label} for {context}: expected {content_length} bytes, got {total}")


def read_bytes(response: Any, *, max_bytes: int | None, label: str, context: str) -> bytes:
    """Read a response body into memory, enforcing an optional size limit."""
    buffer = io.BytesIO()
    read_response(
        response,
        buffer,
        max_bytes=max_bytes,
        label=label,
        context=context,
    )
    return buffer.getvalue()


@cache
def _ssl_context(*, validate_certs: bool) -> ssl.SSLContext:
    """Return a reusable SSL context for the requested certificate policy."""
    if validate_certs:
        return ssl.create_default_context()
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    context.check_hostname = False
    context.verify_mode = ssl.CERT_NONE
    return context


def _content_length(response: Any) -> int | None:
    value = response.headers.get("Content-Length")
    if value is None:
        return None
    try:
        length = int(value)
    except ValueError:
        return None
    return length if length >= 0 else None
