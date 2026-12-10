"""CKE HTTP routes: recursive crawl sessions, durable progress and the procedure library."""
from __future__ import annotations

import json
import time
from urllib.parse import parse_qs

from . import cases, models
from .repository_sqlite import Repository
from .crawl_store import CrawlStore
from .crawler import Crawler, ACTIVE, configuration
from .integration import teacher_factory as default_teacher_factory


def response(status, data):
    return status, "application/json; charset=utf-8", models.dumps(data).encode("utf-8")


def read_json(body):
    if len(body) > 1024 * 1024:
        raise ValueError("request larger than 1 MB")
    try:
        value = json.loads(body.decode("utf-8"), parse_constant=lambda s: (_ for _ in ()).throw(ValueError(s)))
    except (ValueError, UnicodeError, RecursionError):
        raise ValueError("invalid JSON") from None
    if not isinstance(value, dict):
        raise ValueError("expected a JSON object")
    return value


class Controller:
    def __init__(self, storage, crawler_factory=None, crawler_defaults=None, auto_crawl=False, crawl_notify=None,
                 procedures_saved=None):
        self.repo = Repository(storage, procedures_saved=procedures_saved)
        self.crawl_store = CrawlStore(self.repo)
        self.crawl_store.recover()
        self.crawler_defaults = crawler_defaults or {}
        self.crawler = Crawler(self.crawl_store, crawler_factory or
                               (lambda config: default_teacher_factory(config, self.crawler_defaults)))
        self.autorun = None
        if auto_crawl:
            from .autorun import AutoCrawl
            self.autorun = AutoCrawl(self.crawler, self.crawler_defaults, crawl_notify)
            self.autorun.start()

    def handle(self, method, path, query, body, headers):
        try:
            return self._handle(method, path, query, body, headers or {})
        except models.Conflict as exc:
            return response(409, {"error": str(exc)})
        except KeyError as exc:
            return response(404, {"error": "resource not found: " + str(exc.args[0])})
        except (ValueError, TypeError, RecursionError) as exc:
            return response(400, {"error": str(exc)[:1000]})

    def _handle(self, method, path, query, body, headers):
        params = {k: v[-1] for k, v in parse_qs(query).items()}
        parts = path.removeprefix("/api/cke/").strip("/").split("/")
        # Python 3.9 is the host baseline. IDs never contain URL separators.
        if any(not models.ID_RE.fullmatch(part) for part in parts):
            return response(404, {"error": "unknown CKE route"})
        if method not in ("GET", "POST"):
            return response(405, {"error": "allowed methods: GET, POST"})
        data = read_json(body) if method == "POST" else {}
        if parts == ["procedure-notices"] and method == "GET":
            after = int(params["after"]) if "after" in params else None
            if after is not None and not 0 <= after < 2**63:
                raise ValueError("invalid procedure cursor")
            return response(200, self.repo.procedure_notices(after))
        if parts == ["autorun"]:
            if not self.autorun:
                return response(200, {"enabled": False}) if method == "GET" else response(409, {"error": "automatic crawling is disabled"})
            return response(200, self.autorun.status() if method == "GET" else self.autorun.control(data.get("action"), data.get("expected_state")))
        if parts == ["sessions"]:
            if method == "GET":
                return response(200, {"sessions": self.crawl_store.sessions()})
            if self.autorun:
                raise models.Conflict("sessions are created automatically; use Resume to continue crawling")
            from .schema import DOMAINS
            fixed_domains = [name for _, name in DOMAINS]
            if "domains" in data and data["domains"] != fixed_domains:
                raise ValueError("starting domains are fixed to the seven CKE domains")
            data["domains"] = fixed_domains
            # Freeze the resolved configured model so a resume cannot silently change it.
            if data.get("backend", "codex") != "ollama" and not data.get("model"):
                data["model"] = self.crawler_defaults.get(data.get("backend", "codex"))
            key = self.crawler.create(data)
            return response(202, {"id": key, "url": "/api/cke/sessions/" + key})
        if len(parts) >= 2 and parts[0] == "sessions":
            key = parts[1]
            if len(parts) == 2 and method == "GET":
                session = self.crawl_store.session(key)
                session["topic_activity"] = cases.activity(self.crawl_store, session)
                return response(200, session)
            if len(parts) == 4 and parts[2] == "topics" and method == "GET":
                return response(200, cases.topic_case(self.crawl_store, key, parts[3]))
            if parts[2:] == ["archive"] and method == "POST":
                archived = data.get("archived", True)
                if type(archived) is not bool:
                    raise ValueError("archived must be a boolean")
                self.crawl_store.set_archived(key, archived)
                return response(200, {"id": key, "archived": archived})
            if len(parts) == 3 and parts[2] in ("pause", "resume", "stop") and method == "POST":
                if self.autorun:
                    self.crawl_store.state(key)
                    self.autorun.control(parts[2])
                    return response(200, self.crawl_store.session(key))
                return response(200, self.crawler.control(key, parts[2]))
            if parts[2:] == ["events"] and method == "GET":
                self.crawl_store.state(key)
                after = self._integer(params, "after", 0, 0, 2147483647)
                if headers.get("Last-Event-ID"):
                    after = self._integer({"after": headers["Last-Event-ID"]}, "after", after, 0, 2147483647)
                return 200, "text/event-stream; charset=utf-8", self._session_events(key, after)
            if len(parts) == 4 and parts[2] == "operations" and method == "GET":
                return response(200, self.crawl_store.operation(key, parts[3]))
        if parts == ["config"]:
            from .schema import DOMAINS
            if method == "POST":
                value = data.get("configuration")
                if not isinstance(value, dict):
                    raise ValueError("configuration must be an object")
                value = dict(value, domains=[name for _, name in DOMAINS])
                saved = configuration(value)
                preferences = data.get("model_preferences", {})
                if not isinstance(preferences, dict) or set(preferences) - {"codex", "claude", "opencode", "ollama"}:
                    raise ValueError("invalid model preferences")
                for model in preferences.values():
                    if model is not None:
                        models.text(model, "model", 200)
                preferences = self.crawl_store.save_configuration(saved, preferences)
                return response(200, {"configuration": saved, "model_preferences": preferences})
            saved, preferences = self.crawl_store.configuration()
            if saved is None:
                backend = "claude" if "claude" in self.crawler_defaults else "codex"
                saved = configuration({"backend": backend, "model": self.crawler_defaults.get(backend)})
            saved["domains"] = [name for _, name in DOMAINS]
            return response(200, {"crawler": {"backends": ["codex", "claude", "opencode", "ollama"],
                                               "default_backend": "claude" if "claude" in self.crawler_defaults else "codex", "models": self.crawler_defaults,
                                               "starting_domains": [name for _, name in DOMAINS], "can_archive": True,
                                               "automatic": bool(self.autorun)},
                                  "autorun": self.autorun.status() if self.autorun else {"enabled": False},
                                  "configuration": saved, "model_preferences": preferences,
                                  "teacher": {"role": "planner_and_extractor"}})
        if parts == ["domains"] and method == "GET":
            return response(200, {"domains": self.repo.domains()})
        if parts == ["tree"] and method == "GET":
            return response(200, self.repo.knowledge_tree())
        if parts == ["coverage"] and method == "GET":
            return response(200, self.repo.coverage_history())
        if parts == ["library", "export"] and method == "GET":
            return response(200, self.repo.export_library())
        if parts == ["library", "import"] and method == "POST":
            dry = data.get("dry_run", False)
            if type(dry) is not bool:
                raise ValueError("dry_run: expected boolean")
            return response(200, self.repo.import_library(data.get("library", data), dry_run=dry))
        if parts == ["recipes"] and method == "GET":
            status = params.get("status")
            if status is not None and status not in models.STATUSES:
                raise ValueError("unknown validation status")
            return response(200, self.repo.recipes(q=params.get("q", "")[:200], status=status,
                                                 domain=params.get("domain"),
                                                 offset=self._integer(params, "offset", 0, 0, 100000),
                                                 limit=self._integer(params, "limit", 100, 1, 500)))
        if len(parts) in (2, 3) and parts[0] == "recipes":
            key = parts[1]
            if len(parts) == 2 and method == "GET":
                revision = self._integer(params, "revision", None, 1, 1000000)
                return response(200, self.repo.recipe(key, revision))
            if parts[2:] == ["versions"]:
                if method == "GET":
                    return response(200, {"versions": self.repo.versions(key)})
                expected = models.integer(data.get("expected_revision"), "expected_revision", 1, 1000000)
                document = data.get("recipe")
                if not isinstance(document, dict) or document.get("id") != key or document.get("revision") != expected + 1:
                    raise ValueError("recipe id/revision does not match the version request")
                return response(201, self.repo.import_library({"schema_version": 1, "recipes": [document]},
                                                               expected_revision=expected))
        return response(404, {"error": "unknown CKE route or unsupported method"})

    @staticmethod
    def _integer(params, key, default, lo, hi):
        if key not in params:
            return default
        try:
            value = int(params[key])
        except (TypeError, ValueError):
            raise ValueError(key + ": expected an integer") from None
        return models.integer(value, key, lo, hi)

    def _session_events(self, key, after):
        heartbeat = time.monotonic()
        while not self.crawler.closing:
            events = self.crawl_store.events(key, after)
            for event in events:
                after = event["seq"]
                yield f"id: {after}\ndata: {models.dumps(event)}\n\n".encode("utf-8")
            if len(events) == 200:
                continue
            state = self.crawl_store.state(key)
            if state not in ACTIVE:
                if self.crawl_store.events(key, after):
                    continue
                yield ("data: " + models.dumps({"type": "end", "state": state}) + "\n\n").encode()
                return
            if time.monotonic() - heartbeat >= 15:
                yield b": keepalive\n\n"
                heartbeat = time.monotonic()
            time.sleep(0.2)
