"""Domain rotation across sessions, domain revisits and recursive branch selection."""
import json
import unittest

from cke import balance
from tests import seed_library as pilot
from cke.crawler import configuration
from cke.schema import DOMAINS
from cke.server import Api
from tests.test_crawler import Teacher, procedure


class DistinctTeacher(Teacher):
    def complete(self, prompt, cancel):
        marker = "\n\nRelated knowledge:\n"
        if marker not in prompt:
            return super().complete(prompt, cancel)
        self.calls.append(("extract", prompt))
        topic = json.loads(prompt.split(marker)[1])["path"][-1]
        return json.dumps({"recipes": [procedure(f"{topic} case {len(self.calls)}")], "subdomains": []})


class DomainBalanceTest(unittest.TestCase):
    def setUp(self):
        self.teacher = DistinctTeacher()
        self.api = Api(crawler_factory=lambda _: self.teacher)
        self.addCleanup(self.api.storage.close)
        self.addCleanup(self.api.shutdown)
        self.store = self.api.cke.crawl_store
        self.config = configuration({"backend": "codex", "domains": [name for _, name in DOMAINS],
                                     "max_depth": 0, "max_calls": 4, "recipes_per_node": 1})
        # Reopening and catch-up order among the original seven roots (no empty eighth root).
        self.seven = configuration(dict(self.config, domains=[n for i, n in DOMAINS if i != "basic-reasoning"]))

    def test_each_available_domain_gets_one_turn_per_round_across_rollovers(self):
        crawler = self.api.cke.crawler
        key = None
        turns = []
        for _ in range(20):
            key = crawler.create(self.config, continuation=key)
            crawler.workers[key][0].join(5)
            session = self.store.session(key)
            self.assertEqual(session["state"], "budget_exhausted", session["error"])
            turns.extend(e["data"]["balance"] for e in session["log"] if e["type"] == "planned")
            if len(turns) >= 2 * len(DOMAINS):
                break
        self.assertGreaterEqual(len(turns), 14)
        size = len(DOMAINS)
        self.assertGreaterEqual(len(turns), 2 * size)
        for number in (1, 2):
            group = turns[(number - 1) * size:number * size]
            self.assertCountEqual([t["root_id"] for t in group], [root for root, _ in DOMAINS])
            self.assertEqual({t["round"] for t in group}, {number})

    def test_thin_done_domain_reopens_with_backoff_across_sessions(self):
        self.api.cke.repo.import_library(pilot.library())
        key = self.store.create(self.seven)
        self.store.transition(key, "running")

        def mark_root(domain, state):
            with self.store.storage.transaction() as db:
                db.execute("UPDATE cke_frontier SET state=? WHERE session_id=? AND domain_id=?",
                           (state, key, domain))

        def reopen():
            return self.store.reopen_domains(key, self.store.session(key))

        mark_root("cognitive-science", "done")
        mark_root("decision-theory", "covered")
        self.assertTrue(reopen())
        view = self.store.planning_view(key, self.seven)
        self.assertEqual(view["balance"], {"root_id": "cognitive-science", "round": 1, "saved": 0,
                                           "mode": "catch_up", "target": 1})
        self.assertEqual({t["root_id"] for t in view["pending_topics"]}, {"cognitive-science"})
        self.assertEqual(self.store.session(key)["counts"]["covered"], 1)
        mark_root("cognitive-science", "done")
        self.assertTrue(reopen())
        self.store.transition(key, "budget_exhausted")
        key = self.store.create(self.seven, continuation=key)
        self.store.transition(key, "running")
        mark_root("cognitive-science", "done")
        self.assertFalse(reopen())
        doc = dict(pilot.library()["recipes"][0], id="more-evidence", name="A different procedure")
        self.api.cke.repo.import_library({"schema_version": 1, "recipes": [doc]})
        self.assertTrue(reopen())

    def test_finished_populated_domain_stays_in_rotation_while_others_have_work(self):
        self.api.cke.repo.import_library(pilot.library())
        key = self.store.create(self.seven)
        self.store.transition(key, "running")
        with self.store.storage.transaction() as db:
            db.execute("UPDATE cke_frontier SET state='done' WHERE session_id=? AND root_id='logic'", (key,))
        self.assertTrue(self.store.reopen_domains(key, self.store.session(key)))
        session = self.store.session(key)
        self.assertEqual(session["counts"], {"queued": 7})
        self.assertEqual(self.store.planning_view(key, self.seven)["balance"]["root_id"], "cognitive-science")

    def test_visit_in_a_descendant_counts_at_each_fork(self):
        parents = {"r": None, "a": "r", "b": "r", "aa": "a", "ab": "a", "aaa": "aa", "bb": "b"}
        items = {topic: {"domain_id": topic, "root_id": "r"} for topic in parents}
        def offered(names, visits, docs=()):
            _, choices = balance.choose_scope([items[n] for n in names], items.values(), docs, {}, visits, parents)
            return [i["domain_id"] for i in choices]
        self.assertEqual(offered(["ab", "bb"], {"aaa": 18, "b": 6}), ["bb"])
        self.assertEqual(offered(["aaa", "ab"], {"aaa": 18, "a": 25}), ["ab"])
        self.assertEqual(offered(["ab", "bb"], {}, [{"domain_id": "r", "subdomain_id": "aaa"}]), ["bb"])

    def test_extra_turns_close_deficit_then_rotate_across_session_limits(self):
        config = dict(self.config, domains=["Cognitive Science", "Formal and Informal Logic", "Heuristics"])
        source = pilot.library()["recipes"][0]
        docs = [dict(source, domain_id=root, id=f"{root}-{i}") for root, count in [("logic", 2), ("heuristics", 4)]
                for i in range(count)]
        self.api.cke.repo.import_library({"schema_version": 1, "recipes": docs})
        worker = self.api.cke.crawler
        key, turns = None, []
        for _ in range(16):
            key = worker.create(config, continuation=key)
            worker.workers[key][0].join(5)
            session = self.store.session(key)
            self.assertEqual(session["state"], "budget_exhausted", session["error"])
            turns.extend(e["data"]["balance"] for e in session["log"] if e["type"] == "planned")
            if len(turns) >= 9:
                break
        self.assertEqual([t["mode"] for t in turns[:9]], ["catch_up"] * 6 + ["rotation"] * 3)
        self.assertCountEqual([t["root_id"] for t in turns[:6]], ["cognitive-science"] * 4 + ["logic"] * 2)
        self.assertCountEqual([t["root_id"] for t in turns[6:9]], ["cognitive-science", "logic", "heuristics"])
        self.assertTrue(all(t["saved"] == t["target"] == 4 for t in turns[6:9]))

    def test_stalled_catch_up_yields_and_batched_saves_do_not_move_target(self):
        topics = [{"root_id": r, "domain_id": r} for r in ("low", "full")]
        def choose(low, full, history):
            docs = [{"domain_id": r} for r, count in (("low", low), ("full", full)) for _ in range(count)]
            turn, _ = balance.choose_scope(topics, topics, docs, history, {}, {})
            return turn
        initial = choose(2, 4, {"full": {"root_id": "full", "round": 5, "saved": 4, "sequence": 12}})
        self.assertEqual((initial["mode"], initial["target"], initial["round"]), ("catch_up", 4, 6))
        history = {"low": dict(initial, sequence=13)}
        self.assertEqual(choose(2, 4, history)["mode"], "rotation")
        self.assertEqual(choose(3, 4, history)["mode"], "catch_up")
        self.assertEqual(choose(5, 4, history)["mode"], "rotation")
