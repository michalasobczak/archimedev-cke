"""A case follows recorded planning, extraction and validation across session limits."""
import json
import unittest
from cke.server import Api
from tests.test_crawler import Teacher, procedure


class SessionCaseTests(unittest.TestCase):
    def setUp(self):
        self.teacher = Teacher()
        self.api = Api(crawler_factory=lambda _: self.teacher)
        self.addCleanup(self.api.storage.close)
        self.addCleanup(self.api.shutdown)
        self.store = self.api.cke.crawl_store
        self.config = {"backend": "codex", "model": "fixture", "domains": ["Epistemology"], "max_depth": 0}

    def run_session(self, calls=20, previous=None):
        crawler = self.api.cke.crawler
        key = crawler.create(dict(self.config, max_calls=calls), continuation=previous)
        crawler.workers[key][0].join(4)
        return self.store.session(key)

    def request(self, path, status=200):
        actual, _, raw = self.api.handle("GET", "/api/cke/sessions/"+path)
        self.assertEqual(actual, status, raw)
        return json.loads(raw)

    def test_case_reconstructs_original_and_final_outcome_across_rollover(self):
        first = self.run_session(2)
        topic = first["frontier"][0]["id"]
        path = first["id"] + "/topics/" + topic
        pending, = self.request(path)["cases"]
        draft, = pending["procedures"]
        self.assertEqual(draft["status"], "awaiting_review")
        self.assertEqual(draft["document"]["example"], procedure("Epistemology")["example"])
        second = self.run_session(previous=first["id"])
        other_topic = second["frontier"][0]["id"]
        for url in [path, second["id"]+"/topics/"+other_topic]:
            case, = self.request(url)["cases"]
            proposal, = case["procedures"]
            self.assertEqual(proposal["status"], "saved")
            self.assertEqual(proposal["decision_session"], second["id"])
            self.assertEqual(case["session"], first["id"])
            self.assertEqual(proposal["reference"]["revision"], 1)
            self.assertTrue(case["gap"] and case["example"] and case["reason"])
            self.assertEqual(proposal["reviews"][0]["steps"], draft["document"]["steps"])
            self.assertEqual([r["phase"] for r in case["requests"]], ["plan", "extract", "procedure_review"])
        self.assertEqual(self.request(first["id"])["topic_activity"][topic]["saved"], 0)
        self.assertEqual(self.request(second["id"])["topic_activity"][other_topic]["saved"], 1)
        self.request(first["id"]+"/topics/"+other_topic, 404)

    def test_pending_covered_and_failed_cases_keep_their_actual_state(self):
        self.teacher.stop = True
        session = self.run_session()
        url = session["id"]+"/topics/"+session["frontier"][0]["id"]
        self.assertFalse(self.request(url)["cases"])
        self.assertIn("scope", self.request(url)["coverage"][0]["reason"])
        self.teacher.stop = False
        original = self.teacher.complete
        def broken(prompt, cancel):
            if "Related knowledge:" in prompt:
                raise ValueError("Extraction failed before returning procedures")
            return original(prompt,cancel)
        self.teacher.complete = broken
        second = self.run_session()
        case, = self.request(second["id"]+"/topics/"+second["frontier"][0]["id"])["cases"]
        self.assertEqual(case["procedures"], [])
        self.assertEqual(case["requests"][-1]["status"], "failed")
        self.assertIn("Extraction failed", case["requests"][-1]["error"])

    def test_duplicate_and_rejected_examples_remain_readable(self):
        original = self.teacher.complete
        def review(prompt, cancel):
            if "Related knowledge:" in prompt:
                return json.dumps({"recipes":[procedure(n) for n in ("saved","alias","bad")],"subdomains":[]})
            output = original(prompt, cancel)
            if "Procedure review:" in prompt:
                rows = json.loads(output)["reviews"]
                rows[1].update(duplicate_id=rows[0]["id"], reason="Same method.")
                rows[2].update(conclusion_supported=False, reason="Wrong conclusion.")
                return json.dumps({"reviews":rows})
            return output
        self.teacher.complete = review
        session = self.run_session()
        case, = self.request(session["id"]+"/topics/"+session["frontier"][0]["id"])["cases"]
        saved, duplicate, rejected = case["procedures"]
        self.assertEqual(duplicate["reference"]["id"], saved["reference"]["id"])
        self.assertEqual([p["status"] for p in case["procedures"]], ["saved","duplicate","rejected"])
        self.assertEqual(rejected["reason"], "Wrong conclusion.")
        self.assertEqual(rejected["document"]["example"], procedure("bad")["example"])
