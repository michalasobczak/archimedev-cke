#!/usr/bin/env python3
"""Fake `claude`, `codex`, `opencode` and `ollama` CLI (invoked by the scripts in tests/fakes/bin).

The first argument is the program name. Behaviour is controlled by environment variables:
  FAKE_LOG              – JSONL file; every call appends {prog, args, stdin, cwd}
  FAKE_REPLIES          – JSON file with a list of supervisor replies (successive calls take
                          successive items, the last one repeats); `{prog}` → program name
  FAKE_SUPERVISOR_FAIL  – the supervisor exits with code 3 and a message on stderr
  FAKE_SUPERVISOR_AUTH_FAIL – the supervisor exits with code 1 like `claude` with an expired token (401);
                          the value "stderr" prints the message to stderr, anything else to stdout
The call log also contains `env_names` (NAMES of all variables, no values) and `env`:
the CLAUDE*/ANTHROPIC*/ARCHIMEDEV_CLAUDE* variables and HOME, so tests can check what the subprocess got.
  FAKE_CODEX_SANDBOX_FAIL – `codex` exits with code 1 as in an outer sandbox ("Operation
                          not permitted" for PATH aliases and the app-server)
  FAKE_OPENCODE_FREE_LIMIT – `opencode` exits as after using up the Zen free limit
  FAKE_OPENCODE_NO_MODEL – `opencode` exits with code 1 as with an unavailable Zen model
The `opencode` log also contains `opencode_config` – the content of opencode.json in the working directory.
The `paths` field in the log: values of PATH, TMPDIR and CODEX_HOME (paths, not secrets).
  FAKE_OLLAMA_LIST      – output of `ollama list` (two models by default)
  FAKE_OLLAMA_FAIL      – `ollama list` fails as when Ollama is not running
  FAKE_OLLAMA_SHOW_FAIL – `ollama show` fails (then we guess from the model name)
"""
import json
import os
import sys

DEFAULT_LIST = ("NAME            ID              SIZE      MODIFIED\n"
                "qwen2.5:0.5b    a8b0c5157701    397 MB    2 days ago\n"
                "llama3.2:1b     baf6a787fdff    1.3 GB    3 weeks ago\n")

prog, args = sys.argv[1], sys.argv[2:]
stdin = "" if prog == "ollama" else sys.stdin.read()

log = os.environ.get("FAKE_LOG")
if log:
    with open(log, "a", encoding="utf-8") as fh:
        env = {k: v for k, v in os.environ.items()
               if k == "HOME" or k.startswith(("CLAUDE", "ANTHROPIC", "ARCHIMEDEV_CLAUDE"))}
        fh.write(json.dumps({"prog": prog, "args": args, "stdin": stdin, "cwd": os.getcwd(),
                             "env": env,
                             "opencode_config": (json.load(open("opencode.json", encoding="utf-8"))
                                                 if prog == "opencode" and os.path.exists("opencode.json")
                                                 else None), "env_names": sorted(os.environ),
                             "paths": {k: os.environ.get(k) for k in ("PATH", "TMPDIR", "CODEX_HOME", "PWD")}})
                 + "\n")

if prog == "ollama" and args[:1] == ["show"]:
    # Like the real `ollama show <model>`: a Capabilities section. Models with "bge"/"embed" in
    # the name are embedding models; FAKE_OLLAMA_SHOW_FAIL – `ollama show` fails (old Ollama).
    if os.environ.get("FAKE_OLLAMA_SHOW_FAIL"):
        sys.stderr.write("Error: unknown command \"show\"\n")
        sys.exit(1)
    name = args[1] if len(args) > 1 else ""
    cap = "embedding" if ("bge" in name or "embed" in name) else "completion"
    sys.stdout.write("  Model\n    architecture        x\n\n  Capabilities\n"
                     f"    {cap}    \n\n  License\n    MIT\n")
    sys.exit(0)

if prog == "ollama":
    if args[:1] != ["list"]:
        sys.stderr.write("fake ollama: only `ollama list` and `ollama show` are supported\n")
        sys.exit(98)
    if os.environ.get("FAKE_OLLAMA_FAIL"):
        sys.stderr.write("Error: could not connect to ollama app, is it running?\n")
        sys.exit(1)
    sys.stdout.write(os.environ.get("FAKE_OLLAMA_LIST", DEFAULT_LIST))
    sys.exit(0)

if os.environ.get("FAKE_SUPERVISOR_AUTH_FAIL"):
    out = sys.stderr if os.environ["FAKE_SUPERVISOR_AUTH_FAIL"] == "stderr" else sys.stdout
    out.write("Failed to authenticate. API Error: 401 OAuth access token has expired.\n")
    sys.exit(1)

if prog == "codex" and os.environ.get("FAKE_CODEX_SANDBOX_FAIL"):
    sys.stderr.write("WARNING: proceeding, even though we could not create PATH aliases: "
                     "Operation not permitted (os error 1)\n"
                     "Error: failed to initialize in-process app-server client: "
                     "Operation not permitted (os error 1)\n")
    sys.exit(1)

if prog == "opencode" and os.environ.get("FAKE_OPENCODE_FREE_LIMIT"):
    sys.stderr.write("\x1b[0m\n> archimedev-supervisor · deepseek-v4.1-flash-free\n\x1b[91m\x1b[1mError: \x1b[0m"
                     "Free usage limit reached. Connect a provider or subscribe to OpenCode Go "
                     "to keep going, or switch models.\n")
    sys.exit(1)

if prog == "opencode" and os.environ.get("FAKE_OPENCODE_NO_MODEL"):
    sys.stderr.write("\x1b[91mError: \x1b[0mModel unavailable: opencode/deepseek-v4.1-flash-free\n")
    sys.exit(1)

if os.environ.get("FAKE_SUPERVISOR_FAIL"):
    sys.stderr.write(f"fake {prog}: login error\n")
    sys.exit(3)

replies_path = os.environ.get("FAKE_REPLIES")
if replies_path:
    with open(replies_path, encoding="utf-8") as fh:
        replies = json.load(fh)
    counter = replies_path + ".count"
    n = int(open(counter).read()) if os.path.exists(counter) else 0
    with open(counter, "w") as fh:
        fh.write(str(n + 1))
    reply = replies[min(n, len(replies) - 1)]
else:
    reply = "fake {prog}: reply"
print(reply.replace("{prog}", prog))
