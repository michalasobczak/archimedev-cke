"""Review must fail closed and survive a changed library or exhausted session."""
import json
import unittest

from tests import seed_library as pilot
from cke.server import Api
from tests.test_crawler import Teacher, procedure


class ProcedureReviewTest(unittest.TestCase):
    def setUp(self):
        self.teacher = Teacher()
        self.api = Api(crawler_factory=lambda config: self.teacher)
        self.addCleanup(self.api.storage.close)
        self.addCleanup(self.api.shutdown)
        self.store = self.api.cke.crawl_store
        self.repo = self.api.cke.repo
        self.config = {"max_depth": 0, "domains": ["Epistemology"], "model": "test"}

    def run_crawl(self, continuation=None, **options):
        crawler = self.api.cke.crawler
        key = crawler.create(dict(self.config, **options), continuation=continuation)
        crawler.workers[key][0].join(5)
        self.assertFalse(crawler.workers[key][0].is_alive())
        return self.store.session(key)

    def script(self, recipes, judge):
        original = self.teacher.complete
        def complete(prompt, cancel):
            answer = original(prompt, cancel)
            if "Related knowledge:" in prompt:
                return json.dumps({"recipes": [] if '"previous_attempt"' in prompt else recipes, "subdomains": []})
            if "Procedure review:" in prompt:
                scope = json.loads(prompt.split("Procedure review:\n")[1])
                verdict = json.loads(answer)
                for candidate, row in zip(scope["candidates"], verdict["reviews"]):
                    judge(dict(scope, candidate=candidate), row)
                return json.dumps(verdict)
            return answer
        self.teacher.complete = complete

    def test_bad_examples_and_same_batch_paraphrase_are_not_published(self):
        names = ["skipped step", "fabricated quote", "invalid conclusion", "keep", "paraphrase"]
        def judge(scope, verdict):
            name = scope["candidate"]["name"]
            if name.endswith("skipped step"):
                verdict["step_checks"][1] = None
            elif name.endswith("fabricated quote"):
                verdict["step_checks"][0] = "The example never said this."
            elif name.endswith("invalid conclusion"):
                verdict["conclusion_supported"] = False
            elif name.endswith("paraphrase"):
                canonical = next(c for c in scope["candidates"] if c["name"].endswith("keep"))
                verdict["duplicate_id"] = canonical["id"]
        self.script([procedure(n) for n in names], judge)
        s = self.run_crawl(recipes_per_node=len(names))
        self.assertEqual(s["state"], "completed", s["error"])
        self.assertEqual(s["recipes_count"], 1)
        saved, = self.repo.active_documents()
        self.assertEqual(saved["name"], "Method for keep")
        decisions = [e["data"] for e in s["log"] if e["type"] == "procedure_reviewed"]
        self.assertEqual([d["action"] for d in decisions], ["rejected", "rejected", "rejected", "saved", "duplicate"])
        self.assertEqual(decisions[-1]["duplicate_id"], saved["id"])
        notices = [e for e in self.api.changes.items if e["kind"] == "cke_procedures_saved"]
        self.assertEqual([e["names"] for e in notices], [[saved["name"]]])

    def test_other_branch_on_later_page_and_quota_rollover(self):
        base = pilot.library()["recipes"][-1]
        docs = [dict(base, id="other-%02d" % i, purpose=base["purpose"] + str(i)) for i in range(20)]
        docs[-1]["steps"] = ["Trace each report back to its source.", "Count shared origins once."]
        self.repo.import_library({"schema_version": 1, "recipes": docs})
        candidate = dict(procedure("Rumor roots"), purpose="Find independent reports.",
                         steps=["Follow each retelling to the witness.", "Group copies from one witness together."])
        seen = []
        def judge(scope, verdict):
            seen.extend(d["id"] for d in scope["existing_skills"])
            for d in scope["existing_skills"]:
                if d["steps"] == docs[-1]["steps"]:
                    verdict.update(duplicate_id=d["id"], reason="Both trace retellings to the original observation.")
        self.script([candidate], judge)
        s = self.run_crawl(max_calls=3, context_tokens=8192, output_tokens=1024)
        self.assertEqual(s["state"], "budget_exhausted", s["error"])
        self.assertGreater(next(iter(s["procedure_review"]["quality"].values()))["offset"], 0)
        self.assertEqual(len(self.repo.active_documents()), 20)
        s = self.run_crawl(continuation=s["id"], context_tokens=8192, output_tokens=1024)
        self.assertEqual(s["state"], "completed", s["error"])
        self.assertEqual(seen, [d["id"] for d in docs])
        self.assertEqual(s["recipes_count"], 0)
        verdict = [e["data"] for e in s["log"] if e["type"] == "procedure_reviewed"][-1]
        self.assertEqual(verdict["duplicate_id"], docs[-1]["id"])
        self.assertEqual(sum(phase == "extract" for phase, _ in self.teacher.calls), 2)
        self.assertTrue(any(e["type"] == "gap_retry" for e in s["log"]))

    def test_concurrent_import_restarts_before_publishing(self):
        doc = pilot.library()["recipes"][-1]
        def judge(scope, verdict):
            if scope["existing_skills"]:
                verdict["duplicate_id"] = doc["id"]
            else:
                self.repo.import_library({"schema_version": 1, "recipes": [doc]})
        self.script([procedure("different title")], judge)
        s = self.run_crawl()
        self.assertEqual(s["state"], "completed", s["error"])
        self.assertEqual(s["recipes_count"], 0)
        self.assertEqual([e["data"]["action"] for e in s["log"] if e["type"] == "procedure_reviewed"], ["stale", "duplicate"])

    def test_unknown_duplicate_target_leaves_candidate_pending(self):
        self.script([procedure("unreviewed")], lambda scope, verdict: verdict.update(duplicate_id="invented"))
        s = self.run_crawl()
        self.assertEqual(s["state"], "failed")
        self.assertIn("outside", s["error"])
        self.assertTrue(s["procedure_review"]["documents"])
        self.assertEqual(self.repo.active_documents(), [])

    def test_twenty_requests_cover_a_batch_across_the_whole_catalogue(self):
        base = pilot.library()["recipes"][-1]
        docs = [dict(base, id="entry-%03d" % n) for n in range(113)]
        self.repo.import_library({"schema_version": 1, "recipes": docs})
        proposals = [procedure(name) for name in ("compare causes", "check timing", "bound uncertainty")]
        self.script(proposals, lambda scope, row: None)
        session = self.run_crawl(max_calls=20)
        self.assertEqual(session["state"], "completed", session["error"])
        self.assertEqual(session["recipes_count"], 3)
        self.assertLessEqual(session["calls"], 20)
        pages = [op["result"]["review_scope"] for op in reversed(session["operations"])
                 if op["phase"] in ("procedure_review", "procedure_compare")]
        self.assertEqual([p["check_examples"] for p in pages], [True] + [False] * (len(pages) - 1))
        self.assertGreater(len(pages), 1)
        self.assertTrue(all(len(p["candidates"]) == 3 for p in pages))
        self.assertEqual([d["id"] for page in pages for d in page["existing_skills"]], [d["id"] for d in docs])

    def test_corrected_example_gets_fresh_review_and_survives_rollover(self):
        recipe = procedure("check the cause")
        corrected = dict(recipe["example"], result="Traffic alone explains this delay.")
        def judge(scope, row):
            if scope["candidate"]["example"] != corrected:
                row.update(conclusion_supported=False, fix={"example": corrected})
            else:
                self.assertFalse(scope["candidate"]["can_fix"])
        self.script([recipe], judge)
        first = self.run_crawl(max_calls=3)
        self.assertEqual(first["state"], "budget_exhausted")
        self.assertEqual(self.repo.active_documents(), [])
        second = self.run_crawl(continuation=first["id"])
        doc, = self.repo.active_documents()
        self.assertEqual(doc["example"], corrected)
        self.assertEqual(second["calls"], 1)
        self.assertEqual(second["recipes_count"], 1)
        self.assertEqual(doc["provenance"][0]["session_id"], first["id"])

    def test_second_attempt_can_add_a_different_skill_after_duplicate_only_batch(self):
        base = pilot.library()["recipes"][-1]
        self.repo.import_library({"schema_version": 1, "recipes": [base]})
        original = self.teacher.complete
        def complete(prompt, cancel):
            if "Related knowledge:" in prompt and '"previous_attempt"' in prompt:
                self.assertIn("Same decision as the indexed method", prompt)
                return json.dumps({"recipes": [procedure("a different method")], "subdomains": []})
            answer = original(prompt, cancel)
            if "Procedure review:" in prompt:
                scope = json.loads(prompt.split("Procedure review:\n")[1])
                answer = json.loads(answer)
                if not scope["candidates"][0]["name"].endswith("different method"):
                    answer["reviews"][0].update(duplicate_id=base["id"], reason="Same decision as the indexed method.")
                return json.dumps(answer)
            return answer
        self.teacher.complete = complete
        session = self.run_crawl()
        self.assertEqual(session["recipes_count"], 1)
        self.assertEqual(sum(e["type"] == "gap_retry" for e in session["log"]), 1)

    def test_prioritizes_publication_without_losing_pending_child_topics(self):
        config = {"max_depth": 1, "domains": ["Heuristics", "Epistemology"]}
        first = self.run_crawl(max_calls=3, **config)
        self.assertEqual(first["recipes_count"], 1)
        self.assertTrue(first["topic_review"])
        second = self.run_crawl(continuation=first["id"], max_calls=2, **config)
        self.assertEqual([op["phase"] for op in reversed(second["operations"])], ["plan", "extract"])
        self.assertEqual(len(second["topic_review"]["following"]), 1)
        third = self.run_crawl(continuation=second["id"], **config)
        self.assertEqual(third["state"], "completed", third["error"])
        parents = {t["name"]: self.store.item(t["parent_id"])["name"] for t in third["frontier"] if t["depth"]}
        self.assertEqual(parents, {d + " / assumptions": d for d in config["domains"]})

    def test_merge_preserves_historical_references_and_counts_once(self):
        sources = pilot.library()["recipes"][:2]
        self.repo.import_library({"schema_version": 1, "recipes": sources})
        old, other = sources
        merged = dict(old, revision=2, change={"previous_revision": 1, "reason": "Merge overlapping skills."},
                      relations=[{"kind": "merged_from", "recipe_id": other["id"], "revision": 1}])
        self.repo.import_library({"schema_version": 1, "recipes": [merged]})
        self.assertEqual(self.repo.recipes()["total"], 1)
        self.assertEqual(self.repo.knowledge_tree()["procedure_count"], 1)
        self.assertEqual(self.repo.recipe(other["id"], 1)["name"], other["name"])
        self.assertEqual(len(self.repo.export_library()["recipes"]), 3)
