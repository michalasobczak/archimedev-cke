"""Model adapters for the crawler: one teacher model plans and extracts."""
from __future__ import annotations

from . import backends


def teacher_factory(config, defaults=None):
    """Use the existing model adapters for both planning and extraction."""
    if config["backend"] == "openai":
        return backends.OpenAICompatTeacher(config["model"], timeout=config["timeout_s"])
    if config["backend"] != "ollama":
        adapter = backends.CliSupervisor(config["backend"], timeout=config["timeout_s"],
                                         model=config["model"] or (defaults or {}).get(config["backend"]))
        adapter.check()
        return adapter
    adapter = backends.OllamaExecutor(config["model"], timeout=config["timeout_s"], strict=True,
                                      options={"num_ctx": config["context_tokens"], "num_predict": config["output_tokens"],
                                               "temperature": 0.3, "think": False})

    class Teacher:
        def complete(self, prompt, cancel):
            return adapter.complete([{"role": "system", "content": "You extract cognitive procedures. Return the requested JSON in English."},
                                     {"role": "user", "content": prompt}], cancel)
    return Teacher()
