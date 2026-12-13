"""Atomic crawler checkpoints on the existing knowledge store."""
from __future__ import annotations

import json
import uuid
from collections import Counter

from . import balance, models, procedure_review
from .crawler import depth_limit, normalize, prompt_limit, topic_id, extract_prompt
from .schema import SEED_TOPICS


class CrawlStore:
    def __init__(self, repository):
        self.library = repository
        self.storage = repository.storage

    def event(self, db, key, kind, data):
        seq = db.execute("SELECT COALESCE(MAX(seq),0)+1 FROM cke_session_events WHERE session_id=?", (key,)).fetchone()[0]
        db.execute("INSERT INTO cke_session_events VALUES (?,?,?,?,?)", (key, seq, kind, models.dumps(data), self.storage.clock()))

    def auto_state(self):
        rows = self.storage.query("SELECT value FROM cke_settings WHERE key='crawler_autorun'")
        return json.loads(rows[0][0]) if rows else {"mode": "running", "current": None, "reason": None}

    def last_completed_operation(self):
        return self.storage.query("SELECT COALESCE(MAX(rowid),0) FROM cke_crawl_operations WHERE status='completed'")[0][0]

    def save_auto_state(self, state, *, log_retry=False):
        with self.storage.transaction() as db:
            db.execute("INSERT OR REPLACE INTO cke_settings VALUES ('crawler_autorun',?)", (models.dumps(state),))
            if log_retry and state["current"]:
                self.event(db, state["current"], "retry_scheduled", {
                    "attempt": state["retry_attempt"], "retry_at": state["retry_at"], "reason": state["reason"]})

    def create(self, config, continuation=None, automatic=False):
        key, now = uuid.uuid4().hex, self.storage.clock()
        with self.storage.transaction() as db:
            db.execute("INSERT INTO cke_sessions(id,config,state,created_at,updated_at) VALUES (?,?,'queued',?,?)",
                       (key, models.dumps(config), now, now))
            previous = self.session(continuation) if continuation else None
            # A continuation may add starting domains; it keeps the pending work of the old ones.
            carry = previous and (previous["procedure_review"] or previous["topic_review"] or any(t["state"] == "queued" for t in previous["frontier"])) and (
                previous["config"]["max_depth"] == config["max_depth"]
                and {normalize(d) for d in previous["config"]["domains"]} <= {normalize(d) for d in config["domains"]})
            if carry:
                ids = {t["id"]: uuid.uuid4().hex for t in previous["frontier"]}
                for item in previous["frontier"]:
                    db.execute("INSERT INTO cke_frontier(id,session_id,domain_id,root_id,parent_id,name,focus,depth,state) VALUES (?,?,?,?,?,?,?,?,?)",
                               (ids[item["id"]], key, item["domain_id"], item["root_id"], ids.get(item["parent_id"]),
                                item["name"], item["focus"], item["depth"], item["state"]))
                plan = dict(previous["plan"], topic_id=ids[previous["plan"]["topic_id"]]) if previous["plan"] else None
                db.execute("UPDATE cke_sessions SET plan=?,catalog_offset=?,catalog_hash=? WHERE id=?",
                           (models.dumps(plan) if plan else None, previous["catalog_offset"], previous["catalog_hash"], key))
                for phase in ("procedure_review", "topic_review"):
                    if previous[phase]:
                        review = dict(previous[phase], item_id=ids[previous[phase]["item_id"]])
                        if review.get("following"):
                            review["following"] = [dict(j, item_id=ids[j["item_id"]]) for j in review["following"]]
                        db.execute("INSERT OR REPLACE INTO cke_settings VALUES (?,?)", (phase + ":" + key, models.dumps(review)))
                self.event(db, key, "continued", {"previous_session": continuation, "pending_topics": previous["counts"].get("queued", 0)})
            roots = {normalize(r["name"]): r["id"] for r in db.execute("SELECT id,name FROM cke_domains WHERE parent_id IS NULL")}
            carried = {normalize(d) for d in previous["config"]["domains"]} if carry else set()
            for name in config["domains"]:
                if normalize(name) in carried:
                    continue
                domain_id = roots.get(normalize(name)) or topic_id(name)
                db.execute("INSERT OR IGNORE INTO cke_domains(id,parent_id,name) VALUES (?,NULL,?)", (domain_id, name))
                db.execute("INSERT INTO cke_frontier(id,session_id,domain_id,root_id,parent_id,name,focus,depth) VALUES (?,?,?,?,NULL,?,?,0)",
                           (uuid.uuid4().hex, key, domain_id, domain_id, name, "Find missing transferable cognitive procedures in " + name))
                self._seed_topics(db, key, domain_id, config)
            self.event(db, key, "queued", {"domains": config["domains"]})
            if automatic:
                state = dict(self.auto_state(), mode="running", current=key, reason=None)
                state.pop("retry_at", None)
                db.execute("INSERT OR REPLACE INTO cke_settings VALUES ('crawler_autorun',?)",
                           (models.dumps(state),))
        return key

    def item(self, key):
        rows = self.storage.query("SELECT * FROM cke_frontier WHERE id=?", (key,))
        if not rows:
            raise KeyError(key)
        return dict(rows[0])

    def session(self, key):
        rows = self.storage.query("SELECT * FROM cke_sessions WHERE id=?", (key,))
        if not rows:
            raise KeyError(key)
        value = dict(rows[0])
        value["archived"] = bool(self.storage.query("SELECT 1 FROM cke_settings WHERE key=?", ("session_archive:" + key,)))
        value["config"] = json.loads(value["config"])
        value["plan"] = json.loads(value["plan"]) if value["plan"] else None
        for phase in ("procedure_review", "topic_review"):
            review = self.storage.query("SELECT value FROM cke_settings WHERE key=?", (phase + ":" + key,))
            value[phase] = json.loads(review[0][0]) if review else None
        value["frontier"] = [dict(r) for r in self.storage.query("SELECT * FROM cke_frontier WHERE session_id=? ORDER BY depth,rowid", (key,))]
        value["counts"] = dict(Counter(item["state"] for item in value["frontier"]))
        value["operations"] = [dict(r, result=json.loads(r["result"]) if r["result"] else None) for r in self.storage.query(
            "SELECT id,item_id,phase,status,error,result,duration_s,created_at,ended_at FROM cke_crawl_operations WHERE session_id=? ORDER BY rowid DESC LIMIT 100", (key,))]
        value["log"] = [dict(seq=r["seq"], type=r["type"], ts=r["created_at"], data=json.loads(r["data"]))
                        for r in reversed(self.storage.query(
                            "SELECT seq,type,data,created_at FROM cke_session_events WHERE session_id=? ORDER BY seq DESC LIMIT 500", (key,)))]
        return value

    def sessions(self):
        return [dict(row, config=json.loads(row["config"])) for row in self.storage.query(
            "SELECT id,config,state,calls,recipes_count,elapsed_s,error,stop_reason,created_at,updated_at FROM cke_sessions s "
            "WHERE NOT EXISTS (SELECT 1 FROM cke_settings a WHERE a.key='session_archive:'||s.id) ORDER BY s.rowid DESC LIMIT 100")]

    def set_archived(self, key, archived):
        with self.storage.transaction() as db:
            row = db.execute("SELECT state FROM cke_sessions WHERE id=?", (key,)).fetchone()
            if row is None:
                raise KeyError(key)
            if archived and row[0] in ("queued", "running", "pausing", "stopping"):
                raise models.Conflict("stop or pause the crawl before deleting it from history")
            if archived:
                db.execute("INSERT OR REPLACE INTO cke_settings(key,value) VALUES (?,?)", ("session_archive:" + key, self.storage.clock()))
            else:
                db.execute("DELETE FROM cke_settings WHERE key=?", ("session_archive:" + key,))
            self.event(db, key, "archived" if archived else "restored", {"archived": archived})

    def configuration(self):
        rows = self.storage.query("SELECT value FROM cke_settings WHERE key='crawler_configuration'")
        if rows:
            config = json.loads(rows[0][0])
        else:
            # Preserve the model the user already chose before configuration saving existed.
            latest = self.storage.query("SELECT config FROM cke_sessions ORDER BY rowid DESC LIMIT 1")
            config = json.loads(latest[0][0]) if latest else None
        rows = self.storage.query("SELECT value FROM cke_settings WHERE key='crawler_model_preferences'")
        preferences = json.loads(rows[0][0]) if rows else {}
        if config and config["backend"] not in preferences:
            preferences[config["backend"]] = config["model"]
        return config, preferences

    def save_configuration(self, config, preferences):
        with self.storage.transaction() as db:
            rows = db.execute("SELECT value FROM cke_settings WHERE key='crawler_model_preferences'").fetchone()
            merged = json.loads(rows[0]) if rows else {}
            merged.update(preferences)
            merged[config["backend"]] = config["model"]
            db.execute("INSERT OR REPLACE INTO cke_settings VALUES ('crawler_configuration',?)", (models.dumps(config),))
            db.execute("INSERT OR REPLACE INTO cke_settings VALUES ('crawler_model_preferences',?)", (models.dumps(merged),))
        return merged

    def operation(self, key, operation_id):
        rows = self.storage.query("SELECT * FROM cke_crawl_operations WHERE session_id=? AND id=?", (key, operation_id))
        if not rows:
            raise KeyError(operation_id)
        value = dict(rows[0])
        value["result"] = json.loads(value["result"]) if value["result"] else None
        return value

    def topic_catalogue(self):
        domains = {row["id"]: dict(row) for row in self.storage.query("SELECT * FROM cke_domains ORDER BY id")}
        focuses = {row["domain_id"]: row["focus"] for row in self.storage.query("SELECT domain_id,focus FROM cke_frontier ORDER BY rowid")}
        metadata = {row["key"][len("topic_meta:"):]: json.loads(row["value"]) for row in self.storage.query(
            "SELECT key,value FROM cke_settings WHERE key LIKE 'topic_meta:%'")}
        out = []
        for key, domain in domains.items():
            path, parent = [], domain["parent_id"]
            while parent in domains:
                path.append(domains[parent]["name"])
                parent = domains[parent]["parent_id"]
            meta = metadata.get(key, {})
            out.append(dict(domain, path=list(reversed(path)), focus=meta.get("focus", focuses.get(key, "")), aliases=meta.get("aliases", [])[-8:]))
        return out

    def reopen_domains(self, key, session):
        """Offer another investigation when a domain runs out of queued topics."""
        roots = [i for i in session["frontier"] if i["parent_id"] is None and i["name"] in session["config"]["domains"]]
        queued = {i["root_id"] for i in session["frontier"] if i["state"] == "queued"}
        reviewing = set()
        if session["topic_review"]:
            job = session["topic_review"]
            waiting = {j["item_id"] for j in [job, *job.get("following", [])]}
            reviewing = {i["root_id"] for i in session["frontier"] if i["id"] in waiting}
        busy_roots = queued | reviewing
        exhausted = [r for r in roots if r["state"] == "done" and r["root_id"] not in busy_roots]
        if len(roots) < 2 or not exhausted:
            return False
        with self.storage.transaction() as db:
            if self.state(key) != "running":
                return False
            counts = Counter(d["domain_id"] for d in self.library.active_documents())
            leader = max(counts[r["root_id"]] for r in roots)
            total = sum(counts[r["root_id"]] for r in roots)
            batch = session["config"]["recipes_per_node"]
            reopened = False
            for root in exhausted:
                domain = root["root_id"]
                count = counts[domain]
                thin = count == 0 or leader - count >= batch
                # Never spend an unbounded series of turns on an unchanged empty branch.
                # A batch of new knowledge elsewhere can later warrant another review.
                setting = "domain_revisit:" + domain
                row = db.execute("SELECT value FROM cke_settings WHERE key=?", (setting,)).fetchone()
                old = json.loads(row[0]) if row else {}
                attempts = old.get("attempts", 0) if old.get("saved") == count else 0
                limit = 2 if thin else 1
                if attempts >= limit:
                    if not thin or total < old.get("total", total) + batch:
                        continue
                    attempts = 0
                db.execute("UPDATE cke_frontier SET state='queued' WHERE id=? AND state='done'", (root["id"],))
                db.execute("INSERT OR REPLACE INTO cke_settings VALUES (?,?)",
                           (setting, models.dumps({"saved": count, "attempts": attempts + 1, "total": total})))
                self.event(db, key, "domain_reopened", {"topic": root["name"], "saved": count, "leading_count": leader,
                                                          "reason": "Looking for a different gap in an underfilled domain." if thin else "Looking for a new gap after exploring this domain's queued topics."})
                reopened = True
            return reopened

    def recent_domain_feedback(self, root, *, previous_gap=False):
        rows = self.storage.query(
            "SELECT json_extract(e.data,'$.name') AS name,json_extract(e.data,'$.action') AS outcome,"
            "json_extract(e.data,'$.reason') AS reason FROM cke_session_events e "
            "JOIN cke_crawl_operations o ON o.id=json_extract(e.data,'$.operation_id') "
            "JOIN cke_frontier f ON f.id=o.item_id WHERE e.type='procedure_reviewed' AND f.root_id=? "
            "AND json_extract(e.data,'$.action') IN ('rejected','duplicate') ORDER BY e.rowid DESC LIMIT 3", (root,))
        feedback = [{"name": r["name"], "outcome": r["outcome"], "reason": (r["reason"] or "")[:220]} for r in rows]
        if previous_gap:
            last = self.storage.query(
                "SELECT json_extract(e.data,'$.decision.gap') FROM cke_session_events e "
                "JOIN cke_frontier f ON f.id=json_extract(e.data,'$.decision.topic_id') "
                "WHERE e.type='planned' AND f.root_id=? ORDER BY e.rowid DESC LIMIT 1", (root,))
            if last and last[0][0]:
                feedback.append({"last_selected_gap": last[0][0][:240]})
        return feedback

    def planning_view(self, key, config):
        session = self.session(key)
        pending = [item for item in session["frontier"] if item["state"] == "queued"]
        docs = self.library.active_documents()
        pending_total = len(pending)
        # SQLite takes the balance from the row that supplied the maximum rowid.
        history = {root: dict(json.loads(turn), sequence=seq) for root, turn, seq in self.storage.query(
            "SELECT json_extract(data,'$.balance.root_id'),json_extract(data,'$.balance'),MAX(rowid) "
            "FROM cke_session_events WHERE type='planned' AND json_extract(data,'$.balance.round') IS NOT NULL GROUP BY 1")}
        last_extractions = dict(self.storage.query(
            "SELECT f.domain_id,MAX(o.rowid) FROM cke_crawl_operations o JOIN cke_frontier f ON f.id=o.item_id "
            "WHERE o.phase='extract' AND o.status='completed' GROUP BY f.domain_id"))
        catalogue = self.topic_catalogue()
        parents = {t["id"]: t["parent_id"] for t in catalogue}
        turn, pending = balance.choose_scope(pending, session["frontier"], docs, history, last_extractions, parents)
        topic_keys = {i["id"]: i["domain_id"] for i in pending}
        root_counts = Counter(doc["domain_id"] for doc in docs)
        roots = [{"id": item["domain_id"], "name": item["name"][:60], "procedures": root_counts[item["domain_id"]]}
                 for item in session["frontier"] if item["parent_id"] is None]
        view = {"starting_domains": roots, "pending_topics": [], "pending_total": pending_total, "balance": turn,
                "existing_topics": [], "existing_topics_total": 0,
                "procedure_index": [], "catalog_total": len(docs), "catalog_offset": session["catalog_offset"],
                "next_catalog_offset": None, "depth_limit": config["max_depth"],
                "catalog_hash": "0" * 64,
                "scope_note": "This is a bounded index page, not the full text of the library. Only choose a supplied pending topic."}
        budget = prompt_limit(config) - 2600
        for item in pending[:40]:
            entry = {"id": item["id"], "name": item["name"], "root_id": item["root_id"],
                     "focus": item["focus"][:180], "depth": item["depth"]}
            view["pending_topics"].append(entry)
            if len(models.dumps(view).encode()) > max(budget // 2, budget - 2400):
                view["pending_topics"].pop()
                break
        if not view["pending_topics"]:
            raise ValueError("context is too small to review a pending topic; increase the context or reduce starting domains")
        # A stop on page N applies only to this exact topic scope and catalogue.
        # Canonical topic ids survive a rollover, unlike per-session frontier ids.
        catalog_hash = models.digest([[topic_keys[i["id"]] for i in view["pending_topics"]],
                                      [(d["id"], d["revision"]) for d in docs]])
        view["catalog_hash"] = catalog_hash
        view["recent_feedback"] = []
        for feedback in self.recent_domain_feedback(turn["root_id"], previous_gap=True):
            view["recent_feedback"].append(feedback)
            if len(models.dumps(view).encode()) > budget - 1800:
                view["recent_feedback"].pop()
                break
        view["existing_topics_total"] = len(catalogue)
        root_name = next(i["name"] for i in session["frontier"] if i["domain_id"] == turn["root_id"])
        catalogue.sort(key=lambda t: (t["id"] != turn["root_id"] and root_name not in t["path"], t["id"]))
        for topic in catalogue:
            view["existing_topics"].append(dict(topic, focus=topic["focus"][:200]))
            if len(models.dumps(view).encode()) > budget - 2400:
                view["existing_topics"].pop()
                break
        view["omitted_topics"] = len(catalogue) - len(view["existing_topics"])
        offset = min(session["catalog_offset"], len(docs)) if session["catalog_hash"] == catalog_hash else 0
        view["catalog_offset"] = offset
        index = sorted(docs, key=lambda d: d["domain_id"] != turn["root_id"])
        for document in index[offset:]:
            entry = {"id": document["id"], "revision": document["revision"], "domain_id": document["domain_id"],
                     "name": document["name"][:100], "purpose": document["purpose"][:180],
                     "when": "; ".join(document["applicability"]["when"])[:160]}
            view["procedure_index"].append(entry)
            if len(models.dumps(view).encode()) > budget:
                view["procedure_index"].pop()
                break
        count = len(view["procedure_index"])
        if docs[offset:] and count == 0:
            raise ValueError("context is too small for a catalogue entry; increase the configured context")
        if offset + count < len(docs):
            view["next_catalog_offset"] = offset + count
        return view

    def path(self, item):
        names = [item["name"]]
        parent = item["parent_id"]
        while parent:
            value = self.item(parent)
            names.append(value["name"])
            parent = value["parent_id"]
        return list(reversed(names))

    def extraction_view(self, item, config, plan):
        documents = self.library.active_documents()
        related = [d for d in documents if d["domain_id"] == item["root_id"]]
        # Favor procedures sharing words with the selected topic before less related ones.
        terms = set(normalize(item["name"] + " " + item["focus"]).split())
        related.sort(key=lambda d: -len(terms & set(normalize(d["name"] + " " + d["purpose"]).split())))
        value = {"topic_id": item["id"], "root_id": item["root_id"], "path": self.path(item), "depth": item["depth"],
                 "existing_topics": [], "existing_topics_total": 0, "omitted_topics": 0,
                 "depth_limit": depth_limit(config, item["root_id"]), "existing_procedures": [], "related_total": len(related),
                 "omitted_related": len(related), "scope_note": "Avoid duplicates within supplied knowledge; novelty outside it is unconfirmed."}
        value["previous_error"] = (self.last_error(item["session_id"]) or "")[:500]
        extract_prompt(config, plan, value)  # The instructions and gap must fit even without procedures.
        value["recent_feedback"] = []
        for feedback in self.recent_domain_feedback(item["root_id"]):
            value["recent_feedback"].append(feedback)
            try:
                extract_prompt(config, plan, value)
            except ValueError:
                value["recent_feedback"].pop()
                break
        catalogue = self.topic_catalogue()
        path = value["path"]
        catalogue.sort(key=lambda t: (t["parent_id"] != item["domain_id"], not (t["name"] in path or path[0] in t["path"]), t["id"]))
        value["existing_topics_total"] = len(catalogue)
        value["omitted_topics"] = len(catalogue)
        for topic in catalogue:
            value["existing_topics"].append(dict(topic, focus=topic["focus"][:200]))
            try:
                fits = len(extract_prompt(config, plan, value).encode()) <= prompt_limit(config) * .65
            except ValueError:
                fits = False
            if not fits:
                value["existing_topics"].pop()
                break
        value["omitted_topics"] -= len(value["existing_topics"])
        for doc in related:
            compact = {k: doc[k] for k in ("id", "name", "purpose", "applicability", "steps", "verification", "limitations")}
            if doc.get("example"):
                compact["example"] = doc["example"]
            value["existing_procedures"].append(compact)
            try:
                extract_prompt(config, plan, value)
            except ValueError:
                value["existing_procedures"].pop()
        value["omitted_related"] = len(related) - len(value["existing_procedures"])
        return value

    def last_error(self, key):
        rows = self.storage.query("SELECT error FROM cke_crawl_operations WHERE session_id=? ORDER BY rowid DESC LIMIT 1", (key,))
        return rows[0][0] if rows else None

    def review_view(self, key, config):
        from .topics import catalogue_page
        job = self.session(key)["topic_review"]
        item = self.item(job["item_id"])
        candidate = dict(job["candidates"][0], parent_id=item["domain_id"], path=self.path(item))
        catalogue = self.topic_catalogue()
        fingerprint = models.digest(catalogue)
        continuing = job["catalog_hash"] == fingerprint and "best_parent" in job
        offset = job["offset"] if continuing else 0
        best = job.get("best_parent") if continuing else None
        scope = catalogue_page(config, catalogue, candidate, offset, fingerprint, best)
        scope["source_operation"] = job["source_operation"]
        return scope

    def _seed_topics(self, db, key, root_id, config):
        """Queue the fixed starting topics of a root, reusing their canonical ids."""
        if depth_limit(config, root_id) < 1:
            return
        for name, focus in SEED_TOPICS.get(root_id, ()):
            canonical = topic_id(name, root_id)
            db.execute("INSERT OR IGNORE INTO cke_domains(id,parent_id,name) VALUES (?,?,?)", (canonical, root_id, name))
            db.execute("INSERT OR IGNORE INTO cke_settings VALUES (?,?)",
                       ("topic_meta:" + canonical, models.dumps({"focus": focus, "aliases": []})))
            self._queue_canonical_topic(db, key, canonical, config)

    def _queue_canonical_topic(self, db, key, domain_id, config):
        """Reuse the canonical ancestry; never move a shared topic to a new parent."""
        chain, current = [], domain_id
        while current:
            row = db.execute("SELECT * FROM cke_domains WHERE id=?", (current,)).fetchone()
            chain.append(dict(row))
            current = row["parent_id"]
        chain.reverse()
        if len(chain) - 1 > depth_limit(config, chain[0]["id"]):
            return
        parent = None
        for depth, domain in enumerate(chain):
            existing = db.execute("SELECT id FROM cke_frontier WHERE session_id=? AND domain_id=?", (key, domain["id"])).fetchone()
            if existing:
                parent = existing["id"]
                continue
            explored = db.execute("SELECT MAX(state='done'),MAX(state='covered') FROM cke_frontier WHERE domain_id=?", (domain["id"],)).fetchone()
            state = "done" if explored[0] else "covered" if explored[1] else "queued" if domain["id"] == domain_id else "linked"
            meta = db.execute("SELECT value FROM cke_settings WHERE key=?", ("topic_meta:" + domain["id"],)).fetchone()
            focus = json.loads(meta[0])["focus"] if meta else "Find missing transferable cognitive procedures in " + domain["name"]
            new_id = uuid.uuid4().hex
            db.execute("INSERT INTO cke_frontier(id,session_id,domain_id,root_id,parent_id,name,focus,depth,state) VALUES (?,?,?,?,?,?,?,?,?)",
                       (new_id, key, domain["id"], chain[0]["id"], parent, domain["name"], focus, depth, state))
            parent = new_id

    def finish_topic_review(self, key, operation, decision, response, duration, scope, config):
        with self.storage.transaction() as db:
            if db.execute("SELECT state FROM cke_sessions WHERE id=?", (key,)).fetchone()[0] != "running":
                self._finish_operation(db, operation, response, duration, {}, "cancelled")
                return
            job = self.session(key)["topic_review"]
            if models.digest(self.topic_catalogue()) != scope["catalog_hash"]:
                # Imported knowledge changed while the model was reviewing: recheck all pages.
                job.update(offset=0, catalog_hash=None)
                self._finish_operation(db, operation, response, duration, {"decision": decision, "review_scope": scope, "stale": True})
            elif decision["decision"] == "distinct" and scope["next_catalog_offset"] is not None:
                job.update(offset=scope["next_catalog_offset"], catalog_hash=scope["catalog_hash"],
                           best_parent=decision["placement"]["parent_id"])
                self._finish_operation(db, operation, response, duration, {"decision": decision, "review_scope": scope})
                self.event(db, key, "topic_review_page", {"operation_id": operation, "topic": job["candidates"][0]["name"], "reason": decision["reason"]})
            elif decision["decision"] == "distinct" and decision["placement"]["parent_id"] is None:
                candidate = job["candidates"].pop(0)
                result = {"operation_id": operation, "topic": candidate["name"], "candidate": candidate,
                          "discovered_under": scope["proposed_topic"]["parent_id"], **decision["placement"]}
                pending_key = "unplaced:" + topic_id(candidate["name"], result["discovered_under"])
                db.execute("INSERT OR REPLACE INTO cke_settings VALUES (?,?)", (pending_key, models.dumps(result)))
                self._finish_operation(db, operation, response, duration, dict(result, review_scope=scope))
                self.event(db, key, "topic_deferred", result)
                job.update(offset=0, catalog_hash=None, best_parent=None)
            else:
                candidate = job["candidates"][0]
                source = scope["proposed_topic"]["parent_id"]
                placement = decision.get("placement")
                parent_id = placement["parent_id"] if placement else source
                canonical = decision["topic_id"] or topic_id(candidate["name"], parent_id)
                db.execute("DELETE FROM cke_settings WHERE key=?", ("unplaced:" + topic_id(candidate["name"], source),))
                existing = db.execute("SELECT name FROM cke_domains WHERE id=?", (canonical,)).fetchone()
                reused = existing is not None
                if not existing:
                    db.execute("INSERT INTO cke_domains(id,parent_id,name) VALUES (?,?,?)", (canonical, parent_id, candidate["name"]))
                row = db.execute("SELECT value FROM cke_settings WHERE key=?", ("topic_meta:" + canonical,)).fetchone()
                meta = json.loads(row[0]) if row else {"focus": next((t["focus"] for t in scope["existing_topics"] if t["id"] == canonical), candidate["focus"]), "aliases": []}
                alias = dict(candidate)
                if reused and alias not in meta["aliases"]:
                    meta["aliases"].append(alias)
                db.execute("INSERT OR REPLACE INTO cke_settings VALUES (?,?)", ("topic_meta:" + canonical, models.dumps(meta)))
                self._queue_canonical_topic(db, key, canonical, config)
                result = {"operation_id": operation, "topic": candidate["name"], "canonical_id": canonical,
                          "canonical_name": existing["name"] if existing else candidate["name"],
                          "action": "reused" if reused else "created", "reason": decision["reason"], "review_scope": scope}
                if placement:
                    result.update(discovered_under=source, placement=placement)
                self._finish_operation(db, operation, response, duration, result)
                self.event(db, key, "topic_reviewed", {k: v for k, v in result.items() if k != "review_scope"})
                job.update(candidates=job["candidates"][1:], offset=0, catalog_hash=None, best_parent=None)
            if not job["candidates"] and job.get("following"):
                head, *remaining = job["following"]
                job = dict(head, following=remaining)
            if job["candidates"]:
                db.execute("INSERT OR REPLACE INTO cke_settings VALUES (?,?)", ("topic_review:" + key, models.dumps(job)))
            else:
                db.execute("DELETE FROM cke_settings WHERE key=?", ("topic_review:" + key,))

    def begin_call(self, key, phase, item, prompt, scope):
        operation = uuid.uuid4().hex
        with self.storage.transaction() as db:
            session = db.execute("SELECT state,calls,config FROM cke_sessions WHERE id=?", (key,)).fetchone()
            if session["state"] != "running" or session["calls"] >= json.loads(session["config"])["max_calls"]:
                return None
            db.execute("UPDATE cke_sessions SET calls=calls+1,updated_at=?,revision=revision+1 WHERE id=?", (self.storage.clock(), key))
            db.execute("INSERT INTO cke_crawl_operations(id,session_id,item_id,phase,status,prompt,result,created_at) VALUES (?,?,?,?,'running',?,?,?)",
                       (operation, key, item["id"] if item else None, phase, prompt,
                        models.dumps({"review_scope": scope}), self.storage.clock()))
            self.event(db, key, "call", {"operation_id": operation, "phase": phase, "topic": item["name"] if item else None,
                                         "format_repair": bool(scope.get("format_repair"))})
        return operation

    def note_repair(self, key, operation, error):
        with self.storage.transaction() as db:
            self.event(db, key, "format_error", {"operation_id": operation, "error": error,
                                                 "reason": "Retrying once to repair the model response format."})

    def _finish_operation(self, db, operation, response, duration, result, status="completed"):
        db.execute("UPDATE cke_crawl_operations SET status=?,response=?,result=?,duration_s=?,ended_at=? WHERE id=?",
                   (status, response, models.dumps(result), duration, self.storage.clock(), operation))

    def finish_plan(self, key, operation, plan, response, duration, scope):
        with self.storage.transaction() as db:
            state = db.execute("SELECT state FROM cke_sessions WHERE id=?", (key,)).fetchone()[0]
            if state != "running":
                self._finish_operation(db, operation, response, duration, {}, "cancelled")
                return
            if plan["stop"]:
                db.execute("UPDATE cke_sessions SET catalog_hash=? WHERE id=?", (scope["catalog_hash"], key))
                if scope["next_catalog_offset"] is not None:
                    db.execute("UPDATE cke_sessions SET catalog_offset=? WHERE id=?", (scope["next_catalog_offset"], key))
                else:
                    for item in scope["pending_topics"]:
                        db.execute("UPDATE cke_frontier SET state='covered' WHERE id=? AND state='queued'", (item["id"],))
                    db.execute("UPDATE cke_sessions SET catalog_offset=0 WHERE id=?", (key,))
            else:
                # The selected gap survives a pause or restart between planning and extraction.
                db.execute("UPDATE cke_sessions SET plan=?,catalog_offset=0 WHERE id=?", (models.dumps(plan), key))
            result = {"decision": plan, "review_scope": scope}
            self._finish_operation(db, operation, response, duration, result)
            event = {"operation_id": operation, "decision": plan, "catalog_offset": scope["catalog_offset"],
                     "index_count": len(scope["procedure_index"]), "catalog_total": scope["catalog_total"]}
            if not plan["stop"] or scope["next_catalog_offset"] is None:
                event["balance"] = scope["balance"]
            self.event(db, key, "planned", event)

    @staticmethod
    def signature(document):
        def folded(value):
            if isinstance(value, str):
                return normalize(value)
            if isinstance(value, list):
                return [folded(v) for v in value]
            if isinstance(value, dict):
                return {k: folded(v) for k, v in value.items()}
            return value
        return models.digest(folded({k: document.get(k) for k in ("purpose", "applicability", "steps", "verification", "limitations", "example")}))

    def finish_plan_example(self, key, operation, example, response, duration):
        with self.storage.transaction() as db:
            row = db.execute("SELECT state,plan FROM cke_sessions WHERE id=?", (key,)).fetchone()
            if row["state"] != "running":
                self._finish_operation(db, operation, response, duration, {}, "cancelled")
                return
            plan = dict(json.loads(row["plan"]), example=example)
            db.execute("UPDATE cke_sessions SET plan=? WHERE id=?", (models.dumps(plan), key))
            self._finish_operation(db, operation, response, duration, {"example": example})
            self.event(db, key, "gap_example", {"operation_id": operation, "example": example})

    def finish_call(self, key, operation, item, parsed, response, duration, config):
        with self.storage.transaction() as db:
            session = db.execute("SELECT state,plan FROM cke_sessions WHERE id=?", (key,)).fetchone()
            if session["state"] != "running":
                self._finish_operation(db, operation, response, duration, {}, "cancelled")
                return
            # Validate every procedure before committing any children or recipes.
            documents = []
            for value in parsed["recipes"]:
                document = dict(value, schema_version=1, id="cr-" + uuid.uuid4().hex[:24], revision=1, language="en",
                                domain_id=item["root_id"], subdomain_id=item["domain_id"] if item["depth"] else None,
                                relations=[], provenance=[{"kind": "teacher_extraction", "session_id": key, "operation_id": operation,
                                                           "backend": config["backend"], "model": config["model"]}],
                                change={"previous_revision": None, "reason": "Extracted for " + item["name"]}, tier="free")
                documents.append(models.recipe(document))
            if documents:
                job = {"item_id": item["id"], "documents": documents, "plan": json.loads(session["plan"])}
                db.execute("INSERT INTO cke_settings VALUES (?,?)", ("procedure_review:" + key, models.dumps(job)))
            candidates = parsed["subdomains"] if item["depth"] < depth_limit(config, item["root_id"]) else []
            if candidates:
                job = {"item_id": item["id"], "source_operation": operation, "candidates": candidates, "offset": 0, "catalog_hash": None}
                pending = db.execute("SELECT value FROM cke_settings WHERE key=?", ("topic_review:" + key,)).fetchone()
                if pending:
                    head = json.loads(pending[0])
                    head.setdefault("following", []).append(job)
                    job = head
                db.execute("INSERT OR REPLACE INTO cke_settings VALUES (?,?)", ("topic_review:" + key, models.dumps(job)))
            db.execute("UPDATE cke_frontier SET state='done' WHERE id=?", (item["id"],))
            db.execute("UPDATE cke_sessions SET plan=NULL,catalog_offset=0,updated_at=?,revision=revision+1 WHERE id=?",
                       (self.storage.clock(), key))
            previous = db.execute("SELECT result FROM cke_crawl_operations WHERE id=?", (operation,)).fetchone()
            result = {"topic": item["name"], "proposals": [d["name"] for d in documents],
                      "proposed_topics": [c["name"] for c in candidates]}
            self._finish_operation(db, operation, response, duration, dict(result, proposal_ids=[d["id"] for d in documents],
                                                                    review_scope=json.loads(previous[0])["review_scope"]))
            self.event(db, key, "extracted", dict(result, operation_id=operation))

    def finish_procedure_review(self, key, operation, verdicts, response, duration, scope):
        with self.storage.transaction() as db:
            if self.state(key) != "running":
                self._finish_operation(db, operation, response, duration, {}, "cancelled")
                return
            job_key = "procedure_review:" + key
            job = json.loads(db.execute("SELECT value FROM cke_settings WHERE key=?", (job_key,)).fetchone()[0])
            pending = {doc["id"]: doc for doc in job["documents"]}
            quality = job.setdefault("quality", {})
            documents = self.library.active_documents()
            stale = procedure_review.catalogue_hash(documents) != scope["catalog_hash"]
            canonical = {d["id"]: d for d in documents}
            signatures = {self.signature(d): d for d in documents}
            end = scope["offset"] + len(scope["existing_skills"])
            outcomes, additions = [], []
            for verdict in verdicts:
                cid = verdict["id"]
                candidate = pending[cid]
                result = {"operation_id": operation, "name": candidate["name"], "reason": verdict["reason"]}
                target = verdict["duplicate_id"]
                if target and not stale:
                    duplicate = canonical[target]
                    result.update(action="duplicate", duplicate_id=duplicate["id"], duplicate_name=duplicate["name"])
                elif scope["check_examples"] and (None in verdict["step_checks"] or not verdict["conclusion_supported"]):
                    result["action"] = "rejected"
                    if verdict.get("fix"):
                        try:
                            revised = models.recipe(dict(candidate, **verdict["fix"]))
                        except ValueError:
                            result["reason"] += " The proposed correction had invalid fields."
                        else:
                            revised["provenance"].append({"kind": "review_revision", "session_id": key, "operation_id": operation})
                            pending[cid] = revised
                            result["action"] = "revising"
                else:
                    if scope["check_examples"]:
                        candidate["provenance"].append({"kind": "example_review", "operation_id": operation, "session_id": key})
                    if stale or not scope["last_page"]:
                        quality[cid] = {"hash": None if stale else scope["catalog_hash"], "offset": 0 if stale else end}
                        result["action"] = "stale" if stale else "next_page"
                    else:
                        signature = self.signature(candidate)
                        duplicate = signatures.get(signature)
                        if duplicate:
                            canonical[cid] = duplicate
                            result.update(action="duplicate", duplicate_id=duplicate["id"], duplicate_name=duplicate["name"],
                                          reason="The full procedure already exists.")
                        else:
                            candidate["provenance"].append({"kind": "procedure_review", "operation_id": operation, "session_id": key})
                            canonical[cid] = signatures[signature] = candidate
                            additions.append(candidate)
                            result.update(action="saved", recipe_id=cid)
                if result["action"] in ("saved", "duplicate", "rejected"):
                    del pending[cid]
                    quality.pop(cid, None)
                    if result["action"] != "saved":
                        job.setdefault("feedback", []).append({"name": result["name"], "reason": result["reason"][:200]})
                self.event(db, key, "procedure_reviewed", result)
                outcomes.append(result)
            if additions:
                job["published"] = True
                self.library.import_library({"schema_version": 1, "recipes": additions}, db=db)
                db.execute("UPDATE cke_sessions SET recipes_count=recipes_count+?,revision=revision+1,updated_at=? WHERE id=?",
                           (len(additions), self.storage.clock(), key))
            if pending:
                job["documents"] = list(pending.values())
                db.execute("UPDATE cke_settings SET value=? WHERE key=?", (models.dumps(job), job_key))
            else:
                db.execute("DELETE FROM cke_settings WHERE key=?", (job_key,))
                self._retry_unfilled_topic(db, key, job)
            self._finish_operation(db, operation, response, duration, {"outcomes": outcomes, "verdicts": verdicts, "review_scope": scope})
        if additions:
            self.library.procedures_saved([doc["name"] for doc in additions])

    def _retry_unfilled_topic(self, db, key, job):
        # Give the last open gap one different attempt, with the rejected methods as context.
        plan = job.get("plan")
        if not plan or job.get("published") or "previous_attempt" in plan:
            return
        has_work = db.execute("SELECT recipes_count OR EXISTS(SELECT 1 FROM cke_frontier "
                              "WHERE session_id=s.id AND state='queued') OR EXISTS(SELECT 1 FROM cke_settings "
                              "WHERE key='topic_review:'||s.id) FROM cke_sessions s WHERE id=?", (key,)).fetchone()[0]
        if has_work:
            return
        plan = dict(plan, topic_id=job["item_id"], previous_attempt=job["feedback"])
        db.execute("UPDATE cke_frontier SET state='queued' WHERE id=?", (job["item_id"],))
        db.execute("UPDATE cke_sessions SET plan=? WHERE id=?", (models.dumps(plan), key))
        self.event(db, key, "gap_retry", {"reason": "The batch added no new procedure. Looking once for a different method in the remaining topic."})

    def cancel_call(self, operation, error, response=None, cancelled=False):
        with self.storage.transaction() as db:
            db.execute("UPDATE cke_crawl_operations SET status=?,error=?,response=?,ended_at=? WHERE id=? AND status='running'",
                       ("cancelled" if cancelled else "failed", error[:1000], response, self.storage.clock(), operation))

    def transition(self, key, state, *, error=None, reason=None, expected=None):
        with self.storage.transaction() as db:
            row = db.execute("SELECT state FROM cke_sessions WHERE id=?", (key,)).fetchone()
            if not row:
                raise KeyError(key)
            if expected is not None and row[0] not in expected:
                return False
            db.execute("UPDATE cke_sessions SET state=?,error=?,stop_reason=?,updated_at=?,revision=revision+1 WHERE id=?",
                       (state, error, reason, self.storage.clock(), key))
            self.event(db, key, state, {"state": state, "error": error, "reason": reason})
        return True

    def add_elapsed(self, key, seconds):
        with self.storage.transaction() as db:
            db.execute("UPDATE cke_sessions SET elapsed_s=elapsed_s+? WHERE id=?", (seconds, key))

    def events(self, key, after):
        return [dict(seq=r["seq"], type=r["type"], ts=r["created_at"], data=json.loads(r["data"])) for r in self.storage.query(
            "SELECT seq,type,data,created_at FROM cke_session_events WHERE session_id=? AND seq>? ORDER BY seq LIMIT 200", (key, after))]

    def state(self, key):
        rows = self.storage.query("SELECT state FROM cke_sessions WHERE id=?", (key,))
        if not rows:
            raise KeyError(key)
        return rows[0][0]

    def recover(self):
        with self.storage.transaction() as db:
            keys = [row[0] for row in db.execute("SELECT id FROM cke_sessions WHERE state IN ('queued','running','pausing','stopping')")]
            for key in keys:
                db.execute("UPDATE cke_sessions SET state='interrupted',error='Server restarted; in-flight provider usage may be unknown.',updated_at=? WHERE id=?", (self.storage.clock(), key))
                db.execute("UPDATE cke_crawl_operations SET status='interrupted',error='Provider response may have been lost.' WHERE session_id=? AND status='running'", (key,))
                self.event(db, key, "interrupted", {"state": "interrupted"})
        return keys
