"""Persistent scheduling of consecutive bounded crawl sessions."""
from __future__ import annotations

import threading
import time

from .crawler import ACTIVE, LOCAL_BACKENDS, RESUMABLE, configuration
from .models import Conflict


_ACTIONS = {"running": ("pause", "stop"), "retrying": ("pause", "stop"),
            "paused": ("resume", "stop"), "stopped": ("resume",)}


class AutoCrawl:
    def __init__(self, crawler, defaults=None, notify=None, interval=1.0, clock=time.time):
        self.crawler, self.store = crawler, crawler.store
        self.defaults = defaults or {}
        self.notify = notify or (lambda: None)
        self.interval = interval
        self.clock = clock
        self.lock = threading.RLock()
        self.closed = threading.Event()
        self.thread = None

    def start(self):
        with self.lock:
            if self.thread is None:
                # Older releases persisted a failed worker as an automatic pause
                # with its exact error. User-issued Pause always clears the reason.
                state = self.store.auto_state()
                if state["mode"] == "paused" and state.get("reason") and state["current"]:
                    session = self.store.session(state["current"])
                    if session["state"] == "failed" and state["reason"] == session["error"]:
                        self._schedule_retry(state, session["id"], session["error"])
                self.thread = threading.Thread(target=self._run, name="cke-autorun", daemon=True)
                self.thread.start()

    def status(self):
        with self.lock:
            state = self.store.auto_state()
            session_state = self.store.state(state["current"]) if state["current"] else None
            effective = session_state if session_state in ("pausing", "stopping") else state["mode"]
            if effective == "running" and state.get("retry_at") is not None:
                effective = "retrying"
            return dict(state, enabled=True, state=effective, allowed_actions=_ACTIONS.get(effective, ()))

    def _save(self, mode, current, reason=None):
        self.store.save_auto_state({"mode": mode, "current": current, "reason": reason})
        self.notify()

    def _schedule_retry(self, state, current, reason):
        progress = self.store.last_completed_operation()
        attempt = state.get("retry_attempt", 0) + 1 if state.get("retry_progress") == progress else 1
        delay = min(300, 10 * 2 ** min(attempt - 1, 5))
        retry = dict(mode="running", current=current, reason=reason, retry_attempt=attempt,
                     retry_progress=progress, retry_at=self.clock() + delay)
        self.store.save_auto_state(retry, log_retry=True)
        self.notify()

    def control(self, action, expected_state=None):
        if action not in ("pause", "stop", "resume"):
            raise ValueError("autorun action must be pause, stop or resume")
        with self.lock:
            state = self.status()
            if expected_state is not None and expected_state != state["state"]:
                raise Conflict("Crawl state changed. Check the current controls.")
            if action not in state["allowed_actions"]:
                target = {"resume": "running", "pause": "paused", "stop": "stopped"}[action]
                if state["mode"] == target:
                    return state
                raise Conflict("This action is unavailable while the crawl is " + state["state"])
            # Disable scheduling before cancelling the worker, under the same lock as tick.
            self._save("running" if action == "resume" else "paused" if action == "pause" else "stopped", state["current"])
            if action != "resume":
                with self.crawler.lock:
                    for key, (thread, _) in list(self.crawler.workers.items()):
                        session_state = self.store.state(key)
                        if thread.is_alive() and session_state in ("queued", "running", "pausing"):
                            if action == "stop" or session_state != "pausing":
                                self.crawler.control(key, action)
                    if action == "stop" and state["current"]:
                        if self.store.state(state["current"]) in RESUMABLE:
                            self.crawler.control(state["current"], "stop")
            else:
                self.tick(explicit_resume=True)
            return self.status()

    def tick(self, explicit_resume=False):
        with self.lock, self.crawler.lock:
            state = self.store.auto_state()
            if self.closed.is_set() or self.crawler.closing or state["mode"] != "running" or self.crawler._busy():
                return
            if state.get("retry_at", 0) > self.clock():
                return
            saved, _ = self.store.configuration()
            backend = "claude" if "claude" in self.defaults else "codex"
            config = configuration(saved or {"backend": backend, "model": self.defaults.get(backend)})
            if not config["model"] and config["backend"] not in LOCAL_BACKENDS:
                config["model"] = self.defaults.get(config["backend"])
            current = self.store.session(state["current"]) if state["current"] else None
            if current is None:
                # Adopt an existing active/interrupted session on the first upgrade.
                latest = self.store.sessions()
                if latest:
                    current = self.store.session(latest[0]["id"])
            if current:
                key = current["id"]
                if current["state"] in ACTIVE:
                    # A worker that was not launched is a recoverable checkpoint.
                    self.store.transition(key, "interrupted", expected=ACTIVE)
                    current = self.store.session(key)
                if current["state"] == "failed" and not explicit_resume and "retry_at" not in state:
                    self._schedule_retry(state, key, current["error"] or "Crawl request failed.")
                    return
                if current["state"] in RESUMABLE:
                    if current["config"] == config and current["calls"] < config["max_calls"] and current["elapsed_s"] < config["max_duration_s"]:
                        self.crawler.resume(key)
                        state.update(mode="running", current=key, reason=None)
                        state.pop("retry_at", None)
                        self.store.save_auto_state(state)
                        self.notify()
                        return
                if state["current"] and current["state"] in ("completed", "stopped") and not explicit_resume:
                    reason = current["error"] or current["stop_reason"] or "Crawl paused."
                    self._save("paused", key, reason)
                    return
            self.crawler.create(config, continuation=current["id"] if current else None, automatic=True)
            self.notify()

    def _run(self):
        while not self.closed.wait(self.interval):
            with self.lock:
                try:
                    self.tick()
                except Exception as error:
                    state = self.store.auto_state()
                    if state["mode"] == "running":
                        self._schedule_retry(state, state["current"], str(error)[:1000])

    def shutdown(self, timeout=5):
        self.closed.set()
        if self.thread:
            self.thread.join(timeout)
