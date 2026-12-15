"""The tool-image proxy: the pure body rewrite and the loopback server against a fake upstream."""

from __future__ import annotations

import copy
import gzip
import http.client
import json
import logging
import socket
import sys
import threading
import time
from collections.abc import Callable, Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

import pytest

from coder_eval.agents._tool_image_proxy import IMAGE_NOTE, ToolImageProxy, _ProxyServer, move_tool_images


IMAGE = {"type": "image_url", "image_url": {"url": "data:image/png;base64,iVBORw0KGgo="}}
IMAGE_2 = {"type": "image_url", "image_url": {"url": "data:image/png;base64,AAAA"}}
SENTINEL = "sk-proxy-sentinel-0123456789"


def _assistant(*call_ids: str) -> dict[str, Any]:
    return {
        "role": "assistant",
        "content": None,
        "tool_calls": [{"id": c, "type": "function", "function": {"name": "read_file"}} for c in call_ids],
    }


def _tool(call_id: str, content: Any) -> dict[str, Any]:
    return {"role": "tool", "tool_call_id": call_id, "content": content}


def _body(*messages: dict[str, Any]) -> dict[str, Any]:
    return {"model": "us.xai.grok-4.7", "stream": True, "messages": [{"role": "user", "content": "go"}, *messages]}


class TestMoveToolImages:
    def test_the_bedrock_failing_shape(self) -> None:
        tool = _tool("call_2fc0", [{"type": "text", "text": "Read image file: /w/code.png"}, IMAGE])
        body = _body(_assistant("call_2fc0"), tool)
        moved = move_tool_images(body)
        assert moved is not None
        assert moved["messages"][2] == _tool(
            "call_2fc0", [{"type": "text", "text": f"Read image file: /w/code.png {IMAGE_NOTE}"}]
        )
        assert moved["messages"][3] == {
            "role": "user",
            "content": [{"type": "text", "text": "Image returned by tool call call_2fc0:"}, IMAGE],
        }
        assert len(moved["messages"]) == 4
        assert {k: v for k, v in moved.items() if k != "messages"} == {"model": "us.xai.grok-4.7", "stream": True}

    def test_several_calls_in_one_run_share_one_user_message(self) -> None:
        text_tool = _tool("c2", "plain text result")
        body = _body(
            _assistant("c1", "c2", "c3"),
            _tool("c1", [{"type": "text", "text": "img one"}, IMAGE]),
            text_tool,
            _tool("c3", [IMAGE_2]),
        )
        moved = move_tool_images(body)
        assert moved is not None
        roles = [m["role"] for m in moved["messages"]]
        assert roles == ["user", "assistant", "tool", "tool", "tool", "user"]
        assert moved["messages"][3] == text_tool
        assert moved["messages"][4]["content"] == [{"type": "text", "text": IMAGE_NOTE}]
        assert moved["messages"][5]["content"] == [
            {"type": "text", "text": "Image returned by tool call c1:"},
            IMAGE,
            {"type": "text", "text": "Image returned by tool call c3:"},
            IMAGE_2,
        ]

    def test_two_runs_get_one_user_message_each_in_place(self) -> None:
        body = _body(
            _assistant("a"),
            _tool("a", [IMAGE]),
            _assistant("b"),
            _tool("b", [IMAGE_2]),
        )
        moved = move_tool_images(body)
        assert moved is not None
        roles = [m["role"] for m in moved["messages"]]
        assert roles == ["user", "assistant", "tool", "user", "assistant", "tool", "user"]
        assert moved["messages"][3]["content"][1] == IMAGE
        assert moved["messages"][6]["content"][1] == IMAGE_2

    def test_non_image_parts_keep_their_order(self) -> None:
        parts = [{"type": "text", "text": "a"}, IMAGE, {"type": "text", "text": "b"}, {"type": "other", "x": 1}]
        moved = move_tool_images(_body(_assistant("c"), _tool("c", parts)))
        assert moved is not None
        assert moved["messages"][2]["content"] == [
            {"type": "text", "text": "a"},
            {"type": "text", "text": f"b {IMAGE_NOTE}"},
            {"type": "other", "x": 1},
        ]

    def test_nothing_to_move_returns_none_and_never_mutates(self) -> None:
        body = _body(_assistant("c"), _tool("c", "text"), _tool("d", [{"type": "text", "text": "t"}]))
        snapshot = copy.deepcopy(body)
        assert move_tool_images(body) is None
        assert body == snapshot

    def test_the_input_is_not_mutated_when_images_move(self) -> None:
        body = _body(_assistant("c"), _tool("c", [{"type": "text", "text": "t"}, IMAGE]))
        snapshot = copy.deepcopy(body)
        assert move_tool_images(body) is not None
        assert body == snapshot

    def test_deterministic(self) -> None:
        body = _body(_assistant("c"), _tool("c", [IMAGE]))
        assert move_tool_images(copy.deepcopy(body)) == move_tool_images(body)

    @pytest.mark.parametrize("messages", [None, "x", {"role": "tool"}])
    def test_no_message_list_returns_none(self, messages: Any) -> None:
        assert move_tool_images({"messages": messages}) is None
        assert move_tool_images({}) is None

    def test_an_image_in_a_user_message_stays(self) -> None:
        assert move_tool_images(_body({"role": "user", "content": [IMAGE]})) is None


class _Upstream:
    """A plain-http fake endpoint on 127.0.0.1 that records requests and answers via ``respond``."""

    def __init__(self, respond: Callable[[BaseHTTPRequestHandler, bytes], None]) -> None:
        self.requests: list[dict[str, Any]] = []
        upstream = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def _handle(self) -> None:
                body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
                upstream.requests.append(
                    {"method": self.command, "path": self.path, "headers": dict(self.headers.items()), "body": body}
                )
                respond(self, body)

            def do_GET(self) -> None:
                self._handle()

            def do_POST(self) -> None:
                self._handle()

            def log_message(self, *_args: Any) -> None:
                return None

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.server.daemon_threads = True
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.base_url = f"http://127.0.0.1:{self.server.server_address[1]}/openai/v1"

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()


def _json_reply(status: int, payload: bytes, headers: dict[str, str] | None = None):
    def respond(handler: BaseHTTPRequestHandler, _body: bytes) -> None:
        handler.send_response(status)
        for key, value in (headers or {"Content-Type": "application/json"}).items():
            handler.send_header(key, value)
        handler.send_header("Content-Length", str(len(payload)))
        handler.end_headers()
        handler.wfile.write(payload)

    return respond


@pytest.fixture(autouse=True)
def _no_env_proxy(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ("HTTPS_PROXY", "HTTP_PROXY", "ALL_PROXY", "https_proxy", "http_proxy", "all_proxy"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("NO_PROXY", "127.0.0.1,localhost")


@pytest.fixture(autouse=True)
def handler_errors(monkeypatch: pytest.MonkeyPatch) -> Iterator[list[str]]:
    """Every exception that escaped a proxy handler thread; the test fails if any did."""
    errors: list[str] = []

    def record(_self: Any, _request: Any, _address: Any) -> None:
        errors.append(repr(sys.exc_info()[1]))

    monkeypatch.setattr(_ProxyServer, "handle_error", record)
    monkeypatch.setattr(threading, "excepthook", lambda args: errors.append(repr(args.exc_value)))
    yield errors
    assert errors == [], f"an exception escaped a proxy thread: {errors}"


class _RawUpstream:
    """A TCP endpoint on 127.0.0.1 that reads one request head and answers with ``reply`` raw bytes."""

    def __init__(self, reply: bytes) -> None:
        self.sock = socket.socket()
        self.sock.bind(("127.0.0.1", 0))
        self.sock.listen()
        self.reply = reply
        self.heads: list[bytes] = []
        self.thread = threading.Thread(target=self._serve, daemon=True)
        self.thread.start()
        self.base_url = f"http://127.0.0.1:{self.sock.getsockname()[1]}/v1"

    def _serve(self) -> None:
        conn, _ = self.sock.accept()
        with conn:
            data = b""
            while b"\r\n\r\n" not in data:
                chunk = conn.recv(65536)
                if not chunk:
                    return
                data += chunk
            head, _, body = data.partition(b"\r\n\r\n")
            self.heads.append(head)
            length = next(
                (
                    int(line.split(b":", 1)[1])
                    for line in head.split(b"\r\n")
                    if line.lower().startswith(b"content-length:")
                ),
                0,
            )
            while len(body) < length and (chunk := conn.recv(65536)):
                body += chunk
            conn.sendall(self.reply)

    def close(self) -> None:
        self.sock.close()


@pytest.fixture
def raw_proxy() -> Iterator[Callable[[bytes], str]]:
    opened: list[tuple[_RawUpstream, ToolImageProxy]] = []

    def _raw(reply: bytes) -> str:
        upstream = _RawUpstream(reply)
        proxy = ToolImageProxy.start(upstream.base_url, upstream_timeout=5)
        opened.append((upstream, proxy))
        return proxy.url

    yield _raw
    for upstream, proxy in opened:
        proxy.stop()
        upstream.close()


def _port(local: str) -> int:
    return int(local.split(":")[2].split("/")[0])


@pytest.fixture
def serve() -> Iterator[Callable[..., tuple[_Upstream, ToolImageProxy, str]]]:
    opened: list[tuple[_Upstream, ToolImageProxy]] = []

    def _serve(respond: Callable[[BaseHTTPRequestHandler, bytes], None]) -> tuple[_Upstream, ToolImageProxy, str]:
        upstream = _Upstream(respond)
        proxy = ToolImageProxy.start(upstream.base_url, upstream_timeout=10)
        opened.append((upstream, proxy))
        return upstream, proxy, proxy.url

    yield _serve
    for upstream, proxy in opened:
        proxy.stop()
        upstream.close()


def _request(
    local: str, method: str, path: str, body: bytes | None = None, headers: dict[str, str] | None = None
) -> http.client.HTTPResponse:
    port = int(local.split(":")[2].split("/")[0])
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
    conn.request(method, path, body=body, headers=headers or {})
    return conn.getresponse()


class TestToolImageProxy:
    def test_start_returns_a_loopback_url_with_the_upstream_path(self, serve) -> None:
        _upstream, _proxy, local = serve(_json_reply(200, b"{}"))
        assert local.startswith("http://127.0.0.1:")
        assert local.endswith("/openai/v1")

    def test_the_rewrite_reaches_upstream_and_the_reply_comes_back(self, serve) -> None:
        upstream, proxy, local = serve(_json_reply(200, b'{"ok":true}'))
        body = json.dumps(_body(_assistant("c"), _tool("c", [{"type": "text", "text": "t"}, IMAGE]))).encode()
        resp = _request(local, "POST", "/openai/v1/chat/completions", body, {"Content-Type": "application/json"})
        assert resp.status == 200
        assert resp.read() == b'{"ok":true}'
        sent = json.loads(upstream.requests[0]["body"])
        assert sent == move_tool_images(json.loads(body))
        assert upstream.requests[0]["path"] == "/openai/v1/chat/completions"
        assert proxy.stop() == 1
        assert proxy.stop() == 1

    @pytest.mark.parametrize(
        ("method", "path", "body"),
        [
            ("POST", "/openai/v1/chat/completions", json.dumps(_body(_tool("c", "x")), indent=3).encode()),
            ("POST", "/openai/v1/other", json.dumps(_body(_tool("c", [IMAGE]))).encode()),
            ("POST", "/openai/v1/chat/completions", b"not json at all"),
            ("POST", "/openai/v1/chat/completions", b"[1, 2]"),
            ("GET", "/", None),
        ],
    )
    def test_pass_through_is_byte_identical(self, serve, method, path, body) -> None:
        upstream, proxy, local = serve(_json_reply(404, b'{"error":"nope"}'))
        resp = _request(local, method, path, body)
        assert resp.status == 404
        assert resp.read() == b'{"error":"nope"}'
        assert upstream.requests[0]["method"] == method
        assert upstream.requests[0]["path"] == path
        assert upstream.requests[0]["body"] == (body or b"")
        assert proxy.stop() == 0

    def test_sse_is_relayed_chunk_by_chunk(self, serve) -> None:
        released = threading.Event()

        def respond(handler: BaseHTTPRequestHandler, _body: bytes) -> None:
            handler.send_response(200)
            handler.send_header("Content-Type", "text/event-stream")
            handler.send_header("Transfer-Encoding", "chunked")
            handler.end_headers()
            for chunk in (b"data: one\n\n", b"data: two\n\n"):
                handler.wfile.write(b"%x\r\n%s\r\n" % (len(chunk), chunk))
                handler.wfile.flush()
                if chunk.endswith(b"one\n\n"):
                    assert released.wait(10), "the client never saw the first chunk"
            handler.wfile.write(b"0\r\n\r\n")

        _upstream, _proxy, local = serve(respond)
        resp = _request(local, "POST", "/openai/v1/chat/completions", b"{}")
        assert resp.getheader("Content-Type") == "text/event-stream"
        first = b""
        while len(first) < len(b"data: one\n\n"):
            chunk = resp.read1(65536)
            assert chunk, "the stream ended before the first event"
            first += chunk
            assert b"data: one\n\n".startswith(first)
        released.set()
        assert resp.read() == b"data: two\n\n"

    def test_an_upstream_error_status_and_body_are_relayed(self, serve) -> None:
        error = b'{"error":{"message":"Unsupported parameter","code":"unsupported_parameter"}}'
        _upstream, _proxy, local = serve(_json_reply(400, error))
        resp = _request(local, "POST", "/openai/v1/chat/completions", b"{}")
        assert resp.status == 400
        assert resp.read() == error

    def test_a_redirect_is_not_followed(self, serve) -> None:
        upstream, _proxy, local = serve(_json_reply(302, b"", {"Location": "http://127.0.0.1:1/elsewhere"}))
        resp = _request(local, "GET", "/openai/v1/models")
        assert resp.status == 302
        assert resp.getheader("Location") == "http://127.0.0.1:1/elsewhere"
        resp.read()
        assert len(upstream.requests) == 1

    def test_an_unreachable_upstream_is_a_502(self) -> None:
        with socket.socket() as reserved:
            reserved.bind(("127.0.0.1", 0))
            port = reserved.getsockname()[1]
            proxy = ToolImageProxy.start(f"http://127.0.0.1:{port}/v1", upstream_timeout=1)
            local = proxy.url
            try:
                resp = _request(local, "POST", "/v1/chat/completions", b"{}")
                assert resp.status == 502
                payload = json.loads(resp.read())
                assert "upstream request failed: URLError: " in payload["error"]["message"]
                assert str(port) not in payload["error"]["message"]
            finally:
                proxy.stop()

    def test_auth_passes_through_and_is_never_logged(self, serve, caplog) -> None:
        caplog.set_level(logging.DEBUG)
        upstream, _proxy, local = serve(_json_reply(200, b"{}"))
        body = json.dumps(_body(_assistant("c"), _tool("c", [IMAGE]))).encode()
        headers = {"Authorization": f"Bearer {SENTINEL}", "Accept-Encoding": "gzip, br"}
        _request(local, "POST", "/openai/v1/chat/completions", body, headers).read()
        received = {k.lower(): v for k, v in upstream.requests[0]["headers"].items()}
        assert received["authorization"] == f"Bearer {SENTINEL}"
        assert received["accept-encoding"] == "gzip, br"
        assert SENTINEL not in caplog.text
        assert "iVBORw0KGgo" not in caplog.text

    def test_a_gzip_response_passes_through_encoded(self, serve) -> None:
        text = b'{"choices":[]}'
        _upstream, _proxy, local = serve(_json_reply(200, gzip.compress(text), {"Content-Encoding": "gzip"}))
        resp = _request(local, "POST", "/openai/v1/chat/completions", b"{}", {"Accept-Encoding": "gzip"})
        assert resp.getheader("Content-Encoding") == "gzip"
        assert gzip.decompress(resp.read()) == text

    def test_an_encoded_request_body_is_forwarded_unchanged(self, serve, caplog) -> None:
        upstream, proxy, local = serve(_json_reply(200, b"{}"))
        body = gzip.compress(json.dumps(_body(_tool("c", [IMAGE]))).encode())
        _request(local, "POST", "/openai/v1/chat/completions", body, {"Content-Encoding": "gzip"}).read()
        assert upstream.requests[0]["body"] == body
        assert proxy.stop() == 0
        assert "gzip-encoded" in caplog.text

    def test_a_chunked_request_body_is_refused_with_411(self, serve) -> None:
        upstream, _proxy, local = serve(_json_reply(200, b"{}"))
        raw = _raw_exchange(
            local,
            b"POST /openai/v1/chat/completions HTTP/1.1\r\nHost: x\r\nTransfer-Encoding: chunked\r\n\r\n"
            b"2\r\n{}\r\n0\r\n\r\n",
        )
        assert raw.startswith(b"HTTP/1.1 411")
        assert upstream.requests == []

    def test_stop_releases_the_port_and_the_thread(self) -> None:
        proxy = ToolImageProxy.start("http://127.0.0.1:9/v1", upstream_timeout=1)
        port = _port(proxy.url)
        assert proxy.stop() == 0
        assert proxy.stop() == 0
        assert not [t for t in threading.enumerate() if t.name == "tool-image-proxy"]
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", port))

    def test_a_truncated_upstream_body_is_not_relayed_as_complete(self, raw_proxy) -> None:
        local = raw_proxy(b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: 100\r\n\r\n0123456789")
        resp = _request(local, "POST", "/v1/chat/completions", b"{}")
        assert resp.status == 200
        with pytest.raises(http.client.IncompleteRead):
            resp.read()

    @pytest.mark.parametrize(
        "reply",
        [b"garbage\r\n\r\n", b"HTTP/1.1 200 OK\r\nX-Long: " + b"a" * 70000 + b"\r\n\r\n"],
        ids=["bad-status-line", "line-too-long"],
    )
    def test_a_malformed_upstream_response_is_a_502(self, raw_proxy, reply) -> None:
        local = raw_proxy(reply)
        resp = _request(local, "POST", "/v1/chat/completions", b"{}")
        assert resp.status == 502
        assert "upstream request failed" in json.loads(resp.read())["error"]["message"]

    def test_a_truncated_chunked_upstream_body_closes_the_connection(self, raw_proxy) -> None:
        local = raw_proxy(b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\na\r\n01234")
        resp = _request(local, "POST", "/v1/chat/completions", b"{}")
        assert resp.status == 200
        with pytest.raises(http.client.IncompleteRead):
            resp.read()

    @pytest.mark.parametrize("status", [204, 304])
    def test_a_bodyless_status_is_sent_without_body_framing(self, raw_proxy, status) -> None:
        local = raw_proxy(f'HTTP/1.1 {status} X\r\nETag: "e"\r\n\r\n'.encode())
        port = _port(local)
        with socket.create_connection(("127.0.0.1", port), timeout=10) as sock:
            sock.sendall(b"GET /v1/models HTTP/1.1\r\nHost: x\r\nConnection: close\r\n\r\n")
            raw = b""
            while chunk := sock.recv(65536):
                raw += chunk
        head, _, rest = raw.partition(b"\r\n\r\n")
        assert head.startswith(f"HTTP/1.1 {status}".encode())
        assert b"transfer-encoding" not in head.lower()
        assert b'ETag: "e"' in head
        assert rest == b""

    def test_repeated_request_headers_are_all_forwarded(self, serve) -> None:
        upstream, _proxy, local = serve(_json_reply(200, b"{}"))
        with socket.create_connection(("127.0.0.1", _port(local)), timeout=10) as sock:
            sock.sendall(
                b"GET /openai/v1/models HTTP/1.1\r\nHost: x\r\nX-Tag: a\r\nX-Tag: b\r\nConnection: close\r\n\r\n"
            )
            while sock.recv(65536):
                pass
        received = {k.lower(): v for k, v in upstream.requests[0]["headers"].items()}
        assert received["x-tag"] == "a, b"

    def test_stop_ends_idle_keep_alive_connections(self, serve) -> None:
        _upstream, proxy, local = serve(_json_reply(200, b"{}"))
        conn = http.client.HTTPConnection("127.0.0.1", _port(local), timeout=10)
        conn.request("GET", "/openai/v1/models")
        conn.getresponse().read()
        assert len(proxy._server.connections) == 1, "the keep-alive connection should still be open"
        proxy.stop()
        deadline = time.monotonic() + 5
        while proxy._server.connections and time.monotonic() < deadline:
            time.sleep(0.01)
        assert proxy._server.connections == set()
        conn.close()

    def test_a_request_body_cut_short_is_not_forwarded(self, serve) -> None:
        upstream, _proxy, local = serve(_json_reply(200, b"{}"))
        with socket.create_connection(("127.0.0.1", _port(local)), timeout=10) as sock:
            sock.sendall(b"POST /openai/v1/chat/completions HTTP/1.1\r\nHost: x\r\nContent-Length: 1000\r\n\r\nabc")
            sock.shutdown(socket.SHUT_WR)
            assert sock.recv(65536) == b""
        assert upstream.requests == []

    def test_transfer_encoding_with_content_length_is_refused(self, serve) -> None:
        upstream, _proxy, local = serve(_json_reply(200, b"{}"))
        with socket.create_connection(("127.0.0.1", _port(local)), timeout=10) as sock:
            sock.sendall(
                b"POST /openai/v1/chat/completions HTTP/1.1\r\nHost: x\r\nContent-Length: 7\r\n"
                b"Transfer-Encoding: chunked\r\n\r\n2\r\n{}\r\n0\r\n\r\n"
            )
            assert sock.recv(65536).startswith(b"HTTP/1.1 411")
        assert upstream.requests == []


def _raw_exchange(local: str, request: bytes) -> bytes:
    """Send ``request`` in one write and read until the proxy closes the connection."""
    with socket.create_connection(("127.0.0.1", _port(local)), timeout=10) as sock:
        sock.sendall(request)
        raw = b""
        while chunk := sock.recv(65536):
            raw += chunk
    return raw


class TestProxyFaults:
    @pytest.mark.parametrize(
        ("body", "error"),
        [
            (b'{"messages":[],"n":' + b"1" * 5000 + b"}", "ValueError"),
            (b"[" * 100000 + b"]" * 100000, "RecursionError"),
        ],
        ids=["int-digit-limit", "deep-nesting"],
    )
    def test_a_body_the_rewrite_cannot_parse_is_forwarded_unchanged(self, serve, caplog, body, error) -> None:
        upstream, _proxy, local = serve(_json_reply(200, b"{}"))
        resp = _request(local, "POST", "/openai/v1/chat/completions", body)
        assert resp.status == 200
        resp.read()
        assert upstream.requests[0]["body"] == body
        assert f"the rewrite failed ({error})" in caplog.text
        assert "1111111111" not in caplog.text

    def test_an_undecodable_body_is_forwarded_unchanged(self, serve) -> None:
        upstream, _proxy, local = serve(_json_reply(200, b"{}"))
        resp = _request(local, "POST", "/openai/v1/chat/completions", b"\xff\xfe\x00")
        assert resp.status == 200
        resp.read()
        assert upstream.requests[0]["body"] == b"\xff\xfe\x00"

    def test_an_unexpected_handler_error_is_a_502(self, serve, monkeypatch, caplog) -> None:
        from coder_eval.agents import _tool_image_proxy

        def explode(_self: Any) -> dict[str, str]:
            raise RuntimeError(SENTINEL)

        monkeypatch.setattr(_tool_image_proxy._ProxyHandler, "_forwarded_headers", explode)
        upstream, _proxy, local = serve(_json_reply(200, b"{}"))
        resp = _request(local, "POST", "/openai/v1/chat/completions", b"{}")
        assert resp.status == 502
        message = json.loads(resp.read())["error"]["message"]
        assert "RuntimeError" in message
        assert SENTINEL not in message
        assert SENTINEL not in caplog.text
        assert upstream.requests == []

    def test_a_body_above_the_cap_is_refused_with_413(self, serve, monkeypatch) -> None:
        from coder_eval.agents import _tool_image_proxy

        monkeypatch.setattr(_tool_image_proxy, "_MAX_BODY_BYTES", 10)
        upstream, _proxy, local = serve(_json_reply(200, b"{}"))
        raw = _raw_exchange(
            local, b"POST /openai/v1/chat/completions HTTP/1.1\r\nHost: x\r\nContent-Length: 11\r\n\r\n01234567890"
        )
        assert raw.startswith(b"HTTP/1.1 413")
        assert upstream.requests == []

    def test_connections_above_the_cap_are_closed(self, serve, monkeypatch) -> None:
        from coder_eval.agents import _tool_image_proxy

        monkeypatch.setattr(_tool_image_proxy, "_MAX_CONNECTIONS", 1)
        _upstream, _proxy, local = serve(_json_reply(200, b"{}"))
        first = http.client.HTTPConnection("127.0.0.1", _port(local), timeout=10)
        first.request("GET", "/openai/v1/models")
        assert first.getresponse().read() == b"{}"
        with socket.create_connection(("127.0.0.1", _port(local)), timeout=10) as second:
            assert second.recv(65536) == b""
        first.request("GET", "/openai/v1/models")
        assert first.getresponse().read() == b"{}"
        first.close()

    @pytest.mark.parametrize(
        "request_bytes",
        [
            b"GET http://evil.example/x HTTP/1.1\r\nHost: evil.example\r\n\r\n",
            b"POST /openai/v1/chat/completions HTTP/1.1\r\nHost: x\r\nContent-Length: -1\r\n\r\n",
            b"POST /openai/v1/chat/completions HTTP/1.1\r\nHost: x\r\nContent-Length: abc\r\n\r\n",
        ],
        ids=["absolute-form", "negative-length", "non-numeric-length"],
    )
    def test_an_invalid_request_is_a_400(self, serve, request_bytes) -> None:
        upstream, _proxy, local = serve(_json_reply(200, b"{}"))
        assert _raw_exchange(local, request_bytes).startswith(b"HTTP/1.1 400")
        assert upstream.requests == []

    def test_a_client_that_leaves_mid_stream_ends_only_its_connection(self, serve, caplog) -> None:
        caplog.set_level(logging.DEBUG, logger="coder_eval.agents._tool_image_proxy")
        client_gone = threading.Event()

        def respond(handler: BaseHTTPRequestHandler, _body: bytes) -> None:
            if handler.path.endswith("/models"):
                _json_reply(200, b"{}")(handler, _body)
                return
            handler.send_response(200)
            handler.send_header("Content-Type", "text/event-stream")
            handler.send_header("Transfer-Encoding", "chunked")
            handler.end_headers()
            chunk = b"data: " + b"x" * 65536 + b"\n\n"
            try:
                handler.wfile.write(b"%x\r\n%s\r\n" % (len(chunk), chunk))
                handler.wfile.flush()
                client_gone.wait(10)
                for _ in range(200):
                    handler.wfile.write(b"%x\r\n%s\r\n" % (len(chunk), chunk))
                    handler.wfile.flush()
                handler.wfile.write(b"0\r\n\r\n")
            except OSError:
                handler.close_connection = True

        _upstream, _proxy, local = serve(respond)
        with socket.create_connection(("127.0.0.1", _port(local)), timeout=10) as sock:
            sock.sendall(b"POST /openai/v1/chat/completions HTTP/1.1\r\nHost: x\r\nContent-Length: 2\r\n\r\n{}")
            assert sock.recv(65536)
        client_gone.set()
        deadline = time.monotonic() + 10
        while "the client went away" not in caplog.text and time.monotonic() < deadline:
            time.sleep(0.01)
        assert "the client went away" in caplog.text
        resp = _request(local, "GET", "/openai/v1/models")
        assert resp.status == 200
        assert resp.read() == b"{}"

    def test_a_connection_tracked_after_close_is_ended(self, serve) -> None:
        _upstream, proxy, _local = serve(_json_reply(200, b"{}"))
        server = proxy._server
        server.close_connections()
        mine, peer = socket.socketpair()
        with mine, peer:
            peer.settimeout(5)
            server.track(mine)
            assert peer.recv(1) == b""
            assert mine not in server.connections

    def test_an_encoded_body_warns_once(self, serve, caplog) -> None:
        _upstream, _proxy, local = serve(_json_reply(200, b"{}"))
        body = gzip.compress(b"{}")
        for _ in range(2):
            _request(local, "POST", "/openai/v1/chat/completions", body, {"Content-Encoding": "gzip"}).read()
        assert caplog.text.count("gzip-encoded") == 1

    def test_a_query_string_on_the_chat_path_is_still_rewritten(self, serve) -> None:
        upstream, _proxy, local = serve(_json_reply(200, b"{}"))
        body = json.dumps(_body(_assistant("c"), _tool("c", [IMAGE]))).encode()
        _request(local, "POST", "/openai/v1/chat/completions?api-version=x", body).read()
        assert json.loads(upstream.requests[0]["body"]) == move_tool_images(json.loads(body))
        assert upstream.requests[0]["path"] == "/openai/v1/chat/completions?api-version=x"

    def test_the_upstream_call_tunnels_through_https_proxy_and_a_refusal_names_its_cause(
        self, monkeypatch, caplog
    ) -> None:
        tunnel = _RawUpstream(b"HTTP/1.1 403 Forbidden\r\nContent-Length: 0\r\n\r\n")
        monkeypatch.setenv("HTTPS_PROXY", f"http://127.0.0.1:{tunnel.sock.getsockname()[1]}")
        proxy = ToolImageProxy.start("https://upstream.invalid/openai/v1", upstream_timeout=5)
        local = proxy.url
        try:
            resp = _request(local, "POST", "/openai/v1/chat/completions", b"{}")
            assert resp.status == 502
            message = json.loads(resp.read())["error"]["message"]
        finally:
            proxy.stop()
            tunnel.close()
        assert tunnel.heads[0].startswith(b"CONNECT upstream.invalid:443 ")
        assert "Tunnel connection failed: 403" in message
        assert "Tunnel connection failed: 403" in caplog.text
