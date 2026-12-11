"""Usage: python3 -m cke serve [--host 127.0.0.1] [--port 8765] [--data-dir DIR] [--db FILE]
       python3 -m cke export-md [--data-dir DIR] [--db FILE] [--out DIR]"""
from __future__ import annotations

import argparse
import errno
import os
import signal
import sys
import threading
from typing import Any, Optional

from . import config, library_md
from .backends import cli_env, sandbox_status
from .server import configured_api, make_server
from .storage import Storage

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
REPO_DATA = os.path.join(REPO_ROOT, "data")
LIBRARY_DIR = "library"
LOCK_NAME = "cke.lock"
EXIT_PORT_BUSY = 2
EXIT_DATA_LOCKED = 3
SHUTDOWN_TIMEOUT = 5.0


def default_data_dir() -> str:
    return os.environ.get("CKE_DATA_DIR") or REPO_DATA


def open_storage(data_dir: str, db: Optional[str] = None) -> Storage:
    return Storage(db) if db else Storage.in_dir(data_dir)


def library_dir(cfg: config.Config, override: Optional[str] = None) -> str:
    return os.path.join(REPO_ROOT, override or cfg.library_dir or LIBRARY_DIR)


def export_md(args: argparse.Namespace) -> int:
    data_dir = args.data_dir or default_data_dir()
    out = library_dir(config.load(data_dir), args.out)
    storage = open_storage(data_dir, args.db)
    try:
        from .repository_sqlite import Repository
        result = library_md.export(Repository(storage), out)
    finally:
        storage.close()
    print(f"cke: {out}: {len(result['written'])} written, {len(result['removed'])} removed")
    return 0


def lock_data_dir(data_dir: str) -> Optional[Any]:
    """One process per data directory (``fcntl.flock``); ``None`` = directory in use."""
    os.makedirs(data_dir, exist_ok=True)
    fh = open(os.path.join(data_dir, LOCK_NAME), "a+", encoding="utf-8")
    try:
        import fcntl
        fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except ImportError:  # system without fcntl – no locking
        return fh
    except OSError:
        fh.close()
        return None
    fh.seek(0)
    fh.truncate()
    fh.write(f"{os.getpid()}\n")
    fh.flush()
    return fh


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(prog="cke")
    sub = parser.add_subparsers(dest="cmd", required=True)
    serve = sub.add_parser("serve", help="run the CKE server")
    serve.add_argument("--host", default="127.0.0.1")
    serve.add_argument("--port", type=int, default=8765)
    serve.add_argument("--data-dir", default=None,
                       help="data directory (config.json, cke.sqlite3); defaults to CKE_DATA_DIR or data/")
    serve.add_argument("--db", default=None,
                       help="SQLite file to use instead of <data-dir>/cke.sqlite3 "
                            "(an existing Archimedev conversations.sqlite3 works too)")
    export = sub.add_parser("export-md", help="write the procedure library as Markdown files")
    for p in (export,):
        p.add_argument("--data-dir", default=None)
        p.add_argument("--db", default=None)
    export.add_argument("--out", default=None, help="output directory (default: library/ in the repository)")
    args = parser.parse_args(argv)
    if args.cmd == "export-md":
        return export_md(args)

    if args.host not in ("127.0.0.1", "localhost", "::1"):
        print("WARNING: the server has no authentication — anyone on the network can start a crawl "
              "on your account.", file=sys.stderr)
    data_dir = args.data_dir or default_data_dir()
    cfg = config.load(data_dir)
    print(f"cke: {cfg.describe()}", file=sys.stderr)
    cli_env()  # logs the NAMES of variables the model CLIs will not get (no values)

    api = configured_api(cfg, auto_crawl=True)
    api.sandbox = sandbox_status()
    if api.sandbox["detected"]:
        bar = "!" * 78
        print(f"{bar}\nWARNING (CKE): {api.sandbox['message']}\n{bar}", file=sys.stderr, flush=True)
    try:
        server = make_server(api, args.host, args.port)
    except OSError as e:
        if e.errno == errno.EADDRINUSE:
            print(f"cke: address {args.host}:{args.port} is in use — another server is already running.",
                  file=sys.stderr, flush=True)
            return EXIT_PORT_BUSY
        raise

    lock = lock_data_dir(data_dir)
    if lock is None:
        server.server_close()
        print(f"cke: data directory {data_dir} is in use by another CKE process.", file=sys.stderr, flush=True)
        return EXIT_DATA_LOCKED
    storage = open_storage(data_dir, args.db)
    api.open_storage(storage)
    print(f"CKE store: {storage.path}", file=sys.stderr)
    mirror = None
    if cfg.library_export:
        mirror = library_md.LibraryMirror(api.cke.repo, library_dir(cfg),
                                          git_interval_s=cfg.library_git_interval_s, push=cfg.library_push)
        mirror.start()
        print(f"CKE library mirror: {mirror.out_dir}", file=sys.stderr)

    def on_signal(signum: int, _frame: Any) -> None:
        # shutdown() waits for serve_forever() to finish, so it cannot run on the same thread.
        print(f"cke: signal {signum} — shutting down the server.", file=sys.stderr, flush=True)
        threading.Thread(target=server.shutdown, name="cke-shutdown", daemon=True).start()

    signal.signal(signal.SIGTERM, on_signal)
    print(f"CKE: http://{args.host}:{server.server_port}/", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        if mirror:
            mirror.shutdown(SHUTDOWN_TIMEOUT)
        api.shutdown(SHUTDOWN_TIMEOUT)
        server.server_close()
        storage.close()
        lock.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
