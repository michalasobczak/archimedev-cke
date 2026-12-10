"""Shared test tools: an environment with fakes in PATH and a fake Ollama HTTP server."""
from __future__ import annotations

import json
import os
import shutil
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Dict, List, Optional
from unittest import mock

FAKE_BIN = os.path.join(os.path.dirname(os.path.abspath(__file__)), "fakes", "bin")
SYSTEM_PATH = "/usr/bin:/bin"


class FakeOllama:
    """Fake Ollama on an ephemeral port; records the chat requests it receives."""

    def __init__(self, status: int = 200, reply: Optional[str] = None):
        self.requests: List[Dict[str, Any]] = []
        owner = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self) -> None:  # noqa: N802
                body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
                data = json.loads(body.decode("utf-8"))
                if self.path == "/api/show":
                    payload = json.dumps({"model_info": {"fake.context_length": 32768}}).encode()
                    self._send(200, payload)
                    return
                owner.requests.append({"path": self.path, "body": data})
                if status != 200:
                    payload = json.dumps({"error": "model not found"}).encode()
                else:
                    question = data["messages"][-1]["content"]
                    text = reply if reply is not None else f"executor answers: {question}"
                    payload = json.dumps({"model": data["model"], "done": True,
                                          "message": {"role": "assistant", "content": text}}).encode()
                self._send(status, payload)

            def _send(self, code: int, payload: bytes) -> None:
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

            def log_message(self, *a: Any) -> None:
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_port}"
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()


class FakeEnvTestCase(unittest.TestCase):
    """PATH = fakes + system directories; OLLAMA_HOST → fake HTTP server (or a dead port)."""

    ollama_host = "http://127.0.0.1:9"  # nothing listens – override with a fake when needed

    def setUp(self) -> None:
        self.tmp = tempfile.mkdtemp(prefix="archimedev-test-")
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.log = os.path.join(self.tmp, "calls.jsonl")
        self.codex_home = os.path.join(self.tmp, "codex-home")  # do not touch the real ~/.codex
        os.makedirs(self.codex_home)
        self.env = mock.patch.dict(os.environ, {
            "CODEX_HOME": self.codex_home,
            "PATH": FAKE_BIN + os.pathsep + SYSTEM_PATH,
            "OLLAMA_HOST": self.ollama_host,
            "FAKE_LOG": self.log,
            "CKE_QUIET": "1",
        })
        self.env.start()
        self.addCleanup(self.env.stop)
        for name in ("ARCHIMEDEV_EXECUTOR_MODEL", "FAKE_REPLIES", "FAKE_SUPERVISOR_FAIL",
                     "FAKE_SUPERVISOR_AUTH_FAIL", "ARCHIMEDEV_CLAUDE_OAUTH_TOKEN",
                     "FAKE_OLLAMA_LIST", "FAKE_OLLAMA_FAIL", "FAKE_OLLAMA_SHOW_FAIL", "FAKE_CODEX_SANDBOX_FAIL",
                     "FAKE_OPENCODE_NO_MODEL", "FAKE_OPENCODE_FREE_LIMIT",
                     "SANDBOX_RUNTIME", "CODEX_SANDBOX"):
            os.environ.pop(name, None)

    def set_replies(self, replies: List[str]) -> None:
        path = os.path.join(self.tmp, "replies.json")
        with open(path, "w", encoding="utf-8") as fh:
            json.dump(replies, fh)
        os.environ["FAKE_REPLIES"] = path

    def calls(self, prog: Optional[str] = None) -> List[Dict[str, Any]]:
        if not os.path.exists(self.log):
            return []
        with open(self.log, encoding="utf-8") as fh:
            items = [json.loads(line) for line in fh if line.strip()]
        return [c for c in items if prog is None or c["prog"] == prog]

    def start_ollama(self, **kwargs: Any) -> FakeOllama:
        fake = FakeOllama(**kwargs)
        self.addCleanup(fake.close)
        os.environ["OLLAMA_HOST"] = fake.url
        return fake
