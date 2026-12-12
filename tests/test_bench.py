"""Paired A/B/C benchmark helpers (spec 004). No model is called."""
from __future__ import annotations

import json
import os
import shutil
import tempfile
import unittest
from unittest import mock

from cke import bench


def procedure(key, name, purpose, steps):
    return {"id": f"cr-{key}", "revision": 1, "name": name, "purpose": purpose, "domain_id": "logic",
            "applicability": {"when": [], "unless": []}, "steps": steps, "verification": ["Check it."],
            "relations": []}


PROCEDURES = [
    procedure("aaaa0001", "Do not run an if-then rule backwards", "Avoid affirming the consequent in arguments.",
              ["Write the rule as if A then B.", "Check whether the argument goes from B to A."]),
    procedure("bbbb0002", "Set a return check date", "Test a quick buy before the return time ends.",
              ["Write the shop return date.", "Set a check two days before it."]),
    procedure("cccc0003", "Count trigger events", "Judge a fix by risky situations survived.",
              ["List the events that trigger the fault.", "Count how many passed since the fix."]),
    procedure("dddd0004", "Find the hidden bridge", "Find the unstated premise of an argument.",
              ["List the premises.", "Find the belief that links premises to the conclusion."]),
]


class ScoringTest(unittest.TestCase):
    def test_extract_last_answer_line_and_strip_markup(self):
        self.assertEqual(bench.extract("Answer: no\nmore\nAnswer: **(B)**."), "(B)")
        self.assertIsNone(bench.extract("I think it is B."))

    def test_correct_handles_letters_words_and_yes_no_synonyms(self):
        self.assertTrue(bench.correct("B", "(B)"))
        self.assertTrue(bench.correct("(b) Tuesday", "(B)"))
        self.assertFalse(bench.correct("(C)", "(B)"))
        self.assertTrue(bench.correct("invalid.", "invalid"))
        self.assertFalse(bench.correct("valid", "invalid"))
        self.assertTrue(bench.correct("False", "No"))
        self.assertTrue(bench.correct("Yes, because", "Yes"))
        self.assertFalse(bench.correct(None, "Yes"))

    def test_mcnemar_exact(self):
        self.assertEqual(bench.mcnemar(0, 0), 1.0)
        self.assertAlmostEqual(bench.mcnemar(10, 3), 0.0923, places=4)
        self.assertEqual(bench.mcnemar(5, 5), 1.0)


class SelectionTest(unittest.TestCase):
    def test_tfidf_prefers_matching_procedure_and_placebo_excludes_it(self):
        top, placebo, scores = bench.select(PROCEDURES, "Is the argument valid? If A then B. B. Therefore A.", 1)
        self.assertEqual(top[0]["id"], "cr-aaaa0001")
        self.assertNotIn(top[0], placebo)
        self.assertGreater(scores[0], 0)

    def test_oracle_choice_is_kept_and_placebo_avoids_it(self):
        chosen = [PROCEDURES[3], PROCEDURES[0]]
        top, placebo, _ = bench.select(PROCEDURES, "anything", 2, chosen)
        self.assertEqual(top, chosen)
        self.assertEqual(len(placebo), 2)
        self.assertFalse(set(p["id"] for p in placebo) & {"cr-dddd0004", "cr-aaaa0001"})

    def test_prompt_variants(self):
        self.assertTrue(bench.prompt("Q?", None).startswith("Q?\n\n"))
        self.assertIn("### Find the hidden bridge", bench.prompt("Q?", [PROCEDURES[3]]))


class RunTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="cke-bench-")
        self.addCleanup(shutil.rmtree, self.dir, True)
        tasks = os.path.join(self.dir, "tasks")
        os.makedirs(tasks)
        examples = [{"input": f"Is argument {i} valid? If A then B. B. So A.", "target": "invalid"} for i in range(5)]
        with open(os.path.join(tasks, "formal_fallacies.json"), "w") as fh:
            json.dump({"examples": examples}, fh)
        self.args = ["run", "--model", "m", "--tasks", tasks, "--n", "3", "--k", "1",
                     "--out", os.path.join(self.dir, "out"), "--db", "unused"]

    def test_run_resumes_and_reports_paired_results(self):
        calls = []

        def fake_chat(host, model, text, **kw):
            calls.append(text)
            # B (relevant procedure in the prompt) answers right, A and C answer wrong.
            right = "if-then rule backwards" in text
            return {"message": {"content": f"Reasoning.\nAnswer: {'invalid' if right else 'valid'}"}}

        with mock.patch.object(bench, "load_procedures", return_value=PROCEDURES), \
                mock.patch.object(bench, "chat", side_effect=fake_chat), \
                mock.patch("sys.stdout"):
            self.assertEqual(bench.main(self.args), 0)
            self.assertEqual(len(calls), 9)
            self.assertEqual(bench.main(self.args), 0)  # resume: nothing left to call
            self.assertEqual(len(calls), 9)
        with open(os.path.join(self.dir, "out", "summary.json")) as fh:
            overall = json.load(fh)["overall"]
        self.assertEqual(overall["accuracy"], {"A": 0.0, "B": 1.0, "C": 0.0})
        self.assertEqual(overall["B_vs_A"]["B_only"], 3)
        self.assertEqual(overall["B_vs_C"]["delta_pp"], 100.0)

    def test_network_errors_are_retried_until_the_host_returns(self):
        import urllib.error
        replies = [urllib.error.URLError("No route to host"), ConnectionResetError("reset"),
                   {"message": {"content": "Answer: valid"}}]

        def flaky(*a, **kw):
            reply = replies.pop(0)
            if isinstance(reply, Exception):
                raise reply
            return reply

        with mock.patch.object(bench, "chat", side_effect=flaky), \
                mock.patch.object(bench.time, "sleep") as sleep, mock.patch("sys.stderr"):
            reply = bench.chat_retrying("h", "m", "t", retry_for=600, timeout=1, num_ctx=1, think=False)
        self.assertEqual(reply["message"]["content"], "Answer: valid")
        self.assertEqual([c.args[0] for c in sleep.call_args_list], [5.0, 10.0])

    def test_client_errors_and_exhausted_retries_are_raised(self):
        import urllib.error
        bad_request = urllib.error.HTTPError("u", 404, "model not found", {}, None)
        with mock.patch.object(bench, "chat", side_effect=bad_request), mock.patch.object(bench.time, "sleep"):
            with self.assertRaises(urllib.error.HTTPError):
                bench.chat_retrying("h", "m", "t", retry_for=600, timeout=1, num_ctx=1, think=False)
        with mock.patch.object(bench, "chat", side_effect=TimeoutError("timed out")), \
                mock.patch.object(bench.time, "sleep"), mock.patch("sys.stderr"):
            with self.assertRaises(TimeoutError):
                bench.chat_retrying("h", "m", "t", retry_for=0, timeout=1, num_ctx=1, think=False)


if __name__ == "__main__":
    unittest.main()
