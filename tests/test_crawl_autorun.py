"""Consecutive sessions preserve work and obey persistent global controls."""
import json
import tempfile
import unittest
from pathlib import Path

from cke.autorun import AutoCrawl
from cke.crawler import configuration
from cke.server import Api
from cke.storage import Storage
from tests.test_crawler import Teacher


class AutoCrawlTest(unittest.TestCase):
    def setUp(self):
        self.teacher = Teacher()
        self.api = Api(crawler_factory=lambda config: self.teacher)
        self.addCleanup(self.api.storage.close)
        self.addCleanup(self.api.shutdown)
        self.controller = self.api.cke
        self.store = self.controller.crawl_store
        self.config = configuration({"model": "fake-teacher", "domains": ["Formal and Informal Logic"], "max_calls": 1})
        self.store.save_configuration(self.config, {})
        self.now = 1000
        self.auto = AutoCrawl(self.controller.crawler, clock=lambda: self.now)
        self.controller.autorun = self.auto

    def settle(self):
        key = self.auto.status()["current"]
        worker = self.controller.crawler.workers[key][0]
        worker.join(5)
        self.assertFalse(worker.is_alive())
        return self.store.session(key)

    def request(self, path, data):
        status, _, body = self.api.handle("POST", "/api/cke/" + path, json.dumps(data).encode())
        self.assertEqual(status, 200, body)
        return json.loads(body)

    def test_rollover_preserves_plan_children_and_ancestry(self):
        self.auto.tick()
        first = self.settle()
        self.assertEqual(first["state"], "budget_exhausted")
        self.assertIsNotNone(first["plan"])
        self.auto.tick()
        second = self.settle()
        self.assertNotEqual(first["id"], second["id"])
        self.assertEqual(second["calls"], 1)
        self.assertEqual(second["recipes_count"], 0)
        self.assertEqual(second["counts"], {"done": 1})
        self.assertIsNotNone(second["topic_review"])
        self.assertEqual(second["log"][0]["type"], "continued")
        self.assertIsNotNone(second["procedure_review"])
        for _ in range(9):
            self.auto.tick()
            latest = self.settle()
        self.assertEqual(latest["state"], "completed")
        self.assertEqual(latest["counts"], {"done": 3})
        self.auto.tick()
        self.assertEqual(self.auto.status()["mode"], "paused")
        self.assertEqual(latest["frontier"][1]["parent_id"], latest["frontier"][0]["id"])
        self.assertEqual(len(self.store.sessions()), 11)
        self.assertEqual([phase for phase, _ in self.teacher.calls], ["plan", "extract", "procedure_review", "topic_review"] * 2 + ["plan", "extract", "procedure_review"])

    def test_pause_in_rollover_gap_and_stop_prevent_new_sessions(self):
        self.auto.tick()
        first = self.settle()
        self.request("sessions/" + first["id"] + "/pause", {})
        for _ in range(3):
            self.auto.tick()
        self.assertEqual(len(self.store.sessions()), 1)
        self.request("autorun", {"action": "resume"})
        self.settle()
        self.request("autorun", {"action": "stop"})
        self.auto.tick()
        self.assertEqual(len(self.store.sessions()), 2)
        self.assertEqual(self.auto.status()["mode"], "stopped")

    def test_pause_cancels_active_worker_and_resume_continues(self):
        self.teacher.block_phase = "extract"
        self.config["max_calls"] = 4
        self.store.save_configuration(self.config, {})
        self.auto.tick()
        self.assertTrue(self.teacher.entered.wait(3))
        self.auto.control("pause")
        paused = self.settle()
        self.assertEqual(paused["state"], "paused")
        self.assertIsNotNone(paused["plan"])
        self.auto.tick()
        self.assertEqual(len(self.store.sessions()), 1)
        self.teacher.block_phase = None
        self.auto.control("resume")
        resumed = self.settle()
        self.assertEqual(resumed["id"], paused["id"])
        self.assertEqual(resumed["recipes_count"], 1)

    def test_backoff_survives_restart_and_rollover_then_resets_after_progress(self):
        self.teacher.invalid = True
        self.auto.tick()
        failed = self.settle()
        self.assertEqual(failed["state"], "failed")
        self.auto.tick()
        scheduled = self.auto.status()
        self.assertEqual((scheduled["state"], scheduled["retry_at"]), ("retrying", 1010))
        self.assertIn("JSON", scheduled["reason"])
        self.auto = AutoCrawl(self.controller.crawler, clock=lambda: self.now)
        self.now = 1009
        self.auto.tick()
        self.assertEqual(len(self.store.sessions()), 1)
        self.now = 1010
        self.auto.tick()
        second = self.settle()
        self.assertNotEqual(failed["id"], second["id"])
        self.assertEqual(second["state"], "failed")
        self.auto.tick()
        self.assertEqual(self.auto.status()["retry_at"], 1030)
        self.now = 1030
        self.teacher.invalid = False
        self.auto.tick()
        self.assertIsNotNone(self.settle()["plan"])
        self.teacher.invalid = True
        self.auto.tick()
        self.assertEqual(self.settle()["state"], "failed")
        self.auto.tick()
        self.assertEqual((self.auto.status()["retry_attempt"], self.auto.status()["retry_at"]), (1, 1040))

    def test_invalid_duplicate_retries_same_review_without_double_saving(self):
        self.store.save_configuration(dict(self.config, max_calls=8, max_depth=0), {})
        complete = self.teacher.complete
        def first_review(prompt, cancel):
            answer = complete(prompt, cancel)
            if "Procedure review:" in prompt:
                verdict = json.loads(answer)
                verdict["reviews"][0]["duplicate_id"] = "unrelated-page"
                self.teacher.complete = complete
                return json.dumps(verdict)
            return answer
        self.teacher.complete = first_review
        self.auto.tick()
        failed = self.settle()
        self.assertEqual((failed["state"], failed["recipes_count"]), ("failed", 0))
        self.assertIsNotNone(failed["procedure_review"])
        self.auto.tick()
        self.now = self.auto.status()["retry_at"]
        self.auto.tick()
        recovered = self.settle()
        self.assertEqual((recovered["id"], recovered["state"], recovered["recipes_count"]), (failed["id"], "completed", 1))
        self.assertEqual([p for p,_ in self.teacher.calls], ["plan","extract","procedure_review","procedure_review"])
        self.assertEqual(len([e for e in recovered["log"] if e["type"] == "retry_scheduled"]), 1)

    def test_legacy_error_pause_schedules_retry_but_manual_controls_cancel_it(self):
        self.teacher.invalid = True
        self.auto.tick()
        failed = self.settle()
        self.store.save_auto_state({"mode": "paused", "current": failed["id"], "reason": failed["error"]})
        self.auto.start()
        self.assertEqual(self.auto.status()["state"], "retrying")
        self.auto.control("pause", "retrying")
        self.auto.shutdown()
        replacement = AutoCrawl(self.controller.crawler, clock=lambda: self.now)
        self.addCleanup(replacement.shutdown)
        replacement.start()
        self.now += 600
        replacement.tick()
        self.assertEqual(replacement.status()["state"], "paused")
        self.assertEqual(len(self.teacher.calls), 1)
        replacement.control("resume")
        self.settle()
        replacement.tick()
        replacement.control("stop", "retrying")
        self.now += 600
        replacement.tick()
        self.assertEqual(replacement.status()["state"], "stopped")
        self.assertEqual(len(self.teacher.calls), 2)

    def test_controls_follow_current_state_and_reject_stale_commands(self):
        from cke.models import Conflict
        self.assertEqual(self.auto.status()["allowed_actions"], ("pause", "stop"))
        self.auto.control("pause", "running")
        self.assertEqual(self.auto.status()["allowed_actions"], ("resume", "stop"))
        with self.assertRaises(Conflict):
            self.auto.control("stop", "running")
        self.assertEqual(self.auto.status()["mode"], "paused")
        self.auto.control("stop", "paused")
        self.assertEqual(self.auto.status()["allowed_actions"], ("resume",))
        with self.assertRaises(Conflict):
            self.auto.control("pause")
        key = self.store.create(self.config)
        self.store.transition(key, "stopping")
        self.store.save_auto_state({"mode": "stopped", "current": key, "reason": None})
        self.assertEqual(self.auto.status()["allowed_actions"], ())
        with self.assertRaises(Conflict):
            self.auto.control("resume")

    def test_configuration_changes_apply_to_next_session_without_unpausing(self):
        self.auto.tick()
        first = self.settle()
        self.auto.control("pause")
        self.store.save_configuration(dict(self.config, model="another-model"), {})
        self.auto.tick()
        self.assertEqual(len(self.store.sessions()), 1)
        self.auto.control("resume")
        second = self.settle()
        self.assertEqual(first["config"]["model"], "fake-teacher")
        self.assertEqual(second["config"]["model"], "another-model")
        self.assertEqual(second["recipes_count"], 0)  # carried extraction awaits review

    def test_stopped_setting_survives_storage_reopen(self):
        with tempfile.TemporaryDirectory() as folder:
            path = str(Path(folder) / "store.sqlite3")
            storage = Storage(path)
            api = Api(storage=storage)
            auto = AutoCrawl(api.cke.crawler)
            auto.control("stop")
            api.shutdown()
            storage.close()
            storage = Storage(path)
            api = Api(storage=storage, crawler_factory=lambda config: self.teacher)
            try:
                restarted = AutoCrawl(api.cke.crawler)
                restarted.tick()
                self.assertEqual(restarted.status()["mode"], "stopped")
                self.assertEqual(api.cke.crawl_store.sessions(), [])
            finally:
                api.shutdown()
                storage.close()

    def test_worker_restart_resumes_selected_plan(self):
        self.teacher.block_phase = "extract"
        self.config["max_calls"] = 5
        self.store.save_configuration(self.config, {})
        self.auto.tick()
        self.assertTrue(self.teacher.entered.wait(3))
        self.controller.crawler.shutdown()
        interrupted = self.settle()
        self.assertEqual(interrupted["state"], "interrupted")
        self.assertEqual(self.auto.status()["mode"], "running")
        from cke.crawler import Crawler
        self.teacher.block_phase = None
        crawler = Crawler(self.store, lambda config: self.teacher)
        self.addCleanup(crawler.shutdown)
        restarted = AutoCrawl(crawler)
        restarted.tick()
        crawler.workers[interrupted["id"]][0].join(5)
        resumed = self.store.session(interrupted["id"])
        self.assertGreater(resumed["recipes_count"], 0)
        self.assertEqual(len(self.store.sessions()), 1)


if __name__ == "__main__":
    unittest.main()
