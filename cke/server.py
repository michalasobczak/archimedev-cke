"""HTTP server for the Cognitive Knowledge Engine (stdlib only)."""
from __future__ import annotations

import errno
import json
import os
import socket
import sys
import threading
import traceback
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Dict, Iterator, List, Optional, Tuple, Union
from urllib.parse import parse_qs

from . import __version__, config
from .storage import Storage

STATIC_DIR = os.path.join(os.path.dirname(__file__), "static")
MAX_BODY = 1024 * 1024
SSE_KEEPALIVE = 15.0   # s – SSE comment so the connection doesn't time out
HTTP_IDLE_TIMEOUT = 30.0

Response = Tuple[int, str, Union[bytes, Iterator[bytes]]]


def _json(status: int, data: Any) -> Response:
    return status, "application/json; charset=utf-8", json.dumps(data, ensure_ascii=False).encode("utf-8")


def log_exception(context: str) -> None:
    """An exception from a background thread goes to the log; the server process keeps running."""
    try:
        print(f"cke: {context}\n{traceback.format_exc()}", file=sys.stderr, flush=True)
    except Exception:  # noqa: BLE001 – not even logging may kill the thread
        pass


class ChangeFeed:
    """Server-wide change counter for ``GET /api/changes``.

    Crawl state changes and newly saved procedures bump ``version`` and wake the listeners.
    A short ring buffer keeps the latest changes so a listener gets what happened between waits.
    """

    KEEP = 200

    def __init__(self) -> None:
        self.version = 0
        self.items: List[Dict[str, Any]] = []
        self.cond = threading.Condition()

    def notify(self, kind: str, *, procedures: Optional[List[str]] = None) -> None:
        with self.cond:
            self.version += 1
            change: Dict[str, Any] = {"version": self.version, "kind": kind}
            if procedures:
                change.update(count=len(procedures), names=procedures[:3])
            self.items.append(change)
            del self.items[:-self.KEEP]
            self.cond.notify_all()

    def since(self, after: int, timeout: float) -> List[Dict[str, Any]]:
        """Changes newer than ``after``; waits up to ``timeout`` s when there are none yet."""
        with self.cond:
            if self.version <= after:
                self.cond.wait(timeout)
            newer = [c for c in self.items if c["version"] > after]
            if self.version > after and (not newer or newer[0]["version"] > after + 1):
                # Some changes fell out of the buffer: tell the client to reload everything.
                newer = [{"version": self.version, "kind": "reset"}] + newer
            return newer


class Api:
    """The CKE application: crawler routes under ``/api/cke/``, the page and a change feed."""

    def __init__(self, *, crawler_factory=None, crawler_defaults=None, auto_crawl=False, storage=None):
        self.crawler_factory = crawler_factory
        self.crawler_defaults = crawler_defaults
        self.auto_crawl = auto_crawl
        self.storage = storage if storage is not None else Storage(None)
        self._cke = None
        self.cke_lock = threading.Lock()
        self.changes = ChangeFeed()
        self.closing = False
        self.sandbox: Dict[str, Any] = {}

    def open_storage(self, storage):
        self.storage = storage
        self.cke  # Recover CKE and start automatic scheduling before the first page opens.
        return storage

    @property
    def cke(self):
        with self.cke_lock:
            if self._cke is None:
                from .http import Controller
                self._cke = Controller(self.storage, self.crawler_factory, self.crawler_defaults, self.auto_crawl,
                                       lambda: self.changes.notify("cke_session"),
                                       lambda names: self.changes.notify("cke_procedures_saved", procedures=names))
            return self._cke

    def shutdown(self, timeout: float = 5.0) -> None:
        self.closing = True
        if self._cke is not None:
            if self._cke.autorun:
                self._cke.autorun.shutdown(timeout)
            self._cke.crawler.shutdown(timeout)
        self.changes.notify("shutdown")  # wakes /api/changes listeners so their streams end

    def handle(self, method, path, body=b"", headers=None):
        path, _, query = path.partition("?")
        if self.closing:
            return _json(503, {"error": "the server is shutting down"})
        if path.startswith("/api/cke/"):
            return self.cke.handle(method, path, query, body, headers)
        if path not in ("/", "/index.html", "/api/changes", "/api/info"):
            return _json(404, {"error": "route not found"})
        if method != "GET":
            return _json(405, {"error": "allowed method: GET"})
        if path == "/api/changes":
            cursor = (headers or {}).get("Last-Event-ID") or _params(query).get("after")
            after = _after(query, headers) if cursor else self.changes.version
            return 200, "text/event-stream; charset=utf-8", self._sse_changes(after)
        if path == "/api/info":
            return _json(200, {"version": __version__, "sandbox": self.sandbox})
        with open(os.path.join(STATIC_DIR, "index.html"), "rb") as fh:
            return 200, "text/html; charset=utf-8", fh.read()

    def _sse_changes(self, after: int) -> Iterator[bytes]:
        """``GET /api/changes``: ``event: change`` for every change after ``after``.

        The first event ``hello`` carries the current version; the client reconnects with
        ``?after=<version>`` and gets what it missed (or one ``reset``). Ends on server shutdown.
        """
        yield b"retry: 3000\n\n"
        yield f"event: hello\ndata: {json.dumps({'version': self.changes.version})}\n\n".encode("utf-8")
        if after > self.changes.version:  # cursor from before a server restart: reload everything
            after = self.changes.version
            yield (f"id: {after}\nevent: change\ndata: "
                   f"{json.dumps({'version': after, 'kind': 'reset'})}\n\n").encode("utf-8")
        while not self.closing:
            changes = self.changes.since(after, SSE_KEEPALIVE)
            if not changes:
                yield b": ping\n\n"
                continue
            for change in changes:
                after = change["version"]
                yield f"id: {after}\nevent: change\ndata: {json.dumps(change)}\n\n".encode("utf-8")


def _params(query: str) -> Dict[str, str]:
    """Query parameters (last value wins, empty ones skipped)."""
    return {k: v[-1] for k, v in parse_qs(query).items() if v and v[-1]}


def _after(query: str, headers: Optional[Dict[str, str]]) -> int:
    """SSE cursor: ``Last-Event-ID`` first, then ``?since=N``, then ``?after=N``."""
    params = _params(query)
    value = (headers or {}).get("Last-Event-ID") or params.get("since") or params.get("after") or ""
    try:
        return max(0, int(value))
    except ValueError:
        return 0


def _port_answers(host: str, port: int) -> bool:
    """Whether something already listens on ``host:port`` (for a wildcard address: on loopback).

    On macOS ``SO_REUSEADDR`` lets you bind ``127.0.0.1:P`` next to another process on
    ``0.0.0.0:P``; a connection attempt detects such a conflict on any system.
    """
    if port == 0:
        return False
    target = {"": "127.0.0.1", "0.0.0.0": "127.0.0.1", "::": "::1"}.get(host, host)
    try:
        with socket.create_connection((target, port), timeout=0.5):
            return True
    except OSError:
        return False


def make_server(api: Api, host: str, port: int) -> ThreadingHTTPServer:
    if _port_answers(host, port):
        raise OSError(errno.EADDRINUSE, f"{host}:{port} — the port is already served by another process")

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"
        timeout = HTTP_IDLE_TIMEOUT

        def _respond(self, method: str) -> None:
            body = b""
            if method == "POST":
                try:
                    length = int(self.headers.get("Content-Length") or 0)
                except ValueError:
                    length = -1
                if length < 0 or length > MAX_BODY:
                    self._send(*_json(400 if length < 0 else 413, {"error": "bad Content-Length"}))
                    return
                try:
                    body = self.rfile.read(length)
                except (TimeoutError, socket.timeout):
                    self.close_connection = True
                    self._send(*_json(408, {"error": "Timed out reading the request."}))
                    return
                if len(body) != length:
                    self.close_connection = True
                    self._send(*_json(400, {"error": "The connection closed before the end of the request."}))
                    return
            headers = {"Last-Event-ID": self.headers.get("Last-Event-ID", ""),
                       "Content-Type": self.headers.get("Content-Type", "")}
            try:
                # HEAD (availability probe) = GET response headers without the body.
                response = api.handle("GET" if method == "HEAD" else method, self.path, body, headers)
            except Exception:  # noqa: BLE001 – one request's error must not bring down the server
                log_exception(f"{method} {self.path}: request handling error")
                response = _json(500, {"error": "internal server error"})
            try:
                self._send(*response, head=method == "HEAD")
            except (ConnectionError, TimeoutError, socket.timeout):
                self.close_connection = True

        def _send(self, status: int, ctype: str, payload: Union[bytes, Iterator[bytes]],
                  head: bool = False) -> None:
            self.send_response(status)
            self.send_header("Content-Type", ctype)
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-CKE-Version", __version__)
            if head and not isinstance(payload, bytes):
                close = getattr(payload, "close", None)
                if close:
                    close()
                payload = b""
            if isinstance(payload, bytes):
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                if not head:
                    self.wfile.write(payload)
                return
            # SSE stream: no Content-Length, connection closed after the terminal event.
            self.send_header("Connection", "close")
            self.send_header("X-Accel-Buffering", "no")
            self.end_headers()
            self.close_connection = True
            try:
                for chunk in payload:
                    self.wfile.write(chunk)
                    self.wfile.flush()
            except (ConnectionError, TimeoutError, socket.timeout):
                # The client went away: only this stream ends; the crawler keeps working.
                pass
            finally:
                close = getattr(payload, "close", None)
                if close:
                    close()

        def do_GET(self) -> None:  # noqa: N802
            self._respond("GET")

        def do_POST(self) -> None:  # noqa: N802
            self._respond("POST")

        def do_HEAD(self) -> None:  # noqa: N802
            self._respond("HEAD")

        def log_message(self, fmt: str, *args: Any) -> None:
            if os.environ.get("CKE_QUIET") != "1":
                super().log_message(fmt, *args)

    class Server(ThreadingHTTPServer):
        daemon_threads = True

        def handle_error(self, request: Any, client_address: Any) -> None:
            if isinstance(sys.exc_info()[1], (ConnectionError, TimeoutError, socket.timeout)):
                return
            log_exception(f"request from {client_address}: unhandled error")

    return Server((host, port), Handler)


def configured_api(cfg: config.Config, **kwargs) -> Api:
    if cfg.openai_base_url and not os.environ.get("CKE_OPENAI_BASE_URL"):
        os.environ["CKE_OPENAI_BASE_URL"] = cfg.openai_base_url
    kwargs.setdefault("crawler_defaults", dict(cfg.supervisor_models))
    return Api(**kwargs)
