"""A loopback proxy that moves images out of tool results into a following user message.

Some OpenAI-compatible endpoints (AWS Bedrock) reject an image inside a ``role: tool``
message with HTTP 400. :func:`move_tool_images` rewrites a chat-completions body so each
such tool message keeps only its text, and one user message after the run of tool
messages carries the images. :class:`ToolImageProxy` serves that rewrite on
``127.0.0.1`` for a CLI that cannot be told to do it itself: every other request, and
every body with nothing to move, is forwarded byte for byte, and the response streams
back unchanged. Header values are never logged.

Rationale: .claude/notes/agents.md § Grok Build
"""

from __future__ import annotations

import contextlib
import http.client
import json
import logging
import socket
import threading
import urllib.error
import urllib.request
from collections.abc import Callable
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, cast
from urllib.parse import urlsplit


logger = logging.getLogger(__name__)

IMAGE_NOTE = "(image attached in the next message)"

_THREAD_NAME = "grok-tool-image-proxy"
_CHUNK_BYTES = 65536
_STOP_JOIN_SECONDS = 5.0
_CHAT_PATH_SUFFIX = "/chat/completions"
_BODYLESS_STATUSES = frozenset({204, 304})
_UPSTREAM_ERRORS = (OSError, http.client.HTTPException)
_HOP_BY_HOP = frozenset(
    {
        "connection",
        "keep-alive",
        "proxy-authorization",
        "proxy-connection",
        "te",
        "trailer",
        "transfer-encoding",
        "upgrade",
        "host",
        "content-length",
    }
)


def _is_image(part: object) -> bool:
    return isinstance(part, dict) and part.get("type") == "image_url"


def _with_note(parts: list[Any]) -> list[Any]:
    """``parts`` with the note appended to its last text part, or added as a text part."""
    for index in range(len(parts) - 1, -1, -1):
        part = parts[index]
        if isinstance(part, dict) and part.get("type") == "text" and isinstance(part.get("text"), str):
            return [*parts[:index], {**part, "text": f"{part['text']} {IMAGE_NOTE}"}, *parts[index + 1 :]]
    return [*parts, {"type": "text", "text": IMAGE_NOTE}]


def _user_message(images: list[tuple[object, dict[str, Any]]]) -> dict[str, Any]:
    content: list[dict[str, Any]] = []
    for call_id, image in images:
        content.append({"type": "text", "text": f"Image returned by tool call {call_id}:"})
        content.append(image)
    return {"role": "user", "content": content}


def move_tool_images(body: dict[str, Any]) -> dict[str, Any] | None:
    """The body with tool-result images moved into user messages; ``None`` when nothing moved.

    After each run of consecutive ``role: tool`` messages that holds an image, one user
    message is inserted with a label and the image per moved image, in order. The input
    is not mutated, and equal inputs give equal outputs (the prompt-cache prefix stays stable).
    """
    messages = body.get("messages")
    if not isinstance(messages, list):
        return None
    out: list[Any] = []
    pending: list[tuple[object, dict[str, Any]]] = []
    moved = False
    for message in messages:
        is_tool = isinstance(message, dict) and message.get("role") == "tool"
        if pending and not is_tool:
            out.append(_user_message(pending))
            pending = []
        content = message.get("content") if is_tool else None
        if isinstance(content, list) and any(_is_image(part) for part in content):
            kept = [part for part in content if not _is_image(part)]
            out.append({**message, "content": _with_note(kept)})
            pending.extend((message.get("tool_call_id"), part) for part in content if _is_image(part))
            moved = True
            continue
        out.append(message)
    if pending:
        out.append(_user_message(pending))
    return {**body, "messages": out} if moved else None


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """Hand a redirect back to the client as is, instead of following it with the client's headers."""

    def redirect_request(self, *_args: Any, **_kwargs: Any) -> None:
        return None


class _ProxyServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = False

    def __init__(self, origin: str, upstream_timeout: float) -> None:
        super().__init__(("127.0.0.1", 0), _ProxyHandler)
        self.origin = origin
        self.upstream_timeout = upstream_timeout
        self.opener = urllib.request.build_opener(_NoRedirect)
        self.rewritten = 0
        self.warned_encoding = False
        self.lock = threading.Lock()
        self.connections: set[socket.socket] = set()
        self.closing = False

    def track(self, connection: socket.socket) -> None:
        """Remember an open client connection; one that arrives after :meth:`close_connections` is ended."""
        with self.lock:
            if not self.closing:
                self.connections.add(connection)
                return
        _end(connection)

    def close_connections(self) -> None:
        """End every client connection still open, so idle keep-alive handler threads return."""
        with self.lock:
            self.closing = True
            connections = list(self.connections)
        for connection in connections:
            _end(connection)


def _end(connection: socket.socket) -> None:
    with contextlib.suppress(OSError):
        connection.shutdown(socket.SHUT_RDWR)


class _ProxyHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    @property
    def proxy(self) -> _ProxyServer:
        return cast(_ProxyServer, self.server)

    def setup(self) -> None:
        super().setup()
        self.proxy.track(self.connection)

    def finish(self) -> None:
        with self.proxy.lock:
            self.proxy.connections.discard(self.connection)
        super().finish()

    def do_GET(self) -> None:
        self._forward()

    def do_POST(self) -> None:
        self._forward()

    def log_message(self, format: str, *args: Any) -> None:
        logger.debug("tool-image proxy: %s", format % args)

    def _forward(self) -> None:
        if not self.path.startswith("/"):
            self.send_error(400, "origin-form request target required")
            return
        body = self._read_body()
        if body is None:
            return
        request = urllib.request.Request(
            self.proxy.origin + self.path,
            data=self._rewrite(body) if body or self.command == "POST" else None,
            headers=self._forwarded_headers(),
            method=self.command,
        )
        try:
            upstream = self.proxy.opener.open(request, timeout=self.proxy.upstream_timeout)
        except urllib.error.HTTPError as error:
            upstream = error
        except _UPSTREAM_ERRORS as error:
            reason = type(error).__name__
            logger.warning("tool-image proxy: upstream request failed: %s", reason)
            self._answer_client(lambda: self._send_bad_gateway(reason))
            return
        with upstream:
            self._answer_client(lambda: self._relay(upstream))

    def _answer_client(self, send: Callable[[], None]) -> None:
        """Run ``send``; a client that went away only ends this connection."""
        try:
            send()
        except OSError as error:
            logger.debug("tool-image proxy: the client went away: %s", type(error).__name__)
            self.close_connection = True

    def _forwarded_headers(self) -> dict[str, str]:
        """The client's end-to-end headers; a repeated header is joined into one comma-separated value."""
        headers: dict[str, str] = {}
        for key, value in self.headers.items():
            if key.lower() not in _HOP_BY_HOP:
                name = key.capitalize()
                headers[name] = f"{headers[name]}, {value}" if name in headers else value
        return headers

    def _read_body(self) -> bytes | None:
        """The request body, or ``None`` after an error response was sent."""
        if self.headers.get("Transfer-Encoding") is not None:
            logger.warning("tool-image proxy: request body with Transfer-Encoding; answered 411")
            self.send_error(411)
            return None
        length = self.headers.get("Content-Length")
        if length is None:
            return b""
        try:
            size = int(length)
        except ValueError:
            size = -1
        if size < 0:
            self.send_error(400, "invalid Content-Length")
            return None
        body = self.rfile.read(size)
        if len(body) != size:
            logger.debug("tool-image proxy: the client closed before its Content-Length; not forwarded")
            self.close_connection = True
            return None
        return body

    def _rewrite(self, body: bytes) -> bytes:
        if self.command != "POST" or not self.path.split("?", 1)[0].endswith(_CHAT_PATH_SUFFIX):
            return body
        encoding = self.headers.get("Content-Encoding")
        if encoding:
            with self.proxy.lock:
                first = not self.proxy.warned_encoding
                self.proxy.warned_encoding = True
            if first:
                logger.warning("tool-image proxy: request body is %s-encoded; tool images are not moved", encoding)
            return body
        try:
            parsed = json.loads(body)
        except (UnicodeDecodeError, json.JSONDecodeError):
            return body
        moved = move_tool_images(parsed) if isinstance(parsed, dict) else None
        if moved is None:
            return body
        with self.proxy.lock:
            self.proxy.rewritten += 1
        return json.dumps(moved, ensure_ascii=False, separators=(",", ":")).encode("utf-8")

    def _relay(self, upstream: Any) -> None:
        """Relay status, headers and body re-framed as chunks; a body cut short ends without the last chunk."""
        status = upstream.status
        self.send_response_only(status)
        for key, value in upstream.headers.items():
            if key.lower() not in _HOP_BY_HOP:
                self.send_header(key, value)
        if status < 200 or status in _BODYLESS_STATUSES:
            self.end_headers()
            return
        self.send_header("Transfer-Encoding", "chunked")
        self.end_headers()
        read = getattr(upstream, "read1", upstream.read)
        while True:
            try:
                chunk = read(_CHUNK_BYTES)
            except _UPSTREAM_ERRORS as error:
                logger.warning("tool-image proxy: upstream response broke off: %s", type(error).__name__)
                self.close_connection = True
                return
            if not chunk:
                break
            self.wfile.write(b"%x\r\n%s\r\n" % (len(chunk), chunk))
            self.wfile.flush()
        if getattr(upstream, "length", None):
            logger.warning("tool-image proxy: upstream response ended before its Content-Length")
            self.close_connection = True
            return
        self.wfile.write(b"0\r\n\r\n")
        self.wfile.flush()

    def _send_bad_gateway(self, reason: str) -> None:
        message = f"grok-build tool-image proxy: upstream request failed: {reason}"
        payload = json.dumps({"error": {"message": message}}).encode("utf-8")
        self.send_response_only(502)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)
        self.wfile.flush()


class ToolImageProxy:
    """A :func:`move_tool_images` proxy on ``127.0.0.1``, served from a daemon thread."""

    def __init__(self, upstream_base_url: str, *, upstream_timeout: float) -> None:
        parts = urlsplit(upstream_base_url)
        self._origin = f"{parts.scheme}://{parts.netloc}"
        self._path = parts.path
        self._upstream_timeout = upstream_timeout
        self._server: _ProxyServer | None = None
        self._thread: threading.Thread | None = None
        self._rewritten_before_stop = 0

    def start(self) -> str:
        """Bind a free loopback port, start serving, and return the local base URL (upstream path kept)."""
        self.stop()
        self._rewritten_before_stop = 0
        server = _ProxyServer(self._origin, self._upstream_timeout)
        thread = threading.Thread(target=server.serve_forever, name=_THREAD_NAME, daemon=True)
        thread.start()
        self._server, self._thread = server, thread
        return f"http://127.0.0.1:{server.server_address[1]}{self._path}"

    def stop(self) -> None:
        """Stop serving and release the port. Idempotent; a no-op before :meth:`start`."""
        server, thread = self._server, self._thread
        self._server = self._thread = None
        if server is None:
            return
        server.shutdown()
        server.server_close()
        server.close_connections()
        self._rewritten_before_stop = server.rewritten
        if thread is not None:
            thread.join(timeout=_STOP_JOIN_SECONDS)

    @property
    def rewritten_requests(self) -> int:
        """How many request bodies had images moved since the last :meth:`start`; kept after :meth:`stop`."""
        return self._server.rewritten if self._server is not None else self._rewritten_before_stop
