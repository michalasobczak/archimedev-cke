"""The CLI supervisor after a restart outside the sandbox (v0.9.2).

* A server started by a process manager without ``USER``: ``claude`` on macOS cannot find
  its login in the keychain ("Not logged in"), so ``cli_env`` fills in ``USER``/``LOGNAME``.
* ``codex`` echoes the header and the whole prompt on stderr and gives the cause in an
  ``ERROR: …`` line at the end; the chat should show that line (e.g. out of credits), not the
  truncated header.

The fake CLIs are short Python scripts in a temporary directory; the real ``claude`` and ``codex``
are not run.
"""
import os
import sys
import tempfile
import textwrap
import threading
import unittest

from cke import backends
from cke.backends import BackendError, CliSupervisor, SupervisorAuthError

CODEX_HEADER = textwrap.dedent("""\
    OpenAI Codex v0.170.0
    --------
    workdir: /tmp/x
    model: fake
    sandbox: read-only
    --------
    user
    You are the SUPERVISOR in Archimedev. Task: a server with a 30 s timeout, code 401 for a missing token.
    """) + "prompt line\n" * 200


class CliEnvUserTest(unittest.TestCase):
    def setUp(self):
        backends._env_logged = None

    def test_missing_user_is_filled_from_system(self):
        env = backends.cli_env({"HOME": backends.real_home(), "PATH": "/usr/bin"}, log=False)
        self.assertEqual(env["USER"], backends.real_user())
        self.assertEqual(env["LOGNAME"], backends.real_user())

    def test_existing_user_is_kept(self):
        env = backends.cli_env({"HOME": backends.real_home(), "USER": "someone", "LOGNAME": "someone"},
                               log=False)
        self.assertEqual(env["USER"], "someone")
        self.assertEqual(env["LOGNAME"], "someone")


class CliErrorMessageTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)

    def supervisor(self, stderr: str, stdout: str = "", code: int = 1, name: str = "codex"):
        script = os.path.join(self.dir.name, "cli.py")
        with open(script, "w", encoding="utf-8") as f:
            f.write("import sys\nsys.stdin.read()\n"
                    f"sys.stdout.write({stdout!r})\nsys.stderr.write({stderr!r})\n"
                    f"sys.exit({code})\n")
        sup = CliSupervisor(name, command=[sys.executable, script])
        return sup

    def complete(self, sup):
        return sup.complete("prompt", threading.Event())

    def test_out_of_credits_is_shown_not_header(self):
        err = CODEX_HEADER + ("ERROR: Your workspace is out of credits. Ask your workspace owner "
                              "to refill in order to continue.\n") * 2
        with self.assertRaises(BackendError) as ctx:
            self.complete(self.supervisor(err))
        msg = str(ctx.exception)
        self.assertIn("out of credits or has hit its limit", msg)
        self.assertIn("out of credits", msg)
        self.assertEqual(msg.count("Your workspace is out of credits"), 1)  # repeated line only once
        self.assertNotIn("OpenAI Codex v", msg)
        self.assertNotIsInstance(ctx.exception, backends.SupervisorResponseError)  # no retries

    def test_out_of_credits_with_zero_exit_code(self):
        err = CODEX_HEADER + "ERROR: Your workspace is out of credits.\n"
        with self.assertRaises(BackendError) as ctx:
            self.complete(self.supervisor(err, code=0))
        self.assertIn("out of credits or has hit its limit", str(ctx.exception))

    def test_other_error_line_replaces_header(self):
        err = CODEX_HEADER + "ERROR: model fake does not exist\n"
        with self.assertRaises(BackendError) as ctx:
            self.complete(self.supervisor(err))
        msg = str(ctx.exception)
        self.assertIn("exited with code 1: model fake does not exist", msg)
        self.assertNotIn("You are the SUPERVISOR", msg)

    def test_words_from_echoed_prompt_do_not_fake_provider_errors(self):
        # The prompt contains "timeout" and "401", but the cause is the ERROR line — not 401 or the network.
        err = CODEX_HEADER + "ERROR: model fake does not exist\n"
        with self.assertRaises(BackendError) as ctx:
            self.complete(self.supervisor(err))
        self.assertNotIsInstance(ctx.exception, SupervisorAuthError)
        self.assertNotIsInstance(ctx.exception, backends.SupervisorResponseError)

    def test_claude_not_logged_in_still_auth_error(self):
        sup = self.supervisor("", stdout="Not logged in · Please run /login\n", name="claude")
        with self.assertRaises(SupervisorAuthError):
            self.complete(sup)


if __name__ == "__main__":
    unittest.main()
