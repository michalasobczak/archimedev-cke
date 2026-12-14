"""Model adapters: the supervisor via CLI (claude/codex/opencode), the executor via the Ollama API.

The loop (``archimedev.loop``) only knows two interfaces:

* ``SupervisorAdapter.complete(prompt, cancel) -> str`` — a single supervisor call,
* ``ExecutorAdapter.complete(messages, cancel, on_delta=None) -> str`` — a single executor
  call (``messages`` in Ollama/OpenAI format ``[{"role", "content"}]``).

Both methods:
* raise ``Cancelled`` when ``cancel`` is set meanwhile (Stop in the UI) — the CLI process is
  killed and the Ollama connection closed,
* raise ``BackendError`` with a readable message on a technical error
  (program not in PATH, no model, no connection, exit code ≠ 0, empty response),
  and ``SupervisorAuthError`` (a subclass) when the supervisor CLI rejects the login (401).

The supervisor CLI gets a cleaned environment from ``cli_env()`` (no inherited tokens).

Tests substitute their own fakes of these interfaces (or fake binaries in PATH and a fake HTTP server).
"""
from __future__ import annotations

import errno
import http.client
import ipaddress
import json
import logging
import math
import os
import pwd
import queue
import re
import shutil
import signal
import socket
import ssl
import sys
import subprocess
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from contextlib import closing
from typing import Callable, Dict, Iterator, List, Optional, Tuple, TypeVar, Union

try:  # Python ≥ 3.8
    from typing import Protocol
except ImportError:  # pragma: no cover
    Protocol = object  # type: ignore

SUPERVISOR_TIMEOUT = 600   # s per supervisor call (not a round limit)
EXECUTOR_TIMEOUT = 600     # s per executor call (not a round limit)
ERROR_MAX = 500
POLL = 0.1

# The prompt goes to stdin; stdout is the answer. The supervisor has no tools.
SUPERVISOR_COMMANDS = {
    # --tools "" disables Claude Code's built-in tools: the supervisor only writes text.
    "claude": ["claude", "-p", "--output-format", "text", "--tools", ""],
    # The codex sandbox mode (`--sandbox ...`) is chosen by ``codex_command()`` — see below.
    "codex": ["codex", "exec", "--skip-git-repo-check", "--sandbox", "read-only", "-"],
    # OpenCode does not document reading the prompt from stdin — the prompt goes as the last argument
    # (``CliSupervisor.argv``). The tool-less agent comes from ``OPENCODE_CONFIG`` in the working dir.
    # --archived: scripted sessions do not clutter the session list in the OpenCode app. The agent is
    # picked by `default_agent` in opencode.json (`--agent` looks it up before loading the dir config).
    "opencode": ["opencode", "run", "--archived"],
}
# Default OpenCode model: the free DeepSeek V4.1 Flash from OpenCode Zen. Change it in data/config.json:
# ``supervisor.models.opencode`` (e.g. ``"deepseek-v4-pro"`` → ``opencode/deepseek-v4-pro``).
OPENCODE_DEFAULT_MODEL = "opencode/deepseek-v4.1-flash-free"
# OpenCode project config written into the supervisor's empty working directory: the default
# agent only writes text — all tool permissions denied (a `deny` rule for `*` hides the tools
# from the model). No `steps`: with `steps: 1` OpenCode 2.4.1 ended the step without text.
# The config only takes effect with PWD = working directory (see ``complete``).
OPENCODE_AGENT = "archimedev-supervisor"
# The OpenCode desktop app keeps its CLI outside PATH: <dir>/<version>-<arch>/opencode-cli.
OPENCODE_DESKTOP_CLI = os.path.join("Library", "Application Support", "ai.opencode.desktop", "cli")
OPENCODE_CONFIG = {
    "$schema": "https://opencode.ai/config.json",
    "default_agent": OPENCODE_AGENT,
    "permissions": [{"action": "*", "resource": "*", "effect": "deny"}],
    "agents": {
        OPENCODE_AGENT: {
            "mode": "primary",
            "system": "You answer with text only. You do not use any tools.",
            "permissions": [{"action": "*", "resource": "*", "effect": "deny"}],
        },
    },
}
# Prompt as an argument: ARG_MAX limit (macOS 1 MiB including the environment). A longer prompt
# is treated as a too-long context — the loop retries it with a shorter transcript.
OPENCODE_PROMPT_BYTES = 256 * 1024
ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]|\x1b\][^\x07]*(?:\x07|\x1b\\)")
# Server start command — shown to the admin in sandbox messages.
SERVE_COMMAND = "python3 -m cke serve"
DEFAULT_PATH = "/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin"
# Variables with which environments with an outer sandbox (Seatbelt on macOS) mark child
# processes: sandbox-runtime (e.g. Agentaro/Claude Code runs) and codex itself.
OUTER_SANDBOX_VARS = ("SANDBOX_RUNTIME", "CODEX_SANDBOX")
SUPERVISORS = tuple(SUPERVISOR_COMMANDS)

Message = Dict[str, str]
# None invalidates the preview so far when the executor regenerates the answer from scratch.
DeltaFn = Callable[[Optional[str]], None]


class ExecutorMessages(list):
    """Message list with the history marked out between the system prompt and the current task."""

    def __init__(self, messages: List[Message], history_end: int, history_start: int = 1):
        super().__init__(messages)
        self.history_start = history_start
        self.history_end = history_end


class BackendError(Exception):
    """Technical error calling a model — stops the loop with a readable message."""


class IncompletePlanningReply(BackendError):
    """The planning model exhausted its output or repeated itself before completing the JSON."""


class ExecutorResponseError(BackendError):
    """Failed executor response. The loop can be resumed from the current round."""

    def __init__(self, text: str, retryable: bool = True):
        super().__init__(text)
        self.retryable = retryable


class ExecutorToolError(ExecutorResponseError):
    """The model returned a tool call in a text task."""


class ExecutorRepetitionError(ExecutorResponseError):
    """The generation stopped because the model kept repeating tokens."""


class SupervisorAuthError(BackendError):
    """The supervisor CLI rejected the login (401 / expired token) — the message includes a hint."""


class SupervisorResponseError(BackendError):
    """Transient provider error or a response without the required result."""


class SupervisorContextError(SupervisorResponseError):
    """The provider rejected the prompt length."""


CONTEXT_ERROR_RE = re.compile(
    r"context.length.exceeded|context.window|context.*(?:too (?:long|large)|exceed|overflow)"
    r"|(?:prompt|input) (?:is )?too (?:long|large)|maximum context length|too many input tokens"
    r"|exceeds? (?:the )?(?:maximum )?context (?:length|size|window)",
    re.IGNORECASE)
TRANSIENT_CLI_RE = re.compile(
    r"timed? out|timeout|connection (?:reset|refused|closed|error)|network error"
    r"|failed to (?:connect|send request)|(?:stream|connection) disconnected"
    r"|overloaded|rate.limit|\bHTTP(?: status)?[ :]+(?:408|429|5\d\d)\b"
    r"|\b(?:429|50[0234]) (?:Too Many Requests|Bad Gateway|Internal Server Error|Service Unavailable|Gateway Timeout)",
    re.IGNORECASE)


class Cancelled(Exception):
    """Call interrupted by Stop."""


class SupervisorAdapter(Protocol):
    name: str

    def complete(self, prompt: str, cancel: threading.Event) -> str: ...


class ExecutorAdapter(Protocol):
    model: str

    def complete(self, messages: List[Message], cancel: threading.Event,
                 on_delta: Optional[DeltaFn] = None) -> str: ...


SUPERVISOR_RETRY_DELAYS = (1, 2)
T = TypeVar("T")


def retry_supervisor(supervisor: SupervisorAdapter, prompt: Callable[[int], str],
                     cancel: threading.Event, validate: Callable[[str], T],
                     on_retry: Optional[Callable[[int], None]] = None, *,
                     complete: Optional[Callable[[str, threading.Event], str]] = None) -> T:
    context_level = 0
    for attempt in range(len(SUPERVISOR_RETRY_DELAYS) + 1):
        if cancel.is_set():
            raise Cancelled()
        try:
            text = (complete or supervisor.complete)(prompt(context_level), cancel)
            if cancel.is_set():
                raise Cancelled()
            if not isinstance(text, str) or not text.strip():
                raise SupervisorResponseError("the supervisor returned an empty response")
            try:
                envelope = json.loads(text)
            except (ValueError, RecursionError):
                envelope = None
            if isinstance(envelope, dict):
                if envelope.get("error") or envelope.get("is_error") or envelope.get("type") == "error":
                    if AUTH_ERROR_RE.search(text):
                        raise SupervisorAuthError(f"The supervisor ({supervisor.name}) rejected the login. "
                                                  "Check the CLI authorization.")
                    if CONTEXT_ERROR_RE.search(text):
                        raise SupervisorContextError("the supervisor rejected a too-long context")
                    raise SupervisorResponseError("the supervisor returned a JSON response with an error")
                if envelope.get("tool_calls") or envelope.get("finish_reason") == "tool_calls":
                    raise SupervisorResponseError("the supervisor returned a tool call instead of text")
            return validate(text)
        except SupervisorResponseError as error:
            if isinstance(error, SupervisorContextError):
                context_level += 1
            if attempt == len(SUPERVISOR_RETRY_DELAYS):
                raise SupervisorResponseError(f"{error}. Made {attempt + 1} attempt{'s' if attempt else ''}") from None
            if on_retry is not None:
                on_retry(attempt + 2)
            if cancel.wait(SUPERVISOR_RETRY_DELAYS[attempt]):
                raise Cancelled() from None


def cli_error_lines(text: str) -> str:
    """Unique "ERROR: …" lines from the CLI output (no repeats), joined into one sentence."""
    seen: List[str] = []
    for m in CLI_ERROR_LINE_RE.finditer(text or ""):
        line = m.group(1).strip()
        if line and line not in seen:
            seen.append(line)
    return " ".join(seen)


def _short(text: str) -> str:
    text = (text or "").strip()
    return text if len(text) <= ERROR_MAX else text[: ERROR_MAX - 1] + "…"


# --- CLI process environment ---------------------------------------------------------
# Explicit, off-by-default option: your own OAuth token for `claude`. Read only at runtime
# (never logged or stored); passed to the subprocess as CLAUDE_CODE_OAUTH_TOKEN.
TOKEN_OPTION = "ARCHIMEDEV_CLAUDE_OAUTH_TOKEN"
# Variables with tokens and session context inherited e.g. from an Agentaro (Claude Code) run:
# we remove everything with these prefixes so the CLI uses the user's normal login
# (~/.claude and the macOS keychain), not a short-lived token of someone else's finished session.
STRIP_PREFIXES = ("CLAUDE_", "ANTHROPIC_")
STRIP_NAMES = frozenset({"CLAUDECODE", TOKEN_OPTION})
AUTH_ERROR_RE = re.compile(r"\b401\b|failed to authenticate|oauth access token has expired"
                           r"|invalid api key|please run /login|invalid_grant|invalid_token"
                           r"|(?:access |oauth )?token (?:has )?expired", re.IGNORECASE)
# Out of credits / account limit at the provider — retrying won't help, the admin decides.
QUOTA_ERROR_RE = re.compile(r"out of credits|insufficient[_ ]quota|quota exceeded|exceeded your (?:current )?quota"
                            r"|billing|usage limit|credit balance is too low", re.IGNORECASE)
# OpenCode: model unavailable (e.g. no connected Zen account, or OPENCODE_DISABLE_FREE_MODELS set).
OPENCODE_MODEL_ERROR_RE = re.compile(r"model unavailable|no model is available|model not found"
                                     r"|provider .*not found|unknown model", re.IGNORECASE)
OPENCODE_REGION_RE = re.compile(r"hosted outside (?:Europe|the EU)|select global", re.IGNORECASE)
CLI_ERROR_LINE_RE = re.compile(r"^\s*(?:ERROR|Error)\s*:\s*(.+)$", re.MULTILINE)
CLI_ERROR_PREFIX = re.compile(r"^(?:API error|error|failed to authenticate)\b", re.IGNORECASE)

_env_log_lock = threading.Lock()
_env_logged: Optional[Tuple[Tuple[str, ...], bool, bool, bool]] = None


def real_user() -> Optional[str]:
    """The process user name according to the system (not the inherited USER)."""
    try:
        return pwd.getpwuid(os.getuid()).pw_name or None
    except (KeyError, OSError):  # pragma: no cover – no entry in the user database
        return None


def real_home() -> Optional[str]:
    """The process user's home directory according to the system (not the inherited HOME)."""
    try:
        return pwd.getpwuid(os.getuid()).pw_dir or None
    except (KeyError, OSError):  # pragma: no cover – no entry in the user database
        return None


def own_token_set(base: Optional[Dict[str, str]] = None) -> bool:
    env = os.environ if base is None else base
    return bool((env.get(TOKEN_OPTION) or "").strip())


def cli_env(base: Optional[Dict[str, str]] = None, log: bool = True) -> Dict[str, str]:
    """Environment of the supervisor CLI subprocess (`claude`, `codex`) — one place for all of them.

    * removes ``CLAUDE_*``, ``ANTHROPIC_*`` and ``CLAUDECODE`` (tokens, CLAUDE_CONFIG_DIR, the parent
      Claude Code session context),
    * sets ``HOME`` to the user's real home directory when a different one is inherited,
    * fills in ``PATH`` and ``TMPDIR`` when missing (``CODEX_HOME`` passes through unchanged),
    * only when the explicit ``ARCHIMEDEV_CLAUDE_OAUTH_TOKEN`` option is set, passes its value as
      ``CLAUDE_CODE_OAUTH_TOKEN``,
    * logs (stderr) the NAMES of removed variables — never the values.
    """
    src = dict(os.environ if base is None else base)
    token = (src.get(TOKEN_OPTION) or "").strip()
    removed = sorted(k for k in src if k in STRIP_NAMES or k.startswith(STRIP_PREFIXES))
    env = {k: v for k, v in src.items() if k not in removed}
    home = real_home()
    home_fixed = bool(home) and src.get("HOME") != home
    if home_fixed:
        env["HOME"] = home  # type: ignore[assignment]
    # On macOS `claude` looks up the login in the keychain under the USER account; without USER (server
    # started by a process manager with a stripped environment) it reports "Not logged in"
    # even though the user is logged in.
    user_fixed = False
    user = real_user()
    for name in ("USER", "LOGNAME"):
        if user and not env.get(name):
            env[name] = user
            user_fixed = True
    if not env.get("PATH"):
        env["PATH"] = DEFAULT_PATH
    if not env.get("TMPDIR"):
        env["TMPDIR"] = tempfile.gettempdir()
    if token:
        env["CLAUDE_CODE_OAUTH_TOKEN"] = token
    if log:
        _log_env(tuple(k for k in removed if k != TOKEN_OPTION), home_fixed, bool(token), user_fixed)
    return env


def _log_env(removed: Tuple[str, ...], home_fixed: bool, token: bool,
             user_fixed: bool = False) -> None:
    """One log line on the first call and on every change — names only."""
    global _env_logged
    state = (removed, home_fixed, token, user_fixed)
    with _env_log_lock:
        if state == _env_logged or os.environ.get("ARCHIMEDEV_QUIET") == "1":
            _env_logged = state
            return
        _env_logged = state
    parts = [f"removed from the supervisor CLI environment: {', '.join(removed)}" if removed
             else "supervisor CLI environment has no inherited CLAUDE_*/ANTHROPIC_* variables"]
    if home_fixed:
        parts.append("HOME set to the user's home directory")
    if user_fixed:
        parts.append("filled in missing USER/LOGNAME")
    if token:
        parts.append(f"using own token from {TOKEN_OPTION} (value not logged)")
    try:
        print("cke: " + "; ".join(parts), file=sys.stderr, flush=True)
    except Exception:  # noqa: BLE001 – logging must not break the call
        pass


def auth_error_message(prog: str, token: bool) -> str:
    """Readable message for 401 / "Failed to authenticate" (without the raw CLI output).

    The own-token option only applies to `claude` — for codex we suggest `codex login`.
    """
    if os.path.basename(prog) == "opencode":
        return ("the supervisor cannot log in (401): OpenCode has no OpenCode Zen account. "
                "What to do: run `opencode` in a terminal, type `/connect` and connect an OpenCode "
                "account (free models require one too), or set OPENCODE_API_KEY "
                "in the server environment; then restart the Archimedev server.")
    if os.path.basename(prog) == "codex":
        return ("the supervisor cannot log in (401): the `codex` login has expired or is "
                "invalid. What to do: run `codex login` in a terminal and log in, "
                "then restart the Archimedev server.")
    cause = (f"the own token from {TOKEN_OPTION} has expired or is invalid" if token
             else f"the `{prog}` login has expired or is invalid")
    return (f"the supervisor cannot log in (401): {cause}. What to do: run `{prog}` "
            f"in a terminal and log in, restart the Archimedev server and check "
            f"that the own-token option {TOKEN_OPTION} is not set.")


# --- codex: settings directory and outer sandbox -----------------------------------------
def outer_sandbox(env: Optional[Dict[str, str]] = None) -> bool:
    """Whether the process already runs in an outer sandbox (e.g. started from an Agentaro run)."""
    src = os.environ if env is None else env
    return any((src.get(k) or "").strip() for k in OUTER_SANDBOX_VARS)


def opencode_model(model: Optional[str]) -> str:
    """OpenCode model as ``provider/model``; a bare name → a model from OpenCode Zen."""
    model = (model or "").strip() or OPENCODE_DEFAULT_MODEL
    return model if "/" in model else f"opencode/{model}"


def _version_key(name: str) -> Tuple[int, ...]:
    return tuple(int(p) for p in re.findall(r"\d+", name.split("-")[0]))


def find_program(prog: str, env: Optional[Dict[str, str]] = None) -> Optional[str]:
    """Path of the CLI program: from PATH, and for `opencode` also the desktop app's CLI
    (``~/Library/Application Support/ai.opencode.desktop/cli/<version>/opencode-cli``,
    newest version) and ``~/.opencode/bin/opencode`` (install script)."""
    src = os.environ if env is None else env
    found = shutil.which(prog, path=src.get("PATH"))
    if found or os.path.basename(prog) != "opencode" or os.sep in prog:
        return found
    home = real_home() or src.get("HOME") or os.path.expanduser("~")
    candidates = [os.path.join(home, ".opencode", "bin", "opencode")]
    root = os.path.join(home, OPENCODE_DESKTOP_CLI)
    try:
        versions = sorted(os.listdir(root), key=_version_key, reverse=True)
    except OSError:
        versions = []
    candidates = [os.path.join(root, v, "opencode-cli") for v in versions] + candidates
    return next((c for c in candidates if os.path.isfile(c) and os.access(c, os.X_OK)), None)


def with_model(cmd: List[str], model: Optional[str]) -> List[str]:
    """Adds the model choice to the CLI command: `claude … --model M`, `codex exec … -m M -`,
    `opencode run --model provider/M` (no model — the free DeepSeek V4.1 Flash)."""
    if os.path.basename(cmd[0]) == "opencode":
        return list(cmd) + ["--model", opencode_model(model)]
    if not model:
        return list(cmd)
    cmd = list(cmd)
    if os.path.basename(cmd[0]) == "codex":
        at = len(cmd) - 1 if cmd[-1] == "-" else len(cmd)
        return cmd[:at] + ["-m", model] + cmd[at:]
    return cmd + ["--model", model]


def codex_command(env: Optional[Dict[str, str]] = None) -> List[str]:
    """The `codex exec` command. Inside an outer sandbox, without codex's nested sandbox.

    The supervisor runs no commands, and Seatbelt nested in Seatbelt ends with
    "Operation not permitted" — then the outer sandbox provides the restrictions.
    """
    cmd = list(SUPERVISOR_COMMANDS["codex"])
    if outer_sandbox(env):
        cmd[cmd.index("--sandbox") + 1] = "danger-full-access"
    return cmd


def codex_home(env: Optional[Dict[str, str]] = None) -> str:
    """codex settings and login directory: ``$CODEX_HOME`` or ``~/.codex`` (we do not copy it)."""
    src = os.environ if env is None else env
    explicit = (src.get("CODEX_HOME") or "").strip()
    if explicit:
        return explicit
    return os.path.join(src.get("HOME") or real_home() or os.path.expanduser("~"), ".codex")


def dir_writable(path: str) -> bool:
    """Tries writing a file in the directory (os.access does not see Seatbelt restrictions)."""
    try:
        fd, probe = tempfile.mkstemp(prefix=".archimedev-probe-", dir=path)
    except OSError:
        return False
    os.close(fd)
    try:
        os.unlink(probe)
    except OSError:
        pass
    return True


SANDBOX_STDERR_RE = re.compile(r"operation not permitted", re.IGNORECASE)


def codex_sandbox_message(home: str) -> str:
    """Message: codex cannot write to its directory — what to do."""
    rh = real_home()
    shown = "~" + home[len(rh):] if rh and home.startswith(rh + os.sep) else home
    return (f"codex cannot start: it has no write access to its settings directory ({shown}). "
            f"Most common cause: the Archimedev server was started in a restricted "
            f"environment (sandbox), e.g. from an agent run. What to do: {RESTART_HINT}")


# --- server started inside an agent run's sandbox --------------------------------------
# Start the server from a normal terminal, never from inside an agent run's sandbox.
RESTART_HINT = (f"stop this process and start it again from a normal terminal in the project directory: "
                f"`{SERVE_COMMAND}`. Until then the model CLIs may not work.")
# Variables set by a Claude Code session (agent run) — names only, values never read.
AGENT_SESSION_VARS = ("CLAUDECODE", "CLAUDE_CODE_SESSION_ID", "CLAUDE_CODE_ENTRYPOINT")


def sandbox_status(env: Optional[Dict[str, str]] = None,
                   probe_dir: Optional[str] = None) -> Dict[str, object]:
    """Whether the server runs inside an agent run's sandbox. Returns ``{detected, reasons, message}``.

    Three independent signals (``reasons`` holds names only, never variable values):
    * ``SANDBOX_RUNTIME`` / ``CODEX_SANDBOX`` — outer sandbox markers (Seatbelt),
    * ``CLAUDECODE`` / ``CLAUDE_CODE_SESSION_ID`` / ``CLAUDE_CODE_ENTRYPOINT`` — a child
      process of a Claude Code session (agent run; hence inherited, expiring tokens),
    * a write probe in the home directory (``probe_dir``, the real ``~`` by default) — the run's
      sandbox forbids it, a normal terminal does not (the probe file is removed right away).
    """
    src = os.environ if env is None else env
    reasons: List[str] = []
    markers = [k for k in OUTER_SANDBOX_VARS if (src.get(k) or "").strip()]
    if markers:
        reasons.append(f"sandbox variables: {', '.join(markers)}")
    session = [k for k in AGENT_SESSION_VARS if (src.get(k) or "").strip()]
    if session:
        reasons.append(f"process from a Claude Code session (agent run): {', '.join(session)}")
    home = probe_dir if probe_dir is not None else real_home()
    if home and os.path.isdir(home) and not dir_writable(home):
        reasons.append("no write access to the home directory (~)")
    detected = bool(reasons)
    message = ""
    if detected:
        message = (f"The Archimedev server runs inside an agent run's sandbox ({'; '.join(reasons)}). "
                   f"Effects: claude may get an inherited, expiring token (401), codex "
                   f"fails with \"Operation not permitted\", and a later agent run cannot "
                   f"stop or restart this process. What to do: {RESTART_HINT}")
    return {"detected": detected, "reasons": reasons, "message": message}


class SupervisorEnvError(BackendError):
    """The supervisor CLI cannot start in this environment (sandbox) — the message says what to do."""


# --- supervisor (CLI) -----------------------------------------------------------------
class CliSupervisor:
    """Supervisor as a CLI process; ``Stop`` kills the process."""

    def __init__(self, name: str, command: Optional[List[str]] = None,
                 timeout: Optional[float] = None, model: Optional[str] = None):
        if command is None and name not in SUPERVISOR_COMMANDS:
            raise BackendError(f"unknown supervisor: {name}")
        self.name = name
        self.custom_command = command is not None
        self.command = list(command or SUPERVISOR_COMMANDS[name])
        self.timeout = timeout or SUPERVISOR_TIMEOUT
        self.model = model  # from data/config.json (supervisor.model / supervisor.models)

    @property
    def is_codex(self) -> bool:
        return os.path.basename(self.command[0]) == "codex"

    @property
    def is_opencode(self) -> bool:
        return os.path.basename(self.command[0]) == "opencode"

    def argv(self, env: Dict[str, str], prompt: Optional[str] = None) -> List[str]:
        if self.custom_command:
            cmd = list(self.command)
        else:
            cmd = with_model(codex_command(env) if self.name == "codex" else self.command, self.model)
        if self.is_opencode:
            cmd[0] = find_program(cmd[0], env) or cmd[0]
            if prompt is not None:
                cmd.append(prompt)
        return cmd

    def prepare_cwd(self, cwd: str) -> None:
        """OpenCode: project config with a tool-less agent in the empty working directory."""
        if self.is_opencode:
            with open(os.path.join(cwd, "opencode.json"), "w", encoding="utf-8") as fh:
                json.dump(OPENCODE_CONFIG, fh, ensure_ascii=False, indent=2)

    def check_codex_home(self, env: Dict[str, str]) -> None:
        """codex writes to its directory on every start (PATH aliases, app-server state)."""
        home = codex_home(env)
        if os.path.isdir(home) and not dir_writable(home):
            raise SupervisorEnvError(codex_sandbox_message(home))

    def check(self) -> None:
        """Quick check before the loop starts: program in PATH; for codex — a writable directory."""
        if find_program(self.command[0], cli_env(log=False)) is None:
            raise BackendError(f"program `{self.command[0]}` not found in PATH — "
                               f"install and log in to the supervisor CLI or choose another supervisor")
        if self.is_codex:
            self.check_codex_home(cli_env(log=False))

    def complete(self, prompt: str, cancel: threading.Event) -> str:
        prog = self.command[0]
        if cancel.is_set():
            raise Cancelled()
        if self.is_opencode and len(prompt.encode("utf-8")) > OPENCODE_PROMPT_BYTES:
            raise SupervisorContextError(f"prompt for `{prog}` exceeds {OPENCODE_PROMPT_BYTES // 1024} KiB")
        env = cli_env()
        if self.is_codex:
            self.check_codex_home(env)
        with tempfile.TemporaryDirectory(prefix="archimedev-") as cwd:
            self.prepare_cwd(cwd)
            # Popen(cwd=…) does not change the inherited PWD, and OpenCode takes the project
            # directory from it: without this it reads the config from the server directory and
            # enables the `build` agent with shell tools instead of the tool-less one from opencode.json.
            env = dict(env, PWD=cwd)
            try:
                proc = subprocess.Popen(self.argv(env, prompt), stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                        stderr=subprocess.PIPE, text=True, encoding="utf-8",
                                        errors="replace", start_new_session=True, cwd=cwd, env=env)
            except FileNotFoundError:
                raise BackendError(f"program `{prog}` not found in PATH") from None
            except OSError as e:
                raise BackendError(_short(f"failed to start `{prog}`: {e}")) from None
            deadline = time.monotonic() + self.timeout
            # OpenCode got the prompt as an argument — stdin is closed empty.
            data: Optional[str] = "" if self.is_opencode else prompt
            try:
                while True:
                    if cancel.is_set():
                        raise Cancelled()
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        raise SupervisorResponseError(f"`{prog}` did not respond within {self.timeout:g} s")
                    try:
                        out, err = proc.communicate(data, timeout=min(POLL, remaining))
                        break
                    except subprocess.TimeoutExpired:
                        data = None  # later calls only wait
            except BaseException:
                # Descendants may inherit the pipes and block communicate() after only the CLI is killed.
                try:
                    os.killpg(proc.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                for pipe in (proc.stdin, proc.stdout, proc.stderr):
                    pipe.close()
                proc.wait(timeout=1)
                raise
        if cancel.is_set():
            raise Cancelled()
        # Provider errors may land on stderr with a zero exit code and empty stdout.
        out = ANSI_RE.sub("", out or "").strip()
        err = ANSI_RE.sub("", err or "")
        if proc.returncode != 0 or not out or CLI_ERROR_PREFIX.match(out):
            # codex echoes the whole prompt on stderr; when there are "ERROR: …" lines we diagnose only
            # those, so words from the task (e.g. "timeout", "401") do not pose as a provider error.
            errors = cli_error_lines(f"{err or ''}\n{out or ''}")
            diagnostic = errors or f"{err or ''}\n{out or ''}"
            if AUTH_ERROR_RE.search(diagnostic):
                raise SupervisorAuthError(auth_error_message(prog, own_token_set()))
            if self.is_codex and SANDBOX_STDERR_RE.search(err or ""):
                raise SupervisorEnvError(codex_sandbox_message(codex_home(env)))
            if self.is_opencode and OPENCODE_MODEL_ERROR_RE.search(diagnostic):
                raise BackendError(_short(
                    f"OpenCode does not have the model `{opencode_model(self.model)}` "
                    f"({errors or diagnostic.strip()}). What to do: connect an "
                    f"OpenCode account (`opencode`, then `/connect`) or set another model in "
                    f"data/config.json → supervisor.models.opencode and restart the server."))
            if self.is_opencode and OPENCODE_REGION_RE.search(diagnostic):
                raise BackendError(_short(
                    f"OpenCode rejected the model `{opencode_model(self.model)}`: it is hosted outside the EU "
                    f"and the US, and the account allows only those regions. What to do: in the OpenCode "
                    f"console (opencode.ai/console → Settings → Privacy → Regions) choose \"Global\" or "
                    f"set another model in data/config.json → supervisor.models.opencode."))
            if self.is_opencode and QUOTA_ERROR_RE.search(diagnostic):
                raise BackendError(_short(
                    f"OpenCode Zen used up the free limit for `{opencode_model(self.model)}` "
                    f"({errors or diagnostic.strip()}). What to do: connect an OpenCode account "
                    f"(`opencode auth login` or `/connect` in the app) or set "
                    f"OPENCODE_API_KEY, or choose another supervisor; then resume the run."))
            if QUOTA_ERROR_RE.search(diagnostic):
                raise BackendError(_short(
                    f"the `{prog}` provider account is out of credits or has hit its limit "
                    f"({errors or 'provider message in the log'}). What to do: choose another supervisor "
                    f"or ask the account owner to top it up, then resume the run."))
            if CONTEXT_ERROR_RE.search(diagnostic):
                raise SupervisorContextError(f"`{prog}` rejected a too-long context")
            if TRANSIENT_CLI_RE.search(diagnostic):
                raise SupervisorResponseError(f"`{prog}` reported a transient network or service error")
            if proc.returncode != 0 or (not out and errors):
                # Only the "ERROR: …" lines instead of the codex header (version, model, whole prompt).
                raise BackendError(_short(
                    f"`{prog}` exited with code {proc.returncode}: {errors or err or out}"))
        if not out:
            raise SupervisorResponseError(f"`{prog}` returned an empty response")
        return out


# --- executor (Ollama) ----------------------------------------------------------------
def ollama_host() -> str:
    host = os.environ.get("OLLAMA_HOST", "").strip() or "http://127.0.0.1:11434"
    if "://" not in host:
        host = "http://" + host
    return host.replace("://0.0.0.0", "://127.0.0.1").rstrip("/")


def _open_ollama(req: urllib.request.Request, timeout: float):
    if req.type == "https" and sys.platform == "darwin":
        # A relocated Python framework can point at a CA bundle that was never installed.
        paths = ssl.get_default_verify_paths()
        if not (paths.cafile or paths.capath or os.environ.get("SSL_CERT_FILE") or os.environ.get("SSL_CERT_DIR")):
            if os.path.isfile("/etc/ssl/cert.pem"):
                context = ssl.create_default_context(cafile="/etc/ssl/cert.pem")
                return urllib.request.urlopen(req, timeout=timeout, context=context)
    return urllib.request.urlopen(req, timeout=timeout)


def remote_ollama_models(host: str) -> List[str]:
    """Read installed model tags, including embedding models, without loading weights."""
    try:
        req = urllib.request.Request(host.rstrip("/") + "/api/tags")
        with _open_ollama(req, timeout=8) as response:
            raw = response.read(2 * 1024 * 1024 + 1)
        if len(raw) > 2 * 1024 * 1024:
            raise ValueError
        payload = json.loads(raw)
        models = payload.get("models") if isinstance(payload, dict) else None
        if not isinstance(models, list) or not all(
            isinstance(item, dict) and isinstance(item.get("name"), str) and item["name"] for item in models
        ):
            raise ValueError
        return sorted({item["name"] for item in models})
    except urllib.error.HTTPError as error:
        error.close()
        raise BackendError(f"HTTP {error.code} {error.reason}") from None
    except (OSError, http.client.HTTPException) as error:
        raise BackendError(str(getattr(error, "reason", error))) from None
    except (ValueError, RecursionError):
        raise BackendError("Invalid Ollama model list") from None


def parse_ollama_models(text: str) -> List[str]:
    """Model names from `ollama list` output (first column, without the `NAME ...` header)."""
    lines = [ln for ln in (text or "").splitlines() if ln.strip()]
    if lines and lines[0].split()[0].upper() == "NAME":
        lines = lines[1:]
    return [ln.split()[0] for ln in lines]


def parse_ollama_list(text: str) -> Optional[str]:
    """First model from `ollama list`; no models → None."""
    models = parse_ollama_models(text)
    return models[0] if models else None


def parse_capabilities(text: str) -> Optional[List[str]]:
    """The `Capabilities` section of `ollama show <model>` output; no section → None (old Ollama)."""
    caps: Optional[List[str]] = None
    for line in (text or "").splitlines():
        if not line.strip():
            continue
        indent = len(line) - len(line.lstrip())
        word = line.strip()
        if caps is None:
            if word.lower() == "capabilities":
                caps, head = [], indent
            continue
        if indent <= head:
            break
        caps.append(word.split()[0].lower())
    return caps


EMBED_NAME_RE = re.compile(r"embed|bge|minilm|e5-|gte-|rerank", re.IGNORECASE)


def can_chat(model: str) -> bool:
    """Whether the Ollama model can generate text (`completion`) — embedding models cannot."""
    try:
        proc = subprocess.run(["ollama", "show", model], capture_output=True, text=True, timeout=15)
        caps = parse_capabilities(proc.stdout) if proc.returncode == 0 else None
    except (OSError, subprocess.TimeoutExpired):
        caps = None
    if caps is None:  # no information → guess by name
        return not EMBED_NAME_RE.search(model)
    return "completion" in caps


def _same_model(a: str, b: str) -> bool:
    norm = (lambda m: m if ":" in m else m + ":latest")
    return norm(a) == norm(b)


def executor_status(preferred: Optional[str] = None) -> Tuple[Optional[str], Optional[str]]:
    """(model, error). Order: ARCHIMEDEV_EXECUTOR_MODEL, then ``preferred`` (executor.model
    from data/config.json) when it is in `ollama list`, then the first model from `ollama list` that
    can generate text (skips embedding models, e.g. bge-m3)."""
    forced = os.environ.get("ARCHIMEDEV_EXECUTOR_MODEL", "").strip()
    if forced:
        return forced, None
    try:
        proc = subprocess.run(["ollama", "list"], capture_output=True, text=True, timeout=15)
    except FileNotFoundError:
        return None, ("program `ollama` not found in PATH — install Ollama "
                      "(https://ollama.com) or set ARCHIMEDEV_EXECUTOR_MODEL")
    except subprocess.TimeoutExpired:
        return None, "`ollama list` did not respond within 15 s — is Ollama running?"
    if proc.returncode != 0:
        return None, _short("Ollama is not responding (run `ollama serve`): "
                            + (proc.stderr or proc.stdout))
    models = parse_ollama_models(proc.stdout)
    if not models:
        return None, "Ollama has no models — pull one: `ollama pull <model>`"
    if preferred:
        for m in models:
            if _same_model(m, preferred) and can_chat(m):
                return m, None
        _log_once(f"cke: executor model `{preferred}` from config.json is not installed "
                  f"in Ollama (`ollama pull {preferred}`) — picking another one from `ollama list`")
    for m in models:
        if can_chat(m):
            return m, None
    return None, ("Ollama only has models that cannot generate text (e.g. embedding models: "
                  f"{', '.join(models)}) — pull a chat model: `ollama pull <model>`")


_logged_once: set = set()


def _log_once(text: str) -> None:
    if text in _logged_once or os.environ.get("ARCHIMEDEV_QUIET") == "1":
        return
    _logged_once.add(text)
    print(text, file=sys.stderr, flush=True)


def _http_exchange(req: urllib.request.Request, timeout: float, cancel: threading.Event,
                   *, stream: bool = False) -> Iterator[Union[bytes, Tuple[int, str]]]:
    """Reads the response with a limit on the whole request, even when data keeps arriving."""
    # Also bound the reader thread's socket while waiting for the first response header.
    preparation_deadline = getattr(cancel, "deadline_monotonic", None)
    if preparation_deadline is not None:
        timeout = min(timeout, preparation_deadline - time.monotonic())
        if timeout <= 0:
            raise Cancelled()
    deadline = time.monotonic() + timeout
    done = threading.Event()
    received: queue.Queue = queue.Queue(maxsize=32)
    connection: Dict[str, socket.socket] = {}

    def send(item) -> None:
        while not done.is_set():
            try:
                received.put(item, timeout=POLL)
                return
            except queue.Full:
                continue

    def read() -> None:
        try:
            try:
                resp = _open_ollama(req, timeout)
            except urllib.error.HTTPError as error:
                resp = error
            with resp:
                # close() alone from another thread may wait on the HTTPResponse read lock.
                fp = getattr(resp, "fp", None)
                raw = getattr(getattr(fp, "fp", fp), "raw", None)
                sock = getattr(raw, "_sock", None)
                if sock is not None:
                    connection["socket"] = sock
                if not done.is_set():
                    if isinstance(resp, urllib.error.HTTPError):
                        send((resp.code, resp.read(4096).decode("utf-8", "replace")))
                    else:
                        for part in resp if stream else (resp.read(),):
                            if done.is_set():
                                return
                            send(part)
        except Exception as error:
            send(error)
        finally:
            send(None)

    threading.Thread(target=read, daemon=True).start()
    try:
        while True:
            if cancel.is_set():
                raise Cancelled()
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError()
            try:
                item = received.get(timeout=min(POLL, remaining))
            except queue.Empty:
                continue
            if item is None:
                return
            if isinstance(item, Exception):
                raise item
            yield item
    finally:
        done.set()
        sock = connection.get("socket")
        if sock is not None:
            try:
                sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            finally:
                sock.close()


OLLAMA_CONTEXT_DEFAULT = 4096
OLLAMA_OUTPUT_DEFAULT = 2048
# Upper bound for the budget after `length` (≈13 min at 20 tok/s); a higher `num_predict` from settings stays.
OLLAMA_OUTPUT_RETRY_CEILING = 16384
OLLAMA_KEEP_ALIVE = "5m"
EXECUTOR_RETRY_DELAYS = (1, 2)
TRUNCATED_NOTE = ("\n\n[Archimedev: answer cut off after {budget} tokens (done_reason=length). "
                  "Supervisor, ask for a shorter answer or for it to continue from where it was cut off.]")


# Model repetition loop: the same fragment repeated over and over (e.g. a bullet list after code).
# Unstopped, it runs until the budget is used up, and the last attempt's budget = the whole model window.
LOOP_NOTE = ("\n\n[Archimedev: the model started repeating the same fragment over and over — stopped, "
             "repetitions removed. Supervisor, assess what was produced before the repetition loop.]")
# Ollama options for a retry after a repetition loop: repeat penalty and less deterministic sampling.
ANTI_LOOP_OPTIONS = {"repeat_penalty": 1.15, "repeat_last_n": 1024, "temperature": 0.7}
LOOP_CHECK_EVERY = 256     # characters added since the previous check
LOOP_WINDOW = 16000        # checked tail of the text (characters)
LOOP_PROBE = 24            # length of the tail whose earlier occurrences we look for
LOOP_UNIT_CHARS = 4000       # longest repeated fragment (characters)
LOOP_MIN_SPAN = 400        # shortest total span of repetitions treated as a loop


def find_loop(text: str) -> Optional[int]:
    """Index from which the end of ``text`` is repetitions of one fragment (the first copy stays).

    Loop = the same fragment (≥ ``LOOP_PROBE`` characters) at least 3 times in a row at the end of
    the text (5 times for fragments shorter than 200 characters) and ≥ ``LOOP_MIN_SPAN`` characters in total.
    ``None`` — no loop. Only checks the last ``LOOP_WINDOW`` characters.
    """
    offset = max(0, len(text) - LOOP_WINDOW)
    tail = text[offset:]
    n = len(tail)
    if n < LOOP_MIN_SPAN:
        return None
    key = tail[-LOOP_PROBE:]
    pos = n - LOOP_PROBE
    for _ in range(64):
        pos = tail.rfind(key, 0, pos)
        if pos < 0:
            return None
        unit = n - LOOP_PROBE - pos
        if unit > LOOP_UNIT_CHARS:
            return None
        if unit < LOOP_PROBE:
            continue
        need = 3 if unit >= 200 else 5
        if unit * need > n:
            return None
        block = tail[n - unit:]
        count = 1
        while (count + 1) * unit <= n and tail[n - (count + 1) * unit:n - count * unit] == block:
            count += 1
        if count >= need and unit * count >= LOOP_MIN_SPAN:
            cut = n - (count - 1) * unit
            # End on a full line: without the cut-off start of the next repetition.
            nl = tail.rfind("\n", cut - unit, cut)
            return offset + (nl + 1 if nl >= 0 else cut)
    return None


def _positive_int(value: object) -> Optional[int]:
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        if isinstance(value, float) and not math.isfinite(value):
            return None
        return int(value) if value >= 1 else None
    return None


def _context_limit(metadata: dict) -> Optional[int]:
    info = metadata.get("model_info")
    if not isinstance(info, dict):
        return None
    architecture = info.get("general.architecture")
    primary = _positive_int(info.get(f"{architecture}.context_length"))
    if primary:
        return primary
    limits = [_positive_int(value) for key, value in info.items()
              if key.endswith(".context_length")]
    return min((limit for limit in limits if limit), default=None)


def _message_tokens(message: Message) -> int:
    # Approximation for prose and code, with overhead for role markers.
    size = len(message["content"].encode("utf-8"))
    return (size + 2) // 3 + 12


# Minimum room for the answer that we leave after trimming the prompt to the model window.
OLLAMA_OUTPUT_FLOOR = 1024
# Marker in place of the cut-out middle of a too-long message (prompt larger than the model window).
CUT_NOTE = "\n\n[… Archimedev: omitted {chars} characters to fit in the model window …]\n\n"


def _cut_middle(text: str, tokens: int) -> str:
    """Shortens text to about ``tokens`` tokens: the start and end stay, the middle is dropped."""
    keep = max(0, tokens - 40) * 3  # inverse of the approximation in _message_tokens
    raw = text.encode("utf-8")
    if len(raw) <= keep:
        return text
    head = raw[: keep * 2 // 3].decode("utf-8", "ignore")
    tail = raw[len(raw) - keep // 3:].decode("utf-8", "ignore") if keep // 3 else ""
    return head + CUT_NOTE.format(chars=len(text) - len(head) - len(tail)) + tail


def _shrink(messages: List[Message], start: int, budget: int) -> List[Message]:
    """Shortens the longest messages (except the system prompt) until the prompt fits in ``budget``.

    Last resort: better to answer the task with the middle of a long attempt or review omitted
    than to stop the loop with a context window error.
    """
    out = [dict(m) for m in messages]
    while True:
        total = 128 + sum(_message_tokens(m) for m in out)
        if total <= budget:
            return out
        candidates = [i for i in range(start, len(out)) if _message_tokens(out[i]) > 200]
        if not candidates:
            return out
        i = max(candidates, key=lambda k: _message_tokens(out[k]))
        cost = _message_tokens(out[i])
        target = max(150, cost - (total - budget) - 64)
        shorter = _cut_middle(out[i]["content"], target)
        if _message_tokens({"content": shorter}) >= cost:
            return out
        out[i]["content"] = shorter


def _fit_context(messages: List[Message], minimum: int, limit: int, output: int
                 ) -> Tuple[List[Message], int, int]:
    """(messages, num_ctx, num_predict). The window grows with the prompt up to the model limit.

    History is dropped only to leave the usual reserve for the answer (at most
    ``OLLAMA_OUTPUT_RETRY_CEILING``); a larger budget (the last attempt after `length`) gets the rest
    of the model window. When the prompt does not fit even without history, the longest messages are
    cut in the middle. The system prompt and any selected CKE records are kept whole.
    """
    reserve = min(output, OLLAMA_OUTPUT_RETRY_CEILING)
    costs = [_message_tokens(message) for message in messages]
    prompt = 128 + sum(costs)  # template overhead and the answer-start marker
    start = messages.history_start if isinstance(messages, ExecutorMessages) else 0
    end = messages.history_end if isinstance(messages, ExecutorMessages) else 0
    latest = next((index for index in range(end - 1, start - 1, -1)
                   if messages[index]["role"] == "user"), start)
    # Whole old exchanges go first (from an admin message to the next one).
    # The current task, the last attempt and its review are outside the trimmed history.
    keep_from = start
    while prompt + reserve > limit and keep_from < end:
        if keep_from == latest and prompt + min(reserve, OLLAMA_OUTPUT_DEFAULT) <= limit:
            break  # keep the latest exchange when there is room left for a normal answer
        prompt -= costs[keep_from]
        keep_from += 1
        while keep_from < end and messages[keep_from]["role"] != "user":
            prompt -= costs[keep_from]
            keep_from += 1

    kept = messages[:start] + messages[keep_from:]
    floor = min(OLLAMA_OUTPUT_FLOOR, max(1, limit // 4))
    if prompt + floor > limit:
        protect = 1 if kept and kept[0].get("role") == "system" else 0  # the system prompt stays
        kept = _shrink(kept, max(start, protect), limit - floor)
        prompt = 128 + sum(_message_tokens(m) for m in kept)
        if prompt >= limit:
            reason = ("The system prompt and CKE procedures do not fit in the model window" if start > 1 else
                      "The system prompt alone does not fit in the model window")
            raise ExecutorResponseError(f"Ollama context window exceeded ({limit} tokens). {reason}", retryable=False)
    output = min(output, limit - prompt)
    needed = ((prompt + output + 1023) // 1024) * 1024
    context = min(limit, max(minimum, needed))
    return kept, context, output


def _without_thinking(metadata: dict) -> Union[bool, str]:
    controls = metadata.get("thinking")
    values = controls.get("values") if isinstance(controls, dict) else None
    if isinstance(values, list) and not any(value is False for value in values):
        return next((value for value in values if isinstance(value, str)), False)
    return False


# Answer budget and thinking mode that worked after `length`, remembered per model (Ollama
# address + model) for the server's lifetime: every run has a new adapter, and without this every
# task wasted its first attempt on a cut-off answer and wrote the answer a second time (v0.10.0).
_LEARNED: Dict[Tuple[str, str], Tuple[int, Optional[Union[bool, str]]]] = {}


class OllamaExecutor:
    """Executor via Ollama's `POST /api/chat` with streaming (NDJSON)."""

    def __init__(self, model: str, host: Optional[str] = None, timeout: Optional[float] = None,
                 options: Optional[Dict[str, object]] = None, *, strict: bool = False,
                 on_measurement: Optional[Callable[[dict], None]] = None):
        self.model = model
        self.host = (host or ollama_host()).rstrip("/")
        self.timeout = timeout or EXECUTOR_TIMEOUT
        self.options = dict(options or {})  # Ollama options from data/config.json (executor.params)
        self.think = self.options.pop("think", None)
        self.strict = strict
        self.on_measurement = on_measurement
        self._usage: dict = {}
        self._metadata: Optional[dict] = None
        # After a successful retry due to `length`, later rounds of this run start right away
        # with the larger budget and without reasoning, instead of wasting the first attempt.
        self._learned: Optional[Tuple[int, Optional[Union[bool, str]]]] = (
            None if strict else _LEARNED.get((self.host, model)))
        # After a model repetition loop, later attempts and rounds get anti-repetition options.
        self._anti_loop = False

    def _model_missing(self, detail: str) -> BackendError:
        return BackendError(f"model `{self.model}` is not available in Ollama — pull it: "
                            f"`ollama pull {self.model}` ({_short(detail)})")

    def _request(self, path: str, payload: Dict[str, object]) -> urllib.request.Request:
        return urllib.request.Request(self.host + path, data=json.dumps(payload).encode("utf-8"),
                                      method="POST", headers={"Content-Type": "application/json"})

    def _connection_error(self, error: Exception) -> ExecutorResponseError:
        reason = getattr(error, "reason", error)
        message = f"no connection to Ollama at {self.host}: {reason}"
        number = getattr(reason, "errno", None)
        if number == errno.ECONNREFUSED:
            message += ". Check that Ollama is listening on this address and port"
        elif sys.platform == "darwin" and number in (errno.EHOSTUNREACH, errno.ENETUNREACH, errno.EACCES, errno.EPERM):
            hostname = urllib.parse.urlsplit(self.host).hostname or ""
            try:
                address = ipaddress.ip_address(hostname)
                local = address.is_private and not address.is_loopback
            except ValueError:
                local = hostname.endswith(".local")
            if local:
                message += (". Check the server Mac's LAN connection and Python's Local Network access "
                            "in System Settings > Privacy & Security > Local Network")
        return ExecutorResponseError(message)

    def _show(self, cancel: threading.Event) -> dict:
        if self._metadata is not None:
            return self._metadata
        req = self._request("/api/show", {"model": self.model})
        try:
            with closing(_http_exchange(req, min(self.timeout, 5), cancel)) as exchange:
                raw = next(exchange)
            if isinstance(raw, tuple):
                code, _ = raw
                if code in (408, 429) or (code >= 500 and code != 501):
                    raise ExecutorResponseError(f"Ollama returned HTTP {code} while reading model data")
                return {}
            metadata = json.loads(raw)
        except (OSError, http.client.HTTPException) as error:
            if isinstance(getattr(error, "reason", error), (TimeoutError, socket.timeout)):
                raise ExecutorResponseError("timed out reading Ollama model data") from None
            raise self._connection_error(error) from None
        except (StopIteration, ValueError, RecursionError):
            raise ExecutorResponseError("Ollama returned invalid JSON with model data") from None
        if isinstance(metadata, dict):
            self._metadata = metadata
            return metadata
        raise ExecutorResponseError("Ollama returned invalid model data")

    def complete(self, messages: List[Message], cancel: threading.Event,
                 on_delta: Optional[DeltaFn] = None) -> str:
        if cancel.is_set():
            raise Cancelled()
        if self.strict:
            return self._strict_complete(messages, cancel, on_delta)
        think = self.think
        ask_for_text = False
        wanted = _positive_int(self.options.get("num_predict")) or OLLAMA_OUTPUT_DEFAULT
        if self._learned is not None:
            wanted, think = max(wanted, self._learned[0]), self._learned[1]
        grew = False
        for attempt in range(len(EXECUTOR_RETRY_DELAYS) + 1):
            reason, has_thinking = None, False

            try:
                metadata = self._show(cancel)
                caps = metadata.get("capabilities")
                if isinstance(caps, list) and caps and "completion" not in caps:
                    raise BackendError(f"model `{self.model}` does not generate text in Ollama")
                minimum = _positive_int(self.options.get("num_ctx")) or OLLAMA_CONTEXT_DEFAULT
                limit = _context_limit(metadata) or max(minimum, OLLAMA_CONTEXT_DEFAULT)
                prompt = messages
                if ask_for_text:
                    prompt = messages + [{"role": "user", "content":
                                           "Answer directly with text, without calling any tools."}]
                    if isinstance(messages, ExecutorMessages):
                        prompt = ExecutorMessages(prompt, messages.history_end, messages.history_start)
                fitted, context, budget = _fit_context(prompt, minimum, limit, wanted)
                raw_text, has_thinking, reason = self._generate(
                    fitted, context, budget, cancel, on_delta, think,
                    ANTI_LOOP_OPTIONS if self._anti_loop else None)
                text = raw_text.strip()
                if reason == "loop":
                    self._anti_loop = True
                    if text and attempt == len(EXECUTOR_RETRY_DELAYS):
                        return text + LOOP_NOTE
                    raise ExecutorResponseError(
                        "the model started repeating the same fragment over and over (repetition loop) — stopped"
                        + (" in reasoning (thinking)" if has_thinking and not text else ""))
                if reason == "length":
                    if text and attempt == len(EXECUTOR_RETRY_DELAYS):
                        # Last attempt: cut-off but non-empty text goes to the supervisor with a note.
                        # The review will ask for a shorter or finished answer, and the loop goes on.
                        return text + TRUNCATED_NOTE.format(budget=budget)
                    detail = f"Ollama hit the limit of {budget} tokens (done_reason=length)"
                    if has_thinking and not text:
                        detail += " and returned only reasoning (thinking)"
                    raise ExecutorResponseError(detail)
                if text:
                    if grew:
                        # The full window from the last attempt does not become the default budget (KV memory).
                        self._learned = (min(wanted, OLLAMA_OUTPUT_RETRY_CEILING), think)
                        _LEARNED[(self.host, self.model)] = self._learned
                    return text
                if has_thinking:
                    raise ExecutorResponseError("Ollama returned only reasoning (thinking)")
                raise ExecutorResponseError("Ollama returned an empty response")
            except ExecutorResponseError as error:
                if cancel.is_set():
                    raise Cancelled() from None
                if not error.retryable:
                    raise
                if attempt == len(EXECUTOR_RETRY_DELAYS):
                    raise ExecutorResponseError(
                        f"{error}. Made {attempt + 1} attempt{'s' if attempt else ''}") from None
                if on_delta is not None:
                    on_delta(None)
                if cancel.wait(EXECUTOR_RETRY_DELAYS[attempt]):
                    raise Cancelled() from None
                # A larger budget helps finish the text. When the model spent all of it
                # on thinking, limit thinking first so the window does not grow needlessly.
                # Reasoning on `length` only eats the budget, so we always turn it off, and the limit
                # grows 4× (a complete file with tests is easily 4–8k tokens; doubling
                # 2048 → 4096 was not enough in a real run).
                # The last attempt after `length` gets the whole free model window (num_predict = limit
                # minus prompt): without it an answer longer than the retry ceiling had no chance.
                if reason == "length":
                    if has_thinking:
                        think = _without_thinking(metadata)
                    if attempt + 1 == len(EXECUTOR_RETRY_DELAYS):
                        wanted = max(budget, limit)
                    else:
                        wanted = max(budget, min(4 * budget, OLLAMA_OUTPUT_RETRY_CEILING),
                                     4 * OLLAMA_OUTPUT_DEFAULT)
                    grew = True
                elif has_thinking:
                    think = _without_thinking(metadata)
                if isinstance(error, ExecutorToolError):
                    ask_for_text = True

    def _strict_complete(self, messages: List[Message], cancel: threading.Event,
                         on_delta: Optional[DeltaFn]) -> str:
        """One generation, fixed options, no trimming, adaptive retries or shared learning."""
        context = _positive_int(self.options.get("num_ctx"))
        budget = _positive_int(self.options.get("num_predict"))
        if context is None or budget is None:
            raise BackendError("strict execution requires positive num_ctx and num_predict")
        metadata = self._show(cancel)
        capabilities = metadata.get("capabilities")
        if isinstance(capabilities, list) and capabilities and "completion" not in capabilities:
            raise BackendError(f"model `{self.model}` does not generate text in Ollama")
        limit = _context_limit(metadata)
        if limit is not None and context > limit:
            raise BackendError(f"fixed context {context} exceeds the model window {limit}")
        # Conservative admission check. It never edits the task or its procedures.
        estimated = 128 + sum(32 + len(m.get("content", "").encode("utf-8")) for m in messages)
        if estimated + budget > context:
            raise ExecutorResponseError("the complete prompt and fixed output budget do not fit "
                                        "the experiment context", retryable=False)
        text, thinking, reason = self._generate(messages, context, budget, cancel, on_delta, self.think)
        if reason in ("length", "loop"):
            raise ExecutorResponseError(f"fixed generation stopped: {reason}", retryable=False)
        if not text.strip():
            raise ExecutorResponseError("the model returned no answer" +
                                        (" (thinking only)" if thinking else ""), retryable=False)
        return text.strip()

    def agent_reply(self, prompt: str, cancel: threading.Event) -> str:
        """Deliver the entire recorded Agents prompt and require a complete text response."""
        if cancel.is_set():
            raise Cancelled()
        messages = [{"role": "user", "content": prompt}]
        metadata = self._show(cancel)
        minimum = _positive_int(self.options.get("num_ctx")) or OLLAMA_CONTEXT_DEFAULT
        limit = _context_limit(metadata) or minimum
        budget = _positive_int(self.options.get("num_predict")) or 4096
        fitted, context, budget = _fit_context(messages, minimum, limit, budget)
        if fitted != messages:
            raise BackendError("The complete task and its inputs exceed the model's context window.")
        think = self.think
        if think is None and "thinking" in (metadata.get("capabilities") or ()):
            think = _without_thinking(metadata)
        for extra in (None, ANTI_LOOP_OPTIONS):
            if cancel.is_set():
                raise Cancelled()
            try:
                text, _, reason = self._generate(messages, context, budget, cancel, None, think, extra=extra)
                if reason == "loop":
                    raise ExecutorRepetitionError("The agent repeated the same fragment.")
            except ExecutorRepetitionError as exc:
                if cancel.is_set():
                    raise Cancelled() from None
                if extra is not None:
                    raise BackendError(f"{exc} The agent still repeated tokens on its second attempt.") from exc
                logging.getLogger(__name__).info("Retrying Agents generation for %s after repetition: %s",
                                                 self.model, exc)
                continue
            if reason == "length" or not text.strip():
                raise BackendError(f"The agent did not finish its response ({reason or 'empty'}).")
            return text

    def planning_reply(self, messages: List[Message], cancel: threading.Event, schema: dict) -> str:
        metadata = self._show(cancel)
        minimum = _positive_int(self.options.get("num_ctx")) or OLLAMA_CONTEXT_DEFAULT
        limit = _context_limit(metadata) or max(minimum, OLLAMA_CONTEXT_DEFAULT)
        # Leave room for a list of review findings and their per-item dispositions.
        fitted, context, budget = _fit_context(messages, minimum, limit, 1536)
        text, _, reason = self._generate(fitted, context, budget, cancel, None, False, schema=schema)
        if reason in ("loop", "length"):
            raise IncompletePlanningReply(f"{self.model} did not finish its planning reply ({reason})")
        return text

    def _generate(self, messages: List[Message], context: int, budget: int, cancel: threading.Event,
                  on_delta: Optional[DeltaFn], think: Optional[Union[bool, str]] = None,
                  extra: Optional[Dict[str, object]] = None, *, schema: Optional[dict] = None
                  ) -> Tuple[str, bool, Optional[str]]:
        if cancel.is_set():
            raise Cancelled()
        options: Dict[str, object] = {**self.options, "num_ctx": context, "num_predict": budget}
        for key, value in (extra or {}).items():
            # Anti-loop options do not lower values set higher in config.json.
            current = options.get(key)
            options[key] = max(current, value) if isinstance(current, (int, float)) else value
        payload: Dict[str, object] = {
            "model": self.model, "stream": True, "messages": messages,
            "keep_alive": OLLAMA_KEEP_ALIVE, "options": options,
        }
        if think is not None:
            payload["think"] = think
        if schema is not None:
            payload["format"] = schema
        started = time.monotonic()
        self._usage = {}
        error = None
        try:
            return self._stream(payload, cancel, on_delta)
        except BaseException as exc:
            error = type(exc).__name__
            raise
        finally:
            if self.on_measurement is not None:
                measurement = {
                    "model": self.model, "provider": "ollama", "options": dict(options),
                    "generation_calls": 1,
                    "think": think, "duration_s": time.monotonic() - started,
                    "input_tokens": self._usage.get("prompt_eval_count"),
                    "output_tokens": self._usage.get("eval_count"),
                    "usage_source": "reported" if "eval_count" in self._usage else "unavailable",
                    "cost": None, "cost_source": "unavailable", "error": error,
                    "provider_metrics": dict(self._usage),
                    "model_revision": (self._metadata or {}).get("digest"),
                }
                self.on_measurement(measurement)

    @staticmethod
    def _response_error(detail: str, *, retryable: bool = True) -> BackendError:
        cause = detail.casefold()
        if CONTEXT_ERROR_RE.search(detail):
            return ExecutorResponseError(_short(f"Ollama context window exceeded ({detail})"),
                                         retryable=False)
        if retryable and "token repeat limit reached" in cause:
            return ExecutorRepetitionError(_short(detail))
        if "timeout" in cause or "timed out" in cause or "deadline exceeded" in cause:
            return ExecutorResponseError("timed out waiting for the Ollama response")
        return ExecutorResponseError(_short(detail)) if retryable else BackendError(_short(detail))

    def _stream(self, payload: Dict[str, object], cancel: threading.Event,
                on_delta: Optional[DeltaFn]) -> Tuple[str, bool, Optional[str]]:
        req = self._request("/api/chat", payload)
        # The deadline covers the whole stream; it grows in proportion to the allowed answer length
        # so a larger budget after `length` does not end in a timeout (≈20 tok/s).
        options = payload.get("options")
        budget = _positive_int(options.get("num_predict")) if isinstance(options, dict) else None
        timeout = self.timeout if self.strict else self.timeout * max(1.0, (budget or 0) / OLLAMA_OUTPUT_DEFAULT)
        parts: List[str] = []
        thoughts: List[str] = []
        has_thinking = False
        has_tools = False
        received = False
        size = checked = 0          # answer characters: total / at the last loop check
        think_size = think_checked = 0
        try:
            with closing(_http_exchange(req, timeout, cancel, stream=True)) as exchange:
                for raw in exchange:
                    received = True
                    if isinstance(raw, tuple):
                        code, detail = raw
                        if code == 408:
                            raise ExecutorResponseError("timed out waiting for the Ollama response")
                        if code == 404 or ("model" in detail.lower() and "not found" in detail.lower()):
                            raise self._model_missing(detail)
                        raise self._response_error(f"Ollama returned HTTP {code}: {detail}",
                                                   retryable=code == 429 or code >= 500)
                    line = raw.strip()
                    if not line:
                        continue
                    try:
                        data = json.loads(line)
                    except (ValueError, UnicodeError, RecursionError):
                        raise ExecutorResponseError("Ollama returned invalid JSON") from None
                    if not isinstance(data, dict):
                        raise ExecutorResponseError("Ollama returned an invalid response frame")
                    if data.get("error"):
                        err = str(data["error"])
                        if "model" in err.lower() and "not found" in err.lower():
                            raise self._model_missing(err)
                        raise self._response_error(f"Ollama error: {err}")
                    message = data.get("message") or {}
                    if not isinstance(message, dict):
                        raise ExecutorResponseError("Ollama returned an invalid message frame")
                    thinking, chunk = message.get("thinking") or "", message.get("content") or ""
                    if not isinstance(thinking, str) or not isinstance(chunk, str):
                        raise ExecutorResponseError("Ollama returned invalid message content")
                    has_thinking = has_thinking or bool(thinking.strip())
                    has_tools = has_tools or bool(message.get("tool_calls"))
                    if chunk:
                        parts.append(chunk)
                        size += len(chunk)
                        if on_delta:
                            on_delta(chunk)
                        if size - checked >= LOOP_CHECK_EVERY:
                            checked = size
                            text = "".join(parts)
                            parts = [text]
                            cut = find_loop(text)
                            if cut is not None:  # closing the stream stops generation in Ollama
                                return text[:cut].rstrip(), has_thinking, "loop"
                    if thinking:
                        thoughts.append(thinking)
                        think_size += len(thinking)
                        if think_size - think_checked >= LOOP_CHECK_EVERY:
                            think_checked = think_size
                            joined = "".join(thoughts)
                            thoughts = [joined[-LOOP_WINDOW:]]
                            if find_loop(thoughts[0]) is not None:
                                return "".join(parts), has_thinking, "loop"
                    if data.get("done") is True:
                        for key in ("prompt_eval_count", "eval_count", "total_duration", "load_duration",
                                    "prompt_eval_duration", "eval_duration"):
                            value = data.get(key)
                            if type(value) is int and value >= 0:
                                self._usage[key] = value
                        self._usage["done_reason"] = data.get("done_reason")
                        reason = data.get("done_reason")
                        if reason is not None and not isinstance(reason, str):
                            raise ExecutorResponseError("Ollama returned an invalid done reason")
                        if has_tools or reason == "tool_calls":
                            raise ExecutorToolError(
                                "the model returned a tool call. The executor handles text responses only")
                        if reason == "error":
                            raise ExecutorResponseError("Ollama finished the response with an error")
                        return "".join(parts), has_thinking, reason
        except (Cancelled, BackendError):
            raise
        except (OSError, http.client.HTTPException) as e:
            if cancel.is_set():
                raise Cancelled() from None
            reason = getattr(e, "reason", e)
            if isinstance(reason, (TimeoutError, socket.timeout)):
                raise ExecutorResponseError("timed out waiting for the Ollama response") from None
            if not received:
                raise self._connection_error(e) from None
            raise ExecutorResponseError("connection to Ollama dropped during the response") from None
        raise ExecutorResponseError("the Ollama response stream ended before completion")


# --- backward compatibility (simple functions from v0.2.0) ------------------------------
def openai_base_url() -> str:
    """Base URL of an OpenAI-compatible server (llama.cpp, vLLM, LM Studio), e.g. http://host:8080/v1."""
    return os.environ.get("CKE_OPENAI_BASE_URL", "").strip().rstrip("/")


class OpenAICompatTeacher:
    """Teacher via `POST {base}/chat/completions` of an OpenAI-compatible server.

    No output cap is sent: reasoning models spend thousands of tokens thinking before the
    JSON, and the call is bounded by the timeout instead. Reasoning stays on by default
    because it is what lets a mid-size model catch wrong worked examples in review.
    """

    SYSTEM = "You extract cognitive procedures. Return the requested JSON in English."

    def __init__(self, model: str, base_url: Optional[str] = None, timeout: float = 600, *, think: bool = True,
                 temperature: float = 0.3):
        self.model = model
        self.base_url = (base_url or openai_base_url()).rstrip("/")
        if not self.base_url:
            raise BackendError("set the OpenAI-compatible server: data/config.json → openai.base_url "
                               "(e.g. http://host:8080/v1) or CKE_OPENAI_BASE_URL")
        self.timeout = timeout
        self.think = think
        self.temperature = temperature

    def payload(self, prompt: str) -> Dict[str, object]:
        return {"model": self.model, "temperature": self.temperature, "stream": False,
                "messages": [{"role": "system", "content": self.SYSTEM}, {"role": "user", "content": prompt}],
                "chat_template_kwargs": {"enable_thinking": self.think}}

    def _post(self, prompt: str) -> dict:
        headers = {"Content-Type": "application/json"}
        key = os.environ.get("CKE_OPENAI_API_KEY", "").strip()
        if key:
            headers["Authorization"] = "Bearer " + key
        req = urllib.request.Request(self.base_url + "/chat/completions", method="POST", headers=headers,
                                     data=json.dumps(self.payload(prompt)).encode("utf-8"))
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as error:
            detail = error.read().decode("utf-8", "replace")[:300]
            raise BackendError(f"{self.base_url} answered HTTP {error.code}: {detail}") from None
        except (urllib.error.URLError, OSError) as error:
            reason = getattr(error, "reason", error)
            if isinstance(reason, socket.timeout) or isinstance(error, socket.timeout) or "timed out" in str(reason):
                raise BackendError(f"`{self.model}` did not respond within {self.timeout:g} s") from None
            raise BackendError(f"no connection to {self.base_url}: {reason}") from None

    def complete(self, prompt: str, cancel: threading.Event) -> str:
        box: Dict[str, object] = {}

        def call():
            try:
                box["reply"] = self._post(prompt)
            except Exception as error:  # noqa: BLE001 – re-raised in the caller's thread
                box["error"] = error

        worker = threading.Thread(target=call, name="cke-openai", daemon=True)
        worker.start()
        while worker.is_alive():
            if cancel.wait(0.5):
                raise Cancelled()
            worker.join(0.5)
        if "error" in box:
            raise box["error"]  # type: ignore[misc]
        try:
            choice = box["reply"]["choices"][0]  # type: ignore[index]
            content = choice["message"].get("content") or ""
        except (KeyError, IndexError, TypeError):
            raise BackendError("the OpenAI-compatible server returned no message") from None
        if "</think>" in content:  # Templates that leave reasoning inline.
            content = content.rsplit("</think>", 1)[1]
        if not content.strip():
            reason = choice.get("finish_reason")
            raise BackendError(f"`{self.model}` returned an empty answer (finish_reason={reason})")
        return content


def call_supervisor(name: str, prompt: str, timeout: float = SUPERVISOR_TIMEOUT) -> str:
    return CliSupervisor(name, timeout=timeout).complete(prompt, threading.Event())


def call_executor(model: str, question: str, timeout: float = EXECUTOR_TIMEOUT) -> str:
    return OllamaExecutor(model, timeout=timeout).complete(
        [{"role": "user", "content": question}], threading.Event())
