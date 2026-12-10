"""Adapter contract: fake `claude`/`codex`/`ollama` in PATH and a fake Ollama HTTP server."""
import errno
import io
import json
import os
import shutil
import threading
import unittest
from unittest.mock import patch

from cke import backends
from cke.backends import BackendError
from tests.helpers import FAKE_BIN, SYSTEM_PATH, FakeEnvTestCase


class SafetyTest(FakeEnvTestCase):  # N1
    def test_only_fakes_are_reachable(self):
        for prog in ("claude", "codex", "opencode", "ollama"):
            self.assertEqual(shutil.which(prog), os.path.join(FAKE_BIN, prog), prog)


class ParseOllamaListTest(unittest.TestCase):  # U3
    def test_first_model(self):
        out = ("NAME            ID              SIZE      MODIFIED\n"
               "gemma3:1b       8648f39daa8f    815 MB    5 days ago\n"
               "qwen2.5:0.5b    a8b0c5157701    397 MB    2 days ago\n")
        self.assertEqual(backends.parse_ollama_list(out), "gemma3:1b")

    def test_empty_list(self):
        self.assertIsNone(backends.parse_ollama_list("NAME    ID    SIZE    MODIFIED\n"))
        self.assertIsNone(backends.parse_ollama_list(""))


class ExecutorStatusTest(FakeEnvTestCase):  # U3 + readable errors
    def test_default_model_is_first_from_ollama_list(self):
        self.assertEqual(backends.executor_status(), ("qwen2.5:0.5b", None))
        self.assertEqual(self.calls("ollama")[0]["args"], ["list"])

    def test_env_overrides_ollama_list(self):
        os.environ["ARCHIMEDEV_EXECUTOR_MODEL"] = "llama3.2:1b"
        self.assertEqual(backends.executor_status(), ("llama3.2:1b", None))
        self.assertEqual(self.calls("ollama"), [])

    def test_no_models(self):
        os.environ["FAKE_OLLAMA_LIST"] = "NAME    ID    SIZE    MODIFIED\n"
        model, error = backends.executor_status()
        self.assertIsNone(model)
        self.assertIn("ollama pull", error)

    def test_ollama_not_running(self):
        os.environ["FAKE_OLLAMA_FAIL"] = "1"
        model, error = backends.executor_status()
        self.assertIsNone(model)
        self.assertIn("ollama serve", error)
        self.assertIn("could not connect", error)

    def test_ollama_not_installed(self):
        os.environ["PATH"] = SYSTEM_PATH  # no fakes: `ollama` does not exist
        model, error = backends.executor_status()
        self.assertIsNone(model)
        self.assertIn("program `ollama` not found in PATH", error)


class SupervisorContractTest(FakeEnvTestCase):  # C1
    def test_claude_argv_and_stdin(self):
        out = backends.call_supervisor("claude", "PROMPT-ünïcødé")
        self.assertEqual(out, "fake claude: reply")
        call = self.calls("claude")[0]
        self.assertEqual(call["args"], ["-p", "--output-format", "text", "--tools", ""])
        self.assertEqual(call["stdin"], "PROMPT-ünïcødé")
        self.assertNotEqual(os.path.realpath(call["cwd"]), os.path.realpath(os.getcwd()))
        self.assertIn("archimedev-", call["cwd"])

    def test_codex_argv_and_stdin(self):
        out = backends.call_supervisor("codex", "PROMPT")
        self.assertEqual(out, "fake codex: reply")
        call = self.calls("codex")[0]
        self.assertEqual(call["args"], ["exec", "--skip-git-repo-check", "--sandbox", "read-only", "-"])
        self.assertEqual(call["stdin"], "PROMPT")
        self.assertEqual(self.calls("claude"), [])

    def test_opencode_argv_prompt_and_text_only_agent(self):
        out = backends.call_supervisor("opencode", "PROMPT-ünïcødé")
        self.assertEqual(out, "fake opencode: reply")
        call = self.calls("opencode")[0]
        self.assertEqual(call["args"], ["run", "--archived",
                                        "--model", "opencode/deepseek-v4.1-flash-free", "PROMPT-ünïcødé"])
        self.assertEqual(call["stdin"], "")
        self.assertIn("archimedev-", call["cwd"])
        self.assertEqual(os.path.realpath(call["paths"]["PWD"]), os.path.realpath(call["cwd"]))  # OpenCode: PWD
        cfg = call["opencode_config"]
        self.assertEqual(cfg["default_agent"], backends.OPENCODE_AGENT)
        agent = cfg["agents"][backends.OPENCODE_AGENT]
        self.assertNotIn("steps", agent)
        self.assertEqual(agent["permissions"], [{"action": "*", "resource": "*", "effect": "deny"}])

    def test_opencode_model_from_config(self):
        sup = backends.CliSupervisor("opencode", model="deepseek-v4-pro")
        sup.complete("x", threading.Event())
        self.assertEqual(self.calls("opencode")[0]["args"][-3:-1], ["--model", "opencode/deepseek-v4-pro"])
        backends.CliSupervisor("opencode", model="ollama/qwen3:8b").complete("x", threading.Event())
        self.assertEqual(self.calls("opencode")[1]["args"][-2], "ollama/qwen3:8b")

    def test_opencode_free_limit_gives_readable_hint(self):
        os.environ["FAKE_OPENCODE_FREE_LIMIT"] = "1"
        with self.assertRaisesRegex(BackendError, "free limit.*opencode auth login"):
            backends.call_supervisor("opencode", "x")

    def test_opencode_found_in_desktop_app(self):
        home = os.path.join(self.tmp, "home")
        for v in ("2.3.0-arm64", "2.10.1-arm64"):
            d = os.path.join(home, backends.OPENCODE_DESKTOP_CLI, v)
            os.makedirs(d)
            os.symlink(os.path.join(FAKE_BIN, "opencode"), os.path.join(d, "opencode-cli"))
        with patch.object(backends, "real_home", return_value=home):
            found = backends.find_program("opencode", {"PATH": SYSTEM_PATH})
        self.assertTrue(found.endswith(os.path.join("2.10.1-arm64", "opencode-cli")), found)
        self.assertIsNone(backends.find_program("codex", {"PATH": SYSTEM_PATH}))

    def test_opencode_too_long_prompt_is_context_error(self):
        with self.assertRaises(backends.SupervisorContextError):
            backends.call_supervisor("opencode", "x" * (backends.OPENCODE_PROMPT_BYTES + 1))
        self.assertEqual(self.calls("opencode"), [])

    def test_opencode_missing_model_gives_readable_hint(self):
        os.environ["FAKE_OPENCODE_NO_MODEL"] = "1"
        with self.assertRaises(BackendError) as ctx:
            backends.call_supervisor("opencode", "x")
        msg = str(ctx.exception)
        self.assertIn("/connect", msg)
        self.assertIn("supervisor.models.opencode", msg)
        self.assertNotIn("\x1b", msg)

    def test_opencode_auth_message(self):
        os.environ["FAKE_SUPERVISOR_AUTH_FAIL"] = "stderr"
        with self.assertRaisesRegex(backends.SupervisorAuthError, "OPENCODE_API_KEY"):
            backends.call_supervisor("opencode", "x")

    def test_ansi_stripped_from_answer(self):
        replies = os.path.join(self.tmp, "replies.json")
        with open(replies, "w", encoding="utf-8") as fh:
            json.dump(["\u001b[1mVERDICT\u001b[0m: ok"], fh)
        os.environ["FAKE_REPLIES"] = replies
        self.assertEqual(backends.call_supervisor("opencode", "x"), "VERDICT: ok")

    def test_cli_failure(self):
        os.environ["FAKE_SUPERVISOR_FAIL"] = "1"
        with self.assertRaisesRegex(BackendError, "exited with code 3: fake claude: login error"):
            backends.call_supervisor("claude", "x")

    def test_missing_cli(self):
        os.environ["PATH"] = SYSTEM_PATH
        with self.assertRaisesRegex(BackendError, "program `codex` not found in PATH"):
            backends.call_supervisor("codex", "x")

    def test_unknown_supervisor(self):
        with self.assertRaises(BackendError):
            backends.call_supervisor("gpt", "x")


class ExecutorContractTest(FakeEnvTestCase):  # C2
    def test_thinking_only_stop_retries_without_exposing_reasoning(self):
        metadata = {"thinking": {"values": [False, True], "default": True}}
        thinking_only = {"message": {"thinking": "reasoning"}, "done": True, "done_reason": "stop"}
        answer = {"message": {"content": "answer"}, "done": True, "done_reason": "stop"}
        replies = [io.BytesIO(json.dumps(reply).encode()) for reply in (metadata, thinking_only, answer)]
        adapter = backends.OllamaExecutor("m")
        preview = []
        with patch("cke.backends.urllib.request.urlopen", side_effect=replies) as opener:
            text = adapter.complete([{"role": "user", "content": "task"}],
                                    threading.Event(), preview.append)

        first, retry = (json.loads(call.args[0].data) for call in opener.call_args_list[1:])
        self.assertNotIn("think", first)
        self.assertIs(retry["think"], False)
        self.assertEqual(text, "answer")
        self.assertEqual(preview, [None, "answer"])

    def test_empty_timeout_and_broken_stream_exhaust_shared_retry_budget(self):
        replies = [
            io.BytesIO(b'{}'),
            io.BytesIO(b'{"done":true,"message":{"content":""}}'),
            TimeoutError(),
            io.BytesIO(b'{"done":false,"message":{"content":"fragment"}}'),
        ]
        adapter = backends.OllamaExecutor("m")
        cancel = threading.Event()
        with patch.object(cancel, "wait", wraps=cancel.wait) as wait, \
                patch("cke.backends.EXECUTOR_RETRY_DELAYS", (0, 0)), \
                patch("cke.backends.urllib.request.urlopen", side_effect=replies) as opener:
            with self.assertRaisesRegex(backends.ExecutorResponseError, "ended before completion.*3 attempts"):
                adapter.complete([{"role": "user", "content": "task"}], cancel)
        self.assertEqual([c.args for c in wait.call_args_list if c.args == (0,)], [(0,), (0,)])
        self.assertEqual([c.args[0].selector for c in opener.call_args_list],
                         ["/api/show", "/api/chat", "/api/chat", "/api/chat"])

    def test_request_shape(self):
        fake = self.start_ollama()
        out = backends.call_executor("qwen2.5:0.5b", "What is 2+2?")
        self.assertEqual(out, "executor answers: What is 2+2?")
        req = fake.requests[0]
        self.assertEqual(req["path"], "/api/chat")
        self.assertEqual(req["body"]["model"], "qwen2.5:0.5b")
        self.assertIs(req["body"]["stream"], True)  # stream: Stop interrupts reading
        self.assertEqual(req["body"]["messages"], [{"role": "user", "content": "What is 2+2?"}])

    def test_http_error(self):
        self.start_ollama(status=404)
        with self.assertRaisesRegex(BackendError, "ollama pull missing"):
            backends.call_executor("missing", "x")

    def test_unreachable(self):
        with self.assertRaisesRegex(BackendError, "no connection to Ollama"):
            backends.call_executor("m", "x", timeout=2)

    def test_lan_routing_error_reports_os_reason_and_mac_permission(self):
        adapter = backends.OllamaExecutor("qwen", host="http://192.168.1.10:11434")
        denied = backends.urllib.error.URLError(OSError(errno.EHOSTUNREACH, "No route to host"))
        with patch.object(backends.sys, "platform", "darwin"), \
                patch("cke.backends.urllib.request.urlopen", side_effect=denied):
            with self.assertRaisesRegex(BackendError, "No route to host.*Local Network"):
                adapter.planning_reply([], threading.Event(), {})

    def test_ollama_host_normalization(self):
        os.environ["OLLAMA_HOST"] = "0.0.0.0:11434"
        self.assertEqual(backends.ollama_host(), "http://127.0.0.1:11434")
        os.environ.pop("OLLAMA_HOST")
        self.assertEqual(backends.ollama_host(), "http://127.0.0.1:11434")


if __name__ == "__main__":
    unittest.main()
