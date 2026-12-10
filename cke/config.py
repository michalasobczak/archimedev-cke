"""Settings from ``<data directory>/config.json`` (``data/config.json`` by default).

Read once at server startup. No file = default settings. Supported keys:

* ``supervisor.model``   – model for the CLI named in ``supervisor.command`` (``claude`` by default),
* ``supervisor.models``  – default model per CLI connection, e.g. ``{"claude": "opus", "codex": "gpt-5",
                           "opencode": "deepseek-v4-pro"}`` (takes precedence over ``supervisor.model``).

These defaults pre-fill the CKE connection/model choice. Other keys are ignored and logged.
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
    path: Optional[str] = None
    ignored: List[str] = field(default_factory=list)

    def describe(self) -> str:
        if not self.path:
            return "settings: defaults (no config.json)"
        parts = [f"settings from {self.path}"]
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
    cfg.ignored.extend(k for k in data if k != "supervisor")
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
