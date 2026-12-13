"""Global semantic topic identity, bounded review, durability and worked examples."""
import json
import unittest

from cke.schema import DOMAINS

from cke import models
from cke.crawler import configuration, parse_response, prompt_limit
from cke.topics import parse_review
from cke.server import Api
from tests.test_crawler import Teacher, procedure


class TopicIdentityTest(unittest.TestCase):
    def setUp(self):
        self.teacher = Teacher()
        self.api = Api(crawler_factory=lambda config: self.teacher)
        self.addCleanup(self.api.storage.close)
        self.addCleanup(self.api.shutdown)
        self.store = self.api.cke.crawl_store
        self.config = {"model": "fake-teacher", "domains": ["Formal and Informal Logic"], "max_depth": 1, "max_calls": 100}

    def finish(self, key):
        thread = self.api.cke.crawler.workers[key][0]
        thread.join(5)
        self.assertFalse(thread.is_alive())
        return self.store.session(key)

    def start(self, **settings):
        key = self.api.cke.crawler.create(dict(self.config, **settings))
        session = self.finish(key)
        self.assertEqual(session["state"], "completed", session["error"])
        return session

    def test_different_name_and_parent_reuses_an_archived_global_topic(self):
        self.teacher.child_topics = [{"name": "Check hidden assumptions", "focus": "Find unstated premises needed by a conclusion."}]
        first = self.start()
        canonical = next(t["domain_id"] for t in first["frontier"] if t["depth"] == 1)
        self.store.set_archived(first["id"], True)
        count = len(self.api.cke.repo.domains())
        self.teacher.child_topics = [{"name": "Find missing premises", "focus": "Identify unstated assumptions a conclusion relies on."}]
        self.teacher.topic_aliases["Find missing premises"] = "Check hidden assumptions"
        second = self.start(domains=["Epistemology"])
        self.assertEqual(len(self.api.cke.repo.domains()), count)
        reused = next(event["data"] for event in second["log"] if event["type"] == "topic_reviewed")
        self.assertEqual(reused["canonical_id"], canonical)
        self.assertEqual(reused["action"], "reused")
        domain = next(d for d in self.api.cke.repo.domains() if d["id"] == canonical)
        self.assertEqual(domain["parent_id"], "logic")  # No reparenting or cross-branch copy.
        catalogue = self.store.topic_catalogue()
        entry = next(t for t in catalogue if t["id"] == canonical)
        self.assertEqual(entry["aliases"][0]["name"], "Find missing premises")
        self.assertEqual(second["recipes_count"], 1)  # Already explored canonical child is not repeated.

    def test_same_batch_synonyms_do_not_create_two_nodes(self):
        self.teacher.child_topics = [{"name": "Check assumptions", "focus": "Find hidden premises."},
                                     {"name": "Find premises", "focus": "Find unstated assumptions."}]
        self.teacher.topic_aliases["Find premises"] = "Check assumptions"
        session = self.start()
        children = [d for d in self.api.cke.repo.domains() if d["parent_id"] == "logic"]
        self.assertEqual(len(children), 1)
        self.assertEqual([e["data"]["action"] for e in session["log"] if e["type"] == "topic_reviewed"], ["created", "reused"])

    def test_unseen_topic_on_later_page_prevents_early_insertion(self):
        with self.api.storage.transaction() as db:
            for i in range(36):
                key = "catalogue-%03d" % i
                db.execute("INSERT INTO cke_domains VALUES (?,?,?)", (key, "epistemology", "Existing competence %03d" % i))
                db.execute("INSERT INTO cke_settings VALUES (?,?)", ("topic_meta:" + key, models.dumps({"focus": "Specific scope and conditions " * 12, "aliases": []})))
        self.teacher.child_topics = [{"name": "Alternative wording", "focus": "Same competence as the last catalogue entry."}]
        self.teacher.topic_aliases["Alternative wording"] = "Existing competence 035"
        before = len(self.api.cke.repo.domains())
        session = self.start(context_tokens=8192, output_tokens=1024)
        self.assertEqual(len(self.api.cke.repo.domains()), before)
        reviews = [op for op in reversed(session["operations"]) if op["phase"] == "topic_review"]
        self.assertGreater(len(reviews), 1)
        for op in reviews:
            detail = self.store.operation(session["id"], op["id"])
            self.assertLessEqual(len(detail["prompt"].encode()), prompt_limit(session["config"]))
        self.assertEqual(next(e["data"]["canonical_id"] for e in session["log"] if e["type"] == "topic_reviewed"), "catalogue-035")

    def test_pending_comparison_survives_pause_without_publishing_candidate(self):
        self.teacher.block_phase = "topic_review"
        key = self.api.cke.crawler.create(self.config)
        self.assertTrue(self.teacher.entered.wait(3))
        self.api.cke.crawler.control(key, "pause")
        paused = self.finish(key)
        self.assertEqual(paused["state"], "paused")
        self.assertEqual(paused["recipes_count"], 1)
        self.assertIsNotNone(paused["topic_review"])
        self.assertEqual(len(self.api.cke.repo.domains()), len(DOMAINS))
        self.teacher.block_phase = None
        self.api.cke.crawler.resume(key)
        resumed = self.finish(key)
        self.assertEqual(resumed["state"], "completed", resumed["error"])
        self.assertEqual(resumed["recipes_count"], 2)
        self.assertEqual(len(self.api.cke.repo.domains()), len(DOMAINS) + 1)
        self.assertEqual(sum(phase == "extract" for phase, _ in self.teacher.calls), 2)

    def test_quota_between_catalogue_pages_carries_review_before_any_insertion(self):
        with self.api.storage.transaction() as db:
            for i in range(30):
                key = "page-topic-%03d" % i
                db.execute("INSERT INTO cke_domains VALUES (?,?,?)", (key, "epistemology", "Other skill %03d" % i))
                db.execute("INSERT INTO cke_settings VALUES (?,?)", ("topic_meta:" + key, models.dumps({"focus": "Scope details " * 25, "aliases": []})))
        before = len(self.api.cke.repo.domains())
        config = dict(self.config, context_tokens=8192, output_tokens=1024, max_calls=4)
        key = self.api.cke.crawler.create(config)
        limited = self.finish(key)
        self.assertEqual(limited["state"], "budget_exhausted")
        self.assertGreater(limited["topic_review"]["offset"], 0)
        self.assertEqual(len(self.api.cke.repo.domains()), before)
        next_key = self.api.cke.crawler.create(dict(config, max_calls=100), continuation=key)
        finished = self.finish(next_key)
        self.assertEqual(finished["state"], "completed", finished["error"])
        self.assertEqual(len(self.api.cke.repo.domains()), before + 1)
        self.assertEqual(sum(phase == "extract" for phase, _ in self.teacher.calls), 2)

    def test_import_during_review_invalidates_the_snapshot(self):
        original = self.teacher.complete
        imported = []
        name = "Formal and Informal Logic / assumptions"
        self.teacher.topic_aliases[name] = "Newly imported equivalent"
        def import_during_call(prompt, cancel):
            answer = original(prompt, cancel)
            if "Topic comparison:" in prompt and not imported:
                with self.api.storage.transaction() as db:
                    db.execute("INSERT INTO cke_domains VALUES ('concurrent-topic','epistemology','Newly imported equivalent')")
                imported.append(True)
            return answer
        self.teacher.complete = import_during_call
        session = self.start()
        self.assertEqual(len(self.api.cke.repo.domains()), len(DOMAINS) + 1)  # Only the imported topic was added.
        reviews = [op for op in session["operations"] if op["phase"] == "topic_review"]
        self.assertTrue(any(op["result"].get("stale") for op in reviews))
        self.assertTrue(any(e["type"] == "topic_reviewed" and e["data"]["canonical_id"] == "concurrent-topic" for e in session["log"]))

    def test_format_repair_of_topic_review_keeps_the_same_proposal(self):
        original = self.teacher.complete
        broken = []
        def answer(prompt, cancel):
            if prompt.startswith("Fix the JSON syntax"):
                return broken[0]
            reply = original(prompt, cancel)
            if "Topic comparison:" in prompt and not broken:
                broken.append(reply)
                return reply[:-1]
            return reply
        self.teacher.complete = answer
        session = self.start()
        self.assertEqual(len(self.api.cke.repo.domains()), len(DOMAINS) + 1)
        self.assertEqual(sum(e["type"] == "format_error" for e in session["log"]), 1)

    def test_uncertain_or_invalid_identity_never_publishes_a_topic(self):
        original = self.teacher.complete
        def uncertain(prompt, cancel):
            if "Topic comparison:" in prompt:
                return json.dumps({"decision": "uncertain", "topic_id": None, "reason": "The scopes cannot be distinguished."})
            return original(prompt, cancel)
        self.teacher.complete = uncertain
        key = self.api.cke.crawler.create(self.config)
        session = self.finish(key)
        self.assertEqual(session["state"], "failed")
        self.assertIn("uncertain", session["error"])
        self.assertIsNotNone(session["topic_review"])
        self.assertEqual(len(self.api.cke.repo.domains()), len(DOMAINS))
        with self.assertRaisesRegex(ValueError, "outside"):
            parse_review(json.dumps({"decision": "reuse", "topic_id": "invented-id", "reason": "same"}), {"existing_topics": []})

    def test_planning_and_extraction_receive_existing_topic_definitions(self):
        first = self.start()
        self.teacher.calls.clear()
        self.start()
        for phase, prompt in self.teacher.calls:
            if phase == "plan":
                scope = json.loads(prompt.split("\n\nReview scope:\n")[1])
            elif phase == "extract":
                scope = json.loads(prompt.split("\n\nRelated knowledge:\n")[1])
            else:
                continue
            self.assertTrue(any(t["name"].endswith("/ assumptions") for t in scope["existing_topics"]))
            self.assertGreaterEqual(scope["existing_topics_total"], 8)
        saved = self.api.cke.repo.recipes()["recipes"][0]
        self.assertIn("example", saved)
        self.assertIn(saved["example"]["application"], models.dumps(models.runtime_recipe(saved)))

    def test_new_procedure_requires_complete_worked_example(self):
        recipe = procedure("Check assumptions")
        del recipe["example"]
        with self.assertRaisesRegex(ValueError, "example"):
            parse_response(models.dumps({"recipes": [recipe], "subdomains": []}), configuration(self.config))

    def test_child_can_be_placed_under_a_sibling_but_not_under_an_invented_parent(self):
        with self.api.storage.transaction() as db:
            db.execute("INSERT INTO cke_domains VALUES ('representativeness','logic','Sample composition')")
        original = self.teacher.complete
        def classify(prompt, cancel):
            answer = original(prompt, cancel)
            if "Topic comparison:" in prompt:
                result = json.loads(answer)
                scope = json.loads(prompt.split("Topic comparison:\n")[1])
                candidate = scope["proposed_topic"]["name"]
                result["placement"].update(parent_id=("representativeness" if candidate == "Who is missing" else "made-up"),
                                           scope_test="Even a large sample can miss a group.")
                return json.dumps(result)
            return answer
        self.teacher.complete = classify
        self.teacher.child_topics = [{"name": "Who is missing", "focus": "Check which groups are absent."},
                                     {"name": "One poll", "focus": "A single example."}]
        # Stop after root extraction and both topic reviews.
        key = self.api.cke.crawler.create(dict(self.config, max_depth=2, max_calls=5))
        session = self.finish(key)
        parent = self.api.storage.query("SELECT parent_id FROM cke_domains WHERE name='Who is missing'")
        self.assertEqual(parent[0][0], "representativeness")
        child = next(t for t in session["frontier"] if t["name"] == "Who is missing")
        self.assertEqual(child["depth"], 2)
        self.assertFalse(self.api.storage.query("SELECT 1 FROM cke_domains WHERE name='One poll'"))
        self.assertTrue(any(e["type"] == "topic_deferred" for e in session["log"]))
        self.assertTrue(self.api.storage.query("SELECT 1 FROM cke_settings WHERE key LIKE 'unplaced:%'"))

    def test_placement_requires_two_methods_for_a_root_and_obeys_max_depth(self):
        from cke.topics import parse_placement
        root = {"id": "logic", "path": [], "name": "Logic"}
        deep = {"id": "child", "path": ["Logic"], "name": "One skill"}
        scope = {"existing_topics": [deep], "previous_best": None, "discovery_parent": root, "parent_depth_limit": 1}
        decision = {"parent_id": "logic", "reason": "Narrower.", "scope_test": "Applies within logic.",
                    "procedures": ["Same method", "same method"]}
        with self.assertRaisesRegex(ValueError, "two distinct"):
            parse_placement(decision, scope)
        with self.assertRaisesRegex(ValueError, "eligible"):
            parse_placement(dict(decision, parent_id="child"), scope)

    def test_audit_preserves_subtree_depth_and_excludes_descendants(self):
        from cke.audit_topics import audit
        catalogue = [
            {"id": "root", "parent_id": None, "name": "Domain", "focus": "", "path": []},
            {"id": "category", "parent_id": "root", "name": "Category", "focus": "", "path": ["Domain"]},
            {"id": "skill", "parent_id": "category", "name": "Skill", "focus": "", "path": ["Domain", "Category"]},
            {"id": "sibling", "parent_id": "root", "name": "Sibling", "focus": "", "path": ["Domain"]},
        ]
        class Reader:
            def complete(self, prompt, cancel):
                scope = json.loads(prompt.split("Topic comparison:\n")[1])
                self.scope = scope
                return json.dumps({"placement": {"parent_id": "root", "reason": "Both methods fit.",
                                   "scope_test": "Both concern the same domain.", "procedures": ["Method A", "Method B"]}})
        teacher = Reader()
        result, = audit(configuration(dict(self.config, max_depth=2)), catalogue, [catalogue[1]], teacher, 1)
        self.assertEqual(result["action"], "keep")
        self.assertEqual(teacher.scope["parent_depth_limit"], 1)
        self.assertEqual({t["id"] for t in teacher.scope["existing_topics"]}, {"root", "sibling"})

    def test_missing_planning_example_is_added_before_extraction(self):
        original = self.teacher.complete
        def without_example(prompt, cancel):
            answer = original(prompt, cancel)
            if "Review scope:" in prompt:
                value = json.loads(answer)
                value.pop("example", None)
                return json.dumps(value)
            return answer
        self.teacher.complete = without_example
        session = self.start(max_depth=0)
        self.assertEqual([phase for phase, _ in self.teacher.calls], ["plan", "plan_example", "extract", "procedure_review"])
        event = next(e for e in session["log"] if e["type"] == "gap_example")
        self.assertIn("bus", event["data"]["example"])


if __name__ == "__main__":
    unittest.main()
