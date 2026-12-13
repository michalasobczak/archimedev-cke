"""CKE library invariants: immutable versions, atomic imports and the strict Ollama adapter."""
from __future__ import annotations

import copy
import json
import threading
import unittest

from cke.schema import DOMAINS
from unittest.mock import patch

from cke import backends
from cke import models
from tests import seed_library as pilot
from cke.repository_sqlite import Repository
from cke.server import Api
from cke.storage import Storage
from tests.ollama_fake import ScriptedOllama


class LibraryTest(unittest.TestCase):
    def setUp(self):
        self.store = Storage(None)
        self.addCleanup(self.store.close)
        self.repo = Repository(self.store)
        self.document = pilot.library()

    def test_seed_and_json_roundtrip_with_untrusted_validation(self):
        self.assertEqual(len(self.repo.domains()), len(DOMAINS))
        self.document["recipes"][0]["validation_status"] = "validated"
        self.document["recipes"][0]["validation_records"] = [{"passed": True}]
        self.repo.import_library(self.document)
        exported = self.repo.export_library()
        self.assertTrue(all(r["validation_status"] == "candidate" for r in exported["recipes"]))
        self.assertEqual(len(self.repo.import_library(exported)["unchanged"]), 3)
        self.assertEqual(len(self.repo.recipes()["recipes"]), 3)

    def test_coverage_history_replays_merges_revisions_and_domain_moves(self):
        day = "2026-01-01T10:00:"
        self.store.clock = lambda: day+"01Z"
        self.assertEqual(self.repo.coverage_history()["start_at"], None)
        self.repo.import_library(self.document)
        source, destination = [copy.deepcopy(r) for r in self.document["recipes"][:2]]
        self.store.clock = lambda: day+"02Z"
        destination.update(revision=2, change={"previous_revision": 1, "reason": "Merge"},
                           relations=[{"kind": "merged_from", "recipe_id": source["id"], "revision": 1}])
        self.repo.import_library({"schema_version": 1, "recipes": [destination]})
        self.store.clock = lambda: day+"03Z"
        source.update(revision=2, domain_id="cognitive-science", change={"previous_revision": 1, "reason": "Revise"})
        self.repo.import_library({"schema_version": 1, "recipes": [source]})
        chart = self.repo.coverage_history()
        series = {d["id"]: d["points"] for d in chart["domains"]}
        self.assertEqual(series["epistemology"], [[day+"01Z", 1], [day+"02Z", 0]])
        self.assertEqual(series["cognitive-science"], [[day+"03Z", 1]])
        self.assertEqual(series[destination["domain_id"]], [[day+"01Z", 1]])
        for root in self.repo.knowledge_tree()["domains"]:
            points = series[root["id"]]
            self.assertEqual(points[-1][1] if points else 0, root["procedure_count"])

    def test_map_coverage_counts_each_topic_with_direct_procedures_once(self):
        self.document["domains"] = [{"id": "deduction", "name": "Deduction", "parent_id": "logic"}]
        for recipe in self.document["recipes"]:
            recipe.update(domain_id="logic", subdomain_id="deduction")
        self.repo.import_library(self.document)
        tree = self.repo.knowledge_tree()
        self.assertEqual(tree["procedure_count"], 3)
        self.assertEqual((tree["topics_with_procedures"], tree["topic_count"]), (1, len(DOMAINS) + 1))

    def test_failed_import_is_atomic_including_new_domains(self):
        self.document["domains"] = [{"id": "new-domain", "parent_id": None, "name": "New domain"}]
        self.document["recipes"][1]["domain_id"] = "missing-domain"
        with self.assertRaisesRegex(ValueError, "unknown domain"):
            self.repo.import_library(self.document)
        self.assertEqual(self.repo.recipes()["total"], 0)
        self.assertEqual(len(self.repo.domains()), len(DOMAINS))

    def test_dry_run_writes_nothing_and_conflicting_revision_never_overwrites(self):
        self.assertEqual(len(self.repo.import_library(self.document, dry_run=True)["added"]), 3)
        self.assertEqual(self.repo.recipes()["total"], 0)
        self.repo.import_library(self.document)
        original = self.repo.recipe("cke-assumptions")["content_hash"]
        self.document["recipes"][0]["steps"].append("Changed instruction.")
        with self.assertRaises(models.Conflict):
            self.repo.import_library(self.document)
        self.assertEqual(self.repo.recipe("cke-assumptions")["content_hash"], original)

    def test_versions_preserve_content_and_restart_validation(self):
        self.repo.import_library(self.document)
        r = copy.deepcopy(self.document["recipes"][0])
        r.update(revision=2, change={"previous_revision": 1, "reason": "Simplify"})
        r["steps"] = ["New steps."]
        self.repo.import_library({"schema_version": 1, "recipes": [r]}, expected_revision=1)
        self.assertEqual([r["revision"] for r in self.repo.versions(r["id"])], [1, 2])
        self.assertEqual(self.repo.recipe(r["id"])["validation_status"], "candidate")
        with self.assertRaises(models.Conflict):
            self.repo.import_library({"schema_version": 1, "recipes": [r]}, expected_revision=1)

    def test_domain_cycles_and_wrong_subdomains_are_rejected(self):
        self.document["domains"] = [{"id": "x", "parent_id": "y", "name": "X"},
                                    {"id": "y", "parent_id": "x", "name": "Y"}]
        with self.assertRaisesRegex(ValueError, "cycle"):
            self.repo.import_library(self.document)
        self.document.pop("domains")
        self.document["recipes"][0]["subdomain_id"] = "logic"
        with self.assertRaisesRegex(ValueError, "subdomain"):
            self.repo.import_library(self.document)

    def test_only_actionable_content_is_rendered(self):
        r = self.document["recipes"][0]
        compact = models.dumps(models.runtime_recipe(r))
        for field in ("provenance", "validation_status", "domain_id", "revision", "tier"):
            self.assertNotIn('"' + field + '"', compact)
        self.assertIn(r["verification"][0], compact)
        self.assertIn(r["limitations"][0], compact)

class LibraryRoutesTest(unittest.TestCase):
    def setUp(self):
        self.api = Api()
        self.addCleanup(self.api.storage.close)
        self.addCleanup(self.api.shutdown)
        self.repo = self.api.cke.repo
        self.repo.import_library(pilot.library())

    def http(self, method, path, data=None):
        status, _, raw = self.api.handle(method, "/api/cke/" + path, json.dumps(data).encode() if data is not None else b"")
        return status, json.loads(raw)

    def test_version_and_library_routes_validate_conflicts_and_dry_run(self):
        self.assertEqual(self.http("POST", "library/import", {"library": pilot.library(), "dry_run": True})[0], 200)
        r = self.repo.recipe("cke-assumptions")
        r.update(revision=2, change={"previous_revision": 1, "reason": "Edit"})
        status, _ = self.http("POST", "recipes/cke-assumptions/versions", {"expected_revision": 1, "recipe": r})
        self.assertEqual(status, 201)
        self.assertEqual(len(self.http("GET", "recipes/cke-assumptions/versions")[1]["versions"]), 2)
        self.assertEqual(self.http("POST", "recipes/cke-assumptions/versions", {"expected_revision": 1, "recipe": r})[0], 409)

    def test_removed_experiment_routes_are_unknown(self):
        for method, path in (("POST", "pilot"), ("GET", "experiments"), ("GET", "task-sets"), ("GET", "dashboard")):
            self.assertEqual(self.http(method, path, {} if method == "POST" else None)[0], 404)


class StrictAdapterTest(unittest.TestCase):
    def server(self, script, metadata=None):
        fake = ScriptedOllama(script, metadata)
        self.addCleanup(fake.close)
        return fake

    def adapter(self, fake, reports):
        return backends.OllamaExecutor("small", host=fake.url, strict=True,
                                      options={"num_ctx": 4096, "num_predict": 128, "seed": 17, "think": False},
                                      on_measurement=reports.append)

    def test_fixed_limits_ignore_shared_learning_and_do_not_retry_empty_or_length(self):
        for scenario in ("empty", "length", "partial"):
            with self.subTest(scenario=scenario):
                fake, reports = self.server([(scenario, "partial")]), []
                with patch.dict(backends._LEARNED, {(fake.url, "small"): (16000, True)}):
                    adapter = self.adapter(fake, reports)
                    with self.assertRaises(backends.ExecutorResponseError):
                        adapter.complete([{"role": "user", "content": "Task"}], threading.Event())
                self.assertEqual(len(fake.chats), 1)
                self.assertEqual(fake.chats[0]["options"]["num_predict"], 128)
                self.assertEqual(fake.chats[0]["options"]["num_ctx"], 4096)
                self.assertFalse(fake.chats[0]["think"])
                self.assertEqual(len(reports), 1)
                self.assertIsNone(reports[0]["cost"])
                self.assertEqual(reports[0]["usage_source"], "unavailable")

    def test_oversized_prompt_fails_without_modifying_it_or_generating(self):
        fake, reports = self.server([("text", "answer")]), []
        messages = [{"role": "user", "content": "x" * 18000}]
        before = copy.deepcopy(messages)
        with self.assertRaisesRegex(backends.ExecutorResponseError, "do not fit"):
            self.adapter(fake, reports).complete(messages, threading.Event())
        self.assertEqual(messages, before)
        self.assertEqual(fake.chats, [])

    def test_reported_ollama_counts_are_preserved(self):
        payload = {"message": {"content": '{"answer":1}'}, "done": True, "done_reason": "stop",
                   "prompt_eval_count": 37, "eval_count": 9, "load_duration": 123}
        reports = []
        adapter = backends.OllamaExecutor("small", strict=True, options={"num_ctx": 4096, "num_predict": 128},
                                          on_measurement=reports.append)
        with patch.object(adapter, "_show", return_value={}), patch.object(backends, "_http_exchange", return_value=(item for item in [json.dumps(payload).encode()])):
            self.assertEqual(adapter.complete([{"role": "user", "content": "task"}], threading.Event()), '{"answer":1}')
        self.assertEqual(reports[0]["input_tokens"], 37)
        self.assertEqual(reports[0]["output_tokens"], 9)
        self.assertEqual(reports[0]["provider_metrics"]["load_duration"], 123)
