"""Report suggested moves and waiting topics without changing the knowledge map.

Run python3 -m cke.audit_topics [--topic ID] [--max-requests N].
"""
import argparse
import json
import sqlite3
import threading
from pathlib import Path

from . import models
from .crawl_store import CrawlStore
from .crawler import configuration, json_reply
from .integration import teacher_factory
from .repository_sqlite import Repository
from .topics import catalogue_page, parse_placement, review_prompt


class Snapshot:
    def __init__(self, db):
        self.db = db

    def query(self, sql, args=()):
        return self.db.execute(sql, args).fetchall()


def audit(config, catalogue, candidates, teacher, budget):
    """Read one snapshot; exclude moves that cause cycles or overflow the depth limit."""
    used = 0
    parents = {t["id"]: t["parent_id"] for t in catalogue}
    fingerprint = models.digest(catalogue)
    for topic in candidates:
        excluded = set()
        height = 0
        for item in catalogue:
            ancestor, distance = item["id"], 0
            while ancestor is not None:
                if ancestor == topic["id"]:
                    excluded.add(item["id"])
                    height = max(height, distance)
                    break
                ancestor = parents[ancestor]
                distance += 1
        choices = [item for item in catalogue if item["id"] not in excluded]
        offset, best = 0, None
        while True:
            if used >= budget:
                yield {"status": "request_limit", "first_unfinished": topic["id"], "requests": used}
                return
            scope = catalogue_page(config, choices, topic, offset, fingerprint, best,
                                   depth_limit=config["max_depth"] - height, audit=True)
            reply = teacher.complete(review_prompt(config, scope), threading.Event())
            used += 1
            result = parse_placement(json_reply(reply).get("placement"), scope)
            best, offset = result["parent_id"], scope["next_catalog_offset"]
            if offset is None:
                action = "defer" if best is None else "move"
                if best is not None and best == parents.get(topic["id"]):
                    action = "keep"
                if best is not None and topic["id"] not in parents:
                    action = "classify"
                yield dict(topic_id=topic["id"], topic=topic["name"], current_parent=topic["parent_id"],
                           action=action, **result)
                break


def main():
    from .__main__ import default_data_dir
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data-dir", type=Path, default=Path(default_data_dir()))
    parser.add_argument("--db", type=Path, help="SQLite file; defaults to <data-dir>/cke.sqlite3")
    parser.add_argument("--topic", help="Only review this topic ID")
    parser.add_argument("--max-requests", type=int, help="Defaults to the saved session request limit")
    args = parser.parse_args()
    db = sqlite3.connect((args.db or args.data_dir / "cke.sqlite3").resolve().as_uri() + "?mode=ro", uri=True)
    db.row_factory = sqlite3.Row
    try:
        db.execute("BEGIN")
        store = CrawlStore(Repository(Snapshot(db)))
        saved, _ = store.configuration()
        config = configuration(saved or {})
        catalogue = store.topic_catalogue()
        candidates = [t for t in catalogue if t["parent_id"] is not None]
        for row in db.execute("SELECT key,value FROM cke_settings WHERE key LIKE 'unplaced:%' ORDER BY key"):
            pending = json.loads(row["value"])
            candidates.append(dict(pending["candidate"], id=row["key"], parent_id=pending["discovered_under"]))
    finally:
        db.close()
    if args.topic:
        candidates = [t for t in candidates if t["id"] == args.topic]
        if not candidates:
            parser.error("unknown non-root topic ID")
    if args.max_requests is not None and args.max_requests < 1:
        parser.error("--max-requests must be positive")
    if candidates:
        for row in audit(config, catalogue, candidates, teacher_factory(config), args.max_requests or config["max_calls"]):
            print(json.dumps(row, ensure_ascii=False), flush=True)


if __name__ == "__main__":
    main()
