"""SQLite host for the CKE library and crawler: one connection, a public transaction boundary.

The CKE schema is created idempotently on every open, so an existing Archimedev database
(``conversations.sqlite3``) with ``cke_*`` tables can be opened directly with ``--db``.
"""
from __future__ import annotations

import os
import sqlite3
import threading
from datetime import datetime, timezone
from typing import Any, Iterable, List, Optional

from .schema import migrate, migrate_crawler

FILENAME = "cke.sqlite3"


def utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


class Storage:
    def __init__(self, path: Optional[str], clock=utc_now):
        self.path = path
        self.clock = clock
        self.lock = threading.RLock()
        if path:
            os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
        self.db = sqlite3.connect(path or ":memory:", check_same_thread=False,
                                  isolation_level=None, timeout=10.0)
        self.db.row_factory = sqlite3.Row
        try:
            if path:
                self.db.execute("PRAGMA journal_mode=WAL")
                self.db.execute("PRAGMA synchronous=NORMAL")
            self.db.execute("PRAGMA foreign_keys=ON")
            with self.transaction() as db:
                migrate(db)
                migrate_crawler(db)
        except BaseException:
            self.db.close()
            raise

    @classmethod
    def in_dir(cls, data_dir: str, **kw: Any) -> "Storage":
        return cls(os.path.join(data_dir, FILENAME), **kw)

    def close(self) -> None:
        with self.lock:
            self.db.close()

    def transaction(self):
        """``with storage.transaction() as db``: BEGIN IMMEDIATE … COMMIT (ROLLBACK on error)."""
        storage = self

        class _Tx:
            def __enter__(self_inner):
                storage.lock.acquire()
                try:
                    storage.db.execute("BEGIN IMMEDIATE")
                except Exception:
                    storage.lock.release()
                    raise
                return storage.db

            def __exit__(self_inner, exc_type, exc, tb):
                try:
                    if exc_type:
                        if storage.db.in_transaction:
                            storage.db.execute("ROLLBACK")
                    else:
                        try:
                            storage.db.execute("COMMIT")
                        except sqlite3.Error:
                            if storage.db.in_transaction:
                                storage.db.execute("ROLLBACK")
                            raise
                finally:
                    storage.lock.release()
                return False

        return _Tx()

    def query(self, sql: str, args: Iterable[Any] = ()) -> List[sqlite3.Row]:
        with self.lock:
            return self.db.execute(sql, tuple(args)).fetchall()
