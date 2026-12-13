"""Recursive discovery, model-selected gaps, bounded context and durable control."""
import copy
import json
import os
import sys
import tempfile
import threading
import unittest

from cke.schema import DOMAINS

from cke import backends
from tests import seed_library as pilot
from cke.crawler import configuration, prompt_limit, plan_prompt, extract_prompt
from cke.server import Api
from cke.storage import Storage


def procedure(name):
    return {"name": "Method for " + name, "purpose": "Resolve uncertainty about " + name,
            "applicability": {"when": ["Reasoning about " + name], "unless": ["All premises are established."]},
            "steps": ["State the premises.", "Construct an alternative consistent with the premises.", "Compare the conclusions."],
            "verification": ["Check every premise for " + name], "limitations": ["Finite examples do not prove a universal conclusion."],
            "example": {"situation": "A bus is late, so you think it broke down.", "application": "List another cause: heavy traffic. Check the traffic report before deciding.", "result": "A late bus alone does not prove a breakdown."}}


class Teacher:
    def __init__(self):
        self.calls = []
        self.stop = False
        self.block_phase = None
        self.entered = threading.Event()
        self.invalid = False
        self.duplicate = False
        self.topic_aliases = {}
        self.child_topics = None

    def complete(self, prompt, cancel):
        phase = "procedure_review" if "Procedure review:" in prompt else "plan_example" if "\n\nSelected gap:\n" in prompt else "topic_review" if "\n\nTopic comparison:\n" in prompt else "plan" if "\n\nReview scope:\n" in prompt else "extract"
        self.calls.append((phase, prompt))
        if self.block_phase == phase:
            self.entered.set()
            while not cancel.wait(0.01):
                pass
            raise backends.Cancelled()
        if self.invalid:
            return "invalid JSON"
        if phase == "procedure_review":
            scope = json.loads(prompt.split("Procedure review:\n", 1)[1])
            verdicts = []
            for candidate in scope["candidates"]:
                row = {"id": candidate["id"], "duplicate_id": None, "reason": "Scripted review."}
                if scope["check_examples"]:
                    row.update(step_checks=[candidate["example"]["application"]] * len(candidate["steps"]), conclusion_supported=True)
                verdicts.append(row)
            return json.dumps({"reviews": verdicts})

        if phase == "plan_example":
            return json.dumps({"example": "The bus is late. How can we check whether traffic or a breakdown caused the delay?"})
        if phase == "topic_review":
            scope = json.loads(prompt.split("\n\nTopic comparison:\n", 1)[1])
            target = self.topic_aliases.get(scope["proposed_topic"]["name"], scope["proposed_topic"]["name"])
            match = next((t for t in scope["existing_topics"] if t["name"].casefold() == target.casefold()), None)
            return json.dumps({"decision": "reuse" if match else "distinct", "topic_id": match["id"] if match else None, "reason": "Scripted topic comparison.",
                               "placement": {"parent_id": scope["proposed_topic"]["parent_id"], "reason": "Specializes the tested skill.",
                                             "scope_test": "Every case uses the parent skill.", "procedures": ["Trace a premise", "Compare explanations"]}})
        if phase == "plan":
            scope = json.loads(prompt.split("\n\nReview scope:\n", 1)[1].split("\nPrevious error to correct:")[0])
            if self.stop:
                return json.dumps({"stop": True, "topic_id": None, "gap": "", "reason": "No useful unaddressed skill in this reviewed scope."})
            # Deliberately select the last option, not FIFO or the application's first topic.
            item = scope["pending_topics"][-1]
            return json.dumps({"stop": False, "topic_id": item["id"], "gap": "Missing method for " + item["name"],
                               "reason": "The indexed procedures do not explain this competence.",
                               "example": "The bus is late. Which missing facts would help us find the cause?"})
        context = json.loads(prompt.split("\n\nRelated knowledge:\n", 1)[1])
        name = context["path"][-1]
        children = [] if context["depth"] >= context["depth_limit"] else [
            {"name": name + " / assumptions", "focus": "Inspect a narrower unresolved competence."}]
        if self.child_topics is not None and context["depth"] < context["depth_limit"]:
            children = self.child_topics
        return json.dumps({"recipes": [procedure("same content" if self.duplicate else name)], "subdomains": children})


class CrawlTest(unittest.TestCase):
    def setUp(self):
        self.teacher = Teacher()
        self.api = Api(crawler_factory=lambda config: self.teacher)
        self.addCleanup(self.api.storage.close)
        self.addCleanup(self.api.shutdown)
        self.store = self.api.cke.crawl_store
        self.config = {"backend": "codex", "model": "test-large", "domains": ["Formal and Informal Logic"],
                       "max_depth": 2, "max_calls": 20}

    def request(self, method, suffix, body=None):
        status, _, payload = self.api.handle(method, "/api/cke/" + suffix, json.dumps(body).encode() if body is not None else b"")
        return status, json.loads(payload)

    def start(self, config=None):
        return self.api.cke.crawler.create(config or self.config)

    def finish(self, key):
        self.api.cke.crawler.workers[key][0].join(5)
        self.assertFalse(self.api.cke.crawler.workers[key][0].is_alive())
        return self.store.session(key)

    def test_model_discovers_children_and_new_knowledge_changes_next_plan(self):
        key = self.start()
        session = self.finish(key)
        self.assertEqual(session["state"], "completed", session["error"])
        self.assertEqual(session["calls"], 11)  # Three plans, extractions and reviews, plus two topic comparisons.
        self.assertEqual(session["recipes_count"], 3)
        self.assertEqual([t["depth"] for t in session["frontier"]], [0, 1, 2])
        self.assertEqual(session["counts"], {"done": 3})
        plans = [json.loads(prompt.split("\n\nReview scope:\n")[1]) for phase, prompt in self.teacher.calls if phase == "plan"]
        self.assertEqual([p["catalog_total"] for p in plans], [0, 1, 2])
        self.assertIn("assumptions", plans[1]["pending_topics"][0]["name"])
        docs = self.api.cke.repo.recipes()["recipes"]
        self.assertTrue(all(d["provenance"][0]["session_id"] == key for d in docs))
        self.assertTrue(all(d["validation_status"] == "candidate" for d in docs))
        for _, prompt in self.teacher.calls:
            self.assertLessEqual(len(prompt.encode()), prompt_limit(session["config"]))

    def test_public_sessions_always_start_with_fixed_domains_and_seeded_basic_topics(self):
        from cke.schema import SEED_TOPICS
        self.teacher.stop = True
        status, result = self.request("POST", "sessions", {"backend": "codex", "max_calls": 1})
        self.assertEqual(status, 202)
        session = self.finish(result["id"])
        self.assertEqual(session["config"]["domains"], [name for _, name in DOMAINS])
        roots = [t for t in session["frontier"] if t["parent_id"] is None]
        self.assertEqual(len(roots), len(DOMAINS))
        seeded = [t for t in session["frontier"] if t["root_id"] == "basic-reasoning" and t["depth"] == 1]
        self.assertEqual([t["name"] for t in seeded], [name for name, _ in SEED_TOPICS["basic-reasoning"]])
        status, result = self.request("POST", "sessions", {"backend": "codex", "domains": ["Custom"]})
        self.assertEqual(status, 400)
        self.assertIn("fixed", result["error"])

    def test_basic_reasoning_stays_shallow_and_allows_abstract_examples(self):
        from cke.crawler import depth_limit, extract_prompt
        config = configuration({"backend": "codex", "max_depth": 4})
        self.assertEqual(depth_limit(config, "basic-reasoning"), 1)
        self.assertEqual(depth_limit(config, "logic"), 4)
        self.assertEqual(depth_limit(dict(config, max_depth=0), "basic-reasoning"), 0)
        plan = {"topic_id": "t", "gap": "g", "reason": "r"}
        self.assertIn("people A, B and C", extract_prompt(config, plan, {"root_id": "basic-reasoning"}))
        self.assertNotIn("people A, B and C", extract_prompt(config, plan, {"root_id": "logic"}))

    def test_continuation_adds_a_new_domain_without_dropping_pending_work(self):
        old = [name for i, name in DOMAINS if i != "basic-reasoning"]
        store = self.api.cke.crawl_store
        first = store.create(configuration({"backend": "codex", "domains": old, "max_depth": 2}))
        store.transition(first, "running")
        store.transition(first, "budget_exhausted")
        second = store.create(configuration({"backend": "codex", "domains": [n for _, n in DOMAINS], "max_depth": 2}),
                              continuation=first)
        session = store.session(second)
        self.assertEqual(session["log"][0]["type"], "continued")
        roots = sorted(t["root_id"] for t in session["frontier"] if t["parent_id"] is None)
        self.assertEqual(roots, sorted(i for i, _ in DOMAINS))
        self.assertEqual(sum(t["root_id"] == "basic-reasoning" and t["depth"] == 1 for t in session["frontier"]), 12)

    def test_removing_session_is_reversible_and_keeps_procedures(self):
        key = self.start(dict(self.config, max_depth=0))
        session = self.finish(key)
        self.assertEqual(session["recipes_count"], 1)
        status, _ = self.request("POST", "sessions/" + key + "/archive", {})
        self.assertEqual(status, 200)
        self.assertEqual(self.store.sessions(), [])
        self.assertTrue(self.store.session(key)["archived"])
        self.assertEqual(self.api.cke.repo.recipes()["total"], 1)
        self.request("POST", "sessions/" + key + "/archive", {"archived": False})
        self.assertFalse(self.store.session(key)["archived"])
        self.assertEqual(self.store.sessions()[0]["id"], key)

    def test_log_has_dates_and_preserves_event_order(self):
        from datetime import datetime
        key = self.start(dict(self.config, max_depth=0))
        session = self.finish(key)
        log = session["log"]
        self.assertEqual([entry["seq"] for entry in log], sorted(entry["seq"] for entry in log))
        for entry in log:
            datetime.fromisoformat(entry["ts"].replace("Z", "+00:00"))
        phases = [entry["type"] for entry in log]
        self.assertLess(phases.index("planned"), phases.index("extracted"))
        self.assertEqual(phases[-1], "completed")

    def test_configuration_persists_across_new_api_instance_and_preserves_models(self):
        with tempfile.TemporaryDirectory() as directory:
            path = os.path.join(directory, "settings.sqlite3")
            api = Api(storage=Storage(path))
            settings = {"backend": "opencode", "model": "opencode-go/deepseek-v4.1-flash", "max_calls": 40}
            try:
                status, _, body = api.handle("POST", "/api/cke/config", json.dumps({
                    "configuration": settings, "model_preferences": {"codex": "other-model"}}).encode())
                self.assertEqual(status, 200)
            finally:
                api.shutdown()
                api.storage.close()
            reopened = Api(storage=Storage(path))
            try:
                _, _, body = reopened.handle("GET", "/api/cke/config")
                data = json.loads(body)
                self.assertEqual(data["configuration"]["backend"], "opencode")
                self.assertEqual(data["configuration"]["model"], settings["model"])
                self.assertEqual(data["configuration"]["max_calls"], 40)
                self.assertEqual(len(data["configuration"]["domains"]), len(DOMAINS))
                self.assertEqual(data["model_preferences"]["codex"], "other-model")
                self.assertEqual(data["model_preferences"]["opencode"], settings["model"])
            finally:
                reopened.shutdown()
                reopened.storage.close()

    def test_invalid_configuration_save_does_not_replace_good_settings(self):
        self.assertEqual(self.request("POST", "config", {"configuration": {"backend": "codex", "model": "chosen"}})[0], 200)
        self.assertEqual(self.request("POST", "config", {"configuration": {"backend": "ollama", "model": None}})[0], 400)
        data = self.request("GET", "config")[1]
        self.assertEqual(data["configuration"]["model"], "chosen")

    def test_equally_populated_domains_have_a_stable_first_turn(self):
        config = dict(self.config, domains=["Formal and Informal Logic", "Epistemology"], max_calls=2)
        key = self.start(config)
        session = self.finish(key)
        selected = next(op for op in session["operations"] if op["phase"] == "extract")
        item = self.store.item(selected["item_id"])
        self.assertEqual(item["name"], "Epistemology")
        self.assertEqual(session["state"], "budget_exhausted")
        self.assertEqual(session["recipes_count"], 0)
        self.assertIsNotNone(session["procedure_review"])
        self.assertEqual(session["calls"], 2)

    def test_scoped_model_stop_has_reason_and_never_claims_proven_completeness(self):
        self.teacher.stop = True
        key = self.start()
        session = self.finish(key)
        self.assertEqual(session["state"], "completed")
        self.assertEqual(session["calls"], 1)
        self.assertEqual(session["counts"], {"covered": 1})
        self.assertIn("not proof", session["stop_reason"])
        self.assertIn("reviewed_scope".replace("_", " "), session["stop_reason"].replace("topic ", ""))
        self.assertEqual(session["operations"][0]["result"]["decision"]["stop"], True)

    def test_pause_resume_preserves_selected_gap_without_replanning(self):
        self.teacher.block_phase = "extract"
        key = self.start(dict(self.config, max_depth=0))
        self.assertTrue(self.teacher.entered.wait(2))
        self.request("POST", "sessions/" + key + "/pause", {})
        paused = self.finish(key)
        self.assertEqual(paused["state"], "paused")
        self.assertIsNotNone(paused["plan"])
        self.assertEqual(paused["recipes_count"], 0)
        self.teacher.block_phase = None
        self.assertEqual(self.request("POST", "sessions/" + key + "/resume", {})[0], 200)
        resumed = self.finish(key)
        self.assertEqual(resumed["state"], "completed")
        self.assertEqual([phase for phase, _ in self.teacher.calls], ["plan", "extract", "extract", "procedure_review"])
        self.assertEqual(resumed["recipes_count"], 1)
        self.assertEqual(resumed["calls"], 4)  # The cancelled provider call still consumes budget.

    def test_stop_interrupts_inflight_model_and_does_not_extract_after_stop(self):
        self.teacher.block_phase = "plan"
        key = self.start()
        self.assertTrue(self.teacher.entered.wait(2))
        self.assertEqual(self.request("POST", "sessions", {"backend": "codex"})[0], 409)
        self.assertEqual(self.request("POST", "sessions/" + key + "/archive", {})[0], 409)
        self.request("POST", "sessions/" + key + "/stop", {})
        session = self.finish(key)
        self.assertEqual(session["state"], "stopped")
        self.assertEqual(session["recipes_count"], 0)
        self.assertEqual(self.request("POST", "sessions/" + key + "/resume", {})[0], 409)

    def test_invalid_response_is_saved_and_can_be_retried_explicitly(self):
        self.teacher.invalid = True
        key = self.start(dict(self.config, max_depth=0))
        failed = self.finish(key)
        self.assertEqual(failed["state"], "failed")
        operation = failed["operations"][0]
        self.assertEqual(self.store.operation(key, operation["id"])["response"], "invalid JSON")
        self.assertEqual(failed["calls"], 2)  # Original request and one bounded JSON repair.
        self.teacher.invalid = False
        self.request("POST", "sessions/" + key + "/resume", {})
        retried = self.finish(key)
        self.assertEqual(retried["state"], "completed")
        self.assertIn("Previous error to correct", self.teacher.calls[2][1])

    def test_invalid_json_is_repaired_once_and_saved_as_the_same_topic(self):
        original = self.teacher.complete
        saved = {}
        def answer(prompt, cancel):
            if prompt.startswith("Fix the JSON syntax"):
                return saved["valid"]
            value = original(prompt, cancel)
            if "Related knowledge:" in prompt and "valid" not in saved:
                saved["valid"] = value
                return value[:-1]  # One missing closing brace, with all procedure text intact.
            return value
        self.teacher.complete = answer
        key = self.start(dict(self.config, max_depth=0))
        session = self.finish(key)
        self.assertEqual(session["state"], "completed", session["error"])
        self.assertEqual(session["calls"], 4)
        self.assertEqual(session["recipes_count"], 1)
        self.assertEqual(sum(entry["type"] == "format_error" for entry in session["log"]), 1)
        self.assertTrue(any(entry["type"] == "call" and entry["data"].get("format_repair") for entry in session["log"]))

    def test_missing_or_text_stop_flag_gets_one_format_repair(self):
        for flag in (None, "false"):
            with self.subTest(flag=flag):
                original = Teacher()
                repair = []
                def answer(prompt, cancel):
                    if prompt.startswith("Fix the JSON syntax"):
                        self.assertIn("stop must be a JSON boolean", prompt)
                        return repair[0]
                    value = original.complete(prompt, cancel)
                    if "Review scope:" in prompt and not repair:
                        repair.append(value)
                        parsed = json.loads(value)
                        if flag is None:
                            del parsed["stop"]
                        else:
                            parsed["stop"] = flag
                        return json.dumps(parsed)
                    return value
                self.teacher.complete = answer
                key = self.start(dict(self.config, max_depth=0, domains=["Epistemology" if flag else "Heuristics"]))
                session = self.finish(key)
                self.assertEqual(session["state"], "completed", session["error"])
                self.assertEqual(session["calls"], 4)
                self.assertEqual(sum(e["type"] == "format_error" for e in session["log"]), 1)

    def test_missing_subdomains_collection_is_repaired_without_losing_recipes(self):
        original = self.teacher.complete
        saved = {}
        def answer(prompt, cancel):
            if prompt.startswith("Fix the JSON syntax"):
                return saved["complete"]
            value = original(prompt, cancel)
            if "Related knowledge:" in prompt and "complete" not in saved:
                saved["complete"] = value
                parsed = json.loads(value)
                del parsed["subdomains"]
                return json.dumps(parsed)
            return value
        self.teacher.complete = answer
        key = self.start(dict(self.config, max_depth=0))
        session = self.finish(key)
        self.assertEqual(session["state"], "completed", session["error"])
        self.assertEqual(session["calls"], 4)
        self.assertEqual(session["recipes_count"], 1)

    def test_knowledge_tree_counts_descendants_and_links_to_each_procedure(self):
        key = self.start()
        self.finish(key)
        status, tree = self.request("GET", "tree")
        self.assertEqual(status, 200)
        self.assertEqual(tree["procedure_count"], 3)
        self.assertEqual(tree["topic_count"], len(DOMAINS) + 2)  # The roots and two discovered subtopics.
        self.assertEqual(tree["explored_count"], 3)
        self.assertEqual(tree["unexplored_count"], len(DOMAINS) - 1)
        self.assertEqual(tree["covered_count"], 0)
        root = next(node for node in tree["domains"] if node["id"] == "logic")
        self.assertEqual(root["topic_count"], 3)
        self.assertEqual(root["explored_count"], 3)
        self.assertEqual(root["crawl_state"], "explored")
        self.assertEqual(root["direct_count"], 1)
        self.assertEqual(root["procedure_count"], 3)
        self.assertEqual(root["children"][0]["procedure_count"], 2)
        self.assertEqual(root["children"][0]["children"][0]["procedure_count"], 1)
        ref = root["children"][0]["recipes"][0]
        status, procedure = self.request("GET", "recipes/" + ref["id"] + "?revision=" + str(ref["revision"]))
        self.assertEqual(status, 200)
        self.assertEqual(procedure["name"], ref["name"])

    def test_global_topic_progress_deduplicates_sessions_and_preserves_archived_work(self):
        first = self.start(dict(self.config, max_calls=4))
        self.finish(first)
        before = self.api.cke.repo.knowledge_tree()
        self.assertEqual(before["explored_count"], 1)
        second = self.api.cke.crawler.create(dict(self.config, max_calls=4), continuation=first)
        self.finish(second)
        tree = self.api.cke.repo.knowledge_tree()
        self.assertEqual(tree["topic_count"], before["topic_count"] + 1)
        self.assertEqual(tree["explored_count"], 2)  # Copied root is counted once.
        self.store.set_archived(first, True)
        self.store.set_archived(second, True)
        self.assertEqual(self.api.cke.repo.knowledge_tree(), tree)
        # A subsequent scoped saturation judgment must not erase a prior extraction.
        self.teacher.stop = True
        key = self.start()
        self.finish(key)
        tree = self.api.cke.repo.knowledge_tree()
        self.assertEqual(tree["explored_count"], 2)
        self.assertEqual(tree["covered_count"], 0)

    def test_global_covered_topics_are_distinct_from_extraction(self):
        self.teacher.stop = True
        self.finish(self.start())
        tree = self.api.cke.repo.knowledge_tree()
        self.assertEqual(tree["topic_count"], len(DOMAINS))
        self.assertEqual(tree["covered_count"], 1)
        self.assertEqual(tree["topics_with_procedures"], 0)
        self.assertEqual(tree["explored_count"], 0)
        self.assertEqual(tree["unexplored_count"], len(DOMAINS) - 1)
        self.assertEqual(tree["procedure_count"], 0)

    def test_duplicate_procedures_are_skipped_without_losing_recursion(self):
        self.teacher.duplicate = True
        key = self.start()
        session = self.finish(key)
        self.assertEqual(session["state"], "completed")
        self.assertEqual(len(session["frontier"]), 3)
        self.assertEqual(session["recipes_count"], 1)
        decisions = [e["data"]["action"] for e in session["log"] if e["type"] == "procedure_reviewed"]
        self.assertEqual(decisions, ["saved", "duplicate", "duplicate"])

    def test_large_catalog_is_paged_before_accepting_scope_saturation(self):
        documents = []
        for index in range(45):
            doc = copy.deepcopy(pilot.library()["recipes"][0])
            doc.update(id="large-index-" + str(index), name="Distinct method " + str(index), purpose=("Reason about evidence " * 20) + str(index))
            documents.append(doc)
        self.api.cke.repo.import_library({"schema_version": 1, "recipes": documents})
        self.teacher.stop = True
        key = self.start(dict(self.config, context_tokens=8192, output_tokens=1024))
        session = self.finish(key)
        self.assertEqual(session["state"], "completed", session["error"])
        self.assertGreater(session["calls"], 1)
        covered = set()
        for phase, prompt in self.teacher.calls:
            self.assertLessEqual(len(prompt.encode()), prompt_limit(session["config"]))
            scope = json.loads(prompt.split("\n\nReview scope:\n")[1])
            covered.update(item["id"] for item in scope["procedure_index"])
        self.assertEqual(covered, {d["id"] for d in documents})
        self.assertEqual(session["counts"], {"covered": 1})
        charged = [e["data"]["balance"] for e in session["log"] if e["type"] == "planned" and "balance" in e["data"]]
        self.assertEqual(len(charged), 1)
        self.assertEqual(charged[0]["round"], 1)

    def test_context_admission_keeps_related_procedures_whole_and_records_omissions(self):
        self.api.cke.repo.import_library(pilot.library())
        key = self.store.create(configuration(dict(self.config, context_tokens=8192, output_tokens=1024)))
        session = self.store.session(key)
        item = session["frontier"][0]
        plan = {"topic_id": item["id"], "gap": "Find an absent skill", "reason": "The current methods do not cover it", "stop": False}
        view = self.store.extraction_view(item, session["config"], plan)
        prompt = extract_prompt(session["config"], plan, view)
        self.assertLessEqual(len(prompt.encode()), prompt_limit(session["config"]))
        self.assertEqual(view["related_total"], len(view["existing_procedures"]) + view["omitted_related"])
        for doc in view["existing_procedures"]:
            self.assertEqual(doc["steps"], self.api.cke.repo.recipe(doc["id"])["steps"])

    def test_scope_stop_does_not_skip_pending_topics_outside_context(self):
        self.teacher.stop = True
        domains = ["Domain " + str(index) + " " + "x" * 100 for index in range(20)]
        key = self.start(dict(self.config, domains=domains))
        session = self.finish(key)
        self.assertEqual(session["state"], "completed", session["error"])
        self.assertGreater(session["calls"], 1)
        self.assertEqual(session["counts"], {"covered": 20})
        reviewed = set()
        for _, prompt in self.teacher.calls:
            scope = json.loads(prompt.split("\n\nReview scope:\n")[1])
            reviewed.update(item["id"] for item in scope["pending_topics"])
        self.assertEqual(reviewed, {item["id"] for item in session["frontier"]})

    def test_catalog_change_resets_a_partial_index_review(self):
        documents = []
        for index in range(40):
            doc = copy.deepcopy(pilot.library()["recipes"][0])
            doc.update(id="page-" + str(index), purpose="Existing method " * 20 + str(index))
            documents.append(doc)
        self.api.cke.repo.import_library({"schema_version": 1, "recipes": documents})
        config = configuration(dict(self.config, context_tokens=8192, output_tokens=1024))
        key = self.store.create(config)
        self.store.transition(key, "running")
        view = self.store.planning_view(key, config)
        self.assertIsNotNone(view["next_catalog_offset"])
        operation = self.store.begin_call(key, "plan", None, plan_prompt(config, view, None), view)
        self.store.finish_plan(key, operation, {"stop": True, "topic_id": None, "gap": "", "reason": "Scope covered"}, "{}", 0.01, view)
        self.assertGreater(self.store.session(key)["catalog_offset"], 0)
        new = copy.deepcopy(documents[0])
        new["id"] = "newly-imported"
        self.api.cke.repo.import_library({"schema_version": 1, "recipes": [new]})
        next_view = self.store.planning_view(key, config)
        self.assertEqual(next_view["catalog_offset"], 0)

    def test_configured_teacher_default_is_visible_and_frozen_on_start(self):
        from cke.config import Config
        from cke.server import configured_api
        api = configured_api(Config(supervisor_models={"claude": "opus"}), crawler_factory=lambda config: self.teacher)
        try:
            status, _, body = api.handle("GET", "/api/cke/config")
            self.assertEqual(json.loads(body)["crawler"]["default_backend"], "claude")
            status, _, body = api.handle("POST", "/api/cke/sessions", json.dumps(
                {"backend": "claude", "max_calls": 1}).encode())
            self.assertEqual(status, 202)
            key = json.loads(body)["id"]
            api.cke.crawler.workers[key][0].join(3)
            self.assertEqual(api.cke.crawl_store.session(key)["config"]["model"], "opus")
        finally:
            api.shutdown()
            api.storage.close()

    def test_model_call_and_time_limits_stop_real_worker(self):
        key = self.start(dict(self.config, max_calls=1))
        session = self.finish(key)
        self.assertEqual(session["state"], "budget_exhausted")
        self.assertEqual(session["calls"], 1)
        self.assertIsNotNone(session["plan"])
        self.assertEqual(self.request("POST", "sessions/" + key + "/resume", {})[0], 409)
        self.teacher.block_phase = "plan"
        self.teacher.entered.clear()
        key = self.start(dict(self.config, max_duration_s=1))
        self.assertTrue(self.teacher.entered.wait(2))
        session = self.finish(key)
        self.assertEqual(session["state"], "budget_exhausted")
        self.assertIn("Time limit", session["stop_reason"])

    def test_restart_keeps_frontier_and_selected_gap(self):
        self.teacher.block_phase = "extract"
        key = self.start()
        self.assertTrue(self.teacher.entered.wait(2))
        self.api.cke.crawler.shutdown()
        session = self.finish(key)
        self.assertEqual(session["state"], "interrupted")
        self.assertIsNotNone(session["plan"])
        self.store.transition(key, "running")
        self.store.recover()
        recovered = self.store.session(key)
        self.assertEqual(recovered["state"], "interrupted")
        self.assertEqual(recovered["plan"], session["plan"])
        self.assertEqual(recovered["calls"], 2)

    def test_stale_or_forged_topic_selection_is_rejected(self):
        class WrongTeacher:
            def complete(self, prompt, cancel):
                return json.dumps({"stop": False, "topic_id": "not-in-frontier", "gap": "test", "reason": "test"})
        self.api.cke.crawler.teacher_factory = lambda config: WrongTeacher()
        key = self.start()
        session = self.finish(key)
        self.assertEqual(session["state"], "failed")
        self.assertIn("outside", session["error"])
        self.assertEqual(session["recipes_count"], 0)

    def test_model_settings_are_frozen_and_passed_to_teacher(self):
        profiles = []
        self.api.cke.crawler.teacher_factory = lambda config: profiles.append(config) or self.teacher
        key = self.start(dict(self.config, backend="ollama", model="large-test", max_calls=1))
        self.finish(key)
        self.assertEqual(profiles[0]["model"], "large-test")
        self.assertEqual(profiles[0]["backend"], "ollama")
        self.assertEqual(self.request("POST", "sessions", dict(self.config, backend="ollama", model=None))[0], 400)

    def test_sse_journal_replays_from_cursor_and_ends(self):
        key = self.start(dict(self.config, max_depth=0))
        self.finish(key)
        events = self.store.events(key, 0)
        self.assertEqual([e["seq"] for e in events], list(range(1, len(events)+1)))
        after = events[-2]["seq"]
        status, _, stream = self.api.handle("GET", "/api/cke/sessions/"+key+"/events?after="+str(after))
        self.assertEqual(status, 200)
        chunks = list(stream)
        self.assertIn(b'"type":"end"', chunks[-1])
        self.assertIn(str(events[-1]["seq"]).encode(), chunks[0])

    def test_bad_recipe_rolls_back_topic_expansion_and_all_procedures(self):
        owner = self.teacher
        original = owner.complete
        def broken(prompt, cancel):
            value = original(prompt, cancel)
            if "Related knowledge:" in prompt:
                parsed = json.loads(value)
                parsed["recipes"].append({"name": "Invalid missing required fields"})
                return json.dumps(parsed)
            return value
        owner.complete = broken
        key = self.start()
        session = self.finish(key)
        self.assertEqual(session["state"], "failed")
        self.assertEqual(session["recipes_count"], 0)
        self.assertEqual(len(session["frontier"]), 1)
        self.assertEqual(self.api.cke.repo.recipes()["total"], 0)


class CliIntegrationTest(unittest.TestCase):
    def test_cli_adapter_drives_planning_and_extraction_in_real_subprocesses(self):
        with tempfile.TemporaryDirectory() as directory:
            path = os.path.join(directory, "teacher.py")
            with open(path, "w") as stream:
                stream.write('''import json,sys
prompt=sys.stdin.read()
if "Review scope:" in prompt:
    scope=json.loads(prompt.split("Review scope:\\n",1)[1])
    print(json.dumps({"topic_id":scope["pending_topics"][-1]["id"],"gap":"Check implication","reason":"Missing method","example":"The bus is late. Does this prove it broke down?","stop":False}))
else:
    print(json.dumps({"recipes":[],"subdomains":[]}))
''')
            api = Api(crawler_factory=lambda config: backends.CliSupervisor(
                "codex", command=[sys.executable, path], timeout=5))
            try:
                key = api.cke.crawler.create({"backend":"codex","domains":["Logic"],"max_depth":0,"max_calls":2})
                api.cke.crawler.workers[key][0].join(5)
                session = api.cke.crawl_store.session(key)
                self.assertEqual(session["state"], "completed", session["error"])
                self.assertEqual([op["phase"] for op in reversed(session["operations"])], ["plan","extract"])
            finally:
                api.shutdown()
                api.storage.close()


class CrawlerMigrationTest(unittest.TestCase):
    def test_reopening_a_database_keeps_the_existing_library(self):
        from cke.repository_sqlite import Repository
        with tempfile.TemporaryDirectory() as directory:
            path = os.path.join(directory,"knowledge.sqlite3")
            store=Storage(path)
            Repository(store).import_library(pilot.library())
            before=Repository(store).recipe("cke-assumptions")["content_hash"]
            store.close()
            store=Storage(path)
            try:
                self.assertEqual(Repository(store).recipe("cke-assumptions")["content_hash"],before)
                self.assertEqual(store.query("SELECT COUNT(*) FROM cke_sessions")[0][0],0)
            finally:
                store.close()
