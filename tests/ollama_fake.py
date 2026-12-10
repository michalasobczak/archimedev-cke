"""A scripted local Ollama HTTP server for adapter tests."""
from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Dict, List, Optional


THINKING_MODEL = {
    "capabilities": ["completion", "thinking"],
    "thinking": {"values": [False, True], "default": True},
    "model_info": {"general.architecture": "mimo", "mimo.context_length": 32768},
}


def frame(content: str = "", thinking: str = "", done: bool = False,
          reason: Optional[str] = None) -> bytes:
    data: Dict[str, Any] = {"model": "mimo-v2.6:latest", "done": done,
                            "message": {"role": "assistant", "content": content}}
    if thinking:
        data["message"]["thinking"] = thinking
    if reason:
        data["done_reason"] = reason
    return (json.dumps(data) + "\n").encode()


class ScriptedOllama:
    """Fake Ollama: successive ``/api/chat`` requests get successive scenarios (the last one repeats).

    A scenario is a tuple ``(kind, text)``:
      ``text``      – content in two chunks, ``done_reason=stop``;
      ``empty``     – just a ``done`` frame with no content (the round 9 symptom);
      ``thinking``  – ``thinking`` only, empty ``content``, ``done_reason=stop``;
      ``length``    – ``thinking`` only and ``done_reason=length`` (``num_predict`` used up);
      ``partial``   – reasoning and part of the content, then ``done_reason=length`` (long code, v0.9.2);
      ``hang``      – headers, then silence longer than the client timeout;
      ``cut``       – a content chunk and the connection closed without a ``done`` frame;
      ``overflow``  – an Ollama error about an exceeded context window;
      ``stream_error`` – a partial response followed by an Ollama error frame;
      ``loop``      – text, then the same block over and over (a repetition loop).
    """

    def __init__(self, script: List[tuple], metadata: Optional[dict] = None):
        self.script = list(script)
        self.metadata = THINKING_MODEL if metadata is None else metadata
        self.chats: List[Dict[str, Any]] = []
        self.release = threading.Event()
        owner = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.0"

            def do_POST(self) -> None:  # noqa: N802
                body = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)))
                if self.path == "/api/show":
                    payload = json.dumps(owner.metadata).encode()
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(payload)))
                    self.end_headers()
                    self.wfile.write(payload)
                    return
                owner.chats.append(body)
                kind, text = owner.script[min(len(owner.chats) - 1, len(owner.script) - 1)]
                if kind == "overflow":
                    payload = json.dumps({"error": text}).encode()
                    self.send_response(500)
                    self.send_header("Content-Length", str(len(payload)))
                    self.end_headers()
                    self.wfile.write(payload)
                    return
                self.send_response(200)
                self.send_header("Content-Type", "application/x-ndjson")
                self.end_headers()
                try:
                    if kind == "text":
                        half = len(text) // 2
                        self.wfile.write(frame(text[:half]))
                        self.wfile.write(frame(text[half:]))
                        self.wfile.write(frame(done=True, reason="stop"))
                    elif kind == "empty":
                        self.wfile.write(frame(done=True, reason="stop"))
                    elif kind == "thinking":
                        self.wfile.write(frame(thinking="considering the task…"))
                        self.wfile.write(frame(done=True, reason="stop"))
                    elif kind == "length":
                        self.wfile.write(frame(thinking="long reasoning " * 20))
                        self.wfile.write(frame(done=True, reason="length"))
                    elif kind == "partial":
                        self.wfile.write(frame(thinking="planning the file"))
                        self.wfile.write(frame(text))
                        self.wfile.write(frame(done=True, reason="length"))
                    elif kind == "stream_error":
                        self.wfile.write(frame("incomplete output before the server aborted"))
                        self.wfile.write((json.dumps({"error": text}) + "\n").encode())
                    elif kind == "hang":
                        self.wfile.flush()
                        owner.release.wait(5)
                    elif kind == "cut":
                        self.wfile.write(frame("start of the answer"))
                    elif kind == "loop":
                        # Text, then the same block over and over (like mimo-v2.6 in a real run);
                        # unless the client cuts it, the stream would last until the budget runs out.
                        self.wfile.write(frame(text))
                        block = "- Handles `HEAD` with headers and no body.\n- Handles `OPTIONS` with code 405.\n"
                        for _ in range(400):
                            self.wfile.write(frame(block))
                            self.wfile.flush()
                        self.wfile.write(frame(done=True, reason="length"))
                    self.wfile.flush()
                except OSError:
                    pass

            def log_message(self, *a: Any) -> None:
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.server.daemon_threads = True
        self.url = f"http://127.0.0.1:{self.server.server_port}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self) -> None:
        self.release.set()
        self.server.shutdown()
        self.server.server_close()
