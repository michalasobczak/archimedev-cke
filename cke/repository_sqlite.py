"""SQLite adapter. The host supplies public query/transaction/clock capabilities."""
from __future__ import annotations

import json
from collections import Counter
from contextlib import nullcontext
from itertools import groupby

from . import models


class Repository:
    def __init__(self, storage, procedures_saved=None):
        self.storage = storage
        self.procedures_saved = procedures_saved or (lambda names: None)

    def domains(self):
        return [dict(row) for row in self.storage.query("SELECT * FROM cke_domains ORDER BY name")]

    def procedure_notices(self, after=None):
        """Cursor over committed first revisions, independent of the server's SSE lifetime."""
        latest = self.storage.query(
            "SELECT COALESCE(MAX(rowid),0) FROM cke_recipe_versions WHERE revision=1")[0][0]
        rows = []
        if after is not None and after < latest:
            rows = self.storage.query(
                "SELECT json_extract(document,'$.name') AS name,COUNT(*) OVER() AS total "
                "FROM cke_recipe_versions WHERE revision=1 AND rowid>? AND rowid<=? "
                "ORDER BY rowid DESC LIMIT 3", (after, latest))
        return {"cursor": latest, "count": rows[0]["total"] if rows else 0, "names": [r["name"] for r in rows]}

    def active_documents(self):
        documents = [json.loads(row[0]) for row in self.storage.query(
            "SELECT v.document FROM cke_recipes r JOIN cke_recipe_versions v "
            "ON v.recipe_id=r.id AND v.revision=r.current_revision ORDER BY r.id")]
        # Merged source revisions stay addressable for old runs and exports.
        merged = {(rel["recipe_id"], rel["revision"]) for doc in documents for rel in doc["relations"]
                  if rel["kind"] == "merged_from" and rel["recipe_id"] != doc["id"]}
        return [doc for doc in documents if (doc["id"], doc["revision"]) not in merged]

    def knowledge_tree(self):
        with self.storage.transaction():
            return self._knowledge_tree()

    def coverage_history(self):
        with self.storage.transaction():
            domains = self.domains()
            first_session = self.storage.query("SELECT MIN(created_at) FROM cke_sessions")[0][0]
            as_of = self.storage.clock()
            rows = self.storage.query(
                "SELECT created_at,recipe_id,revision,json_extract(document,'$.domain_id') AS domain,"
                "json_extract(document,'$.relations') AS relations FROM cke_recipe_versions ORDER BY created_at,rowid")

        parents = {d["id"]: d["parent_id"] for d in domains}
        series = {d["id"]: {"id": d["id"], "name": d["name"], "points": []} for d in domains if not d["parent_id"]}
        current, references = {}, {}
        hidden, counts = Counter(), Counter()

        def visible_domain(key):
            if key in current:
                domain, revision = current[key]
                if not hidden[key, revision]:
                    return domain

        for timestamp, versions in groupby(rows, key=lambda row: row["created_at"]):
            previous = counts.copy()
            for row in versions:
                key, domain = row["recipe_id"], row["domain"]
                while parents[domain] is not None:
                    domain = parents[domain]
                # A merge hides a specific source revision for as long as a
                # current recipe references it, just as in active_documents().
                old = references.get(key, set())
                new = {(r["recipe_id"], r["revision"]) for r in json.loads(row["relations"])
                       if r["kind"] == "merged_from" and r["recipe_id"] != key}
                affected = {key} | {source for source, _ in old ^ new}
                for source in affected:
                    before = visible_domain(source)
                    if before:
                        counts[before] -= 1
                hidden.subtract(old - new)
                hidden.update(new - old)
                current[key] = (domain, row["revision"])
                references[key] = new
                for source in affected:
                    after = visible_domain(source)
                    if after:
                        counts[after] += 1
            for domain, data in series.items():
                if counts[domain] != previous[domain]:
                    data["points"].append([timestamp, counts[domain]])
        starts = [s for s in (first_session, rows[0]["created_at"] if rows else None) if s]
        return {"start_at": min(starts) if starts else None, "as_of": as_of, "domains": list(series.values())}

    def _knowledge_tree(self):
        nodes = {d["id"]: dict(d, children=[], recipes=[], direct_count=0, procedure_count=0) for d in self.domains()}
        # Count canonical topics once, including work in archived and continued sessions.
        progress = {row["domain_id"]: row for row in self.storage.query(
            "SELECT domain_id,MAX(explored) AS explored,MAX(covered) AS covered FROM ("
            "SELECT domain_id,state='done' AS explored,state='covered' AS covered FROM cke_frontier UNION ALL "
            "SELECT f.domain_id,1,0 FROM cke_crawl_operations o JOIN cke_frontier f ON o.item_id=f.id "
            "WHERE o.phase='extract' AND o.status='completed') GROUP BY domain_id")}
        for key, node in nodes.items():
            state = progress.get(key)
            node["crawl_state"] = "explored" if state and state["explored"] else "covered" if state and state["covered"] else "unexplored"
        for document in self.active_documents():
            key = document.get("subdomain_id") or document["domain_id"]
            if key in nodes:
                nodes[key]["recipes"].append({"id": document["id"], "revision": document["revision"], "name": document["name"]})
        roots = []
        for node in nodes.values():
            node["direct_count"] = len(node["recipes"])
            node["recipes"].sort(key=lambda r: r["name"].casefold())
            if node["parent_id"] in nodes:
                nodes[node["parent_id"]]["children"].append(node)
            else:
                roots.append(node)
        # Domain imports and crawler expansion enforce acyclic parentage.
        def count(node):
            node["children"].sort(key=lambda child: child["name"].casefold())
            for child in node["children"]:
                count(child)
            node["procedure_count"] = node["direct_count"] + sum(child["procedure_count"] for child in node["children"])
            node["topic_count"] = 1 + sum(child["topic_count"] for child in node["children"])
            for state in ("explored", "covered", "unexplored"):
                field = state + "_count"
                node[field] = int(node["crawl_state"] == state) + sum(child[field] for child in node["children"])
        for root in roots:
            count(root)
        roots.sort(key=lambda node: node["name"].casefold())
        topics_with_procedures = sum(node["direct_count"] > 0 for node in nodes.values())
        return dict(domains=roots, topics_with_procedures=topics_with_procedures,
                    **{field: sum(root[field] for root in roots) for field in
                    ("procedure_count", "topic_count", "explored_count", "covered_count", "unexplored_count")})

    def _version(self, recipe_id, revision=None):
        if revision is None:
            rows = self.storage.query("SELECT current_revision FROM cke_recipes WHERE id = ?", (recipe_id,))
            if not rows:
                raise KeyError(recipe_id)
            revision = rows[0]["current_revision"]
        rows = self.storage.query("SELECT * FROM cke_recipe_versions WHERE recipe_id = ? AND revision = ?",
                                  (recipe_id, revision))
        if not rows:
            raise KeyError(f"{recipe_id}@{revision}")
        return rows[0]

    def recipe(self, recipe_id, revision=None):
        row = self._version(recipe_id, revision)
        document = json.loads(row["document"])
        evidence = [dict(r) for r in self.storage.query(
            "SELECT * FROM cke_validation_records WHERE recipe_id = ? AND revision = ? ORDER BY created_at, id",
            (recipe_id, row["revision"]))]
        document.update(validation_status=evidence[-1]["status"] if evidence else "candidate",
                        validation_records=evidence, content_hash=row["content_hash"], created_at=row["created_at"])
        document["executable_words"] = len(models.dumps(models.runtime_recipe(document)).split())
        return document

    def recipes(self, q="", status=None, domain=None, offset=0, limit=100):
        items = [self.recipe(d["id"], d["revision"]) for d in self.active_documents()]
        if q:
            terms = q.casefold().split()
            items = [r for r in items if all(term in models.dumps(r).casefold() for term in terms)]
        if status:
            items = [r for r in items if r["validation_status"] == status]
        if domain:
            items = [r for r in items if domain in (r["domain_id"], r["subdomain_id"])]
        return {"recipes": items[offset:offset + limit], "total": len(items),
                "next_offset": offset + limit if offset + limit < len(items) else None}

    def versions(self, recipe_id):
        rows = self.storage.query("SELECT revision FROM cke_recipe_versions WHERE recipe_id = ? ORDER BY revision",
                                  (recipe_id,))
        if not rows:
            raise KeyError(recipe_id)
        return [self.recipe(recipe_id, r["revision"]) for r in rows]

    def import_library(self, payload, dry_run=False, expected_revision=None, db=None):
        if not isinstance(payload, dict) or type(payload.get("schema_version")) is not int or payload.get("schema_version") != 1:
            raise ValueError("library requires schema_version 1")
        items = payload.get("recipes")
        if not isinstance(items, list) or not 1 <= len(items) <= 1000:
            raise ValueError("recipes: expected 1–1000 recipes")
        documents = sorted((models.recipe(r) for r in items), key=lambda r: (r["id"], r["revision"]))
        if len({(r["id"], r["revision"]) for r in documents}) != len(documents):
            raise ValueError("duplicate recipe revision in import")
        domains = payload.get("domains", [])
        if not isinstance(domains, list) or len(domains) > 1000:
            raise ValueError("domains: expected a list")
        now = self.storage.clock()
        added, unchanged = [], []
        owns_transaction = db is None
        created_names = []
        with (self.storage.transaction() if owns_transaction else nullcontext(db)) as db:
            known_domains = {r[0]: r[1] for r in db.execute("SELECT id, parent_id FROM cke_domains")}
            domain_docs = {}
            for value in domains:
                if not isinstance(value, dict):
                    raise ValueError("domain: expected an object")
                key = models.identifier(value.get("id"))
                if key in domain_docs:
                    raise ValueError("duplicate domain id in import")
                parent = value.get("parent_id")
                if parent is not None:
                    models.identifier(parent, "parent_id")
                domain_docs[key] = (parent, models.text(value.get("name"), "domain name", 200))
            pending = dict(domain_docs)
            while pending:
                ready = [key for key, (parent, _) in pending.items() if parent is None or parent in known_domains]
                if not ready:
                    raise ValueError("domain hierarchy has a cycle or unknown parent")
                for key in ready:
                    parent, name = pending.pop(key)
                    existing = db.execute("SELECT parent_id, name FROM cke_domains WHERE id = ?", (key,)).fetchone()
                    if existing and (existing[0], existing[1]) != (parent, name):
                        raise models.Conflict(f"domain {key} already has different content")
                    known_domains[key] = parent
                    if not dry_run:
                        db.execute("INSERT OR IGNORE INTO cke_domains(id, parent_id, name) VALUES (?, ?, ?)",
                                   (key, parent, name))
            current = {r[0]: r[1] for r in db.execute("SELECT id, current_revision FROM cke_recipes")}
            if expected_revision is not None:
                if len(documents) != 1 or current.get(documents[0]["id"], 0) != expected_revision:
                    raise models.Conflict("recipe revision changed")
            available = {(r[0], r[1]) for r in db.execute("SELECT recipe_id, revision FROM cke_recipe_versions")}
            available.update((r["id"], r["revision"]) for r in documents)
            for document in documents:
                key, revision = document["id"], document["revision"]
                if document["domain_id"] not in known_domains:
                    raise ValueError("unknown domain: " + document["domain_id"])
                sub = document["subdomain_id"]
                if sub is not None:
                    ancestor, visited = sub, set()
                    while ancestor is not None and ancestor != document["domain_id"] and ancestor not in visited:
                        visited.add(ancestor)
                        ancestor = known_domains.get(ancestor)
                    if sub not in known_domains or ancestor != document["domain_id"]:
                        raise ValueError("subdomain must descend from the recipe domain")
                for relation in document["relations"]:
                    if (relation["recipe_id"], relation["revision"]) not in available:
                        raise ValueError("relation references an unknown recipe revision")
                encoded, content_hash = models.dumps(document), models.digest(document)
                previous = db.execute("SELECT content_hash FROM cke_recipe_versions WHERE recipe_id = ? AND revision = ?",
                                      (key, revision)).fetchone()
                if previous:
                    if previous[0] != content_hash:
                        raise models.Conflict(f"immutable recipe conflict: {key}@{revision}")
                    unchanged.append({"id": key, "revision": revision})
                    continue
                if revision != current.get(key, 0) + 1:
                    raise models.Conflict(f"{key}: revisions must be consecutive")
                current[key] = revision
                added.append({"id": key, "revision": revision})
                if not dry_run:
                    db.execute("INSERT OR IGNORE INTO cke_recipes(id, current_revision) VALUES (?, ?)", (key, revision))
                    db.execute("INSERT INTO cke_recipe_versions VALUES (?, ?, ?, ?, ?)",
                               (key, revision, encoded, content_hash, now))
                    db.execute("UPDATE cke_recipes SET current_revision = ? WHERE id = ?", (revision, key))
                    if owns_transaction and revision == 1:
                        created_names.append(document["name"])
        if created_names:
            self.procedures_saved(created_names)
        return {"added": added, "unchanged": unchanged, "dry_run": dry_run}

    def export_library(self):
        return {"schema_version": 1, "domains": self.domains(),
                "recipes": [self.recipe(r["recipe_id"], r["revision"]) for r in self.storage.query(
                    "SELECT recipe_id, revision FROM cke_recipe_versions ORDER BY recipe_id, revision")]}
