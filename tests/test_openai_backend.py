"""OpenAI-compatible teacher: request shape, answers, errors and cancellation (spec 006)."""
import json
import os
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest import mock

from cke import backends, config, integration
from cke.crawler import configuration


class Server:
    def __init__(self, reply=None, status=200, delay=0.0):
        self.requests = []
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                outer.requests.append((self.path, dict(self.headers), body))
                if delay:
                    threading.Event().wait(delay)
                data = json.dumps(reply if reply is not None else {}).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                try:
                    self.wfile.write(data)
                except OSError:
                    pass

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.httpd.server_address[1]}/v1"
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()

    def close(self):
        self.httpd.shutdown()
        self.httpd.server_close()


def chat(content, finish="stop"):
    return {"choices": [{"message": {"role": "assistant", "content": content, "reasoning_content": "thinking"},
                         "finish_reason": finish}]}


class OpenAITeacherTest(unittest.TestCase):
    def serve(self, **kw):
        server = Server(**kw)
        self.addCleanup(server.close)
        return server

    def test_posts_chat_completion_with_reasoning_on_and_no_output_cap(self):
        server = self.serve(reply=chat('{"ok": true}'))
        teacher = backends.OpenAICompatTeacher("qwen4", base_url=server.url, timeout=5)
        with mock.patch.dict(os.environ, {"CKE_OPENAI_API_KEY": "k"}):
            self.assertEqual(teacher.complete("prompt", threading.Event()), '{"ok": true}')
        path, headers, body = server.requests[0]
        self.assertEqual(path, "/v1/chat/completions")
        self.assertEqual(headers["Authorization"], "Bearer k")
        self.assertEqual(body["model"], "qwen4")
        self.assertEqual(body["messages"][1], {"role": "user", "content": "prompt"})
        self.assertEqual(body["chat_template_kwargs"], {"enable_thinking": True})
        self.assertNotIn("max_tokens", body)

    def test_inline_reasoning_is_removed_and_empty_answers_fail(self):
        server = self.serve(reply=chat("<think>hmm</think>\n{}"))
        teacher = backends.OpenAICompatTeacher("m", base_url=server.url, timeout=5)
        self.assertEqual(teacher.complete("p", threading.Event()).strip(), "{}")
        empty = self.serve(reply=chat("", finish="length"))
        with self.assertRaisesRegex(backends.BackendError, "finish_reason=length"):
            backends.OpenAICompatTeacher("m", base_url=empty.url, timeout=5).complete("p", threading.Event())

    def test_http_errors_and_missing_server_are_backend_errors(self):
        server = self.serve(reply={"error": "no such model"}, status=404)
        with self.assertRaisesRegex(backends.BackendError, "HTTP 404"):
            backends.OpenAICompatTeacher("m", base_url=server.url, timeout=5).complete("p", threading.Event())
        with mock.patch.dict(os.environ, {"CKE_OPENAI_BASE_URL": ""}):
            with self.assertRaisesRegex(backends.BackendError, "openai.base_url"):
                backends.OpenAICompatTeacher("m")

    def test_cancel_returns_promptly_while_the_server_is_busy(self):
        server = self.serve(reply=chat("{}"), delay=3)
        cancel = threading.Event()
        threading.Timer(0.2, cancel.set).start()
        with self.assertRaises(backends.Cancelled):
            backends.OpenAICompatTeacher("m", base_url=server.url, timeout=10).complete("p", cancel)

    def test_crawl_configuration_and_factory(self):
        with self.assertRaisesRegex(ValueError, "OpenAI-compatible"):
            configuration({"backend": "openai"})
        value = configuration({"backend": "openai", "model": "qwen4-35b-a3b", "timeout_s": 600})
        with mock.patch.dict(os.environ, {"CKE_OPENAI_BASE_URL": "http://h:8080/v1/"}):
            teacher = integration.teacher_factory(value)
        self.assertIsInstance(teacher, backends.OpenAICompatTeacher)
        self.assertEqual((teacher.base_url, teacher.model, teacher.timeout), ("http://h:8080/v1", "qwen4-35b-a3b", 600))

    def test_config_file_sets_the_base_url(self):
        cfg = config.parse({"openai": {"base_url": "http://h:8080/v1", "extra": 1}}, "x")
        self.assertEqual(cfg.openai_base_url, "http://h:8080/v1")
        self.assertIn("openai.extra", cfg.ignored)
        self.assertIn("openai: http://h:8080/v1", cfg.describe())


if __name__ == "__main__":
    unittest.main()
