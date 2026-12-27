import gzip
import hashlib
import http.server
import stat
import zlib

import pytest

from kitup.errors import TaskFailed
from kitup.modules import download

from .helpers import make_context, serve_http

try:
    from compression import zstd
except ImportError:  # pragma: no cover - Python builds without zstd support
    zstd = None  # type: ignore[assignment]

_ACCEPT_ENCODING = "gzip, deflate, zstd" if zstd is not None else "gzip, deflate"
_ENCODINGS = [("gzip", gzip.compress), ("deflate", zlib.compress)]
if zstd is not None:
    _ENCODINGS.append(("zstd", zstd.compress))


class ServerState:
    def __init__(self) -> None:
        self.payload = b"downloaded\n"
        self.requests = 0
        self.headers: list[dict[str, str]] = []


def sent_header(state: ServerState, name: str) -> str | None:
    for key, value in state.headers[-1].items():
        if key.lower() == name.lower():
            return value
    return None


@pytest.fixture
def http_server(monkeypatch):
    monkeypatch.setenv("NO_PROXY", "127.0.0.1")
    monkeypatch.setenv("no_proxy", "127.0.0.1")
    state = ServerState()

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            state.requests += 1
            state.headers.append(dict(self.headers.items()))
            if self.path == "/missing":
                self.send_error(404, "Not Found")
                return
            if self.path == "/truncated":
                body = b"short"
                self.send_response(200)
                self.send_header("Content-Length", "100")
                self.end_headers()
                self.wfile.write(body)
                return
            if self.path == "/brotli":
                self.send_response(200)
                self.send_header("Content-Encoding", "br")
                self.send_header("Content-Length", str(len(state.payload)))
                self.end_headers()
                self.wfile.write(state.payload)
                return
            if self.path == "/truncated-gzip":
                body = gzip.compress(state.payload)[:-5]
                self.send_response(200)
                self.send_header("Content-Encoding", "gzip")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            if self.path == "/bomb":
                # 4 MiB of zeros compresses to a few KiB.
                body = gzip.compress(b"\0" * (4 * 1024 * 1024))
                self.send_response(200)
                self.send_header("Content-Encoding", "gzip")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            compressed = {f"/{encoding}": (encoding, compress) for encoding, compress in _ENCODINGS}
            if self.path in compressed:
                encoding, compress = compressed[self.path]
                body = compress(state.payload)
                self.send_response(200)
                self.send_header("Content-Encoding", encoding)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return

            body = state.payload
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format: str, *args: object) -> None:
            pass

    with serve_http(Handler) as base:
        yield state, base


def test_to_file_downloads_and_is_idempotent(tmp_path, http_server):
    state, base = http_server
    target = tmp_path / "file.txt"
    ctx = make_context(tmp_path)

    result = download.to_file(f"{base}/file.txt", target)

    assert target.read_bytes() == state.payload
    assert stat.S_IMODE(target.stat().st_mode) == 0o644
    assert state.requests == 1
    assert len(ctx.changes) == 1
    assert isinstance(result, download.ToFileResult)
    assert result.action == "download.to_file"
    assert sent_header(state, "Accept-Encoding") == _ACCEPT_ENCODING
    assert result.url == f"{base}/file.txt"
    assert result.dest == str(target)
    assert result.checksum_dest == f"sha256:{hashlib.sha256(state.payload).hexdigest()}"
    assert result.duration >= 0
    assert result.size == len(state.payload)
    assert not hasattr(result, "path")
    assert not hasattr(result, "checksum")

    second = make_context(tmp_path)
    download.to_file(f"{base}/file.txt", target)

    assert state.requests == 1
    assert second.changes == []
    assert isinstance(second.calls[0], download.ToFileResult)
    assert second.calls[0].summary == f"ensure download {base}/file.txt -> {target}"
    assert second.calls[0].dest == str(target)
    assert second.calls[0].checksum_dest is None
    assert second.calls[0].duration == 0.0
    assert second.calls[0].size == len(state.payload)


def test_to_file_decodes_content_encoding(tmp_path, http_server):
    state, base = http_server
    checksum = f"sha256:{hashlib.sha256(state.payload).hexdigest()}"

    # Checksums are verified against the decoded content for every encoding.
    for encoding, _ in _ENCODINGS:
        path = f"/{encoding}"
        target = tmp_path / f"{encoding}.txt"

        make_context(tmp_path)
        result = download.to_file(f"{base}{path}", target, checksum=checksum)

        assert target.read_bytes() == state.payload
        assert result.checksum_dest == checksum
        assert result.size == len(state.payload)


def test_to_file_force_refreshes_only_changed_content(tmp_path, http_server):
    state, base = http_server
    target = tmp_path / "file.txt"
    make_context(tmp_path)
    download.to_file(f"{base}/file.txt", target)

    same = make_context(tmp_path)
    download.to_file(f"{base}/file.txt", target, force=True)

    assert state.requests == 2
    assert same.changes == []
    assert same.calls[0].checksum_dest == f"sha256:{hashlib.sha256(state.payload).hexdigest()}"
    assert same.calls[0].duration >= 0
    assert same.calls[0].size == len(state.payload)

    state.payload = b"changed\n"
    changed = make_context(tmp_path)
    download.to_file(f"{base}/file.txt", target, force=True)

    assert state.requests == 3
    assert target.read_bytes() == b"changed\n"
    assert len(changed.changes) == 1


def test_to_file_checksum_controls_download(tmp_path, http_server):
    state, base = http_server
    checksum = f"sha256:{hashlib.sha256(state.payload).hexdigest()}"

    # A matching checksum skips the request entirely.
    target = tmp_path / "file.txt"
    target.write_bytes(state.payload)
    state.requests = 0
    ctx = make_context(tmp_path)

    download.to_file(f"{base}/file.txt", target, checksum=checksum)

    assert state.requests == 0
    assert ctx.changes == []
    assert ctx.calls[0].dest == str(target)
    assert ctx.calls[0].checksum_dest is None
    assert ctx.calls[0].size == len(state.payload)

    # A mismatch replaces the file.
    target.write_bytes(b"old\n")
    state.requests = 0
    ctx = make_context(tmp_path)

    download.to_file(f"{base}/file.txt", target, checksum=checksum)

    assert target.read_bytes() == state.payload
    assert state.requests == 1
    assert len(ctx.changes) == 1

    # A bad checksum fails without touching the destination.
    target.write_bytes(b"keep\n")
    state.requests = 0
    make_context(tmp_path)

    with pytest.raises(TaskFailed, match="checksum mismatch"):
        download.to_file(f"{base}/file.txt", target, checksum=f"sha256:{'0' * 64}")

    assert target.read_bytes() == b"keep\n"
    assert state.requests == 1


def test_to_file_dry_run_does_not_fetch_or_write(tmp_path, http_server):
    state, base = http_server
    target = tmp_path / "file.txt"
    ctx = make_context(tmp_path, dry_run=True)

    download.to_file(f"{base}/file.txt", target)

    assert state.requests == 0
    assert not target.exists()
    assert len(ctx.changes) == 1
    assert isinstance(ctx.changes[0], download.ToFileResult)
    assert ctx.changes[0].dest == str(target)
    assert ctx.changes[0].checksum_dest is None
    assert ctx.changes[0].duration == 0.0
    assert ctx.changes[0].size == 0

    # A missing parent is not created, and is not an error, in dry-run mode.
    nested = tmp_path / "missing" / "file.txt"
    ctx = make_context(tmp_path, dry_run=True)

    download.to_file(f"{base}/file.txt", nested)

    assert state.requests == 0
    assert not (tmp_path / "missing").exists()
    assert len(ctx.changes) == 1
    assert ctx.changes[0].changed


def test_to_file_uses_url_basename_for_directory_destination(tmp_path, http_server):
    state, base = http_server
    directory = tmp_path / "downloads"
    directory.mkdir()

    make_context(tmp_path)
    download.to_file(f"{base}/file.txt", directory)

    assert (directory / "file.txt").read_bytes() == state.payload


def test_to_file_rejects_http_and_payload_failures(tmp_path, http_server):
    _, base = http_server
    make_context(tmp_path)

    # Unsupported content encoding.
    unsupported = tmp_path / "unsupported.txt"
    with pytest.raises(TaskFailed, match="unsupported content encoding"):
        download.to_file(f"{base}/brotli", unsupported)
    assert not unsupported.exists()

    # Truncated compressed payload.
    truncated_compressed = tmp_path / "truncated-gzip.txt"
    with pytest.raises(TaskFailed, match=r"decompress|incomplete"):
        download.to_file(f"{base}/truncated-gzip", truncated_compressed)
    assert not truncated_compressed.exists()

    # HTTP error status.
    missing = tmp_path / "missing.txt"
    with pytest.raises(TaskFailed, match="HTTP 404"):
        download.to_file(f"{base}/missing", missing)
    assert not missing.exists()

    # Truncated response body.
    truncated = tmp_path / "truncated.txt"
    with pytest.raises(TaskFailed, match="incomplete download"):
        download.to_file(f"{base}/truncated", truncated)
    assert not truncated.exists()


def test_to_file_rejects_symlink_destination(tmp_path, http_server):
    state, base = http_server
    target = tmp_path / "target"
    target.write_bytes(b"keep\n")
    link = tmp_path / "link"
    link.symlink_to(target)

    with pytest.raises(TaskFailed, match="symlink"):
        make_context(tmp_path)
        download.to_file(f"{base}/file.txt", link)

    assert state.requests == 0
    assert link.is_symlink()
    assert target.read_bytes() == b"keep\n"


def test_to_file_reconciles_metadata_without_download(tmp_path, http_server):
    state, base = http_server
    target = tmp_path / "file.txt"
    target.write_bytes(state.payload)
    target.chmod(0o600)
    ctx = make_context(tmp_path)

    download.to_file(f"{base}/file.txt", target, mode=0o640)

    assert state.requests == 0
    assert stat.S_IMODE(target.stat().st_mode) == 0o640
    assert len(ctx.changes) == 1

    second = make_context(tmp_path)
    download.to_file(f"{base}/file.txt", target, mode=0o640)

    assert second.changes == []


def test_to_file_validates_arguments_without_fetching(tmp_path, http_server):
    state, base = http_server
    target = tmp_path / "file.txt"
    make_context(tmp_path)

    with pytest.raises(TaskFailed, match="URL must not be empty"):
        download.to_file("", target)
    with pytest.raises(TaskFailed, match="only http and https"):
        download.to_file("file:///tmp/source", target)
    with pytest.raises(TaskFailed, match="algorithm:digest"):
        download.to_file(f"{base}/file.txt", target, checksum="sha256")
    with pytest.raises(TaskFailed, match="timeout"):
        download.to_file(f"{base}/file.txt", target, timeout=0)
    with pytest.raises(TaskFailed, match="header"):
        download.to_file(f"{base}/file.txt", target, headers={"X-Test": "a\nb"})
    with pytest.raises(TaskFailed, match="mode"):
        download.to_file(f"{base}/file.txt", target, mode=True)

    assert state.requests == 0


def test_to_file_creates_new_files_with_the_requested_mode(tmp_path, http_server):
    state, base = http_server
    target = tmp_path / "file.txt"

    make_context(tmp_path)
    download.to_file(f"{base}/file.txt", target, mode=0o600)

    assert target.read_bytes() == state.payload
    assert stat.S_IMODE(target.stat().st_mode) == 0o600


def test_to_bytes_returns_content_and_verifies_checksum(tmp_path, http_server):
    state, base = http_server
    ctx = make_context(tmp_path)
    checksum = f"sha256:{hashlib.sha256(state.payload).hexdigest()}"

    content = download.to_bytes(f"{base}/file.txt", checksum=checksum)

    assert content == state.payload
    assert state.requests == 1
    assert sent_header(state, "Accept-Encoding") == _ACCEPT_ENCODING
    assert ctx.changes == []
    assert ctx.calls == []


def test_to_bytes_enforces_max_bytes(tmp_path, http_server):
    _, base = http_server

    with pytest.raises(TaskFailed, match="max_bytes"):
        make_context(tmp_path)
        download.to_bytes(f"{base}/file.txt", max_bytes=4)

    # The bomb is rejected at the limit without materializing the whole payload.
    with pytest.raises(TaskFailed, match="max_bytes"):
        make_context(tmp_path)
        download.to_bytes(f"{base}/bomb", max_bytes=1024 * 1024)


def test_to_file_reassembles_large_compressed_payload(tmp_path, http_server):
    _, base = http_server
    target = tmp_path / "bomb.bin"
    make_context(tmp_path)

    result = download.to_file(f"{base}/bomb", target)

    assert target.stat().st_size == 4 * 1024 * 1024
    assert result.size == 4 * 1024 * 1024


class _StubResponse:
    def __init__(self, body: bytes, encoding: str) -> None:
        self._body = body
        self._offset = 0
        self.headers = {"Content-Encoding": encoding}

    def read(self, size: int = -1) -> bytes:
        if size < 0:
            size = len(self._body) - self._offset
        chunk = self._body[self._offset : self._offset + size]
        self._offset += len(chunk)
        return chunk


@pytest.mark.parametrize(("encoding", "compress"), _ENCODINGS)
def test_decoded_response_read_bounds_each_chunk(encoding, compress):
    payload = b"abc123" * 100_000
    body = compress(payload)
    assert len(body) < len(payload) // 100

    response = _StubResponse(body, encoding)
    decoded = download._DecodedResponse(response, download._decoder_for(response))

    chunks = []
    while True:
        chunk = decoded.read(1024)
        assert len(chunk) <= 1024
        if not chunk:
            break
        chunks.append(chunk)
    assert b"".join(chunks) == payload


@pytest.mark.skipif(zstd is None, reason="serving a zstd response requires compression.zstd")
def test_zstd_encoding_without_zstd_support_raises_clearly(tmp_path, http_server, monkeypatch):
    _, base = http_server
    monkeypatch.setattr(download, "zstd", None)
    make_context(tmp_path)

    with pytest.raises(TaskFailed, match="zstd content encoding is not available"):
        download.to_file(f"{base}/zstd", tmp_path / "file.txt")

    assert not (tmp_path / "file.txt").exists()
