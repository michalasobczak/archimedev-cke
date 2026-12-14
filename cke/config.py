"""Settings from ``<data directory>/config.json`` (``data/config.json`` by default).

Read once at server startup. No file = default settings. Supported keys:

* ``supervisor.model``   – model for the CLI named in ``supervisor.command`` (``claude`` by default),
* ``supervisor.models``  – default model per CLI connection, e.g. ``{"claude": "opus", "codex": "gpt-5",
                           "opencode": "deepseek-v4-pro"}`` (takes precedence over ``supervisor.model``).

These defaults pre-fill the CKE connection/model choice.

* ``library.export``         – ``false`` turns the Markdown mirror of the procedure library off,
* ``library.dir``            – mirror directory; relative paths start at the repository root
                               (default ``library/``),
* ``library.git_interval_s`` – commit the mirror at most this often (``0`` = never commit),
* ``library.push``           – push after committing (``false`` by default).

* ``openai.base_url``        – OpenAI-compatible server for the ``openai`` crawl connection
                               (llama.cpp, vLLM, LM Studio), e.g. ``http://host:8080/v1``. An API key,
                               if needed, goes in the ``CKE_OPENAI_API_KEY`` environment variable.

Other keys are ignored and logged.
The file must not contain secrets.
"""
from __future__ import annotations

import json
import os
import sys
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional

CONFIG_NAME = "config.json"


@dataclass
class Config:
    supervisor_models: Dict[str, str] = field(default_factory=dict)
    library_export: bool = True
    library_dir: Optional[str] = None
    library_git_interval_s: float = 0
    library_push: bool = False
    openai_base_url: Optional[str] = None
    path: Optional[str] = None
    ignored: List[str] = field(default_factory=list)

    def describe(self) -> str:
        if not self.path:
            return "settings: defaults (no config.json)"
        parts = [f"settings from {self.path}"]
        if self.library_export and self.library_git_interval_s:
            parts.append(f"library: commit every {self.library_git_interval_s:g} s"
                         + (" and push" if self.library_push else ""))
        if self.openai_base_url:
            parts.append(f"openai: {self.openai_base_url}")
        if self.supervisor_models:
            parts.append("models: " + ", ".join(f"{k}={v}" for k, v in sorted(self.supervisor_models.items())))
        if self.ignored:
            parts.append("ignored keys: " + ", ".join(self.ignored))
        return "; ".join(parts)


def _text(value: Any) -> Optional[str]:
    return value.strip() if isinstance(value, str) and value.strip() else None


def parse(data: Any, path: Optional[str] = None) -> Config:
    cfg = Config(path=path)
    if not isinstance(data, dict):
        return cfg
    cfg.ignored.extend(k for k in data if k not in ("supervisor", "library", "openai"))
    openai = data.get("openai") if isinstance(data.get("openai"), dict) else {}
    cfg.ignored.extend(f"openai.{k}" for k in openai if k != "base_url")
    cfg.openai_base_url = _text(openai.get("base_url"))
    lib = data.get("library") if isinstance(data.get("library"), dict) else {}
    cfg.ignored.extend(f"library.{k}" for k in lib if k not in ("export", "dir", "git_interval_s", "push"))
    if lib.get("export") is False:
        cfg.library_export = False
    cfg.library_dir = _text(lib.get("dir"))
    interval = lib.get("git_interval_s")
    if isinstance(interval, (int, float)) and not isinstance(interval, bool) and interval > 0:
        cfg.library_git_interval_s = float(interval)
    cfg.library_push = lib.get("push") is True
    sup = data.get("supervisor") if isinstance(data.get("supervisor"), dict) else {}
    cfg.ignored.extend(f"supervisor.{k}" for k in sup if k not in ("model", "models", "command"))
    model = _text(sup.get("model"))
    if model:
        cmd = _text(sup.get("command")) or "claude"
        cfg.supervisor_models[os.path.basename(cmd.split()[0])] = model
    models = sup.get("models")
    if isinstance(models, dict):
        for name, m in models.items():
            if _text(m):
                cfg.supervisor_models[str(name)] = _text(m)  # type: ignore[assignment]
    return cfg


def load(data_dir: str) -> Config:
    path = os.path.join(data_dir, CONFIG_NAME)
    if not os.path.exists(path):
        return Config()
    try:
        with open(path, encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, ValueError) as e:
        print(f"cke: could not read {path} ({e}) — using default settings", file=sys.stderr, flush=True)
        return Config()
    return parse(data, path)
